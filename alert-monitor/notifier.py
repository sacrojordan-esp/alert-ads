"""Telegram notifier for the campaign-metric alert monitor.

Design contract (design.md §2/§6, spec §6):
- ``format_message(event)`` produces the FIRED / REMINDER / RESOLVED HTML-markup
  templates from spec §6 (with emojis and the campaign / metric / threshold / status /
  timestamp fields).
- ``send_telegram(event, *, bot_token, chat_id, timeout, retries,
  backoff_base_seconds) -> SendResult`` POSTs
  ``https://api.telegram.org/bot<token>/sendMessage`` with body
  ``{chat_id, text, parse_mode: "HTML", disable_web_page_preview: true}`` and applies a
  bounded retry with exponential backoff on failure (connection / timeout / server).

Token and chat_id are passed as arguments (never read from env here), so the notifier is
injectable and mockable: a caller can pass an optional ``client`` (an ``httpx.Client``) so
tests can exercise retry / backoff and the failure surfaces without a real Telegram server
(design §7.2). A confirmed-send outcome drives store timestamp advancement in the caller;
a failed send MUST NOT advance ``last_notified_at``.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
import typing
from typing import Optional

try:
    import httpx
except ImportError:  # pragma: no cover - surfaced clearly at call time
    httpx = None  # type: ignore[assignment]

from fsm import EVENT_FIRED, EVENT_REMINDER, EVENT_RESOLVED, IncidentEvent
from normalizer import FX_USD_TO_PEN

log = logging.getLogger(__name__)

API_ROOT = "https://api.telegram.org"


@dataclass(frozen=True)
class SendResult:
    """Structured outcome of a ``send_telegram`` attempt.

    ``http_status`` mirrors the Telegram API ``ok``/response; ``error`` carries the last
    failure reason (network / timeout / non-ok response); ``attempts`` is the number of
    actual POST attempts made.
    """

    ok: bool
    http_status: Optional[int] = None
    error: Optional[str] = None
    attempts: int = 1


#: Human-readable labels per metric key, used by ``format_message``.
_METRIC_LABELS = {
    "cost_result_pen": "Costo/resultado (S/)",
    "cost_result_usd": "Costo/resultado (USD)",
    "roas": "ROAS",
}


def _metric_label(metric: str) -> str:
    return _METRIC_LABELS.get(metric, metric)


def _fmt_number(value: float) -> str:
    """Render a value without noisy float artifacts (e.g. ``60`` not ``60.0``)."""
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _reminder_comparison(event: IncidentEvent) -> str:
    """Third REMINDER line: metric-specific, direction-aware comparison.

    ROAS is a below-threshold signal (``<``, no currency symbol); cost metrics are
    above-threshold (``>``) and are ALWAYS reported as their PEN equivalent
    (``S/.``), never with ``$``: the user measures every threshold in soles, so a USD
    event is converted (value AND threshold) with ``FX_USD_TO_PEN`` before rendering.
    """
    value = _fmt_number(event.value)
    threshold = _fmt_number(event.threshold)
    if event.metric == "roas":
        return f"ROAS {value} < {threshold}"
    if event.metric in ("cost_result_pen", "cost_result_usd"):
        pen_value = event.value
        pen_threshold = event.threshold
        if (event.currency or "").upper() == "USD":
            pen_value *= FX_USD_TO_PEN
            pen_threshold *= FX_USD_TO_PEN
        return f"S/.{_fmt_number(pen_value)} > S/.{_fmt_number(pen_threshold)}"
    return f"{value} > {threshold}"


def format_message(event: IncidentEvent) -> str:
    """Build the HTML-message text for a ``FIRED`` / ``REMINDER`` / ``RESOLVED`` event.

    Templates follow spec §6 (HTML markup). An unknown/``NONE`` kind returns an empty
    string (the caller should never notify on NONE).
    """
    metric_label = _metric_label(event.metric)
    value = _fmt_number(event.value)
    threshold = _fmt_number(event.threshold)
    currency = event.currency or ""
    currency_suffix = f" {currency}" if currency else ""

    if event.kind == EVENT_FIRED:
        check_ts = event.check_ts or ""
        return (
            "🚨 *ALERTA* — {campaign}\n"
            "Métrica: {metric} ({value})\n"
            "Umbral: {threshold}{currency}\n"
            "Estado: 🔴 Incendio\n"
            "⏱ {check_ts}"
        ).format(
            campaign=event.campaign,
            metric=metric_label,
            value=value,
            threshold=threshold,
            currency=currency_suffix,
            check_ts=check_ts,
        )

    if event.kind == EVENT_REMINDER:
        return (
            "🔁 *RECORDATORIO*\n"
            "{campaign}\n"
            "{comparison}"
        ).format(
            campaign=event.campaign,
            comparison=_reminder_comparison(event),
        )

    if event.kind == EVENT_RESOLVED:
        check_ts = event.check_ts or ""
        return (
            "✅ *RESUELTO* — {campaign}\n"
            "Métrica: {metric} ({value})\n"
            "Umbral: {threshold}{currency}\n"
            "Resuelto a las: {check_ts}"
        ).format(
            campaign=event.campaign,
            metric=metric_label,
            value=value,
            threshold=threshold,
            currency=currency_suffix,
            check_ts=check_ts,
        )

    return ""


def _backoff(attempt: int, base: float) -> float:
    """Exponential backoff ``base * 2^attempt`` (first retry-1 pause is ``base``)."""
    return base * (2**attempt)


def send_telegram(
    event: IncidentEvent,
    *,
    bot_token: str,
    chat_id: str,
    timeout: int,
    retries: int,
    backoff_base_seconds: float,
    client: Optional["httpx.Client"] = None,
) -> SendResult:
    """POST a Telegram ``sendMessage`` for ``event`` with bounded retry + backoff.

    Returns a ``SendResult``; never raises on network/HTTP/Telegram errors. ``client`` is
    an optional injectable ``httpx.Client`` for test mocking (design §7.2). ``bot_token``
    and ``chat_id`` are passed in (never read from env here). The token is never logged.
    Only a successful send returns ``ok=True``.
    """
    if httpx is None:  # pragma: no cover - dependency missing
        return SendResult(
            ok=False,
            http_status=None,
            error="httpx is not installed",
            attempts=1,
        )

    request_id = uuid.uuid4().hex[:8]
    url = f"{API_ROOT}/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": format_message(event),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    close_client = False
    if client is None:
        try:
            client = httpx.Client(timeout=httpx.Timeout(timeout))
        except Exception as exc:  # pragma: no cover - client construction
            return SendResult(
                ok=False,
                http_status=None,
                error=f"failed to create httpx client: {exc}",
                attempts=1,
            )
        close_client = True

    http = typing.cast("httpx.Client", client)

    max_attempts = max(retries + 1, 1)
    attempts = 0
    last_status: Optional[int] = None
    last_error: Optional[str] = None

    try:
        for attempt in range(max_attempts):
            attempts += 1
            try:
                resp = http.post(url, json=payload)
                last_status = resp.status_code
                if resp.status_code >= 500:
                    last_error = f"HTTP {resp.status_code} server error"
                else:
                    try:
                        data = resp.json()
                    except Exception:  # noqa: BLE001 - non-JSON body
                        data = {}
                    # Telegram returns HTTP 200 with `ok:false` for API-level errors.
                    if data.get("ok"):
                        return SendResult(
                ok=True,
                http_status=last_status,
                error=None,
                attempts=attempts,
                        )
                    last_error = data.get("description") or f"Telegram API error (status {resp.status_code})"
                    # API-level non-ok (e.g. bad token / chat): retrying won't help, stop.
                    break
            except httpx.TimeoutException as exc:
                last_error = f"timeout on attempt {attempts}: {exc}"
                log.debug("request_id=%s attempt=%d timeout", request_id, attempts)
            except httpx.HTTPError as exc:
                last_error = f"http error on attempt {attempts}: {exc}"
                log.debug("request_id=%s attempt=%d http error", request_id, attempts)
            except Exception as exc:  # noqa: BLE001 - defensive, never raise to caller
                last_error = f"unexpected error on attempt {attempts}: {exc}"
                log.debug("request_id=%s attempt=%d unexpected error", request_id, attempts)

            if attempt < max_attempts - 1:
                delay = _backoff(attempt, backoff_base_seconds)
                log.debug(
                    "request_id=%s retrying in %.2fs (attempt %d/%d)",
                    request_id,
                    delay,
                    attempts,
                    max_attempts,
                )
                time.sleep(delay)
    finally:
        if close_client:
            close = getattr(client, "close", None)
            if callable(close):
                close()

    return SendResult(
        ok=False,
        http_status=last_status,
        error=last_error or "unknown send failure",
        attempts=attempts,
    )
