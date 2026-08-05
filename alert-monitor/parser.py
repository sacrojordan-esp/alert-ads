"""HTML parsing of the /main-content fragment into raw per-campaign rows.

Design contract (design.md §2/§3, spec §5):
- ``SelectorConfig`` frozen dataclass holding the structural/class markers;
- ``RawRow`` frozen dataclass (campaign, account, per-metric cell texts, importe,
  status, raw);
- ``ParseError`` raised on structural mismatch (fail fast, no silent partial rows);
- ``default_selectors()`` anchored to ``td.cuenta-cell``, the ``inactive-row`` marker
  class (row-level OFF signal; the old ``td.estado-cell`` column is gone from the page),
  ``roas-bajo``, and header ``<th>``;
- ``parse_rows`` uses BeautifulSoup with ``features="lxml"``, propagates the account
  across ``rowspan`` Cuenta cells, maps columns from the two-level header row, and
  records the ``raw`` row HTML.

Grid model: the header defines the columns. The live page uses a TWO-ROW header:
row 1 holds the group cells (``Campaña-``/``Cuenta``/``Importe``/``ROAS``/``REVISION``/
``NOTAS`` with ``rowspan=2`` plus ``FACEBOOK``/``SHOPIFY`` with ``colspan=2``); row 2
holds the sub-columns ``RESULT``/``C/R`` under each group. The C/R sub-column under
FACEBOOK (``th-fb``) is the cost/result column; the C/R under SHOPIFY (``th-shopify``)
is ignored. Body rows are walked with grid-position awareness: a ``<td class=cuenta-cell
rowspan=N>`` occupies its grid column for the current and the next N-1 rows, so those
continuation rows have one fewer physical cell and the cells after the Cuenta column
re-align accordingly.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import List, Optional

from bs4 import BeautifulSoup, Tag

log = logging.getLogger(__name__)

RE_WS = re.compile(r"\s+")


class ParseError(Exception):
    """Raised when the /main-content fragment does not match the expected structure."""


@dataclass(frozen=True)
class SelectorConfig:
    """Structural / class markers anchoring the table parse (kept in one place)."""

    table_css: str = "table"
    header_cell: str = "th"
    account_cell: str = "td.cuenta-cell"
    inactive_row_marker: str = "inactive-row"
    roas_low_marker: str = "roas-bajo"


@dataclass(frozen=True)
class RawRow:
    """One canonical per-campaign row from the table (unprocessed cell text)."""

    campaign: str
    account: Optional[str]
    cost_result_usd_text: Optional[str]
    cost_result_pen_text: Optional[str]
    roas_text: Optional[str]
    importe_text: Optional[str] = None
    status: str = "estado-activo"
    raw: str = ""


def default_selectors() -> SelectorConfig:
    """Return the default selectors for the currently-observed structure."""
    return SelectorConfig()


# --------------------------------------------------------------------------- #
# Low-level helpers
# --------------------------------------------------------------------------- #


def _matches(tag: Tag, css_selector: str) -> bool:
    """Best-effort matcher for simple ``tag.class`` selectors like ``td.cuenta-cell``."""
    tag_sel, _, class_sel = css_selector.partition(".")
    if tag_sel and tag.name != tag_sel:
        return False
    if class_sel:
        classes = set(tag.get("class", []) or [])
        for cls in class_sel.split("."):
            if cls not in classes:
                return False
    return True


def _class_names(tag: Tag) -> set[str]:
    return set(tag.get("class", []) or [])


def _cell_span(tag: Tag, attr: str) -> int:
    raw = tag.get(attr, 1) or 1
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(val, 1)


def _normalize_header(text: str) -> str:
    # Collapse whitespace, lowercase, and strip trailing punctuation/underscores that
    # appear in the real markup header (e.g. ``Campaña-`` carries a trailing hyphen).
    return RE_WS.sub(" ", text).strip().strip("-_ ").lower()


def _column_role(header_text: str) -> Optional[str]:
    """Map a header cell's normalized text to a canonical column role.

    Used for the FIRST header row (base columns). Cost columns are normalized to the
    generic ``cost_result`` role: the real page carries mixed currency PER CELL
    (``$ 0,00`` vs ``S/ 33,25``), so the final USD/PEN routing happens on each body
    cell's own symbol, not on the header text.
    """
    t = _normalize_header(header_text)
    if t in ("campaña", "campa\u00f1a", "campaign"):
        return "campaign"
    if t in ("cuenta", "account"):
        return "account"
    if "roas" in t:
        return "roas"
    if "importe" in t or "import" in t:
        return "importe"
    if "estado" in t or "status" in t:
        return "status"
    if "costo" in t or "cost" in t or "cpu" in t or "resultado por costo" in t:
        return "cost_result"
    return None


def _second_row_role(th: Tag) -> Optional[str]:
    """Map a sub-column cell of the SECOND header row.

    The FACEBOOK C/R sub-column is the cost/result column: it is identified by the
    ``th-fb`` class plus ``C/R`` text or a "Coste/Resultado" title. The analogous C/R
    under SHOPIFY (``th-shopify``) is a different derived metric and MUST be ignored.
    """
    classes = _class_names(th)
    text = _normalize_header(th.get_text(" ", strip=True))
    title = (th.get("title") or "").lower()
    if "th-fb" in classes and ("c/r" in text or "coste" in title):
        return "cost_result"
    return None


def _find_header_rows(table: Tag) -> List[Tag]:
    """Return the consecutive ``<tr>`` rows that make up the table header.

    The live page uses a two-row header (rowspan-2 group cells + a second row of
    sub-columns); a simpler/older structure uses a single row. Returns every
    consecutive row starting at the first ``<tr>`` that contains a ``<th>``.
    """
    header_rows: List[Tag] = []
    for tr in table.find_all("tr"):
        if tr.find("th") is not None:
            header_rows.append(tr)
        elif header_rows:
            break
    return header_rows


def _map_header_rows(header_rows: List[Tag]) -> dict[int, str]:
    """Return {grid column: role} combining the header rows.

    The first row defines the base grid; its ``rowspan`` cells keep occupying their
    columns, so the second row's sub-columns skip past them (e.g. FACEBOOK's C/R ends
    up at grid column 3, not 0). An absent second row falls back to the first row only.
    """
    mapping: dict[int, str] = {}
    if not header_rows:
        raise ParseError("table has no <th> header row")

    first = header_rows[0]
    occupied: set[int] = set()
    col = 0
    for th in first.find_all("th"):
        span = _cell_span(th, "colspan")
        if _cell_span(th, "rowspan") > 1:
            occupied.update(range(col, col + span))
        role = _column_role(th.get_text(" ", strip=True))
        if role is not None:
            mapping[col] = role
        col += span

    for extra in header_rows[1:]:
        col = 0
        for th in extra.find_all("th"):
            while col in occupied:
                col += 1
            span = _cell_span(th, "colspan")
            role = _second_row_role(th)
            if role is not None:
                mapping[col] = role
            col += span

    if "campaign" not in mapping.values():
        raise ParseError("could not map a 'campaign' column from the header rows")
    if "cost_result" not in mapping.values():
        # The cost/result column is the core of this monitor. A two-level header whose
        # FACEBOOK C/R anchor is missing (class/text/title drift, as already happened
        # once when the dashboard removed its Estado column) would otherwise silently
        # disable all cost alerts; surface it loudly instead.
        log.warning(
            "no cost_result column mapped from header rows; cost/result alerts will "
            "not fire until the header markup is recognized again"
        )
    return mapping


def _is_cuenta_cell(td: Tag, selectors: SelectorConfig) -> bool:
    if _matches(td, selectors.account_cell):
        return True
    classes = _class_names(td)
    return "cuenta-cell" in classes or any("cuenta" in c.lower() for c in classes)


def _row_status(tds: List[Tag], selectors: SelectorConfig) -> str:
    """Derive the row's campaign state from the ``inactive-row`` marker.

    If ANY cell in the row carries the ``inactive-row`` class the campaign is OFF
    (``estado-inactivo``); otherwise it is ON (``estado-activo``). The marker is applied
    per-row on the live page (first campaign cell and cost/importe cells alike), so the
    signal is looked up across every cell instead of a dedicated status column.
    """
    marker = selectors.inactive_row_marker
    for td in tds:
        if marker in _class_names(td):
            return "estado-inactivo"
    return "estado-activo"


# --------------------------------------------------------------------------- #
# Public parse
# --------------------------------------------------------------------------- #


def parse_rows(html: str, selectors: SelectorConfig | None = None) -> List[RawRow]:
    """Parse the /main-content fragment into one canonical RawRow per campaign row.

    Raises ``ParseError`` on any structural mismatch (no partial/silent rows).
    """
    if selectors is None:
        selectors = default_selectors()

    soup = BeautifulSoup(html, features="lxml")
    table = soup.select_one(selectors.table_css)
    if table is None or not isinstance(table, Tag):
        raise ParseError(
            f"no <table> found via selector '{selectors.table_css}' in fragment"
        )

    # Header: first consecutive <tr> rows containing a <th> (two-row on the live page).
    header_rows = _find_header_rows(table)
    if not header_rows:
        raise ParseError("table has no header row with <th> cells")

    mapping = _map_header_rows(header_rows)
    # Grid column of the account column (may hold a rowspan cell), if any.
    account_col = next(
        (col for col, role in mapping.items() if role == "account"), None
    )

    rows: List[RawRow] = []
    current_account: Optional[str] = None
    # Number of rows (after the one currently being processed) that the active
    # account rowspan cell still occupies.
    account_rowspan_left = 0

    for tr in table.find_all("tr"):
        if tr in header_rows:
            continue
        tds = tr.find_all("td", recursive=False)
        if not tds:
            continue

        raw_html = str(tr)

        # The account cell from a previous row's rowspan occupies one grid column in
        # this row, so cells after it re-align by one when the rowspan is still open.
        rowspan_overhang = account_rowspan_left > 0

        # Decrement the running rowspan for the NEXT row.
        new_account_left = max(account_rowspan_left - 1, 0)

        campaign = ""
        usd_text = pen_text = roas_text = importe_text = None
        status = _row_status(tds, selectors)
        account = current_account

        # Detect a cuenta-cell in THIS row (opens a new group / is the group header).
        cuenta_cell = next(
            (td for td in tds if _is_cuenta_cell(td, selectors)), None
        )

        g = 0
        for td in tds:
            # Re-align: if the previous row's account rowspan still occupies grid
            # column ``g``, skip past it.
            if (
                rowspan_overhang
                and account_col is not None
                and g == account_col
            ):
                g += 1

            role = mapping.get(g)

            if td is cuenta_cell:
                account_text = td.get_text(" ", strip=True)
                current_account = account_text or None
                account = current_account
                new_account_left = max(_cell_span(td, "rowspan") - 1, 0)
            elif role == "campaign":
                campaign = td.get_text(" ", strip=True)
            elif role == "cost_result":
                # The cost/result column carries mixed currency BY CELL: some accounts
                # report USD ("$"), others already report PEN ("S/"). Detect the
                # currency of this specific cell and route it to the matching field,
                # independent of the column's role.
                cell_text = td.get_text(" ", strip=True)
                if re.search(r"\bS\s*/|^\s*s/\s*", cell_text, flags=re.IGNORECASE):
                    pen_text = cell_text
                else:
                    usd_text = cell_text
            elif role == "roas":
                roas_text = td.get_text(" ", strip=True)
            elif role == "importe":
                importe_text = td.get_text(" ", strip=True)

            g += _cell_span(td, "colspan")

        account_rowspan_left = new_account_left

        if not (usd_text or pen_text or roas_text or campaign):
            continue

        rows.append(
            RawRow(
                campaign=campaign,
                account=account,
                cost_result_usd_text=usd_text,
                cost_result_pen_text=pen_text,
                roas_text=roas_text,
                importe_text=importe_text,
                status=status,
                raw=raw_html,
            )
        )

    if not rows:
        raise ParseError("no campaign data rows found in table (structural mismatch)")

    # Observability for the inactive-row marker: it is the ONLY OFF signal (the Estado
    # column is gone), and a lost/renamed marker silently flips every OFF campaign back
    # to active. Log the distribution so a marker regression is visible in the daemon
    # log instead of being indistinguishable from a quiet pass.
    inactive = sum(1 for r in rows if r.status == "estado-inactivo")
    if inactive == 0:
        log.warning(
            "parsed %d campaign rows with NO inactive-row marker; if the dashboard "
            "uses OFF campaigns, their alerts may be mis-fired (marker not found)",
            len(rows),
        )
    else:
        log.info("parsed %d campaign rows (%d inactive)", len(rows), inactive)

    return rows
