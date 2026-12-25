import hashlib
import json
from pathlib import Path

import pytest
import requests

from src.release_gate import (
    ReleaseGateResult,
    _fetch_public_release_artifacts,
    _http_status,
    _is_retryable_http_error,
    _load_release_artifacts,
    _public_target_errors,
    _request_timeout,
    _response_body,
    _safe_diagnostic_outputs,
    _trusted_previous_hash,
    _utc_timestamp,
    _validate_bootstrap_artifact,
    _validate_public_alert_target,
    _write_gate_result,
    verify_release_for_delivery,
)
from src.release_manifest import build_release_manifest, sha256_file, write_release_manifest


def _ready_release(tmp_path):
    data = tmp_path / "site" / "data"
    data.mkdir(parents=True)
    (data / "market.json").write_text(json.dumps({
        "generated_at": "2026-08-04T10:00:00+08:00",
        "snapshot_id": "market-12345678",
        "indices": [], "quotes": [], "source_health": {},
    }), encoding="utf-8")
    (data / "research-report.json").write_text(json.dumps({
        "schema_version": "2.0", "generated_at": "2026-08-04T10:00:00+08:00",
        "snapshot_id": "research-12345678", "candidates": [], "health": {},
        "scan_mode": "production", "scan_scope": "full", "publish_eligible": True,
        "production_eligible": True, "universe_expected": 1, "universe_scanned": 1,
        "universe_completed": 1, "universe_failed": 0,
        "run_id": "fixture-research-run",
        "research_run": {
            "run_id": "fixture-research-run",
            "source_commit_sha": "f" * 40,
            "scan_mode": "production", "scan_scope": "full",
            "run_started_at": "2026-08-04T09:59:00+00:00",
            "run_finished_at": "2026-08-04T10:00:00+00:00",
            "producer": "src.run_research_report",
        },
        "sources": [
            {
                "market": market,
                "strategy": strategy,
                "scan_state": "complete",
                "candidate_state": "no_candidates",
                "requested": 1,
                "requested_records": 1,
                "universe_scanned": 1,
                "complete_records": 1,
                "failed_records": 0,
                "visible_candidates": 0,
            }
            for market, strategy in (
                ("taiwan", "momentum"),
                ("taiwan", "price_action"),
                ("taiwan", "resonance"),
                ("taiwan", "value"),
                ("us", "momentum"),
                ("us", "price_action"),
                ("us", "resonance"),
                ("us", "value"),
            )
        ],
    }), encoding="utf-8")
    (data / "event-ledger.json").write_text(json.dumps({"schema_version": 1, "retention_days": 30, "events": {}}), encoding="utf-8")
    manifest = build_release_manifest(root=tmp_path, require_production_research=True)
    write_release_manifest(manifest, data / "release-manifest.json")
    return data / "release-manifest.json", manifest


def _public_response(body: bytes, value=None):
    class Response:
        content = body

        def raise_for_status(self):
            return None

        def json(self):
            return value if value is not None else json.loads(body.decode("utf-8"))

    return Response()


def _public_artifact_response(manifest, data, url):
    path = url.split("?", 1)[0]
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if name == "release-manifest.json":
        body = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
        return _public_response(body, manifest)
    return _public_response((data / name).read_bytes())


def test_release_gate_exposes_safe_reconciled_diagnostics_without_urls():
    result = ReleaseGateResult(
        allowed=False,
        error_category="public_manifest_stale",
        http_status=200,
        attempts=({
            "error_category": "public_manifest_stale",
            "http_status": 200,
            "manifest_url": "https://example.invalid/private?signature=must-not-leak",
            "error": "public manifest release_id does not match local release",
        },),
    )

    diagnostics = _safe_diagnostic_outputs(result)

    assert diagnostics == {
        "attempt_count": "1",
        "last_attempt_error_category": "public_manifest_stale",
        "last_attempt_http_status": "200",
    }
    assert "signature" not in repr(diagnostics)
    assert "example.invalid" not in repr(diagnostics)


def test_release_gate_rejects_unrecognized_diagnostic_category():
    result = ReleaseGateResult(
        allowed=False,
        error_category="https://untrusted.invalid/private",
    )

    assert _safe_diagnostic_outputs(result)["last_attempt_error_category"] == "unknown"


def test_release_gate_accepts_ready_matching_snapshot(tmp_path):
    path, manifest = _ready_release(tmp_path)
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is True
    assert result.release_id == manifest["release_id"]


def test_release_gate_rejects_external_observation_lineage_mismatch(tmp_path):
    path, manifest = _ready_release(tmp_path)
    market_path = path.parent / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["external_observations"] = [{"observation_id": "fj-1", "source": "financialjuice"}]
    market_path.write_text(json.dumps(market), encoding="utf-8")
    manifest.update({
        "external_observation_count": 0,
        "external_observation_ids_hash": "0" * 64,
        "external_observation_sources": [],
    })
    manifest["artifact_hashes"]["market.json"] = sha256_file(market_path)
    write_release_manifest(manifest, path)
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is False
    assert any("external observation" in error for error in result.errors)


def test_release_gate_rejects_non_numeric_external_observation_count(tmp_path):
    path, manifest = _ready_release(tmp_path)
    manifest.update({
        "external_observation_count": "unknown",
        "external_observation_ids_hash": "0" * 64,
        "external_observation_sources": [],
    })
    write_release_manifest(manifest, path)
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is False
    assert any("count" in error for error in result.errors)


def test_release_gate_validates_release_bound_news_artifact(tmp_path):
    path, manifest = _ready_release(tmp_path)
    data = path.parent
    news = {
        "schema_version": "1.0",
        "snapshot_id": "news-12345678",
        "market_snapshot_id": manifest["market_snapshot_id"],
        "provider_registry": [{"provider_id": "sec", "domains": ["sec.gov"]}],
        "stories": [{
            "story_id": "news-story-1234",
            "provider": "sec", "source_tier": "official", "authority_tier": "official",
            "title": "Public filing", "canonical_url": "https://www.sec.gov/a",
            "market": "us", "dedupe_key": "publicfiling", "public_safe": True,
        }],
        "interest_graph": {}, "status": "ready",
    }
    news_path = data / "news.json"
    news_path.write_text(json.dumps(news), encoding="utf-8")
    manifest["artifact_paths"]["news.json"] = "data/news.json"
    manifest["artifact_hashes"]["news.json"] = sha256_file(news_path)
    manifest["news_snapshot_id"] = news["snapshot_id"]
    manifest["news_status"] = "ready"
    write_release_manifest(manifest, path)

    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is True

    news["market_snapshot_id"] = "market-other"
    news_path.write_text(json.dumps(news), encoding="utf-8")
    manifest["artifact_hashes"]["news.json"] = sha256_file(news_path)
    write_release_manifest(manifest, path)
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is False
    assert any("news artifact market_snapshot_id" in error for error in result.errors)


def test_release_gate_accepts_multi_market_news_release_envelope(tmp_path):
    path, manifest = _ready_release(tmp_path)
    data = path.parent
    registry = [
        {"provider_id": "sec", "domains": ["sec.gov"]},
        {"provider_id": "twse", "domains": ["twse.com.tw"]},
    ]
    news = {
        "schema_version": "1.0",
        "snapshot_id": "news-multi-1234",
        "market_snapshot_id": manifest["market_snapshot_id"],
        "provider_registry": registry,
        "markets": {
            "taiwan": {
                "schema_version": "1.0", "provider_registry": registry,
                "stories": [{
                    "story_id": "news-twse-1234", "provider": "twse",
                    "source_tier": "official", "authority_tier": "official",
                    "title": "TWSE notice", "canonical_url": "https://www.twse.com.tw/a",
                    "market": "taiwan", "dedupe_key": "twsenotice", "public_safe": True,
                }], "interest_graph": {}, "status": "ready",
            },
            "us": {
                "schema_version": "1.0", "provider_registry": registry,
                "stories": [{
                    "story_id": "news-sec-1234", "provider": "sec",
                    "source_tier": "official", "authority_tier": "official",
                    "title": "SEC filing", "canonical_url": "https://www.sec.gov/a",
                    "market": "us", "dedupe_key": "secfiling", "public_safe": True,
                }], "interest_graph": {}, "status": "ready",
            },
        },
        "status": "ready",
    }
    news_path = data / "news.json"
    news_path.write_text(json.dumps(news), encoding="utf-8")
    manifest["artifact_paths"]["news.json"] = "data/news.json"
    manifest["artifact_hashes"]["news.json"] = sha256_file(news_path)
    manifest["news_snapshot_id"] = news["snapshot_id"]
    manifest["news_status"] = "ready"
    write_release_manifest(manifest, path)
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is True

    news["markets"]["us"]["stories"][0]["market"] = "taiwan"
    news_path.write_text(json.dumps(news), encoding="utf-8")
    manifest["artifact_hashes"]["news.json"] = sha256_file(news_path)
    write_release_manifest(manifest, path)
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is False


def test_release_gate_loads_and_validates_release_bound_source_health(tmp_path):
    data = tmp_path / "site" / "data"
    data.mkdir(parents=True)
    health = {
        "status": "healthy",
        "sources": [{"key": "market", "status": "healthy", "semantic_state": "healthy"}],
        "event_scan": {"status": "no_event"},
    }
    (data / "market.json").write_text(json.dumps({"generated_at": "2026-08-04T10:00:00+00:00", "snapshot_id": "market-12345678", "indices": [], "quotes": [], "source_health": health}), encoding="utf-8")
    (data / "research-report.json").write_text(json.dumps({"schema_version": "2.0", "generated_at": "2026-08-04T10:00:00+00:00", "snapshot_id": "research-12345678", "sources": [], "candidates": [], "health": {}}), encoding="utf-8")
    (data / "event-ledger.json").write_text(json.dumps({"schema_version": 1, "retention_days": 30, "events": {}}), encoding="utf-8")
    manifest = build_release_manifest(root=tmp_path)
    write_release_manifest(manifest, data / "release-manifest.json")
    artifacts, errors = _load_release_artifacts(manifest, site_root=tmp_path / "site")
    assert errors == []
    assert artifacts["source-health.json"]["market_snapshot_id"] == manifest["market_snapshot_id"]
    assert verify_release_for_delivery(manifest_path=data / "release-manifest.json", expected_snapshot_id="market-12345678").allowed


def test_release_gate_accepts_ready_legacy_research_snapshot(tmp_path):
    """A valid rollback release may predate the production scan contract."""
    path, manifest = _ready_release(tmp_path)
    research_path = tmp_path / "site" / "data" / "research-report.json"
    legacy = {
        "schema_version": "1.0",
        "generated_at": "2026-08-04T10:00:00+08:00",
        "snapshot_id": "research-12345678",
        "sources": [],
        "candidates": [],
        "health": {},
    }
    research_path.write_text(json.dumps(legacy), encoding="utf-8")
    manifest["artifact_hashes"]["research-report.json"] = sha256_file(research_path)
    write_release_manifest(manifest, path)
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is True


def test_release_gate_public_source_health_artifact_is_hash_and_schema_checked(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    data = path.parent
    health = {
        "status": "healthy",
        "sources": [{"key": "TWSE", "name": "TWSE", "status": "healthy", "semantic_state": "healthy"}],
        "event_scan": {"status": "no_event"},
        "missing_source_count": 0,
        "runtime_failure_count": 0,
        "configuration_missing_count": 0,
    }
    source_health = {
        "schema_version": "1.0",
        "snapshot_id": "market-12345678-health",
        "market_snapshot_id": "market-12345678",
        "generated_at": "2026-08-04T10:00:00+00:00",
        "source_health": health,
    }
    health_path = data / "source-health.json"
    health_path.write_text(json.dumps(source_health), encoding="utf-8")
    manifest["artifact_paths"]["source-health.json"] = "data/source-health.json"
    manifest["artifact_hashes"]["source-health.json"] = sha256_file(health_path)
    write_release_manifest(manifest, path)
    monkeypatch.setattr(
        "src.release_gate.requests.get",
        lambda url, **kwargs: _public_artifact_response(manifest, data, url),
    )
    loaded, errors = _fetch_public_release_artifacts(
        manifest, public_url="https://example.test/", timeout=1,
    )
    assert errors == []
    assert loaded["source-health.json"]["market_snapshot_id"] == "market-12345678"

    source_health["source_health"]["missing_source_count"] = 1
    health_path.write_text(json.dumps(source_health), encoding="utf-8")
    manifest["artifact_hashes"]["source-health.json"] = sha256_file(health_path)
    write_release_manifest(manifest, path)
    _, errors = _fetch_public_release_artifacts(
        manifest, public_url="https://example.test/", timeout=1,
    )
    assert any("missing_source_count" in error for error in errors)


def test_release_gate_rejects_source_health_binding_mismatch(tmp_path):
    path, manifest = _ready_release(tmp_path)
    data = path.parent
    health = {
        "schema_version": "1.0",
        "snapshot_id": "wrong-health",
        "market_snapshot_id": "market-12345678",
        "generated_at": "2026-08-04T10:00:00+00:00",
        "source_health": {"status": "healthy", "sources": [], "event_scan": {"status": "no_event"}},
    }
    health_path = data / "source-health.json"
    health_path.write_text(json.dumps(health), encoding="utf-8")
    manifest["artifact_paths"]["source-health.json"] = "data/source-health.json"
    manifest["artifact_hashes"]["source-health.json"] = sha256_file(health_path)
    write_release_manifest(manifest, path)
    artifacts, errors = _load_release_artifacts(manifest, site_root=tmp_path / "site")
    assert artifacts["source-health.json"]["snapshot_id"] == "wrong-health"
    from src.artifact_contract import validate_source_health_artifact
    assert any("does not match" in error for error in validate_source_health_artifact(health))


def test_release_gate_strict_mode_blocks_legacy_research_snapshot(tmp_path):
    path, manifest = _ready_release(tmp_path)
    research_path = tmp_path / "site" / "data" / "research-report.json"
    legacy = {
        "schema_version": "1.0",
        "generated_at": "2026-08-04T10:00:00+00:00",
        "snapshot_id": "research-12345678",
        "sources": [],
        "candidates": [],
        "health": {},
    }
    research_path.write_text(json.dumps(legacy), encoding="utf-8")
    manifest["artifact_hashes"]["research-report.json"] = sha256_file(research_path)
    write_release_manifest(manifest, path)
    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id="market-12345678",
        require_production_research=True,
    )
    assert result.allowed is False
    assert any("not a production scan" in error for error in result.errors)


def test_release_gate_strict_mode_blocks_stale_research_marker(tmp_path):
    path, manifest = _ready_release(tmp_path)
    manifest["research_freshness"] = "stale"
    write_release_manifest(manifest, path)
    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id="market-12345678",
        require_production_research=True,
    )
    assert result.allowed is False
    assert "research_freshness is not fresh" in ";".join(result.errors)


def test_release_gate_blocks_snapshot_mismatch(tmp_path):
    path, _ = _ready_release(tmp_path)
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-other")
    assert result.allowed is False
    assert "does not match prepared snapshot" in ";".join(result.errors)


def test_release_gate_blocks_tampered_artifact(tmp_path):
    path, _ = _ready_release(tmp_path)
    (tmp_path / "site" / "data" / "market.json").write_text("{}", encoding="utf-8")
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is False
    assert any("hash mismatch" in error for error in result.errors)


def test_release_gate_revalidates_artifact_semantics(tmp_path):
    path, manifest = _ready_release(tmp_path)
    event_path = tmp_path / "site" / "data" / "event-ledger.json"
    event_path.write_text(json.dumps({
        "schema_version": 1,
        "retention_days": 30,
        "events": {
            "event-12345678": {
                "canonical_key": "different-key",
                "event_type": "macro",
                "source_url": "https://example.com/event",
                "source_domain": "example.com",
                "first_discovered_at": "2026-08-04T10:00:00+00:00",
                "updated_at": "2026-08-04T10:05:00+00:00",
                "verified_sources": ["https://example.com/event"],
            }
        },
    }), encoding="utf-8")
    manifest["artifact_hashes"]["event-ledger.json"] = sha256_file(event_path)
    write_release_manifest(manifest, path)
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is False
    assert any("canonical_key" in error for error in result.errors)


def test_release_gate_retries_pages_propagation_until_release_matches(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    data = tmp_path / "site" / "data"

    class Response:
        def __init__(self, release_id):
            self.release_id = release_id
            self.content = json.dumps({
                "status": "ready", "release_id": release_id,
                "market_snapshot_id": "market-12345678",
                "created_at": "2026-08-01T00:00:00Z" if release_id == "release-old" else manifest["created_at"],
            }).encode("utf-8")
            self.status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "status": "ready",
                "release_id": self.release_id,
                "market_snapshot_id": "market-12345678",
                "created_at": "2026-08-01T00:00:00Z" if self.release_id == "release-old" else manifest["created_at"],
            }

    calls = {"manifest": 0}

    def get(url, **kwargs):
        if url.split("?", 1)[0].endswith("release-manifest.json"):
            calls["manifest"] += 1
            if calls["manifest"] == 1:
                return Response("release-old")
            return _public_artifact_response(manifest, data, url)
        return _public_artifact_response(manifest, data, url)

    monkeypatch.setattr("src.release_gate.requests.get", get)
    monkeypatch.setattr("src.release_gate.time.sleep", lambda *_args: None)

    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id="market-12345678",
        public_url="https://example.test/",
        public_attempts=2,
        public_delay=0,
    )

    assert result.allowed is True
    assert result.gate_status == "allowed"
    assert len(result.attempts) == 2
    assert result.attempts[0]["error_category"] == "public_manifest_stale"


def test_release_gate_retries_transient_transport_failure_without_stale_diagnostic_leak(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    data = path.parent
    calls = {"manifest": 0}

    class Response:
        status_code = 200

        def __init__(self, release_id):
            self.release_id = release_id

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "status": "ready",
                "release_id": self.release_id,
                "market_snapshot_id": "market-12345678",
                "created_at": "2026-08-01T00:00:00Z" if self.release_id == "release-old" else manifest["created_at"],
            }

    def get(url, **_kwargs):
        if url.split("?", 1)[0].endswith("release-manifest.json"):
            calls["manifest"] += 1
            if calls["manifest"] == 1:
                return Response("release-old")
            if calls["manifest"] == 2:
                raise requests.ConnectionError("temporary network failure")
        return _public_artifact_response(manifest, data, url)

    monkeypatch.setattr("src.release_gate.requests.get", get)
    monkeypatch.setattr("src.release_gate.time.sleep", lambda *_args: None)
    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id="market-12345678",
        public_url="https://example.test/",
        public_attempts=3,
        public_delay=0,
    )

    assert result.allowed is True
    assert len(result.attempts) == 3
    assert result.attempts[0]["actual_release_id"] == "release-old"
    assert result.attempts[1]["actual_release_id"] == ""
    assert result.attempts[1]["retryable"] is True
    assert result.attempts[2]["actual_release_id"] == manifest["release_id"]


def test_release_gate_does_not_retry_permanent_http_contract_failure(tmp_path, monkeypatch):
    path, _ = _ready_release(tmp_path)

    def reject(*_args, **_kwargs):
        response = type("Response", (), {"status_code": 403})()
        error = requests.HTTPError("forbidden")
        error.response = response
        raise error

    monkeypatch.setattr("src.release_gate.requests.get", reject)
    result = verify_release_for_delivery(
        manifest_path=path,
        public_url="https://example.test/",
        public_attempts=6,
        public_delay=0,
    )

    assert result.allowed is False
    assert result.error_category == "public_content_mismatch"
    assert result.http_status == 403
    assert result.retryable is False
    assert len(result.attempts) == 1


def test_release_gate_blocks_public_snapshot_mismatch(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "status": "ready",
                "release_id": manifest["release_id"],
                "market_snapshot_id": "market-old",
            }

    monkeypatch.setattr("src.release_gate.requests.get", lambda *args, **kwargs: Response())
    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id="market-12345678",
        public_url="https://example.test/",
        public_attempts=1,
        public_delay=0,
    )

    assert result.allowed is False
    assert "public manifest market snapshot does not match prepared snapshot" in ";".join(result.errors)


def test_release_gate_cache_busts_public_manifest_requests(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    data = tmp_path / "site" / "data"
    seen = {"manifest_url": ""}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "status": "ready",
                "release_id": manifest["release_id"],
                "market_snapshot_id": "market-12345678",
            }

    def get(url, **kwargs):
        seen["headers"] = kwargs["headers"]
        if url.split("?", 1)[0].endswith("release-manifest.json"):
            seen["manifest_url"] = url
            return _public_artifact_response(manifest, data, url)
        return _public_artifact_response(manifest, data, url)

    monkeypatch.setattr("src.release_gate.requests.get", get)
    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id="market-12345678",
        public_url="https://example.test/",
        public_attempts=1,
        public_delay=0,
    )

    assert result.allowed is True
    assert "release_id=" in seen["manifest_url"]
    assert "attempt=1" in seen["manifest_url"]
    assert seen["headers"]["Cache-Control"] == "no-cache, no-store"


def test_release_gate_retries_only_when_artifact_bytes_match_pinned_previous_manifest(tmp_path, monkeypatch):
    import copy
    from urllib.parse import parse_qs, urlsplit

    path, previous = _ready_release(tmp_path)
    data = path.parent
    previous_market = (data / "market.json").read_bytes()
    market = json.loads(previous_market)
    market["risk_summary"] = "new pinned market snapshot"
    (data / "market.json").write_text(json.dumps(market), encoding="utf-8")
    current = build_release_manifest(root=tmp_path, require_production_research=True)
    write_release_manifest(current, path)
    assert current["release_id"] != previous["release_id"]

    urls: list[str] = []

    def get(url, **_kwargs):
        urls.append(url)
        parts = urlsplit(url)
        name = parts.path.rsplit("/", 1)[-1]
        params = parse_qs(parts.query)
        if name == "release-manifest.json":
            return _public_response(json.dumps(current).encode(), current)
        if name == "market.json" and params.get("attempt") == ["1"]:
            return _public_response(previous_market)
        return _public_artifact_response(current, data, url)

    monkeypatch.setattr("src.release_gate.requests.get", get)
    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id=current["market_snapshot_id"],
        expected_release_id=current["release_id"],
        public_url="https://example.test/",
        public_attempts=2,
        public_delay=0,
        previous_manifest=copy.deepcopy(previous),
    )

    assert result.allowed is True
    assert len(result.attempts) == 2
    assert any("trusted previous release" in row.get("error", "") for row in result.attempts[:1])
    dependency_urls = [url for url in urls if not urlsplit(url).path.endswith("release-manifest.json")]
    assert dependency_urls
    for url in dependency_urls:
        query = parse_qs(urlsplit(url).query)
        assert query.get("release_id") == [current["release_id"]]
        assert query.get("expected_sha256")
        assert query.get("attempt")


def test_post_delivery_accepts_verified_original_release_after_sync_deadline(tmp_path, monkeypatch):
    import copy

    path, current = _ready_release(tmp_path)
    previous = copy.deepcopy(current)
    previous["release_id"] = "trusted-original-release"
    previous["created_at"] = "2026-10-28T00:00:00Z"
    target = {
        "notification_id": "notice-original",
        "release_id": previous["release_id"],
        "snapshot_id": current["market_snapshot_id"],
        "sha256": "a" * 64,
    }
    monkeypatch.setattr(
        "src.release_gate.requests.get",
        lambda *_args, **_kwargs: _public_response(json.dumps(previous).encode(), previous),
    )
    monkeypatch.setattr(
        "src.release_gate._fetch_public_release_artifacts",
        lambda *_args, **_kwargs: ({"market.json": {}, "research-report.json": {}, "event-ledger.json": {}}, []),
    )
    monkeypatch.setattr("src.release_gate._public_target_errors", lambda *_args, **_kwargs: [])

    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id=current["market_snapshot_id"],
        expected_release_id=current["release_id"],
        public_url="https://example.test/",
        public_timeout_seconds=0.5,
        public_delay=0.25,
        public_max_delay=0.25,
        expected_alert_targets=[target],
        previous_manifest=previous,
        post_delivery=True,
    )

    assert result.allowed is True
    assert result.public_sync_pending is True
    assert result.gate_status == "allowed_original_release_public_sync_pending"
    assert result.verified_original_release_id == "trusted-original-release"
    assert result.errors == ()


def test_post_delivery_does_not_treat_changed_previous_manifest_as_trusted(tmp_path, monkeypatch):
    import copy

    path, current = _ready_release(tmp_path)
    previous = copy.deepcopy(current)
    previous["release_id"] = "trusted-original-release"
    previous["created_at"] = "2026-10-28T00:00:00Z"
    remote = copy.deepcopy(previous)
    remote["artifact_hashes"]["event-ledger.json"] = "b" * 64
    monkeypatch.setattr(
        "src.release_gate.requests.get",
        lambda *_args, **_kwargs: _public_response(json.dumps(remote).encode(), remote),
    )
    monkeypatch.setattr(
        "src.release_gate._fetch_public_release_artifacts",
        lambda *_args, **_kwargs: ({"market.json": {}, "research-report.json": {}, "event-ledger.json": {}}, []),
    )
    monkeypatch.setattr("src.release_gate._public_target_errors", lambda *_args, **_kwargs: [])

    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id=current["market_snapshot_id"],
        expected_release_id=current["release_id"],
        public_url="https://example.test/",
        public_timeout_seconds=0.2,
        public_delay=0.1,
        public_max_delay=0.1,
        expected_alert_targets=[{
            "notification_id": "notice-original", "release_id": previous["release_id"],
            "snapshot_id": current["market_snapshot_id"], "sha256": "a" * 64,
        }],
        previous_manifest=previous,
        post_delivery=True,
    )

    assert result.allowed is False
    assert result.public_sync_pending is False
    assert result.verified_original_release_id == ""


def test_release_gate_result_artifact_is_bound_and_contains_no_signed_url(tmp_path, monkeypatch):
    from src.release_gate import ReleaseGateResult

    monkeypatch.setenv("GITHUB_RUN_ID", "123456")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    result = ReleaseGateResult(
        allowed=False,
        errors=("public artifact mismatch https://example.test/a?signature=secret",),
        expected_release_id="release-a",
        actual_release_id="release-b",
        attempts=({
            "attempt": 1,
            "manifest_url": "https://example.test/a?signature=secret",
            "error": "mismatch https://example.test/a?signature=secret",
            "error_category": "public_content_mismatch",
            "http_status": 200,
        },),
    )

    output = tmp_path / "gate.json"
    _write_gate_result(output, result, phase="pre_delivery")
    payload = json.loads(output.read_text(encoding="utf-8"))
    serialized = output.read_text(encoding="utf-8")
    assert payload["schema_version"] == "release-gate-result-v1"
    assert payload["run_id"] == "123456"
    assert payload["attempt"] == 2
    assert payload["expected_release_id"] == "release-a"
    assert "signature=secret" not in serialized
    assert "manifest_url" not in serialized


def test_release_gate_result_artifact_handles_invalid_attempt_and_mixed_attempt_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "not-an-integer")
    result = ReleaseGateResult(
        allowed=False,
        errors=("failed https://example.test/path?token=private",),
        attempts=("invalid-row", {"attempt": 2, "error": "rejected"}),
    )
    targets = [{"notification_id": f"notice-{index}", "sha256": "f" * 64} for index in range(12)]
    targets.append("invalid-target")
    output = tmp_path / "gate.json"

    _write_gate_result(output, result, phase="post_delivery", targets=targets)

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["attempt"] is None
    assert payload["first_failure_reason"] == "failed [url-redacted]"
    assert len(payload["attempts"]) == 1
    assert len(payload["alert_targets"]) == 10
    assert "token=private" not in output.read_text(encoding="utf-8")


def test_release_gate_streaming_response_body_is_bounded_and_deadline_aware(monkeypatch):
    class StreamingResponse:
        def __init__(self, chunks):
            self.chunks = chunks
            self.requested_chunk_size = None

        def iter_content(self, chunk_size):
            self.requested_chunk_size = chunk_size
            yield from self.chunks

    response = StreamingResponse([b"first", b"", b"second"])
    assert _response_body(response, deadline=None) == b"firstsecond"
    assert response.requested_chunk_size == 64 * 1024

    monkeypatch.setattr("src.release_gate.PUBLIC_ARTIFACT_MAX_BYTES", 3)
    with pytest.raises(ValueError, match="size limit"):
        _response_body(StreamingResponse([b"four"]), deadline=None)

    monkeypatch.setattr("src.release_gate.PUBLIC_ARTIFACT_MAX_BYTES", 100)
    ticks = iter([0.0, 2.0])
    monkeypatch.setattr("src.release_gate.time.monotonic", lambda: next(ticks))
    with pytest.raises(requests.Timeout, match="while reading body"):
        _response_body(StreamingResponse([b"x"]), deadline=1.0)

    class ContentResponse:
        content = b"body"

    monkeypatch.setattr("src.release_gate.time.monotonic", lambda: 2.0)
    with pytest.raises(requests.Timeout, match="while reading body"):
        _response_body(ContentResponse(), deadline=1.0)
    with pytest.raises(TypeError, match="does not expose a body"):
        _response_body(object(), deadline=None)


@pytest.mark.parametrize(
    "previous",
    [
        None,
        [],
        {"status": "invalid", "release_id": "old", "artifact_hashes": {}, "artifact_paths": {}},
        {"status": "ready", "release_id": "", "artifact_hashes": {}, "artifact_paths": {}},
        {"status": "ready", "release_id": "old", "artifact_hashes": [], "artifact_paths": {}},
        {"status": "ready", "release_id": "old", "artifact_hashes": {}, "artifact_paths": []},
        {"status": "ready", "release_id": "old", "artifact_hashes": {"market.json": "g" * 64}, "artifact_paths": {"market.json": "data/market.json"}},
        {"status": "ready", "release_id": "old", "artifact_hashes": {"market.json": "a" * 63}, "artifact_paths": {"market.json": "data/market.json"}},
        {"status": "ready", "release_id": "old", "artifact_hashes": {"market.json": "a" * 64}, "artifact_paths": {"market.json": "../market.json"}},
        {"status": "ready", "release_id": "old", "artifact_hashes": {"market.json": "a" * 64}, "artifact_paths": {"market.json": "/market.json"}},
        {"status": "ready", "release_id": "old", "artifact_hashes": {"market.json": "a" * 64}, "artifact_paths": {"market.json": r"data\market.json"}},
    ],
)
def test_trusted_previous_hash_rejects_incomplete_or_unsafe_evidence(previous):
    assert _trusted_previous_hash(previous, "market.json") == ""


def test_trusted_previous_hash_accepts_only_complete_published_evidence():
    digest = "a" * 64
    assert _trusted_previous_hash({
        "status": "ready_with_quarantine",
        "release_id": "release-old",
        "artifact_hashes": {"market.json": digest},
        "artifact_paths": {"market.json": "data/market.json"},
    }, "market.json") == digest


def test_public_target_errors_reports_invalid_rows_and_deduplicates_target_errors(monkeypatch):
    calls = []

    def validate(_loaded, _manifest, **kwargs):
        calls.append(kwargs)
        return ["bad identity", "bad identity"]

    monkeypatch.setattr("src.release_gate._validate_public_alert_target", validate)
    errors = _public_target_errors(
        {}, {}, targets=[None, {}, {"notification_id": "n" * 100}],
        public_url="https://example.test", timeout=1, deadline=10, attempt=2,
    )

    assert errors == [
        "alert " + "n" * 80 + ": bad identity",
        "click target alert contract is invalid",
        "click target alert identity is missing",
    ]
    assert calls[0]["attempt"] == 2


def test_release_gate_blocks_public_artifact_hash_mismatch(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    data = tmp_path / "site" / "data"

    def get(url, **kwargs):
        if url.split("?", 1)[0].endswith("release-manifest.json"):
            return _public_artifact_response(manifest, data, url)
        if url.split("?", 1)[0].endswith("market.json"):
            return _public_response(b"{\"tampered\":true}")
        return _public_artifact_response(manifest, data, url)

    monkeypatch.setattr("src.release_gate.requests.get", get)
    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id="market-12345678",
        public_url="https://example.test/",
        public_attempts=1,
        public_delay=0,
    )

    assert result.allowed is False
    diagnostic = ";".join(result.errors)
    assert "public artifact hash mismatch: market.json" in diagnostic
    assert "expected=" in diagnostic and "actual=" in diagnostic and "http_status=200" in diagnostic


def test_public_bundle_strict_mode_rejects_legacy_research(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    research_path = tmp_path / "site" / "data" / "research-report.json"
    legacy = {
        "schema_version": "1.0",
        "generated_at": "2026-08-04T10:00:00+00:00",
        "snapshot_id": "research-12345678",
        "sources": [], "candidates": [], "health": {},
    }
    research_path.write_text(json.dumps(legacy), encoding="utf-8")
    manifest["artifact_hashes"]["research-report.json"] = sha256_file(research_path)
    write_release_manifest(manifest, path)
    data = path.parent
    monkeypatch.setattr(
        "src.release_gate.requests.get",
        lambda url, **kwargs: _public_artifact_response(manifest, data, url),
    )
    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id="market-12345678",
        public_url="https://example.test/app",
        public_attempts=1,
        require_production_research=True,
    )
    assert result.allowed is False
    assert any("not a production scan" in error for error in result.errors)


def test_release_gate_writes_actions_output_as_key_value_lines(tmp_path, monkeypatch):
    path, _ = _ready_release(tmp_path)
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    # Importing the module entry point directly keeps this test independent
    # from a shell and verifies the format consumed by workflow expressions.
    from src import release_gate

    monkeypatch.setattr("sys.argv", ["release_gate", "--manifest", str(path)])
    assert release_gate.main() == 0
    text = Path(output).read_text(encoding="utf-8")
    assert "allowed=true" in text
    assert "release_id=" in text
    assert "gate_status=allowed" in text
    assert "attempts=[]" in text


def test_release_gate_cli_loads_exact_alert_targets_file(tmp_path, monkeypatch):
    from src import release_gate

    targets = [
        {"notification_id": "alert-a", "snapshot_id": "snapshot-a", "observation_id": "observation-a"},
        {"notification_id": "alert-b", "snapshot_id": "snapshot-b", "observation_id": "observation-b"},
    ]
    targets_file = tmp_path / "targets.json"
    targets_file.write_text(json.dumps(targets), encoding="utf-8")
    output = tmp_path / "github-output"
    captured = {}

    def allow_release(**kwargs):
        captured.update(kwargs)
        return ReleaseGateResult(
            allowed=True,
            release_id="release-current",
            snapshot_id="snapshot-current",
            gate_status="allowed",
            error_category="none",
        )

    monkeypatch.setattr(release_gate, "verify_release_for_delivery", allow_release)
    monkeypatch.setattr(
        "sys.argv",
        ["release_gate", "--expected-alert-targets-file", str(targets_file)],
    )
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    assert release_gate.main() == 0
    assert captured["expected_alert_targets"] == targets
    output_text = output.read_text(encoding="utf-8")
    assert "allowed=true" in output_text
    assert "release_id=release-current" in output_text


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ("{", "JSONDecodeError"),
        ("{}", "at most 10 records"),
        (json.dumps([{"notification_id": f"alert-{index}"} for index in range(11)]), "at most 10 records"),
    ],
)
def test_release_gate_cli_rejects_malformed_alert_target_files(tmp_path, monkeypatch, capsys, payload, reason):
    from src import release_gate

    targets_file = tmp_path / "targets.json"
    targets_file.write_text(payload, encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv",
        ["release_gate", "--expected-alert-targets-file", str(targets_file)],
    )

    assert release_gate.main() == 2
    assert reason in capsys.readouterr().err


def test_release_gate_fails_fast_when_local_release_identity_changes(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    calls = []
    monkeypatch.setattr("src.release_gate.requests.get", lambda *args, **kwargs: calls.append(args))

    result = verify_release_for_delivery(
        manifest_path=path,
        expected_release_id="release-from-preflight",
        expected_snapshot_id="market-12345678",
        public_url="https://example.test/",
    )

    assert result.allowed is False
    assert result.error_category == "local_release_identity_mismatch"
    assert result.expected_release_id == "release-from-preflight"
    assert result.actual_release_id == ""
    assert calls == []


@pytest.mark.parametrize(
    ("previous", "message"),
    [
        ({"status": "invalid", "release_id": "release-old"}, "not publishable"),
        ({"status": "ready", "release_id": "release-current"}, "identity is invalid"),
        ({"status": "ready", "release_id": "release-old", "artifact_hashes": {}, "artifact_paths": {}}, "incomplete: market.json"),
    ],
)
def test_release_gate_rejects_untrusted_previous_manifest_before_public_requests(tmp_path, monkeypatch, previous, message):
    path, manifest = _ready_release(tmp_path)
    calls = []
    monkeypatch.setattr("src.release_gate.requests.get", lambda *args, **kwargs: calls.append(args))
    if previous.get("release_id") == "release-current":
        previous["release_id"] = manifest["release_id"]

    result = verify_release_for_delivery(
        manifest_path=path,
        expected_release_id=manifest["release_id"],
        expected_snapshot_id=manifest["market_snapshot_id"],
        previous_manifest=previous,
        public_url="https://example.test/",
    )

    assert result.allowed is False
    assert any(message in error for error in result.errors)
    assert calls == []


def test_release_gate_cli_writes_result_contract_and_fails_if_result_cannot_be_saved(tmp_path, monkeypatch, capsys):
    from src import release_gate

    monkeypatch.setattr(
        release_gate,
        "verify_release_for_delivery",
        lambda **_kwargs: ReleaseGateResult(allowed=True, release_id="release-current", snapshot_id="snapshot-current"),
    )
    monkeypatch.setenv("GITHUB_RUN_ID", "8765")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    monkeypatch.setenv("GITHUB_SHA", "b" * 40)
    result_path = tmp_path / "results" / "gate.json"
    monkeypatch.setattr("sys.argv", ["release_gate", "--result-output", str(result_path)])

    assert release_gate.main() == 0
    saved = json.loads(result_path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == "release-gate-result-v1"
    assert saved["phase"] == "pre_delivery"
    assert saved["run_id"] == "8765"
    assert saved["attempt"] == 3

    blocked_parent = tmp_path / "not-a-directory"
    blocked_parent.write_text("occupied", encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv",
        ["release_gate", "--result-output", str(blocked_parent / "gate.json")],
    )
    assert release_gate.main() == 1
    assert "release_gate_result_write_failed=FileExistsError" in capsys.readouterr().err


def test_post_delivery_gate_requires_immutable_notification_identity(tmp_path):
    path, manifest = _ready_release(tmp_path)

    result = verify_release_for_delivery(
        manifest_path=path,
        expected_release_id=manifest["release_id"],
        expected_snapshot_id=manifest["market_snapshot_id"],
        post_delivery=True,
    )

    assert result.allowed is False
    assert "post-delivery reconciliation requires an immutable alert target" in result.errors


def test_release_gate_marks_a_valid_newer_public_release_as_superseded(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    newer_root = tmp_path / "newer-release"
    newer_path, _ = _ready_release(newer_root)
    newer_market_path = newer_path.parent / "market.json"
    newer_market = json.loads(newer_market_path.read_text(encoding="utf-8"))
    newer_market["generated_at"] = "2026-08-05T10:00:00+08:00"
    newer_market_path.write_text(json.dumps(newer_market), encoding="utf-8")
    newer = build_release_manifest(root=newer_root, require_production_research=True)
    write_release_manifest(newer, newer_path)
    assert newer["release_id"] != manifest["release_id"]
    data = newer_path.parent
    calls = {"manifest": 0}

    def get(url, **_kwargs):
        if url.split("?", 1)[0].endswith("release-manifest.json"):
            calls["manifest"] += 1
            return _public_response(json.dumps(newer).encode("utf-8"), newer)
        return _public_artifact_response(newer, data, url)

    monkeypatch.setattr("src.release_gate.requests.get", get)
    result = verify_release_for_delivery(
        manifest_path=path,
        expected_release_id=manifest["release_id"],
        expected_snapshot_id="market-12345678",
        public_url="https://example.test/",
        public_attempts=3,
        public_delay=0,
    )

    assert result.allowed is False
    assert result.superseded is True
    assert result.gate_status == "superseded"
    assert result.error_category == "parallel_publish_superseded"
    assert result.actual_release_id == newer["release_id"]
    assert calls["manifest"] == 1


def test_release_gate_blocks_unreadable_and_invalid_manifest(tmp_path):
    missing = verify_release_for_delivery(manifest_path=tmp_path / "missing.json")
    assert not missing.allowed and "manifest unreadable" in missing.errors[0]
    invalid = tmp_path / "invalid.json"
    invalid.write_text("[]", encoding="utf-8")
    result = verify_release_for_delivery(manifest_path=invalid)
    assert not result.allowed and "manifest must be a JSON object" in result.errors


def test_release_gate_rejects_missing_local_release_identity(tmp_path):
    path, manifest = _ready_release(tmp_path)
    manifest.pop("release_id")
    write_release_manifest(manifest, path)

    result = verify_release_for_delivery(manifest_path=path)

    assert result.allowed is False
    assert "release_id is missing" in result.errors


def test_release_gate_checks_generated_asset_manifest_when_present(tmp_path):
    path, _ = _ready_release(tmp_path)
    (tmp_path / "site" / "asset-manifest.json").write_text("{}", encoding="utf-8")

    result = verify_release_for_delivery(manifest_path=path)

    assert result.allowed is False
    assert any("asset" in error for error in result.errors)


def test_release_gate_rejects_invalid_source_health_envelope(tmp_path):
    path, manifest = _ready_release(tmp_path)
    data = path.parent
    health_path = data / "source-health.json"
    health_path.write_text(json.dumps({"status": "healthy"}), encoding="utf-8")
    manifest["artifact_paths"]["source-health.json"] = "data/source-health.json"
    manifest["artifact_hashes"]["source-health.json"] = sha256_file(health_path)
    write_release_manifest(manifest, path)

    result = verify_release_for_delivery(manifest_path=path)

    assert result.allowed is False
    assert "source-health artifact envelope is invalid" in result.errors


@pytest.mark.parametrize(
    ("kind", "expected_error"),
    [
        ("invalid_json", "public manifest is invalid JSON"),
        ("non_object", "public manifest is not an object"),
        ("not_ready", "public manifest status is not ready"),
    ],
)
def test_release_gate_blocks_malformed_or_unready_public_manifests(
    tmp_path, monkeypatch, kind, expected_error,
):
    path, _ = _ready_release(tmp_path)

    class Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            if kind == "invalid_json":
                raise ValueError("invalid JSON")
            if kind == "non_object":
                return []
            return {"status": "building", "release_id": "release-under-build"}

    monkeypatch.setattr("src.release_gate.requests.get", lambda *_args, **_kwargs: Response())
    result = verify_release_for_delivery(
        manifest_path=path,
        public_url="https://example.test/",
        public_attempts=1,
        public_delay=0,
    )

    assert result.allowed is False
    assert expected_error in result.errors


def test_malformed_public_manifest_records_only_safe_fingerprints(tmp_path, monkeypatch):
    path, _ = _ready_release(tmp_path)
    raw = b"<html>diagnostic-private-sentinel</html>"
    calls = []

    class Response:
        status_code = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}
        history = (object(),)
        content = raw

        def raise_for_status(self):
            return None

    def get(*args, **_kwargs):
        calls.append(args)
        return Response()

    monkeypatch.setattr("src.release_gate.requests.get", get)
    result = verify_release_for_delivery(
        manifest_path=path, public_url="https://example.test/", public_attempts=3, public_delay=0,
    )
    assert not result.allowed
    assert len(calls) == 1
    assert result.attempts[0]["retryable"] is False
    assert "public manifest is invalid JSON" in result.errors
    expected = {
        "media": "html",
        "redirected": True,
        "body_bytes": len(raw),
        "body_sha256": hashlib.sha256(raw).hexdigest(),
    }
    assert result.attempts[0]["manifest_fetch"] == expected
    report = tmp_path / "gate-result.json"
    _write_gate_result(report, result, phase="pre_delivery")
    report_text = report.read_text(encoding="utf-8")
    assert json.loads(report_text)["attempts"][0]["manifest_fetch"] == expected
    assert "diagnostic-private-sentinel" not in report_text


def test_release_gate_classifies_equal_time_foreign_public_release_as_mismatch(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    foreign = {
        "status": "ready",
        "release_id": "different-release",
        "market_snapshot_id": "different-snapshot",
        "created_at": manifest["created_at"],
    }
    monkeypatch.setattr(
        "src.release_gate.requests.get",
        lambda *_args, **_kwargs: _public_response(json.dumps(foreign).encode(), foreign),
    )

    result = verify_release_for_delivery(
        manifest_path=path,
        expected_release_id=manifest["release_id"],
        public_url="https://example.test/",
        public_attempts=1,
    )

    assert result.allowed is False
    assert result.error_category == "deployed_artifact_mismatch"
    assert "public manifest release_id does not match expected release" in result.errors


def test_release_gate_does_not_call_a_newer_release_superseded_if_its_contract_is_invalid(
    tmp_path, monkeypatch,
):
    path, manifest = _ready_release(tmp_path)
    newer = {
        "status": "ready",
        "release_id": "unverifiable-newer-release",
        "market_snapshot_id": "market-newer",
        "created_at": "2099-01-01T00:00:00Z",
        "artifact_paths": {},
        "artifact_hashes": {},
    }
    monkeypatch.setattr(
        "src.release_gate.requests.get",
        lambda *_args, **_kwargs: _public_response(json.dumps(newer).encode(), newer),
    )

    result = verify_release_for_delivery(
        manifest_path=path,
        expected_release_id=manifest["release_id"],
        public_url="https://example.test/",
        public_attempts=1,
    )

    assert result.allowed is False
    assert result.superseded is False
    assert result.error_category == "public_content_mismatch"
    assert any("public manifest path missing" in error for error in result.errors)


def test_release_gate_skips_sender_target_when_public_alert_is_not_indexed(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    data = path.parent
    monkeypatch.setattr(
        "src.release_gate.requests.get",
        lambda url, **_kwargs: _public_artifact_response(manifest, data, url),
    )

    result = verify_release_for_delivery(
        manifest_path=path,
        expected_release_id=manifest["release_id"],
        expected_snapshot_id=manifest["market_snapshot_id"],
        public_url="https://example.test/",
        expected_notification_id="not-in-release-alert-index",
        public_attempts=1,
        public_delay=0,
    )

    assert result.allowed is False
    assert any(item.endswith("click target alert is not indexed in the published release") for item in result.errors)


def test_release_gate_verifies_every_target_in_notification_batch(tmp_path, monkeypatch):
    path, manifest = _ready_release(tmp_path)
    checked: list[str] = []
    monkeypatch.setattr(
        "src.release_gate.requests.get",
        lambda *_args, **_kwargs: _public_response(json.dumps(manifest).encode(), manifest),
    )
    monkeypatch.setattr(
        "src.release_gate._fetch_public_release_artifacts",
        lambda *_args, **_kwargs: ({"alert-index.json": {"alerts": []}}, []),
    )

    def verify_target(_loaded, _manifest, *, notification_id, **_kwargs):
        checked.append(notification_id)
        return ["click target alert hash mismatch"] if notification_id == "alert-2" else []

    monkeypatch.setattr("src.release_gate._validate_public_alert_target", verify_target)
    result = verify_release_for_delivery(
        manifest_path=path,
        expected_snapshot_id=manifest["market_snapshot_id"],
        expected_release_id=manifest["release_id"],
        public_url="https://example.test/",
        expected_alert_targets=[
            {"notification_id": "alert-1", "snapshot_id": manifest["market_snapshot_id"]},
            {"notification_id": "alert-2", "snapshot_id": manifest["market_snapshot_id"]},
        ],
        public_attempts=1,
        public_delay=0,
    )

    assert checked == ["alert-1", "alert-2"]
    assert result.allowed is False
    assert any("alert alert-2: click target alert hash mismatch" in item for item in result.errors)


def test_release_gate_rejects_empty_explicit_alert_batch(tmp_path):
    path, _manifest = _ready_release(tmp_path)
    result = verify_release_for_delivery(manifest_path=path, expected_alert_targets=[])
    assert result.allowed is False
    assert "expected alert target list is empty" in result.errors


def test_release_gate_retries_with_exponential_delay_and_stops_at_attempt_cap(
    tmp_path, monkeypatch,
):
    path, manifest = _ready_release(tmp_path)
    data = path.parent
    calls = {"manifest": 0}
    delays = []

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            if calls["manifest"] == 1:
                return {
                    "status": "ready",
                    "release_id": "older-release",
                    "market_snapshot_id": manifest["market_snapshot_id"],
                    "created_at": "2000-01-01T00:00:00Z",
                }
            return manifest

    def get(url, **_kwargs):
        if url.split("?", 1)[0].endswith("release-manifest.json"):
            calls["manifest"] += 1
            return Response()
        return _public_artifact_response(manifest, data, url)

    monkeypatch.setattr("src.release_gate.requests.get", get)
    monkeypatch.setattr("src.release_gate.time.sleep", delays.append)
    result = verify_release_for_delivery(
        manifest_path=path,
        public_url="https://example.test/",
        public_attempts=2,
        public_delay=2,
        public_max_delay=3,
    )

    assert result.allowed is True
    assert calls["manifest"] == 2
    assert delays == [2]


def test_release_gate_transient_error_stops_at_configured_attempt_cap(tmp_path, monkeypatch):
    path, _ = _ready_release(tmp_path)
    calls = []
    monkeypatch.setattr(
        "src.release_gate.requests.get",
        lambda *_args, **_kwargs: calls.append(True) or (_ for _ in ()).throw(
            requests.ConnectionError("temporary")
        ),
    )

    result = verify_release_for_delivery(
        manifest_path=path,
        public_url="https://example.test/",
        public_attempts=1,
        public_delay=0,
    )

    assert result.allowed is False
    assert result.retryable is True
    assert len(calls) == 1
    assert len(result.attempts) == 1


def test_release_gate_total_deadline_stops_retry_loop(tmp_path, monkeypatch):
    path, _ = _ready_release(tmp_path)
    clock = [0.0]
    monkeypatch.setattr("src.release_gate.time.monotonic", lambda: clock[0])

    def get(*_args, **_kwargs):
        raise requests.ConnectionError("temporary")

    def sleep(delay):
        clock[0] += delay

    monkeypatch.setattr("src.release_gate.requests.get", get)
    monkeypatch.setattr("src.release_gate.time.sleep", sleep)
    result = verify_release_for_delivery(
        manifest_path=path,
        public_url="https://example.test/",
        public_attempts=0,
        public_timeout_seconds=1,
        public_delay=2,
        public_max_delay=2,
    )

    assert result.allowed is False
    assert len(result.attempts) == 1
    assert result.error_category == "pages_unavailable"


def test_release_gate_retry_helpers_classify_only_temporary_transport_failures(monkeypatch):
    assert _http_status(ValueError("no response")) is None
    assert _is_retryable_http_error(ValueError("not a request error")) is False
    assert _is_retryable_http_error(requests.ConnectionError("temporary")) is True

    def status_error(status):
        error = requests.HTTPError("status")
        error.response = type("Response", (), {"status_code": status})()
        return error

    assert _http_status(status_error(429)) == 429
    assert _http_status(status_error("invalid")) is None
    assert _is_retryable_http_error(status_error(403)) is False
    assert _is_retryable_http_error(status_error(429)) is True


def test_release_gate_time_helpers_bound_requests_and_normalize_timestamps(monkeypatch):
    from datetime import UTC, datetime

    assert _utc_timestamp(None) is None
    assert _utc_timestamp("not-a-timestamp") is None
    assert _utc_timestamp("2026-01-01T00:00:00") == datetime(2026, 1, 1, tzinfo=UTC)
    assert _request_timeout(15, None) == 15
    monkeypatch.setattr("src.release_gate.time.monotonic", lambda: 10)
    assert _request_timeout(15, 20) == 10
    with pytest.raises(requests.Timeout, match="total deadline"):
        _request_timeout(15, 10)


def test_release_gate_reports_unreadable_artifact(tmp_path):
    path, _ = _ready_release(tmp_path)
    (tmp_path / "site" / "data" / "event-ledger.json").unlink()
    result = verify_release_for_delivery(manifest_path=path, expected_snapshot_id="market-12345678")
    assert result.allowed is False
    assert any("artifact unreadable event-ledger.json" in error for error in result.errors)


def test_release_gate_defensive_artifact_loaders_fail_closed(tmp_path):
    """Malformed public manifests must produce explicit errors, not partial success."""
    loaded, errors = _load_release_artifacts({}, site_root=tmp_path)
    assert loaded == {}
    assert errors == ["manifest artifact paths are missing"]

    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    (tmp_path / "list.json").write_text("[]", encoding="utf-8")
    loaded, errors = _load_release_artifacts(
        {"artifact_paths": {
            "market.json": "bad.json",
            "research-report.json": "list.json",
            "event-ledger.json": "missing.json",
        }},
        site_root=tmp_path,
    )
    assert loaded == {}
    assert any("JSONDecodeError" in error for error in errors)
    assert any("must be an object" in error for error in errors)
    assert any("FileNotFoundError" in error for error in errors)

    _, errors = _fetch_public_release_artifacts(
        {"artifact_paths": {}, "artifact_hashes": {}},
        public_url="https://example.test/",
        timeout=1,
    )
    assert errors == [
        "public manifest path missing: market.json",
        "public manifest path missing: research-report.json",
        "public manifest path missing: event-ledger.json",
    ]
    _, errors = _fetch_public_release_artifacts(
        {"artifact_paths": {}, "artifact_hashes": {}},
        public_url="http://example.test/",
        timeout=1,
    )
    assert errors == ["public release URL must use HTTPS"]


@pytest.mark.parametrize(("case", "error"), [
    ("unsafe_path", "public manifest path is unsafe: market.json"),
    ("wrong_host", "public artifact URL leaves release host: market.json"),
    ("missing_hash", "public manifest hash missing: market.json"),
    ("403", "public artifact request rejected market.json: HTTPError HTTP 403"),
    ("404", "transient public artifact unavailable market.json: HTTPError HTTP 404"),
    ("json", "public artifact invalid JSON: market.json"),
    ("array", "public artifact must be an object: market.json"),
    ("health", "public source-health artifact envelope is invalid"),
])
def test_public_bundle_rejects_invalid_bytes_transport_and_manifest_references(case, error, monkeypatch):
    from urllib.parse import urlsplit

    bodies = {name: b"{}" for name in ("market.json", "research-report.json", "event-ledger.json")}
    if case == "json":
        bodies["market.json"] = b"{"
    if case == "array":
        bodies["market.json"] = b"[]"
    if case == "health":
        bodies["source-health.json"] = b'{"source_health": []}'
    paths = {name: f"data/{name}" for name in bodies}
    hashes = {name: hashlib.sha256(body).hexdigest() for name, body in bodies.items()}
    if case == "unsafe_path":
        paths["market.json"] = "../market.json"
    if case == "wrong_host":
        paths["market.json"] = "https://other.test/market.json"
    if case == "missing_hash":
        hashes.pop("market.json")
    requested = []

    def fetch(url, **kwargs):
        parsed = urlsplit(url)
        assert parsed.hostname == "example.test"
        assert kwargs["stream"] is True
        assert kwargs["headers"]["Cache-Control"] == "no-cache, no-store"
        name = Path(parsed.path).name
        requested.append(name)
        if case in {"403", "404"} and name == "market.json":
            response = requests.Response()
            response.status_code = int(case)
            response.raise_for_status()
        return _public_response(bodies[name])

    monkeypatch.setattr("src.release_gate.requests.get", fetch)
    loaded, errors = _fetch_public_release_artifacts(
        {"artifact_paths": paths, "artifact_hashes": hashes, "release_id": "release-fixture"},
        public_url="https://example.test/", timeout=2,
    )
    assert errors == [error]
    if case != "health":
        assert "market.json" not in loaded
    if case in {"unsafe_path", "wrong_host", "missing_hash"}:
        assert "market.json" not in requested


@pytest.mark.parametrize(("problem", "category"), [
    ("transient public artifact unavailable market.json", "pages_unavailable"),
    ("public artifact hash mismatch: market.json", "public_content_mismatch"),
    ("immutable alert target snapshot mismatch", "public_content_mismatch"),
])
def test_post_delivery_refuses_original_release_without_intact_bundle_and_alert(tmp_path, monkeypatch, problem, category):
    path, current = _ready_release(tmp_path)
    previous = {**current, "release_id": "original", "created_at": "2020-01-01T00:00:00Z"}
    monkeypatch.setattr("src.release_gate.requests.get", lambda *_a, **_kw: _public_response(json.dumps(previous).encode()))
    target = {"notification_id": "real-notice", "release_id": "original",
              "snapshot_id": current["market_snapshot_id"], "sha256": "a" * 64}
    fetches = []
    checks = []
    is_bundle_error = problem.startswith(("transient", "public artifact"))

    def fetch(manifest, **kwargs):
        fetches.append(manifest["release_id"])
        return {}, [problem] if is_bundle_error else []

    def check(_loaded, _manifest, **kwargs):
        checks.extend(kwargs["targets"])
        return [problem]

    monkeypatch.setattr("src.release_gate._fetch_public_release_artifacts", fetch)
    monkeypatch.setattr("src.release_gate._public_target_errors", check)
    result = verify_release_for_delivery(
        manifest_path=path, expected_release_id=current["release_id"],
        expected_snapshot_id=current["market_snapshot_id"], public_url="https://example.test/",
        public_attempts=1, expected_alert_targets=[target], previous_manifest=previous, post_delivery=True,
    )
    assert not result.allowed and not result.public_sync_pending
    assert result.verified_original_release_id == ""
    assert result.error_category == category
    assert fetches == ["original"]
    assert len(checks) == (0 if is_bundle_error else 1)
    if checks:
        assert checks[0]["notification_id"] == target["notification_id"]
        assert checks[0]["release_id"] == target["release_id"]


def test_bootstrap_release_gate_rejects_invalid_contract_and_identity():
    manifest = {
        "release_id": "release-current",
        "market_snapshot_id": "market-current",
        "bootstrap_contract": {"max_bytes": 0},
    }
    errors = _validate_bootstrap_artifact(
        {"schema_version": "0.9", "release_id": "release-old", "snapshot_id": "market-old"},
        manifest,
    )
    assert errors == [
        "bootstrap contract max_bytes is invalid",
        "bootstrap first-paint fields are missing",
        "bootstrap release_id does not match manifest",
        "bootstrap schema version is invalid",
        "bootstrap snapshot_id does not match manifest",
    ]


@pytest.mark.parametrize("schema_version", ["1.0", "1.1"])
def test_bootstrap_release_gate_accepts_supported_schema_versions(schema_version):
    manifest = {
        "release_id": "release-current",
        "market_snapshot_id": "market-current",
        "bootstrap_contract": {"max_bytes": 64_000},
    }
    artifact = {
        "schema_version": schema_version,
        "release_id": "release-current",
        "snapshot_id": "market-current",
        "indices": [],
        "events": {},
    }
    assert _validate_bootstrap_artifact(artifact, manifest) == []


def test_public_alert_target_gate_covers_missing_tampered_and_matching_alerts(monkeypatch):
    manifest = {"release_id": "release-current"}
    assert _validate_public_alert_target({}, manifest, public_url="https://example.test", notification_id="a") == [
        "click target alert index is unavailable"
    ]
    assert _validate_public_alert_target(
        {"alert-index.json": {"alerts": []}}, manifest,
        public_url="https://example.test", notification_id="a",
    ) == ["click target alert is not indexed in the published release"]
    assert _validate_public_alert_target(
        {"alert-index.json": {"alerts": [{"notification_id": "a", "release_id": "release-current", "path": "../x", "sha256": "bad"}]}},
        manifest, public_url="https://example.test", notification_id="a",
    ) == ["click target alert index row is invalid"]

    class Response:
        def __init__(self, content):
            self.content = content

        def raise_for_status(self):
            return None

    row = {"notification_id": "a", "release_id": "release-current", "path": "alerts/a.json"}
    good = json.dumps({
        "notification_id": "a", "release_id": "release-current", "snapshot_id": "market-current",
        "observation_id": "observation-current",
    }).encode("utf-8")
    import hashlib

    row["sha256"] = hashlib.sha256(good).hexdigest()
    loaded = {"alert-index.json": {"alerts": [row]}}
    monkeypatch.setattr("src.release_gate.requests.get", lambda *_args, **_kwargs: Response(good))
    assert _validate_public_alert_target(
        loaded, manifest, public_url="https://example.test", notification_id="a",
        snapshot_id="market-current", observation_id="observation-current",
    ) == []

    requested_urls: list[str] = []

    def record_get(url, **_kwargs):
        requested_urls.append(url)
        return Response(good)

    monkeypatch.setattr("src.release_gate.requests.get", record_get)
    assert _validate_public_alert_target(
        loaded, manifest, public_url="https://example.test/prstklab-stk-detector/", notification_id="a",
    ) == []
    assert len(requested_urls) == 1
    assert requested_urls[0].split("?", 1)[0] == "https://example.test/prstklab-stk-detector/data/alerts/a.json"
    assert "release_id=release-current" in requested_urls[0]
    assert "expected_sha256=" in requested_urls[0]

    row["path"] = "data/alerts/a.json"
    requested_urls.clear()
    assert _validate_public_alert_target(
        loaded, manifest, public_url="https://example.test/prstklab-stk-detector/", notification_id="a",
    ) == []
    assert len(requested_urls) == 1
    assert requested_urls[0].split("?", 1)[0] == "https://example.test/prstklab-stk-detector/data/alerts/a.json"
    assert _validate_public_alert_target(
        loaded, manifest, public_url="https://example.test", notification_id="a",
        snapshot_id="market-other", observation_id="observation-other",
    ) == ["click target alert observation mismatch", "click target alert snapshot mismatch"]

    monkeypatch.setattr("src.release_gate.requests.get", lambda *_args, **_kwargs: Response(b"{}"))
    mismatch = _validate_public_alert_target(
        loaded, manifest, public_url="https://example.test", notification_id="a"
    )
    assert len(mismatch) == 1
    assert mismatch[0].startswith("click target alert hash mismatch expected=")
    assert "indexed=" in mismatch[0] and "actual=" in mismatch[0]
    monkeypatch.setattr("src.release_gate.requests.get", lambda *_args, **_kwargs: Response(b"not-json"))
    row["sha256"] = hashlib.sha256(b"not-json").hexdigest()
    assert _validate_public_alert_target(loaded, manifest, public_url="https://example.test", notification_id="a") == [
        "click target alert is invalid JSON"
    ]
    monkeypatch.setattr("src.release_gate.requests.get", lambda *_args, **_kwargs: Response(b"[]"))
    row["sha256"] = hashlib.sha256(b"[]").hexdigest()
    assert _validate_public_alert_target(loaded, manifest, public_url="https://example.test", notification_id="a") == [
        "click target alert is not an object"
    ]
    def fail_get(*_args, **_kwargs):
        raise TypeError("unexpected")

    monkeypatch.setattr("src.release_gate.requests.get", fail_get)
    assert _validate_public_alert_target(loaded, manifest, public_url="https://example.test", notification_id="a") == [
        "click target alert request rejected:TypeError"
    ]


def test_public_archived_alert_uses_only_the_fixed_commit_source(monkeypatch):
    import hashlib

    body = json.dumps({
        "notification_id": "old-alert", "release_id": "release-old",
        "snapshot_id": "snapshot-old", "observation_id": "observation-old",
    }, separators=(",", ":")).encode()
    row = {
        "notification_id": "old-alert", "release_id": "release-old",
        "path": "alerts/old-alert.json", "sha256": hashlib.sha256(body).hexdigest(),
        "source_commit": "a" * 40,
    }
    requested = []

    class Response:
        content = body

        @staticmethod
        def raise_for_status():
            return None

    def get(url, **kwargs):
        requested.append((url, kwargs))
        return Response()

    monkeypatch.setattr("src.release_gate.requests.get", get)
    assert _validate_public_alert_target(
        {"alert-index.json": {"alerts": [row]}},
        {"release_id": "release-current"},
        public_url="https://pages.example.test",
        notification_id="old-alert", target_release_id="release-old",
        snapshot_id="snapshot-old", observation_id="observation-old",
    ) == []
    assert len(requested) == 1
    url, kwargs = requested[0]
    assert url == "https://raw.githubusercontent.com/hanjhou2000716/prstklab-stk-detector/" + "a" * 40 + "/site/data/alerts/old-alert.json"
    assert kwargs["allow_redirects"] is False


def test_public_archived_alert_rejects_identity_and_source_mismatch(monkeypatch):
    import hashlib

    body = json.dumps({"notification_id": "different", "release_id": "release-old"}).encode()
    row = {
        "notification_id": "wanted", "release_id": "release-old",
        "path": "alerts/wanted.json", "sha256": hashlib.sha256(body).hexdigest(),
        "source_commit": "b" * 40,
    }

    class Response:
        content = body

        @staticmethod
        def raise_for_status():
            return None

    monkeypatch.setattr("src.release_gate.requests.get", lambda *_args, **_kwargs: Response())
    assert _validate_public_alert_target(
        {"alert-index.json": {"alerts": [row]}}, {"release_id": "release-current"},
        public_url="https://pages.example.test", notification_id="wanted",
        target_release_id="release-old",
    ) == ["click target alert identity mismatch"]
    row["source_commit"] = "not-a-commit"
    assert _validate_public_alert_target(
        {"alert-index.json": {"alerts": [row]}}, {"release_id": "release-current"},
        public_url="https://pages.example.test", notification_id="wanted",
        target_release_id="release-old",
    ) == ["click target alert fixed source is invalid"]


def test_post_delivery_gate_timeout_is_warning_only_exit_zero(tmp_path, monkeypatch, capsys):
    # 2026-12-24 pre-open: delivered on time, post-delivery public
    # verification timed out and flipped the run to failure. Post-delivery
    # blocked must exit 0 with a warning, outputs still allowed=false so
    # downstream sender gates stay closed; pre-delivery blocked still fails.
    from src import release_gate

    def blocked_release(**kwargs):
        return ReleaseGateResult(
            allowed=False,
            release_id="release-current",
            snapshot_id="snapshot-current",
            gate_status="blocked",
            error_category="public_manifest_stale",
        )

    monkeypatch.setattr(release_gate, "verify_release_for_delivery", blocked_release)
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(
        "sys.argv", ["release_gate", "--phase", "post_delivery"]
    )
    assert release_gate.main() == 0
    assert "warning" in capsys.readouterr().err
    assert "allowed=false" in Path(output).read_text(encoding="utf-8")

    monkeypatch.setattr("sys.argv", ["release_gate", "--phase", "pre_delivery"])
    assert release_gate.main() == 1
