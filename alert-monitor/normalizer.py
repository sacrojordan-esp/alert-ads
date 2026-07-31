"""Value normalization for the campaign-metric alert monitor.

Design contract (design.md §2/§3, spec §Requirement "Value normalization"):
- ``parse_comma_decimal(text)`` treats comma as the decimal separator and dot as a
  grouping separator (``'2,78' -> 2.78``, ``'1.234,56' -> 1234.56``);
- ``FX_USD_TO_PEN = 3.5`` (fixed conversion rate);
- ``normalize_rows(raw, *, fx_usd_to_pen, check_ts)`` maps each ``RawRow`` to a set
  of ``NormMetric`` records, tags currency (``$ -> USD``, ``S/ -> PEN``), emits
  ``cost_result_usd``, ``cost_result_pen`` (USD value converted x3.5), and ``roas``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import List, Optional

from parser import RawRow

log = logging.getLogger(__name__)

#: Fixed USD -> PEN exchange rate used for conversion before PEN threshold eval.
FX_USD_TO_PEN: float = 3.5

#: Matches ``$ <number>`` (USD) or ``S/ <number>`` / ``S/ <number>`` (PEN).
_CURRENCY_RE = re.compile(r"^\s*(?P<cur>\$\s?|s/\s?|S/\s?)\s*(?P<num>.+?)\s*$")

_TAG_MAP = {"$": "USD", "$ ": "USD", "s/": "PEN", "s/ ": "PEN", "S/": "PEN", "S/ ": "PEN"}


@dataclass(frozen=True)
class NormMetric:
    """A single canonical, numeric metric for one campaign/metric at one check."""

    campaign: str
    account: Optional[str]
    metric: str  # 'cost_result_usd' | 'cost_result_pen' | 'roas'
    value_normalized: float
    currency: Optional[str]  # 'USD' | 'PEN' | '' (ROAS)
    raw: str
    check_ts: str
    #: Whether the campaign is ACTIVE (Estado ON). Inactive (OFF) campaigns are
    #: excluded from threshold evaluation (they must NOT alert).
    active: bool = True


def _row_active(status: str) -> bool:
    """A campaign is monitored only when its Estado is ON (``estado-activo``).

    OFF (``estado-inactivo``) campaigns are ignored regardless of their metrics.
    """
    return status != "estado-inactivo"


def parse_comma_decimal(text: str) -> float:
    """Parse a locale-formatted decimal number.

    Treats comma as the decimal separator and dot as a grouping separator:
    ``'2,78' -> 2.78``, ``'1.234,56' -> 1234.56``.
    """
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("cannot parse an empty decimal string")
    # Normalize: strip grouping dots, convert comma to dot.
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    value = float(cleaned)
    return value


def _currency_and_number(text: str) -> tuple[Optional[str], Optional[str]]:
    """Split a raw cell into (currency tag, numeric text).

    ``$ 10,89`` -> ('USD', '10,89') ; ``S/ 38,12`` -> ('PEN', '38,12');
    a bare number with no currency label -> (None, number).
    """
    stripped = text.strip()
    if not stripped:
        return None, None
    m = _CURRENCY_RE.match(stripped)
    if m:
        tag = _TAG_MAP.get(m.group("cur"))
        return tag, m.group("num").strip()
    # No recognized currency symbol: treat the whole text as the number.
    return None, stripped


def normalize_rows(
    raw: List[RawRow],
    *,
    fx_usd_to_pen: float = FX_USD_TO_PEN,
    check_ts: str,
) -> List[NormMetric]:
    """Convert raw campaign rows into canonical numeric ``NormMetric`` records.

    For each row, emits:
    - ``cost_result_usd`` (if a USD cell is present, tagged 'USD');
    - ``cost_result_pen`` (if a PEN cell is present, tagged 'PEN'); if only a USD
      value exists, the PEN equivalent is computed as ``usd * fx_usd_to_pen``;
    - ``roas`` (if a ROAS cell is present, no currency).

    Currency tagging: ``$ -> USD``, ``S/ -> PEN``. Values are normalized via
    ``parse_comma_decimal``.
    """
    metrics: List[NormMetric] = []

    for row in raw:
        # --- cost_result_usd ---
        if row.cost_result_usd_text is not None:
            tag, num = _currency_and_number(row.cost_result_usd_text)
            tag = tag or "USD"  # USD-label fallback for the USD column
            try:
                value = parse_comma_decimal(num or "")
            except ValueError:
                log.warning("skip unparseable USD cell %r", row.cost_result_usd_text)
                value = None  # type: ignore[assignment]
            if value is not None:
                metrics.append(
                    NormMetric(
                        campaign=row.campaign,
                        account=row.account,
                        metric="cost_result_usd",
                        value_normalized=value,
                        currency=tag,
                        raw=row.cost_result_usd_text,
                        active=_row_active(row.status),
                        check_ts=check_ts,
                    )
                )

        # --- cost_result_pen ---
        pen_value: Optional[float] = None
        if row.cost_result_pen_text is not None:
            tag, num = _currency_and_number(row.cost_result_pen_text)
            tag = tag or "PEN"  # PEN-label fallback for the PEN column
            try:
                pen_value = parse_comma_decimal(num or "")
            except ValueError:
                log.warning("skip unparseable PEN cell %r", row.cost_result_pen_text)
                pen_value = None  # type: ignore[assignment]
            if pen_value is not None:
                metrics.append(
                    NormMetric(
                        campaign=row.campaign,
                        account=row.account,
                        metric="cost_result_pen",
                        value_normalized=pen_value,
                        currency=tag,
                        raw=row.cost_result_pen_text,
                        active=_row_active(row.status),
                        check_ts=check_ts,
                    )
                )

        # If only a USD value is present, derive the PEN equivalent (x fx).
        if pen_value is None and row.cost_result_usd_text is not None:
            tag, num = _currency_and_number(row.cost_result_usd_text)
            try:
                usd_value = parse_comma_decimal(num or "")
            except ValueError:
                usd_value = None  # type: ignore[assignment]
            if usd_value is not None:
                pen_converted = usd_value * fx_usd_to_pen
                metrics.append(
                    NormMetric(
                        campaign=row.campaign,
                        account=row.account,
                        metric="cost_result_pen",
                        value_normalized=pen_converted,
                        currency="PEN",
                        raw=row.cost_result_usd_text,
                        active=_row_active(row.status),
                        check_ts=check_ts,
                    )
                )

        # --- roas ---
        if row.roas_text is not None:
            try:
                roas_value = parse_comma_decimal(row.roas_text)
            except ValueError:
                log.warning("skip unparseable ROAS cell %r", row.roas_text)
                roas_value = None  # type: ignore[assignment]
            if roas_value is not None:
                metrics.append(
                    NormMetric(
                        campaign=row.campaign,
                        account=row.account,
                        metric="roas",
                        value_normalized=roas_value,
                        currency="",  # ROAS is dimensionless (no currency).
                        raw=row.roas_text,
                        active=_row_active(row.status),
                        check_ts=check_ts,
                    )
                )

    return metrics
