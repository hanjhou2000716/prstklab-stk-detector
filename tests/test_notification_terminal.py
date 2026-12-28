from __future__ import annotations

import json

from src.notification_terminal import (
    append_summary,
    evaluate_official_terminal,
    evaluate_scheduled_terminal,
    main,
)


def official(**updates: str) -> dict[str, str]:
    values = {
        "NOTIFICATION_REQUESTED": "true",
        "NOTIFICATION_EXPECTED": "true",
        "NOTIFICATION_STATUS": "candidate_ready",
        "SCAN_STATUS": "success",
        "SHOULD_SEND": "true",
        "PREPARED_RELEASE_STATUS": "prepared_release_current",
        "DEPLOYMENT_AVAILABLE": "true",
        "RELEASE_GATE_ALLOWED": "true",
        "SEND_OUTCOME": "success",
        "SEND_STATUS": "delivered",
        "DELIVERY_STATUS": "delivered",
        "DELIVERED_COUNT": "2",
        "FAILED_COUNT": "0",
        "RECEIPT_OUTCOME": "success",
        "SEND_SENT": "true",
        "LEDGER_OUTCOME": "success",
        "RECONCILED_DEPLOYMENT_AVAILABLE": "true",
        "RECONCILED_RELEASE_GATE_OUTCOME": "success",
        "DURABLE_RECEIPT_VERIFIED": "true",
    }
    values.update(updates)
    return values


def scheduled(**updates: str) -> dict[str, str]:
    values = {
        "NOTIFICATION_REQUESTED": "true",
        "NOTIFICATION_EXPECTED": "true",
        "DELIVERY_OBLIGATION": "report_required",
        "PREPARE_OUTCOME": "success",
        "PREPARE_READY": "true",
        "PREPARED_CURRENT": "true",
        "PAGES_DEPLOYMENT_AVAILABLE": "true",
        "GATE_ALLOWED": "true",
        "SEND_OUTCOME": "success",
        "SEND_STATUS": "ready",
        "DELIVERY_STATUS": "delivered",
        "DELIVERED_COUNT": "2",
        "FAILED_COUNT": "0",
        "LEDGER_PERSIST_OUTCOME": "success",
        "RECONCILED_DEPLOYMENT_VERIFIED": "true",
        "RECONCILED_GATE_ALLOWED": "true",
        "RECEIPT_ENDPOINT_CONFIGURED": "true",
        "RECEIPT_CALLBACK_OUTCOME": "success",
        "DURABLE_RECEIPT_VERIFIED": "true",
    }
    values.update(updates)
    return values


def test_official_theme_suppression_has_a_reason_and_is_not_a_delivery() -> None:
    result = evaluate_official_terminal(official(
        SEND_STATUS="policy_suppressed",
        SEND_NOTIFICATION_EXPECTED="false",
        SEND_REASON="theme:same_theme_unchanged",
        NOTIFICATION_REASON="theme:same_theme_unchanged",
        SEND_OUTCOME="success",
        DELIVERY_STATUS="",
        DELIVERED_COUNT="0",
    ))

    assert result["status"] == "policy_suppressed"
    assert result["reason"] == "theme:same_theme_unchanged"
    assert result["expected"] is False
    assert result["failure"] is False


def test_official_preflight_policy_suppression_without_sender_is_not_a_failure() -> None:
    result = evaluate_official_terminal(official(
        SHOULD_SEND="false",
        NOTIFICATION_EXPECTED="false",
        NOTIFICATION_STATUS="policy_suppressed",
        NOTIFICATION_REASON="theme:same_theme_unchanged",
        SEND_NOTIFICATION_EXPECTED="true",
        SEND_STATUS="",
        SEND_OUTCOME="skipped",
    ))

    assert result["status"] == "policy_suppressed"
    assert result["reason"] == "theme:same_theme_unchanged"
    assert result["expected"] is False
    assert result["failure"] is False




def test_official_known_daily_budget_suppression_is_not_missing_delivery() -> None:
    result = evaluate_official_terminal(official(
        SHOULD_SEND="false",
        NOTIFICATION_EXPECTED="false",
        NOTIFICATION_STATUS="policy_suppressed",
        NOTIFICATION_REASON="event_policy:event_daily_budget_exhausted",
        SEND_STATUS="policy_suppressed",
        SEND_NOTIFICATION_EXPECTED="false",
        SEND_REASON="event_policy:event_daily_budget_exhausted",
        SEND_OUTCOME="success",
    ))
    assert result["status"] == "policy_suppressed"
    assert result["expected"] is False
    assert result["failure"] is False


def test_official_unknown_budget_suppression_fails_closed() -> None:
    result = evaluate_official_terminal(official(
        SHOULD_SEND="false",
        NOTIFICATION_EXPECTED="false",
        NOTIFICATION_STATUS="policy_suppressed",
        NOTIFICATION_REASON="alert_budget:unrecognized_reason",
        SEND_STATUS="policy_suppressed",
        SEND_NOTIFICATION_EXPECTED="false",
        SEND_REASON="alert_budget:unrecognized_reason",
        SEND_OUTCOME="success",
    ))
    assert result["status"] == "blocked"
    assert result["failure"] is True


def test_official_idempotency_cache_is_not_a_receipt() -> None:
    result = evaluate_official_terminal(official(IDEMPOTENCY_CACHE_HIT="true"))

    assert result["failure"] is True
    assert result["status"] == "failed"
    assert result["reason"] == "idempotency_cache_without_durable_recipient_receipt"
    assert result["no_resend"] is True


def test_official_durable_receipt_suppresses_duplicate_delivery() -> None:
    result = evaluate_official_terminal(official(
        SHOULD_SEND="false",
        NOTIFICATION_EXPECTED="false",
        NOTIFICATION_STATUS="already_delivered",
        NOTIFICATION_REASON="already_delivered",
        SEND_STATUS="",
        SEND_OUTCOME="skipped",
        IDEMPOTENCY_CACHE_HIT="true",
        DURABLE_RECEIPT_VERIFIED="true",
    ))

    assert result["status"] == "already_delivered"
    assert result["failure"] is False



def test_official_already_delivered_without_receipt_proof_fails_closed() -> None:
    result = evaluate_official_terminal(official(
        SHOULD_SEND="false",
        NOTIFICATION_EXPECTED="false",
        NOTIFICATION_STATUS="already_delivered",
        NOTIFICATION_REASON="already_delivered",
        SEND_STATUS="",
        SEND_OUTCOME="skipped",
        IDEMPOTENCY_CACHE_HIT="true",
        DURABLE_RECEIPT_VERIFIED="false",
    ))

    assert result["status"] == "failed"
    assert result["reason"] == "already_delivered_without_durable_recipient_receipt"
    assert result["expected"] is True
    assert result["failure"] is True
    assert result["no_resend"] is True


def test_official_delivery_requires_every_persistent_stage() -> None:
    complete = evaluate_official_terminal(official())
    missing_receipt = evaluate_official_terminal(official(RECEIPT_OUTCOME="failure"))
    incomplete_reconciliation = evaluate_official_terminal(
        official(RECONCILED_RELEASE_GATE_OUTCOME="skipped")
    )

    assert complete["status"] == "delivered"
    assert complete["failure"] is False
    assert missing_receipt["failure"] is True
    assert missing_receipt["no_resend"] is True
    # Pages reconciliation is publication diagnostics, not a TG gate.
    assert incomplete_reconciliation["status"] == "delivered"
    assert incomplete_reconciliation["failure"] is False
    assert incomplete_reconciliation["no_resend"] is True


def test_official_queue_failure_preserves_root_cause_before_scan_failure_fallback() -> None:
    result = evaluate_official_terminal(official(
        QUEUE_STATUS="failed",
        WRITER_QUEUE_OUTCOME="success",
        WRITER_QUEUE_ERROR_CODE="writer_queue_timeout",
        WRITER_QUEUE_BLOCKER_RUN_IDS="1234",
        SCAN_STATUS="not_run",
        SEND_OUTCOME="skipped",
        SEND_SENT="false",
        DELIVERED_COUNT="0",
    ))

    assert result["status"] == "failed"
    assert result["reason"] == "writer_queue_timeout"
    assert result["expected"] is True
    assert result["no_resend"] is False
    assert result["writer_queue_blocker_run_ids"] == "1234"


def test_official_send_requires_a_reread_durable_claim() -> None:
    result = evaluate_official_terminal(official(DURABLE_RECEIPT_VERIFIED="false"))

    assert result["status"] == "delivered_reconciliation_incomplete"
    assert result["reason"] == "durable_recipient_receipt_unverified_do_not_resend"
    assert result["no_resend"] is True


def test_official_failed_scan_cannot_be_reported_as_no_event() -> None:
    result = evaluate_official_terminal(official(
        SCAN_STATUS="failure",
        SHOULD_SEND="false",
        NOTIFICATION_EXPECTED="false",
        NOTIFICATION_STATUS="not_attempted",
    ))

    assert result["status"] == "failed"
    assert result["failure"] is True
    assert result["reason"] == "official_preflight_failure"


def test_official_incomplete_candidate_remains_blocked() -> None:
    result = evaluate_official_terminal(official(
        HARD_FAILURE="true",
        HARD_FAILURE_REASON="content_incomplete_quarantined",
        NOTIFICATION_STATUS="content_incomplete",
    ))

    assert result["status"] == "blocked"
    assert result["failure"] is True
    assert result["reason"] == "content_incomplete_quarantined"


def test_isolated_unknown_claim_is_degraded_without_blind_resend_or_batch_failure() -> None:
    result = evaluate_official_terminal(official(
        SHOULD_SEND="false",
        NOTIFICATION_EXPECTED="true",
        NOTIFICATION_STATUS="blocked",
        NOTIFICATION_REASON="notification_claim_uncertain",
        SEND_STATUS="blocked",
        SEND_OUTCOME="skipped",
    ))
    assert result["status"] == "degraded_candidate_isolated"
    assert result["failure"] is False
    assert result["no_resend"] is True


def test_other_events_can_deliver_while_one_candidate_is_incident_isolated() -> None:
    result = evaluate_official_terminal(official(
        CANDIDATE_INCIDENT_COUNT="1",
        CANDIDATE_INCIDENT_REASON="notification_claim_uncertain",
    ))
    assert result["status"] == "degraded_event_batch"
    assert result["failure"] is False
    assert result["no_resend"] is True
    assert result["durable_receipt_verified"] is True


def test_isolated_sender_error_uses_degraded_status_but_preserves_no_resend() -> None:
    result = evaluate_official_terminal(official(
        BATCH_FAILED_EVENT_COUNT="1",
        SEND_STATUS="failed",
        DELIVERY_STATUS="failed",
        SEND_SENT="true",
    ))
    assert result["status"] == "degraded_event_batch"
    assert result["failure"] is False
    assert result["no_resend"] is True


def test_scheduled_publish_only_slots_do_not_become_delivery_failures() -> None:
    for obligation in ("expected_skip", "late_publish_only"):
        result = evaluate_scheduled_terminal(scheduled(
            DELIVERY_OBLIGATION=obligation,
            NOTIFICATION_EXPECTED="false",
            SEND_OUTCOME="skipped",
            PAGES_DEPLOYMENT_AVAILABLE="false",
        ))
        assert result["failure"] is False
        assert result["expected"] is False
        assert result["status"] == "policy_not_required_publication_unverified"


def test_scheduled_unverified_calendar_fails_closed() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_OBLIGATION="blocked",
        OBLIGATION_REASON="market_calendar_unavailable",
    ))

    assert result["failure"] is True
    assert result["reason"] == "market_calendar_unavailable"


def test_scheduled_delivery_requires_receipt_and_public_reconciliation() -> None:
    delivered = evaluate_scheduled_terminal(scheduled())
    callback_missing = evaluate_scheduled_terminal(scheduled(RECEIPT_CALLBACK_OUTCOME="failure"))
    receipt_endpoint_optional = evaluate_scheduled_terminal(scheduled(
        RECEIPT_ENDPOINT_CONFIGURED="false",
        RECEIPT_CALLBACK_OUTCOME="skipped",
    ))
    partial = evaluate_scheduled_terminal(scheduled(FAILED_COUNT="1"))

    assert delivered["status"] == "delivered"
    assert delivered["failure"] is False
    # Callback outage after verified durable receipt is pending
    # bookkeeping, not a delivery failure.
    assert callback_missing["status"] == "delivered"
    assert callback_missing["failure"] is False
    assert callback_missing["reason"] == "recipient_receipt_verified_callback_pending"
    assert callback_missing["no_resend"] is True
    assert receipt_endpoint_optional["failure"] is False
    assert partial["failure"] is True
    assert partial["no_resend"] is True




def test_second_scheduled_trigger_cannot_resend_after_public_reconciliation_failure(monkeypatch):
    from src.schedule_contract import scheduled_anchor_key
    from src.telegram_client import send_text_briefs_audited
    from src.telegram_delivery_guard import GuardReservation

    stored = {}
    calls = []

    def reserve(**kwargs):
        key = (kwargs["notification_key"], kwargs["chat_id"])
        if key in stored:
            return GuardReservation(False, "delivered", message_id=stored[key])
        return GuardReservation(True, "sending", attempt_id="attempt")

    def record(**kwargs):
        assert kwargs["status"] == "delivered"
        stored[(kwargs["notification_key"], kwargs["chat_id"])] = kwargs["message_id"]
        return "delivered"

    class Response:
        status_code = 200
        ok = True

        def json(self):
            return {"ok": True, "result": {"message_id": len(calls)}}

    monkeypatch.setattr("src.telegram_delivery_guard.reserve_and_start", reserve)
    monkeypatch.setattr("src.telegram_delivery_guard.record_result", record)
    monkeypatch.setattr("src.telegram_client.requests.post", lambda *_args, **_kwargs: calls.append(1) or Response())

    def trigger(release_id):
        return send_text_briefs_audited(
            token="fake", chat_ids=("1", "2", "3", "4"), text="Market brief",
            dashboard_url="https://example.test", alert_id="alert",
            release_id=release_id, snapshot_id="snapshot", message_kind="scheduled_brief",
            notification_key=scheduled_anchor_key("morning", "2026-11-29"),
        )

    first = trigger("original")
    assert len(stored) == len(first) == len(calls) == 4
    terminal = evaluate_scheduled_terminal(scheduled(
        DELIVERED_COUNT="4", RECONCILED_DEPLOYMENT_VERIFIED="false", RECONCILED_GATE_ALLOWED="false",
    ))
    assert terminal["status"] == "delivered" and terminal["no_resend"]
    assert terminal["failure"] is False
    persisted = stored.copy()
    calls.clear()
    second = trigger("second")
    assert not calls
    assert stored == persisted
    assert [receipt.message_id for receipt in second] == [receipt.message_id for receipt in first]


def test_scheduled_local_snapshot_delivery_is_accepted_only_with_durable_receipts() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_MODE="local_prepared_snapshot_no_pages",
        PUBLIC_RELEASE_VERIFIED="false",
        PAGES_DEPLOYMENT_AVAILABLE="false",
        GATE_ALLOWED="false",
        SEND_SENT="true",
        DELIVERY_STATUS="delivered",
        DELIVERED_COUNT="2",
        FAILED_COUNT="0",
        DURABLE_RECEIPT_VERIFIED="true",
        LEDGER_PERSIST_OUTCOME="skipped",
        RECONCILED_DEPLOYMENT_VERIFIED="false",
        RECONCILED_GATE_ALLOWED="false",
        RECEIPT_CALLBACK_OUTCOME="success",
    ))

    assert result["status"] == "delivered_local_snapshot_pages_pending"
    assert result["expected"] is True
    assert result["failure"] is False
    assert result["no_resend"] is True
    assert result["delivery_mode"] == "local_prepared_snapshot_no_pages"
    assert result["public_release_verified"] is False


def test_scheduled_local_snapshot_uncertainty_is_never_blindly_retried() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_MODE="local_prepared_snapshot_no_pages",
        PUBLIC_RELEASE_VERIFIED="false",
        PAGES_DEPLOYMENT_AVAILABLE="false",
        GATE_ALLOWED="false",
        SEND_SENT="false",
        DELIVERY_STATUS="delivery_unknown",
        DELIVERED_COUNT="0",
        FAILED_COUNT="1",
        UNKNOWN_COUNT="1",
        DURABLE_RECEIPT_VERIFIED="false",
        LEDGER_PERSIST_OUTCOME="skipped",
    ))

    assert result["status"] == "delivered_reconciliation_incomplete"
    assert result["failure"] is True
    assert result["no_resend"] is True
    assert result["unknown_count"] == 1


def test_scheduled_local_snapshot_callback_failure_is_pending_not_failure() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_MODE="local_prepared_snapshot_no_pages",
        PUBLIC_RELEASE_VERIFIED="false",
        PAGES_DEPLOYMENT_AVAILABLE="false",
        GATE_ALLOWED="false",
        SEND_SENT="true",
        DELIVERY_STATUS="delivered",
        DELIVERED_COUNT="2",
        FAILED_COUNT="0",
        DURABLE_RECEIPT_VERIFIED="true",
        RECEIPT_ENDPOINT_CONFIGURED="true",
        RECEIPT_CALLBACK_OUTCOME="failure",
    ))

    assert result["status"] == "delivered_local_snapshot_pages_pending"
    assert result["failure"] is False
    assert result["reason"].endswith("pages_and_callback_pending")
    assert result["no_resend"] is True

def test_scheduled_verified_original_release_keeps_delivery_success_while_sync_is_pending() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        RECONCILED_GATE_PUBLIC_SYNC_PENDING="true",
        RECONCILED_GATE_VERIFIED_ORIGINAL_RELEASE_ID="release-original",
    ))

    assert result["status"] == "delivered"
    assert result["expected"] is True
    assert result["failure"] is False
    assert result["no_resend"] is True


def test_holiday_notice_obligation_is_a_required_deliverable() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_OBLIGATION="holiday_notice_required",
    ))

    assert result["status"] == "delivered"
    assert result["expected"] is True
    assert result["failure"] is False


def test_holiday_notice_partial_delivery_remains_failed_without_resend() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_OBLIGATION="holiday_notice_required",
        FAILED_COUNT="1",
    ))

    assert result["status"] == "failed"
    assert result["failure"] is True
    assert result["no_resend"] is True


def test_scheduled_preparation_and_expectation_mismatch_is_not_green() -> None:
    # No delivery evidence: the scheduled() defaults are a delivered run,
    # which now classifies delivered even without a canonical obligation
    # (see test_missing_obligation_does_not_override_delivery_evidence).
    missing_obligation = evaluate_scheduled_terminal(scheduled(
        DELIVERY_OBLIGATION="undetermined",
        PREPARE_OUTCOME="success",
        SEND_OUTCOME="skipped",
        DELIVERY_STATUS="",
        DELIVERED_COUNT="0",
        SEND_SENT="false",
    ))
    missing_expectation = evaluate_scheduled_terminal(scheduled(
        NOTIFICATION_EXPECTED="false",
    ))

    assert missing_obligation["status"] == "failed"
    assert missing_obligation["reason"] == (
        "prepared_run_missing_canonical_delivery_obligation"
    )
    assert missing_obligation["failure"] is True
    assert missing_obligation["expected"] is True
    assert missing_obligation["no_resend"] is False
    assert missing_expectation["failure"] is True


def test_missing_obligation_does_not_override_delivery_evidence() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_OBLIGATION="undetermined",
        PREPARE_OUTCOME="success",
        WINDOW_DELIVERY_INTENT="notify_candidate",
        SEND_OUTCOME="success",
        DELIVERY_STATUS="delivered",
        DELIVERED_COUNT="1",
        FAILED_COUNT="0",
    ))

    assert result["status"] == "delivered"
    assert result["failure"] is False
    assert result["no_resend"] is True


def test_scheduled_prepare_race_keeps_the_actionable_failure_reason() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_OBLIGATION="undetermined",
        PREPARE_OUTCOME="failure",
        PREPARE_READY="false",
        PREPARE_FAILURE_REASON="base_changed_twice_during_prepare",
        WINDOW_DELIVERY_INTENT="notify_candidate",
    ))

    assert result["status"] == "failed"
    assert result["reason"] == "base_changed_twice_during_prepare"
    assert result["expected"] is True
    assert result["failure"] is True


def test_scheduled_release_manifest_failure_is_not_misreported_as_pages_failure() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        RELEASE_MANIFEST_OUTCOME="failure",
        PREPARE_OUTCOME="success",
        PAGES_DEPLOYMENT_AVAILABLE="false",
        GATE_ALLOWED="false",
    ))

    assert result["status"] == "failed"
    assert result["reason"] == "release_manifest_failed_before_pages_deployment"
    assert result["stages"]["release_manifest"] == "failure"
    assert result["stages"]["deployment"] == "not_run"
    assert result["stages"]["public_gate"] == "not_run"


def test_scheduled_queue_timeout_keeps_root_cause_and_unrun_stages() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_OBLIGATION="undetermined",
        WINDOW_DELIVERY_INTENT="notify_candidate",
        WRITER_QUEUE_STATUS="failed",
        WRITER_QUEUE_OUTCOME="success",
        WRITER_QUEUE_ERROR_CODE="writer_queue_timeout",
        WRITER_QUEUE_BLOCKER_RUN_IDS="37349718666",
        WRITER_QUEUE_ERROR_CANDIDATE_RUN_ID="37518565189",
        WRITER_QUEUE_ERROR_CANDIDATE_ATTEMPT="1",
        WRITER_QUEUE_ERROR_CANDIDATE_JOB_ID="112457723411",
        WRITER_QUEUE_ERROR_CANDIDATE_STATUS="waiting",
        WRITER_QUEUE_ERROR_CANDIDATE_JOB_STATUS="waiting",
        WRITER_QUEUE_ERROR_CANDIDATE_RUNNER_ASSIGNED="false",
        WRITER_QUEUE_ERROR_CANDIDATE_OBSERVED_STEPS="0",
        PREPARE_OUTCOME="skipped",
        SEND_OUTCOME="skipped",
        SEND_STATUS="not_attempted",
        DELIVERED_COUNT="0",
    ))

    assert result["status"] == "failed"
    assert result["reason"] == "writer_queue_timeout"
    assert result["expected"] is True
    assert result["no_resend"] is False
    assert result["writer_queue_blocker_run_ids"] == "37349718666"
    assert result["writer_queue_error_candidate_run_id"] == "37518565189"
    assert result["writer_queue_error_candidate_job_id"] == "112457723411"
    assert result["writer_queue_error_candidate_status"] == "waiting"
    assert result["writer_queue_error_candidate_runner_assigned"] == "false"
    for stage in ("prepare", "deployment", "public_gate", "sender", "receipt", "ledger"):
        assert result["stages"][stage] == "not_run"


def test_scheduled_queue_failure_cannot_be_hidden_by_non_delivery_policy() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_OBLIGATION="late_publish_only",
        NOTIFICATION_EXPECTED="false",
        WRITER_QUEUE_STATUS="failed",
        WRITER_QUEUE_OUTCOME="failure",
        WRITER_QUEUE_ERROR_CODE="writer_queue_timeout",
        WRITER_QUEUE_BLOCKER_RUN_IDS="37349718666",
        PREPARE_OUTCOME="skipped",
        SEND_OUTCOME="skipped",
        SEND_SENT="false",
        DELIVERED_COUNT="0",
    ))

    assert result["status"] == "failed"
    assert result["failure"] is True
    assert result["expected"] is False
    assert result["reason"] == "writer_queue_timeout"
    assert result["writer_queue_blocker_run_ids"] == "37349718666"
    assert result["stages"]["writer_queue"] == "failed"
    for stage in ("prepare", "deployment", "public_gate", "sender", "receipt", "ledger"):
        assert result["stages"][stage] == "not_run"


def test_expired_schedule_is_explicit_noop_with_original_slot_context() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        SCHEDULE_EXPIRY_STATUS="true",
        SCHEDULE_EXPIRY_REASON="expired_scheduled_occurrence",
        SCHEDULE_EXPIRY_SLOT_DATE="2026-10-06",
        SCHEDULE_EXPIRY_ANCHOR="2026-10-06T06:00:00+08:00",
        SCHEDULE_EXPIRY_DEADLINE="2026-10-06T06:30:00+08:00",
        SCHEDULE_EXPIRY_DETECTED_AT="2026-10-06T10:00:00+08:00",
        DELIVERY_OBLIGATION="report_required",
        NOTIFICATION_EXPECTED="true",
        WRITER_QUEUE_STATUS="not_run",
        PREPARE_OUTCOME="not_run",
    ))

    assert result["status"] == "expired_not_attempted"
    assert result["failure"] is False
    assert result["expected"] is False
    assert result["schedule_expiry"]["slot_date"] == "2026-10-06"
    assert result["schedule_expiry"]["anchor"] == "2026-10-06T06:00:00+08:00"
    assert result["schedule_expiry"]["deadline"] == "2026-10-06T06:30:00+08:00"
    assert all(stage == "not_run" for stage in result["stages"].values())


def test_expiry_marker_does_not_mask_a_real_queue_failure() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        SCHEDULE_EXPIRY_STATUS="true",
        SCHEDULE_EXPIRY_REASON="expired_scheduled_occurrence",
        WRITER_QUEUE_STATUS="failed",
        WRITER_QUEUE_OUTCOME="failure",
        WRITER_QUEUE_ERROR_CODE="writer_queue_timeout",
        WRITER_QUEUE_BLOCKER_RUN_IDS="42",
        PREPARE_OUTCOME="skipped",
    ))

    assert result["status"] == "failed"
    assert result["failure"] is True
    assert result["reason"] == "writer_queue_timeout"
    assert result["stages"]["writer_queue"] == "failed"


def test_scheduled_already_sent_without_persisted_receipt_is_no_resend() -> None:
    result = evaluate_scheduled_terminal(scheduled(DURABLE_RECEIPT_VERIFIED="false"))

    assert result["status"] == "delivered_reconciliation_incomplete"
    assert result["reason"] == "durable_recipient_receipt_unverified_do_not_resend"
    assert result["no_resend"] is True


def test_scheduled_handoff_reports_child_completion_without_resending() -> None:
    result = evaluate_scheduled_terminal(scheduled(HANDOFF_STATUS="delivered", HANDOFF_RUN_ID="42"))

    assert result["status"] == "completed_by_handoff"
    assert result["failure"] is False


def test_summary_renders_the_classifier_result_as_the_final_state(tmp_path) -> None:
    result = evaluate_scheduled_terminal(scheduled(DELIVERY_OBLIGATION="late_publish_only"))
    destination = tmp_path / "summary.md"

    append_summary(str(destination), result)

    summary = destination.read_text(encoding="utf-8")
    assert "notification_status: policy_not_required" in summary
    assert "notification_expected: false" in summary
    assert "recipient_receipt" not in summary


def test_summary_identifies_release_failure_before_pages_and_public_gate(tmp_path) -> None:
    result = evaluate_scheduled_terminal(scheduled(RELEASE_MANIFEST_OUTCOME="failure"))
    destination = tmp_path / "summary.md"

    append_summary(str(destination), result)

    summary = destination.read_text(encoding="utf-8")
    assert "release_manifest / deployment / public_gate: failure / not_run / not_run" in summary


def test_queue_timeout_summary_names_blocker_and_unrun_delivery_stages(tmp_path) -> None:
    result = evaluate_scheduled_terminal(scheduled(
        DELIVERY_OBLIGATION="undetermined",
        WINDOW_DELIVERY_INTENT="notify_candidate",
        WRITER_QUEUE_STATUS="failed",
        WRITER_QUEUE_OUTCOME="failure",
        WRITER_QUEUE_ERROR_CODE="writer_queue_timeout",
        WRITER_QUEUE_BLOCKER_RUN_IDS="37349718666",
        WRITER_QUEUE_ERROR_CANDIDATE_RUN_ID="37518565189",
        WRITER_QUEUE_ERROR_CANDIDATE_ATTEMPT="1",
        WRITER_QUEUE_ERROR_CANDIDATE_JOB_ID="112457723411",
        WRITER_QUEUE_ERROR_CANDIDATE_STATUS="waiting",
        WRITER_QUEUE_ERROR_CANDIDATE_JOB_STATUS="waiting",
        WRITER_QUEUE_ERROR_CANDIDATE_RUNNER_ASSIGNED="false",
        WRITER_QUEUE_ERROR_CANDIDATE_OBSERVED_STEPS="0",
        PREPARE_OUTCOME="skipped",
        SEND_OUTCOME="skipped",
        SEND_SENT="false",
        DELIVERED_COUNT="0",
    ))
    destination = tmp_path / "summary.md"

    append_summary(str(destination), result)

    summary = destination.read_text(encoding="utf-8")
    assert "writer_queue: failed (schema=unknown; workflow=unknown; sha=unknown; contract=unknown; entered=unknown; error=writer_queue_timeout; blockers=37349718666" in summary
    assert "unclassified_candidate=37518565189/1/112457723411" in summary
    assert "not_run / not_run / not_run / not_run / not_run / not_run" in summary


def test_terminal_cli_persists_attempt_bound_json_artifact(tmp_path, monkeypatch) -> None:
    destination = tmp_path / "scheduled-terminal.json"
    monkeypatch.setenv("NOTIFICATION_REQUESTED", "false")
    monkeypatch.setenv("NOTIFICATION_EXPECTED", "false")
    monkeypatch.setenv("SCHEDULED_SLOT", "morning")
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setenv("SCHEDULED_TERMINAL_PATH", str(destination))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr("sys.argv", ["notification_terminal", "--workflow", "scheduled"])

    assert main() == 0
    result = json.loads(destination.read_text(encoding="utf-8"))
    assert result["schema_version"] == "notification-terminal-v2"
    assert result["run_id"] == "12345"
    assert result["run_attempt"] == 2
    assert result["workflow_sha"] == "a" * 40


def test_terminal_includes_only_run_bound_release_and_gate_evidence(tmp_path) -> None:
    build_path = tmp_path / "build.json"
    pre_path = tmp_path / "pre.json"
    post_path = tmp_path / "post.json"
    identity = {"run_id": "42", "attempt": 2, "workflow_sha": "b" * 40}
    build_path.write_text(json.dumps({
        **identity, "schema_version": "release-build-result-v1", "status": "ready",
        "candidate_release_id": "release-x", "base_sha": "c" * 40,
        "failure_stage": "complete", "first_failure_reason": "",
        "auxiliary_items": {"quarantined_count": 1},
    }), encoding="utf-8")
    pre_path.write_text(json.dumps({
        **identity, "schema_version": "release-gate-result-v1", "phase": "pre_delivery",
        "status": "allowed", "allowed": True, "expected_release_id": "release-x",
        "actual_release_id": "release-x", "expected_snapshot_id": "market-x",
        "actual_snapshot_id": "market-x", "attempts": [{"attempt": 1}],
    }), encoding="utf-8")
    post_path.write_text(json.dumps({
        **identity, "schema_version": "release-gate-result-v1", "phase": "post_delivery",
        "status": "blocked", "allowed": False, "expected_release_id": "release-y",
        "actual_release_id": "release-x", "attempts": [{"attempt": 1}, {"attempt": 2}],
    }), encoding="utf-8")
    values = scheduled(
        GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="2", GITHUB_SHA="b" * 40,
        RELEASE_BUILD_RESULT_PATH=str(build_path), RELEASE_MANIFEST_OUTCOME="success",
        PRE_DELIVERY_GATE_RESULT_PATH=str(pre_path), RELEASE_GATE_OUTCOME="success",
        POST_DELIVERY_GATE_RESULT_PATH=str(post_path), RECONCILED_GATE_OUTCOME="failure",
    )

    result = evaluate_scheduled_terminal(values)

    assert result["release_evidence"]["build"]["evidence_status"] == "verified"
    assert result["release_evidence"]["build"]["quarantined_count"] == 1
    assert result["release_evidence"]["pre_delivery_gate"]["allowed"] is True
    assert result["release_evidence"]["post_delivery_gate"]["allowed"] is False
    values["GITHUB_RUN_ATTEMPT"] = "1"
    mismatch = evaluate_scheduled_terminal(values)
    assert mismatch["release_evidence"]["post_delivery_gate"]["evidence_status"] == "identity_mismatch"


def test_expired_summary_includes_the_original_anchor_and_deadline(tmp_path) -> None:
    result = evaluate_scheduled_terminal(scheduled(
        SCHEDULE_EXPIRY_STATUS="true",
        SCHEDULE_EXPIRY_REASON="expired_scheduled_occurrence",
        SCHEDULE_EXPIRY_SLOT_DATE="2026-10-06",
        SCHEDULE_EXPIRY_ANCHOR="2026-10-06T06:00:00+08:00",
        SCHEDULE_EXPIRY_DEADLINE="2026-10-06T06:30:00+08:00",
    ))
    destination = tmp_path / "summary.md"

    append_summary(str(destination), result)

    summary = destination.read_text(encoding="utf-8")
    assert "schedule_expiry: expired_scheduled_occurrence" in summary
    assert "anchor=2026-10-06T06:00:00+08:00" in summary
    assert "deadline=2026-10-06T06:30:00+08:00" in summary


def test_scheduled_pages_outage_never_blocks_or_masks_delivery() -> None:
    delivered = evaluate_scheduled_terminal(scheduled(
        PAGES_DEPLOYMENT_AVAILABLE="false",
        PAGES_DEPLOYMENT_ERROR_CODE="unavailable",
        GATE_ALLOWED="false",
        RECONCILED_DEPLOYMENT_VERIFIED="false",
        RECONCILED_GATE_ALLOWED="false",
    ))
    assert delivered["status"] == "delivered"
    assert delivered["failure"] is False

    not_delivered = evaluate_scheduled_terminal(scheduled(
        PAGES_DEPLOYMENT_AVAILABLE="false",
        PAGES_DEPLOYMENT_ERROR_CODE="unavailable",
        GATE_ALLOWED="false",
        SEND_OUTCOME="skipped",
        SEND_STATUS="",
        SEND_REASON="sender_not_run",
        DELIVERY_STATUS="",
        DELIVERED_COUNT="0",
    ))
    assert not_delivered["failure"] is True
    assert "pages_deployment" not in not_delivered["reason"]
    assert "sender_not_run" in not_delivered["reason"]


def test_official_pages_outage_never_blocks_delivery() -> None:
    result = evaluate_official_terminal(official(
        DEPLOYMENT_AVAILABLE="false",
        DEPLOYMENT_ERROR_CODE="unavailable",
        RELEASE_GATE_ALLOWED="false",
        RECONCILED_DEPLOYMENT_AVAILABLE="false",
        RECONCILED_RELEASE_GATE_OUTCOME="skipped",
    ))
    assert result["status"] == "delivered"
    assert result["failure"] is False


def test_scheduled_sent_partial_label_with_full_counts_is_delivered() -> None:
    # post_close manual resend run 50426407818: TG delivered 4 / failed 0
    # but the sender label was delivered/sent_partial, not ready/sent.
    result = evaluate_scheduled_terminal(scheduled(
        SEND_STATUS="delivered",
        SEND_REASON="sent_partial",
        DELIVERED_COUNT="4",
        FAILED_COUNT="0",
    ))
    assert result["status"] == "delivered"
    assert result["failure"] is False


def test_scheduled_sent_partial_label_with_failures_is_warning_only() -> None:
    # 2026-12-28 us_premarket run 52297798433: sender succeeded with a
    # genuine partial delivery (some recipients delivered, some not).
    # The terminal step turned the whole run red, the delivered report
    # looked unsent, and a whole-report manual resend duplicated it for
    # recipients who had received it. Partial is now warning-only
    # evidence: no_resend blocks whole-report resends while the claim
    # ledger keeps failed recipients pending for a targeted resend.
    result = evaluate_scheduled_terminal(scheduled(
        SEND_STATUS="delivered",
        SEND_REASON="sent_partial",
        DELIVERY_STATUS="partial",
        DELIVERED_COUNT="3",
        FAILED_COUNT="1",
    ))
    assert result["status"] == "delivered_partial"
    assert result["failure"] is False
    assert result["no_resend"] is True
    assert result["delivered_count"] == 3
    assert result["failed_count"] == 1
    assert "partial_delivery:3_delivered:1_failed" in result["reason"]
    assert "targeted_resend_only" in result["reason"]


def test_scheduled_partial_incident_shape_is_warning_only() -> None:
    # Exact sender labels from run 52297798433:
    # required_report_not_delivered:partial:sent_partial.
    result = evaluate_scheduled_terminal(scheduled(
        SEND_STATUS="partial",
        SEND_REASON="sent_partial",
        DELIVERY_STATUS="partial",
        DELIVERED_COUNT="3",
        FAILED_COUNT="1",
        UNKNOWN_COUNT="1",
    ))
    assert result["status"] == "delivered_partial"
    assert result["failure"] is False
    assert result["no_resend"] is True
    assert "1_unknown" in result["reason"]


def test_scheduled_zero_delivery_still_fails() -> None:
    result = evaluate_scheduled_terminal(scheduled(
        SEND_STATUS="failed",
        SEND_REASON="all_recipients_failed",
        DELIVERY_STATUS="failed",
        DELIVERED_COUNT="0",
        FAILED_COUNT="4",
    ))
    assert result["status"] == "failed"
    assert result["failure"] is True


def test_terminal_cli_partial_delivery_warns_and_exits_zero(
    tmp_path, monkeypatch, capsys,
) -> None:
    destination = tmp_path / "scheduled-terminal.json"
    for key, value in scheduled(
        SEND_STATUS="partial",
        SEND_REASON="sent_partial",
        DELIVERY_STATUS="partial",
        DELIVERED_COUNT="3",
        FAILED_COUNT="1",
    ).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("SCHEDULED_SLOT", "us_premarket")
    monkeypatch.setenv("SCHEDULED_TERMINAL_PATH", str(destination))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr("sys.argv", ["notification_terminal", "--workflow", "scheduled"])

    assert main() == 0
    assert "::warning::scheduled_notification_partial:" in capsys.readouterr().out
    result = json.loads(destination.read_text(encoding="utf-8"))
    assert result["status"] == "delivered_partial"
    assert result["failure"] is False
    assert result["no_resend"] is True


def test_post_delivery_public_verification_timeout_stays_delivered() -> None:
    # 2026-12-24 pre-open: TG delivered on time, then the post-delivery
    # reconciled public-release verification timed out (180s CDN
    # propagation) and flipped the run to failure. The delivery receipt
    # is terminal success: gate timeout is a warning, never a resend.
    result = evaluate_scheduled_terminal(scheduled(
        RECONCILED_GATE_ALLOWED="false",
        RECONCILED_GATE_OUTCOME="failure",
        POST_DELIVERY_GATE_OUTCOME="failure",
    ))
    assert result["status"] == "delivered"
    assert result["failure"] is False
    assert result["no_resend"] is True
