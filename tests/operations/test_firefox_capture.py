import runpy
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ai_desktop_agent.vm.table_memory import TableMemory


@pytest.fixture
def capture(monkeypatch):
    gi = MagicMock()
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", gi.repository)
    helper = Path(__file__).resolve().parents[2] / "desktop" / "read-tables.py"
    inspect_window = runpy.run_path(str(helper))["inspect_window"]
    monkeypatch.setitem(inspect_window.__globals__, "active_window", lambda: 42)
    desktop = gi.repository.Atspi.get_desktop.return_value
    app = desktop.get_child_at_index.return_value
    app.get_process_id.return_value = 7
    frame = app.get_child_at_index.return_value
    frame.get_role_name.return_value = "frame"
    document = frame.get_child_at_index.return_value
    document.get_role_name.return_value = "document web"
    document.get_interfaces.return_value = ["Document"]
    document.get_document_attribute_value.return_value = "https://example.org/jobs"
    frame.get_child_count.return_value = app.get_child_count.return_value = 1
    desktop.get_child_count.return_value = 1

    def snapshot(nodes):
        document.get_child_count.return_value = len(nodes)
        document.get_child_at_index.side_effect = nodes.__getitem__
        return inspect_window(7, 42)

    return snapshot


def table(*values, header=True):
    node = MagicMock()
    node.get_role_name.return_value = "table"
    node.get_interfaces.return_value = ["Table"]
    node.get_n_rows.return_value = len(values)
    node.get_n_columns.return_value = 1
    cells = []
    for index, value in enumerate(values):
        cell = MagicMock()
        cell.get_role_name.return_value = "column header" if header and index == 0 else "table cell"
        cell.get_child_count.return_value = 0
        cell.get_name.return_value = value
        cells.append(cell)
    node.get_accessible_at.side_effect = lambda r, c: cells[r]
    return node


def test_refreshing_an_emptied_table_invalidates_previous_totals(capture):
    memory = TableMemory()
    for values in [("Qty", "3"), ("Qty",)]:
        snapshot = capture([table(*values)])
        memory.remember("Orders", snapshot["tables"], document=snapshot["document"])
        if len(values) == 2:
            memory.query("select count(*) from t1")
    assert memory.select("select count(*) from t1") == [[0]]
    assert not memory.queries


def test_single_row_without_column_headers_is_queryable(capture):
    snapshot = capture([table("one", header=False)])
    assert snapshot["tables"] == [[["c1"], ["one"]]]


def test_text_after_the_table_limit_remains_searchable(capture):
    paragraph = MagicMock()
    paragraph.get_role_name.return_value = "paragraph"
    paragraph.get_child_count.return_value = 0
    paragraph.get_state_set.return_value.contains.return_value = False
    paragraph.get_interfaces.return_value = []
    paragraph.get_name.return_value = "Delivery is due Friday."
    snapshot = capture([table("Product", "Item")] * 9 + [paragraph])
    assert len(snapshot["tables"]) == 8
    assert snapshot["paragraphs"] == ["Delivery is due Friday."]


def test_password_and_background_document_are_excluded_from_capture(capture):
    nodes = []
    for role in ("password text", "document text"):
        node = MagicMock()
        node.get_role_name.return_value = role
        node.get_state_set.return_value.contains.return_value = False
        node.get_child_count.return_value = 1
        node.get_child_at_index.return_value = table("private")
        nodes.append(node)
    assert capture(nodes) == {}
    for node in nodes:
        node.get_child_at_index.assert_not_called()


def test_visible_embedded_document_is_not_attributed_to_its_parent(capture):
    child = MagicMock()
    child.get_role_name.return_value = "document frame"
    child.get_child_count.return_value = 1
    child.get_child_at_index.return_value = table("another source")
    assert capture([table("outer"), child]) == {}
