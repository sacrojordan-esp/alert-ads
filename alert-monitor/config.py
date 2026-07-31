"""Configuration loading and validation for the campaign-metric alert monitor.

Loads a YAML config file (path from ``CONFIG_PATH`` env, else a default next to
this module), validates it strictly and fail-fast, and exposes typed accessors.

Design contract (see design.md / spec.md):
- frozen dataclasses for typed records;
- ``load_config`` uses ``yaml.safe_load``;
- strict validation (required keys, ``direction in {above, below}``, finite
  positive thresholds, ``resolve_factor > 0``, etc.); any violation logs at error
  and exits with code 2 (fail fast) rather than running with partial rules;
- ``effective_threshold`` merges campaign override -> default per metric.

``strict_tdd: false`` in config; tests are recommended verification, not blocking.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, NoReturn, Optional

import yaml

log = logging.getLogger(__name__)

#: Environment variable that overrides the default config path.
CONFIG_PATH_ENV = "CONFIG_PATH"

#: Default config file name looked up next to this module when CONFIG_PATH is unset.
_DEFAULT_CONFIG_FILENAME = "config.yaml"
_DEV_FALLBACK_FILENAME = "config.example.yaml"

_VALID_DIRECTIONS = frozenset({"above", "below"})

_METRICS = frozenset({"cost_result_pen", "roas"})


@dataclass(frozen=True)
class HttpConfig:
    """HTTP fetch behavior (timeout, retries, backoff)."""

    timeout_seconds: int
    retries: int
    backoff_base_seconds: float


@dataclass(frozen=True)
class TelegramConfig:
    """Names of the env vars holding the Telegram bot token / chat id."""

    bot_token_env: str
    chat_id_env: str


@dataclass(frozen=True)
class RuleSpec:
    """A single metric rule (threshold + direction + hysteresis resolve factor)."""

    threshold: float
    direction: str
    resolve_factor: float = 0.9


@dataclass(frozen=True)
class CampaignRules:
    """Per-campaign metric overrides; ``None`` means "inherit the default rule"."""

    cost_result_pen: Optional[RuleSpec] = None
    roas: Optional[RuleSpec] = None


@dataclass(frozen=True)
class AppConfig:
    """Fully loaded and validated application configuration."""

    target_url: str
    html_url: str
    poll_interval_minutes: int
    jitter_seconds: int
    http: HttpConfig
    telegram: TelegramConfig
    reminder_interval_minutes: int
    default_rules: Dict[str, RuleSpec] = field(default_factory=dict)
    campaign_overrides: Dict[str, CampaignRules] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #


def _fail(message: str, path: str = "<config>") -> NoReturn:
    """Log the validation error at error level and fail fast with exit code 2."""
    log.error("Invalid config (%s): %s", path, message)
    raise SystemExit(2)


def _require_keys(data: Mapping[str, Any], keys: list[str], scope: str) -> None:
    for key in keys:
        if key not in data:
            _fail(f"missing required key '{key}'", scope)


def _parse_rule(value: Any, scope: str, default_resolve_factor: float) -> RuleSpec:
    if not isinstance(value, Mapping):
        _fail("rule must be a mapping", scope)
    _require_keys(value, ["threshold", "direction"], scope)

    try:
        threshold = float(value["threshold"])
    except (TypeError, ValueError):
        _fail("threshold must be a finite number", scope)
    if threshold <= 0:
        _fail("threshold must be positive", scope)

    direction = value["direction"]
    if direction not in _VALID_DIRECTIONS:
        _fail(
            f"direction must be one of {sorted(_VALID_DIRECTIONS)}, got "
            f"{direction!r}",
            scope,
        )

    resolve_factor = value.get("resolve_factor", default_resolve_factor)
    try:
        resolve_factor = float(resolve_factor)
    except (TypeError, ValueError):
        _fail("resolve_factor must be a finite number", scope)
    if resolve_factor <= 0:
        _fail("resolve_factor must be positive", scope)

    return RuleSpec(
        threshold=threshold,
        direction=direction,
        resolve_factor=resolve_factor,
    )


def _parse_default_rules(raw_rules: Mapping[str, Any], resolve_factor: float) -> Dict[str, RuleSpec]:
    raw_default = raw_rules.get("default")
    if not isinstance(raw_default, Mapping):
        _fail("rules.default must be a mapping", "rules.default")
    missing = _METRICS - set(raw_default.keys())
    if missing:
        _fail(
            f"rules.default must define every referenced metric; missing: "
            f"{sorted(missing)}",
            "rules.default",
        )
    rules: Dict[str, RuleSpec] = {}
    for metric in sorted(_METRICS):
        value = raw_default.get(metric)
        if value is None:
            _fail(f"rules.default.{metric} is required", "rules.default")
        rules[metric] = _parse_rule(
            value, f"rules.default.{metric}", resolve_factor
        )
    return rules


def _parse_campaign_overrides(
    raw_campaigns: Any, resolve_factor: float
) -> Dict[str, CampaignRules]:
    if raw_campaigns is None:
        return {}
    if not isinstance(raw_campaigns, Mapping):
        _fail("rules.campaigns must be a mapping", "rules.campaigns")
    overrides: Dict[str, CampaignRules] = {}
    for campaign, metrics in raw_campaigns.items():
        if not isinstance(metrics, Mapping):
            _fail(f"rules.campaigns.{campaign} must be a mapping", "rules.campaigns")
        cr = CampaignRules()
        if "cost_result_pen" in metrics:
            cr_cost = _parse_rule(
                metrics["cost_result_pen"],
                f"rules.campaigns.{campaign}.cost_result_pen",
                resolve_factor,
            )
            cr = CampaignRules(cost_result_pen=cr_cost, roas=cr.roas)
        if "roas" in metrics:
            cr_roas = _parse_rule(
                metrics["roas"], f"rules.campaigns.{campaign}.roas", resolve_factor
            )
            cr = CampaignRules(cost_result_pen=cr.cost_result_pen, roas=cr_roas)
        overrides[campaign] = cr
    return overrides


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def load_config(path: Path | str | None = None) -> AppConfig:
    """Load and validate the YAML config file at ``path`` (Path or str).

    If ``path`` is ``None``, resolve it from the ``CONFIG_PATH`` env var, else the
    default ``config.yaml`` / ``config.example.yaml`` next to this module.

    On any validation or YAML error, logs at error and exits with code 2
    (fail fast).
    """
    if path is not None and not isinstance(path, Path):
        path = Path(path)

    if path is None:
        env_path = os.environ.get(CONFIG_PATH_ENV)
        if env_path:
            path = Path(env_path)
        else:
            base = Path(__file__).resolve().parent
            path = base / _DEFAULT_CONFIG_FILENAME
            if not path.exists():
                dev_fallback = base / _DEV_FALLBACK_FILENAME
                if dev_fallback.exists():
                    log.warning(
                        "Config file %s not found; falling back to %s (%s present).",
                        _DEFAULT_CONFIG_FILENAME,
                        _DEV_FALLBACK_FILENAME,
                        dev_fallback,
                    )
                    path = dev_fallback

    if not path.exists():
        _fail(f"config file not found: {path}", str(path))

    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh)
    except yaml.YAMLError as exc:
        _fail(f"invalid YAML: {exc}", str(path))
    except OSError as exc:
        _fail(f"cannot read config file: {exc}", str(path))

    if not isinstance(raw, Mapping):
        _fail("config root must be a mapping", str(path))

    _require_keys(raw, ["target", "poll_interval_minutes", "jitter_seconds", "http", "rules"], str(path))

    target = raw["target"]
    if not isinstance(target, Mapping):
        _fail("target must be a mapping", "target")
    _require_keys(target, ["url", "source"], "target")
    source = target["source"]
    if not isinstance(source, Mapping):
        _fail("target.source must be a mapping", "target.source")
    _require_keys(source, ["html_url"], "target.source")

    try:
        poll_interval = int(raw["poll_interval_minutes"])
    except (TypeError, ValueError):
        _fail("poll_interval_minutes must be an integer", "poll_interval_minutes")
    if poll_interval <= 0:
        _fail("poll_interval_minutes must be positive", "poll_interval_minutes")

    try:
        jitter = int(raw["jitter_seconds"])
    except (TypeError, ValueError):
        _fail("jitter_seconds must be an integer", "jitter_seconds")
    if jitter < 0:
        _fail("jitter_seconds must be >= 0", "jitter_seconds")

    http_raw = raw["http"]
    if not isinstance(http_raw, Mapping):
        _fail("http must be a mapping", "http")
    _require_keys(http_raw, ["timeout_seconds", "retries", "backoff_base_seconds"], "http")
    try:
        timeout_seconds = int(http_raw["timeout_seconds"])
    except (TypeError, ValueError):
        _fail("http.timeout_seconds must be an integer", "http.timeout_seconds")
    if timeout_seconds <= 0:
        _fail("http.timeout_seconds must be positive", "http.timeout_seconds")
    try:
        retries = int(http_raw["retries"])
    except (TypeError, ValueError):
        _fail("http.retries must be an integer", "http.retries")
    if retries < 0:
        _fail("http.retries must be >= 0", "http.retries")
    try:
        backoff_base_seconds = float(http_raw["backoff_base_seconds"])
    except (TypeError, ValueError):
        _fail("http.backoff_base_seconds must be a number", "http.backoff_base_seconds")
    if backoff_base_seconds <= 0:
        _fail("http.backoff_base_seconds must be positive", "http.backoff_base_seconds")

    telegram_raw = raw.get("telegram", {})
    if not isinstance(telegram_raw, Mapping):
        _fail("telegram must be a mapping (or absent for defaults)", "telegram")
    bot_token_env = telegram_raw.get("bot_token_env", "TELEGRAM_BOT_TOKEN")
    chat_id_env = telegram_raw.get("chat_id_env", "TELEGRAM_CHAT_ID")
    if not isinstance(bot_token_env, str) or not bot_token_env:
        _fail("telegram.bot_token_env must be a non-empty string", "telegram.bot_token_env")
    if not isinstance(chat_id_env, str) or not chat_id_env:
        _fail("telegram.chat_id_env must be a non-empty string", "telegram.chat_id_env")

    rules_raw = raw["rules"]
    if not isinstance(rules_raw, Mapping):
        _fail("rules must be a mapping", "rules")

    try:
        reminder_interval = int(rules_raw.get("reminder_interval_minutes", 60))
    except (TypeError, ValueError):
        _fail("rules.reminder_interval_minutes must be an integer", "rules.reminder_interval_minutes")
    if reminder_interval <= 0:
        _fail("rules.reminder_interval_minutes must be positive", "rules.reminder_interval_minutes")

    try:
        resolve_factor = float(rules_raw.get("resolve_factor", 0.9))
    except (TypeError, ValueError):
        _fail("rules.resolve_factor must be a number", "rules.resolve_factor")
    if resolve_factor <= 0:
        _fail("rules.resolve_factor must be positive", "rules.resolve_factor")

    default_rules = _parse_default_rules(rules_raw, resolve_factor)
    campaign_overrides = _parse_campaign_overrides(
        rules_raw.get("campaigns"), resolve_factor
    )

    return AppConfig(
        target_url=target["url"],
        html_url=source["html_url"],
        poll_interval_minutes=poll_interval,
        jitter_seconds=jitter,
        http=HttpConfig(
            timeout_seconds=timeout_seconds,
            retries=retries,
            backoff_base_seconds=backoff_base_seconds,
        ),
        telegram=TelegramConfig(
            bot_token_env=bot_token_env,
            chat_id_env=chat_id_env,
        ),
        reminder_interval_minutes=reminder_interval,
        default_rules=default_rules,
        campaign_overrides=campaign_overrides,
    )


def effective_threshold(cfg: AppConfig, campaign: str, metric: str) -> RuleSpec:
    """Return the effective rule for a campaign/metric.

    Merge rule: campaign override -> default, per metric. A campaign may override
    one metric while inheriting the default for another.
    """
    override = cfg.campaign_overrides.get(campaign)
    if override is not None:
        candidate = getattr(override, metric, None)
        if candidate is not None:
            return candidate
    return cfg.default_rules[metric]
