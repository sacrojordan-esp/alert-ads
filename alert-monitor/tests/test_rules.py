"""Unit tests for rules evaluation (design §3, spec §8 AC #8/#9).

Covers ``resolve_level`` level math for both directions and ``evaluate``/override
resolution: Campana Alpha cost_result_pen 45 vs default 60, and Campana Beta ROAS 2.5
vs default 2 (AC #9). Uses ``RuleSpec``/``AppConfig`` from ``config`` and
``NormMetric`` from ``normalizer``.
"""

from __future__ import annotations

import pytest

from config import AppConfig, CampaignRules, RuleSpec
from normalizer import NormMetric
from rules import (
    CROSS_FIRE,
    CROSS_RESOLVE,
    IN_HYSTERESIS,
    WITHIN,
    RuleEval,
    classify,
    evaluate,
    resolve_level,
)


def _make_cfg() -> AppConfig:
    return AppConfig(
        target_url="http://example.test/",
        html_url="/main-content",
        poll_interval_minutes=5,
        jitter_seconds=30,
        http=None,  # type: ignore[arg-type]
        telegram=None,  # type: ignore[arg-type]
        reminder_interval_minutes=60,
        default_rules={
            "cost_result_pen": RuleSpec(threshold=60, direction="above", resolve_factor=0.9),
            "roas": RuleSpec(threshold=2.0, direction="below", resolve_factor=0.9),
        },
        campaign_overrides={
            "Campana Alpha": CampaignRules(
                cost_result_pen=RuleSpec(threshold=45, direction="above", resolve_factor=0.9),
                roas=RuleSpec(threshold=3.0, direction="below", resolve_factor=0.9),
            ),
            "Campana Beta": CampaignRules(
                roas=RuleSpec(threshold=2.5, direction="below", resolve_factor=0.9),
            ),
        },
    )


def _metric(campaign: str, metric: str, value: float) -> NormMetric:
    return NormMetric(
        campaign=campaign,
        account=None,
        metric=metric,
        value_normalized=value,
        currency="PEN" if metric == "cost_result_pen" else None,
        raw="",
        check_ts="2026-07-31T12:00:00.000Z",
    )


# --------------------------------------------------------------------------- #
# resolve_level math
# --------------------------------------------------------------------------- #


def test_resolve_level_above() -> None:
    """above: resolve_level = threshold x resolve_factor (60 x 0.9 = 54)."""
    rule = RuleSpec(threshold=60, direction="above", resolve_factor=0.9)
    assert resolve_level(rule) == pytest.approx(54.0)


def test_resolve_level_below() -> None:
    """below (ROAS): resolve_level = threshold x (1 + (1 - factor)) (2 x 1.1 = 2.2)."""
    rule = RuleSpec(threshold=2.0, direction="below", resolve_factor=0.9)
    assert resolve_level(rule) == pytest.approx(2.2)


# --------------------------------------------------------------------------- #
# classify
# --------------------------------------------------------------------------- #


def test_classify_above_cross_fire() -> None:
    rule = RuleSpec(threshold=60, direction="above", resolve_factor=0.9)
    assert classify(70.0, rule) == CROSS_FIRE


def test_classify_above_cross_resolve() -> None:
    rule = RuleSpec(threshold=60, direction="above", resolve_factor=0.9)
    assert classify(50.0, rule) == CROSS_RESOLVE


def test_classify_above_in_hysteresis() -> None:
    """62 is between resolve (54) and fire (60) -> hysteresis band (AC #4)."""
    rule = RuleSpec(threshold=60, direction="above", resolve_factor=0.9)
    assert classify(58.0, rule) == IN_HYSTERESIS


def test_classify_below_cross_fire() -> None:
    """ROAS 1.5 below the 2.0 fire level -> cross-fire (AC #8)."""
    rule = RuleSpec(threshold=2.0, direction="below", resolve_factor=0.9)
    assert classify(1.5, rule) == CROSS_FIRE


def test_classify_below_cross_resolve() -> None:
    """ROAS 2.5 above the resolve level (2.2) -> cross-resolve."""
    rule = RuleSpec(threshold=2.0, direction="below", resolve_factor=0.9)
    assert classify(2.5, rule) == CROSS_RESOLVE


def test_classify_below_in_hysteresis() -> None:
    """ROAS 2.05 between fire (2.0) and resolve (2.2) -> hysteresis."""
    rule = RuleSpec(threshold=2.0, direction="below", resolve_factor=0.9)
    assert classify(2.05, rule) == IN_HYSTERESIS


# --------------------------------------------------------------------------- #
# evaluate / override resolution (AC #9, AC #8)
# --------------------------------------------------------------------------- #


def test_evaluate_override_applies_for_alpha() -> None:
    """Campana Alpha cost_result_pen 47 -> fires against 45 override (AC #9)."""
    cfg = _make_cfg()
    evals = evaluate([_metric("Campana Alpha", "cost_result_pen", 47.0)], cfg)
    assert len(evals) == 1
    e = evals[0]
    assert isinstance(e, RuleEval)
    assert e.level == CROSS_FIRE
    assert e.effective.threshold == 45


def test_evaluate_override_resolves_for_beta() -> None:
    """Campana Beta ROAS 2.3 -> not resolved (below 2.5 override), etc."""
    cfg = _make_cfg()
    evals = evaluate([_metric("Campana Beta", "roas", 2.3)], cfg)
    assert evals[0].effective.threshold == 2.5
    assert evals[0].level == CROSS_FIRE  # 2.3 < 2.5 fires


def test_evaluate_inherits_default_for_unoverridden_when_fires() -> None:
    """Campana Beta cost_result_pen inherits default 60 -> 70 fires (AC #9)."""
    cfg = _make_cfg()
    evals = evaluate([_metric("Campana Beta", "cost_result_pen", 70.0)], cfg)
    assert evals[0].effective.threshold == 60
    assert evals[0].level == CROSS_FIRE


def test_evaluate_default_campaign_uses_threshold() -> None:
    """Unknown campaign cost_result_pen 47 uses default 60 -> within no fire."""
    cfg = _make_cfg()
    evals = evaluate([_metric("Campaña Desconocida", "cost_result_pen", 47.0)], cfg)
    assert evals[0].effective.threshold == 60
    assert evals[0].level != CROSS_FIRE


def test_evaluate_ignores_metrics_without_rule() -> None:
    """cost_result_usd has no governing rule -> filtered out."""
    cfg = _make_cfg()
    evals = evaluate([_metric("Campana A", "cost_result_usd", 99.9)], cfg)
    assert evals == []


def test_evaluate_roas_zero_never_alerts() -> None:
    """ROAS rule: a value of exactly 0 must NEVER alert (no FIRED/ALERTA).

    ROAS 0 means no revenue data to interpret; only 0 < ROAS < threshold can fire.
    The metric is excluded from evaluation entirely, so no RuleEval exists and the
    FSM produces no event (no ALERTA, no RECORDATORIO, no RESUELTO).
    """
    cfg = _make_cfg()
    evals = evaluate([_metric("Campana Zero", "roas", 0.0)], cfg)
    assert evals == []


def test_evaluate_roas_below_threshold_still_fires() -> None:
    """ROAS 1.5 (< default 2.0, but > 0) still crosses fire (regression)."""
    cfg = _make_cfg()
    evals = evaluate([_metric("Campana Baja", "roas", 1.5)], cfg)
    assert len(evals) == 1
    assert evals[0].metric == "roas"
    assert evals[0].level == CROSS_FIRE


def test_evaluate_roas_small_positive_fires() -> None:
    """ROAS 0.01 is NOT 0: it is below the 2.0 fire level and must alert."""
    cfg = _make_cfg()
    evals = evaluate([_metric("Campana Baja", "roas", 0.01)], cfg)
    assert len(evals) == 1
    assert evals[0].level == CROSS_FIRE


def test_evaluate_roas_zero_ignores_campaign_override() -> None:
    """ROAS 0 stays silent even with a per-campaign override (Campana Alpha 3.0)."""
    cfg = _make_cfg()
    evals = evaluate([_metric("Campana Alpha", "roas", 0.0)], cfg)
    assert evals == []


def test_evaluate_skips_inactive_off_campaigns() -> None:
    """Estado rule: OFF (inactive) campaigns must NEVER alert.

    A campaign with ``active=False`` is excluded from threshold evaluation even when
    its metric would cross-fire (e.g. ROAS below the threshold).
    """
    cfg = _make_cfg()
    # ROAS 1.5 < threshold 2.0 would normally fire; but the campaign is OFF.
    off_metric = _metric("Campana OFF", "roas", 1.5)
    off_metric = NormMetric(
campaign=off_metric.campaign,
account=off_metric.account,
metric=off_metric.metric,
value_normalized=off_metric.value_normalized,
currency=off_metric.currency,
raw=off_metric.raw,
check_ts=off_metric.check_ts,
active=False,
    )
    evals = evaluate([off_metric], cfg)
    assert evals == []  # ignored entirely, no RuleEval

    # Same campaign active -> the same value DOES fire.
    on_metric = NormMetric(
campaign="Campana ON",
account=None,
metric="roas",
value_normalized=1.5,
currency="",
raw="",
check_ts="2026-07-31T12:00:00.000Z",
active=True,
    )
    evals_on = evaluate([on_metric], cfg)
    assert len(evals_on) == 1
    assert evals_on[0].campaign == "Campana ON"
    assert evals_on[0].level == CROSS_FIRE
