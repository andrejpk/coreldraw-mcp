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
                 relockable=True, sticks=True):
        self.Name, self.Master, self.IsSpecialLayer = name, master, special
        self._editable, self.unlockable, self.direct, self.relockable = editable, unlockable, direct, relockable
        self.sticks = sticks  # False: a direct write is accepted but changes nothing
        self.colors = {}  # shape ID -> outline color value
        self.editable_history = []
        self.writes = []  # (shape ID, Editable at the time)

    @property
    def Editable(self):  # noqa: N802 (COM name)
        return self._editable

    @Editable.setter
    def Editable(self, value):  # noqa: N802
        if value and not self.unlockable:
            raise RuntimeError("Special layers cannot be unlocked")
        if not value and not self.relockable:
            raise RuntimeError("Layer cannot be locked")
        self._editable = value
        self.editable_history.append(value)

    def write(self, shape_id, value):
        if not self._editable and not self.direct:
            raise RuntimeError("The layer is locked")
        self.writes.append((shape_id, self._editable))
        if self._editable or self.sticks:
            self.colors[shape_id] = value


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
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def scan(self, doc, pages, layers, parts, fresh=False):
        """What _scan reads: each layer's outline colors and its lock, as they are now."""
        result = recolor._Scan()
        for layer in (self.guides, self.art):
            view = SimpleNamespace(name=layer.Name, master=layer.Master, editable=layer.Editable, layer=layer)
            result.layers.add(layer.Name)
            for shape_id, value in layer.colors.items():
                entry = Entry((int(shape_id),), None, shape_id, None, _CURVE)
                result.uses.append(recolor._Use(1, view, entry, "outline", (), value))
        return result

    def outline(self, rng, width, color):
        for shape_id in rng.ids:
            rng.view.layer.write(shape_id, color)

    def replace(self, **options):
        return recolor.replace_color("C:/job.cdr", "rgb(51,116,169)", "registration", parts=["outline"], **options)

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
        self.assertEqual(self.guides.editable_history, [])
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


if __name__ == "__main__":
    unittest.main()
