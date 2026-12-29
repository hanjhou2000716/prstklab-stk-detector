"""Shared, fail-closed terminal classification for scheduled and official notifications."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_TRUE = {"1", "true", "yes", "on"}
_SAFE_SUPPRESSIONS = {
    "theme:same_theme_unchanged",
    "theme:same_theme_within_2h",
    "event_policy:event_daily_budget_exhausted",
    "event_policy:event_market_cooldown",
    "event_policy:sensitive_move_below_threshold",
    "alert_budget:hourly_budget_exhausted",
    "alert_budget:event_update_budget_exhausted",
    "alert_budget:cooldown",
    "alert_budget:quality_gate",
    "alert_budget:source_quality_gate",
    "alert_budget:stale_data",
    "alert_budget:quote_delayed",
    "alert_budget:crosscheck_pending",
}
_SAFE_RECONCILED_GATE_CATEGORIES = {
    "contract_mismatch",
    "deployed_artifact_mismatch",
    "local_artifact_mismatch",
    "local_release_identity_mismatch",
    "none",
    "pages_unavailable",
    "parallel_publish_superseded",
    "public_content_mismatch",
    "public_manifest_stale",
}


def _text(values: Mapping[str, str], key: str, default: str = "") -> str:
    return str(values.get(key, default) or default).replace("\r", " ").replace("\n", " ").strip()[:200]


def _flag(values: Mapping[str, str], key: str, default: bool = False) -> bool:
    raw = _text(values, key, "true" if default else "false").casefold()
    return raw in _TRUE


def _count(values: Mapping[str, str], key: str) -> int | None:
    raw = _text(values, key)
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _reconciliation_evidence(values: Mapping[str, str]) -> dict[str, Any]:
    """Return bounded, non-sensitive evidence about post-send release checks."""
    raw_category = _text(values, "RECONCILED_GATE_ERROR_CATEGORY", "")
    category = raw_category if raw_category in _SAFE_RECONCILED_GATE_CATEGORIES else (
        "unknown" if raw_category else "not_available"
    )

    def identity_matches(expected_key: str, actual_key: str) -> bool | None:
        expected = _text(values, expected_key)
        actual = _text(values, actual_key)
        return expected == actual if expected and actual else None

    return {
        "deployment_available": _text(values, "RECONCILED_DEPLOYMENT_AVAILABLE", "unknown"),
        "gate_outcome": _text(values, "RECONCILED_RELEASE_GATE_OUTCOME", "not_run"),
        "error_category": category,
        "http_status": _count(values, "RECONCILED_GATE_HTTP_STATUS"),
        "attempt_count": _count(values, "RECONCILED_GATE_ATTEMPT_COUNT"),
        "release_identity_matches": identity_matches(
            "RECONCILED_GATE_EXPECTED_RELEASE_ID",
            "RECONCILED_GATE_ACTUAL_RELEASE_ID",
        ),
        "snapshot_identity_matches": identity_matches(
            "RECONCILED_GATE_EXPECTED_SNAPSHOT_ID",
            "RECONCILED_GATE_ACTUAL_SNAPSHOT_ID",
        ),
    }


def _release_result_evidence(
    values: Mapping[str, str], *, path_key: str, outcome_key: str,
    schema_version: str, phase: str = "",
) -> dict[str, Any]:
    path = _text(values, path_key)
    outcome = _text(values, outcome_key, "not_run")
    if outcome in {"", "skipped", "not_run"}:
        return {"status": "not_run", "evidence_status": "not_run"}
    if not path:
        return {"status": "unknown", "evidence_status": "not_produced"}
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return {"status": "unknown", "evidence_status": f"unreadable_{type(exc).__name__}"}
    if not isinstance(payload, dict):
        return {"status": "unknown", "evidence_status": "invalid_object"}
    expected_attempt = _count(values, "GITHUB_RUN_ATTEMPT") or 1
    payload_attempt = _count({"ATTEMPT": str(payload.get("attempt") or "")}, "ATTEMPT")
    identity_matches = (
        payload.get("schema_version") == schema_version
        and str(payload.get("run_id") or "") == _text(values, "GITHUB_RUN_ID")
        and payload_attempt == expected_attempt
        and str(payload.get("workflow_sha") or "").lower() == _text(values, "GITHUB_SHA").lower()
        and (not phase or payload.get("phase") == phase)
    )
    if not identity_matches:
        return {"status": "unknown", "evidence_status": "identity_mismatch"}
    evidence: dict[str, Any] = {
        "status": str(payload.get("status") or "unknown")[:40],
        "evidence_status": "verified",
        "first_failure_reason": str(payload.get("first_failure_reason") or "")[:240],
    }
    if schema_version == "release-build-result-v1":
        auxiliary = payload.get("auxiliary_items")
        auxiliary = auxiliary if isinstance(auxiliary, dict) else {}
        evidence.update({
            "candidate_release_id": str(payload.get("candidate_release_id") or "")[:100],
            "base_sha": str(payload.get("base_sha") or "")[:40],
            "failure_stage": str(payload.get("failure_stage") or "")[:64],
            "quarantined_count": _count({"COUNT": str(auxiliary.get("quarantined_count", ""))}, "COUNT"),
        })
    else:
        attempts = payload.get("attempts")
        evidence.update({
            "phase": str(payload.get("phase") or "")[:32],
            "allowed": payload.get("allowed") is True,
            "gate_status": str(payload.get("gate_status") or "unknown")[:80],
            "public_sync_pending": payload.get("public_sync_pending") is True,
            "verified_original_release_id": str(payload.get("verified_original_release_id") or "")[:100],
            "public_sync_pending_since": str(payload.get("public_sync_pending_since") or "")[:40],
            "expected_release_id": str(payload.get("expected_release_id") or "")[:100],
            "actual_release_id": str(payload.get("actual_release_id") or "")[:100],
            "expected_snapshot_id": str(payload.get("expected_snapshot_id") or "")[:100],
            "actual_snapshot_id": str(payload.get("actual_snapshot_id") or "")[:100],
            "http_status": payload.get("http_status") if isinstance(payload.get("http_status"), int) else None,
            "attempt_count": len(attempts) if isinstance(attempts, list) else 0,
            "error_category": str(payload.get("error_category") or "unknown")[:64],
        })
    return evidence


def _result(
    values: Mapping[str, str],
    workflow: str,
    *,
    status: str,
    reason: str,
    expected: bool,
    failure: bool = False,
    no_resend: bool = False,
) -> dict[str, Any]:
    expired = _flag(values, "SCHEDULE_EXPIRY_STATUS")
    queue_failed = (
        _text(values, "WRITER_QUEUE_STATUS", _text(values, "QUEUE_STATUS")) == "failed"
    ) or _text(values, "WRITER_QUEUE_ERROR_CODE") == "writer_queue_timeout"
    sender_not_run_after_queue_failure = queue_failed and not (
        _flag(values, "SEND_SENT")
        or (_count(values, "DELIVERED_COUNT") or 0) > 0
        or _text(values, "SEND_OUTCOME") not in {"", "skipped", "success", "not_attempted"}
    )
    stages_not_run = expired or sender_not_run_after_queue_failure
    return {
        "schema_version": "notification-terminal-v2",
        "workflow": workflow,
        "run_id": _text(values, "GITHUB_RUN_ID"),
        "run_attempt": _count(values, "GITHUB_RUN_ATTEMPT") or 1,
        "workflow_sha": _text(values, "GITHUB_SHA"),
        "slot": _text(values, "SCHEDULED_SLOT", _text(values, "SLOT", _text(values, "CANDIDATE_TYPE", "unknown"))),
        "scheduled_for_at": _text(values, "SCHEDULED_FOR_AT"),
        "schedule_expiry": {
            "expired": expired,
            "reason": _text(values, "SCHEDULE_EXPIRY_REASON"),
            "slot_date": _text(values, "SCHEDULE_EXPIRY_SLOT_DATE"),
            "anchor": _text(values, "SCHEDULE_EXPIRY_ANCHOR"),
            "deadline": _text(values, "SCHEDULE_EXPIRY_DEADLINE"),
            "detected_at": _text(values, "SCHEDULE_EXPIRY_DETECTED_AT"),
        },
        "expected": expected,
        "status": status,
        "reason": reason[:200],
        "failure": failure,
        "no_resend": no_resend,
        "durable_receipt_verified": _flag(values, "DURABLE_RECEIPT_VERIFIED"),
        "delivery_mode": _text(values, "DELIVERY_MODE", "text") or "text",
        "public_release_verified": _flag(values, "PUBLIC_RELEASE_VERIFIED"),
        "unknown_count": _count(values, "UNKNOWN_COUNT"),
        "reconciliation": _reconciliation_evidence(values),
        "release_evidence": {
            "build": _release_result_evidence(
                values, path_key="RELEASE_BUILD_RESULT_PATH", outcome_key="RELEASE_MANIFEST_OUTCOME",
                schema_version="release-build-result-v1",
            ),
            "pre_delivery_gate": _release_result_evidence(
                values, path_key="PRE_DELIVERY_GATE_RESULT_PATH",
                outcome_key="RELEASE_GATE_OUTCOME", schema_version="release-gate-result-v1",
                phase="pre_delivery",
            ),
            "post_delivery_gate": _release_result_evidence(
                values, path_key="POST_DELIVERY_GATE_RESULT_PATH",
                outcome_key="RECONCILED_GATE_OUTCOME", schema_version="release-gate-result-v1",
                phase="post_delivery",
            ),
        },
        "sender_status": _text(values, "SEND_STATUS", "not_attempted") or "not_attempted",
        "writer_queue_error_code": _text(values, "WRITER_QUEUE_ERROR_CODE"),
        "writer_queue_diagnostic_schema_version": _text(values, "WRITER_QUEUE_DIAGNOSTIC_SCHEMA_VERSION"),
        "writer_queue_workflow_path": _text(values, "WRITER_QUEUE_WORKFLOW_PATH"),
        "writer_queue_workflow_sha": _text(values, "WRITER_QUEUE_WORKFLOW_SHA"),
        "writer_queue_contract_fingerprint": _text(values, "WRITER_QUEUE_CONTRACT_FINGERPRINT"),
        "writer_queue_entry_at": _text(values, "WRITER_QUEUE_ENTRY_AT"),
        "writer_queue_blocker_run_ids": _text(values, "WRITER_QUEUE_BLOCKER_RUN_IDS"),
        "writer_queue_error_candidate_run_id": _text(values, "WRITER_QUEUE_ERROR_CANDIDATE_RUN_ID"),
        "writer_queue_error_candidate_attempt": _text(values, "WRITER_QUEUE_ERROR_CANDIDATE_ATTEMPT"),
        "writer_queue_error_candidate_job_id": _text(values, "WRITER_QUEUE_ERROR_CANDIDATE_JOB_ID"),
        "writer_queue_error_candidate_status": _text(values, "WRITER_QUEUE_ERROR_CANDIDATE_STATUS"),
        "writer_queue_error_candidate_job_status": _text(values, "WRITER_QUEUE_ERROR_CANDIDATE_JOB_STATUS"),
        "writer_queue_error_candidate_runner_assigned": _text(values, "WRITER_QUEUE_ERROR_CANDIDATE_RUNNER_ASSIGNED"),
        "writer_queue_error_candidate_observed_steps": _text(values, "WRITER_QUEUE_ERROR_CANDIDATE_OBSERVED_STEPS"),
        "writer_queue_error_candidate_workflow_sha": _text(values, "WRITER_QUEUE_ERROR_CANDIDATE_WORKFLOW_SHA"),
        "writer_queue_error_candidate_contract_fingerprint": _text(values, "WRITER_QUEUE_ERROR_CANDIDATE_CONTRACT_FINGERPRINT"),
        "writer_queue_blocker_details": _text(values, "WRITER_QUEUE_BLOCKER_DETAILS"),
        "writer_queue_attempt": _text(values, "WRITER_QUEUE_ATTEMPT"),
        "writer_queue_budget_seconds": _count(values, "WRITER_QUEUE_BUDGET_SECONDS"),
        "writer_queue_waited_seconds": _count(values, "WRITER_QUEUE_WAITED_SECONDS"),
        "writer_queue_remaining_seconds": _count(values, "WRITER_QUEUE_REMAINING_SECONDS"),
        "writer_queue_complete_snapshots": _count(values, "WRITER_QUEUE_COMPLETE_SNAPSHOTS"),
        "writer_queue_recovery_rounds": _count(values, "WRITER_QUEUE_RECOVERY_ROUNDS"),
        "writer_queue_deferred_candidate_run_ids": _text(values, "WRITER_QUEUE_DEFERRED_CANDIDATE_RUN_IDS"),
        "writer_queue_deferred_candidate_reasons": _text(values, "WRITER_QUEUE_DEFERRED_CANDIDATE_REASONS"),
        "writer_queue_deadline_at": _text(values, "WRITER_QUEUE_DEADLINE_AT"),
        "writer_queue_admission_at": _text(values, "WRITER_QUEUE_ADMISSION_AT"),
        "receipt_verification_reason": _text(values, "RECEIPT_VERIFICATION_REASON"),
        "receipt_ledger_commit": _text(values, "RECEIPT_LEDGER_COMMIT"),
        "receipt_recipient_set_version": _text(values, "RECEIPT_RECIPIENT_SET_VERSION"),
        "receipt_status": _text(values, "RECEIPT_OUTCOME", _text(values, "RECEIPT_CALLBACK_OUTCOME", "not_attempted")) or "not_attempted",
        "delivered_count": _count(values, "DELIVERED_COUNT"),
        "failed_count": _count(values, "FAILED_COUNT"),
        "stages": {
            "writer_queue": "not_run" if expired and not queue_failed else _text(values, "WRITER_QUEUE_STATUS", _text(values, "QUEUE_STATUS", "not_run")),
            "prepare": "not_run" if stages_not_run else _text(values, "PREPARE_OUTCOME", _text(values, "SCAN_STATUS", "unknown")),
            "release_manifest": "not_run" if stages_not_run else _text(values, "RELEASE_MANIFEST_OUTCOME", "not_run"),
            "deployment": (
                "not_run" if stages_not_run or _text(values, "RELEASE_MANIFEST_OUTCOME") == "failure"
                else _text(values, "DEPLOYMENT_AVAILABLE", _text(values, "PAGES_DEPLOYMENT_AVAILABLE", "unknown"))
            ),
            "public_gate": (
                "not_run" if stages_not_run or _text(values, "RELEASE_MANIFEST_OUTCOME") == "failure"
                else _text(values, "RELEASE_GATE_ALLOWED", _text(values, "GATE_ALLOWED", "unknown"))
            ),
            "receipt": "not_run" if stages_not_run else _text(values, "RECEIPT_OUTCOME", _text(values, "RECEIPT_CALLBACK_OUTCOME", "not_attempted")),
            "ledger": "not_run" if stages_not_run else _text(values, "LEDGER_OUTCOME", _text(values, "LEDGER_PERSIST_OUTCOME", "not_attempted")),
            "sender": "not_run" if stages_not_run else _text(values, "SEND_OUTCOME", "not_attempted"),
        },
    }


def evaluate_official_terminal(values: Mapping[str, str]) -> dict[str, Any]:
    """Classify the final official-event outcome from workflow evidence."""
    requested = _flag(values, "NOTIFICATION_REQUESTED")
    should_send = _flag(values, "SHOULD_SEND")
    expected = _flag(values, "NOTIFICATION_EXPECTED")
    status = _text(values, "SEND_STATUS", _text(values, "NOTIFICATION_STATUS", "not_attempted"))
    reason = _text(values, "NOTIFICATION_REASON", _text(values, "HARD_FAILURE_REASON", ""))
    hard_failure = _flag(values, "HARD_FAILURE")
    scan_outcome = _text(values, "SCAN_STATUS")

    queue_failed = (
        _text(values, "WRITER_QUEUE_ERROR_CODE") == "writer_queue_timeout"
        or _text(values, "QUEUE_STATUS") == "failed"
    )
    if requested and queue_failed:
        send_was_possible = (
            _flag(values, "SEND_SENT")
            or (_count(values, "DELIVERED_COUNT") or 0) > 0
            or _text(values, "SEND_OUTCOME") not in {"", "skipped", "success"}
        )
        return _result(
            values, "official", status="failed",
            reason="writer_queue_timeout" if _text(values, "WRITER_QUEUE_ERROR_CODE") == "writer_queue_timeout" else "writer_queue_failed_before_delivery",
            expected=bool(should_send or expected or _flag(values, "SEND_NOTIFICATION_EXPECTED")),
            failure=True, no_resend=send_was_possible,
        )
    if requested and scan_outcome != "success":
        return _result(
            values, "official", status="failed",
            reason=f"official_preflight_{scan_outcome or 'not_run'}",
            expected=expected, failure=True,
        )
    if hard_failure:
        return _result(
            values, "official", status="blocked", reason=reason or "official_preflight_blocked",
            expected=expected, failure=True,
        )
    if status == "policy_suppressed" and not should_send and not expected:
        if reason in _SAFE_SUPPRESSIONS:
            return _result(
                values, "official", status="policy_suppressed", reason=reason,
                expected=False,
            )
        return _result(
            values, "official", status="blocked", reason="unrecognized_policy_suppression",
            expected=False, failure=True,
        )
    if status == "policy_suppressed" and not _flag(values, "SEND_NOTIFICATION_EXPECTED", expected):
        if reason in _SAFE_SUPPRESSIONS:
            return _result(
                values, "official", status="policy_suppressed", reason=reason,
                expected=False,
            )
        return _result(
            values, "official", status="blocked", reason="unrecognized_policy_suppression",
            expected=expected, failure=True,
        )
    if status == "already_delivered" and not should_send:
        if not _flag(values, "DURABLE_RECEIPT_VERIFIED"):
            return _result(
                values, "official", status="failed",
                reason="already_delivered_without_durable_recipient_receipt",
                expected=True, failure=True, no_resend=True,
            )
        return _result(
            values, "official", status="already_delivered",
            reason="durable_recipient_receipt_verified", expected=False, no_resend=True,
        )
    if not requested:
        return _result(
            values, "official", status="not_requested",
            reason="manual_notification_opt_in_required", expected=False,
        )
    if not should_send:
        if status in {"no_event", "suppressed", "not_attempted"} and not expected:
            return _result(
                values, "official", status="no_notification",
                reason=reason or "no_new_eligible_candidate", expected=False,
            )
        if status in {"summary_pending", "summary_timeout", "summary_pending_timeout"}:
            timed_out = status != "summary_pending"
            return _result(
                values, "official", status="degraded_summary_timeout" if timed_out else "summary_pending",
                reason=reason or status, expected=expected, failure=False,
                no_resend=True,
            )
        if status == "content_incomplete":
            return _result(
                values, "official", status="degraded_content_quarantine",
                reason=reason or "content_incomplete_quarantined",
                expected=expected, failure=False, no_resend=True,
            )
        if status == "blocked" and reason in {
            "notification_claim_state_unrecognized",
            "notification_claim_uncertain",
            "notification_claim_in_flight",
            "notification_claim_state_conflict",
            "delivered_claim_missing_recipient_receipts",
            "candidate_policy_unresolved",
        }:
            return _result(
                values, "official", status="degraded_candidate_isolated",
                reason=reason, expected=expected, failure=False, no_resend=True,
            )
        if status == "contract_mismatch" or expected:
            return _result(
                values, "official", status="blocked",
                reason=reason or "expected_candidate_not_sendable", expected=expected, failure=True,
            )
        return _result(
            values, "official", status="unresolved",
            reason=reason or "notification_decision_unresolved", expected=expected,
            failure=True,
        )

    send_reason = _text(values, "SEND_REASON", reason)
    send_status = _text(values, "SEND_STATUS", status)
    if send_status == "policy_suppressed" and not _flag(values, "SEND_NOTIFICATION_EXPECTED", True):
        if send_reason in _SAFE_SUPPRESSIONS:
            return _result(
                values, "official", status="policy_suppressed", reason=send_reason,
                expected=False,
            )
        return _result(
            values, "official", status="blocked", reason="sender_policy_disagreed_with_preflight",
            expected=True, failure=True,
        )

    if _flag(values, "IDEMPOTENCY_CACHE_HIT"):
        return _result(
            values, "official", status="failed",
            reason="idempotency_cache_without_durable_recipient_receipt",
            expected=True, failure=True, no_resend=True,
        )
    if _text(values, "QUEUE_STATUS") == "superseded":
        return _result(
            values, "official", status="failed",
            reason="expected_notification_superseded_without_durable_receipt",
            expected=True, failure=True,
        )
    if _text(values, "PREPARED_RELEASE_STATUS") != "prepared_release_current":
        return _result(
            values, "official", status="failed", reason="prepared_release_not_current",
            expected=True, failure=True,
        )
    # Telegram delivery does not depend on Pages: a deployment or public
    # release-gate failure never overrides the sender outcome below.

    isolated_candidates = _count(values, "CANDIDATE_INCIDENT_COUNT") or 0
    failed_events = _count(values, "BATCH_FAILED_EVENT_COUNT") or 0
    partial_events = _count(values, "BATCH_PARTIAL_EVENT_COUNT") or 0
    if isolated_candidates or failed_events or partial_events:
        # Per-event outcomes are retained in the immutable trace and reported
        # by the paced incident workflow. A degraded batch is never described
        # as delivered/healthy, and any attempted send is protected from blind
        # resend while the exact recipient ledger is reconciled.
        if _flag(values, "SEND_SENT") and (
            _text(values, "LEDGER_OUTCOME") != "success"
            or _text(values, "RECEIPT_OUTCOME") != "success"
        ):
            return _result(
                values, "official", status="delivered_reconciliation_incomplete",
                reason="isolated_event_failure_with_reconciliation_incomplete",
                expected=True, failure=True, no_resend=True,
            )
        isolated_reason = _text(values, "CANDIDATE_INCIDENT_REASON")
        if not isolated_reason:
            isolated_reason = (
                "event_batch_delivery_partial" if partial_events
                else "event_batch_delivery_failed" if failed_events
                else "candidate_preflight_isolated"
            )
        return _result(
            values, "official", status="degraded_event_batch",
            reason=isolated_reason, expected=True, failure=False,
            no_resend=bool(
                _flag(values, "SEND_SENT") or failed_events or partial_events
            ),
        )

    delivered = _count(values, "DELIVERED_COUNT")
    failed = _count(values, "FAILED_COUNT")
    if (
        _text(values, "SEND_OUTCOME") != "success"
        or _text(values, "DELIVERY_STATUS") != "delivered"
        or delivered is None
        or delivered < 1
        or failed is None
        or failed != 0
        or _text(values, "RECEIPT_OUTCOME") != "success"
    ):
        return _result(
            values, "official", status="failed",
            reason="expected_delivery_or_persistent_recipient_receipt_missing",
            expected=True, failure=True, no_resend=_flag(values, "SEND_SENT"),
        )
    if _flag(values, "SEND_SENT") and (
        _text(values, "LEDGER_OUTCOME") != "success"
    ):
        return _result(
            values, "official", status="delivered_reconciliation_incomplete",
            reason="post_send_ledger_not_reconciled_do_not_resend",
            expected=True, failure=True, no_resend=True,
        )
    if _flag(values, "SEND_SENT") and not _flag(values, "DURABLE_RECEIPT_VERIFIED"):
        return _result(
            values, "official", status="delivered_reconciliation_incomplete",
            reason="durable_recipient_receipt_unverified_do_not_resend",
            expected=True, failure=True, no_resend=True,
        )
    return _result(
        values, "official", status="delivered",
        reason="recipient_receipt_verified", expected=True, no_resend=True,
    )


def evaluate_scheduled_terminal(values: Mapping[str, str]) -> dict[str, Any]:
    """Classify a scheduled brief after sender, receipt, and release reconciliation."""
    requested = _flag(values, "NOTIFICATION_REQUESTED")
    obligation = _text(values, "DELIVERY_OBLIGATION", "undetermined")
    reason = _text(values, "OBLIGATION_REASON", _text(values, "SEND_REASON", ""))
    expected = _flag(values, "NOTIFICATION_EXPECTED")
    send_status = _text(values, "SEND_STATUS")
    send_reason = _text(values, "SEND_REASON")
    prepare_outcome = _text(values, "PREPARE_OUTCOME", "unknown")
    prepare_failure_reason = _text(values, "PREPARE_FAILURE_REASON")

    queue_failed = (
        _text(values, "WRITER_QUEUE_ERROR_CODE") == "writer_queue_timeout"
        or _text(values, "WRITER_QUEUE_STATUS") == "failed"
    )
    if queue_failed:
        send_was_possible = (
            _flag(values, "SEND_SENT")
            or (_count(values, "DELIVERED_COUNT") or 0) > 0
            or _text(values, "SEND_OUTCOME") not in {"", "skipped", "success", "not_attempted"}
        )
        queue_reason = _text(values, "WRITER_QUEUE_ERROR_CODE") or "writer_queue_failed_before_prepare"
        return _result(
            values, "scheduled", status="failed", reason=queue_reason,
            expected=(
                expected
                or obligation in {"report_required", "holiday_notice_required"}
                or _text(values, "WINDOW_DELIVERY_INTENT") == "notify_candidate"
            ),
            failure=True, no_resend=send_was_possible,
        )
    if _flag(values, "SCHEDULE_EXPIRY_STATUS"):
        return _result(
            values, "scheduled", status="expired_not_attempted",
            reason=_text(values, "SCHEDULE_EXPIRY_REASON") or "expired_scheduled_occurrence",
            expected=False, failure=False,
        )

    if obligation in {"expected_skip", "late_publish_only"}:
        publication_ok = (
            _text(values, "PAGES_DEPLOYMENT_AVAILABLE") == "true"
            and _text(values, "GATE_ALLOWED") == "true"
        )
        return _result(
            values, "scheduled",
            status="policy_not_required" if publication_ok else "policy_not_required_publication_unverified",
            reason=reason or obligation, expected=False,
        )
    if obligation == "blocked":
        return _result(
            values, "scheduled", status="blocked",
            reason=reason or "market_calendar_or_slot_evidence_unverified",
            expected=expected, failure=True,
        )
    if _text(values, "HANDOFF_STATUS") == "delivered":
        return _result(
            values, "scheduled", status="completed_by_handoff",
            reason="validated_child_run_completed_successfully",
            expected=True,
        )
    if not requested:
        return _result(
            values, "scheduled", status="not_requested",
            reason="notification_not_requested", expected=False,
        )
    if (
        _text(values, "WINDOW_DELIVERY_INTENT") == "notify_candidate"
        and (
            _text(values, "WRITER_QUEUE_ERROR_CODE") == "writer_queue_timeout"
            or (
                _text(values, "WRITER_QUEUE_STATUS") == "failed"
                and _text(values, "WRITER_QUEUE_OUTCOME") == "failure"
            )
        )
    ):
        send_was_possible = (
            _flag(values, "SEND_SENT")
            or (_count(values, "DELIVERED_COUNT") or 0) > 0
            or _text(values, "SEND_OUTCOME") not in {"", "skipped", "success"}
        )
        queue_reason = (
            "writer_queue_timeout"
            if _text(values, "WRITER_QUEUE_ERROR_CODE") == "writer_queue_timeout"
            else "writer_queue_failed_before_prepare"
        )
        return _result(
            values, "scheduled", status="failed", reason=queue_reason,
            expected=True, failure=True, no_resend=send_was_possible,
        )
    if _text(values, "RELEASE_MANIFEST_OUTCOME") == "failure" and (
        expected or _text(values, "WINDOW_DELIVERY_INTENT") == "notify_candidate"
    ):
        return _result(
            values, "scheduled", status="failed",
            reason="release_manifest_failed_before_pages_deployment",
            expected=True, failure=True,
        )
    if prepare_outcome == "failure" and (
        expected or _text(values, "WINDOW_DELIVERY_INTENT") == "notify_candidate"
    ):
        return _result(
            values, "scheduled", status="failed",
            reason=prepare_failure_reason or "required_report_preparation_failed",
            expected=True, failure=True,
        )
    if obligation == "undetermined":
        # A missing canonical obligation is a prepare-output gap, not proof
        # that nothing was sent: send() derives expectation from the window
        # intent when the obligation is absent. Never let the missing label
        # override actual delivery evidence, or a delivered report is
        # classified failed and operators resend it.
        delivered_count = _count(values, "DELIVERED_COUNT") or 0
        failed_count = _count(values, "FAILED_COUNT")
        if (
            _text(values, "SEND_OUTCOME") == "success"
            and _text(values, "DELIVERY_STATUS") == "delivered"
            and delivered_count >= 1
            and failed_count == 0
        ):
            return _result(
                values, "scheduled", status="delivered",
                reason="delivered_without_canonical_delivery_obligation",
                expected=True, failure=False, no_resend=True,
            )
        if prepare_outcome == "success" or _text(values, "WINDOW_DELIVERY_INTENT") == "notify_candidate":
            return _result(
                values, "scheduled", status="failed",
                reason="prepared_run_missing_canonical_delivery_obligation",
                expected=True, failure=True,
                no_resend=_flag(values, "SEND_SENT") or delivered_count > 0,
            )
        return _result(
            values, "scheduled", status="not_required",
            reason="no_scheduled_notification_obligation", expected=False,
        )
    if obligation not in {"report_required", "holiday_notice_required"}:
        return _result(
            values, "scheduled", status="failed",
            reason=f"unknown_delivery_obligation_{obligation or 'empty'}",
            expected=expected, failure=True,
        )
    if send_status == "already_delivered" and send_reason == "already_delivered":
        if not _flag(values, "DURABLE_RECEIPT_VERIFIED"):
            return _result(
                values, "scheduled", status="delivered_reconciliation_incomplete",
                reason="durable_recipient_receipt_unverified_do_not_resend",
                expected=True, failure=True, no_resend=True,
            )
        return _result(
            values, "scheduled", status="already_delivered",
            reason="durable_recipient_receipt_verified", expected=False, no_resend=True,
        )
    if not expected:
        return _result(
            values, "scheduled", status="failed",
            reason="report_required_but_notification_expectation_false",
            expected=True, failure=True,
        )
    if prepare_outcome != "success" or not _flag(values, "PREPARE_READY"):
        return _result(
            values, "scheduled", status="failed",
            reason="required_report_preparation_failed",
            expected=True, failure=True,
        )
    if _text(values, "WRITER_QUEUE_STATUS") == "superseded":
        return _result(
            values, "scheduled", status="failed",
            reason="expected_report_superseded_without_handoff_receipt",
            expected=True, failure=True,
        )
    if _text(values, "PREPARED_CURRENT") != "true":
        return _result(
            values, "scheduled", status="failed", reason="prepared_release_not_current",
            expected=True, failure=True,
        )
    if _text(values, "DELIVERY_MODE") == "local_prepared_snapshot_no_pages":
        local_delivered = _count(values, "DELIVERED_COUNT") or 0
        local_failed = _count(values, "FAILED_COUNT")
        unknown = _count(values, "UNKNOWN_COUNT") or 0
        no_resend = _flag(values, "SEND_SENT") or local_delivered > 0 or unknown > 0
        local_receipt_ok = (
            _text(values, "SEND_OUTCOME") == "success"
            and send_status in {"ready", "delivered"}
            and _text(values, "DELIVERY_STATUS") == "delivered"
            and local_delivered >= 1
            and local_failed == 0
            and unknown == 0
            and _flag(values, "DURABLE_RECEIPT_VERIFIED")
            and not _flag(values, "PUBLIC_RELEASE_VERIFIED")
        )
        if not local_receipt_ok:
            return _result(
                values, "scheduled",
                status="delivered_reconciliation_incomplete" if no_resend else "failed",
                reason=(
                    "local_snapshot_delivery_or_durable_receipt_unverified_do_not_resend"
                    if no_resend else "local_snapshot_delivery_failed"
                ),
                expected=True, failure=True, no_resend=no_resend,
            )
        # A receipt-callback outage does not undo a delivered report
        # whose durable receipts are verified; note it as pending only.
        callback_pending = (
            _flag(values, "RECEIPT_ENDPOINT_CONFIGURED")
            and _text(values, "RECEIPT_CALLBACK_OUTCOME") != "success"
        )
        return _result(
            values, "scheduled", status="delivered_local_snapshot_pages_pending",
            reason=(
                "telegram_recipients_and_durable_receipts_verified_pages_and_callback_pending"
                if callback_pending else
                "telegram_recipients_and_durable_receipts_verified_pages_pending"
            ),
            expected=True, failure=False, no_resend=True,
        )
    # Telegram delivery does not depend on Pages: deployment availability
    # and the public release gate are publication diagnostics only. The
    # sender outcome below is authoritative; a report that was not
    # delivered fails with the sender reason, never pages_deployment_*.
    delivered = _count(values, "DELIVERED_COUNT")
    failed = _count(values, "FAILED_COUNT")
    # Genuine partial delivery (2026-12-28 us_premarket run 52297798433):
    # some recipients received the report and some did not. The sender
    # step succeeded and the claim ledger recorded delivered/failed
    # recipient hashes, so the undelivered recipients remain pending for
    # a targeted resend that skips everyone already delivered. Turning
    # the whole run red here made a delivered report look unsent and
    # invited a whole-report manual resend that duplicates it for the
    # recipients who did receive it. Classify it as a warning instead:
    # evidence (status, reason, delivered/failed/unknown counts) is
    # still written, no_resend blocks whole-report resends, and only a
    # zero-delivery outcome below remains a hard failure.
    unknown = _count(values, "UNKNOWN_COUNT") or 0
    if (
        _text(values, "SEND_OUTCOME") == "success"
        and _text(values, "DELIVERY_STATUS") == "partial"
        and delivered is not None
        and delivered >= 1
        and failed is not None
        and failed >= 1
    ):
        return _result(
            values, "scheduled", status="delivered_partial",
            reason=(
                f"partial_delivery:{delivered}_delivered:{failed}_failed:"
                f"{unknown}_unknown:pending_recipients_targeted_resend_only"
            ),
            expected=True, failure=False, no_resend=True,
        )
    # Counts are authoritative over the sender label: a manual resend that
    # reached every recipient (delivered>=1, failed=0, delivery_status
    # delivered) was mislabelled sent_partial/delivered instead of
    # sent/ready and turned the run red. Accept both labels; the count
    # checks below still fail any genuinely partial delivery.
    if (
        _text(values, "SEND_OUTCOME") != "success"
        or send_status not in {"ready", "delivered"}
        or _text(values, "DELIVERY_STATUS") != "delivered"
        or delivered is None
        or delivered < 1
        or failed is None
        or failed != 0
    ):
        partial_or_uncertain = bool(delivered and delivered > 0) or _flag(values, "SEND_SENT")
        return _result(
            values, "scheduled", status="failed",
            reason=f"required_report_not_delivered:{send_status or 'not_run'}:{send_reason or 'no_sender_result'}",
            expected=True, failure=True, no_resend=partial_or_uncertain,
        )
    if _text(values, "LEDGER_PERSIST_OUTCOME") != "success":
        return _result(
            values, "scheduled", status="delivered_reconciliation_incomplete",
            reason="recipient_receipt_ledger_not_persisted_do_not_resend",
            expected=True, failure=True, no_resend=True,
        )
    if _flag(values, "SEND_SENT") and not _flag(values, "DURABLE_RECEIPT_VERIFIED"):
        return _result(
            values, "official", status="delivered_reconciliation_incomplete",
            reason="durable_recipient_receipt_unverified_do_not_resend",
            expected=True, failure=True, no_resend=True,
        )
    if not _flag(values, "DURABLE_RECEIPT_VERIFIED"):
        return _result(
            values, "scheduled", status="delivered_reconciliation_incomplete",
            reason="durable_recipient_receipt_unverified_do_not_resend",
            expected=True, failure=True, no_resend=True,
        )
    # Delivered + durable receipt verified is success even when the
    # optional receipt callback failed; it is pending bookkeeping, not
    # a delivery failure, and must not turn the run red or invite resend.
    callback_pending = (
        _flag(values, "RECEIPT_ENDPOINT_CONFIGURED")
        and _text(values, "RECEIPT_CALLBACK_OUTCOME") != "success"
    )
    return _result(
        values, "scheduled", status="delivered",
        reason=(
            "recipient_receipt_verified_callback_pending"
            if callback_pending else "recipient_receipt_verified"
        ),
        expected=True, no_resend=True,
    )


def append_summary(path: str, terminal: Mapping[str, Any]) -> None:
    if not path:
        return
    lines = [
        "\n## Notification final state\n",
        f"- workflow: {terminal.get('workflow', 'unknown')}\n",
        f"- run_id / tested_sha: {terminal.get('run_id', '')} / {terminal.get('workflow_sha', '')}\n",
        f"- slot: {terminal.get('slot', 'unknown')}\n",
        f"- scheduled_for_at: {terminal.get('scheduled_for_at', '') or 'not_applicable'}\n",
        f"- schedule_expiry: {terminal.get('schedule_expiry', {}).get('reason') or 'not_expired'} "
        f"(slot_date={terminal.get('schedule_expiry', {}).get('slot_date') or 'n/a'}; "
        f"anchor={terminal.get('schedule_expiry', {}).get('anchor') or 'n/a'}; "
        f"deadline={terminal.get('schedule_expiry', {}).get('deadline') or 'n/a'})\n",
        f"- notification_expected: {str(bool(terminal.get('expected'))).lower()}\n",
        f"- notification_status: {terminal.get('status', 'unresolved')}\n",
        f"- notification_reason: {terminal.get('reason', 'terminal_state_unresolved')}\n",
        "- release_manifest / deployment / public_gate: "
        f"{terminal.get('stages', {}).get('release_manifest', 'unknown')} / "
        f"{terminal.get('stages', {}).get('deployment', 'unknown')} / "
        f"{terminal.get('stages', {}).get('public_gate', 'unknown')}\n",
        f"- writer_queue: {terminal.get('stages', {}).get('writer_queue', 'unknown')} "
        f"(schema={terminal.get('writer_queue_diagnostic_schema_version') or 'unknown'}; "
        f"workflow={terminal.get('writer_queue_workflow_path') or 'unknown'}; "
        f"sha={terminal.get('writer_queue_workflow_sha') or 'unknown'}; "
        f"contract={terminal.get('writer_queue_contract_fingerprint') or 'unknown'}; "
        f"entered={terminal.get('writer_queue_entry_at') or 'unknown'}; "
        f"error={terminal.get('writer_queue_error_code') or 'none'}; "
        f"blockers={terminal.get('writer_queue_blocker_run_ids') or 'none'}; "
            f"blocker_details={terminal.get('writer_queue_blocker_details') or 'none'}; "
            f"unclassified_candidate={terminal.get('writer_queue_error_candidate_run_id') or 'none'}/"
            f"{terminal.get('writer_queue_error_candidate_attempt') or 'none'}/"
            f"{terminal.get('writer_queue_error_candidate_job_id') or 'none'}; "
            f"state={terminal.get('writer_queue_error_candidate_status') or 'unknown'}/"
            f"{terminal.get('writer_queue_error_candidate_job_status') or 'unknown'}; "
            f"runner={terminal.get('writer_queue_error_candidate_runner_assigned') or 'unknown'}; "
            f"steps={terminal.get('writer_queue_error_candidate_observed_steps') or 'unknown'}; "
            f"sha={terminal.get('writer_queue_error_candidate_workflow_sha') or 'unknown'}; "
            f"contract={terminal.get('writer_queue_error_candidate_contract_fingerprint') or 'unknown'})\n",
        f"- queue attempt / budget / waited / remaining: {terminal.get('writer_queue_attempt') or 'unknown'} / "
        f"{terminal.get('writer_queue_budget_seconds') if terminal.get('writer_queue_budget_seconds') is not None else 'unknown'} / "
        f"{terminal.get('writer_queue_waited_seconds') if terminal.get('writer_queue_waited_seconds') is not None else 'unknown'} / "
        f"{terminal.get('writer_queue_remaining_seconds') if terminal.get('writer_queue_remaining_seconds') is not None else 'unknown'} seconds\n",
        f"- queue snapshots / recovery rounds / deferred candidates: "
        f"{terminal.get('writer_queue_complete_snapshots') if terminal.get('writer_queue_complete_snapshots') is not None else 'unknown'} / "
        f"{terminal.get('writer_queue_recovery_rounds') if terminal.get('writer_queue_recovery_rounds') is not None else 'unknown'} / "
        f"{terminal.get('writer_queue_deferred_candidate_run_ids') or 'none'} "
        f"({terminal.get('writer_queue_deferred_candidate_reasons') or 'none'})\n",
        "- prepare / deployment / public_gate / sender / receipt / ledger: "
        f"{terminal.get('stages', {}).get('prepare', 'unknown')} / "
        f"{terminal.get('stages', {}).get('deployment', 'unknown')} / "
        f"{terminal.get('stages', {}).get('public_gate', 'unknown')} / "
        f"{terminal.get('stages', {}).get('sender', 'unknown')} / "
        f"{terminal.get('stages', {}).get('receipt', 'unknown')} / "
        f"{terminal.get('stages', {}).get('ledger', 'unknown')}\n",
        f"- durable_receipt_verification: {terminal.get('receipt_verification_reason') or 'not_run'} "
        f"(set={terminal.get('receipt_recipient_set_version') or 'unknown'}; "
        f"ledger_commit={terminal.get('receipt_ledger_commit') or 'unknown'})\n",
        f"- sender_status / receipt_status: {terminal.get('sender_status', 'unknown')} / {terminal.get('receipt_status', 'unknown')}\n",
        f"- delivered / failed recipients: {terminal.get('delivered_count', 'unknown')} / {terminal.get('failed_count', 'unknown')}\n",
        f"- no_resend: {str(bool(terminal.get('no_resend'))).lower()}\n",
        f"- durable_receipt_verified: {str(bool(terminal.get('durable_receipt_verified'))).lower()}\n",
        f"- delivery_mode / public_release_verified / unknown_count: "
        f"{terminal.get('delivery_mode', 'text')} / "
        f"{str(bool(terminal.get('public_release_verified'))).lower()} / "
        f"{terminal.get('unknown_count') if terminal.get('unknown_count') is not None else 'unknown'}\n",
        f"- release build / pre-delivery gate / post-delivery gate evidence: "
        f"{terminal.get('release_evidence', {}).get('build', {}).get('status', 'unknown')} / "
        f"{terminal.get('release_evidence', {}).get('pre_delivery_gate', {}).get('status', 'unknown')} / "
        f"{terminal.get('release_evidence', {}).get('post_delivery_gate', {}).get('status', 'unknown')}\n",
    ]
    with Path(path).open("a", encoding="utf-8") as summary:
        summary.writelines(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflow", choices=("official", "scheduled"), required=True)
    args = parser.parse_args()
    values = os.environ
    terminal = (
        evaluate_official_terminal(values)
        if args.workflow == "official"
        else evaluate_scheduled_terminal(values)
    )
    artifact_path = os.environ.get("SCHEDULED_TERMINAL_PATH", "").strip()
    if artifact_path:
        destination = Path(artifact_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(terminal, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    append_summary(os.environ.get("GITHUB_STEP_SUMMARY", ""), terminal)
    print(json.dumps(terminal, ensure_ascii=False, sort_keys=True))
    if terminal["failure"]:
        print(f"::error::scheduled_notification_failed:{terminal['reason']}")
    elif terminal["status"] == "delivered_partial":
        # Warning-only: partial delivery stays visible in annotations
        # and the terminal evidence without failing the run or inviting
        # a duplicate whole-report resend.
        print(f"::warning::scheduled_notification_partial:{terminal['reason']}")
    return 1 if terminal["failure"] else 0


__all__ = [
    "append_summary",
    "evaluate_official_terminal",
    "evaluate_scheduled_terminal",
]


if __name__ == "__main__":
    raise SystemExit(main())
