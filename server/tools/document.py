"""Document management: list, open, create, save and close exact documents; edit pages."""

import ntpath
import os
import unicodedata
from typing import Literal

from core.connection import error_text, get_connection
from core.models import ToolResult
from core.results import respond
from core.targets import (
    Target,
    activate_document,
    call_on_active,
    describe,
    document_identity,
    find_documents,
    is_active,
    normalize_path,
    open_documents,
    resolve_document,
    resolve_page,
    save_as,
)
from core.units import MILLIMETER, convert, unit_code, unit_name

_TOLERANCE_IN = 1e-4


def _layer_entry(layer):
    return {
        "name": layer.Name, "master": bool(layer.Master), "special": bool(layer.IsSpecialLayer),
        "visible": bool(layer.Visible), "printable": bool(layer.Printable), "editable": bool(layer.Editable),
        "shape_count": layer.Shapes.Count,
    }


def _pages(doc, detail=False):
    pages = []
    for index in range(1, doc.Pages.Count + 1):
        page = doc.Pages(index)
        entry = {"index": index, "name": page.Name, "width": page.SizeWidth, "height": page.SizeHeight}
        if detail:
            entry["layers"] = [_layer_entry(layer) for layer in page.AllLayers]
        pages.append(entry)
    return pages


def _document_entry(app, doc, detail=False):
    return {
        "document_path": document_identity(doc), "title": doc.Title, "saved": bool(doc.FullFileName),
        "dirty": bool(doc.Dirty), "unit": unit_name(doc.Unit), "page_count": doc.Pages.Count,
        "active": is_active(app, doc), "active_page": doc.ActivePage.Index, "pages": _pages(doc, detail),
    }


def list_documents(detail: bool = False) -> ToolResult:
    """List open documents: document_path (pass it to other tools), title, saved, dirty, unit, page_count,
    active, active_page and page sizes in that unit. detail=True adds each page's layers (list_layers has more).
    """
    conn = get_connection()

    def run():
        app = conn.app
        documents = [_document_entry(app, doc, detail) for doc in open_documents(app)]
        active = next((entry["document_path"] for entry in documents if entry["active"]), None)
        return {"active_document_path": active, "documents": documents}

    return respond(conn.read_call(run))


def open_document(path: str, activate: bool = True) -> ToolResult:
    """Open an absolute .cdr path, or start an unsaved document from a .cdt template. Never changes the unit.

    An open .cdr is returned as is (already_open). activate=False keeps the active document. Returns the
    list_documents entry.
    """
    conn = get_connection()

    def run():
        app = conn.app
        if not ntpath.isabs(path):
            raise ValueError("path must be an absolute Windows path")
        extension = ntpath.splitext(path)[1].lower()
        if extension not in (".cdr", ".cdt"):
            raise ValueError("path must be a .cdr drawing or a .cdt template")
        if not os.path.isfile(path):
            raise FileNotFoundError(f"File not found: {path}")
        previous = app.ActiveDocument
        existing = find_documents(app, path) if extension == ".cdr" else []
        if len(existing) > 1:
            raise ValueError(f"{path!r} is open {len(existing)} times; close the duplicates first")
        if existing:
            doc = existing[0]
        elif extension == ".cdt":
            doc = app.CreateDocumentFromTemplate(path)
        else:
            doc = app.OpenDocument(path)
        if activate:
            activate_document(app, doc)
        elif previous is not None and not is_active(app, previous):
            activate_document(app, previous)
        return {"already_open": bool(existing), "source_path": path, **_document_entry(app, doc)}

    return respond(conn.safe_call(run), source_path=path)


def _file_state(path):
    try:
        stat = os.stat(path)
        return stat.st_size, stat.st_mtime_ns
    except OSError:
        return None


def _save_as(app, doc, save_as_path, overwrite):
    """SaveAs with options, refusing to clobber files or other open documents. Returns the prior file state."""
    if not ntpath.isabs(save_as_path) or ntpath.splitext(save_as_path)[1].lower() != ".cdr":
        raise ValueError("save_as_path must be an absolute .cdr path")
    if not os.path.isdir(ntpath.dirname(save_as_path)):
        raise ValueError(f"The folder does not exist: {ntpath.dirname(save_as_path)}")
    current = doc.FullFileName
    same_file = bool(current) and normalize_path(current) == normalize_path(save_as_path)
    if not same_file and find_documents(app, save_as_path):
        raise ValueError(f"Another open document uses {save_as_path!r}; close it first")
    before = _file_state(save_as_path)
    if before is not None and not same_file and not overwrite:
        raise ValueError(f"{save_as_path!r} already exists; pass overwrite=True to replace it")
    if same_file:
        doc.Save()
    else:
        save_as(app, doc, save_as_path)
    return before


def _verify_saved(doc, path, before, data):
    after = _file_state(path)
    problems = []
    if after is None or after[0] <= 0:
        problems.append("the file is missing or empty")
    elif before is not None and after[1] == before[1]:
        problems.append("the file was not rewritten")
    if normalize_path(doc.FullFileName or "") != normalize_path(path):
        problems.append(f"the document now refers to {doc.FullFileName!r}")
    if doc.Dirty:
        problems.append("the document still has unsaved changes")
    data.update(bytes=after[0] if after else 0)
    if problems:
        data["verification_error"] = f"Save verification failed: {'; '.join(problems)}"
    return data


def save_document(document_path: str, save_as_path: str | None = None, overwrite: bool = False) -> ToolResult:
    """Save a document in place, or to save_as_path (absolute .cdr), which it then refers to.

    An existing file needs overwrite=True; a path open in another document is refused. Verifies the file, the
    document's path and its clean state.
    """
    conn = get_connection()

    def run():
        app = conn.app
        target = resolve_document(app, document_path)
        doc = target.doc
        destination = save_as_path or doc.FullFileName
        if not destination:
            raise ValueError("This document has never been saved; pass save_as_path")
        before = _save_as(app, doc, destination, overwrite)
        data = {"previous_path": target.path, "saved_path": destination, "overwrote": before is not None,
                **describe(Target(doc, document_identity(doc)))}
        return _verify_saved(doc, destination, before, data)

    return respond(conn.safe_call(run), document_path=document_path)


def close_document(document_path: str, discard_changes: bool = False) -> ToolResult:
    """Close exactly this document without a prompt. Unsaved changes are refused unless discard_changes=True."""
    conn = get_connection()

    def run():
        app = conn.app
        target = resolve_document(app, document_path)
        doc = target.doc
        dirty = bool(doc.Dirty)
        if dirty and not discard_changes:
            raise ValueError(f"{target.path!r} has unsaved changes; save it or pass discard_changes=True")
        if dirty:
            doc.Dirty = False
        doc.Close()
        remaining = [document_identity(other) for other in open_documents(app)]
        data = {"closed_path": target.path, "discarded_changes": dirty, "open_documents": remaining}
        if find_documents(app, target.path):
            data["verification_error"] = "The document is still open after Close"
        return data

    return respond(conn.safe_call(run), document_path=document_path)


def create_document(width: float, height: float, unit: str = "mm", save_as_path: str | None = None) -> ToolResult:
    """Create a one-page document and make it active. unit (in, mm, cm, pt) is its unit and the page size unit.

    save_as_path (a new absolute .cdr) saves it at once; otherwise its document_path is its title.
    """
    conn = get_connection()
    try:
        code = unit_code(unit)
    except ValueError as exc:
        return ToolResult.fail(str(exc))
    if not (width > 0 and height > 0):
        return ToolResult.fail("width and height must be positive")

    def run():
        app = conn.app
        doc = app.CreateDocument()
        try:
            # A brand-new document takes the requested unit; no existing document is changed.
            doc.Unit = code
            doc.ActivePage.SetSize(width, height)
            data = {}
            if save_as_path:
                before = _save_as(app, doc, save_as_path, overwrite=False)
                _verify_saved(doc, save_as_path, before, data)
                if "verification_error" in data:
                    raise RuntimeError(data["verification_error"])
        except Exception:
            doc.Dirty = False
            doc.Close()
            raise
        return {**_document_entry(app, doc), **data}

    return respond(conn.safe_call(run))


_PAGE_ACTIONS = ("add", "delete", "resize", "activate", "rename")
# CorelDRAW documents no limit for Page.Name; 255 keeps names readable in the page tabs and in every file format.
_PAGE_NAME_MAX = 255


def page_name(value) -> str:
    """A page name with surrounding spaces trimmed; raises ValueError when it has control characters (checked
    before trimming), or is empty or too long."""
    if not isinstance(value, str):
        raise ValueError("A page name must be a string")
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise ValueError(f"A page name must not contain control characters (tab, newline...): {value!r}")
    name = value.strip(" ")
    if not name:
        raise ValueError("A page name must not be empty")
    if len(name) > _PAGE_NAME_MAX:
        raise ValueError(f"A page name must be at most {_PAGE_NAME_MAX} characters ({len(name)} given)")
    return name


def _set_page_name(page, name):
    """Set a page's name and read it back; returns the read-back mismatch, or None."""
    page.Name = name
    actual = page.Name
    return None if actual == name else f"page {page.Index} name reads back as {actual!r}, not {name!r}"


def _page_names(doc):
    return [doc.Pages(index).Name for index in range(1, doc.Pages.Count + 1)]


def _roll_back(doc, before, active_before, problem):
    """Undo a failed naming edit (its command group is closed) and check the pages are as before.

    Undo runs only when the pages changed, so an edit that changed nothing never undoes an earlier step.
    Returns (rolled_back, message).
    """
    if _page_names(doc) == before:
        return True, f"{problem}. Nothing changed"
    doc.Undo(1)
    after = _page_names(doc)
    if active_before <= doc.Pages.Count and doc.ActivePage.Index != active_before:
        doc.Pages(active_before).Activate()
    if after == before:
        return True, f"{problem}. The edit was undone; the pages are as before"
    return False, (f"{problem}. Undo did not restore the pages: before {before}, now {after}; inspect them and "
                   "call undo if needed")


def _match_page_sizes(doc, indices, size, app):
    """Give each page ``size`` (document units), calling SetSize where its size reads back differently (it also sets
    the orientation); returns the pages whose size still differs."""
    tolerance = convert(_TOLERANCE_IN, "in", doc.Unit, app)

    def differs(page):
        return abs(page.SizeWidth - size[0]) > tolerance or abs(page.SizeHeight - size[1]) > tolerance

    problems = []
    for index in indices:
        page = doc.Pages(index)
        if differs(page):
            page.SetSize(*size)
            if differs(page):
                problems.append(f"page {index} reads back as {page.SizeWidth} x {page.SizeHeight}, not "
                                f"{size[0]} x {size[1]} {unit_name(doc.Unit)}")
    return problems


def edit_pages(
    document_path: str,
    action: Literal["add", "delete", "resize", "activate", "rename"],
    page_index: int | None = None,
    count: int = 1,
    width: float | None = None,
    height: float | None = None,
    unit: str | None = None,
    name: str | None = None,
    names: list[str] | None = None,
) -> ToolResult:
    """Add, delete, resize, activate or rename pages; never changes the document unit. Returns every page's
    index, name and size.

    add: count (1-100) pages at the end, or after page_index, sized like the page they follow (width x height in
    unit to choose); names (optional, count entries) names them.
    delete: page_index (not the only page). resize: page_index to width x height in unit. activate: make
    page_index active. rename: page_index to name. Names: 1-255 characters, no control characters, spaces
    trimmed. Edits are one undo step; a failed rename or named add is undone.
    """
    if action not in _PAGE_ACTIONS:
        return ToolResult.fail(f"action must be one of {', '.join(_PAGE_ACTIONS)}")
    if action in ("delete", "resize", "activate", "rename") and page_index is None:
        return ToolResult.fail(f"action={action} needs page_index")
    if action == "add" and not 1 <= count <= 100:
        return ToolResult.fail("count must be between 1 and 100")
    sized = action == "resize" or (action == "add" and (width, height, unit) != (None, None, None))
    if sized:
        if width is None or height is None or unit is None or not (width > 0 and height > 0):
            return ToolResult.fail(f"{action} needs positive width and height and a unit"
                                   + (" (or none of them, to match the page they follow)" if action == "add" else ""))
        try:
            unit_code(unit)
        except ValueError as exc:
            return ToolResult.fail(str(exc))
    if name is not None and action != "rename":
        return ToolResult.fail("name is for action=rename; use names to name pages you add")
    if names is not None and action != "add":
        return ToolResult.fail("names is for action=add; use action=rename with name for an existing page")
    try:
        if action == "rename":
            if name is None:
                return ToolResult.fail("action=rename needs name")
            name = page_name(name)
        if names is not None:
            if not isinstance(names, list) or len(names) != count:
                return ToolResult.fail(f"names must list exactly count ({count}) names")
            names = [page_name(value) for value in names]
    except ValueError as exc:
        return ToolResult.fail(str(exc))
    conn = get_connection()

    def run():
        app = conn.app
        # Page edits are undoable, and CorelDRAW's Undo follows the active document, so activate it.
        target = resolve_document(app, document_path, activate=True)
        doc = target.doc
        page = resolve_page(doc, page_index) if page_index is not None else None
        before_count = doc.Pages.Count
        active_before = doc.ActivePage.Index
        data = {}
        if action == "activate":
            page.Activate()
            if doc.ActivePage.Index != page_index:
                data["verification_error"] = f"CorelDRAW did not activate page {page_index}"
        else:
            naming = action == "rename" or bool(names)
            before_names = _page_names(doc) if naming else None
            problem = None
            doc.BeginCommandGroup(f"Pages: {action}")
            try:
                if action == "add":
                    # AddPages/InsertPages use the document's default page size, not the neighbouring page's, so a
                    # landscape page gets portrait neighbours; the Ex forms take the size (in document units).
                    doc_unit = doc.Unit
                    if sized:
                        size = (convert(width, unit, doc_unit, app), convert(height, unit, doc_unit, app))
                    else:
                        reference = page or doc.Pages(before_count)
                        size = (reference.SizeWidth, reference.SizeHeight)
                    first = (doc.InsertPagesEx(count, False, page_index, *size) if page
                             else doc.AddPagesEx(count, *size))
                    data["added_page_indices"] = list(range(first.Index, first.Index + count))
                    if doc.Pages.Count != before_count + count:
                        problem = "The page count did not grow by count"
                    elif problems := _match_page_sizes(doc, data["added_page_indices"], size, app):
                        problem = f"Page sizes differ: {'; '.join(problems)}"
                    elif names:
                        problems = [_set_page_name(doc.Pages(index), new_name)
                                    for index, new_name in zip(data["added_page_indices"], names, strict=True)]
                        if problems := [problem for problem in problems if problem]:
                            problem = f"Page names differ: {'; '.join(problems)}"
                    # Adding pages activates the new page; keep the page that was active.
                    shifted = active_before + count if page and active_before > page_index else active_before
                    if doc.ActivePage.Index != shifted:
                        doc.Pages(shifted).Activate()
                elif action == "delete":
                    if before_count <= 1:
                        raise ValueError("Cannot delete the only page")
                    page.Delete()
                    if doc.Pages.Count != before_count - 1:
                        problem = "The page count did not shrink by one"
                elif action == "rename":
                    data["previous_name"] = page.Name
                    if problem := _set_page_name(page, name):
                        problem = f"Page name differs: {problem}"
                else:
                    doc_unit = doc.Unit
                    page.SetSize(convert(width, unit, doc_unit, app), convert(height, unit, doc_unit, app))
                    actual = (convert(page.SizeWidth, doc_unit, unit, app), convert(page.SizeHeight, doc_unit, unit, app))
                    data["requested"] = {"width": width, "height": height, "unit": unit}
                    tolerance = convert(_TOLERANCE_IN, "in", unit)
                    if abs(actual[0] - width) > tolerance or abs(actual[1] - height) > tolerance:
                        problem = f"The page size reads back as {actual[0]} x {actual[1]} {unit}"
            except Exception as exc:
                if not naming:
                    raise
                problem = f"CorelDRAW refused the edit: {error_text(exc)}"
            finally:
                doc.EndCommandGroup()
            if problem and naming:
                data.pop("added_page_indices", None)
                data["rolled_back"], problem = _roll_back(doc, before_names, active_before, problem)
            if problem:
                data["verification_error"] = problem
        return {
            "action": action, **describe(target), **data, "page_count": doc.Pages.Count,
            "active_page": doc.ActivePage.Index, "pages": _pages(doc),
        }

    return respond(conn.safe_call(run), document_path=document_path, page_index=page_index)


def add_guideline(document_path: str, position: float, orientation: str = "horizontal") -> ToolResult:
    """Add a horizontal or vertical guideline at position (mm) on the active page; document_path must be active."""
    conn = get_connection()
    orientation_lower = orientation.lower()
    if orientation_lower not in ("horizontal", "vertical"):
        return ToolResult.fail("orientation must be horizontal or vertical")

    def _add():
        doc = conn.app.ActiveDocument
        page = doc.ActivePage
        offset = convert(position, MILLIMETER, doc.Unit, conn.app)
        try:
            if orientation_lower == "horizontal":
                guide = page.ActiveLayer.CreateGuide(0, offset, page.SizeWidth, offset)
            else:
                guide = page.ActiveLayer.CreateGuide(offset, 0, offset, page.SizeHeight)
        except Exception:
            try:
                guides = page.Guides
                guide = guides.Add(offset, 0) if orientation_lower == "horizontal" else guides.Add(offset, 90)
            except Exception:
                raise RuntimeError(f"Could not add a {orientation_lower} guideline") from None

        data = {"position_mm": position, "orientation": orientation_lower, "page_index": page.Index}
        try:
            data["shape_id"] = str(guide.StaticID)
        except Exception as exc:  # the Guides.Add fallback may return a guide without a StaticID
            data.update(shape_id=None, shape_id_error=error_text(exc))
        return data

    return respond(call_on_active(conn, document_path, _add), f"Added a {orientation_lower} guideline at "
                   f"{position} mm", document_path=document_path)
