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
        self.unreadable = set()  # shape IDs the read-back (fresh scan) cannot read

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

    def Item(self, index):  # noqa: N802 (COM name)
        layer, shape_id = self.view.layer, self.ids[index - 1]
        return SimpleNamespace(Outline=SimpleNamespace(SetNoOutline=lambda: layer.write(shape_id, None)))


class FakeDoc:
    def __init__(self):
        self.Pages = SimpleNamespace(Count=1)
        self.Unit = 1
        self.groups = []
        self.end_error = None  # EndCommandGroup raises this

    def BeginCommandGroup(self, label):  # noqa: N802
        self.groups.append(["begin", label])

    def EndCommandGroup(self):  # noqa: N802
        self.groups.append(["end"])
        if self.end_error:
            raise RuntimeError(self.end_error)


class FakeConnection:
    app = object()

    def safe_call(self, func):
        return {"success": True, "result": func()}

    read_call = safe_call


class FakeTargets:
    fixed, info, carry_tint = None, {}, False

    def __init__(self, app, doc, pages, spec, from_spec):
        if spec.kind == "none":
            self.target = colorspec.Resolved(spec, None, dict(colorspec.NONE), {})
        else:
            self.target = colorspec.Resolved(colorspec.Spec("registration"), REGISTRATION,
                                             {"ink": "Registration", "kind": "registration"}, {})

    def resolved(self, use):
        return self.target


class LockedGuidesTests(unittest.TestCase):
    def setUp(self):
        self.doc = FakeDoc()
        self.guides = FakeLayer("Guides", special=True, unlockable=False, printable=False)
        self.art = FakeLayer("Layer 1", master=False, editable=True)
        self.layers = [self.guides, self.art]
        self.fresh_scan_error = None  # the read-back scan (fresh=True) raises this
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
        if fresh and self.fresh_scan_error:
            raise RuntimeError(self.fresh_scan_error)
        result = recolor._Scan()
        for layer in self.layers:
            if layers is not None and layer.Name not in layers:
                continue
            view = SimpleNamespace(name=layer.Name, master=layer.Master, editable=layer._editable, layer=layer,
                                   printable=layer.Printable)
            result.layers.add(layer.Name)
            for shape_id, value in layer.colors.items():
                if fresh and shape_id in layer.unreadable:  # the read-back cannot read it
                    continue
                result.read.add((0 if layer.Master else 1, shape_id))
                entry = Entry((int(shape_id),), None, shape_id, None, _CURVE)
                if "outline" in parts and value is not None:  # no outline: no outline use
                    result.uses.append(recolor._Use(1, view, entry, "outline", (), value))
            for shape_id, values in layer.stops.items():
                result.read.add((0 if layer.Master else 1, shape_id))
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
        to_color = options.pop("to_color", "registration")
        return recolor.replace_color("C:/job.cdr", "rgb(51,116,169)", to_color, **options)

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
        self.assertEqual(result.data["summary"]["changes"], 2)
        self.assertEqual(result.data["summary"]["not_changed"], 1)  # Layer 1 is a page layer: not a guide layer
        self.assertEqual(sorted(result.data["changes"][0]["ids"]), ["11", "12"])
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
        self.assertEqual(result.data["verified"], 2)
        self.assertEqual(result.data["undo"], {"one_step": True})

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
        self.assertEqual([r["id"] for r in result.data["remaining"]["ids"]], ["21"])  # page layer: refused

    def test_objects_neither_way_changes_fail_the_call_with_the_lock_reason(self):
        self.guides.direct = False
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertFalse(result.success)
        self.assertEqual(self.guides.colors["11"], GUIDE_BLUE)
        failures = result.data["write_failures"]
        self.assertEqual(sorted(f["id"] for f in failures), ["11", "12"])
        self.assertEqual({f["write_error"] for f in failures}, {"The layer is locked"})
        self.assertIn("could not be unlocked (Special layers cannot be unlocked)", failures[0]["lock"])
        self.assertEqual(result.data["remaining"]["count"], 3)  # 11, 12 and the refused page-layer 21
        self.assertFalse(self.guides.Editable)
        self.assertEqual(self.doc.groups, [["begin", "MCP replace_color"], ["end"]])

    def test_a_direct_write_that_does_not_take_fails_the_call(self):
        self.guides.sticks = False
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertFalse(result.success)
        problems = result.data["verification_errors"]
        self.assertEqual(sorted(p["id"] for p in problems), ["11", "12"])
        self.assertIn("writing directly did not change it", problems[0]["lock"])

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

    def test_on_a_directly_written_layer_each_edit_is_attempted_and_fails_with_its_own_error(self):
        """The guides layer cannot be unlocked: a fountain stop that raises fails the call with its own error, and
        the outline batch on the same layer is still written."""
        self.guides.stops = {"13": [GUIDE_BLUE]}
        self.guides.fail_ids = {("13", 0): "Fountain stop is read-only"}
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False,
                              parts=["outline", "fountain_stops"])
        self.assertFalse(result.success)
        self.assertEqual(self.guides.colors, {"11": REGISTRATION, "12": REGISTRATION})
        failure, = result.data["write_failures"]
        self.assertEqual((failure["id"], failure["write_error"]), ("13", "Fountain stop is read-only"))
        self.assertIn("writing directly failed (Fountain stop is read-only)", failure["lock"])
        self.assertEqual(result.data["locked_layers"][0]["write_errors"], 1)

    # --- review round 2 -------------------------------------------------------------------------------------

    def test_include_locked_layers_writes_only_special_non_printing_master_layers(self):
        """Whatever the dry run showed, the apply refuses a printable page layer named Guides and a locked,
        printable master art layer: only the special, non-printing master Guides layer changes."""
        page_guides = FakeLayer("Guides", master=False, editable=True, printable=True)
        page_guides.colors["31"] = GUIDE_BLUE
        artwork = FakeLayer("Printable Artwork", unlockable=True, printable=True)
        artwork.colors["41"] = GUIDE_BLUE
        self.layers += [page_guides, artwork]
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False,
                              layers=["Guides", "Printable Artwork"])
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.guides.colors, {"11": REGISTRATION, "12": REGISTRATION})
        self.assertEqual((page_guides.colors["31"], artwork.colors["41"]), (GUIDE_BLUE, GUIDE_BLUE))
        self.assertEqual((page_guides.writes, artwork.writes, artwork.editable_history), ([], [], []))
        refused = self.not_changed(result)
        self.assertEqual(sorted(i for ids in refused.values() for i in ids), ["31", "41"])
        self.assertTrue(all(reason.startswith("not a guide layer") for reason in refused))
        self.assertTrue(any("a page layer" in reason and "printable" in reason for reason in refused))
        self.assertEqual([lock["layer"] for lock in result.data["locked_layers"]], ["Guides"])

    def test_a_failed_verification_scan_still_reports_the_failed_relock(self):
        self.guides.unlockable, self.guides.relockable = True, False
        self.fresh_scan_error = "RPC server unavailable"
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertFalse(result.success)
        self.assertIn("Layer(s) Guides could not be locked again", result.error)
        self.assertIn("Reading the result back failed (RPC server unavailable)", result.error)
        self.assertIs(result.data["locked_layers"][0]["locked_after"], False)
        self.assertEqual(result.data["verification_errors"][0]["layer"], "Guides")

    def test_a_failed_direct_write_fails_the_call(self):
        """Guides refuses to unlock; 11 is written directly and 12's write raises: the call fails."""
        self.guides.fail_ids = {"12": "Object is busy"}
        result = self.replace(include_master_layers=True, include_locked_layers=True, dry_run=False)
        self.assertEqual(self.guides.colors["11"], REGISTRATION)
        self.assertFalse(result.success)
        failure, = result.data["write_failures"]
        self.assertEqual((failure["id"], failure["write_error"], failure["verified"]), ("12", "Object is busy", False))
        self.assertIn("1 edit(s) failed to write", result.error)

    def test_an_unreadable_shape_after_removing_an_outline_is_unverified_not_removed(self):
        self.art.colors["22"] = GUIDE_BLUE
        self.art.fail_ids = {"22": "Object is busy"}
        self.art.unreadable = {"22"}
        result = self.replace(to_color="none", dry_run=False)
        self.assertEqual(self.art.colors, {"21": None, "22": GUIDE_BLUE})
        self.assertFalse(result.success)
        problem, = result.data["verification_errors"]
        self.assertEqual((problem["id"], problem["actual"]), ("22", {"kind": "unreadable"}))
        self.assertEqual(result.data["verified"], 1)

    def test_an_unreadable_shape_is_unverified_even_without_a_write_error(self):
        self.art.colors["22"] = GUIDE_BLUE
        self.art.unreadable = set()
        original = self.art.write

        def write(shape_id, value):
            original(shape_id, value)
            if shape_id == "22":
                self.art.unreadable.add("22")
        self.art.write = write
        result = self.replace(to_color="none", dry_run=False)
        self.assertFalse(result.success)
        self.assertEqual([p["id"] for p in result.data["verification_errors"]], ["22"])

    def test_an_unclosed_undo_group_does_not_promise_a_single_undo(self):
        self.doc.end_error = "Command group mismatch"
        result = self.replace(dry_run=False)
        self.assertFalse(result.success)
        self.assertEqual(result.data["undo"], {"one_step": False, "error": "Command group mismatch"})
        self.assertIn("undo state is uncertain", result.error)
        self.assertNotIn("undo once", result.error)
        self.assertEqual(self.doc.groups, [["begin", "MCP replace_color"], ["end"]])


if __name__ == "__main__":
    unittest.main()
