"""Rule evaluation for the campaign-metric alert monitor.

Design contract (design.md §2/§3, spec §3/§8): given normalized metrics and the loaded
config, resolve each metric's effective rule (per-campaign override -> default) and
classify its value into a level relative to the fire and resolve levels.

- ``resolve_level(rule)`` derives the hysteresis resolve level from ``resolve_factor``
  (``above`` = threshold x factor; ``below`` = threshold x (1 + (1 - factor))).
- ``classify(value, rule)`` -> ``within | cross-fire | in-hysteresis | cross-resolve``.
- ``evaluate(metrics, cfg)`` resolves each metric's effective threshold via
  ``effective_threshold`` and returns a ``RuleEval`` per relevant rule.

``RuleSpec`` comes from ``config.py`` and ``NormMetric`` from ``normalizer.py``; these
signatures are NOT redefined here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from config import AppConfig, RuleSpec, effective_threshold
from normalizer import NormMetric

#: Level classification produced by ``classify``.
WITHIN = "within"
CROSS_FIRE = "cross-fire"
IN_HYSTERESIS = "in-hysteresis"
CROSS_RESOLVE = "cross-resolve"


@dataclass(frozen=True)
class RuleEval:
    """Result of evaluating one metric/campaign against its effective rule."""

    campaign: str
    metric: str
    value: float
    effective: RuleSpec
    level: str  # 'within' | 'cross-fire' | 'in-hysteresis' | 'cross-resolve'


def resolve_level(rule: RuleSpec) -> float:
    """Return the resolve (hysteresis lower) level for ``rule``.

    - ``above``: resolve_level = threshold x resolve_factor (below the fire level).
    - ``below``: resolve_level = threshold x (1 + (1 - resolve_factor)) (above the fire).
    """
    if rule.direction == "below":
        return rule.threshold * (1 + (1 - rule.resolve_factor))
    return rule.threshold * rule.resolve_factor


def classify(value: float, rule: RuleSpec) -> str:
    """Classify ``value`` against ``rule``'s fire and resolve levels.

    Returns one of ``within | cross-fire | in-hysteresis | cross-resolve``.

    - ``above`` (fires when value > threshold): fire = threshold, resolve below it.
      - ``cross-fire``: value exceeds the fire level -> incident fires.
      - ``cross-resolve``: value below the resolve level -> incident resolves.
      - ``in-hysteresis``: value between resolve and fire (flapping band).
    - ``below`` (ROAS; fires when value < threshold): fire = threshold, resolve above.
      - ``cross-fire``: value below the fire level -> incident fires.
      - ``cross-resolve``: value above the resolve level -> incident resolves.
      - ``in-hysteresis``: value between fire and resolve (flapping band).

    ``within`` is a member of the union for API completeness / future metric kinds and
    represents a value comfortably on the safe side of the fire level with no resolve
    boundary involved; for the two current directions it collapses into the
    cross-resolve or in-hysteresis band and is treated as a no-op by the FSM.
    """
    if rule.direction == "below":
        fire = rule.threshold
        resolve = rule.threshold * (1 + (1 - rule.resolve_factor))
        if value < fire:
            return CROSS_FIRE
        if value > resolve:
            return CROSS_RESOLVE
        return IN_HYSTERESIS
    # above
    fire = rule.threshold
    resolve = rule.threshold * rule.resolve_factor
    if value > fire:
        return CROSS_FIRE
    if value < resolve:
        return CROSS_RESOLVE
    return IN_HYSTERESIS


def evaluate(metrics: List[NormMetric], cfg: AppConfig) -> List[RuleEval]:
    """Evaluate every relevant metric against its effective rule.

    Only metrics governed by a configured rule (``cost_result_pen`` / ``roas``) are
    evaluated; the metric's effective rule is resolved per campaign via
    ``effective_threshold``.
    """
    evals: List[RuleEval] = []
    for m in metrics:
        metric = m.metric
        # Only evaluate metrics that have a governing rule in the default set.
        if metric not in cfg.default_rules:
            continue
        # RULE (Estado): only ACTIVE (ON) campaigns are monitored. Inactive (OFF)
        # campaigns are IGNORED — they must never alert even if a metric crosses a
        # threshold.
        if not m.active:
            continue
        # RULE (ROAS=0): a ROAS of exactly 0 means no revenue data to interpret; it
        # must NEVER alert (no FIRED/ALERTA, REMINDER, or RESOLVED). Only
        # 0 < ROAS < threshold can cross-fire.
        if metric == "roas" and m.value_normalized == 0:
            continue
        rule = effective_threshold(cfg, m.campaign, metric)
        level = classify(m.value_normalized, rule)
        evals.append(
            RuleEval(
                campaign=m.campaign,
                metric=metric,
                value=m.value_normalized,
                effective=rule,
                level=level,
            )
        )
    return evals
