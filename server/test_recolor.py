"""replace_color on locked master layers (include_locked_layers), against fake COM layers (no CorelDRAW needed)."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import colorspec
from core.structure import Entry
from tools import recolor

GUIDE_BLUE = (5, (51, 116, 169), False)  # RGB 51/116/169: a CorelDRAW color as the inventory query reads it
REGISTRATION = (20, 0, False)
_CURVE = 3


class FakeLayer:
    """A COM Layer: Editable may refuse to change (as on a special layer), and writes may refuse a locked layer."""

    def __init__(self, name, master=True, editable=False, special=False, unlockable=True, direct=True,
                 relockable=True, sticks=True, printable=True):
        self.Name, self.Master, self.IsSpecialLayer, self.Printable = name, master, special, printable
        self._editable, self.unlockable, self.direct, self.relockable = editable, unlockable, direct, relockable
        self.sticks = sticks  # False: a direct write is accepted but changes nothing
        self.colors = {}  # shape ID -> outline color value
        self.stops = {}  # shape ID -> [fountain stop color values]
        self.editable_history = []
        self.writes = []  # (shape ID, Editable at the time)
        self.fail_ids = {}  # shape ID or (shape ID, stop index) -> error message its write raises
        self.read_failures = 0  # reads of Editable that raise before reads work again
        self.read_failures_on_write_error = 0  # read_failures armed by the first write error

    @property
    def Editable(self):  # noqa: N802 (COM name)
        if self.read_failures:
            self.read_failures -= 1
            raise RuntimeError("Transient RPC failure")
        return self._editable

    @Editable.setter
    def Editable(self, value):  # noqa: N802
        if value and not self.unlockable:
            raise RuntimeError("Special layers cannot be unlocked")
        if not value and not self.relockable:
            raise RuntimeError("Layer cannot be locked")
        self._editable = value
        self.editable_history.append(value)

    def _check(self, key):
        if not self._editable and not self.direct:
            raise RuntimeError("The layer is locked")
        if key in self.fail_ids:
            if self.read_failures_on_write_error:
                self.read_failures, self.read_failures_on_write_error = self.read_failures_on_write_error, 0
            raise RuntimeError(self.fail_ids[key])

    def write(self, shape_id, value):
        self._check(shape_id)
        self.writes.append((shape_id, self._editable))
        if self._editable or self.sticks:
            self.colors[shape_id] = value

    def write_stop(self, shape_id, index, value):
        self._check((shape_id, index))
        self.writes.append(((shape_id, index), self._editable))
        if self._editable or self.sticks:
            self.stops[shape_id][index] = value


class FakeShape:
    """Just enough of a COM Shape for a fountain stop write: Fill.Fountain.Colors.Item(i).Color = value."""

    def __init__(self, layer, shape_id):
        def item(index):
            return _Setter(lambda value: layer.write_stop(shape_id, index, value))
        self.Fill = SimpleNamespace(Fountain=SimpleNamespace(Colors=SimpleNamespace(Item=item)))


class _Setter:
    def __init__(self, write):
        object.__setattr__(self, "_write", write)

    def __setattr__(self, name, value):
        assert name == "Color"
        self._write(value)


class FakeRange:
    def __init__(self, view, entries):
        self.view, self.ids = view, [entry.shape_id for entry in entries]
        self.Count = len(self.ids)


class FakeDoc:
    def __init__(self):
        self.Pages = SimpleNamespace(Count=1)
        self.Unit = 1
        self.groups = []

    def BeginCommandGroup(self, label):  # noqa: N802
        self.groups.append(["begin", label])

    def EndCommandGroup(self):  # noqa: N802
        self.groups.append(["end"])


class FakeConnection:
    app = object()

    def safe_call(self, func):
        return {"success": True, "result": func()}

    read_call = safe_call


class FakeTargets:
    fixed, info, carry_tint = None, {}, False

    def __init__(self, *args):
        self.registration = colorspec.Resolved(colorspec.Spec("registration"), REGISTRATION,
                                               {"ink": "Registration", "kind": "registration"}, {})

    def resolved(self, use):
        return self.registration


class LockedGuidesTests(unittest.TestCase):
    def setUp(self):
        self.doc = FakeDoc()
        self.guides = FakeLayer("Guides", special=True, unlockable=False)
        self.art = FakeLayer("Layer 1", master=False, editable=True)
        self.guides.colors.update({"11": GUIDE_BLUE, "12": GUIDE_BLUE})
        self.art.colors.update({"21": GUIDE_BLUE})
        patches = [
            patch.object(recolor, "get_connection", return_value=FakeConnection()),
            patch.object(recolor, "resolve_document", side_effect=lambda app, path, activate: (self.doc, path)),
            patch.object(recolor, "invalidate"),
            patch.object(recolor, "_Targets", FakeTargets),
            patch.object(recolor, "_scan", side_effect=self.scan),
            patch.object(recolor, "shape_range", side_effect=FakeRange),
            patch.object(recolor, "_outline_range", side_effect=self.outline),
            patch.object(recolor, "_com_shape", side_effect=lambda view, entry, shape_id: FakeShape(view.layer,
                                                                                                    shape_id)),
            patch.object(recolor, "_RELOCK_PAUSE", 0),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def scan(self, doc, pages, layers, parts, fresh=False):
        """What _scan reads: each layer's outline colors and its lock, as they are now."""
        result = recolor._Scan()
        for layer in (self.guides, self.art):
            view = SimpleNamespace(name=layer.Name, master=layer.Master, editable=layer._editable, layer=layer,
                                   printable=layer.Printable)
            result.layers.add(layer.Name)
            for shape_id, value in layer.colors.items():
                entry = Entry((int(shape_id),), None, shape_id, None, _CURVE)
                if "outline" in parts:
                    result.uses.append(recolor._Use(1, view, entry, "outline", (), value))
            for shape_id, values in layer.stops.items():
                entry = Entry((int(shape_id),), None, shape_id, None, _CURVE)
                if "fountain_stops" in parts:
                    for index, value in enumerate(values):
                        result.uses.append(recolor._Use(1, view, entry, "fountain_stop", (index,), value))
        return result

    def outline(self, rng, width, color):
        for shape_id in rng.ids:
            rng.view.layer.write(shape_id, color)

    def replace(self, **options):
        if options.get("include_locked_layers"):
            options.setdefault("layers", ["Guides", "Layer 1"])
        options.setdefault("parts", ["outline"])
        return recolor.replace_color("C:/job.cdr", "rgb(51,116,169)", "registration", **options)

    def not_changed(self, result):
        return {item["reason"]: sorted(record["id"] for record in item["ids"]) for item in result.data["not_changed"]}

    def test_locked_master_layers_are_refused_without_the_opt_in(self):
        result = self.replace(include_master_layers=True, dry_run=False)
        self.assertTrue(result.success)
        self.assertEqual(self.not_changed(result),
                         {"on a locked layer (add include_locked_layers)": ["11", "12"]})
        self.assertEqual(self.guides.colors["11"], GUIDE_BLUE)
        self.assertEqual(self.art.colors["21"], REGISTRATION)
        self.assertNotIn("locked_layers", result.data)

    def test_the_opt_in_needs_master_layers(self):
        result = self.replace(include_locked_layers=True)
        self.assertFalse(result.success)
        self.assertIn("include_master_layers", result.error)

    def test_dry_run_lists_locked_guides_as_would_change_and_touches_nothing(self):
        result = self.replace(include_master_layers=True, include_locked_layers=True)
        self.assertTrue(result.success)
        self.assertEqual(result.data["summary"]["changes"], 3)
        self.assertEqual(result.data["summary"]["not_changed"], 0)
        self.assertEqual(sorted(result.data["changes"][0]["ids"]), ["11", "12", "21"])
        self.assertEqual(result.data["locked_layers"][0]["layer"], "Guides")
        self.assertIs(result.data["locked_layers"][0]["special"], True)
        self.assertEqual(result.data["locked_layers"][0]["objects"], 2)
        self.assertEqual((self.guides.editable_history, self.guides.writes, self.doc.groups), ([], [], []))

    def test_an_unlockable_layer_is_unlocked_edited_and_locked_again_in_one_undo_step(self):
        self.guides.unlockable = True
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.guides.colors, {"11": REGISTRATION, "12": REGISTRATION})
        self.assertEqual(self.guides.writes, [("11", True), ("12", True)])
        self.assertEqual(self.guides.editable_history, [True, False])
        self.assertFalse(self.guides.Editable)
        self.assertEqual(self.doc.groups, [["begin", "MCP replace_color"], ["end"]])
        lock = result.data["locked_layers"][0]
        self.assertEqual((lock["method"], lock["locked_after"]), ("unlocked", True))
        self.assertEqual(result.data["verified"], 3)

    def test_a_special_layer_that_cannot_be_unlocked_is_written_directly(self):
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.guides.colors, {"11": REGISTRATION, "12": REGISTRATION})
        self.assertEqual(self.guides.writes, [("11", False), ("12", False)])
        self.assertEqual(self.guides.editable_history, [False])  # the restore write is unconditional
        self.assertFalse(self.guides.Editable)
        lock = result.data["locked_layers"][0]
        self.assertEqual((lock["method"], lock["locked_after"]), ("direct", True))
        self.assertIn("cannot be unlocked", lock["unlock_error"])
        self.assertEqual(result.data["remaining"]["count"], 0)

    def test_objects_neither_way_changes_are_refused_per_object_and_the_rest_applies(self):
        self.guides.direct = False
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.art.colors["21"], REGISTRATION)
        self.assertEqual(self.guides.colors["11"], GUIDE_BLUE)
        (reason, ids), = self.not_changed(result).items()
        self.assertEqual(ids, ["11", "12"])
        self.assertIn("could not be unlocked (Special layers cannot be unlocked)", reason)
        self.assertIn("writing directly failed (The layer is locked)", reason)
        self.assertEqual(result.data["summary"]["not_changed"], 2)
        self.assertEqual(result.data["remaining"]["count"], 2)
        self.assertNotIn("verification_errors", result.data)
        self.assertFalse(self.guides.Editable)
        self.assertEqual(self.doc.groups, [["begin", "MCP replace_color"], ["end"]])

    def test_a_direct_write_that_does_not_take_is_refused_not_hidden(self):
        self.guides.sticks = False
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertTrue(result.success, result.error)
        (reason, ids), = self.not_changed(result).items()
        self.assertEqual(ids, ["11", "12"])
        self.assertIn("writing directly did not change it", reason)

    def test_a_lock_that_is_not_restored_fails_the_call(self):
        self.guides.unlockable, self.guides.relockable = True, False
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertFalse(result.success)
        problem, = result.data["verification_errors"]
        self.assertEqual((problem["layer"], problem["part"]), ("Guides", "layer"))
        self.assertIn("Layer cannot be locked", problem["actual"]["error"])
        self.assertIn("undo", result.error)

    def test_the_opt_in_needs_an_explicit_layers_filter(self):
        result = recolor.replace_color("C:/job.cdr", "rgb(51,116,169)", "registration", parts=["outline"],
                                       include_master_layers=True, include_locked_layers=True)
        self.assertFalse(result.success)
        self.assertIn("layers", result.error)
        self.assertEqual((self.guides.editable_history, self.guides.writes), ([], []))

    def test_dry_run_reports_each_matched_layers_flags(self):
        art = FakeLayer("Printable Artwork", printable=True)  # a locked master art layer: not a guide
        self.art.Name = "Guides"  # an ordinary page layer sharing the Guides name
        self.guides.Printable = False
        result = self.replace(include_master_layers=True, include_locked_layers=True, layers=["Guides"])
        self.assertTrue(result.success, result.error)
        flags = {(item["layer"], item["master"]): item for item in result.data["layers_matched"]}
        self.assertEqual(flags[("Guides", True)] | {"matches": 0}, {
            "layer": "Guides", "page": None, "master": True, "special": True, "printable": False, "locked": True,
            "matches": 0, "changes": 2})
        self.assertEqual((flags[("Guides", False)]["page"], flags[("Guides", False)]["special"],
                          flags[("Guides", False)]["printable"]), (1, False, True))
        self.assertNotIn(art.Name, {item["layer"] for item in result.data["layers_matched"]})

    # --- review round 1: relock always restored ------------------------------------------------------------

    def test_a_transient_read_error_after_a_partial_recolour_still_relocks(self):
        """Partial recolour (11 written, 12's write raised) then a COM read error on the cleanup read: the restore
        write comes first, so the layer is locked again, and the retried read confirms it."""
        self.guides.unlockable = True
        self.guides.fail_ids = {"12": "Object is busy"}
        self.guides.read_failures_on_write_error = 1
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertFalse(self.guides._editable)
        self.assertEqual(self.guides.editable_history[-1], False)
        lock = result.data["locked_layers"][0]
        self.assertEqual((lock["method"], lock["locked_after"]), ("unlocked", True))
        self.assertNotIn("relock_error", lock)
        self.assertEqual(self.guides.colors["11"], REGISTRATION)
        self.assertFalse(result.success)  # 12 failed on an unlocked layer: a write failure, not a lock refusal
        failure, = result.data["write_failures"]
        self.assertEqual((failure["id"], failure["write_error"]), ("12", "Object is busy"))

    def test_a_lock_that_cannot_be_confirmed_fails_loudly_naming_the_layer(self):
        self.guides.unlockable = True
        self.guides.fail_ids = {"12": "Object is busy"}
        self.guides.read_failures_on_write_error = 99
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertFalse(self.guides._editable)  # the restore write was still made
        self.assertFalse(result.success)
        self.assertIn("Guides", result.error)
        self.assertIn("could not be locked again", result.error)
        lock = result.data["locked_layers"][0]
        self.assertIsNone(lock["locked_after"])
        self.assertIn("Transient RPC failure", lock["relock_error"])
        self.assertEqual(self.guides.editable_history.count(False), recolor._RELOCK_ATTEMPTS)

    def test_a_layer_that_will_not_relock_fails_loudly_after_bounded_retries(self):
        self.guides.unlockable, self.guides.relockable = True, False
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertFalse(result.success)
        self.assertIn("Guides", result.error)
        self.assertEqual(self.guides.editable_history, [True])  # every relock write raised
        lock = result.data["locked_layers"][0]
        self.assertIs(lock["locked_after"], False)
        self.assertIn("Layer cannot be locked", lock["relock_error"])

    # --- review round 1: one write failure does not skip unrelated edits -----------------------------------

    def test_a_failed_fountain_stop_does_not_skip_the_layers_outline_batch(self):
        self.art.stops = {"22": [GUIDE_BLUE, GUIDE_BLUE]}
        self.art.fail_ids = {("22", 0): "Fountain stop is read-only"}
        result = self.replace(parts=["outline", "fountain_stops"], dry_run=False)
        self.assertEqual(self.art.colors["21"], REGISTRATION)  # the queued outline batch still ran
        self.assertEqual(self.art.stops["22"], [GUIDE_BLUE, REGISTRATION])  # and the other stop
        self.assertFalse(result.success)
        self.assertIn("1 edit(s) failed to write", result.error)
        failure, = result.data["write_failures"]
        self.assertEqual((failure["id"], failure["part"], failure["stop"], failure["write_error"]),
                         ("22", "fountain_stop", 0, "Fountain stop is read-only"))
        self.assertEqual(result.data["verified"], 2)

    def test_a_failed_shape_in_a_batch_is_isolated_and_the_others_change(self):
        self.art.colors.update({"23": GUIDE_BLUE, "24": GUIDE_BLUE})
        self.art.fail_ids = {"23": "Shape is a clone"}
        result = self.replace(dry_run=False)
        self.assertEqual((self.art.colors["21"], self.art.colors["24"]), (REGISTRATION, REGISTRATION))
        self.assertEqual(self.art.colors["23"], GUIDE_BLUE)
        self.assertFalse(result.success)
        self.assertEqual([(f["id"], f["write_error"]) for f in result.data["write_failures"]],
                         [("23", "Shape is a clone")])

    def test_on_a_directly_written_layer_each_edit_is_attempted_and_refused_with_its_own_error(self):
        """The guides layer cannot be unlocked: a fountain stop that raises is refused with its own error, and the
        outline batch on the same layer is still written (never reported as a lock refusal unattempted)."""
        self.guides.stops = {"13": [GUIDE_BLUE]}
        self.guides.fail_ids = {("13", 0): "Fountain stop is read-only"}
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False,
                              parts=["outline", "fountain_stops"])
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.guides.colors, {"11": REGISTRATION, "12": REGISTRATION})
        (reason, ids), = self.not_changed(result).items()
        self.assertEqual(ids, ["13"])
        self.assertIn("writing directly failed (Fountain stop is read-only)", reason)
        self.assertEqual(result.data["locked_layers"][0]["write_errors"], 1)


if __name__ == "__main__":
    unittest.main()
