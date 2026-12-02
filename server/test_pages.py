"""edit_pages page naming: validation, the COM calls made, read-back verification and the result (no CorelDRAW needed)."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.targets import Target
from tools import document


class FakePage:
    """A CorelDRAW Page: Name is read/write; ``stored`` changes what a written name reads back as."""

    def __init__(self, doc, name, stored=None):
        self.doc = doc
        self._name = name
        self.stored = stored
        self.SizeWidth = 210.0
        self.SizeHeight = 297.0

    @property
    def Index(self):  # noqa: N802 (the COM property)
        return self.doc.pages.index(self) + 1

    @property
    def Name(self):  # noqa: N802 (the COM property)
        return self._name

    @Name.setter
    def Name(self, value):  # noqa: N802 (the COM property)
        self.doc.calls.append(("Name", self.Index, value))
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

    @property
    def ActivePage(self):  # noqa: N802 (the COM property)
        return self.active

    def BeginCommandGroup(self, name):  # noqa: N802 (the COM method)
        self.calls.append(("BeginCommandGroup", name))

    def EndCommandGroup(self):  # noqa: N802 (the COM method)
        self.calls.append(("EndCommandGroup",))

    def AddPages(self, count):  # noqa: N802 (the COM method)
        self.calls.append(("AddPages", count))
        new = [FakePage(self, f"Page {len(self.pages) + offset + 1}") for offset in range(count)]
        self.pages.extend(new)
        self.active = new[0]
        return new[0]

    def InsertPages(self, count, before, index):  # noqa: N802 (the COM method)
        self.calls.append(("InsertPages", count, before, index))
        new = [FakePage(self, f"Inserted {offset + 1}") for offset in range(count)]
        self.pages[index:index] = new
        self.active = new[0]
        return new[0]


class EditPagesNamingTests(unittest.TestCase):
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

    def test_page_name_validation(self):
        self.assertEqual(document.page_name("  Logo A · PC54 \u3000"), "Logo A · PC54")
        self.assertEqual(document.page_name("x" * 255), "x" * 255)
        for bad in ("", "   ", "x" * 256, "Logo\nA", "Logo\tA", "Logo\x00A", "\x7f", None, 3):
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

    def test_rename_fails_when_the_name_reads_back_differently(self):
        self.doc.pages[0].stored = lambda value: value[:4]  # e.g. CorelDRAW shortening the name
        result = self.edit("rename", page_index=1, name="Logo B · PC61")
        self.assertFalse(result.success)
        self.assertIn("reads back as 'Logo'", result.error)
        self.assertEqual(result.data["pages"][0]["name"], "Logo")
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
        self.assertEqual(self.doc.calls, [("BeginCommandGroup", "Pages: add"), ("AddPages", 2),
                                          ("Name", 3, "Logo A · PC54"), ("Name", 4, "Logo B · PC61"),
                                          ("EndCommandGroup",)])
        self.assertEqual(result.data["added_page_indices"], [3, 4])
        self.assertEqual([page["name"] for page in result.data["pages"]],
                         ["Page 1", "Page 2", "Logo A · PC54", "Logo B · PC61"])
        self.assertEqual(result.data["active_page"], 1)

    def test_add_after_a_page_names_the_inserted_pages(self):
        result = self.edit("add", page_index=1, count=1, names=["Logo A"])
        self.assertTrue(result.success, result.error)
        self.assertIn(("InsertPages", 1, False, 1), self.doc.calls)
        self.assertEqual([page["name"] for page in result.data["pages"]], ["Page 1", "Logo A", "Page 2"])

    def test_add_without_names_is_unchanged(self):
        result = self.edit("add")
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.doc.calls, [("BeginCommandGroup", "Pages: add"), ("AddPages", 1), ("EndCommandGroup",)])
        self.assertEqual(result.data["pages"][2]["name"], "Page 3")

    def test_add_names_must_match_count_and_be_valid(self):
        for kwargs in ({"names": ["A", "B"]}, {"count": 2, "names": ["A"]}, {"count": 2, "names": ["A", ""]},
                       {"names": ["a\rb"]}, {"names": ["A"], "name": "A"}):
            self.assertFalse(self.edit("add", **kwargs).success, kwargs)
        self.assertFalse(self.edit("delete", page_index=1, names=["A"]).success)
        self.assertEqual(self.connections, 0)

    def test_add_reports_a_name_that_reads_back_differently(self):
        original = self.doc.AddPages

        def add_pages(count):
            first = original(count)
            first.stored = str.upper
            return first

        self.doc.AddPages = add_pages
        result = self.edit("add", count=2, names=["Logo A", "Logo B"])
        self.assertFalse(result.success)
        self.assertIn("page 3 name reads back as 'LOGO A'", result.error)
        self.assertNotIn("page 4", result.error)
        self.assertEqual(result.data["added_page_indices"], [3, 4])


if __name__ == "__main__":
    unittest.main()
