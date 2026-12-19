import json
from datetime import UTC, datetime, timedelta

from src.artifact_contract import validate_events
from src.event_ledger import (
    EventLedger,
    canonical_event_key,
    event_source_url,
    normalize_source_url,
    preflight_event_provenance,
    sanitize_event_ledger_document,
    source_url_diagnostic,
)
from src.financialjuice_notification import financialjuice_notification_key


def test_url_normalization_drops_tracking_and_www():
    assert normalize_source_url("https://www.example.com/a/?utm_source=x&b=2#part") == "https://example.com/a?b=2"


def test_canonical_key_converges_syndicated_event_facts():
    first = {"source_key": "conflict", "title": "Trump statement on Iran", "url": "https://one.example/a", "released_at": "2026-08-01T10:00:00+00:00"}
    second = {"source_key": "conflict", "title": "Iran statement by Trump", "url": "https://two.example/b", "released_at": "2026-08-01T10:10:00+00:00"}
    assert canonical_event_key(first) == canonical_event_key(second)


def test_fj_event_identity_stays_on_fact_when_material_version_changes():
    first = {
        "source_key": "financialjuice",
        "canonical_fact_key": "financialjuice-fact:waller-1",
        "material_fact_version": "financialjuice-fact-version:1",
    }
    follow_up = {**first, "material_fact_version": "financialjuice-fact-version:2"}
    assert canonical_event_key(first) == canonical_event_key(follow_up)
    assert financialjuice_notification_key(first) != financialjuice_notification_key(follow_up)


def test_financialjuice_notification_identity_prevents_unrelated_cache_collision():
    first = {
        "source_key": "financialjuice",
        "notification_id": "fj-item-iran",
        "title": "Iran telecom attack",
    }
    second = {
        "source_key": "financialjuice",
        "notification_id": "fj-item-nscale",
        "title": "Nscale Anthropic contract",
    }
    assert canonical_event_key(first) != canonical_event_key(second)
    assert canonical_event_key(first) != canonical_event_key({**first, "title": "replayed title"})


def test_financialjuice_identity_ignores_ingress_ids_and_urls_when_facts_match():
    first = {
        "source_key": "financialjuice",
        "notification_id": "mail-item-1",
        "item_id": "mail-item-1",
        "source_url": "https://one.example/fj/1?utm_source=mail",
        "event": "Iran telecom infrastructure attack reported。",
        "possible_impact": "Energy risk may rise。",
    }
    replay = {
        **first,
        "notification_id": "mail-item-2",
        "item_id": "mail-item-2",
        "source_url": "https://two.example/fj/2",
    }
    assert canonical_event_key(first) == canonical_event_key(replay)


def test_financialjuice_delivery_without_article_url_keeps_vendor_provenance(tmp_path):
    ledger = EventLedger(tmp_path / "ledger.json")
    ledger.record_delivery({
        "source_key": "financialjuice",
        "notification_id": "fj-without-article-url",
        "title": "FJ event",
    })
    record = next(iter(ledger.records.values()))
    assert record["source_url"] == "https://financialjuice.com/"
    assert record["source_domain"] == "financialjuice.com"


def test_market_event_uses_nested_quote_provenance_for_ledger_contract(tmp_path):
    event = {
        "kind": "market_signal",
        "instrument": {
            "ticker": "SOX",
            "source_url": "https://finance.yahoo.com/quote/%5ESOX",
        },
    }
    assert event_source_url(event) == "https://finance.yahoo.com/quote/%5ESOX"
    ledger = EventLedger(tmp_path / "ledger.json")
    ledger.observe(event)
    ledger.save()
    record = next(iter(ledger.records.values()))
    assert record["source_url"] == "https://finance.yahoo.com/quote/%5ESOX"
    assert record["source_domain"] == "finance.yahoo.com"
    assert validate_events({"schema_version": 1, "retention_days": 30, "events": ledger.records}) == []


def test_provider_label_is_not_promoted_to_a_fake_source_url():
    assert event_source_url({"source": "FinancialJuice", "source_url": "FinancialJuice"}) == ""


def test_event_provenance_preflight_rejects_insecure_primary_and_secondary_sources():
    insecure_primary = {
        "source_key": "official",
        "title": "HTTP source must not enter the ledger",
        "source_url": "http://example.test/article",
    }
    insecure_secondary = {
        "source_key": "official",
        "title": "Secondary HTTP source must not enter the ledger",
        "source_url": "https://example.test/article",
        "verified_sources": ["https://example.test/article", "http://mirror.test/article"],
    }
    primary = preflight_event_provenance(insecure_primary)
    secondary = preflight_event_provenance(insecure_secondary)
    assert primary["ok"] is False
    assert primary["reason"] == "ledger_source_url_invalid"
    assert primary["source_url_evidence"]["scheme"] == "http"
    assert secondary["ok"] is False
    assert secondary["reason"] == "ledger_verified_source_invalid"


def test_source_url_diagnostic_keeps_safe_identity_and_redacts_query_values():
    evidence = source_url_diagnostic({
        "source_url": "http://news.example/story/iran?token=do-not-persist&edition=morning",
    })
    serialized = json.dumps(evidence)
    assert evidence["present"] is True
    assert evidence["scheme"] == "http"
    assert evidence["host"] == "news.example"
    assert evidence["query_keys"] == ["edition", "token"]
    assert evidence["query_values_redacted"] is True
    assert "do-not-persist" not in serialized
    assert "morning" not in serialized


def test_source_url_diagnostic_marks_missing_url_as_unknown_evidence():
    assert source_url_diagnostic({"source_key": "official"}) == {
        "present": False,
        "parse_status": "missing",
    }


def test_fj_provenance_preflight_keeps_established_vendor_homepage_fallback():
    result = preflight_event_provenance({
        "source_key": "financialjuice",
        "notification_id": "fj-no-article-url",
        "title": "Reviewed FJ event",
    })
    assert result["ok"] is True
    assert result["source_url"] == "https://financialjuice.com/"


def test_legacy_invalid_provenance_is_quarantined_without_losing_event_or_claim_history(tmp_path):
    valid_event = {
        "source_key": "official",
        "notification_id": "legacy-event-1",
        "title": "Persisted event",
        "source_url": "https://trusted.example/item",
    }
    event_key = canonical_event_key(valid_event)
    observed_at = datetime.now(UTC).replace(microsecond=0)
    earlier_at = observed_at - timedelta(minutes=5)
    record = {
        "canonical_key": event_key,
        "event_type": "official",
        "source_url": "FinancialJuice",
        "source_domain": "FinancialJuice",
        "verified_sources": ["FinancialJuice", "http://unsafe.example/item"],
        "first_discovered_at": earlier_at.isoformat(),
        "last_reminded_at": observed_at.isoformat(),
        "updated_at": observed_at.isoformat(),
        "last_title": "Persisted event",
        "delivery_history": [{"trace_id": "receipt-1", "sent_at": observed_at.isoformat()}],
    }
    claim = {
        "notification_key": "notification-1",
        "status": "delivered",
        "recipient_hashes": ["recipient-a"],
        "delivered_recipient_hashes": ["recipient-a"],
    }
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps({
        "schema_version": 1,
        "retention_days": 30,
        "events": {event_key: record},
        "delivery_claims": {"notification-1": claim},
    }), encoding="utf-8")

    ledger = EventLedger(path)
    cleaned = ledger.records[event_key]
    assert cleaned["canonical_key"] == event_key
    assert cleaned["last_title"] == "Persisted event"
    assert cleaned["delivery_history"] == record["delivery_history"]
    assert cleaned["source_url"] == ""
    assert cleaned["source_domain"] == ""
    assert cleaned["verified_sources"] == []
    assert cleaned["provenance_status"] == "quarantined"
    assert validate_events({"schema_version": 1, "retention_days": 30, "events": ledger.records}) == []

    ledger.save()
    reloaded = EventLedger(path)
    assert reloaded.delivery_claims["notification-1"] == claim
    assert reloaded.records[event_key]["delivery_history"] == record["delivery_history"]
    serialized = path.read_text(encoding="utf-8")
    assert "FinancialJuice" not in serialized
    assert "unsafe.example" not in serialized

    reloaded.observe(valid_event)
    healed = reloaded.records[event_key]
    assert healed["source_url"] == "https://trusted.example/item"
    assert healed["provenance_status"] == "verified"
    assert "provenance_error" not in healed
    assert healed["delivery_history"] == record["delivery_history"]
    assert reloaded.delivery_claims["notification-1"] == claim


def test_legacy_invalid_primary_recovers_from_a_valid_verified_source():
    original = {
        "canonical_key": "f" * 32,
        "source_url": "http://invalid.example/item",
        "source_domain": "invalid.example",
        "verified_sources": ["http://also-invalid.example/item", "https://verified.example/item"],
    }
    cleaned = sanitize_event_ledger_document({
        "schema_version": 1,
        "retention_days": 30,
        "events": {original["canonical_key"]: original},
        "delivery_claims": {"keep": {"status": "delivered"}},
    })
    document, notes = cleaned
    recovered = document["events"][original["canonical_key"]]
    assert recovered["source_url"] == "https://verified.example/item"
    assert recovered["source_domain"] == "verified.example"
    assert recovered["verified_sources"] == ["https://verified.example/item"]
    assert recovered["provenance_status"] == "recovered"
    assert "http://invalid.example/item" not in str(document)
    assert document["delivery_claims"] == {"keep": {"status": "delivered"}}
    assert notes == ["event-ledger: repaired_provenance_records=1"]


def test_observe_quarantines_invalid_provenance_without_persisting_the_raw_url(tmp_path):
    ledger = EventLedger(tmp_path / "ledger.json")
    invalid = {"source_key": "official", "title": "No trusted source", "source_url": "FinancialJuice"}

    observed = ledger.observe(invalid)
    record = ledger.records[observed["canonical_key"]]
    assert record["provenance_status"] == "quarantined"
    assert record["source_url"] == ""
    assert record["verified_sources"] == []
    assert "FinancialJuice" not in str(record)
    assert validate_events({"schema_version": 1, "retention_days": 30, "events": ledger.records}) == []


def test_ledger_retains_reminder_fields_and_prunes_after_thirty_days(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = EventLedger(path)
    event = {"source_key": "fed", "title": "FOMC statement", "url": "https://fed.example/x", "released_at": "2026-08-01T10:00:00+00:00"}
    now = datetime(2026, 8, 1, tzinfo=UTC)
    record = ledger.observe(event, now=now)
    assert record["first_discovered_at"].startswith("2026-08-01")
    ledger.mark_reminded(event, now=now)
    ledger.save()
    reloaded = EventLedger(path)
    assert reloaded.records[canonical_event_key(event)]["last_reminded_at"].startswith("2026-08-01")
    assert reloaded.prune(now + timedelta(days=31)) == 1


def test_default_event_cooldown_is_thirty_minutes(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = EventLedger(path)
    event = {"source_key": "fed", "title": "FOMC statement", "url": "https://fed.example/x", "released_at": "2026-08-01T10:00:00+00:00"}
    first = datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
    ledger.mark_reminded(event, now=first)
    assert ledger.should_remind(event, now=first + timedelta(minutes=29)) is False
    assert ledger.should_remind(event, now=first + timedelta(minutes=30)) is True


def test_notification_claim_is_atomic_and_retries_only_failed_recipients(tmp_path):
    path = tmp_path / "ledger.json"
    first = EventLedger(path)
    second = EventLedger(path)
    claimed = first.claim_notification("fj:event-1", recipient_hashes=("ok", "retry"), run_id="run-a")
    assert claimed["status"] == "claimed"
    assert second.claim_notification("fj:event-1", recipient_hashes=("ok", "retry"), run_id="run-b")["status"] == "in_flight"

    first.complete_notification_claim(
        "fj:event-1",
        delivered_recipient_hashes=("ok",),
        failed_recipient_hashes=("retry",),
    )
    retried = second.claim_notification("fj:event-1", recipient_hashes=("ok", "retry"), run_id="run-c")
    assert retried["status"] == "claimed"
    assert retried["pending_recipient_hashes"] == ["retry"]
    second.complete_notification_claim("fj:event-1", delivered_recipient_hashes=("retry",))
    assert first.claim_notification("fj:event-1", recipient_hashes=("ok", "retry"))["status"] == "already_delivered"


def test_scheduled_anchor_claim_is_unique_and_coalesces_same_decision(tmp_path):
    path = tmp_path / "ledger.json"
    first = EventLedger(path)
    second = EventLedger(path)
    anchor = "taiwan:2026-09-07:post_close"
    claimed = first.claim_scheduled_brief(anchor, decision_fingerprint="decision-1", recipient_hashes=("r",), run_id="a")
    assert claimed["status"] == "claimed"
    assert second.claim_scheduled_brief(anchor, decision_fingerprint="decision-1", recipient_hashes=("r",), run_id="b")["status"] == "in_flight"
    first.complete_notification_claim("scheduled-anchor:" + anchor, delivered_recipient_hashes=("r",))
    assert second.claim_scheduled_brief(anchor, decision_fingerprint="decision-1", recipient_hashes=("r",))["status"] == "already_delivered"
    assert second.claim_scheduled_brief("taiwan:2026-09-07:morning", decision_fingerprint="decision-1", recipient_hashes=("r",))["status"] == "same_decision"


def test_scheduled_anchor_policy_sends_each_eligible_anchor_with_same_decision(tmp_path):
    ledger = EventLedger(tmp_path / "ledger.json")
    first = ledger.claim_scheduled_brief(
        "taiwan:2026-09-07:morning",
        decision_fingerprint="decision-1",
        market_scope="台股",
        delivery_policy="scheduled_anchor",
        recipient_hashes=("r",),
    )
    assert first["status"] == "claimed"
    ledger.complete_notification_claim(first["notification_key"], delivered_recipient_hashes=("r",))

    second = ledger.claim_scheduled_brief(
        "taiwan:2026-09-07:post_close",
        decision_fingerprint="decision-1",
        market_scope="台股",
        delivery_policy="scheduled_anchor",
        recipient_hashes=("r",),
    )
    assert second["status"] == "claimed"
    assert second["notification_key"] != first["notification_key"]


def test_scheduled_anchor_preview_policy_does_not_coalesce_same_decision(tmp_path):
    ledger = EventLedger(tmp_path / "ledger.json")
    first = ledger.claim_scheduled_brief(
        "us:2026-09-07:us_premarket",
        decision_fingerprint="decision-1",
        market_scope="美股",
        delivery_policy="scheduled_anchor",
        recipient_hashes=("r",),
    )
    ledger.complete_notification_claim(first["notification_key"], delivered_recipient_hashes=("r",))
    preview = ledger.scheduled_decision_preview(
        "us:2026-09-07:us_premarket",
        decision_fingerprint="decision-1",
        market_scope="美股",
        delivery_policy="scheduled_anchor",
    )
    assert preview["suppression_reason"] == "anchor_already_delivered"

    next_preview = ledger.scheduled_decision_preview(
        "us:2026-09-08:us_premarket",
        decision_fingerprint="decision-1",
        market_scope="美股",
        delivery_policy="scheduled_anchor",
    )
    assert next_preview["delivery_eligible"] is True


def test_scheduled_decision_compares_only_latest_market_state_for_a_b_a(tmp_path):
    ledger = EventLedger(tmp_path / "ledger.json")
    first = datetime(2026, 9, 7, 1, 0, tzinfo=UTC)
    first_claim = ledger.claim_scheduled_brief(
        "taiwan:2026-09-07:morning",
        decision_fingerprint="state-a",
        market_scope="台股",
        recipient_hashes=("r",),
        now=first,
    )
    assert first_claim["status"] == "claimed"
    ledger.complete_notification_claim(
        first_claim["notification_key"], delivered_recipient_hashes=("r",), now=first,
    )
    second_claim = ledger.claim_scheduled_brief(
        "taiwan:2026-09-07:post_close",
        decision_fingerprint="state-b",
        market_scope="台股",
        recipient_hashes=("r",),
        now=first.replace(hour=7),
    )
    assert second_claim["status"] == "claimed"
    ledger.complete_notification_claim(
        second_claim["notification_key"], delivered_recipient_hashes=("r",), now=first.replace(hour=7),
    )
    # Returning to A is a new decision relative to the immediately previous
    # B state; old fingerprints are retained for audit, not permanent bans.
    third_claim = ledger.claim_scheduled_brief(
        "taiwan:2026-09-08:morning",
        decision_fingerprint="state-a",
        market_scope="台股",
        recipient_hashes=("r",),
        now=first.replace(day=8),
    )
    assert third_claim["status"] == "claimed"


def test_scheduled_decision_preview_is_read_only(tmp_path):
    ledger = EventLedger(tmp_path / "ledger.json")
    preview = ledger.scheduled_decision_preview(
        "taiwan:2026-09-07:morning",
        decision_fingerprint="state-a",
        market_scope="台股",
    )
    assert preview["delivery_eligible"] is True
    assert ledger.delivery_claims == {}


def test_unreadable_ledger_fails_closed_for_scheduled_preview_and_claim(tmp_path):
    path = tmp_path / "ledger.json"
    path.write_text("{not-json", encoding="utf-8")
    ledger = EventLedger(path)

    preview = ledger.scheduled_decision_preview(
        "taiwan:2026-09-08:morning",
        decision_fingerprint="state-a",
        market_scope="台股",
    )
    assert preview["delivery_eligible"] is False
    assert preview["suppression_reason"] == "ledger_unreadable"

    claim = ledger.claim_scheduled_brief(
        "taiwan:2026-09-08:morning",
        decision_fingerprint="state-a",
        market_scope="台股",
        recipient_hashes=("r",),
    )
    assert claim["status"] == "suppressed"
    assert claim["suppression_reason"] == "ledger_unreadable"


def test_unchanged_theme_stays_suppressed_after_two_hours(tmp_path):
    ledger = EventLedger(tmp_path / "ledger.json")
    event = {
        "notification_theme_key": "middle-east-conflict",
        "title": "Iran conflict update",
        "event_cluster_key": "cluster-1",
        "risk_level": "R2",
    }
    first = datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
    assert ledger.theme_decision(event, now=first)["allowed"] is True
    ledger.mark_theme_notified(event, now=first)
    decision = ledger.theme_decision(event, now=first + timedelta(hours=12))
    assert decision["allowed"] is False
    assert decision["reason"] == "same_theme_unchanged"


def test_material_theme_replay_cases(tmp_path):
    ledger = EventLedger(tmp_path / "ledger.json")
    base = {
        "notification_theme_key": "nasdaq-price-move",
        "title": "Nasdaq move",
        "event_cluster_key": "cluster-1",
        "risk_level": "R2",
        "instrument": {"ticker": "NASDAQ", "change_percent": 1.6},
    }
    first = datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
    assert ledger.theme_decision(base, now=first)["allowed"] is True
    ledger.mark_theme_notified(base, now=first)
    assert ledger.theme_decision({**base, "instrument": {"ticker": "NASDAQ", "change_percent": 1.8}}, now=first + timedelta(minutes=5))["allowed"] is False
    assert ledger.theme_decision({**base, "instrument": {"ticker": "NASDAQ", "change_percent": 4.0}}, now=first + timedelta(minutes=6))["allowed"] is True
    ledger.mark_theme_notified({**base, "instrument": {"ticker": "NASDAQ", "change_percent": 4.0}}, now=first + timedelta(minutes=6))
    assert ledger.theme_decision({**base, "risk_level": "R3"}, now=first + timedelta(minutes=7))["allowed"] is True
    ledger.mark_theme_notified({**base, "risk_level": "R3"}, now=first + timedelta(minutes=7))
    assert ledger.theme_decision({**base, "direction": "down", "instrument": {"ticker": "NASDAQ", "change_percent": -2.0}}, now=first + timedelta(minutes=8))["allowed"] is True


def test_delivery_history_records_each_material_send(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = EventLedger(path)
    event = {
        "source_key": "energy",
        "title": "Oil supply disruption",
        "url": "https://energy.example/oil",
        "released_at": "2026-08-01T10:00:00+00:00",
        "risk_level": "警戒",
    }
    first = datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
    second = datetime(2026, 8, 1, 10, 40, tzinfo=UTC)
    ledger.record_delivery(event, sent_at=first, trace_id="trace-1", reason="official_event_monitor")
    ledger.record_delivery(event, sent_at=second, trace_id="trace-2", reason="official_event_monitor")
    ledger.save()
    rows = EventLedger(path).delivery_history()
    assert [row["trace_id"] for row in rows] == ["trace-1", "trace-2"]
    assert all(row["event_key"] == canonical_event_key(event) for row in rows)


def test_delivery_history_preserves_release_bound_financialjuice_trace(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = EventLedger(path)
    event = {
        "source_key": "financialjuice",
        "event_type": "energy",
        "title": "Oil supply risk",
        "event_cluster_key": "cluster-1",
        "observation_id_hash": "a" * 64,
        "item_id": "item-1",
        "vendor_importance": 8,
        "prstk_risk": {"prstk_risk_level": "R2"},
        "notification_reason": "vendor_priority_importance_ge_8",
        "parser_version": "financialjuice-compound-v1",
        "received_at": "2026-08-21T01:01:00+00:00",
        "release_id": "release-1",
        "snapshot_id": "snapshot-1",
        "delivery_status": "delivered",
    }
    ledger.record_delivery(event, trace_id="trace-fj", reason="scheduled_delivery")
    ledger.save()
    row = EventLedger(path).delivery_history()[0]
    assert row["release_id"] == "release-1"
    assert row["snapshot_id"] == "snapshot-1"
    assert row["delivery_status"] == "delivered"
    assert row["observation_id_hash"] == "a" * 64
    assert row["item_id"] == "item-1"


def test_event_ledger_keeps_compound_identity_and_pending_reason(tmp_path):
    path = tmp_path / "ledger.json"
    event = {
        "event_type": "energy",
        "compound_item_id": "fj-item-2",
        "compound_event_cluster_key": "fj-cluster-2",
        "pending_reasons": ["market_sync_missing"],
    }
    ledger = EventLedger(path)
    row = ledger.record_decision(event, {"allowed": False, "status": "pending", "reasons": ["market_sync_missing"]})
    ledger.save()
    record = EventLedger(path).records[canonical_event_key(event)]
    assert row["allowed"] is False
    assert row["reason"] == "market_sync_missing"
    assert record["compound_item_id"] == "fj-item-2"
    assert record["last_decision"]["reasons"] == ["market_sync_missing"]


def test_distinct_compound_clusters_do_not_collapse():
    first = {"compound_event_cluster_key": "fj-cluster-1", "event_type": "energy"}
    second = {"compound_event_cluster_key": "fj-cluster-2", "event_type": "energy"}
    assert canonical_event_key(first) != canonical_event_key(second)


def test_save_merges_two_instances_loaded_before_either_save(tmp_path):
    path = tmp_path / "ledger.json"
    first = EventLedger(path)
    second = EventLedger(path)
    event_one = {
        "source_key": "fed",
        "title": "FOMC statement",
        "url": "https://fed.example/fomc",
        "released_at": "2026-08-01T10:00:00+00:00",
    }
    event_two = {
        "source_key": "energy",
        "title": "Oil supply disruption",
        "url": "https://energy.example/oil",
        "released_at": "2026-08-01T10:05:00+00:00",
    }
    first.observe(event_one, now=datetime(2026, 8, 1, 10, 0, tzinfo=UTC))
    second.observe(event_two, now=datetime(2026, 8, 1, 10, 5, tzinfo=UTC))
    first.save()
    second.save()
    reloaded = EventLedger(path)
    assert set(reloaded.records) == {canonical_event_key(event_one), canonical_event_key(event_two)}


def test_save_recovers_stale_lock(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = EventLedger(path, lock_timeout_seconds=0.2, lock_stale_after_seconds=1)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("stale", encoding="utf-8")
    import os
    import time
    old = time.time() - 10
    os.utime(lock, (old, old))
    ledger.observe({"source_key": "fed", "title": "FOMC"})
    ledger.save()
    assert path.exists()
    assert not lock.exists()




def test_unnotified_observation_does_not_suppress_its_first_theme_delivery(tmp_path):
    ledger = EventLedger(tmp_path / "ledger.json")
    event = {
        "notification_theme_key": "rates-market",
        "title": "Rate decision",
        "event_cluster_key": "rates-1",
        "risk_level": "R2",
        "source_url": "https://example.test/rates",
    }
    now = datetime(2026, 9, 26, 1, 0, tzinfo=UTC)
    ledger.observe(event, now=now)
    decision = ledger.theme_decision(event, now=now)
    assert decision["allowed"] is True
    assert decision["reason"] == "new_theme"


def test_same_region_quake_revised_place_is_one_theme(tmp_path):
    """M7.1 Shikotan then M7.1 Nemuro 31 minutes later is one event for
    the investor: suppress the repeat, allow a real upgrade."""
    ledger = EventLedger(tmp_path / "ledger.json")
    first_event = {
        "source_key": "usgs", "topic_key": "usgs", "hazard_type": "earthquake",
        "region_key": "japan-kuril", "magnitude": 7.1, "alert_level": "green",
        "tsunami": False, "title": "USGS M7.1 地震：75 km ENE of Shikotan, Russia",
        "brief_summary": "USGS M7.1地震·日本／千島近海；暫無台股直接影響，觀察海嘯警報與當地股市",
        "event_cluster_key": "quake-1", "risk_level": "R2",
        "source_url": "https://usgs.example/1",
    }
    first = datetime(2026, 12, 18, 13, 28, tzinfo=UTC)
    assert ledger.theme_decision(first_event, now=first)["allowed"] is True
    ledger.mark_theme_notified(first_event, now=first)
    revised = {
        **first_event,
        "title": "USGS M7.1 地震：180 km NE of Nemuro, Japan",
        "event_cluster_key": "quake-2", "source_url": "https://usgs.example/2",
    }
    decision = ledger.theme_decision(revised, now=first + timedelta(minutes=31))
    assert decision["allowed"] is False
    assert decision["notification_theme_key"] == "earthquake-japan-kuril"
    upgraded = {**revised, "magnitude": 7.7}
    assert ledger.theme_decision(upgraded, now=first + timedelta(minutes=40))["allowed"] is True
    tsunami = {**revised, "tsunami": True}
    assert ledger.theme_decision(tsunami, now=first + timedelta(minutes=41))["allowed"] is True


def test_complete_claim_without_prior_claim_records_recipients(tmp_path):
    # Manual explicit resend completes a claim that was never claimed
    # first; the completed claim must still carry its recipient set so
    # callers do not misclassify a full delivery as sent_partial.
    ledger = EventLedger(tmp_path / "ledger.json")
    completed = ledger.complete_notification_claim(
        "scheduled-anchor:taiwan:2026-12-19:post_close:manual:50426407818",
        delivered_recipient_hashes=("a", "b", "c", "d"),
        failed_recipient_hashes=(),
    )
    assert completed["status"] == "delivered"
    assert completed["recipient_hashes"] == ["a", "b", "c", "d"]
    assert completed["delivered_recipient_hashes"] == ["a", "b", "c", "d"]
