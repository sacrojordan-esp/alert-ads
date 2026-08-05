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
    # Real markup carries MIXED currency in the FACEBOOK C/R column by cell:
    # Campaña Alfa is a USD row, Campaña Gamma (row 2) is a PEN row.
    assert row0.cost_result_usd_text == "$ 3,80"
    assert row0.cost_result_pen_text is None
    # The Importe column (rowspan-2 header cell) maps to importe_text.
    assert row0.importe_text == "$ 11,40"
    assert row0.roas_text == "1,45"
    assert row0.status == "estado-activo"
    # raw HTML preserved for auditability.
    assert "Campaña Alfa" in row0.raw

    # PEN cost cell is routed by its own "S/" symbol, not by the column.
    assert rows[2].cost_result_pen_text == "S/ 12,34"
    assert rows[2].cost_result_usd_text is None
    assert rows[2].importe_text == "S/ 86,38"

    # The "inactive-row" marker (row-level OFF signal) is what drives status now.
    assert rows[2].status == "estado-inactivo"
    assert "inactive-row" in rows[2].raw
    # ROAS roas-bajo marker classified as low (status unaffected).
    assert "roas-bajo" in rows[2].raw


def test_parse_rows_detects_status_classes() -> None:
    rows = parse_rows(_read("main_content.html"), default_selectors())
    states = [r.status for r in rows]
    assert states[0] == "estado-activo"
    assert states[1] == "estado-activo"
    assert states[2] == "estado-inactivo"
    assert states[3] == "estado-activo"


def test_parse_rows_fb_cr_mapped_shopify_cr_ignored() -> None:
    """Two-level header: the C/R under FACEBOOK is the cost/result column.

    The C/R sub-column under SHOPIFY (grid col 5) is a different derived metric and
    must NOT be read into cost_result, even when its cell carries a value.
    """
    html = """
    <table>
      <thead>
        <tr>
          <th rowspan="2">Campaña-</th>
          <th rowspan="2">Cuenta</th>
          <th class="th-fb" colspan="2">FACEBOOK</th>
          <th class="th-shopify" colspan="2">SHOPIFY</th>
          <th rowspan="2">Importe</th>
          <th rowspan="2">ROAS</th>
        </tr>
        <tr>
          <th class="th-fb">RESULT</th>
          <th class="th-fb">C/R</th>
          <th class="th-shopify">RESULT</th>
          <th class="th-shopify">C/R</th>
        </tr>
      </thead>
      <tbody>
        <tr>
          <td>Campaña U</td>
          <td class="cuenta-cell">Cuenta Demo</td>
          <td>9,99</td>
          <td>$ 4,52</td>
          <td>SHOPIFY-RESULT</td>
          <td>SHOPIFY-CR</td>
          <td>$ 13,57</td>
          <td>8,75</td>
        </tr>
      </tbody>
    </table>
    """
    rows = parse_rows(html, default_selectors())
    assert len(rows) == 1
    # FACEBOOK C/R routed by its cell symbol into the USD field.
    assert rows[0].cost_result_usd_text == "$ 4,52"
    assert rows[0].cost_result_pen_text is None
    # The SHOPIFY C/R value must not land in cost_result nor importe.
    assert "SHOPIFY-CR" not in (rows[0].cost_result_usd_text or "")
    assert rows[0].importe_text == "$ 13,57"


def test_parse_rows_two_level_header_falls_back_to_single_row() -> None:
    """Old single-row headers keep working (no second sub-column row present)."""
    html = """
    <table>
      <thead>
        <tr><th>Campaña-</th><th>COSTE/RESULT</th><th>ROAS</th></tr>
      </thead>
      <tbody>
        <tr><td>Campaña Solo</td><td>$ 5,00</td><td>2,5</td></tr>
      </tbody>
    </table>
    """
    rows = parse_rows(html, default_selectors())
    assert len(rows) == 1
    assert rows[0].campaign == "Campaña Solo"
    assert rows[0].cost_result_usd_text == "$ 5,00"
    assert rows[0].roas_text == "2,5"
    assert rows[0].importe_text is None


def test_parse_rows_row_status_from_inactive_row_marker() -> None:
    """A row carrying the ``inactive-row`` marker is OFF; one without it is ON.

    The marker is derived from ANY cell in the row (the Estado column is gone), so a
    row whose FIRST cell (campaign text) carries the class must yield estado-inactivo.
    """
    html = """
    <table>
      <thead>
        <tr><th>Campaña-</th><th>COSTE/RESULT</th><th>ROAS</th></tr>
      </thead>
      <tbody>
        <tr><td class="inactive-row">Apagada</td><td>S/ 0,00</td><td>0,0</td></tr>
        <tr><td>Activa</td><td>S/ 5,00</td><td>2,5</td></tr>
      </tbody>
    </table>
    """
    rows = parse_rows(html, default_selectors())
    assert rows[0].status == "estado-inactivo"
    assert rows[1].status == "estado-activo"


def test_parse_rows_logs_warning_when_no_inactive_marker_found(caplog) -> None:
    """Observability: a run with zero inactive-row markers must log a warning.

    The marker is the ONLY OFF signal; if it silently disappears, OFF campaigns would
    be monitored again, so the parser must surface the absence loudly.
    """
    import logging

    html = """
    <table>
      <thead>
        <tr><th>Campaña-</th><th>COSTE/RESULT</th><th>ROAS</th></tr>
      </thead>
      <tbody>
        <tr><td>Activa</td><td>S/ 5,00</td><td>2,5</td></tr>
      </tbody>
    </table>
    """
    with caplog.at_level(logging.WARNING, logger="parser"):
        rows = parse_rows(html, default_selectors())
    assert len(rows) == 1
    assert any("NO inactive-row marker" in rec.message for rec in caplog.records)


def test_parse_rows_logs_info_when_inactive_present(caplog) -> None:
    """Observability: a run WITH inactive rows logs their count (no warning)."""
    import logging

    html = """
    <table>
      <thead>
        <tr><th>Campaña-</th><th>COSTE/RESULT</th><th>ROAS</th></tr>
      </thead>
      <tbody>
        <tr><td class="inactive-row">Apagada</td><td>S/ 0,00</td><td>0,0</td></tr>
        <tr><td>Activa</td><td>S/ 5,00</td><td>2,5</td></tr>
      </tbody>
    </table>
    """
    with caplog.at_level(logging.INFO, logger="parser"):
        rows = parse_rows(html, default_selectors())
    assert len(rows) == 2
    assert any("2 campaign rows (1 inactive)" in rec.message for rec in caplog.records)
    assert not any("NO inactive-row marker" in rec.message for rec in caplog.records)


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
    assert sel.inactive_row_marker == "inactive-row"
    assert sel.roas_low_marker == "roas-bajo"
