"""Offline checks for the durable per-recipient Telegram delivery guard."""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import pytest
import requests

from src import telegram_delivery_guard as guard
from src.deep_link_router import parse_deep_link, resolve_deep_link


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("RECEIPT_CALLBACK_URL", "https://example.test/api/delivery-receipt")
    monkeypatch.setenv("DELIVERY_RECEIPT_SHARED_SECRET", "offline-test-secret")


def test_guard_signs_exact_body_and_rewrites_only_receipt_endpoint(configured, monkeypatch):
    calls = []

    class Response:
        ok = True

        def json(self):
            return {"ok": True, "status": "reserved"}

    def post(url, *, data, headers, timeout):
        calls.append((url, data, headers, timeout))
        return Response()

    monkeypatch.setattr(guard.requests, "post", post)
    assert guard._post({"operation": "reserve", "a": 1})["status"] == "reserved"
    url, body, headers, timeout = calls[0]
    assert url == "https://example.test/api/delivery-attempts"
    assert json.loads(body) == {"operation": "reserve", "a": 1}
    assert headers["X-PRSTK-Signature"] == "sha256=" + hmac.new(
        b"offline-test-secret", body, hashlib.sha256
    ).hexdigest()
    assert timeout == 10


@pytest.mark.parametrize("kind", ["transport", "http", "invalid_json", "invalid_body", "not_ok"])
def test_guard_rejects_untrustworthy_worker_responses(configured, monkeypatch, kind):
    class Response:
        ok = kind != "http"
        status_code = 503

        def json(self):
            if kind == "invalid_json":
                raise ValueError("bad response")
            return [] if kind == "invalid_body" else {"ok": False}

    def post(*args, **kwargs):
        if kind == "transport":
            raise requests.Timeout("unknown")
        return Response()

    monkeypatch.setattr(guard.requests, "post", post)
    reason = {
        "transport": "delivery_guard_transport_unknown",
        "http": "delivery_guard_http_503",
    }.get(kind, "delivery_guard_response_invalid")
    with pytest.raises(guard.DeliveryGuardError, match=reason):
        guard._post({"operation": "reserve"})


def test_guard_rejects_missing_configuration_and_naive_deadline(monkeypatch):
    monkeypatch.delenv("RECEIPT_CALLBACK_URL", raising=False)
    with pytest.raises(guard.DeliveryGuardError, match="delivery_guard_not_configured"):
        guard._target_url()
    monkeypatch.setenv("RECEIPT_CALLBACK_URL", "https://example.test/wrong")
    with pytest.raises(guard.DeliveryGuardError, match="delivery_guard_endpoint_invalid"):
        guard._target_url()
    with pytest.raises(guard.DeliveryGuardError, match="delivery_guard_deadline_invalid"):
        guard.resolve_deadline(datetime(2026, 12, 3))
    with pytest.raises(guard.DeliveryGuardError, match="delivery_guard_identity_missing"):
        guard._identity("", "recipient")


def test_guard_reserve_then_start_uses_same_hashed_identity(monkeypatch):
    calls = []

    def post(payload):
        calls.append(payload)
        return {"status": "reserved" if payload["operation"] == "reserve" else "sending"}

    monkeypatch.setattr(guard, "_post", post)
    deadline = datetime(2026, 12, 3, 6, 30, tzinfo=UTC)
    result = guard.reserve_and_start(notification_key="slot", chat_id="recipient", deadline_at=deadline)
    assert result.allowed and result.status == "sending"
    assert [call["operation"] for call in calls] == ["reserve", "start"]
    assert calls[0]["attempt_id"] == calls[1]["attempt_id"] == result.attempt_id
    assert calls[0]["notification_hash"] == calls[1]["notification_hash"] == hashlib.sha256(b"slot").hexdigest()
    assert calls[0]["recipient_hash"] == calls[1]["recipient_hash"] == hashlib.sha256(b"recipient").hexdigest()
    assert calls[0]["deadline_at"] == "2026-12-03T06:30:00Z"


@pytest.mark.parametrize("status", ["delivered", "delivery_unknown", "sending", "terminal_failed"])
def test_guard_never_starts_a_nonreserved_attempt(monkeypatch, status):
    calls = []
    monkeypatch.setattr(guard, "_post", lambda payload: calls.append(payload) or {"status": status})
    result = guard.reserve_and_start(
        notification_key="slot", chat_id="recipient", deadline_at=datetime(2026, 12, 3, tzinfo=UTC)
    )
    assert not result.allowed and result.status == status
    assert [call["operation"] for call in calls] == ["reserve"]


def test_guard_rejects_invalid_retry_timestamp_without_starting(monkeypatch):
    calls = []
    monkeypatch.setattr(
        guard, "_post", lambda payload: calls.append(payload) or {"status": "retryable_failed", "retry_after_at": "bad"}
    )
    with pytest.raises(guard.DeliveryGuardError, match="delivery_guard_response_invalid"):
        guard.reserve_and_start(
            notification_key="slot", chat_id="recipient", deadline_at=datetime(2026, 12, 3, tzinfo=UTC)
        )
    assert len(calls) == 1


def test_guard_result_requires_valid_status_and_preserves_retry_time(monkeypatch):
    calls = []
    monkeypatch.setattr(guard, "_post", lambda payload: calls.append(payload) or {"status": "retryable_failed"})
    retry = datetime(2026, 12, 3, 7, tzinfo=UTC)
    assert guard.record_result(
        notification_key="slot", chat_id="recipient", attempt_id="attempt",
        status="retryable_failed", retry_after_at=retry,
    ) == "retryable_failed"
    assert calls[0]["retry_after_at"] == "2026-12-03T07:00:00Z"
    with pytest.raises(guard.DeliveryGuardError, match="delivery_guard_result_invalid"):
        guard.record_result(notification_key="slot", chat_id="recipient", attempt_id="attempt", status="invented")
    assert len(calls) == 1
    assert guard.resolve_deadline("2026-12-03T15:00:00+08:00") == retry
    assert guard.default_realtime_deadline(retry) == retry + timedelta(minutes=15)


@pytest.mark.parametrize(
    "changed",
    [
        {"source_key": "other"},
        {"snapshot_id": "other"},
        {"observation_id": "other"},
        {"snapshot_id": ""},
        {"observation_id": ""},
    ],
)
def test_historical_deep_link_never_remaps_different_event_lineage(changed):
    link = parse_deep_link("https://example.test/app?alert=alert-1&release=old&snapshot=s1&observation=o1")
    historical = {
        "alert_id": "alert-1", "notification_id": "event-1", "source_key": "news",
        "snapshot_id": "s1", "observation_id": "o1", "canonical_content_hash": "same",
    }
    latest = {**historical, **changed}
    result = resolve_deep_link(
        link, manifest={"release_id": "new"}, alerts=[latest],
        historical_alerts=[historical], latest_alerts=[latest],
    )
    assert result["status"] == "archived"
    assert result["resolution"] == "historical_exact"
    assert result["alert"] == historical


def test_current_release_deep_link_refuses_alert_from_another_snapshot():
    link = parse_deep_link("https://example.test/app?alert=alert-1&release=r1&snapshot=s1")
    result = resolve_deep_link(
        link, manifest={"release_id": "r1", "market_snapshot_id": "s1"},
        alerts=[{"alert_id": "alert-1", "snapshot_id": "other"}],
    )
    assert result["status"] == "archived"
    assert result["message"] == "alert snapshot mismatch"
