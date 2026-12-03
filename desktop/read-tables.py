"""Inspect the active window's documents, tables and focused editor through AT-SPI."""

import hashlib
import json
import subprocess
import sys

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, Gio, GLib  # noqa: E402

TABLE_ROLES = {"table", "tree table"}


def active_window():
    return int(subprocess.check_output(["xdotool", "getactivewindow"], text=True))


def is_document(role):
    return role.startswith("document ")


def walk(node, remaining, *, stop_at_document=False, depth=0):
    if not node or depth > 32 or remaining[0] <= 0:
        return
    remaining[0] -= 1
    role = node.get_role_name()
    if role in {"password text", "terminal", "menu", "menu bar", "tool bar"} or (
        is_document(role) and not node.get_state_set().contains(Atspi.StateType.SHOWING)
    ):
        return
    yield node, role
    if role in TABLE_ROLES or role in {"entry", "text"} or (stop_at_document and is_document(role)):
        return
    for idx in range(min(node.get_child_count(), 128)):
        yield from walk(
            node.get_child_at_index(idx),
            remaining,
            stop_at_document=stop_at_document,
            depth=depth + 1,
        )


def editor_id(node, role):
    if role not in {"text", "entry", "paragraph"}:
        return None
    state = node.get_state_set()
    if (
        all(
            state.contains(flag)
            for flag in (
                Atspi.StateType.FOCUSED,
                Atspi.StateType.EDITABLE,
                Atspi.StateType.MULTI_LINE,
                Atspi.StateType.ENABLED,
                Atspi.StateType.SHOWING,
            )
        )
        and "EditableText" in node.get_interfaces()
    ):
        return f"{node.get_process_id()}:{node.path}"
    return None


def cell_text(node, budget, depth=0):
    # Some toolkits give the cell a coordinate as its accessible name and
    # expose its value through a child paragraph. Prefer the displayed text.
    if budget[0] <= 0 or depth > 8 or node.get_role_name() in {"password text", "terminal"}:
        return None
    budget[0] -= 1
    interfaces = node.get_interfaces()
    if "Text" in interfaces:
        length = Atspi.Text.get_character_count(node)
        if not 0 <= length <= 256:
            return None
        value = Atspi.Text.get_text(node, 0, length) or ""
        if "\ufffc" not in value:
            return value
        # A composite accessible name includes inline text around embedded objects.
        if label := node.get_name():
            return label
    count = node.get_child_count()
    if count > budget[0]:
        return None
    if not count:
        return node.get_name() or ""
    parts = []
    for i in range(count):
        child = node.get_child_at_index(i)
        value = cell_text(child, budget, depth + 1) if child else None
        if value is None:
            return None
        if value:
            parts.append(value)
    return " ".join(parts)


def read_table(node):
    if "Table" not in node.get_interfaces():
        return None
    rows, cols = node.get_n_rows(), node.get_n_columns()
    if not (1 <= rows <= 256 and 0 < cols <= 32 and rows * cols <= 2048):
        return None
    data = []
    has_headers = False
    for r in range(rows):
        row = []
        for c in range(cols):
            cell = node.get_accessible_at(r, c)
            if cell is None:
                return None
            if r == 0 and cell.get_role_name() in {"column header", "table column header"}:
                has_headers = True
            value = cell_text(cell, [32])
            if value is None or len(value) > 256:
                return None
            row.append(value)
        data.append(row)
    if not has_headers:
        data.insert(0, [f"c{i + 1}" for i in range(cols)])
    return data


def paragraph(node, role):
    if role not in {"heading", "paragraph", "list item", "static", "text"}:
        return "", False
    interfaces = node.get_interfaces()
    if node.get_state_set().contains(Atspi.StateType.EDITABLE) or (
        role == "text" and "EditableText" in interfaces
    ):
        return "", False
    value = node.get_name() or ""
    clipped = False
    if "Text" in interfaces:
        length = Atspi.Text.get_character_count(node)
        value = Atspi.Text.get_text(node, 0, min(6000, length)) or value
        clipped = length > 6000
    return value.replace("\ufffc", " ").strip(), clipped


def inspect_frame(frame, pid, xid, editor_only):
    remaining = [1200]
    outer = list(walk(frame, remaining, stop_at_document=True))
    documents = [node for node, role in outer if is_document(role)]
    if len(documents) > 1:
        return {}
    document = next(iter(documents), None)
    # The document may include rows outside the viewport. Native tables outside
    # a document are eligible only when explicitly showing in the active frame.
    content = walk(document, remaining) if document else outer
    tables, paragraphs = [], []
    editors = set()
    chars = 0
    clipped = False
    for node, role in content:
        if is_document(role) and node != document:
            return {}  # Multiple visible documents make source attribution ambiguous.
        if token := editor_id(node, role):
            editors.add(token)
        if editor_only:
            continue
        if (
            role in TABLE_ROLES
            and len(tables) < 8
            and (document or node.get_state_set().contains(Atspi.StateType.SHOWING))
            and (table := read_table(node))
        ):
            tables.append(table)
        if document:
            value, truncated = paragraph(node, role)
            clipped |= truncated
            if value and (not paragraphs or paragraphs[-1] != value):
                if chars + len(value) <= 48000 and len(paragraphs) < 400 and len(value) <= 6000:
                    paragraphs.append(value)
                    chars += len(value)
                else:
                    clipped = True
    frame.clear_cache()
    if active_window() != xid or not frame.get_state_set().contains(Atspi.StateType.ACTIVE):
        return {}
    if document:
        document.clear_cache()
        if not document.get_state_set().contains(Atspi.StateType.SHOWING):
            return {}
    snapshot = {}
    if len(editors) == 1:
        snapshot["editor"] = editors.pop()
    if paragraphs or tables:
        uri = (
            document.get_document_attribute_value("DocURL")
            if document and "Document" in document.get_interfaces()
            else None
        )
        identity = uri or f"{pid}/{xid}/{frame.get_name()}/{document.path if document else ''}"
        snapshot.update(
            document=hashlib.sha256(identity.encode()).hexdigest(),
            tables=tables,
            paragraphs=paragraphs,
            clipped=clipped or remaining[0] == 0,
        )
    return snapshot


def inspect_window(pid, xid, editor_only=False):
    if active_window() != xid:
        return {}
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    bus.call_sync(
        "org.a11y.Bus",
        "/org/a11y/bus",
        "org.freedesktop.DBus.Properties",
        "Set",
        GLib.Variant("(ssv)", ("org.a11y.Status", "ScreenReaderEnabled", GLib.Variant("b", True))),
        None,
        0,
        1000,
        None,
    )
    desktop = Atspi.get_desktop(0)
    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        if app.get_process_id() != pid:
            continue
        for j in range(app.get_child_count()):
            frame = app.get_child_at_index(j)
            if frame.get_state_set().contains(Atspi.StateType.ACTIVE):
                return inspect_frame(frame, pid, xid, editor_only)
    return {}


if __name__ == "__main__":
    print(
        json.dumps(
            inspect_window(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3:] == ["editor"]),
            ensure_ascii=False,
        )
    )
