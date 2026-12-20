import hashlib
import json

import pytest

from src.alert_orchestrator import notification_key_for_event
from src.artifact_contract import validate_events
from src.news_intelligence import build_news_intelligence
from src.release_manifest import (
    _alert_artifact_filename,
    _alert_filename,
    _alert_has_pending_receipt,
    _alert_projection,
    _alert_receipt_state,
    _briefing_projection,
    _gap_count,
    _identity_conflict,
    _normalize_artifacts,
    _normalize_market,
    _normalize_research,
    _optional_background_news,
    _public_alert_identity,
    _read_object,
    _write_immutable_alert_artifact,
    build_release_manifest,
    content_snapshot_id,
    release_build_result,
    sha256_file,
    verify_local_release_bundle,
    verify_release_files,
    write_release_build_result,
    write_release_manifest,
)


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"delivery_status": "delivered", "delivery_receipts": [
            {"recipient_hash": "one", "delivery_status": "delivered"},
            {"recipient_hash": "two", "delivery_status": "delivered"},
        ]}, False),
        ({"delivery_status": "partial", "delivery_receipts": [
            {"recipient_hash": "one", "delivery_status": "delivered"},
            {"recipient_hash": "two", "delivery_status": "failed"},
        ]}, True),
        ({"delivery_status": "not_sent", "receipt_required": True}, True),
        ({"delivery_status": "accepted", "receipt_required": True}, True),
        ({"receipt_required": True}, True),
        ({"delivery_status": "suppressed"}, False),
        ({"delivery_receipts": [{"delivery_status": "suppressed"}]}, False),
        ({}, False),
    ],
)
def test_alert_index_receipt_projection_is_privacy_safe_and_retains_pending(item, expected):
    assert _alert_has_pending_receipt(item) is expected
    assert _alert_receipt_state(item) in {"pending", "delivered", "suppressed", "unknown"}


def test_release_normalization_quarantines_legacy_event_source_without_dropping_claims():
    key = "a" * 32
    loaded = {
        "event-ledger.json": {
            "schema_version": 1,
            "retention_days": 30,
            "events": {
                key: {
                    "canonical_key": key,
                    "event_type": "official",
                    "source_url": "not a URL",
                    "source_domain": "provider label",
                    "verified_sources": ["not a URL"],
                    "first_discovered_at": "2026-10-20T10:00:00+00:00",
                    "updated_at": "2026-10-20T10:00:00+00:00",
                }
            },
            "delivery_claims": {"notification-1": {"status": "delivered"}},
        }
    }

    notes = _normalize_artifacts(loaded)
    event = loaded["event-ledger.json"]["events"][key]
    assert event["provenance_status"] == "quarantined"
    assert event["source_url"] == ""
    assert loaded["event-ledger.json"]["delivery_claims"] == {
        "notification-1": {"status": "delivered"}
    }
    assert "event-ledger: quarantined_provenance_records=1" in notes


def test_public_alert_identity_is_versioned_and_rejects_required_or_unverifiable_rows():
    event = {
        "source_key": "Google_News",
        "title": "台積電發布新廠工程進度",
        "event": "台積電新廠工程進度更新",
        "source_url": "https://news.example.com/story?id=7&utm_source=feed",
        "published_at": "2026-10-21T04:00:00Z",
    }
    identity, version, fingerprint = _public_alert_identity(event)
    assert identity.startswith("news-v1-")
    assert version == "public-alert-identity-v1"
    assert len(fingerprint) == 64

    for flag in ("required_for_release", "required_for_notification", "notification_eligible"):
        assert _public_alert_identity({**event, flag: True}) == ("", "", "")
    assert _public_alert_identity({**event, "kind": "official_event"}) == ("", "", "")
    assert _public_alert_identity({**event, "importance": 9}) == ("", "", "")
    assert _public_alert_identity({**event, "source_key": "financialjuice"}) == ("", "", "")
    assert _public_alert_identity({**event, "source_key": "unknown_source"}) == ("", "", "")
    assert _public_alert_identity({**event, "source_url": "", "published_at": "bad-date"}) == ("", "", "")
    # A malformed optional importance value is not treated as high priority.
    assert _public_alert_identity({**event, "importance": "unknown"})[0].startswith("news-v1-")


def test_optional_background_news_checks_required_evidence_and_source_contract():
    event = {
        "source_key": "cnyes",
        "title": "Taiwan semiconductor announces a new factory expansion plan",
        "event": "Taiwan semiconductor confirms the factory expansion investment details",
        "source_url": "https://news.example.com/story/7",
        "importance": 4,
    }
    assert _optional_background_news(event, {}) is True
    assert _optional_background_news({**event, "source_key": "unknown"}, {}) is False
    assert _optional_background_news({**event, "importance": 9}, {}) is False
    assert _optional_background_news({**event, "importance": "unknown"}, {}) is False
    assert _optional_background_news({**event, "required_for_release": True}, {}) is False
    assert _optional_background_news(event, {"briefing": []}) is True
    assert _optional_background_news(event, {"evidence": [event["source_url"]]}) is False
    assert _optional_background_news(event, {"briefing": {"detail": event["title"]}}) is False
    assert _optional_background_news(event, {"summary_facts": [{"fact": event["event"]}]}) is False


def test_public_alert_artifact_paths_and_conflict_fingerprints_are_collision_resistant():
    first = _alert_artifact_filename("notification-a", "release-a")
    second = _alert_artifact_filename("notification-b", "release-a")
    assert first != second
    assert len(first) == 69
    assert _alert_filename("!!!") == hashlib.sha256(b"!!!").hexdigest()[:24]
    conflict = _identity_conflict({"title": "old", "created_at": "a"}, {"title": "new", "created_at": "b"})
    assert conflict["reason"] == "immutable_alert_artifact_identity_conflict"
    assert conflict["differing_fields"] == ["title"]
    assert conflict["left_fingerprint"] != conflict["right_fingerprint"]


def test_release_build_result_preserves_first_failure_and_quarantine_evidence(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_RUN_ID", "run-42")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "invalid")
    monkeypatch.setenv("GITHUB_SHA", "c" * 40)
    monkeypatch.setenv("RELEASE_BASE_SHA", "d" * 40)
    ready = release_build_result({
        "status": "ready_with_quarantine",
        "release_id": "release-current",
        "artifact_hashes": {"market.json": "a" * 64},
        "alert_projection_status": "ready_with_quarantine",
        "alert_projection_diagnostics": {"quarantined_alerts": [{"reason": "optional_conflict"}]},
    }, started_at="2026-10-21T00:00:00Z")
    assert ready["status"] == "ready"
    assert ready["attempt"] is None
    assert ready["base_sha"] == "d" * 40
    assert ready["required_items"]["market.json"] == "ready"
    assert ready["required_items"]["research-report.json"] == "not_ready"
    assert ready["auxiliary_items"]["background_alerts"] == "quarantined"

    fatal = release_build_result({
        "status": "invalid",
        "validation_errors": ["first validation error"],
        "alert_projection_diagnostics": {"fatal_alert_conflicts": [{"reason": "identity_conflict"}]},
    }, started_at="start")
    assert fatal["failure_stage"] == "alert_projection"
    assert fatal["first_failure_reason"] == "identity_conflict"
    invalid = release_build_result({"status": "invalid", "validation_errors": []}, started_at="start")
    assert invalid["first_failure_reason"] == "release_manifest_not_publishable"
    failed = release_build_result(None, started_at="start", failure=RuntimeError("secret details are not copied"))
    assert failed["failure_stage"] == "release_manifest"
    assert failed["first_failure_reason"] == "release_manifest_exception_RuntimeError"

    destination = tmp_path / "results" / "release-build.json"
    write_release_build_result(destination, ready)
    assert json.loads(destination.read_text(encoding="utf-8")) == ready


def test_release_manifest_cli_persists_success_and_failure_result_contracts(tmp_path, monkeypatch):
    from src import release_manifest

    result_path = tmp_path / "result.json"
    output_path = tmp_path / "site" / "data" / "release-manifest.json"
    monkeypatch.setattr("sys.argv", [
        "release_manifest", "--root", str(tmp_path), "--output", str(output_path),
        "--result-output", str(result_path),
    ])
    monkeypatch.setattr(release_manifest, "build_release_manifest", lambda **_kwargs: {
        "status": "ready", "release_id": "release-cli", "validation_errors": [],
        "artifact_hashes": {"market.json": "a" * 64},
    })
    monkeypatch.setattr(release_manifest, "write_release_manifest", lambda *_args: None)
    assert release_manifest.main() == 0
    assert json.loads(result_path.read_text(encoding="utf-8"))["candidate_release_id"] == "release-cli"

    monkeypatch.setattr(release_manifest, "build_release_manifest", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("private details")))
    assert release_manifest.main() == 1
    failed = json.loads(result_path.read_text(encoding="utf-8"))
    assert failed["first_failure_reason"] == "release_manifest_exception_RuntimeError"
    assert "private details" not in result_path.read_text(encoding="utf-8")


def _artifacts(tmp_path):
    site_data = tmp_path / "site" / "data"
    site_data.mkdir(parents=True)
    (site_data / "market.json").write_text(json.dumps({
        "generated_at": "2026-08-04T10:00:00+08:00",
        "snapshot_id": "market-12345678",
        "indices": [], "quotes": [], "source_health": {},
    }), encoding="utf-8")
    (site_data / "research-report.json").write_text(json.dumps({
        "schema_version": "2.0", "generated_at": "2026-08-04T10:00:00+08:00",
        "snapshot_id": "research-12345678", "sources": [], "candidates": [], "health": {},
    }), encoding="utf-8")
    (site_data / "event-ledger.json").write_text(json.dumps({"schema_version": 1, "retention_days": 30, "events": {}}), encoding="utf-8")


def _market_with_source_health(tmp_path, observability, *, core=False):
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    source = {
        "key": "market_quotes" if core else "external_financialjuice",
        "label": "市場報價" if core else "FinancialJuice sanitized ingress",
        "status": "healthy" if core else "partial",
        "semantic_state": "healthy" if core else "partial",
        "role": "required_for_core" if core else "optional",
        "issues": [],
        "observability": observability,
    }
    market["source_health"] = {
        "status": "healthy" if core else "partial",
        "sources": [source],
        "event_scan": {"status": "no_event"},
        "missing_source_count": 0 if core else 1,
        "runtime_failure_count": 0 if core else 1,
        "configuration_missing_count": 0,
    }
    market_path.write_text(json.dumps(market), encoding="utf-8")
    return market_path


def test_manifest_is_ready_and_hashes_are_verifiable(tmp_path):
    _artifacts(tmp_path)
    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    assert manifest["artifact_paths"]["market.json"] == "data/market.json"
    assert verify_release_files(manifest, root=tmp_path / "site") == []


def test_release_cli_path_quarantines_bad_legacy_ledger_provenance_and_keeps_claims(tmp_path):
    _artifacts(tmp_path)
    event_key = "b" * 32
    claim = {
        "notification_key": "notification-preserved",
        "status": "delivered",
        "recipient_hashes": ["recipient-a"],
        "delivered_recipient_hashes": ["recipient-a"],
    }
    ledger_path = tmp_path / "site" / "data" / "event-ledger.json"
    ledger_path.write_text(json.dumps({
        "schema_version": 1,
        "retention_days": 30,
        "events": {
            event_key: {
                "canonical_key": event_key,
                "event_type": "official",
                "source_url": "FinancialJuice",
                "source_domain": "FinancialJuice",
                "verified_sources": ["FinancialJuice", "http://unsafe.example/item"],
                "first_discovered_at": "2026-10-20T10:00:00+00:00",
                "last_reminded_at": "2026-10-20T10:05:00+00:00",
                "updated_at": "2026-10-20T10:05:00+00:00",
                "last_title": "Legacy event",
                "delivery_history": [{"trace_id": "receipt-1", "sent_at": "2026-10-20T10:05:00+00:00"}],
            }
        },
        "delivery_claims": {"notification-preserved": claim},
    }), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    sanitized = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert manifest["status"] == "ready"
    assert validate_events(sanitized) == []
    assert sanitized["events"][event_key]["provenance_status"] == "quarantined"
    assert sanitized["events"][event_key]["delivery_history"][0]["trace_id"] == "receipt-1"
    assert sanitized["delivery_claims"]["notification-preserved"] == claim
    assert "FinancialJuice" not in json.dumps(sanitized)
    assert "unsafe.example" not in json.dumps(sanitized)


def test_local_release_bundle_requires_identity_and_all_local_hashes(tmp_path):
    _artifacts(tmp_path)
    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    manifest_path = tmp_path / "site" / "data" / "release-manifest.json"
    write_release_manifest(manifest, manifest_path)
    assert verify_local_release_bundle(root=tmp_path) == []

    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["as_of"] = "changed-after-manifest"
    market_path.write_text(json.dumps(market), encoding="utf-8")
    errors = verify_local_release_bundle(root=tmp_path)
    assert "artifact hash mismatch: market.json" in errors


def test_local_release_bundle_fails_closed_on_snapshot_identity_mismatch(tmp_path):
    _artifacts(tmp_path)
    manifest = build_release_manifest(root=tmp_path)
    manifest["market_snapshot_id"] = "market-wrong-version"
    manifest_path = tmp_path / "site" / "data" / "release-manifest.json"
    write_release_manifest(manifest, manifest_path)
    errors = verify_local_release_bundle(root=tmp_path)
    assert "market snapshot identity does not match the manifest" in errors


@pytest.mark.parametrize(("case", "error"), [
    ("verified", None),
    ("missing", "release manifest unavailable: FileNotFoundError"),
    ("array", "release manifest is not an object"),
    ("summary", "scheduled public summary violates the message contract"),
    ("invalid", "release manifest contains validation errors"),
    ("renamed", "release identity is missing"),
    ("market_removed", "market snapshot unavailable: FileNotFoundError"),
    ("market_array", "market snapshot is not an object"),
    ("hash_shape", "manifest hash invalid: market.json"),
    ("blank_path", "manifest path empty: market.json"),
])
def test_preupload_cli_checks_current_snapshot_content_and_never_rewrites_it(tmp_path, monkeypatch, capsys, case, error):
    from src import release_manifest

    _artifacts(tmp_path)
    manifest = build_release_manifest(root=tmp_path)
    manifest_path = tmp_path / "site" / "data" / "release-manifest.json"
    market_path = tmp_path / "site" / manifest["artifact_paths"]["market.json"]
    if case == "summary":
        market = json.loads(market_path.read_bytes())
        market["briefing"] = {"notification_eligible": True, "public_short_message": "會被截斷…"}
        market_path.write_text(json.dumps(market), encoding="utf-8")
        manifest["artifact_hashes"]["market.json"] = sha256_file(market_path)
        manifest["market_snapshot_id"] = content_snapshot_id(market, "market")
    elif case == "invalid":
        manifest.update(status="invalid", validation_errors=["fixture failure"])
    elif case == "renamed":
        manifest.pop("release_id")
    elif case == "market_removed":
        market_path.unlink()
    elif case == "market_array":
        market_path.write_text("[]", encoding="utf-8")
        manifest["artifact_hashes"]["market.json"] = sha256_file(market_path)
    elif case == "hash_shape":
        manifest["artifact_hashes"]["market.json"] = "malformed"
    elif case == "blank_path":
        manifest["artifact_paths"]["market.json"] = ""
    if case == "array":
        manifest_path.write_text("[]", encoding="utf-8")
    elif case != "missing":
        write_release_manifest(manifest, manifest_path)
    else:
        manifest_path.unlink(missing_ok=True)
    before = manifest_path.read_bytes() if manifest_path.exists() else None
    monkeypatch.setattr("sys.argv", ["release_manifest", "--verify-only", "--root", str(tmp_path)])
    assert release_manifest.main() == (1 if error else 0)
    stdout = capsys.readouterr().out
    if error is None:
        assert f"release_id={manifest['release_id']}" in stdout
        assert f"market_snapshot_id={manifest['market_snapshot_id']}" in stdout
    else:
        assert f"release_bundle_error={error}" in stdout
        assert "release_bundle_status=ready" not in stdout
    assert (manifest_path.read_bytes() if manifest_path.exists() else None) == before




def test_release_bound_alert_artifact_rebuild_preserves_exact_existing_bytes(tmp_path):
    path = tmp_path / "alert.json"
    first = {
        "notification_id": "event-1",
        "release_id": "release-1",
        "snapshot_id": "snapshot-1",
        "canonical_content_hash": "abc123",
        "title": "Stable content",
        "created_at": "2026-09-30T00:00:00Z",
    }
    stored = _write_immutable_alert_artifact(path, first)
    original_bytes = path.read_bytes()
    rebuilt = {**first, "created_at": "2026-09-30T00:05:00Z"}
    preserved = _write_immutable_alert_artifact(path, rebuilt)
    assert stored == first
    assert preserved["created_at"] == first["created_at"]
    assert path.read_bytes() == original_bytes


def test_release_bound_alert_artifact_rejects_same_identity_with_changed_content(tmp_path):
    path = tmp_path / "alert.json"
    first = {
        "notification_id": "event-1",
        "release_id": "release-1",
        "snapshot_id": "snapshot-1",
        "canonical_content_hash": "abc123",
        "title": "Stable content",
        "created_at": "2026-09-30T00:00:00Z",
    }
    _write_immutable_alert_artifact(path, first)
    with pytest.raises(ValueError, match="identity conflict"):
        _write_immutable_alert_artifact(path, {**first, "title": "Changed content"})


def test_distinct_news_sharing_a_theme_cluster_get_distinct_public_notification_ids(tmp_path):
    shared_cluster = "evt-90c23be8844921d6937c4c18"
    stories = [
        {
            "title": "台積電與高通2奈米供應鏈消息",
            "event": "台積電與高通2奈米供應鏈消息",
            "event_cluster_key": shared_cluster,
            "source_key": "google_news",
            "published_at": "2026-10-02T12:49:04+00:00",
            "source_url": "https://news.example.com/tsmc-qualcomm-2nm",
        },
        {
            "title": "友達投資與美光AI記憶體供應消息",
            "event": "友達投資與美光AI記憶體供應消息",
            "event_cluster_key": shared_cluster,
            "source_key": "google_news",
            "published_at": "2026-10-02T13:02:10+00:00",
            "source_url": "https://news.example.com/auo-micron-ai-memory",
        },
    ]

    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["events"] = {"items": stories}
    market_path.write_text(json.dumps(market, ensure_ascii=False), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    index = json.loads((tmp_path / "site" / "data" / "alert-index.json").read_text(encoding="utf-8"))
    rows = [row for row in index["alerts"] if row["release_id"] == manifest["release_id"]]
    assert len({row["notification_id"] for row in rows}) == 2
    assert all(row["notification_id"].startswith("news-v1-") for row in rows)
    assert all(
        row["notification_id"] != notification_key_for_event(story)
        for row, story in zip(rows, stories, strict=True)
    )
    assert len({row["path"] for row in rows}) == 2
    assert verify_release_files(manifest, root=tmp_path / "site") == []


def test_morning_yahoo_articles_with_shared_legacy_key_publish_independently(tmp_path):
    # December 10 production diagnostics preserve projection fingerprints only.
    # These synthetic rows use the verified historical Yahoo producer shape.
    _artifacts(tmp_path)
    data_dir = tmp_path / "site" / "data"
    market_path = data_dir / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    briefing_id = "briefing-morning-20261210"
    market["briefing"] = {
        "slot": "morning",
        "briefing_id": briefing_id,
        "observation_id": "briefing-observation-20261210",
        "notification_eligible": True,
        "status": "ready",
        "public_short_message": "Morning report",
        "canonical_content_hash": hashlib.sha256(b"Morning report").hexdigest(),
        "canonical_hash_version": 2,
    }
    shared = {
        "kind": "major_event",
        "source": "Yahoo Taiwan Finance",
        "provider": "yahoo_finance",
        "published_at": "2026-12-09T21:12:00Z",
        "importance": 4,
        "notification_status": "eligible",
    }
    first = {
        **shared,
        "title": "台積電新廠進度更新",
        "event": "第一則：新廠工程進度。",
        "event_cluster_key": "construction",
        "observation_id": "construction-1",
        "source_trace": {"source_url": "https://tw.stock.yahoo.com/news/construction.html"},
    }
    second = {
        **shared,
        "title": "台積電供應商公布新訂單",
        "event": "第二則：供應商公布訂單。",
        "event_cluster_key": "orders",
        "observation_id": "orders-1",
        "source_trace": {"source_url": "https://tw.stock.yahoo.com/news/orders.html"},
    }
    legacy_key = notification_key_for_event(first)
    assert legacy_key == notification_key_for_event(second)
    assert _public_alert_identity(first) == ("", "", "")

    def publish(items, snapshot, *, morning=True):
        market["snapshot_id"] = snapshot
        market["events"] = {"items": items}
        market_path.write_text(json.dumps(market, ensure_ascii=False), encoding="utf-8")
        manifest = build_release_manifest(root=tmp_path, morning_yahoo_article_ids=morning)
        assert manifest["status"] == "ready", manifest["alert_projection_diagnostics"]
        assert verify_release_files(manifest, root=tmp_path / "site") == []
        rows = json.loads((data_dir / "alert-index.json").read_text(encoding="utf-8"))["alerts"]
        return manifest, {row["notification_id"]: row for row in rows if row["release_id"] == manifest["release_id"]}

    original, rows = publish([first, second, first], "morning-original")
    ids = set(rows)
    first_id = _public_alert_identity(first, morning_yahoo_article_ids=True)[0]
    second_id = _public_alert_identity(second, morning_yahoo_article_ids=True)[0]
    assert ids == {briefing_id, first_id, second_id}
    assert len(ids) == 3 and legacy_key not in ids
    briefing = json.loads((data_dir / rows[briefing_id]["path"]).read_bytes())
    assert briefing["public_short_message"] == "Morning report"
    assert original["alert_projection_diagnostics"]["duplicate_projection_count"] == 1
    paths_and_bytes = {row["path"]: (data_dir / row["path"]).read_bytes() for row in rows.values()}
    _, replay = publish([first, second, first], "morning-original")
    assert {key: row["sha256"] for key, row in replay.items()} == {key: row["sha256"] for key, row in rows.items()}
    _, reversed_rows = publish([second, first], "morning-reversed")
    assert set(reversed_rows) == ids

    revision = {
        **first,
        "event": "Article updated with additional construction details.",
        "observation_id": "construction-2",
        "source_url": "https://tw.stock.yahoo.com/news/construction.html?utm_source=rss",
    }
    _, revised_rows = publish([revision, second], "morning-revised")
    assert set(revised_rows) == ids
    assert revised_rows[first_id]["canonical_content_hash"] != rows[first_id]["canonical_content_hash"]
    assert revised_rows[first_id]["path"] != rows[first_id]["path"]
    assert all((data_dir / path).read_bytes() == raw for path, raw in paths_and_bytes.items())

    default_release, default_rows = publish([first], "morning-revised", morning=False)
    scoped_release, scoped_rows = publish([first], "morning-revised")
    assert default_release["release_id"] != scoped_release["release_id"]
    assert set(default_rows) == {briefing_id, legacy_key}
    assert set(scoped_rows) == {briefing_id, first_id}


@pytest.mark.parametrize("override", [
    {"provider": "other"},
    {"source_url": "https://tw.stock.yahoo.com/"},
    {"source_url": "https://tw.stock.yahoo.com/quote/2330.TW"},
    {"source_url": "https://help.yahoo.com/news/feed.html"},
    {"source_url": "not a URL"},
    {"source_url": "https://["},
    {"source_url": "https://news.example.com/story.html"},
    {"published_at": "invalid"},
    {"notification_key": "known-delivery-key"},
    {"event_key": "known-event-key"},
    {"notification_id": "known-notification-id"},
    {"required_for_release": True},
    {"required_for_notification": True},
    {"notification_eligible": True},
    {"importance": 9},
])
def test_yahoo_public_identity_requires_verified_article_and_keeps_explicit_identity(override):
    row = {
        "source": "Yahoo Taiwan Finance",
        "provider": "yahoo_finance",
        "source_url": "https://tw.stock.yahoo.com/news/report.html",
        "published_at": "2026-12-09T21:12:00Z",
        **override,
    }
    assert _public_alert_identity(row, morning_yahoo_article_ids=True) == ("", "", "")


def test_optional_background_identity_conflict_is_quarantined_without_blocking_report(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    shared = {
        "title": "台積電公布新廠工程進度",
        "event": "台積電新廠工程進度更新",
        "source_key": "google_news",
        "published_at": "2026-10-21T04:00:00Z",
        "source_url": "https://news.example.com/story?id=42",
    }
    market["events"] = {"items": [
        {**shared, "market_evidence": [{"ticker": "2330", "price": 1000}]},
        {**shared, "market_evidence": [{"ticker": "2330", "price": 1001}]},
    ]}
    market_path.write_text(json.dumps(market, ensure_ascii=False), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "ready_with_quarantine"
    assert manifest["quarantined_alert_count"] == 1
    assert manifest["alert_projection_diagnostics"]["quarantined_alerts"][0]["reason"] == "optional_background_identity_conflict"
    index = json.loads((tmp_path / "site" / "data" / "alert-index.json").read_text(encoding="utf-8"))
    assert not any(row["notification_id"].startswith("news-v1-") for row in index["alerts"])


def test_required_background_identity_conflict_fails_closed(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    shared = {
        "title": "台積電公布新廠工程進度",
        "event": "台積電新廠工程進度更新",
        "source_key": "google_news",
        "published_at": "2026-10-21T04:00:00Z",
        "source_url": "https://news.example.com/story?id=42",
        "required_for_release": True,
    }
    market["events"] = {"items": [
        {**shared, "market_evidence": [{"ticker": "2330", "price": 1000}]},
        {**shared, "market_evidence": [{"ticker": "2330", "price": 1001}]},
    ]}
    market_path.write_text(json.dumps(market, ensure_ascii=False), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "invalid"
    assert manifest["alert_projection_status"] == "blocked"
    assert any("alert_projection_identity_conflict" in error for error in manifest["validation_errors"])


def test_canonical_key_collision_quarantines_alert_without_blocking_report(tmp_path):
    # 2026-12-20 morning: two observations shared one coarse canonical
    # event key (same cluster/source, different title/observation) and the
    # identity conflict blocked the whole scheduled report.
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    shared = {
        "source_key": "official-fixture",
        "topic_key": "taiwan-earthquake",
        "published_at": "2026-12-19T21:30:00Z",
        "event_cluster_key": "cluster-1",
    }
    market["events"] = {"items": [
        {**shared, "title": "Taiwan earthquake first report", "event": "Earthquake reported in Taiwan",
         "observation_id": "observation-one", "source_trace": "trace-one"},
        {**shared, "title": "Taiwan earthquake updated report", "event": "Earthquake updated in Taiwan",
         "observation_id": "observation-two", "source_trace": "trace-two"},
    ]}
    market_path.write_text(json.dumps(market), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "ready_with_quarantine"
    assert manifest["quarantined_alert_count"] == 1
    assert manifest["alert_projection_diagnostics"]["quarantined_alerts"][0]["reason"] == (
        "candidate_identity_conflict_quarantined"
    )


def test_two_required_projections_record_identity_routes_without_exposing_source_inputs(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    shared_key = "a" * 32
    shared = {"kind": "official_event", "source_key": "official-fixture", "required_for_release": True}
    market["events"] = {"items": [
        {**shared, "notification_key": shared_key, "event_key": "first-upstream-key",
         "title": "First fixture title", "event": "First official statement",
         "source_trace": "private-trace-one", "observation_id": "observation-one"},
        {**shared, "notification_id": shared_key,
         "title": "Second fixture title", "event": "Second official statement",
         "source_trace": "private-trace-two", "observation_id": "observation-two"},
    ]}
    market_path.write_text(json.dumps(market), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    result = release_build_result(manifest, started_at="2026-12-01T06:42:00Z")

    assert manifest["status"] == "invalid"
    conflict, = result["fatal_alert_conflicts"]
    assert conflict["notification_id"] == shared_key
    assert conflict["conflict_origin"] == "candidate_projections"
    assert conflict["left_projection"]["identity_origin"] == "notification_key"
    assert conflict["right_projection"]["identity_origin"] == "notification_id"
    assert {"title", "event", "observation_id"} <= set(conflict["differing_fields"])
    left_trace = conflict["left_projection"]["input_fingerprints"]["source_trace"]
    right_trace = conflict["right_projection"]["input_fingerprints"]["source_trace"]
    assert left_trace != right_trace
    evidence = json.dumps(result)
    assert "private-trace-" not in evidence
    assert "First official statement" not in evidence
    alert_dir = tmp_path / "site" / "data" / "alerts"
    assert not list(alert_dir.glob("*.json"))


def test_manifest_publishes_release_specific_immutable_alert_details(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["events"] = {"items": [{
        "notification_id": "fj-item-1",
        "event_cluster_key": "fj-cluster-1",
        "snapshot_id": "market-12345678",
        "observation_id": "obs-1",
        "event": "伊朗通信基礎設施事件",
        "why_important": "來源影響評估：油價與通膨風險可能上升；仍待官方核對。",
        "possible_linkage": "關聯美國市場：NASDAQ、US10Y。",
        "stock_observation": "觀察 NASDAQ、US10Y 是否同步。",
        "market_evidence": [{"ticker": "NASDAQ", "price": 26199.44, "change_percent": 0.38}, {"ticker": "US10Y", "price": 4.79, "change_percent": -0.21}],
        "vendor_importance": 10,
        "prstk_risk_level": "R0",
    }]}
    market_path.write_text(json.dumps(market), encoding="utf-8")

    first = build_release_manifest(root=tmp_path)
    assert first["status"] == "ready"
    assert "alert-index.json" in first["artifact_paths"]
    index = json.loads((tmp_path / "site" / "data" / "alert-index.json").read_text(encoding="utf-8"))
    first_row = next(row for row in index["alerts"] if row["notification_id"] == "fj-item-1")
    first_path = tmp_path / "site" / "data" / first_row["path"].removeprefix("data/")
    first_text = first_path.read_text(encoding="utf-8")
    first_alert = json.loads(first_text)
    assert first_alert["release_id"] == first["release_id"]
    assert len(first_alert["canonical_content_hash"]) == 64
    assert first_row["canonical_content_hash"] == first_alert["canonical_content_hash"]
    assert verify_release_files(first, root=tmp_path / "site") == []
    first_index_bytes = (tmp_path / "site" / "data" / "alert-index.json").read_bytes()
    repeated = build_release_manifest(root=tmp_path)
    assert repeated["release_id"] == first["release_id"]
    assert repeated["artifact_hashes"]["alert-index.json"] == first["artifact_hashes"]["alert-index.json"]
    assert (tmp_path / "site" / "data" / "alert-index.json").read_bytes() == first_index_bytes
    assert first_path.read_text(encoding="utf-8") == first_text

    market["events"]["items"][0]["why_important"] = "官方已發布後續說明；仍待市場核對。"
    market_path.write_text(json.dumps(market), encoding="utf-8")
    second = build_release_manifest(root=tmp_path)
    assert second["release_id"] != first["release_id"]
    assert first_path.read_text(encoding="utf-8") == first_text
    second_index = json.loads((tmp_path / "site" / "data" / "alert-index.json").read_text(encoding="utf-8"))
    rows = [row for row in second_index["alerts"] if row["notification_id"] == "fj-item-1"]
    assert {row["release_id"] for row in rows} == {first["release_id"], second["release_id"]}
    assert verify_release_files(second, root=tmp_path / "site") == []


def test_manifest_publishes_scheduled_briefing_alert_artifact(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["briefing"] = {
        "slot": "morning",
        "briefing_id": "briefing-morning-abc123",
        "observation_id": "briefing-observation-abc123",
        "notification_eligible": True,
        "status": "ready",
        "notification_reason": "candidate_ready",
        "public_short_message": "📊晨報｜費半+2.69%；官方數據已公布。",
        "assessment_summary": "今日判讀：費半+2.69%；官方數據已公布。",
        "canonical_content_hash": "b" * 64,
        "canonical_hash_version": 1,
        "themes": [{"title": "市場價格", "what_happened": "費半+2.69%。"}],
        "evidence": [{"source": "市場報價", "ticker": "SOX"}],
        "report_summary": {"schema_version": "report-summary-v1", "text": "原版摘要：費半上漲。"},
        "market_card_projection": {"cards": [{"ticker": "SOX", "price": 5200.0}]},
    }
    market["risk"] = {"us": {"label": "美股", "sentiment": {"score": 47.3, "label": "中立"}}}
    market_path.write_text(json.dumps(market, ensure_ascii=False), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    index = json.loads((tmp_path / "site" / "data" / "alert-index.json").read_text(encoding="utf-8"))
    row = next(item for item in index["alerts"] if item["notification_id"] == "briefing-morning-abc123")
    artifact = json.loads((tmp_path / "site" / "data" / row["path"]).read_text(encoding="utf-8"))

    assert artifact["kind"] == "market_briefing"
    assert artifact["public_short_message"] == market["briefing"]["public_short_message"]
    assert artifact["snapshot_id"] == market["snapshot_id"]
    context = artifact["notification_view_context"]
    assert context["release_id"] == manifest["release_id"]
    assert context["snapshot_id"] == market["snapshot_id"]
    assert context["risk"]["us"]["sentiment"]["score"] == 47.3
    assert context["briefing"]["report_summary"]["text"] == "原版摘要：費半上漲。"
    assert context["briefing"]["market_card_projection"]["cards"][0]["ticker"] == "SOX"
    assert row["sha256"] == sha256_file(tmp_path / "site" / "data" / row["path"])
    assert verify_release_files(manifest, root=tmp_path / "site") == []


def test_manifest_builds_hashed_bounded_lookup_for_large_historical_index(tmp_path):
    _artifacts(tmp_path)
    alert_dir = tmp_path / "site" / "data" / "alerts"
    alert_dir.mkdir(parents=True, exist_ok=True)
    target = {"notification_id": "archived-notification-0371", "release_id": "release-archived-0371"}
    for number in range(800):
        alert = {
            "notification_id": f"archived-notification-{number:04d}",
            "release_id": f"release-archived-{number:04d}",
            "snapshot_id": f"snapshot-{number:04d}",
            "observation_id": f"observation-{number:04d}",
            "created_at": "2026-08-04T10:00:00+08:00",
            "canonical_content_hash": "a" * 64,
        }
        filename = f"archive-{number:04d}.json"
        (alert_dir / filename).write_text(json.dumps(alert), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    descriptor = manifest["alert_lookup"]
    assert descriptor["schema_version"] == "1.0"
    assert manifest["artifact_hashes"]["alert-lookup-root.json"] == sha256_file(
        tmp_path / "site" / manifest["artifact_paths"]["alert-lookup-root.json"]
    )
    root_path = tmp_path / "site" / "data" / descriptor["path"]
    assert sha256_file(root_path) == descriptor["sha256"]

    found = None
    visited = set()

    def visit(reference):
        nonlocal found
        path = tmp_path / "site" / "data" / reference["path"]
        body = path.read_bytes()
        assert len(body) <= 64 * 1024
        assert sha256_file(path) == reference["sha256"]
        node = json.loads(body)
        if isinstance(node.get("rows"), list):
            found = next((row for row in node["rows"]
                if row["notification_id"] == target["notification_id"]
                and row["release_id"] == target["release_id"]), found)
            return
        for child in node.get("children", {}).values():
            if child["path"] not in visited:
                visited.add(child["path"])
                visit(child)

    visit(descriptor)
    assert found is not None
    assert found["snapshot_id"] == "snapshot-0371"
    assert verify_release_files(manifest, root=tmp_path / "site") == []


def test_manifest_normalizes_legacy_fj_priority_timestamp_alias(tmp_path):
    _artifacts(tmp_path)
    _market_with_source_health(tmp_path, {
        "last_received_at": "2026-09-10T12:39:48+00:00",
        "last_parsed_at": None,
        "parser_error_count": 5,
        "last_importance_ge9_at": "2026-09-10T12:39:48+00:00",
        "last_importance_ge8_at": "2026-09-10T12:39:48+00:00",
        "qualifying_item_count": 31,
        "pending_cluster_count": 31,
        "last_notification_decision": "eligible",
        "last_delivery_at": None,
    })

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "ready"
    market = json.loads((tmp_path / "site" / "data" / "market.json").read_text(encoding="utf-8"))
    source = market["source_health"]["sources"][0]
    observability = source["observability"]
    assert observability["last_importance_gte_9_at"] == "2026-09-10T12:39:48+00:00"
    assert "last_importance_ge9_at" not in observability
    assert "last_importance_ge8_at" not in observability


def test_manifest_isolates_unknown_optional_observability_and_keeps_core_release_ready(tmp_path):
    _artifacts(tmp_path)
    _market_with_source_health(tmp_path, {
        "last_received_at": "2026-09-10T12:39:48+00:00",
        "qualifying_item_count": 1,
        "unexpected_metric": "private-runtime-value",
    })

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "ready"
    market = json.loads((tmp_path / "site" / "data" / "market.json").read_text(encoding="utf-8"))
    source = market["source_health"]["sources"][0]
    assert "observability" not in source
    assert source["observability_contract_status"] == "isolated"
    assert source["observability_contract_errors"] == ["unknown_observability_field"]
    assert source["observability_contract_fields"] == ["unexpected_metric"]
    assert "optional_observability_contract_invalid" in source["issues"]


def test_manifest_preserves_creator_observability_contract(tmp_path):
    _artifacts(tmp_path)
    _market_with_source_health(tmp_path, {
        "observations": 2,
        "last_parsed_at": "2026-09-10T12:39:48+00:00",
        "morning_batch_state": "ready",
        "state": "healthy",
    })
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["source_health"]["sources"][0].update({
        "key": "creator_public",
        "label": "Creator public",
    })
    market_path.write_text(json.dumps(market), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "ready"
    normalized = json.loads(market_path.read_text(encoding="utf-8"))
    source = normalized["source_health"]["sources"][0]
    assert source["observability"]["observations"] == 2
    assert "optional_observability_contract_invalid" not in source.get("issues", [])


def test_manifest_does_not_isolate_observability_for_core_source(tmp_path):
    _artifacts(tmp_path)
    _market_with_source_health(tmp_path, {"unexpected_metric": 1}, core=True)

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "invalid"
    assert any("observability" in error for error in manifest["validation_errors"])


def test_scheduled_briefing_projection_preserves_primary_semantics_and_real_quotes(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["events"] = {"items": [{
        "notification_id": "market-alert-news-projection",
        "event_cluster_key": "market-alert-news-projection",
        "kind": "official_event",
        "source_key": "official_events",
        "source": "官方事件",
        "title": "官方重大市場事件",
        "event": "官方重大市場事件已確認。",
        "notification_status": "eligible",
        "market_evidence": [],
    }]}
    market["briefing"] = {
        "slot": "us_premarket",
        "briefing_id": "briefing-us-premarket-rich",
        "observation_id": "briefing-observation-rich",
        "notification_eligible": True,
        "status": "ready",
        "notification_reason": "candidate_ready",
        "public_short_message": "📊 美股盤前｜能源設施事件已核對。",
        "assessment_summary": "今日判讀：能源設施事件已核對。",
        "canonical_content_hash": "c" * 64,
        "canonical_hash_version": 1,
        "session_news_summary": {
            "schema_version": "session-news-summary-v1",
            "status": "selected",
            "headline": "美股收盤焦點",
            "summary_sentences": ["來源摘要。", "行情觀察。"],
            "report_summary": {
                "schema_version": "report-summary-v1",
                "status": "ready",
                "text": "美股收盤聚焦企業財報。標普500最近收盤上漲0.50%。",
                "sentences": ["美股收盤聚焦企業財報。", "標普500最近收盤上漲0.50%。"],
                "fact_refs": [{"kind": "news", "story_id": "session-focus"}],
                "release_id": "",
                "snapshot_id": "",
            },
            "release_id": "",
            "snapshot_id": "",
            "source_url": "https://news.example/session-focus",
        },
        "report_summary": {
            "schema_version": "report-summary-v1",
            "status": "ready",
            "text": "美股收盤聚焦企業財報。標普500最近收盤上漲0.50%。",
            "sentences": ["美股收盤聚焦企業財報。", "標普500最近收盤上漲0.50%。"],
            "fact_refs": [{"kind": "news", "story_id": "session-focus"}],
            "release_id": "",
            "snapshot_id": "",
        },
        "primary_theme": {
            "canonical_event_key": "event-energy-1",
            "what_happened": "能源設施事件已核對。",
            "why_important": "事件可能影響能源供應觀察。",
            "market_implication": "等待油價與主要指數後續核對。",
            "stock_observation": "觀察能源與科技市場是否同步。",
            "source_evidence": [{"source": "FinancialJuice", "source_key": "financialjuice"}],
            "quote_evidence": [{
                "ticker": "NASDAQ",
                "price": 26506.99,
                "change_percent": -0.29,
                "freshness": "recent_close",
                "source_url": "https://finance.yahoo.com/quote/%5EIXIC",
            }],
        },
        "themes": [{"title": "FinancialJuice", "what_happened": "能源設施事件已核對。"}],
        "secondary_signals": [{"canonical_event_key": "event-market-2", "what_happened": "市場價格完成核對。"}],
        "displayed_event_keys": ["event-energy-1", "event-market-2"],
        "evidence": [{"source": "FinancialJuice"}],
    }
    market_path.write_text(json.dumps(market, ensure_ascii=False), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    index = json.loads((tmp_path / "site" / "data" / "alert-index.json").read_text(encoding="utf-8"))
    row = next(item for item in index["alerts"] if item["notification_id"] == "briefing-us-premarket-rich")
    artifact = json.loads((tmp_path / "site" / "data" / row["path"]).read_text(encoding="utf-8"))

    assert artifact["event"] == "能源設施事件已核對。"
    assert artifact["why_important"] == "事件可能影響能源供應觀察。"
    assert artifact["possible_linkage"] == "等待油價與主要指數後續核對。"
    assert artifact["market_evidence"][0]["price"] == 26506.99
    assert artifact["market_evidence"][0]["change_percent"] == -0.29
    assert artifact["source_evidence"][0]["source_key"] == "financialjuice"
    assert artifact["briefing"]["displayed_event_keys"] == ["event-energy-1", "event-market-2"]
    assert artifact["briefing"]["session_news_summary"]["release_id"] == manifest["release_id"]
    assert artifact["briefing"]["session_news_summary"]["snapshot_id"] == manifest["market_snapshot_id"]
    assert artifact["briefing"]["report_summary"]["release_id"] == manifest["release_id"]
    assert artifact["briefing"]["report_summary"]["snapshot_id"] == manifest["market_snapshot_id"]
    assert artifact["briefing"]["session_news_summary"]["report_summary"]["release_id"] == manifest["release_id"]
    assert artifact["report_summary"]["snapshot_id"] == manifest["market_snapshot_id"]
    alert_row = next(item for item in index["alerts"] if item["notification_id"] == "market-alert-news-projection")
    alert_artifact = json.loads((tmp_path / "site" / "data" / alert_row["path"]).read_text(encoding="utf-8"))
    assert alert_artifact["session_news_summary"]["release_id"] == manifest["release_id"]
    assert alert_artifact["session_news_summary"]["snapshot_id"] == manifest["market_snapshot_id"]
    assert alert_artifact["report_summary"]["release_id"] == manifest["release_id"]
    assert alert_artifact["report_summary"]["snapshot_id"] == manifest["market_snapshot_id"]
    assert verify_release_files(manifest, root=tmp_path / "site") == []


def test_taiwan_card_projection_is_bound_to_immutable_release_and_snapshot():
    artifact = _briefing_projection(
        {
            "slot": "post_close",
            "briefing_id": "briefing-taiwan-cards",
            "public_short_message": "📊 台股盤後｜現貨與期貨分列觀察。",
            "canonical_content_hash": "f" * 64,
            "market_card_projection": {
                "version": "taiwan-market-cards-v2",
                "market_scope": "taiwan",
                "slot": "post_close",
                "market_date": "2026-09-24",
                "instruments": [{"ticker": "TAIEX"}, {"ticker": "TXF"}],
            },
            "primary_theme": {"what_happened": "現貨與期貨資料已核對。", "quote_evidence": []},
        },
        release_id="release-fixed-123",
        market_snapshot_id="snapshot-fixed-456",
        created_at="2026-09-25T06:00:00Z",
    )
    projection = artifact["briefing"]["market_card_projection"]
    assert projection["version"] == "taiwan-market-cards-v2"
    assert projection["market_scope"] == "taiwan"
    assert projection["release_id"] == "release-fixed-123"
    assert projection["snapshot_id"] == "snapshot-fixed-456"
    assert projection["market_date"] == "2026-09-24"


def test_scheduled_briefing_projection_carries_decision_comparison_contract(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["briefing"] = {
        "slot": "morning",
        "briefing_id": "briefing-comparison-contract",
        "notification_eligible": True,
        "status": "ready",
        "public_short_message": "📊晨報｜市場偏多；台股核心證據同步。",
        "canonical_content_hash": "e" * 64,
        "primary_theme": {"title": "市場價格", "what_happened": "台股核心證據同步。"},
        "decision_fingerprint": "decision-a",
        "evidence_fingerprint": "evidence-a",
        "evidence_material": {"quotes": ["TAIEX"]},
        "summary_facts": [{"label": "市場狀態", "value": "偏多"}],
        "comparison_notification_key": "scheduled-anchor:taiwan:2026-09-08:morning",
        "material_changes": ["initial_market_decision"],
        "delivery_eligible": True,
        "suppression_reason": "",
    }
    market_path.write_text(json.dumps(market, ensure_ascii=False), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    index = json.loads((tmp_path / "site" / "data" / "alert-index.json").read_text(encoding="utf-8"))
    row = next(item for item in index["alerts"] if item["notification_id"] == "briefing-comparison-contract")
    artifact = json.loads((tmp_path / "site" / "data" / row["path"]).read_text(encoding="utf-8"))

    projection = artifact["briefing"]
    assert projection["decision_fingerprint"] == "decision-a"
    assert projection["evidence_fingerprint"] == "evidence-a"
    assert projection["summary_facts"][0]["label"] == "市場狀態"
    assert projection["comparison_notification_key"].startswith("scheduled-anchor:")
    assert projection["delivery_eligible"] is True
    assert projection["suppression_reason"] == ""
    assert verify_release_files(manifest, root=tmp_path / "site") == []


def test_new_briefing_projection_does_not_fallback_to_generic_top_level_quotes():
    artifact = _briefing_projection(
        {
            "slot": "us_premarket",
            "briefing_id": "briefing-no-generic-quote",
            "public_short_message": "📊 美股盤前｜地緣事件已核對。",
            "canonical_content_hash": "d" * 64,
            "primary_theme": {
                "canonical_event_key": "event-geopolitical-1",
                "what_happened": "地緣事件已核對。",
                "quote_evidence": [],
                "source_evidence": [{"source": "FinancialJuice"}],
            },
            "quote_evidence": [{
                "ticker": "NASDAQ",
                "price": 26586.58,
                "change_percent": 0.01,
            }],
        },
        release_id="release-test",
        market_snapshot_id="market-test",
        created_at="2026-09-05T00:00:00+00:00",
    )

    assert artifact["market_evidence"] == []
    assert artifact["briefing"]["quote_evidence"] == []


def test_manifest_rebuilds_alert_index_from_retained_immutable_files(tmp_path):
    _artifacts(tmp_path)
    alert_dir = tmp_path / "site" / "data" / "alerts"
    alert_dir.mkdir()
    retained = {
        "notification_id": "fj-retained-1",
        "release_id": "release-0aeca92fe754083e",
        "snapshot_id": "snapshot-retained",
        "observation_id": "observation-retained",
        "source_key": "financialjuice",
        "public_short_message": "🟣 FJ 9/10｜伊朗攻擊電信基礎設施。",
        "canonical_content_hash": "a" * 64,
        "canonical_hash_version": 1,
        "created_at": "2026-09-04T10:00:00+00:00",
    }
    retained_path = alert_dir / "fj-retained-1-release-0aeca92fe754083e.json"
    retained_path.write_text(json.dumps(retained, ensure_ascii=False), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    index = json.loads((tmp_path / "site" / "data" / "alert-index.json").read_text(encoding="utf-8"))
    row = next(item for item in index["alerts"] if item["release_id"] == retained["release_id"])
    assert row["path"] == f"alerts/{retained_path.name}"
    assert row["canonical_content_hash"] == retained["canonical_content_hash"]
    assert row["canonical_hash_version"] == retained["canonical_hash_version"]
    assert row["sha256"] == sha256_file(retained_path)
    assert "alert-index.json" in manifest["artifact_paths"]


def test_manifest_excludes_quarantined_fj_from_index_but_keeps_immutable_file(tmp_path):
    _artifacts(tmp_path)
    alert_dir = tmp_path / "site" / "data" / "alerts"
    alert_dir.mkdir()
    retained = {
        "notification_id": "fj-quarantined-1",
        "release_id": "release-0aeca92fe754083e",
        "snapshot_id": "snapshot-retained",
        "observation_id": "observation-quarantined",
        "source_key": "financialjuice",
        "public_short_message": "🟣 FJ 9/10｜伊朗攻擊電信基礎設施。",
        "canonical_content_hash": "b" * 64,
        "canonical_hash_version": 1,
        "created_at": "2026-09-04T10:00:00+00:00",
    }
    retained_path = alert_dir / "fj-quarantined-1-release-0aeca92fe754083e.json"
    retained_path.write_text(json.dumps(retained, ensure_ascii=False), encoding="utf-8")
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    quarantined = {
        "notification_id": retained["notification_id"],
        "observation_id": retained["observation_id"],
        "source": "FinancialJuice",
        "source_key": "financialjuice",
        "public_short_message": retained["public_short_message"],
        "notification_status": "not_eligible",
        "public_signal_eligible": False,
        "alert_eligible": False,
        "vendor_priority_notification": False,
        "delivery_eligible": False,
    }
    market["events"] = {"items": [quarantined]}
    market["financialjuice_observations"] = [quarantined]
    market["financialjuice_priority_decisions"] = [{
        "observation_id": retained["observation_id"],
        "notification_status": "not_eligible",
        "release_trace_required": True,
    }]
    market_path.write_text(json.dumps(market, ensure_ascii=False), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    index = json.loads((tmp_path / "site" / "data" / "alert-index.json").read_text(encoding="utf-8"))
    assert not any(item["notification_id"] == retained["notification_id"] for item in index["alerts"])
    assert retained_path.is_file()
    assert manifest["status"] == "ready_with_quarantine"


def test_immutable_alert_projection_keeps_mini_app_headline_aliases():
    artifact = _alert_projection(
        {
            "kind": "external_event",
            "source": "FinancialJuice",
            "source_key": "financialjuice",
            "title": "Nscale 與 Anthropic 合約",
            "brief_title": "FJ 快訊｜重要度 9/10｜Nscale 與 Anthropic 合約",
            "event": "Nscale 將與 Anthropic 簽署超過 1000 億美元合約。",
            "linked_markets": ["US10Y", "SOX"],
            "market_evidence": [{"ticker": "US10Y"}, {"ticker": "SOX"}],
        },
        release_id="release-test",
        market_snapshot_id="market-test",
        created_at="2026-09-03T00:00:00+00:00",
    )

    assert artifact["title"] == artifact["brief_title"]
    assert artifact["brief_title"].startswith("🟣 FJ")
    assert artifact["public_short_message"] == artifact["brief_title"]
    assert artifact["linked_markets"] == ["US10Y", "SOX"]


def test_v3_incomplete_fj_summary_is_blocked_at_release_projection():
    with pytest.raises(ValueError, match="public summary"):
        _alert_projection(
            {
                "kind": "external_event",
                "source": "FinancialJuice",
                "source_key": "financialjuice",
                "public_summary_version": "public-summary-v3",
                "public_summary_status": "incomplete",
                "public_short_message": "🟣 FJ 9/10｜更節能。",
            },
            release_id="release-test",
            market_snapshot_id="market-test",
            created_at="2026-09-16T00:00:00+00:00",
        )


def test_manifest_quarantines_explicitly_suppressed_incomplete_fj_without_blocking_core_release(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market.setdefault("events", {}).setdefault("items", []).append({
        "observation_id": "fj-incomplete-release",
        "source": "FinancialJuice",
        "source_key": "financialjuice",
        "public_summary_version": "public-summary-v3",
        "public_summary_status": "incomplete",
        "public_short_message": "🟣 FJ 9/10｜更節能。",
        "notification_status": "content_incomplete",
        "public_signal_eligible": False,
        "alert_eligible": False,
        "vendor_priority_notification": False,
    })
    market_path.write_text(json.dumps(market, ensure_ascii=False), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "ready_with_quarantine"
    assert manifest["alert_projection_status"] == "ready_with_quarantine"
    assert manifest["quarantined_alert_count"] == 1
    published_market = json.loads(market_path.read_text(encoding="utf-8"))
    assert not any(
        item.get("observation_id") == "fj-incomplete-release"
        for item in published_market["events"]["items"]
    )


def test_immutable_alert_projection_preserves_market_linkage_contract():
    artifact = _alert_projection(
        {
            "kind": "external_event",
            "source": "MOPS",
            "title": "6505 台塑化公告",
            "event": "台塑化公告營業額。",
            "linked_markets": ["6505", "TAIEX", "TXF"],
            "linked_market_details": [{"ticker": "TAIEX", "role": "market_index", "quote_available": True}],
            "market_linkage_basis": ["headline_company_code"],
            "market_linkage_status": "resolved",
            "market_sync_confirmed": False,
        },
        release_id="release-test",
        market_snapshot_id="market-test",
        created_at="2026-09-08T00:00:00+00:00",
    )

    assert artifact["linked_market_details"][0]["ticker"] == "TAIEX"
    assert artifact["market_linkage_status"] == "resolved"
    assert artifact["market_sync_confirmed"] is False


def test_manifest_publishes_release_bound_news_intelligence(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["news"] = {
        "provider_registry": build_news_intelligence([])["provider_registry"],
        "intelligence": build_news_intelligence(
            [{"title": "Fed statement", "url": "https://www.federalreserve.gov/a"}],
            market="us",
        ),
    }
    market_path.write_text(json.dumps(market), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "ready"
    assert manifest["artifact_paths"]["news.json"] == "data/news.json"
    assert manifest["schema_versions"]["news"] == "1.0"
    news = json.loads((tmp_path / "site" / "data" / "news.json").read_text(encoding="utf-8"))
    assert news["market_snapshot_id"] == manifest["market_snapshot_id"]
    assert verify_release_files(manifest, root=tmp_path / "site") == []


def test_manifest_records_external_observation_lineage(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["external_observations"] = [
        {"observation_id": "fj-2", "source": "FinancialJuice"},
        {"observation_id": "fj-1", "source": "financialjuice"},
    ]
    market_path.write_text(json.dumps(market), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["external_observation_count"] == 2
    assert manifest["external_observation_sources"] == ["financialjuice"]
    assert manifest["external_observation_status"] == "ready"
    assert manifest["external_observation_ids_hash"]
    assert verify_release_files(manifest, root=tmp_path / "site") == []


def test_manifest_publishes_multi_market_news_release(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    registry = build_news_intelligence([])["provider_registry"]
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["news"] = {
        "provider_registry": registry,
        "intelligence": {
            "taiwan": build_news_intelligence(
                [{"title": "TWSE filing", "url": "https://www.twse.com.tw/a"}],
                market="taiwan",
            ),
            "us": build_news_intelligence(
                [{"title": "Fed statement", "url": "https://www.federalreserve.gov/a"}],
                market="us",
            ),
        },
    }
    market_path.write_text(json.dumps(market), encoding="utf-8")
    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    news = json.loads((tmp_path / "site" / "data" / "news.json").read_text(encoding="utf-8"))
    assert set(news["markets"]) == {"taiwan", "us"}
    assert news["market_snapshot_id"] == manifest["market_snapshot_id"]
    assert verify_release_files(manifest, root=tmp_path / "site") == []


def test_manifest_reconciles_legacy_news_health_before_validation(tmp_path):
    """Raw provider volume must not block an empty, market-filtered release."""
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    intelligence = build_news_intelligence([], market="us")
    intelligence["source_health"] = [{
        "provider": "yahoo_finance",
        "key": "news_us_yahoo_finance",
        "status": "healthy",
        "item_count": 7,
    }]
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["news"] = {
        "provider_registry": intelligence["provider_registry"],
        "intelligence": {"us": intelligence},
    }
    market_path.write_text(json.dumps(market), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "ready"
    news = json.loads((tmp_path / "site" / "data" / "news.json").read_text(encoding="utf-8"))
    provider = news["markets"]["us"]["source_health"][0]
    assert provider["raw_item_count"] == 7
    assert provider["filtered_item_count"] == 0
    assert provider["item_count"] == 0
    assert provider["status"] == "no_event"


def test_multi_market_news_release_schema_rejects_missing_lineage(tmp_path):
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["news"] = {
        "provider_registry": build_news_intelligence([])["provider_registry"],
        "intelligence": {"taiwan": build_news_intelligence([], market="taiwan")},
    }
    market_path.write_text(json.dumps(market), encoding="utf-8")
    manifest = build_release_manifest(root=tmp_path)
    news_path = tmp_path / "site" / "data" / "news.json"
    news = json.loads(news_path.read_text(encoding="utf-8"))
    news.pop("market_snapshot_id")
    news_path.write_text(json.dumps(news), encoding="utf-8")
    manifest["artifact_hashes"]["news.json"] = sha256_file(news_path)
    assert verify_release_files(manifest, root=tmp_path / "site") == []
    # The local release gate, unlike hash-only verification, rejects the
    # malformed envelope before delivery.
    from src.release_gate import _validate_news_artifact

    errors = _validate_news_artifact(news, manifest)
    assert any("market_snapshot_id" in error for error in errors)


def test_manifest_publishes_release_bound_source_health_artifact(tmp_path):
    _artifacts(tmp_path)
    health_path = tmp_path / "site" / "data" / "source-health.json"
    # Minimal legacy source_health is intentionally not promoted; the
    # producer must provide the canonical health envelope before publication.
    assert not health_path.exists()
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["source_health"] = {"status": "healthy", "sources": [], "event_scan": {"status": "no_event"}}
    market_path.write_text(json.dumps(market), encoding="utf-8")
    manifest = build_release_manifest(root=tmp_path)
    assert manifest["artifact_paths"]["source-health.json"] == "data/source-health.json"
    health = json.loads(health_path.read_text(encoding="utf-8"))
    assert health["market_snapshot_id"] == manifest["market_snapshot_id"]
    assert verify_release_files(manifest, root=tmp_path / "site") == []


def test_manifest_carries_backtest_release_state_without_unlocking_advice(tmp_path):
    _artifacts(tmp_path)
    data = tmp_path / "site" / "data"
    research_path = data / "research-report.json"
    research = json.loads(research_path.read_text(encoding="utf-8"))
    research["backtest_release_contract"] = {
        "backtest_release": "backtest-12345678",
        "publication_state": "blocked",
        "publish_eligible": False,
        "blocking_reasons": ["survivorship audit did not pass"],
        "strategy_registry": [{"strategy_id": "value", "strategy_version": "v1"}],
    }
    research_path.write_text(json.dumps(research), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "ready"
    assert manifest["backtest_release"] == "backtest-12345678"
    assert manifest["backtest_publication_state"] == "blocked"
    assert manifest["strategy_registry"][0]["strategy_id"] == "value"


def test_manifest_fails_closed_for_missing_artifact(tmp_path):
    _artifacts(tmp_path)
    (tmp_path / "site" / "data" / "event-ledger.json").unlink()
    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "invalid"
    assert any("missing artifact" in item for item in manifest["validation_errors"])


def test_strict_manifest_rejects_legacy_research_artifact(tmp_path):
    _artifacts(tmp_path)
    manifest = build_release_manifest(root=tmp_path, require_production_research=True)
    assert manifest["status"] == "invalid"
    assert any("not a production scan" in item for item in manifest["validation_errors"])


def test_routine_manifest_computes_freshness_for_complete_production_research(tmp_path):
    _artifacts(tmp_path)
    data = tmp_path / "site" / "data"
    research_path = data / "research-report.json"
    research = json.loads(research_path.read_text(encoding="utf-8"))
    research.update({
        "generated_at": "2026-08-04T09:55:00+08:00",
        "scan_mode": "production", "scan_scope": "full",
        "publish_eligible": True, "production_eligible": True,
        "universe_expected": 1, "universe_scanned": 1,
        "universe_completed": 1, "universe_failed": 0,
        "research_run": {
            "run_id": "run-12345678", "scan_mode": "production",
            "scan_scope": "full", "source_commit_sha": "a" * 40,
            "producer": "pytest", "run_started_at": "2026-08-04T10:00:00+08:00",
            "run_finished_at": "2026-08-04T10:05:00+08:00",
        },
        "run_id": "run-12345678",
    })
    research_path.write_text(json.dumps(research), encoding="utf-8")
    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    assert manifest["research_freshness"] == "fresh"


def test_routine_manifest_marks_old_production_research_stale(tmp_path):
    _artifacts(tmp_path)
    data = tmp_path / "site" / "data"
    research_path = data / "research-report.json"
    research = json.loads(research_path.read_text(encoding="utf-8"))
    research.update({
        "generated_at": "2026-08-01T10:05:00+08:00",
        "scan_mode": "production", "scan_scope": "full",
        "publish_eligible": True, "production_eligible": True,
        "universe_expected": 1, "universe_scanned": 1,
        "universe_completed": 1, "universe_failed": 0,
        "research_run": {
            "run_id": "run-12345678", "scan_mode": "production",
            "scan_scope": "full", "source_commit_sha": "a" * 40,
            "producer": "pytest", "run_started_at": "2026-08-01T10:00:00+08:00",
            "run_finished_at": "2026-08-01T10:05:00+08:00",
        },
        "run_id": "run-12345678",
    })
    research_path.write_text(json.dumps(research), encoding="utf-8")
    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    assert manifest["research_freshness"] == "stale_fallback"


def test_strict_manifest_marks_explicit_stale_fallback(tmp_path):
    _artifacts(tmp_path)
    data = tmp_path / "site" / "data"
    research = json.loads((data / "research-report.json").read_text(encoding="utf-8"))
    research.update({
        "scan_mode": "production", "scan_scope": "full", "publish_eligible": True,
        "production_eligible": True, "universe_expected": 1, "universe_scanned": 1,
        "universe_completed": 1,
    })
    (data / "research-report.json").write_text(json.dumps(research), encoding="utf-8")
    manifest = build_release_manifest(
        root=tmp_path,
        require_production_research=True,
        allow_stale_research=True,
        research_fallback_reason="last-known-good research snapshot",
    )
    assert manifest["status"] == "invalid"
    assert manifest["research_fallback_used"] is True
    assert any("stale research fallback" in item for item in manifest["validation_errors"])


def test_allow_stale_research_converts_incomplete_scan_to_explicit_fallback(tmp_path):
    _artifacts(tmp_path)
    data = tmp_path / "site" / "data"
    research = json.loads((data / "research-report.json").read_text(encoding="utf-8"))
    research.update({
        "scan_mode": "production", "scan_scope": "bounded",
        "publish_eligible": False, "production_eligible": False,
        "universe_expected": 10, "universe_scanned": 3,
        "universe_completed": 3,
    })
    (data / "research-report.json").write_text(json.dumps(research), encoding="utf-8")
    manifest = build_release_manifest(
        root=tmp_path,
        allow_stale_research=True,
        research_fallback_reason="scan incomplete",
    )
    assert manifest["status"] == "invalid"
    assert manifest["research_fallback_used"] is True
    assert any("stale research fallback" in item for item in manifest["validation_errors"])
    stored = json.loads((data / "research-report.json").read_text(encoding="utf-8"))
    assert stored["publication_state"] == "fallback"
    assert stored["research_fallback_used"] is True


def test_strict_manifest_rejects_missing_production_timestamps(tmp_path):
    _artifacts(tmp_path)
    data = tmp_path / "site" / "data"
    research = json.loads((data / "research-report.json").read_text(encoding="utf-8"))
    research.update({
        "scan_mode": "production", "scan_scope": "full", "publish_eligible": True,
        "production_eligible": True, "universe_expected": 1, "universe_scanned": 1,
        "universe_completed": 1,
    })
    research.pop("generated_at", None)
    (data / "research-report.json").write_text(json.dumps(research), encoding="utf-8")
    manifest = build_release_manifest(root=tmp_path, require_production_research=True)
    assert manifest["status"] == "invalid"
    assert any("generated_at" in item for item in manifest["validation_errors"])


def test_manifest_detects_hash_tampering(tmp_path):
    _artifacts(tmp_path)
    manifest = build_release_manifest(root=tmp_path)
    write_release_manifest(manifest, tmp_path / "site" / "data" / "release-manifest.json")
    (tmp_path / "site" / "data" / "market.json").write_text("{}", encoding="utf-8")
    assert any("hash mismatch" in item for item in verify_release_files(manifest, root=tmp_path / "site"))


def test_manifest_normalizes_legacy_tpex_and_research_state(tmp_path):
    site_data = tmp_path / "site" / "data"
    site_data.mkdir(parents=True)
    (site_data / "market.json").write_text(json.dumps({
        "generated_at": "2026-08-04T10:00:00+08:00",
        "snapshot_id": "market-legacy01",
        "indices": [{
            "ticker": "TPEx", "price": 200, "quote_date": "2026-08-04",
            "source_label": "Yahoo", "quote_source": "Yahoo Finance",
            "source_url": "https://www.tpex.org.tw/example",
            "freshness": "recent", "technical_context": {"as_of": "2026-07-31"},
        }],
        "quotes": [], "source_health": {},
    }), encoding="utf-8")
    (site_data / "research-report.json").write_text(json.dumps({
        "schema_version": "2.0", "generated_at": "2026-08-04T10:00:00+08:00",
        "sources": [{
            "market": "taiwan", "strategy": "value", "scan_state": "complete",
            "candidates": 0, "data_gap_counts": {"universe": 0, "fundamentals": 0},
        }], "candidates": [], "health": {},
    }), encoding="utf-8")
    (site_data / "event-ledger.json").write_text(json.dumps({
        "schema_version": 1, "retention_days": 30, "events": {},
    }), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    assert manifest["normalization_notes"]
    market = json.loads((site_data / "market.json").read_text(encoding="utf-8"))
    research = json.loads((site_data / "research-report.json").read_text(encoding="utf-8"))
    assert market["indices"][0]["source_label"] == "TPEx"
    assert market["indices"][0]["quote_source"] == "TPEx public quote"
    assert market["indices"][0]["technical_context_stale"] is True
    assert research["sources"][0]["candidate_state"] == "no_candidates"
    assert isinstance(research["sources"][0]["data_gap_counts"], int)
    assert research["snapshot_id"] == manifest["research_snapshot_id"]


def test_manifest_downgrades_unproven_formal_candidates_to_data_gap(tmp_path):
    """A stale summary must not make an empty published file fail the release."""
    _artifacts(tmp_path)
    site_data = tmp_path / "site" / "data"
    (site_data / "research-report.json").write_text(json.dumps({
        "schema_version": "2.0", "generated_at": "2026-08-04T10:00:00+08:00",
        "sources": [{
            "market": "us", "strategy": "value", "scan_state": "complete",
            "candidates": 0, "visible_candidates": 0,
            "formal_candidates": 5, "observation_candidates": 0,
            "candidate_state": "no_candidates",
        }], "candidates": [], "health": {},
    }), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    research = json.loads((site_data / "research-report.json").read_text(encoding="utf-8"))
    source = research["sources"][0]
    assert source["formal_candidates"] == 0
    assert source["candidate_state"] == "data_gap"
    assert source["data_gap_counts"] == 1
    assert any("count mismatch" in note for note in manifest["normalization_notes"])


def test_manifest_url_is_authoritative_when_fallback_domain_is_stale(tmp_path):
    site_data = tmp_path / "site" / "data"
    site_data.mkdir(parents=True)
    (site_data / "market.json").write_text(json.dumps({
        "generated_at": "2026-08-04T10:00:00+08:00",
        "snapshot_id": "market-url01",
        "indices": [{
            "ticker": "TAIEX", "price": 200, "quote_date": "2026-08-04",
            "source_label": "TPEx", "quote_source": "TPEx public quote",
            "source_domain": "tpex.org.tw",
            "source_url": "https://finance.yahoo.com/quote/^TWII",
            "freshness": "recent",
        }],
        "quotes": [], "source_health": {},
    }), encoding="utf-8")
    (site_data / "research-report.json").write_text(json.dumps({
        "schema_version": "2.0", "generated_at": "2026-08-04T10:00:00+08:00",
        "sources": [], "candidates": [], "health": {},
    }), encoding="utf-8")
    (site_data / "event-ledger.json").write_text(json.dumps({
        "schema_version": 1, "retention_days": 30, "events": {},
    }), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    market = json.loads((site_data / "market.json").read_text(encoding="utf-8"))
    quote = market["indices"][0]
    assert quote["source_domain"] == "finance.yahoo.com"
    assert quote["source_label"] == "Yahoo"
    assert quote["quote_source"] == "Yahoo public quote"


def test_manifest_downgrades_stale_live_quote_and_blocks_alert(tmp_path):
    site_data = tmp_path / "site" / "data"
    site_data.mkdir(parents=True)
    (site_data / "market.json").write_text(json.dumps({
        "generated_at": "2026-08-04T10:00:00+08:00",
        "snapshot_id": "market-stale01",
        "indices": [{
            "ticker": "TAIEX", "price": 200, "quote_date": "2026-08-04",
            "source_label": "TWSE", "quote_source": "TWSE MIS",
            "source_url": "https://mis.twse.com.tw/stock/api/getStockInfo.jsp",
            "freshness": "live", "stale_used": True, "alert_eligible": True,
        }],
        "quotes": [], "source_health": {},
    }), encoding="utf-8")
    (site_data / "research-report.json").write_text(json.dumps({
        "schema_version": "2.0", "generated_at": "2026-08-04T10:00:00+08:00",
        "snapshot_id": "research-stale01", "sources": [], "candidates": [], "health": {},
    }), encoding="utf-8")
    (site_data / "event-ledger.json").write_text(json.dumps({
        "schema_version": 1, "retention_days": 30, "events": {},
    }), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)
    assert manifest["status"] == "ready"
    quote = json.loads((site_data / "market.json").read_text(encoding="utf-8"))["indices"][0]
    assert quote["freshness"] == "recent_close"
    assert quote["alert_eligible"] is False


def test_manifest_helpers_cover_invalid_objects_and_gap_types(tmp_path):
    missing, error = _read_object(tmp_path / "missing.json")
    assert missing is None and "missing artifact" in error
    bad = tmp_path / "bad.json"
    bad.write_text("[]", encoding="utf-8")
    value, error = _read_object(bad)
    assert value is None and "must be an object" in error
    assert _gap_count(True) == 1
    assert _gap_count(2.0) == 2
    assert _gap_count({"a": 2, "b": 1.5}) == 3
    assert _gap_count("not-a-count") is None
    assert content_snapshot_id({}, "market").startswith("market-")
    payload = tmp_path / "payload"
    payload.write_bytes(b"abc")
    assert len(sha256_file(payload)) == 64


def test_manifest_normalizers_reconcile_provider_and_candidate_fields():
    market = {
        "indices": [{
            "ticker": "TPEx", "source_url": "https://www.tpex.org.tw/q",
            "source_label": "Yahoo", "quote_source": "Yahoo", "source_domain": "old.example",
            "quote_date": "2026-08-09", "technical_context": {"as_of": "2026-08-01"},
            "freshness": "live", "stale_used": True, "alert_eligible": True,
        }],
        "quotes": [],
    }
    notes = _normalize_market(market)
    quote = market["indices"][0]
    assert notes and quote["source_label"] == "TPEx"
    assert quote["source_domain"] == "tpex.org.tw"
    assert quote["freshness"] == "recent_close"
    assert quote["technical_context_stale"] is True
    research = {"sources": [{"candidates": 2, "formal_candidates": 3, "data_gap_counts": {"a": 1}}]}
    notes = _normalize_research(research)
    source = research["sources"][0]
    assert notes and source["visible_candidates"] == 2
    assert source["candidate_state"] == "data_gap"
    assert source["formal_candidates"] == 0


def test_verify_release_files_reports_missing_hash_and_path(tmp_path):
    errors = verify_release_files({"artifact_hashes": {"market.json": "x", "event.json": "y"}, "artifact_paths": {"market.json": "missing.json"}}, root=tmp_path)
    assert any("artifact missing" in item for item in errors)
    assert any("artifact missing" in item for item in errors)
    assert verify_release_files({"artifact_hashes": None, "artifact_paths": None}, root=tmp_path)


def test_verify_release_files_requires_all_core_artifacts(tmp_path):
    errors = verify_release_files(
        {
            "artifact_hashes": {"market.json": "a" * 64},
            "artifact_paths": {"market.json": "data/market.json"},
        },
        root=tmp_path,
    )
    assert "manifest hash missing: research-report.json" in errors
    assert "manifest path missing: research-report.json" in errors
    assert "manifest hash missing: event-ledger.json" in errors
    assert "manifest path missing: event-ledger.json" in errors


def test_manifest_read_object_rejects_invalid_json(tmp_path):
    path = tmp_path / "invalid.json"
    path.write_text("{", encoding="utf-8")
    value, error = _read_object(path)
    assert value is None and "JSONDecodeError" in error


def test_manifest_normalizer_handles_non_lists_and_unknown_provider():
    market = {"indices": "invalid", "quotes": [{"source_url": "https://example.test/q", "source_label": ""}]}
    assert _normalize_market(market)
    assert market["quotes"][0].get("source_label") == ""
    assert _normalize_research({"sources": "invalid"}) == []


def test_manifest_normalizer_uses_declared_provider_when_url_is_absent():
    market = {
        "indices": [{
            "ticker": "TAIEX", "source_label": "TWSE",
            "quote_source": "TWSE MIS", "source_domain": "twse.com.tw",
        }],
        "quotes": [{"ticker": "BTC", "quote_source": "Yahoo Finance"}],
    }
    notes = _normalize_market(market)
    assert notes
    assert market["indices"][0]["source_label"] == "TWSE"
    assert market["quotes"][0]["source_label"] == "Yahoo"


def test_string_importance_conflict_quarantines_without_blocking_report(tmp_path):
    # 2026-12-20 run 50564009686: live events carry string importance
    # ("high-risk"/"normal"); float() raised and made every such alert
    # non-quarantinable, so one collision blocked the morning report.
    _artifacts(tmp_path)
    market_path = tmp_path / "site" / "data" / "market.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    shared = {
        "source_key": "gdacs",
        "topic_key": "gdacs",
        "kind": "major_event",
        "importance": "high-risk",
        "published_at": "2026-12-19T21:30:00Z",
        "event_cluster_key": "cluster-gdacs",
    }
    market["events"] = {"items": [
        {**shared, "title": "GDACS紅色洪災警示", "event": "GDACS red flood alert",
         "observation_id": "observation-one", "source_trace": "trace-one"},
        {**shared, "title": "GDACS紅色洪災警示更新", "event": "GDACS red flood alert updated",
         "observation_id": "observation-two", "source_trace": "trace-two"},
    ]}
    market_path.write_text(json.dumps(market, ensure_ascii=False), encoding="utf-8")

    manifest = build_release_manifest(root=tmp_path)

    assert manifest["status"] == "ready_with_quarantine"
    assert manifest["quarantined_alert_count"] == 1
