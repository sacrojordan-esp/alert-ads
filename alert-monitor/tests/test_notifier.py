"""Unit tests for the Telegram notifier (T11).

Covers ``format_message`` templates (spec §6 FIRED/REMINDER; RESOLVED was removed by
product decision) and
``send_telegram`` retry/backoff + failure surfaces using an injected ``httpx.Client``
(design §7.2). ``strict_tdd: false`` -> recommended, non-blocking.
"""

from __future__ import annotations

from fsm import EVENT_FIRED, EVENT_REMINDER, IncidentEvent


def _event(kind: str) -> IncidentEvent:
    return IncidentEvent(
        kind=kind,
        campaign="Campana Alpha",
        metric="cost_result_pen",
        value=80,
        threshold=60,
        currency="PEN",
        fired_at="2026-07-31T09:00:00.000Z",
        check_ts="2026-07-31T10:00:00.000Z",
    )


def test_format_message_fired_template():
    from notifier import format_message

    msg = format_message(_event(EVENT_FIRED))
    # Exact 3-line format: header / campaign / comparison.
    assert msg == "🚨 *ALERTA*\nCampana Alpha\nS/.80 > S/.60"
    # The old detail lines (Métrica / Umbral / Estado / ⏱ timestamp) are gone.
    assert "Métrica:" not in msg
    assert "Umbral:" not in msg
    assert "Estado:" not in msg
    assert "⏱" not in msg
    assert "2026-07-31T10:00:00.000Z" not in msg  # check_ts no longer rendered
    assert "Incidente activo desde" not in msg


def test_format_message_fired_comparison_per_metric():
    from dataclasses import replace

    from notifier import format_message

    base = _event(EVENT_FIRED)

    # (c) ROAS is dimensionless: no currency, below-threshold "<".
    roas = format_message(replace(base, metric="roas", value=1.47, threshold=2, currency=""))
    assert roas == "🚨 *ALERTA*\nCampana Alpha\nROAS 1.47 < 2"

    # (b) Defensive USD event: both value AND threshold are shown as PEN equivalent
    # (x3.5), so 80 USD -> S/.280 and threshold 60 -> S/.210. Never "$80 > $60".
    usd = format_message(replace(base, metric="cost_result_usd", value=80, threshold=60, currency="USD"))
    assert usd == "🚨 *ALERTA*\nCampana Alpha\nS/.280 > S/.210"
    assert "$" not in usd

    # (a) PEN cost event: soles pass through unchanged.
    pen = format_message(replace(base, metric="cost_result_pen", value=80, threshold=60, currency="PEN"))
    assert pen == "🚨 *ALERTA*\nCampana Alpha\nS/.80 > S/.60"

    # PEN is the default path too when currency is empty but the metric is a cost one.
    no_cur = format_message(replace(base, metric="cost_result_pen", value=60, threshold=60, currency=""))
    assert no_cur == "🚨 *ALERTA*\nCampana Alpha\nS/.60 > S/.60"


def test_format_message_reminder_template():
    from notifier import format_message

    msg = format_message(_event(EVENT_REMINDER))
    # Exact 3-line format (explicit user request): header / campaign / comparison.
    assert msg == "🔁 *RECORDATORIO*\nCampana Alpha\nS/.80 > S/.60"
    # The old detail lines (Métrica / Umbral / Incidente activo desde) are gone.
    assert "Métrica:" not in msg
    assert "Umbral:" not in msg
    assert "Incidente activo desde" not in msg
    assert "2026-07-31T09:00:00.000Z" not in msg  # fired_at no longer rendered


def test_format_message_reminder_comparison_per_metric():
    from dataclasses import replace

    from notifier import format_message

    base = _event(EVENT_REMINDER)

    # (c) ROAS is dimensionless: no currency, below-threshold "<".
    roas = format_message(replace(base, metric="roas", value=1.47, threshold=2, currency=""))
    assert roas == "🔁 *RECORDATORIO*\nCampana Alpha\nROAS 1.47 < 2"

    # (b) Defensive USD event: both value AND threshold are shown as PEN equivalent
    # (x3.5), so 80 USD -> S/.280 and threshold 60 -> S/.210. Never "$80 > $60".
    usd = format_message(replace(base, metric="cost_result_usd", value=80, threshold=60, currency="USD"))
    assert usd == "🔁 *RECORDATORIO*\nCampana Alpha\nS/.280 > S/.210"
    assert "$" not in usd

    # (a) PEN cost event: soles pass through unchanged.
    pen = format_message(replace(base, metric="cost_result_pen", value=80, threshold=60, currency="PEN"))
    assert pen == "🔁 *RECORDATORIO*\nCampana Alpha\nS/.80 > S/.60"

    # PEN is the default path too when currency is empty but the metric is a cost one.
    no_cur = format_message(replace(base, metric="cost_result_pen", value=60, threshold=60, currency=""))
    assert no_cur == "🔁 *RECORDATORIO*\nCampana Alpha\nS/.60 > S/.60"


def test_format_message_none_is_empty():
    from notifier import format_message

    assert format_message(_event("NONE")) == ""


class _FakeResponse:
    """Minimal httpx-like response with a JSON body."""

    def __init__(self, status_code: int, json_body=None):
        self.status_code = status_code
        self._body = json_body if json_body is not None else {}

    def json(self):
        return self._body


class _FakeClient:
    """Injected client that feeds responses per call (for retry/backoff tests)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.posted_payloads = []

    def post(self, url, json=None):
        self.calls.append(url)
        self.posted_payloads.append(json)
        resp = self.responses.pop(0) if self.responses else _FakeResponse(500)
        return resp

    def close(self):
        pass


def test_send_telegram_ok_with_mocked_client():
    from notifier import send_telegram

    client = _FakeClient([_FakeResponse(200, {"ok": True, "description": "OK"})])
    res = send_telegram(
        _event(EVENT_FIRED),
        bot_token="tok",
        chat_id="chat",
        timeout=3,
        retries=2,
        backoff_base_seconds=0.0,
        client=client,  # type: ignore[arg-type]
    )
    assert res.ok is True
    assert res.http_status == 200
    assert res.error is None
    assert res.attempts == 1
    # Correct endpoint + HTML body contract.
    assert "api.telegram.org" in client.calls[0]
    payload = client.posted_payloads[0]
    assert payload["chat_id"] == "chat"
    assert payload["parse_mode"] == "HTML"
    assert payload["disable_web_page_preview"] is True
    assert "🚨" in payload["text"]


def test_send_telegram_retries_server_error_then_ok():
    from notifier import send_telegram

    client = _FakeClient(
        [
            _FakeResponse(500, {}),
            _FakeResponse(200, {"ok": True}),
        ]
    )
    res = send_telegram(
        _event(EVENT_REMINDER),
        bot_token="tok",
        chat_id="chat",
        timeout=3,
        retries=2,
        backoff_base_seconds=0.0,
        client=client,  # type: ignore[arg-type]
    )
    assert res.ok is True
    assert res.attempts == 2  # first 500 retried, second ok


def test_send_telegram_api_nonok_does_not_retry_and_not_ok():
    from notifier import send_telegram

    # Telegram API-level error (ok:false) returns ok=False, does not advance last_notified.
    client = _FakeClient([_FakeResponse(200, {"ok": False, "description": "Bad token"})])
    res = send_telegram(
        _event(EVENT_FIRED),
        bot_token="bad",
        chat_id="chat",
        timeout=3,
        retries=2,
        backoff_base_seconds=0.0,
        client=client,  # type: ignore[arg-type]
    )
    assert res.ok is False
    assert res.error is not None
    assert res.attempts == 1  # non-retryable API error surfaced immediately
