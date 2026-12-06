"""Offline exchange-local schedule and duplicate-protection regressions."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.event_ledger import EventLedger
from src.scheduled_brief import anchor_key, resolve_schedule_diagnostic, resolve_slot_context


@pytest.mark.parametrize(
    ("instant", "cron", "taipei_hour"),
    [
        ("2026-03-06T09:00:30-05:00", "0 14 * * 1-5", 22),
        ("2026-03-09T09:00:30-04:00", "0 13 * * 1-5", 21),
        ("2026-10-30T09:00:30-04:00", "0 13 * * 1-5", 21),
        ("2026-11-02T09:00:30-05:00", "0 14 * * 1-5", 22),
    ],
)
def test_us_primary_and_native_backup_share_anchor_and_receipt(tmp_path, instant, cron, taipei_hour):
    now = datetime.fromisoformat(instant)
    assert now.astimezone(ZoneInfo("Asia/Taipei")).hour == taipei_hour
    primary = resolve_slot_context(
        "us_premarket", now, trigger_kind="repository_dispatch", contract_version="4",
        time_zone="America/New_York", dispatch_unix=str(int(now.timestamp())),
        dispatch_trace_id="offline-primary",
    )
    backup = resolve_slot_context(
        "auto", now, trigger_kind="schedule", scheduled_cron=cron, run_created_at=now.isoformat(),
    )
    assert primary is not None and backup is not None
    assert primary["scheduled_for_at"] == backup["scheduled_for_at"]
    assert primary["slot_date"] == backup["slot_date"] == now.date().isoformat()
    assert primary["delivery_intent"] == backup["delivery_intent"] == "notify_candidate"

    recipients = ("synthetic-1", "synthetic-2", "synthetic-3", "synthetic-4")
    ledger = EventLedger(tmp_path / "ledger.json")
    key = anchor_key("us_premarket", primary["slot_date"])
    first = ledger.claim_scheduled_brief(key, decision_fingerprint="fixture", recipient_hashes=recipients)
    assert first["status"] == "claimed"
    concurrent = EventLedger(tmp_path / "ledger.json").claim_scheduled_brief(
        anchor_key("us_premarket", backup["slot_date"]),
        decision_fingerprint="fixture", recipient_hashes=recipients,
    )
    assert concurrent["status"] == "in_flight"
    ledger.complete_notification_claim(first["notification_key"], delivered_recipient_hashes=recipients)
    second = EventLedger(tmp_path / "ledger.json").claim_scheduled_brief(
        anchor_key("us_premarket", backup["slot_date"]),
        decision_fingerprint="fixture", recipient_hashes=recipients,
    )
    assert second["status"] == "already_delivered"
    assert not second.get("pending_recipient_hashes")


def test_winter_early_us_dispatch_is_rejected_and_holiday_is_not_due():
    early = datetime.fromisoformat("2026-12-04T08:00:42-05:00")
    holiday = datetime.fromisoformat("2026-11-26T09:00:00-05:00")
    def diagnose(now):
        return resolve_schedule_diagnostic(
            "us_premarket", now, trigger_kind="repository_dispatch", contract_version="4",
            time_zone="America/New_York", dispatch_unix=str(int(now.timestamp())),
            dispatch_trace_id="offline-fixture",
        )
    assert diagnose(early)["reason"] == "invalid_schedule_context:future_scheduled_for_at"
    assert diagnose(holiday)["reason"] == "market_closed"
    assert diagnose(early)["valid"] is False
    assert diagnose(holiday)["context"] is None


def test_us_external_backup_at_three_minutes_keeps_anchor_but_past_five_fails():
    anchor = datetime.fromisoformat("2026-12-04T09:00:00-05:00")
    def diagnose(delay):
        now = anchor + timedelta(seconds=delay)
        return resolve_schedule_diagnostic(
            "us_premarket", now, trigger_kind="repository_dispatch", contract_version="4",
            time_zone="America/New_York", dispatch_unix=str(int(now.timestamp())),
            dispatch_trace_id="offline-fixture",
        )
    allowed = diagnose(180)
    assert allowed["valid"] is True
    assert allowed["context"]["scheduled_for_at"] == anchor.isoformat()
    assert allowed["context"]["delivery_intent"] == "notify_candidate"
    rejected = diagnose(301)
    assert rejected["valid"] is False
    assert rejected["reason"] == "invalid_schedule_context:slot_mismatch"


def test_late_native_backup_keeps_original_us_anchor_without_notification():
    start = datetime.fromisoformat("2026-12-04T09:00:00-05:00")
    context = resolve_slot_context(
        "auto", start + timedelta(minutes=31), trigger_kind="schedule",
        scheduled_cron="0 14 * * 1-5", run_created_at=start.isoformat(),
    )
    assert context is not None
    assert context["slot_date"] == "2026-12-04"
    assert context["scheduled_for_at"] == start.isoformat()
    assert context["delivery_intent"] == "publish_only"


@pytest.mark.parametrize("day", ["2026-12-05", "2026-12-06"])
def test_weekend_primary_and_native_backup_share_morning_anchor(tmp_path, day):
    now = datetime.fromisoformat(f"{day}T06:00:30+08:00")
    primary = resolve_slot_context(
        "morning", now, trigger_kind="repository_dispatch", contract_version="4",
        time_zone="Asia/Taipei", dispatch_unix=str(int(now.timestamp())),
        dispatch_trace_id="offline-primary",
    )
    backup = resolve_slot_context(
        "auto", now, trigger_kind="schedule", scheduled_cron="0 22 * * *",
        run_created_at=now.isoformat(),
    )
    assert primary is not None and backup is not None
    assert primary["scheduled_for_at"] == backup["scheduled_for_at"] == f"{day}T06:00:00+08:00"
    assert primary["delivery_intent"] == backup["delivery_intent"] == "notify_candidate"
    recipients = ("synthetic-1", "synthetic-2", "synthetic-3", "synthetic-4")
    ledger = EventLedger(tmp_path / "ledger.json")
    key = anchor_key("morning", day)
    first = ledger.claim_scheduled_brief(key, decision_fingerprint="fixture", recipient_hashes=recipients)
    assert first["status"] == "claimed"
    concurrent = EventLedger(tmp_path / "ledger.json").claim_scheduled_brief(
        key, decision_fingerprint="fixture", recipient_hashes=recipients,
    )
    assert concurrent["status"] == "in_flight"
    ledger.complete_notification_claim(first["notification_key"], delivered_recipient_hashes=recipients)
    second = EventLedger(tmp_path / "ledger.json").claim_scheduled_brief(
        key, decision_fingerprint="fixture", recipient_hashes=recipients,
    )
    assert second["status"] == "already_delivered"
    assert not second.get("pending_recipient_hashes")


@pytest.mark.parametrize("anchor", ["taiwan:2026-12-06:morning", "us:2026-12-04:us_premarket"])
def test_scheduled_partial_receipt_retry_only_targets_missing_recipient(tmp_path, anchor):
    path = tmp_path / "ledger.json"
    recipients = ("synthetic-1", "synthetic-2", "synthetic-3", "synthetic-4")
    first = EventLedger(path)
    claim = first.claim_scheduled_brief(anchor, decision_fingerprint="fixture", recipient_hashes=recipients)
    first.complete_notification_claim(
        claim["notification_key"], delivered_recipient_hashes=recipients[:3],
        failed_recipient_hashes=recipients[3:],
    )
    retry = EventLedger(path).claim_scheduled_brief(
        anchor, decision_fingerprint="fixture", recipient_hashes=recipients,
    )
    assert retry["status"] == "claimed"
    assert retry["pending_recipient_hashes"] == ["synthetic-4"]


@pytest.mark.parametrize("anchor", ["taiwan:2026-12-06:morning", "us:2026-12-04:us_premarket"])
def test_scheduled_uncertain_receipt_blocks_automatic_retry(tmp_path, anchor):
    path = tmp_path / "ledger.json"
    recipients = ("synthetic-1", "synthetic-2", "synthetic-3", "synthetic-4")
    first = EventLedger(path)
    claim = first.claim_scheduled_brief(anchor, decision_fingerprint="fixture", recipient_hashes=recipients)
    first.complete_notification_claim(claim["notification_key"], uncertain=True)
    retry = EventLedger(path).claim_scheduled_brief(
        anchor, decision_fingerprint="fixture", recipient_hashes=recipients,
    )
    assert retry["status"] == "uncertain"
    assert not retry.get("pending_recipient_hashes")
