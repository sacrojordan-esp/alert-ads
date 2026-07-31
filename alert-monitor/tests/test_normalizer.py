"""Unit tests for normalizer (design §3, spec §Requirement "Value normalization").

Covers AC #6 (comma-decimal ``$ 2,78 -> 2.78`` USD), the dot-grouping case
(``$ 1.234,56 -> 1234.56``), and AC #5 (``$ 10,89 -> PEN 10.89 x 3.5 = 38.115``).
"""

from __future__ import annotations

import pytest

from normalizer import FX_USD_TO_PEN, NormMetric, normalize_rows, parse_comma_decimal
from parser import RawRow


def test_parse_comma_decimal_comma_is_decimal() -> None:
    """AC #6: '2,78' -> 2.78 (comma as decimal separator)."""
    assert parse_comma_decimal("2,78") == 2.78


def test_parse_comma_decimal_dot_is_grouping() -> None:
    """'1.234,56' -> 1234.56 (dot as grouping separator)."""
    assert parse_comma_decimal("1.234,56") == 1234.56


def test_parse_comma_decimal_plain_integer() -> None:
    assert parse_comma_decimal("60") == 60.0


def test_parse_comma_decimal_bad_input_raises() -> None:
    with pytest.raises(ValueError):
        parse_comma_decimal("abc")


def _row(
    campaign: str,
    usd: str | None = None,
    pen: str | None = None,
    roas: str | None = None,
    account: str | None = None,
) -> RawRow:
    return RawRow(
        campaign=campaign,
        account=account,
        cost_result_usd_text=usd,
        cost_result_pen_text=pen,
        roas_text=roas,
        status="estado-activo",
        raw="<tr>...</tr>",
    )


def test_normalize_rows_usd_comma_decimal_tagged_usd() -> None:
    """AC #6: '$ 2,78' -> 2.78 tagged USD."""
    raw = [_row("Campaña U", usd="$ 2,78")]
    metrics = normalize_rows(raw, check_ts="2026-07-31T12:00:00.000Z")
    usd_metric = next(m for m in metrics if m.metric == "cost_result_usd")
    assert usd_metric.value_normalized == 2.78
    assert usd_metric.currency == "USD"
    assert usd_metric.campaign == "Campaña U"


def test_normalize_rows_dot_grouping_usd() -> None:
    """'$ 1.234,56' -> 1234.56 tagged USD."""
    raw = [_row("Campaña G", usd="$ 1.234,56")]
    metrics = normalize_rows(raw, check_ts="2026-07-31T12:00:00.000Z")
    usd_metric = next(m for m in metrics if m.metric == "cost_result_usd")
    assert usd_metric.value_normalized == 1234.56
    assert usd_metric.currency == "USD"


def test_normalize_rows_usd_converted_to_pen() -> None:
    """AC #5: '$ 10,89' -> PEN 10.89 x 3.5 = 38.115 when no PEN cell present."""
    raw = [_row("Campaña P", usd="$ 10,89")]
    metrics = normalize_rows(raw, check_ts="2026-07-31T12:00:00.000Z")
    pen_metric = next(m for m in metrics if m.metric == "cost_result_pen")
    assert pen_metric.value_normalized == pytest.approx(10.89 * FX_USD_TO_PEN)
    assert pen_metric.value_normalized == pytest.approx(38.115)
    assert pen_metric.currency == "PEN"


def test_normalize_rows_pen_passthrough() -> None:
    """'S/ 38,12' -> 38.12 tagged PEN (no conversion)."""
    raw = [_row("Campaña B", pen="S/ 38,12")]
    metrics = normalize_rows(raw, check_ts="2026-07-31T12:00:00.000Z")
    pen_metric = next(m for m in metrics if m.metric == "cost_result_pen")
    assert pen_metric.value_normalized == pytest.approx(38.12)
    assert pen_metric.currency == "PEN"


def test_normalize_rows_roas_no_currency() -> None:
    """ROAS is dimensionless: normalized with an empty (non-NULL) currency string."""
    raw = [_row("Campaña R", roas="2,5")]
    metrics = normalize_rows(raw, check_ts="2026-07-31T12:00:00.000Z")
    roas_metric = next(m for m in metrics if m.metric == "roas")
    assert roas_metric.value_normalized == 2.5
    # Empty string (not None) so SQLite NOT NULL on metric_snapshots.currency is satisfied.
    assert roas_metric.currency == ""


def test_normalize_rows_emits_usd_pen_roas_for_full_row() -> None:
    raw = [_row("Campaña Alfa", usd="$ 10,89", pen="S/ 38,12", roas="1,45")]
    metrics = normalize_rows(raw, check_ts="2026-07-31T12:00:00.000Z")
    kinds = sorted(m.metric for m in metrics)
    assert kinds == ["cost_result_pen", "cost_result_usd", "roas"]
    for m in metrics:
        assert isinstance(m, NormMetric)
        assert m.check_ts == "2026-07-31T12:00:00.000Z"
        assert m.account is None


def test_normalize_rows_account_carried_through() -> None:
    raw = [_row("Campaña A", usd="$ 2,00", account="Cuenta Demo")]
    metrics = normalize_rows(raw, check_ts="2026-07-31T12:00:00.000Z")
    assert all(m.account == "Cuenta Demo" for m in metrics)


def test_normalize_rows_pen_cell_not_double_converted() -> None:
    """Bug 3b regression: a raw PEN cell (\"S/ 32,36\") is taken DIRECT,

    not re-derived via usd * 3.5 (which previously inflated TikTok PEN values,
    e.g. 32.36 -> 113.26).
    """
    raw = [_row("Campana PEN", pen="S/ 32,36", roas="3,5")]
    metrics = normalize_rows(raw, check_ts="2026-07-31T12:00:00.000Z")
    pen_metrics = [m for m in metrics if m.metric == "cost_result_pen"]
    assert len(pen_metrics) == 1
    assert pen_metrics[0].value_normalized == 32.36  # direct, NOT 113.26
    assert pen_metrics[0].currency == "PEN"
    # No spurious USD metric was emitted from a PEN cell.
    assert not any(m.metric == "cost_result_usd" for m in metrics)
