"""edit_pages page naming and added page sizes: validation, the COM calls made, read-back verification and the result (no CorelDRAW needed)."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.targets import Target
from tools import document


class FakePage:
    """A CorelDRAW Page: Name is read/write; ``stored`` changes what a written name reads back as."""

    def __init__(self, doc, name, stored=None, size=(210.0, 297.0)):
        self.doc = doc
        self._name = name
        self.stored = stored
        self.refuse = False
        self.SizeWidth, self.SizeHeight = size

    def SetSize(self, width, height):  # noqa: N802 (the COM method)
        self.doc.calls.append(("SetSize", self.Index, width, height))
        if self.doc.set_size_works:
            self.SizeWidth, self.SizeHeight = width, height

    @property
    def Index(self):  # noqa: N802 (the COM property)
        return self.doc.pages.index(self) + 1

    @property
    def Name(self):  # noqa: N802 (the COM property)
        return self._name

    @Name.setter
    def Name(self, value):  # noqa: N802 (the COM property)
        self.doc.calls.append(("Name", self.Index, value))
        if self.refuse:
            raise RuntimeError("Invalid name")
        self._name = self.stored(value) if self.stored else value

    def Activate(self):  # noqa: N802 (the COM method)
        self.doc.active = self


class FakePages:
    def __init__(self, doc):
        self.doc = doc

    @property
    def Count(self):  # noqa: N802 (the COM property)
        return len(self.doc.pages)

    def __call__(self, index):
        return self.doc.pages[index - 1]


class FakeDocument:
    def __init__(self, names=("Page 1", "Page 2")):
        self.calls = []
        self.Unit = 3  # mm
        self.pages = [FakePage(self, name) for name in names]
        self.active = self.pages[0]
        self.Pages = FakePages(self)
        self.groups = []  # (pages, their names, active page) at each BeginCommandGroup, for Undo
        self.undo_works = True
        self.set_size_works = True
        self.ex_ignores_size = False  # True: the Ex methods give the document's default page size, as AddPages does
        self.default_size = (215.9, 279.4)  # Letter portrait, in mm

    def new_page(self, name, width, height):
        return FakePage(self, name, size=self.default_size if self.ex_ignores_size else (width, height))

    @property
    def ActivePage(self):  # noqa: N802 (the COM property)
        return self.active

    def BeginCommandGroup(self, name):  # noqa: N802 (the COM method)
        self.calls.append(("BeginCommandGroup", name))
        self.groups.append((list(self.pages), [page._name for page in self.pages], self.active))

    def Undo(self, levels):  # noqa: N802 (the COM method)
        self.calls.append(("Undo", levels))
        pages, names, active = self.groups.pop()
        if self.undo_works:
            self.pages[:] = pages
            for page, name in zip(pages, names, strict=True):
                page._name = name
            self.active = active

    def EndCommandGroup(self):  # noqa: N802 (the COM method)
        self.calls.append(("EndCommandGroup",))

    def AddPagesEx(self, count, width, height):  # noqa: N802 (the COM method)
        self.calls.append(("AddPagesEx", count, width, height))
        new = [self.new_page(f"Page {len(self.pages) + offset + 1}", width, height) for offset in range(count)]
        self.pages.extend(new)
        self.active = new[0]
        return new[0]

    def InsertPagesEx(self, count, before, index, width, height):  # noqa: N802 (the COM method)
        self.calls.append(("InsertPagesEx", count, before, index, width, height))
        new = [self.new_page(f"Inserted {offset + 1}", width, height) for offset in range(count)]
        self.pages[index:index] = new
        self.active = new[0]
        return new[0]


class EditPagesTestCase(unittest.TestCase):
    """edit_pages on a FakeDocument through a bridge-like safe_call."""

    def setUp(self):
        self.doc = FakeDocument()

        def call(fn):  # as the bridge does: an exception becomes a failed call
            try:
                return {"success": True, "result": fn()}
            except Exception as exc:
                return {"success": False, "error": str(exc)}

        self.connections = 0

        def connection():
            self.connections += 1
            return SimpleNamespace(app=SimpleNamespace(), safe_call=call)

        def resolve(app, path, activate=False):
            return Target(self.doc, "C:/jobs/mockup.cdr")

        for name, value in (("get_connection", connection), ("resolve_document", resolve)):
            patcher = patch.object(document, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def edit(self, action, **kwargs):
        return document.edit_pages("C:/jobs/mockup.cdr", action, **kwargs)


class EditPagesNamingTests(EditPagesTestCase):
    def test_page_name_validation(self):
        self.assertEqual(document.page_name("  Logo A · PC54 "), "Logo A · PC54")
        self.assertEqual(document.page_name("x" * 255), "x" * 255)
        self.assertEqual(document.page_name(" " + "x" * 255 + " "), "x" * 255)
        # Control characters are refused before trimming, so a stray tab or newline is never silently dropped.
        for bad in ("", "   ", "x" * 256, "Logo\nA", "Logo\tA", "Logo\x00A", "\x7f", "\tFront\n", "Front\r\n",
                    None, 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                document.page_name(bad)

    def test_rename_sets_the_name_in_one_undo_step_and_returns_every_page_name(self):
        result = self.edit("rename", page_index=2, name="  Logo A · PC54  ")
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.doc.calls, [("BeginCommandGroup", "Pages: rename"), ("Name", 2, "Logo A · PC54"),
                                          ("EndCommandGroup",)])
        data = result.data
        self.assertEqual((data["action"], data["previous_name"], data["page_count"], data["active_page"]),
                         ("rename", "Page 2", 2, 1))
        self.assertEqual(data["pages"], [
            {"index": 1, "name": "Page 1", "width": 210.0, "height": 297.0},
            {"index": 2, "name": "Logo A · PC54", "width": 210.0, "height": 297.0},
        ])
        self.assertEqual((data["document_path"], data["document_unit"]), ("C:/jobs/mockup.cdr", "mm"))

    def test_rename_read_back_mismatch_is_undone(self):
        self.doc.pages[0].stored = lambda value: value[:4]  # e.g. CorelDRAW shortening the name
        result = self.edit("rename", page_index=1, name="Logo B · PC61")
        self.assertFalse(result.success)
        self.assertIn("reads back as 'Logo'", result.error)
        self.assertIn("The edit was undone; the pages are as before", result.error)
        self.assertTrue(result.data["rolled_back"])
        self.assertEqual(result.data["pages"][0]["name"], "Page 1")
        self.assertEqual(self.doc.calls[-2:], [("EndCommandGroup",), ("Undo", 1)])

    def test_rename_ignored_by_coreldraw_is_not_undone(self):
        self.doc.pages[1].stored = lambda value: "Page 2"  # the write did not take
        result = self.edit("rename", page_index=2, name="Logo B")
        self.assertFalse(result.success)
        self.assertIn("Nothing changed", result.error)
        self.assertTrue(result.data["rolled_back"])
        self.assertNotIn(("Undo", 1), self.doc.calls)  # never undoes an earlier, unrelated step

    def test_rename_refused_by_coreldraw_changes_nothing(self):
        self.doc.pages[1].refuse = True
        result = self.edit("rename", page_index=2, name="Logo B")
        self.assertFalse(result.success)
        self.assertIn("CorelDRAW refused the edit: Invalid name", result.error)
        self.assertNotIn(("Undo", 1), self.doc.calls)
        self.assertEqual(self.doc.calls[-1], ("EndCommandGroup",))

    def test_invalid_requests_never_reach_coreldraw(self):
        for kwargs in ({"name": "A"}, {"page_index": 1}, {"page_index": 1, "name": " "},
                       {"page_index": 1, "name": "a\nb"}, {"page_index": 1, "name": "x" * 256},
                       {"page_index": 1, "name": "A", "names": ["A"]}):
            result = self.edit("rename", **kwargs)
            self.assertFalse(result.success, kwargs)
        self.assertFalse(self.edit("activate", page_index=1, name="A").success)
        self.assertEqual(self.connections, 0)
        self.assertEqual(self.doc.calls, [])

    def test_rename_of_a_missing_page_fails(self):
        result = self.edit("rename", page_index=5, name="A")
        self.assertFalse(result.success)
        self.assertIn("page_index must be between 1 and 2", result.error)
        self.assertEqual(self.doc.calls, [])

    def test_add_names_the_new_pages_and_keeps_the_active_page(self):
        result = self.edit("add", count=2, names=["Logo A · PC54", " Logo B · PC61 "])
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.doc.calls, [("BeginCommandGroup", "Pages: add"), ("AddPagesEx", 2, 210.0, 297.0),
                                          ("Name", 3, "Logo A · PC54"), ("Name", 4, "Logo B · PC61"),
                                          ("EndCommandGroup",)])
        self.assertEqual(result.data["added_page_indices"], [3, 4])
        self.assertEqual([page["name"] for page in result.data["pages"]],
                         ["Page 1", "Page 2", "Logo A · PC54", "Logo B · PC61"])
        self.assertEqual(result.data["active_page"], 1)

    def test_add_after_a_page_names_the_inserted_pages(self):
        result = self.edit("add", page_index=1, count=1, names=["Logo A"])
        self.assertTrue(result.success, result.error)
        self.assertIn(("InsertPagesEx", 1, False, 1, 210.0, 297.0), self.doc.calls)
        self.assertEqual([page["name"] for page in result.data["pages"]], ["Page 1", "Logo A", "Page 2"])

    def test_add_without_names_is_unchanged(self):
        result = self.edit("add")
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.doc.calls, [("BeginCommandGroup", "Pages: add"), ("AddPagesEx", 1, 210.0, 297.0),
                                          ("EndCommandGroup",)])
        self.assertEqual(result.data["pages"][2]["name"], "Page 3")

    def test_add_names_must_match_count_and_be_valid(self):
        for kwargs in ({"names": ["A", "B"]}, {"count": 2, "names": ["A"]}, {"count": 2, "names": ["A", ""]},
                       {"names": ["a\rb"]}, {"names": ["A"], "name": "A"}):
            self.assertFalse(self.edit("add", **kwargs).success, kwargs)
        self.assertFalse(self.edit("delete", page_index=1, names=["A"]).success)
        self.assertEqual(self.connections, 0)

    def wrap_add(self, change):
        original = self.doc.AddPagesEx

        def add_pages(count, width, height):
            first = original(count, width, height)
            change(self.doc.pages[-count:])
            return first

        self.doc.AddPagesEx = add_pages

    def test_add_with_a_name_that_reads_back_differently_is_undone(self):
        self.wrap_add(lambda new: setattr(new[0], "stored", str.upper))
        result = self.edit("add", count=2, names=["Logo A", "Logo B"])
        self.assertFalse(result.success)
        self.assertIn("page 3 name reads back as 'LOGO A'", result.error)
        self.assertNotIn("page 4", result.error)
        self.assertIn("The edit was undone; the pages are as before", result.error)
        self.assertTrue(result.data["rolled_back"])
        self.assertNotIn("added_page_indices", result.data)
        self.assertEqual((result.data["page_count"], result.data["active_page"]), (2, 1))
        self.assertEqual([page["name"] for page in result.data["pages"]], ["Page 1", "Page 2"])

    def test_add_whose_second_name_is_refused_is_undone_so_a_retry_adds_only_count_pages(self):
        self.wrap_add(lambda new: setattr(new[1], "refuse", True))
        result = self.edit("add", count=2, names=["Logo A", "Logo B"])
        self.assertFalse(result.success)
        self.assertIn("CorelDRAW refused the edit: Invalid name", result.error)
        self.assertTrue(result.data["rolled_back"])
        self.assertEqual([page["name"] for page in result.data["pages"]], ["Page 1", "Page 2"])
        self.assertEqual(self.doc.ActivePage.Index, 1)
        self.assertEqual(self.doc.calls[-2:], [("EndCommandGroup",), ("Undo", 1)])
        self.doc.AddPagesEx = FakeDocument.AddPagesEx.__get__(self.doc)
        retry = self.edit("add", count=2, names=["Logo A", "Logo B"])
        self.assertTrue(retry.success, retry.error)
        self.assertEqual([page["name"] for page in retry.data["pages"]], ["Page 1", "Page 2", "Logo A", "Logo B"])

    def test_an_undo_that_does_not_restore_the_pages_says_so(self):
        self.doc.undo_works = False
        self.wrap_add(lambda new: setattr(new[1], "refuse", True))
        result = self.edit("add", count=2, names=["Logo A", "Logo B"])
        self.assertFalse(result.success)
        self.assertFalse(result.data["rolled_back"])
        self.assertIn("Undo did not restore the pages: before ['Page 1', 'Page 2'], now "
                      "['Page 1', 'Page 2', 'Logo A', 'Page 4']", result.error)
        self.assertEqual(result.data["page_count"], 4)


class EditPagesAddSizeTests(EditPagesTestCase):
    """Added pages take the size and orientation of the page they follow, or the width x height asked for."""

    def landscape(self, *indices):
        for index in indices:
            self.doc.pages[index - 1].SizeWidth, self.doc.pages[index - 1].SizeHeight = 279.4, 215.9

    def sizes(self, result):
        return [(page["width"], page["height"]) for page in result.data["pages"]]

    def test_add_at_the_end_matches_the_last_page(self):
        self.landscape(2)
        result = self.edit("add", count=3)
        self.assertTrue(result.success, result.error)
        self.assertIn(("AddPagesEx", 3, 279.4, 215.9), self.doc.calls)
        self.assertEqual(self.sizes(result)[1:], [(279.4, 215.9)] * 4)
        self.assertNotIn("SetSize", [call[0] for call in self.doc.calls])

    def test_add_after_a_page_matches_that_page(self):
        self.landscape(1)
        result = self.edit("add", page_index=1, count=2, names=["Logo A", "Logo B"])
        self.assertTrue(result.success, result.error)
        self.assertIn(("InsertPagesEx", 2, False, 1, 279.4, 215.9), self.doc.calls)
        self.assertEqual(self.sizes(result), [(279.4, 215.9)] * 3 + [(210.0, 297.0)])
        self.assertEqual(result.data["added_page_indices"], [2, 3])

    def test_add_with_a_size_converts_it_to_the_document_unit(self):
        result = self.edit("add", count=1, width=11, height=8.5, unit="in")
        self.assertTrue(result.success, result.error)
        _, count, width, height = next(call for call in self.doc.calls if call[0] == "AddPagesEx")
        self.assertEqual(count, 1)
        self.assertAlmostEqual(width, 279.4)
        self.assertAlmostEqual(height, 215.9)
        self.assertEqual(self.sizes(result)[0], (210.0, 297.0))

    def test_a_page_added_at_the_default_size_is_resized_to_match(self):
        self.landscape(1, 2)
        self.doc.ex_ignores_size = True
        result = self.edit("add", count=2)
        self.assertTrue(result.success, result.error)
        self.assertEqual([call for call in self.doc.calls if call[0] == "SetSize"],
                         [("SetSize", 3, 279.4, 215.9), ("SetSize", 4, 279.4, 215.9)])
        self.assertEqual(self.sizes(result), [(279.4, 215.9)] * 4)
        self.assertEqual(self.doc.calls[-1], ("EndCommandGroup",))

    def test_a_size_that_will_not_take_is_reported(self):
        self.landscape(1, 2)
        self.doc.ex_ignores_size = True
        self.doc.set_size_works = False
        result = self.edit("add")
        self.assertFalse(result.success)
        self.assertIn("Page sizes differ: page 3 reads back as 215.9 x 279.4, not 279.4 x 215.9 mm", result.error)
        self.assertEqual(result.data["page_count"], 3)  # an unnamed add is not undone

    def test_a_named_add_whose_size_will_not_take_is_undone(self):
        self.landscape(1, 2)
        self.doc.ex_ignores_size = True
        self.doc.set_size_works = False
        result = self.edit("add", names=["Logo A"])
        self.assertFalse(result.success)
        self.assertIn("Page sizes differ", result.error)
        self.assertTrue(result.data["rolled_back"])
        self.assertEqual(result.data["page_count"], 2)
        self.assertNotIn(("Name", 3, "Logo A"), self.doc.calls)

    def test_add_size_needs_width_height_and_unit_together(self):
        for kwargs in ({"width": 11}, {"width": 11, "height": 8.5}, {"unit": "in"}, {"width": 0, "height": 8.5,
                       "unit": "in"}, {"width": 11, "height": 8.5, "unit": "furlong"}):
            result = self.edit("add", **kwargs)
            self.assertFalse(result.success, kwargs)
        self.assertEqual(self.connections, 0)

if __name__ == "__main__":
    unittest.main()
