"""Unit tests for parser (design §3, spec §5).

Covers AC #7 (rowspan account propagation) and the structural-mismatch fail fast
(empty fixture -> ParseError). Uses ONLY synthetic/anonymized fixtures.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from parser import ParseError, RawRow, default_selectors, parse_rows

_FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _read(name: str) -> str:
    return (_FIXTURES / name).read_text(encoding="utf-8")


def test_parse_rows_propagates_rowspan_account_across_children() -> None:
    """AC #7: the rowspan Cuenta cell's account applies to all child rows."""
    html = _read("main_content.html")
    rows = parse_rows(html, default_selectors())

    assert isinstance(rows, list)
    assert len(rows) == 4
    # The three child rows under the first cuenta-cell share the account.
    assert rows[0].account == "Cuenta Demo Uno"
    assert rows[1].account == "Cuenta Demo Uno"
    assert rows[2].account == "Cuenta Demo Uno"
    assert rows[3].account == "Cuenta Demo Dos"


def test_parse_rows_fields_per_child_record() -> None:
    """Each child row yields a full RawRow with the expected per-metric cell text."""
    rows = parse_rows(_read("main_content.html"), default_selectors())

    row0 = rows[0]
    assert isinstance(row0, RawRow)
    assert row0.campaign == "Campaña Alfa"
    # Real markup carries MIXED currency in the COSTE/RESULT column by cell:
    # Campaña Alfa is a USD row, Campaña Gamma (row 2) is a PEN row.
    assert row0.cost_result_usd_text == "$ 3,80"
    assert row0.cost_result_pen_text is None
    assert row0.roas_text == "1,45"
    assert row0.status == "estado-activo"
    # raw HTML preserved for auditability.
    assert "Campaña Alfa" in row0.raw

    # PEN cost cell is routed by its own "S/" symbol, not by the column.
    assert rows[2].cost_result_pen_text == "S/ 12,34"
    assert rows[2].cost_result_usd_text is None

    # ROAS roas-bajo marker classified as low (status unaffected).
    assert rows[2].status == "estado-inactivo"
    assert "roas-bajo" in rows[2].raw


def test_parse_rows_detects_status_classes() -> None:
    rows = parse_rows(_read("main_content.html"), default_selectors())
    states = [r.status for r in rows]
    assert states[0] == "estado-activo"
    assert states[1] == "estado-activo"
    assert states[2] == "estado-inactivo"
    assert states[3] == "estado-activo"


def test_parse_rows_empty_fragment_raises_parse_error() -> None:
    """Structural mismatch fail fast: empty fixture must raise ParseError."""
    with pytest.raises(ParseError):
        parse_rows(_read("main_content_empty.html"), default_selectors())


def test_parse_rows_no_header_raises_parse_error() -> None:
    """A table without a header row must raise ParseError (fail fast)."""
    html = "<table><tr><td>a</td><td>b</td></tr></table>"
    with pytest.raises(ParseError):
        parse_rows(html, default_selectors())


def test_default_selectors_returns_contract_defaults() -> None:
    sel = default_selectors()
    assert sel.table_css == "table"
    assert sel.header_cell == "th"
    assert sel.account_cell == "td.cuenta-cell"
    assert sel.estado_cell == "td.estado-cell"
    assert sel.roas_low_marker == "roas-bajo"
