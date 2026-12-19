import hashlib
import json
import os

import pytest

from src.delivery_callback import build_payload, send_batch_callbacks, send_callback


def test_delivery_callback_payload_contains_counts_and_only_failed_hashes(monkeypatch):
    monkeypatch.setenv("TRACE_ID", "prstk-jin10-abcd")
    monkeypatch.setenv("DELIVERY_STATUS", "partial")
    monkeypatch.setenv("DELIVERED_COUNT", "4")
    monkeypatch.setenv("FAILED_COUNT", "1")
    monkeypatch.setenv("FAILED_RECIPIENT_HASHES", "abc123,def456")
    monkeypatch.setenv("RELEASE_ID", "release-123")
    monkeypatch.setenv("SNAPSHOT_ID", "market-123")
    monkeypatch.setenv("DELIVERY_RECEIPT_KIND", "production")
    monkeypatch.setenv("NOTIFICATION_KEYS", "n-1,n-2,n-1")
    payload = build_payload()
    assert payload["trace_id"] == "prstk-jin10-abcd"
    assert payload["delivery_status"] == "partial"
    assert payload["delivered_count"] == 4
    assert payload["failed_recipient_hashes"] == ["abc123", "def456"]
    assert payload["release_id"] == "release-123"
    assert payload["snapshot_id"] == "market-123"
    assert payload["receipt_kind"] == "production"
    assert payload["notification_keys"] == ["n-1", "n-2"]
    assert "chat_id" not in str(payload)


def test_delivery_callback_preserves_release_bound_financialjuice_trace(monkeypatch):
    monkeypatch.setenv("TRACE_ID", "brief-fj-trace")
    monkeypatch.setenv("DELIVERY_STATUS", "delivered")
    monkeypatch.setenv("DELIVERED_COUNT", "1")
    monkeypatch.setenv("FAILED_COUNT", "0")
    monkeypatch.setenv("RELEASE_ID", "release-fj-1")
    monkeypatch.setenv("SNAPSHOT_ID", "market-fj-1")
    digest = hashlib.sha256(b"fj-observation").hexdigest()
    monkeypatch.setenv("FINANCIALJUICE_TRACE", json.dumps({
        "observation_id_hash": digest,
        "item_id": "fj-item-1",
        "event_cluster_key": "cluster-fj-1",
        "vendor_importance": 9,
        "prstk_risk": {"prstk_risk_level": "R2"},
        "notification_reason": "vendor_priority_importance_ge_8",
        "release_id": "release-fj-1",
        "snapshot_id": "market-fj-1",
        "delivery_status": "delivered",
    }))
    payload = build_payload()
    trace = payload["financialjuice_delivery_trace"]
    assert trace["observation_id_hash"] == digest
    assert trace["release_id"] == "release-fj-1"
    assert "fj-observation" not in str(trace)


def test_delivery_callback_preserves_priority_reference(monkeypatch):
    monkeypatch.setenv("TRACE_ID", "fj-priority-trace")
    monkeypatch.setenv("DELIVERY_STATUS", "delivered")
    monkeypatch.setenv("DELIVERED_COUNT", "1")
    monkeypatch.setenv("FAILED_COUNT", "0")
    monkeypatch.setenv("RELEASE_ID", "release-fj-2")
    monkeypatch.setenv("SNAPSHOT_ID", "market-fj-2")
    monkeypatch.setenv("FINANCIALJUICE_TRACE", json.dumps({
        "priority_pending_ref": "fj-ref-2",
        "release_id": "release-fj-2",
        "snapshot_id": "market-fj-2",
    }))
    payload = build_payload()
    assert payload["financialjuice_delivery_trace"]["priority_pending_ref"] == "fj-ref-2"


def test_delivery_callback_rejects_mismatched_financialjuice_release(monkeypatch):
    monkeypatch.setenv("TRACE_ID", "brief-fj-trace")
    monkeypatch.setenv("RELEASE_ID", "release-real")
    monkeypatch.setenv("SNAPSHOT_ID", "market-real")
    monkeypatch.setenv("FINANCIALJUICE_TRACE", json.dumps({"release_id": "release-other"}))
    with pytest.raises(ValueError, match="release_id"):
        build_payload()


def test_delivery_callback_posts_to_worker_endpoint(monkeypatch):
    monkeypatch.setenv("TRACE_ID", "worker-trace")
    monkeypatch.setenv("RELEASE_ID", "release-worker")
    monkeypatch.setenv("SNAPSHOT_ID", "snapshot-worker")
    monkeypatch.setenv("DELIVERY_RECEIPT_KIND", "photo_smoke")
    monkeypatch.setenv("DELIVERY_STATUS", "delivered")
    monkeypatch.setenv("DELIVERED_COUNT", "1")
    monkeypatch.setenv("FAILED_COUNT", "0")
    monkeypatch.setenv("RECEIPT_CALLBACK_URL", "https://worker.example/api/delivery-receipt")
    monkeypatch.setenv("DELIVERY_RECEIPT_SHARED_SECRET", "test-only-secret")
    monkeypatch.delenv("RAILWAY_STATUS_URL", raising=False)
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

    def post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return Response()

    monkeypatch.setattr("src.delivery_callback.requests.post", post)
    assert send_callback() is True
    assert captured["url"] == "https://worker.example/api/delivery-receipt"
    assert captured["headers"]["X-PRSTK-Signature"].startswith("sha256=")
    assert "test-only-secret" not in captured["data"].decode()


def test_delivery_callback_falls_back_to_railway_when_worker_is_unavailable(monkeypatch):
    monkeypatch.setenv("TRACE_ID", "fallback-trace")
    monkeypatch.setenv("RELEASE_ID", "release-fallback")
    monkeypatch.setenv("SNAPSHOT_ID", "snapshot-fallback")
    monkeypatch.setenv("RECEIPT_CALLBACK_URL", "https://worker.example/api/delivery-receipt")
    monkeypatch.setenv("RAILWAY_STATUS_URL", "https://railway.example")
    monkeypatch.setenv("DELIVERY_RECEIPT_SHARED_SECRET", "worker-secret")
    monkeypatch.setenv("RAILWAY_STATUS_SHARED_SECRET", "railway-secret")
    calls = []

    class Response:
        def __init__(self, status_code):
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Response(503 if "worker.example" in url else 200)

    monkeypatch.setattr("src.delivery_callback.requests.post", post)
    monkeypatch.setattr("src.delivery_callback.time.sleep", lambda _seconds: None)
    assert send_callback() is True
    # Worker 5xx is retried (3 attempts) before Railway fallback.
    assert [url for url, _ in calls] == [
        "https://worker.example/api/delivery-receipt",
        "https://worker.example/api/delivery-receipt",
        "https://worker.example/api/delivery-receipt",
        "https://railway.example/delivery-status",
    ]
    assert calls[0][1]["headers"]["X-PRSTK-Signature"] != calls[-1][1]["headers"]["X-PRSTK-Signature"]


def test_delivery_callback_reports_both_backends_when_fallback_also_fails(monkeypatch):
    monkeypatch.setenv("TRACE_ID", "fallback-failed-trace")
    monkeypatch.setenv("RECEIPT_CALLBACK_URL", "https://worker.example/api/delivery-receipt")
    monkeypatch.setenv("RAILWAY_STATUS_URL", "https://railway.example")
    monkeypatch.setenv("DELIVERY_RECEIPT_SHARED_SECRET", "worker-secret")
    monkeypatch.setenv("RAILWAY_STATUS_SHARED_SECRET", "railway-secret")

    class Response:
        def raise_for_status(self):
            raise RuntimeError("HTTP 503")

    monkeypatch.setattr("src.delivery_callback.requests.post", lambda *args, **kwargs: Response())
    with pytest.raises(RuntimeError, match="backends unavailable"):
        send_callback()


def test_delivery_callback_batch_continues_and_binds_each_claim(monkeypatch, tmp_path):
    result_file = tmp_path / "batch.json"
    result_file.write_text(json.dumps([
        {
            "receipt_required": True, "notification_key": "claim-1", "trace_id": "trace-1",
            "release_id": "release", "snapshot_id": "snapshot", "delivery_status": "partial",
            "delivered_count": 2, "failed_count": 2, "failed_recipient_hashes": ["a1b2c3d4e5f6"],
        },
        {
            "receipt_required": True, "notification_key": "claim-2", "trace_id": "trace-2",
            "release_id": "release", "snapshot_id": "snapshot", "delivery_status": "delivered",
            "delivered_count": 4, "failed_count": 0, "failed_recipient_hashes": [],
        },
    ]), encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output.txt"))
    seen = []

    def fake_send_callback():
        seen.append((os.environ["TRACE_ID"], os.environ["NOTIFICATION_KEYS"]))
        if os.environ["TRACE_ID"] == "trace-1":
            raise RuntimeError("first callback unavailable")
        return True

    monkeypatch.setattr("src.delivery_callback.send_callback", fake_send_callback)
    with pytest.raises(RuntimeError, match="1 batch receipt callback"):
        send_batch_callbacks(result_file)

    assert seen == [("trace-1", "claim-1"), ("trace-2", "claim-2")]
    assert "callback_attempted_count=2" in (tmp_path / "output.txt").read_text(encoding="utf-8")


def test_delivery_callback_retries_5xx_and_connection_errors(monkeypatch):
    import requests

    monkeypatch.setenv("TRACE_ID", "retry-trace")
    monkeypatch.setenv("RECEIPT_CALLBACK_URL", "https://worker.example/api/delivery-receipt")
    monkeypatch.setenv("DELIVERY_RECEIPT_SHARED_SECRET", "worker-secret")
    monkeypatch.delenv("RAILWAY_STATUS_URL", raising=False)
    monkeypatch.setattr("src.delivery_callback.time.sleep", lambda _seconds: None)
    attempts = []

    class Response:
        def __init__(self, status_code):
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}")

    def post(url, **kwargs):
        attempts.append(url)
        if len(attempts) == 1:
            raise requests.ConnectionError("connection reset")
        return Response(503 if len(attempts) == 2 else 200)

    monkeypatch.setattr("src.delivery_callback.requests.post", post)
    assert send_callback() is True
    assert len(attempts) == 3


def test_delivery_callback_does_not_retry_4xx(monkeypatch):
    import requests

    monkeypatch.setenv("TRACE_ID", "no-retry-trace")
    monkeypatch.setenv("RECEIPT_CALLBACK_URL", "https://worker.example/api/delivery-receipt")
    monkeypatch.setenv("DELIVERY_RECEIPT_SHARED_SECRET", "worker-secret")
    monkeypatch.delenv("RAILWAY_STATUS_URL", raising=False)
    monkeypatch.setattr("src.delivery_callback.time.sleep", lambda _seconds: None)
    attempts = []

    class Response:
        status_code = 401

        def raise_for_status(self):
            raise requests.HTTPError("HTTP 401")

    def post(url, **kwargs):
        attempts.append(url)
        return Response()

    monkeypatch.setattr("src.delivery_callback.requests.post", post)
    with pytest.raises(requests.HTTPError, match="401"):
        send_callback()
    assert len(attempts) == 1
