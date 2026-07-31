"""Unit tests for config loading / validation (design §6, spec §3).

Covers AC #9 (per-campaign override applies, others keep the default) and the
fail-fast paths (missing key / bad direction / invalid YAML / non-positive values)
raised as SystemExit with code 2. Uses the committed ``config.example.yaml`` where
possible.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from config import AppConfig, CampaignRules, RuleSpec, effective_threshold, load_config

_CONFIG_FILE = Path(__file__).resolve().parent.parent / "config.example.yaml"


def test_load_config_from_example() -> None:
    """AC #9 / sanity: the committed example config loads into a valid object."""
    cfg = load_config(_CONFIG_FILE)
    assert isinstance(cfg, AppConfig)
    assert cfg.target_url == "http://177.7.32.52:5001/"
    assert cfg.html_url == "/main-content"
    assert cfg.poll_interval_minutes == 5
    assert cfg.jitter_seconds == 30
    assert cfg.http.timeout_seconds == 15
    assert cfg.http.retries == 2
    assert cfg.http.backoff_base_seconds == 2.0
    assert cfg.telegram.bot_token_env == "TELEGRAM_BOT_TOKEN"
    assert cfg.telegram.chat_id_env == "TELEGRAM_CHAT_ID"
    assert cfg.reminder_interval_minutes == 60
    assert "cost_result_pen" in cfg.default_rules
    assert "roas" in cfg.default_rules


def _load_from_text(text: str) -> AppConfig:
    """Write a temp YAML string to a file, load it, return the config."""
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
        fh.write(text)
        tmp_path = fh.name
    try:
        return load_config(Path(tmp_path))
    finally:
        Path(tmp_path).unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# Fail-fast (SystemExit with code 2) paths
# --------------------------------------------------------------------------- #


def test_load_config_invalid_yaml_exits_2() -> None:
    with pytest.raises(SystemExit) as exc_info:
        _load_from_text("target: [unclosed")
    assert exc_info.value.code == 2


def test_load_config_missing_key_exits_2() -> None:
    body = """
target:
  url: "http://example.test/"
  source:
    html_url: "/main-content"
poll_interval_minutes: 5
jitter_seconds: 30
http:
  timeout_seconds: 15
  retries: 2
  backoff_base_seconds: 2.0
rules:
  default:
    cost_result_pen: {threshold: 60, direction: above}
    roas: {threshold: 2.0, direction: below}
  reminder_interval_minutes: 60
  resolve_factor: 0.9
"""
    # Missing http section -> SystemExit(2)
    body = body.replace("http:\n  timeout_seconds: 15\n  retries: 2\n  backoff_base_seconds: 2.0\n", "")
    with pytest.raises(SystemExit) as exc_info:
        _load_from_text(body)
    assert exc_info.value.code == 2


def test_load_config_bad_direction_exits_2() -> None:
    body = """
target:
  url: "http://example.test/"
  source:
    html_url: "/main-content"
poll_interval_minutes: 5
jitter_seconds: 30
http:
  timeout_seconds: 15
  retries: 2
  backoff_base_seconds: 2.0
rules:
  default:
    cost_result_pen: {threshold: 60, direction: sideways}
    roas: {threshold: 2.0, direction: below}
  reminder_interval_minutes: 60
  resolve_factor: 0.9
"""
    with pytest.raises(SystemExit) as exc_info:
        _load_from_text(body)
    assert exc_info.value.code == 2


def test_load_config_non_positive_threshold_exits_2() -> None:
    body = """
target:
  url: "http://example.test/"
  source:
    html_url: "/main-content"
poll_interval_minutes: 5
jitter_seconds: 30
http:
  timeout_seconds: 15
  retries: 2
  backoff_base_seconds: 2.0
rules:
  default:
    cost_result_pen: {threshold: 0, direction: above}
    roas: {threshold: 2.0, direction: below}
  reminder_interval_minutes: 60
  resolve_factor: 0.9
"""
    with pytest.raises(SystemExit) as exc_info:
        _load_from_text(body)
    assert exc_info.value.code == 2


# --------------------------------------------------------------------------- #
# effective_threshold merge (AC #9)
# --------------------------------------------------------------------------- #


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


def test_effective_threshold_override_wins_for_campaign() -> None:
    cfg = _make_cfg()
    rule = effective_threshold(cfg, "Campana Alpha", "cost_result_pen")
    assert rule.threshold == 45


def test_effective_threshold_inherits_default_for_other_metric() -> None:
    """Campana Beta overrides ROAS only; cost_result_pen inherits the default (AC #9)."""
    cfg = _make_cfg()
    roas_rule = effective_threshold(cfg, "Campana Beta", "roas")
    assert roas_rule.threshold == 2.5
    pen_rule = effective_threshold(cfg, "Campana Beta", "cost_result_pen")
    assert pen_rule.threshold == 60


def test_effective_threshold_default_for_unknown_campaign() -> None:
    cfg = _make_cfg()
    rule = effective_threshold(cfg, "Campaña Desconocida", "cost_result_pen")
    assert rule.threshold == 60
