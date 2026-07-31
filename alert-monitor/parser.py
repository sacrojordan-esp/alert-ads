"""HTML parsing of the /main-content fragment into raw per-campaign rows.

Design contract (design.md §2/§3, spec §5):
- ``SelectorConfig`` frozen dataclass holding the structural/class markers;
- ``RawRow`` frozen dataclass (campaign, account, per-metric cell texts, status, raw);
- ``ParseError`` raised on structural mismatch (fail fast, no silent partial rows);
- ``default_selectors()`` anchored to ``td.cuenta-cell``, ``td.estado-cell
  estado-activo|estado-inactivo``, ``roas-bajo``, and header ``<th>``;
- ``parse_rows`` uses BeautifulSoup with ``features="lxml"``, propagates the account
  across ``rowspan`` Cuenta cells, maps columns from the header row, and records the
  ``raw`` row HTML.

Grid model: the header ``<th>`` row defines the columns. Body rows are walked with
grid-position awareness: a ``<td class=cuenta-cell rowspan=N>`` occupies its grid
column for the current and the next N-1 rows, so those continuation rows have one
fewer physical cell and the cells after the Cuenta column re-align accordingly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional

from bs4 import BeautifulSoup, Tag

RE_WS = re.compile(r"\s+")


class ParseError(Exception):
    """Raised when the /main-content fragment does not match the expected structure."""


@dataclass(frozen=True)
class SelectorConfig:
    """Structural / class markers anchoring the table parse (kept in one place)."""

    table_css: str = "table"
    header_cell: str = "th"
    account_cell: str = "td.cuenta-cell"
    estado_cell: str = "td.estado-cell"
    roas_low_marker: str = "roas-bajo"


@dataclass(frozen=True)
class RawRow:
    """One canonical per-campaign row from the table (unprocessed cell text)."""

    campaign: str
    account: Optional[str]
    cost_result_usd_text: Optional[str]
    cost_result_pen_text: Optional[str]
    roas_text: Optional[str]
    status: str
    raw: str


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
    """Map a header cell's normalized text to a canonical column role."""
    t = _normalize_header(header_text)
    # Currency marker checks happen on the raw text (before any '/' stripping).
    is_pen = "s/" in t or "pen" in t
    is_usd = "$" in t or "usd" in t
    if t in ("campaña", "campa\u00f1a", "campaign"):
        return "campaign"
    if t in ("cuenta", "account"):
        return "account"
    if "roas" in t:
        return "roas"
    if "estado" in t or "status" in t:
        return "status"
    if "costo" in t or "cost" in t or "cpu" in t or "resultado por costo" in t:
        if is_pen:
            return "cost_result_pen"
        if is_usd:
            return "cost_result_usd"
        # Ambiguous cost column: default to USD.
        return "cost_result_usd"
    return None


def _map_header_row(header_row: Tag) -> dict[int, str]:
    """Return {grid column: role} from the header <th> cells."""
    ths = header_row.find_all("th")
    if not ths:
        raise ParseError("table has no <th> header row")
    mapping: dict[int, str] = {}
    col = 0
    for th in ths:
        role = _column_role(th.get_text(" ", strip=True))
        if role is not None:
            mapping[col] = role
        col += _cell_span(th, "colspan")
    if "campaign" not in mapping.values():
        raise ParseError("could not map a 'campaign' column from the header row")
    return mapping


def _is_cuenta_cell(td: Tag, selectors: SelectorConfig) -> bool:
    if _matches(td, selectors.account_cell):
        return True
    classes = _class_names(td)
    return "cuenta-cell" in classes or any("cuenta" in c.lower() for c in classes)


def _is_estado_cell(td: Tag, selectors: SelectorConfig) -> bool:
    if _matches(td, selectors.estado_cell):
        return True
    return "estado-cell" in _class_names(td)


def _estado_from_cell(td: Tag) -> str:
    classes = _class_names(td)
    if "estado-inactivo" in classes:
        return "estado-inactivo"
    if "estado-activo" in classes:
        return "estado-activo"
    text = td.get_text(" ", strip=True)
    return text or "estado-desconocido"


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

    # Header row: first <tr> containing a <th>.
    header_row = None
    for tr in table.find_all("tr"):
        if tr.find("th") is not None:
            header_row = tr
            break
    if header_row is None:
        raise ParseError("table has no header row with <th> cells")

    mapping = _map_header_row(header_row)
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
        if tr is header_row:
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
        usd_text = pen_text = roas_text = None
        status = ""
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
            elif role in ("cost_result_usd", "cost_result_pen"):
                # The cost/result column carries mixed currency BY CELL: some accounts
                # report USD ("$"), others already report PEN ("S/"). Detect the
                # currency of this specific cell and route it to the matching field,
                # independent of the column's default role.
                cell_text = td.get_text(" ", strip=True)
                if re.search(r"\bS\s*/|^\s*s/\s*", cell_text, flags=re.IGNORECASE):
                    pen_text = cell_text
                else:
                    usd_text = cell_text
            elif role == "roas":
                roas_text = td.get_text(" ", strip=True)
            elif role == "status" or _is_estado_cell(td, selectors):
                status = _estado_from_cell(td)

            g += _cell_span(td, "colspan")

        account_rowspan_left = new_account_left

        if not (usd_text or pen_text or roas_text or status or campaign):
            continue

        rows.append(
            RawRow(
                campaign=campaign,
                account=account,
                cost_result_usd_text=usd_text,
                cost_result_pen_text=pen_text,
                roas_text=roas_text,
                status=status,
                raw=raw_html,
            )
        )

    if not rows:
        raise ParseError("no campaign data rows found in table (structural mismatch)")

    return rows
