"""Two-phase scheduled brief delivery: prepare, publish, then notify."""

from __future__ import annotations

import argparse
import json
import os
import re
import time as _time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from src.alert_budget import decide_alert_budget
from src.alert_orchestrator import content_is_incomplete, notification_key_for_event, recipient_hash
from src.alert_snapshot import AlertSnapshotIdentity
from src.alert_snapshot_publication import (
    SnapshotTransport,
    http_snapshot_transport,
    load_verified_release_snapshot,
    publish_notification_snapshot,
)
from src.briefing_cards import build_briefing_snapshot
from src.config import get_settings
from src.creator_provider_registry import creator_ids
from src.event_ledger import EventLedger, event_source_url
from src.external_observation_input import (
    external_observations_path,
    external_source_health,
    external_source_health_from_remote,
    load_external_observations,
    merge_external_source_health,
)
from src.financialjuice_notification import deliver_financialjuice_event, financialjuice_caption
from src.financialjuice_priority import (
    bind_financialjuice_semantic_views,
    is_financialjuice_priority_event,
    project_financialjuice_priority,
    public_financialjuice_observations,
    replace_financialjuice_event_lane,
)
from src.financialjuice_release_contract import (
    apply_financialjuice_release_boundary,
    attach_financialjuice_release_diagnostic,
    validate_financialjuice_release,
)
from src.market_data import build_market_snapshot
from src.market_digest import build_taiwan_holiday_notice_digest
from src.notification_observability import decision_summary, merge_decision_health, write_summary
from src.prepare_timing import mark_prepare_phase
from src.railway_observation_client import load_railway_observations
from src.railway_secret import delivery_shared_secret
from src.refresh_market_data import merge_published_metadata, write_snapshot
from src.release_gate import verify_release_for_delivery
from src.schedule_contract import (
    NEW_YORK,
    fixed_clock_anchor,
    fixed_scheduled_for,
    is_manual_explicit_resend,
    us_session_bounds,
)
from src.scheduled_brief import (
    _pick_event,
    _write_output,
    anchor_key,
    briefing_correlation,
    build_brief,
    write_event_lock_key,
)
from src.telegram_client import (
    alert_mini_app_url,
    canonical_prstk_risk_level,
    is_valid_public_summary,
    send_text_briefs_audited,
)

_DEFAULT_CREATOR_RECORDS_PATH = Path("creator/public-records.json")


_ROUTINE_SLOT_SCOPE = {
    "pre_open": "taiwan",
    "post_close": "taiwan",
    "us_premarket": "us",
}
_VALID_MARKET_SCOPES = {"global", "taiwan", "us"}
_SCOPE_ALIASES = {
    "台股": "taiwan", "taiwan_market": "taiwan",
    "美股": "us", "us_market": "us",
}


def _scheduled_scope(briefing: dict[str, Any]) -> tuple[str | None, str]:
    """Resolve and validate scope from the immutable slot contract."""
    context = briefing.get("slot_context")
    context = context if isinstance(context, dict) else {}
    slot = str(
        context.get("scheduled_slot") or context.get("effective_slot") or briefing.get("slot") or ""
    ).strip()
    if not slot:
        return None, "scheduled_slot_missing"

    assessment = briefing.get("market_assessment")
    assessment = assessment if isinstance(assessment, dict) else {}
    raw_scope = briefing.get("market_scope_key")
    if not raw_scope:
        raw_scope = assessment.get("market_scope_key")
    if not raw_scope:
        raw_scope = briefing.get("market_scope") or assessment.get("market_scope")
    scope = str(raw_scope or "").strip().casefold()
    scope = _SCOPE_ALIASES.get(scope, scope)
    if scope not in _VALID_MARKET_SCOPES:
        return None, "scheduled_market_scope_missing_or_invalid"

    assessment_scope = str(
        assessment.get("market_scope_key") or assessment.get("market_scope") or ""
    ).strip().casefold()
    assessment_scope = _SCOPE_ALIASES.get(assessment_scope, assessment_scope)
    if assessment_scope and assessment_scope in _VALID_MARKET_SCOPES and assessment_scope != scope:
        return None, "scheduled_market_scope_mismatch"
    expected_scope = _ROUTINE_SLOT_SCOPE.get(slot)
    if expected_scope and scope != expected_scope:
        return None, "scheduled_market_scope_mismatch"
    if slot not in {*_ROUTINE_SLOT_SCOPE, "morning"}:
        return None, "scheduled_slot_not_supported"
    return scope, ""


def _briefing_evidence_reason(briefing: dict[str, Any]) -> str:
    """Return a stable, actionable reason when a briefing cannot be sent."""
    if briefing.get("scheduled_report") is True:
        _scope, scope_error = _scheduled_scope(briefing)
        if scope_error:
            return scope_error
        if str(briefing.get("data_gap_status") or "").casefold() == "unavailable":
            return "scheduled_market_data_unavailable"
        if briefing.get("digest_status") != "ready":
            return "scheduled_digest_not_ready"
        public_message = str(briefing.get("public_short_message") or "").strip()
        if not public_message:
            return "scheduled_public_summary_missing"
        if not is_valid_public_summary(public_message, source="scheduled_brief"):
            return "scheduled_public_summary_invalid"
        if not str(briefing.get("briefing_id") or "").strip():
            return "scheduled_briefing_identity_missing"
        if str(briefing.get("public_summary_reason") or "").strip():
            return str(briefing.get("public_summary_reason"))[:120]
        return ""
    assessment = briefing.get("market_assessment")
    if not isinstance(assessment, dict):
        return "market_assessment_missing"
    if str(assessment.get("confidence") or "").casefold() == "low":
        return "market_evidence_confidence_low"
    try:
        factor_count = int(assessment.get("factor_count") or 0)
    except (TypeError, ValueError):
        factor_count = 0
    dimensions = assessment.get("evidence_dimensions")
    if factor_count < 3:
        return "market_evidence_factor_count_insufficient"
    if not isinstance(dimensions, list) or len(dimensions) < 2:
        return "market_evidence_dimensions_insufficient"
    return ""


def _briefing_evidence_ready(briefing: dict[str, Any]) -> bool:
    return not _briefing_evidence_reason(briefing)


def _is_routine_market_report(briefing: dict[str, Any]) -> bool:
    return briefing.get("scheduled_report") is True and not _scheduled_scope(briefing)[1]


def _manual_resend_context(context: Any) -> bool:
    """Operator explicitly dispatched an anchor slot: gates do not apply.

    Automatic schedule runs keep every gate.  A manual explicit resend is
    the operator overriding a missed/blocked report, so quality, evidence,
    closed-market, comparison, budget, dedup and release gates are waived;
    only basic sanity (a message exists, Telegram configured) remains.
    """
    return isinstance(context, dict) and is_manual_explicit_resend(context)


def _scheduled_send_window(slot: str, context: dict[str, Any], now: datetime) -> tuple[bool, str]:
    """Require a scheduled send to remain inside its immutable market window."""
    slot_name = str(context.get("effective_slot") or slot or "").strip()
    slot_date = str(context.get("slot_date") or "").strip()
    raw_anchor = str(context.get("scheduled_for_at") or "").strip()
    try:
        if not slot_name or not slot_date or not raw_anchor:
            return False, "scheduled_anchor_missing"
        try:
            expected = fixed_scheduled_for(slot_name, slot_date)
        except ValueError:
            if not is_manual_explicit_resend(context):
                raise
            # Non-session date (Saturday us_premarket): identity is the
            # fixed clock anchor; declared anchor is still verified below.
            expected = fixed_clock_anchor(slot_name, slot_date)
        declared = datetime.fromisoformat(raw_anchor.replace("Z", "+00:00"))
        if declared.tzinfo is None or declared.utcoffset() is None:
            return False, "scheduled_anchor_invalid"
        declared = declared.astimezone(expected.tzinfo)
        if abs((declared - expected).total_seconds()) > 300:
            return False, "scheduled_anchor_mismatch"
        instant = now.astimezone(UTC)
        anchor_utc = expected.astimezone(UTC)
        if instant < anchor_utc - timedelta(minutes=5):
            if is_manual_explicit_resend(context):
                # Operator explicitly verifying/resending an anchor report
                # before its clock time (e.g. Saturday-morning post_close
                # check); identity above is verified, only the automatic
                # occurrence's window is waived.
                return True, "manual_explicit_resend_window"
            return False, "delivery_before_anchor"
        if slot_name == "us_premarket":
            try:
                market_open, _market_close = us_session_bounds(expected.astimezone(NEW_YORK).date())
                deadline = market_open.astimezone(UTC)
            except ValueError:
                if not is_manual_explicit_resend(context):
                    raise
                deadline = (expected + timedelta(minutes=30)).astimezone(UTC)
        else:
            deadline = (expected + timedelta(minutes=30)).astimezone(UTC)
        if instant >= deadline:
            if is_manual_explicit_resend(context):
                # Operator explicitly resending a missed anchor report;
                # identity above is verified, only the automatic
                # occurrence's window is waived.
                return True, "manual_explicit_resend_window"
            return False, "delivery_deadline_passed"
    except (TypeError, ValueError, OverflowError, OSError):
        return False, "scheduled_anchor_unverifiable"
    return True, "within_delivery_window"


def scheduled_send_window_remaining_seconds(
    slot: str, context: dict[str, Any], now: datetime,
) -> int:
    """Return the remaining immutable delivery window, or zero when closed.

    Recovery checks use this to ensure status polling never extends beyond the
    original slot's delivery deadline.  The final send still independently
    calls ``_scheduled_send_window`` immediately before contacting Telegram.

    Before the anchor (``delivery_before_anchor``) the remaining time until
    the deadline is still returned: early-triggered runs prepare and deploy
    Pages ahead of the anchor, and the artifact-read / deployment-recovery
    bounds must not block that deploy.  Callers clamp their timeouts, and
    the Telegram send itself remains held by ``_scheduled_send_window``.
    """
    allowed, reason = _scheduled_send_window(slot, context, now)
    if not allowed and reason != "delivery_before_anchor":
        return 0
    if reason == "manual_explicit_resend_window":
        # Bounded resend window from now, before or after the anchor;
        # callers clamp polling timeouts.
        return 30 * 60
    slot_name = str(context.get("effective_slot") or slot or "").strip()
    slot_date = str(context.get("slot_date") or "").strip()
    try:
        expected = fixed_scheduled_for(slot_name, slot_date)
    except ValueError:
        if not is_manual_explicit_resend(context):
            return 0
        expected = fixed_clock_anchor(slot_name, slot_date)
    if slot_name == "us_premarket":
        try:
            deadline, _market_close = us_session_bounds(expected.astimezone(NEW_YORK).date())
        except ValueError:
            if not is_manual_explicit_resend(context):
                return 0
            deadline = expected + timedelta(minutes=30)
    else:
        deadline = expected + timedelta(minutes=30)
    remaining = (deadline.astimezone(UTC) - now.astimezone(UTC)).total_seconds()
    if remaining <= 0 and is_manual_explicit_resend(context):
        # Bounded resend window from now; callers clamp polling timeouts.
        return 30 * 60
    return max(0, int(remaining))


def scheduled_delivery_deadline(
    slot: str, context: dict[str, Any], *, slot_key: str = "", now: datetime | None = None,
) -> datetime:
    """Return the immutable UTC deadline for the original scheduled anchor.

    An explicit manual resend after that deadline gets a bounded
    now+30m deadline instead, so snapshot staging does not expire
    before the resend can be delivered.
    """
    slot_name = str(context.get("effective_slot") or context.get("scheduled_slot") or slot or "").strip()
    slot_date = str(context.get("slot_date") or "").strip()
    if not slot_date:
        match = re.search(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)", slot_key)
        slot_date = match.group(1) if match else ""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    if not slot_date:
        # A missing slot date must not kill the report at the last mile.
        return current + timedelta(minutes=30)
    try:
        expected = fixed_scheduled_for(slot_name, slot_date)
        if slot_name == "us_premarket":
            deadline, _market_close = us_session_bounds(expected.astimezone(NEW_YORK).date())
        else:
            deadline = expected + timedelta(minutes=30)
    except (ValueError, OverflowError):
        if is_manual_explicit_resend(context):
            try:
                deadline = fixed_clock_anchor(slot_name, slot_date) + timedelta(minutes=30)
            except (ValueError, OverflowError):
                return current + timedelta(minutes=30)
        else:
            return current + timedelta(minutes=30)
    deadline = deadline.astimezone(UTC)
    if deadline <= current and is_manual_explicit_resend(context):
        return current + timedelta(minutes=30)
    return deadline


def _routine_report_required(briefing: dict[str, Any], obligation: str) -> bool:
    return (
        obligation in {"report_required", "holiday_notice_required"}
        and _is_routine_market_report(briefing)
        and _briefing_evidence_ready(briefing)
    )


def _briefing_delivery_event(snapshot: dict[str, Any], slot: str) -> dict[str, Any] | None:
    """Project either an eligible alert or the mandatory scheduled report."""
    briefing_value = snapshot.get("briefing")
    if not isinstance(briefing_value, dict):
        return None
    briefing = briefing_value
    decision_value = briefing.get("schedule_decision")
    decision = decision_value if isinstance(decision_value, dict) else {}
    routine_report = _routine_report_required(
        briefing, str(decision.get("delivery_obligation") or ""),
    )
    alert_eligible = briefing.get("notification_eligible") is True
    manual_resend = _manual_resend_context(briefing.get("slot_context"))
    if manual_resend:
        alert_eligible = True
    if (not alert_eligible and not routine_report) or (
        not manual_resend and not _briefing_evidence_ready(briefing)
    ):
        return None
    public_message = str(briefing.get("public_short_message") or "").strip()
    briefing_id = str(briefing.get("briefing_id") or "").strip()
    if not public_message or not briefing_id:
        return None
    primary = briefing.get("primary_theme")
    if not isinstance(primary, dict):
        themes = briefing.get("themes")
        primary = themes[0] if isinstance(themes, list) and themes and isinstance(themes[0], dict) else {}
    assessment_value = briefing.get("market_assessment")
    assessment: dict[str, Any] = assessment_value if isinstance(assessment_value, dict) else {}
    return {
        "kind": "market_briefing",
        "source_key": "scheduled_brief",
        "source": "PRStK 多來源市場判讀",
        "notification_id": briefing_id,
        "alert_id": briefing_id,
        "event_cluster_key": briefing_id,
        "observation_id": briefing.get("observation_id"),
        "public_short_message": public_message,
        "brief_title": public_message,
        "title": public_message,
        "event": primary.get("what_happened") or briefing.get("assessment_summary") or briefing.get("overview") or public_message,
        "why_important": primary.get("why_important"),
        "possible_linkage": primary.get("market_implication"),
        "stock_observation": primary.get("stock_observation"),
        "market_evidence": primary.get("quote_evidence") or briefing.get("quote_evidence") or [],
        "source_evidence": primary.get("source_evidence") or briefing.get("source_evidence") or [],
        "canonical_event_key": primary.get("canonical_event_key"),
        "briefing": briefing,
        "notification_status": "eligible" if alert_eligible else "routine_report",
        "alert_eligible": alert_eligible,
        "routine_report": routine_report,
        "slot": slot,
        "alert_lane": "scheduled_brief",
        "anchor_key": anchor_key(
            str((briefing.get("slot_context") or {}).get("scheduled_slot") or slot)
            if isinstance(briefing.get("slot_context"), dict) else slot,
            str(((briefing.get("slot_context") or {}).get("slot_date") if isinstance(briefing.get("slot_context"), dict) else "") or datetime.now().astimezone().date().isoformat()),
        ),
        "notification_key": briefing.get("notification_key"),
        "decision_fingerprint": briefing.get("decision_fingerprint"),
        "evidence_fingerprint": briefing.get("evidence_fingerprint"),
        "market_scope": assessment.get("market_scope"),
        "material_changes": briefing.get("material_changes") or [],
        "delivery_eligible": briefing.get("delivery_eligible", True),
        "suppression_reason": briefing.get("suppression_reason") or "",
        "delivery_policy": "scheduled_anchor",
    }


def _write_decision_output(
    values: dict[str, Any],
    *,
    event: dict[str, Any] | None = None,
    notification_status: str = "not_attempted",
    notification_reason: str = "",
    notification_expected: bool | None = None,
    delivered_count: int | None = None,
    failed_count: int | None = None,
    last_telegram_attempt_at: str | None = None,
    last_receipt_status: str | None = None,
) -> None:
    """Write workflow outputs and a matching safe Actions summary."""
    summary = decision_summary(
        event=event,
        scan_status="completed",
        notification_expected=notification_expected if notification_expected is not None else bool(event),
        notification_status=notification_status,
        notification_reason=notification_reason,
        delivered_count=delivered_count,
        failed_count=failed_count,
        last_telegram_attempt_at=last_telegram_attempt_at,
        last_receipt_status=last_receipt_status or notification_status,
    )
    workflow_summary = {
        key: ("true" if value is True else "false" if value is False else "" if value is None else value)
        for key, value in summary.items()
    }
    _write_output({**workflow_summary, **values})
    write_summary("Scheduled brief notification decision", summary)


def _railway_observations_configured() -> bool:
    """Return whether the optional sanitized Railway ingress is configured."""
    return bool(
        os.getenv("RAILWAY_OBSERVATIONS_URL", "").strip()
        or os.getenv("RAILWAY_STATUS_URL", "").strip()
        or delivery_shared_secret()
    )


def _merge_external_observations(
    local_rows: list[dict],
    remote_rows: list[dict],
) -> list[dict]:
    """Merge remote reviewed rows over local fallback rows by observation ID."""
    merged: dict[str, dict] = {}
    for row in [*local_rows, *remote_rows]:
        if not isinstance(row, dict):
            continue
        key = str(row.get("observation_id") or "").strip()
        if key:
            merged[key] = row
    return list(merged.values())


def _creator_records_path() -> Path | None:
    """Resolve an external, public-safe Creator records file.

    The checked-in default contains only reviewed public observations.  It is
    deliberately outside the Pages tree and travels through the same privacy
    boundary as an operator-provided ingress file.
    """
    configured = os.getenv("CREATOR_RECORDS_PATH", "").strip()
    candidate = Path(configured).expanduser() if configured else _DEFAULT_CREATOR_RECORDS_PATH
    path = candidate.resolve()
    public_root = (Path.cwd() / "site").resolve()
    if path.is_relative_to(public_root) or not path.is_file():
        return None
    return path


def _creator_records_from_observations(rows: list[dict]) -> list[dict]:
    """Project Railway's reviewed Creator observations into release records."""
    records: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("public_safe"):
            continue
        provider = str(row.get("content_origin") or row.get("source") or "").strip().casefold()
        if provider not in creator_ids(enabled_only=True):
            continue
        key = str(row.get("episode_key") or row.get("observation_id") or "").strip()
        if not key or key in seen or str(row.get("parse_status") or "normalized").casefold() in {"parse_failed", "unsupported_template", "invalid_source", "duplicate", "retired_source_suppressed"}:
            continue
        record = dict(row)
        record.setdefault("creator_id", provider)
        record.setdefault("content_origin", provider)
        record.setdefault("episode_key", key)
        record["public_safe"] = True
        seen.add(key)
        records.append(record)
    return records


def _load_creator_records(extra_rows: list[dict] | None = None) -> list[dict]:
    """Load only the optional sanitized creator input outside the Pages tree."""
    path = _creator_records_path()
    safe_records: list[dict] = []
    blocked_states = {"parse_failed", "unsupported_template", "invalid_source", "duplicate", "retired_source_suppressed"}
    private_fields = {"body", "raw_body", "local_path", "private_url", "attachments", "data"}
    if path is not None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            payload = []
        if isinstance(payload, dict):
            payload = payload.get("records")
        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue
                if any(item.get(field) not in (None, "", [], {}) for field in private_fields):
                    continue
                if str(item.get("parse_status") or "").strip() in blocked_states:
                    continue
                provider = str(item.get("content_origin") or item.get("source") or "").strip().casefold()
                if provider not in creator_ids(enabled_only=True):
                    continue
                safe_records.append(item)
    combined = [*safe_records, *(_creator_records_from_observations(extra_rows or []))]
    deduped: dict[str, dict] = {}
    for index, item in enumerate(combined):
        key = str(item.get("episode_key") or item.get("observation_id") or "").strip()
        # Historical sanitized fixtures predate episode_key.  Preserve them
        # for backward compatibility while still making duplicate merging
        # deterministic within one refresh.
        deduped[key or f"legacy:{index}"] = item
    return list(deduped.values())


def _creator_input_failures() -> dict[str, str]:
    """Classify configured input failures without exposing paths or payloads."""
    configured = bool(os.getenv("CREATOR_RECORDS_PATH", "").strip()) or _DEFAULT_CREATOR_RECORDS_PATH.is_file()
    if not configured or os.getenv("CREATOR_NOTIFICATION_ENABLED", "").strip().lower() != "true":
        return {}
    path = _creator_records_path()
    if path is None:
        return {provider: "creator_records_unavailable" for provider in creator_ids(enabled_only=True)}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {provider: "creator_records_parse_failed" for provider in creator_ids(enabled_only=True)}
    if isinstance(payload, dict):
        payload = payload.get("records")
    if not isinstance(payload, list):
        return {provider: "creator_records_invalid_shape" for provider in creator_ids(enabled_only=True)}
    blocked_states = {"parse_failed", "unsupported_template", "invalid_source", "duplicate"}
    private_fields = {"body", "raw_body", "local_path", "private_url", "attachments", "data"}
    failures: dict[str, str] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        provider = str(item.get("content_origin") or item.get("source") or "").strip().lower()
        if provider not in creator_ids(enabled_only=True):
            continue
        if str(item.get("parse_status") or "").strip().lower() in blocked_states:
            failures[provider] = "creator_records_parse_failed"
        elif any(item.get(field) not in (None, "", [], {}) for field in private_fields):
            failures[provider] = "creator_records_private_fields"
    return failures


def _financialjuice_delivery_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten durable FJ receipts for recipient-level replay protection.

    The general event ledger stores one delivery row per event.  FinancialJuice
    additionally needs to know which individual recipients already succeeded,
    so the FJ adapter persists a redacted ``delivery_receipts`` list inside
    that row and this boundary projects it back to the adapter's contract.
    Legacy rows without the nested list remain valid and simply have no FJ
    recipient history to replay.
    """
    flattened: list[dict[str, Any]] = []
    for row in history:
        if not isinstance(row, dict):
            continue
        receipts = row.get("delivery_receipts")
        if isinstance(receipts, list):
            for receipt in receipts:
                if not isinstance(receipt, dict):
                    continue
                flattened.append({
                    "notification_key": receipt.get("notification_key") or row.get("notification_key"),
                    "recipient_hash": receipt.get("recipient_hash") or receipt.get("chat_id_hash"),
                    "delivery_status": receipt.get("delivery_status") or receipt.get("status"),
                })
        elif row.get("notification_key") and row.get("recipient_hash"):
            flattened.append({
                "notification_key": row.get("notification_key"),
                "recipient_hash": row.get("recipient_hash"),
                "delivery_status": row.get("delivery_status") or row.get("status"),
            })
    return flattened


def _select_scheduled_candidate(
    snapshot: dict[str, Any],
    slot: str,
    ledger: EventLedger,
    *,
    release_alert_ids: set[str] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """Select the first sendable candidate without letting one suppression starve the slot."""
    excluded: set[str] = set()
    last_reason = "no_eligible_candidate"
    for _ in range(32):
        try:
            event = _pick_event(snapshot, slot, excluded_event_keys=excluded)
        except TypeError:
            # Preserve compatibility with narrow test/adapter doubles that
            # implement the pre-queue two-argument selector.
            event = _pick_event(snapshot, slot)
        if not isinstance(event, dict):
            break
        fj_priority = is_financialjuice_priority_event(event)
        identity = notification_key_for_event(event)
        if not identity:
            last_reason = "notification_key_missing"
            identity = str(
                event.get("notification_id")
                or event.get("event_key")
                or event.get("item_id")
                or event.get("observation_id")
                or f"invalid-{len(excluded)}"
            ).strip()
            excluded.add(identity)
            continue
        if release_alert_ids is not None:
            alert_id = str(
                event.get("notification_id")
                or event.get("alert_id")
                or event.get("event_cluster_key")
                or event.get("event_key")
                or event.get("item_id")
                or ""
            ).strip()
            if not alert_id or alert_id not in release_alert_ids:
                last_reason = "alert_artifact_missing"
                if hasattr(ledger, "record_decision"):
                    ledger.record_decision(event, {
                        "allowed": False, "status": "suppressed", "reason": last_reason,
                    })
                    ledger.save()
                excluded.add(identity)
                continue
        if event.get("alert_eligible") is False:
            reasons = event.get("quality_reasons") or event.get("suppression_reasons") or event.get("notification_reasons") or []
            last_reason = str(next((item for item in reasons if str(item).strip()), "quality_gate_blocked"))
            if hasattr(ledger, "record_decision"):
                ledger.record_decision(event, {"allowed": False, "status": "suppressed", "reason": last_reason})
                ledger.save()
            excluded.add(identity)
            continue
        if hasattr(ledger, "theme_decision") and not fj_priority:
            claim_state = getattr(ledger, "delivery_claims", {}).get(identity, {})
            claim_status = str(claim_state.get("status") or "")
            if claim_status == "delivered":
                last_reason = "already_delivered"
                excluded.add(identity)
                continue
            if claim_status in {"in_flight", "uncertain"}:
                last_reason = f"notification_{claim_status}"
                excluded.add(identity)
                continue
            if claim_status != "retryable":
                theme = ledger.theme_decision(event)
                ledger.save()
                if not theme.get("allowed", False):
                    last_reason = str(theme.get("reason") or "same_theme_unchanged")
                    excluded.add(identity)
                    continue
        source = str(event.get("source_key") or event.get("source") or "").strip().casefold()
        if source == "financialjuice" and not fj_priority:
            last_reason = "vendor_priority_not_eligible"
            if hasattr(ledger, "record_decision"):
                ledger.record_decision(event, {"allowed": False, "status": "suppressed", "reason": last_reason})
                ledger.save()
            excluded.add(identity)
            continue
        if source == "financialjuice":
            text = financialjuice_caption(event)
        else:
            text = build_brief(snapshot, slot)
        if content_is_incomplete(event, text) or (
            source == "financialjuice" and not is_valid_public_summary(text, source="financialjuice")
        ):
            last_reason = "content_incomplete"
            if hasattr(ledger, "record_decision"):
                ledger.record_decision(event, {"allowed": False, "status": "suppressed", "reason": last_reason})
                ledger.save()
            excluded.add(identity)
            continue
        budget = (
            {"allowed": True, "reason": "fj_priority_independent", "event_key": identity}
            if fj_priority
            else decide_alert_budget(event, ledger.delivery_history())
        )
        if not budget.get("allowed", False):
            last_reason = str(budget.get("reason") or "alert_budget_suppressed")
            if hasattr(ledger, "record_decision"):
                ledger.record_decision(event, {**budget, "status": "suppressed", "reason": last_reason})
                ledger.save()
            excluded.add(identity)
            continue
        return event, budget, "candidate_ready"
    return None, {"allowed": True, "reason": last_reason, "event_key": ""}, last_reason


def _release_alert_ids(manifest_path: Path, manifest: dict[str, Any]) -> set[str] | None:
    """Return alert identities proven present in the release-bound index."""
    paths = manifest.get("artifact_paths")
    index_name = "alert-index.json"
    relative = paths.get(index_name) if isinstance(paths, dict) else None
    if not isinstance(relative, str) or not relative.strip():
        # Minimal adapter doubles and releases without event artifacts do not
        # advertise an alert index.  The real release gate always includes it
        # whenever event delivery is possible.
        return None
    site_root = manifest_path.parent.parent if manifest_path.parent.name == "data" else manifest_path.parent
    path = site_root / relative
    try:
        index = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return set()
    if not isinstance(index, dict) or not isinstance(index.get("alerts"), list):
        return set()
    release_id = str(manifest.get("release_id") or "")
    snapshot_id = str(manifest.get("market_snapshot_id") or "")
    return {
        str(row.get("notification_id") or "").strip()
        for row in index["alerts"]
        if isinstance(row, dict)
        and str(row.get("release_id") or "") == release_id
        and str(row.get("snapshot_id") or snapshot_id) == snapshot_id
        and str(row.get("notification_id") or "").strip()
    }


# User decision 2026-12-22: on these two Taiwan/US market holidays the
# morning report still sends (labelled closed), while the other scheduled
# reports pause for the day instead of sending a holiday notice.
HOLIDAY_REPORTS_PAUSED_DATES = frozenset({"2026-12-25", "2027-01-01"})
HOLIDAY_REPORTS_PAUSED_SLOTS = frozenset({"pre_open", "post_close", "us_premarket"})
HOLIDAY_REPORTS_PAUSED_REASON = "holiday_reports_paused_publish_only"


def _closed_market_slot_context(
    snapshot: dict[str, Any], slot: str, context: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Apply the fixed Taiwan holiday policy after market status is known."""
    if not isinstance(context, dict) or str(context.get("delivery_intent") or "").strip() != "notify_candidate":
        return context
    if (
        slot in HOLIDAY_REPORTS_PAUSED_SLOTS
        and str(context.get("slot_date") or "").strip() in HOLIDAY_REPORTS_PAUSED_DATES
    ):
        return {
            **context,
            "delivery_intent": "publish_only",
            "holiday_notice_required": False,
            "suppression_reason": HOLIDAY_REPORTS_PAUSED_REASON,
            "resolution_reason": HOLIDAY_REPORTS_PAUSED_REASON,
        }
    market_key = "us" if slot == "us_premarket" else "taiwan" if slot in {"pre_open", "post_close"} else ""
    if not market_key:
        return context
    markets_value = snapshot.get("markets")
    markets: dict[str, Any] = markets_value if isinstance(markets_value, dict) else {}
    status = markets.get(market_key) if isinstance(markets, dict) else None
    slot_date = str(context.get("slot_date") or "").strip()
    weekend = False
    try:
        weekend = datetime.fromisoformat(slot_date).date().weekday() >= 5
    except ValueError:
        pass
    if weekend:
        return {
            **context,
            "delivery_intent": "publish_only",
            "suppression_reason": "closed_market_weekend_publish_only",
            "resolution_reason": "closed_market_weekend_publish_only",
        }
    if slot in {"pre_open", "post_close"}:
        cash = status
        futures = status
        if isinstance(markets, dict):
            cash = markets.get("taiwan_cash") or status
            futures = markets.get("taiwan_futures")
        if not isinstance(cash, dict) or not isinstance(futures, dict):
            return {
                **context,
                "delivery_intent": "publish_only",
                "suppression_reason": "market_calendar_unverified",
                "resolution_reason": "market_calendar_unverified",
            }
        components = (cash, futures)
        if any(
            not isinstance(value.get("is_trading_day"), bool)
            or str(value.get("calendar_status") or "") not in {"confirmed_open", "confirmed_closed"}
            or not str(value.get("calendar") or "").strip()
            for value in components
        ):
            return {
                **context,
                "delivery_intent": "publish_only",
                "suppression_reason": "market_calendar_unverified",
                "resolution_reason": "market_calendar_unverified",
            }
        states = [cash["is_trading_day"], futures["is_trading_day"]]
        if states == [False, False]:
            if slot == "post_close":
                return {
                    **context,
                    "delivery_intent": "publish_only",
                    "suppression_reason": "closed_market_publish_only",
                    "resolution_reason": "closed_market_publish_only",
                }
            return {
                **context,
                "holiday_notice_required": True,
                "resolution_reason": "taiwan_holiday_notice_required",
            }
        if states[0] != states[1]:
            return {**context, "resolution_reason": "taiwan_market_calendar_split"}
        return context
    if not isinstance(status, dict) or not isinstance(status.get("is_trading_day"), bool):
        return {
            **context,
            "delivery_intent": "publish_only",
            "suppression_reason": "market_calendar_unavailable",
            "resolution_reason": "market_calendar_unavailable",
        }
    if status.get("is_trading_day") is True:
        return context
    return {
        **context,
        "delivery_intent": "publish_only",
        "suppression_reason": "closed_market_publish_only",
        "resolution_reason": "closed_market_publish_only",
    }


def _resolve_delivery_obligation(
    snapshot: dict[str, Any],
    slot: str,
    context: dict[str, Any] | None,
    *,
    notification_requested: bool | None,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Resolve the one post-prepare notification obligation used by all gates."""
    ctx = context if isinstance(context, dict) else {}
    reason = str(ctx.get("resolution_reason") or ctx.get("suppression_reason") or "")
    if notification_requested is False:
        return "expected_skip", "manual_notification_opt_in_required", []
    if str(ctx.get("contract_status") or "") == "invalid":
        return "blocked", reason or "invalid_schedule_context", []
    if _manual_resend_context(ctx):
        # Operator explicitly dispatched this anchor slot with notify on:
        # weekend/holiday closed-market publish-only, late windows and
        # calendar verification must not suppress the resend (prepare
        # already waives them; without this the obligation still reported
        # expected_skip/notification_expected=false, so the workflow
        # skipped Deploy Pages and never sent). Automatic runs and
        # notify=false (handled above) keep every gate.
        return "report_required", "manual_explicit_resend", []
    if reason == "holiday_notice_calendar_unverifiable":
        return "blocked", reason, []
    if reason.startswith(("late_schedule", "late_dispatch")) or str(ctx.get("delivery_intent") or "") == "publish_only" and "late" in reason:
        return "late_publish_only", reason or "late_schedule_publish_only", []

    raw_date = str(ctx.get("slot_date") or "").strip()
    try:
        slot_day = datetime.fromisoformat(raw_date).date()
    except ValueError:
        return "blocked", "slot_date_unverifiable", []
    if slot_day.weekday() >= 5 and slot in {"pre_open", "post_close", "us_premarket"}:
        return "expected_skip", "closed_market_weekend_publish_only", []
    if slot in HOLIDAY_REPORTS_PAUSED_SLOTS and slot_day.isoformat() in HOLIDAY_REPORTS_PAUSED_DATES:
        return "expected_skip", HOLIDAY_REPORTS_PAUSED_REASON, []
    markets_value = snapshot.get("markets")
    markets: dict[str, Any] = markets_value if isinstance(markets_value, dict) else {}
    states: list[dict[str, Any]] = []
    if slot == "us_premarket":
        status = markets.get("us")
        if (
            not isinstance(status, dict)
            or not isinstance(status.get("is_trading_day"), bool)
            or str(status.get("calendar_status") or "")
            not in {"confirmed_open", "confirmed_closed"}
            or not str(status.get("calendar") or "").strip()
        ):
            return "blocked", "market_calendar_unverified", states
        states.append({
            "market": "us_equities",
            "is_trading_day": status["is_trading_day"],
            "calendar": str(status.get("calendar") or "unknown"),
            "calendar_status": str(status.get("calendar_status") or "unknown"),
            "calendar_basis": str(status.get("calendar_basis") or status.get("calendar") or "unknown"),
            "next_trading_date": str(status.get("next_trading_date") or ""),
        })
        if not status["is_trading_day"]:
            return "expected_skip", "us_market_closed_publish_only", states
        # The slot resolver marks a US premarket run publish-only once the
        # fixed 09:00 New York anchor has passed its 30-minute delivery
        # window. A trading-day calendar alone must not turn that expired
        # slot back into a required report.
        if str(ctx.get("delivery_intent") or "") != "notify_candidate":
            return "late_publish_only", "us_premarket_delivery_window_expired", states
        return "report_required", "routine_market_report", states
    if slot in {"morning", "pre_open", "post_close"}:
        cash = markets.get("taiwan_cash") or markets.get("taiwan")
        futures = markets.get("taiwan_futures")
        for name, value in (("taiwan_cash", cash), ("taiwan_index_futures_day", futures)):
            if not isinstance(value, dict) or not isinstance(value.get("is_trading_day"), bool):
                return "blocked", "market_calendar_unavailable", states
            calendar_status = str(value.get("calendar_status") or "")
            if (
                calendar_status not in {"confirmed_open", "confirmed_closed"}
                or not str(value.get("calendar") or "").strip()
            ):
                return "blocked", "market_calendar_unverified", states
            calendar_provider = str(value.get("calendar_provider") or "").strip()
            states.append({
                "market": name,
                "is_trading_day": value["is_trading_day"],
                "calendar": str(value.get("calendar") or "unknown"),
                "calendar_provider": calendar_provider,
                "calendar_status": str(value.get("calendar_status") or "unknown"),
                "calendar_basis": str(value.get("calendar_basis") or value.get("calendar") or "unknown"),
                "next_trading_date": str(value.get("next_trading_date") or ""),
                "calendar_version": str(value.get("calendar_version") or ""),
                "calendar_coverage_start": str(value.get("calendar_coverage_start") or ""),
                "calendar_coverage_end": str(value.get("calendar_coverage_end") or ""),
                "calendar_source_urls": list(value.get("calendar_source_urls") or []),
                "calendar_source_published_on": list(value.get("calendar_source_published_on") or []),
                "calendar_source_document": str(value.get("calendar_source_document") or ""),
                "calendar_verified_on": str(value.get("calendar_verified_on") or ""),
            })
        cash_provider = str((cash or {}).get("calendar_provider") or "").strip().casefold()
        cash_calendar = str((cash or {}).get("calendar") or "").strip().casefold()
        futures_provider = str((futures or {}).get("calendar_provider") or "").strip().upper()
        futures_calendar = str((futures or {}).get("calendar") or "").strip().upper()
        futures_sources = (futures or {}).get("calendar_source_urls")
        if (
            cash_provider != "pandas_market_calendars"
            or cash_calendar != "xtai"
            or (cash_provider, cash_calendar) == (futures_provider.casefold(), futures_calendar.casefold())
        ):
            return "blocked", "market_calendars_not_independent", states
        try:
            coverage_start = datetime.fromisoformat(
                str((futures or {}).get("calendar_coverage_start") or "")
            ).date()
            coverage_end = datetime.fromisoformat(
                str((futures or {}).get("calendar_coverage_end") or "")
            ).date()
        except ValueError:
            return "blocked", "taifex_calendar_unverified", states
        if (
            futures_provider != "TAIFEX"
            or futures_calendar != "TAIFEX"
            or str((futures or {}).get("calendar_version") or "") != f"TAIFEX-{slot_day.year}"
            or coverage_start.year != slot_day.year
            or coverage_end.year != slot_day.year
            or coverage_start > slot_day
            or coverage_end < slot_day
            or not isinstance(futures_sources, list)
            or not futures_sources
            or any(not str(url).startswith("https://www.taifex.com.tw/") for url in futures_sources)
            or not str((futures or {}).get("calendar_source_document") or "").strip()
        ):
            return "blocked", "taifex_calendar_unverified", states
        source_publication_dates = (futures or {}).get("calendar_source_published_on")
        if not isinstance(source_publication_dates, list) or len(source_publication_dates) != len(futures_sources):
            return "blocked", "taifex_calendar_unverified", states
        try:
            for published_on in source_publication_dates:
                datetime.fromisoformat(str(published_on)).date()
            datetime.fromisoformat(str((futures or {}).get("calendar_verified_on") or "")).date()
        except ValueError:
            return "blocked", "taifex_calendar_unverified", states
        if slot == "morning":
            return "report_required", "routine_morning_report", states
        cash_open = states[0]["is_trading_day"]
        futures_open = states[1]["is_trading_day"]
        if slot == "pre_open" and not cash_open and not futures_open:
            next_dates = [
                str(value.get("next_trading_date") or "")
                for value in (cash, futures)
                if isinstance(value, dict)
            ]
            if not all(next_dates) or len(set(next_dates)) != 1:
                return "blocked", "next_trading_date_unverifiable", states
            try:
                next_day = datetime.fromisoformat(next_dates[0]).date()
            except ValueError:
                return "blocked", "next_trading_date_unverifiable", states
            if next_day <= slot_day:
                return "blocked", "next_trading_date_unverifiable", states
            if any(
                not str(value.get("calendar_basis") or value.get("calendar") or "").strip()
                for value in (cash, futures)
                if isinstance(value, dict)
            ):
                return "blocked", "holiday_calendar_basis_unverifiable", states
            return "holiday_notice_required", "taiwan_exchange_holiday", states
        if slot == "post_close" and not cash_open and not futures_open:
            return "expected_skip", "closed_market_publish_only", states
        return "report_required", "routine_market_report", states

    if str(ctx.get("delivery_intent") or "") != "notify_candidate":
        return "expected_skip", reason or "delivery_not_requested", states
    return "report_required", "routine_market_report", states


def _load_schedule_decision_history(snapshot_path: Path) -> list[dict[str, Any]]:
    """Load only the bounded, public decision trail from the prior release."""
    try:
        previous = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    rows = previous.get("scheduled_decision_history") if isinstance(previous, dict) else None
    if not isinstance(rows, list):
        return []
    return [dict(row) for row in rows[-7:] if isinstance(row, dict)]


def _schedule_decision_category(
    context: dict[str, Any] | None,
    *,
    briefing: dict[str, Any],
    decision_event: dict[str, Any] | None,
    delivery_eligible: bool,
    comparison_reason: str,
    notification_requested: bool | None = None,
) -> tuple[str, str]:
    """Map a run to an auditable operational outcome."""
    ctx = context or {}
    contract_status = str(ctx.get("contract_status") or "").strip()
    if contract_status == "invalid":
        reason = str(ctx.get("resolution_reason") or "invalid_schedule_context")
        return "contract_error", reason
    context_suppression = str(ctx.get("suppression_reason") or "").strip()
    context_reason = context_suppression
    if (
        not context_reason
        and str(ctx.get("delivery_intent") or "").strip() != "notify_candidate"
    ):
        context_reason = str(ctx.get("resolution_reason") or "").strip()
    if notification_requested is False and not context_suppression and (
        str(ctx.get("delivery_intent") or "notify_candidate").strip()
        == "notify_candidate"
    ):
        return "not_requested", "manual_notification_opt_in_required"
    reason = str(
        ctx.get("suppression_reason")
        or comparison_reason
        or briefing.get("notification_reason")
        or ""
    ).strip()
    if reason.startswith("closed_market"):
        return "market_closed", reason
    if reason.startswith("late_schedule") or reason.startswith("late_dispatch"):
        return "late_schedule", reason
    if reason in {"insufficient_market_evidence", "data_insufficient", "no_eligible_candidate"}:
        return "data_insufficient", reason
    if delivery_eligible and decision_event is not None:
        return "notification_candidate", "candidate_ready"
    if reason == "anchor_already_delivered":
        return "already_delivered", reason
    if reason in {"same_decision_unchanged", "no_material_change"}:
        return "no_material_change", reason
    if not decision_event:
        return "data_insufficient", reason or "no_eligible_candidate"
    return "suppressed", reason or "notification_not_eligible"


def _attach_schedule_decision(
    snapshot: dict[str, Any],
    *,
    snapshot_path: Path,
    slot: str,
    context: dict[str, Any] | None,
    production_started_at: str,
    completed_at: str,
    decision_event: dict[str, Any] | None,
    briefing: dict[str, Any],
    comparison_notification_key: str = "",
    material_changes: list[Any] | None = None,
    delivery_eligible: bool = False,
    comparison_reason: str = "",
    production_status: str = "ready",
    notification_requested: bool | None = None,
    delivery_policy: str = "scheduled_anchor",
) -> dict[str, Any]:
    """Persist the latest anchor production/notification decision in Pages."""
    ctx = context if isinstance(context, dict) else {}
    manual_resend = _manual_resend_context(ctx) and notification_requested is not False
    delivery_obligation, obligation_reason, market_calendar_states = _resolve_delivery_obligation(
        snapshot, slot, ctx, notification_requested=notification_requested,
    )
    status, reason = _schedule_decision_category(
        ctx,
        briefing=briefing,
        decision_event=decision_event,
        delivery_eligible=delivery_eligible,
        comparison_reason=comparison_reason,
        notification_requested=notification_requested,
    )
    if not manual_resend and delivery_obligation == "blocked":
        status, reason = "blocked", obligation_reason
    elif delivery_obligation == "holiday_notice_required":
        status, reason = "notification_candidate", obligation_reason
    elif delivery_obligation == "expected_skip":
        if obligation_reason == "manual_notification_opt_in_required":
            status, reason = "not_requested", obligation_reason
        else:
            status, reason = (
                "market_closed"
                if "closed_market" in obligation_reason or "taiwan_exchange_holiday" in obligation_reason
                else "suppressed",
                obligation_reason,
            )
    elif delivery_obligation == "late_publish_only":
        status, reason = "late_schedule", obligation_reason
    row: dict[str, Any] = {
        "anchor_key": anchor_key(
            str(ctx.get("scheduled_slot") or slot),
            str(ctx.get("slot_date") or datetime.now().astimezone().date().isoformat()),
        ),
        "scheduled_slot": str(ctx.get("scheduled_slot") or slot),
        "effective_market_phase": str(ctx.get("effective_market_phase") or ctx.get("effective_slot") or slot),
        "slot_date": str(ctx.get("slot_date") or ""),
        "scheduled_for_at": str(ctx.get("scheduled_for_at") or ""),
        "run_created_at": str(ctx.get("run_created_at") or ""),
        "dispatch_unix": str(ctx.get("dispatch_unix") or ""),
        "dispatch_trace_id": str(ctx.get("dispatch_trace_id") or ""),
        "arrival_at": str(ctx.get("arrival_at") or ctx.get("run_started_at") or ""),
        "run_started_at": str(ctx.get("run_started_at") or production_started_at),
        "production_started_at": production_started_at,
        "completed_at": completed_at,
        "delay_seconds": int(str(ctx.get("delay_seconds") or "0")),
        "trigger_kind": str(ctx.get("trigger_kind") or "unknown"),
        "schedule_contract_version": str(ctx.get("schedule_contract_version") or ""),
        "time_zone": str(ctx.get("time_zone") or ""),
        "contract_status": str(ctx.get("contract_status") or "unknown"),
        "production_status": production_status,
        "comparison_notification_key": comparison_notification_key,
        "material_changes": list(material_changes or []),
        "delivery_eligible": bool(delivery_eligible),
        "delivery_obligation": delivery_obligation,
        "obligation_reason": obligation_reason,
        "notification_expected": delivery_obligation in {"report_required", "holiday_notice_required"},
        "market_calendar_states": market_calendar_states,
        "notification_requested": notification_requested,
        "delivery_policy": delivery_policy,
        "notification_status": status,
        "suppression_reason": reason if status != "notification_candidate" else "",
        "decision_fingerprint": str(briefing.get("decision_fingerprint") or ""),
        "evidence_fingerprint": str(briefing.get("evidence_fingerprint") or ""),
    }
    history = [*_load_schedule_decision_history(snapshot_path), row]
    history = history[-8:]
    snapshot["scheduled_decision_history"] = history
    morning = snapshot.get("briefing", {}).get("morning_analysis")
    if isinstance(morning, dict):
        system = morning.get("system_analysis")
        if not isinstance(system, dict):
            system = {}
            morning["system_analysis"] = system
        system["schedule_decisions"] = history
    snapshot.setdefault("briefing", {})["schedule_decision"] = row
    return row


def prepare(
    slot: str,
    snapshot_path: Path,
    *,
    slot_context: dict[str, Any] | None = None,
    notification_requested: bool | None = None,
    official_close_overrides: dict[str, Any] | None = None,
) -> dict:
    """Create the exact snapshot that will later be deployed and delivered."""
    production_started_at = datetime.now(UTC).isoformat()
    mark_prepare_phase("snapshot_start")
    try:
        snapshot = (
            build_market_snapshot(official_close_overrides=official_close_overrides)
            if official_close_overrides is not None
            else build_market_snapshot()
        )
    except Exception as exc:
        error_type = type(exc).__name__
        _write_decision_output(
            {
                "prepared": "false",
                "sent": "false",
                "delivery_obligation": "blocked",
                "obligation_reason": "market_snapshot_unavailable",
                "source_health_status": "failed",
                "source_health_error_type": error_type,
            },
            notification_status="blocked",
            notification_reason="market_snapshot_unavailable",
            notification_expected=False,
        )
        raise RuntimeError(f"market_snapshot_unavailable:{error_type}") from exc
    mark_prepare_phase("external_observations")
    external_path = external_observations_path()
    local_observations, local_rejected = load_external_observations(external_path)
    remote_observations: list[dict] = []
    remote_health: dict[str, Any] = {}
    if _railway_observations_configured():
        remote_observations, remote_health = load_railway_observations()
    all_external_observations = _merge_external_observations(local_observations, remote_observations)
    mark_prepare_phase("external_projection_validation")
    # All sanitized external rows belong to the release-bound observation
    # lineage.  FinancialJuice rows feed the market-event lane; Creator rows
    # remain in the attributed-content lane and must not be counted as FJ
    # market evidence or shown under the FJ source-health label.  Keeping the
    # complete set on the snapshot is important: the release manifest must
    # prove that the same reviewed observations returned by Railway reached
    # Pages, not only the subset used by one classifier.
    creator_records = _load_creator_records(all_external_observations)
    financialjuice_observations = [
        row for row in all_external_observations
        if str(row.get("content_origin") or row.get("source") or "").strip().casefold() == "financialjuice"
    ]
    # Project FinancialJuice into the same release-bound event lane as other
    # public events.  The vendor score is kept separate from PRStK risk and
    # every non-send decision remains visible to Mini App/audit consumers.
    existing_events = ((snapshot.get("events") or {}).get("items") or []) if isinstance(snapshot.get("events"), dict) else []
    fj_projection = project_financialjuice_priority(
        financialjuice_observations, existing_events=existing_events, market_snapshot=snapshot,
    )
    if not isinstance(snapshot.get("events"), dict):
        snapshot["events"] = {"items": []}
    existing_events = snapshot["events"].get("items")
    snapshot["events"]["items"] = replace_financialjuice_event_lane(
        existing_events if isinstance(existing_events, list) else [],
        fj_projection["events"],
    )
    snapshot["financialjuice_priority_decisions"] = fj_projection["decisions"]
    snapshot["financialjuice_priority_events"] = [
        event for event in fj_projection["events"] if event.get("notification_status") == "eligible"
    ]
    snapshot["financialjuice_observations"] = bind_financialjuice_semantic_views(
        financialjuice_observations, fj_projection["events"],
    )
    # Keep the direct alert projector fail-closed, but quarantine explicitly
    # non-public FJ rows before they can abort the core scheduled release.
    fj_boundary = apply_financialjuice_release_boundary(snapshot)
    snapshot["financialjuice_release_boundary"] = fj_boundary
    # Persist the contract result in the same release snapshot and stop before
    # publication if a qualifying FJ item is no longer aligned with its
    # decision/event lineage.  This prevents a partial or hand-edited bundle
    # from reaching Pages or the Telegram gate.
    financialjuice_contract = validate_financialjuice_release(snapshot)
    snapshot["financialjuice_release_contract"] = financialjuice_contract
    financialjuice_contract.update(fj_boundary)
    if not financialjuice_contract["ok"] or fj_boundary["fatal_alert_contract_errors"]:
        _write_decision_output({
            "prepared": "false",
            "sent": "false",
            "delivery_obligation": "blocked",
            "obligation_reason": "financialjuice_release_contract_blocked",
            "notification_expected": "false",
            "reason": "financialjuice_release_contract_blocked",
            "financialjuice_release_status": "invalid",
            "quarantined_alert_count": fj_boundary["quarantined_alert_count"],
            "quarantined_alert_reasons": ",".join(fj_boundary["quarantined_alert_reasons"]),
            "financialjuice_contract_errors": ";".join(
                [*financialjuice_contract["errors"], *fj_boundary["fatal_alert_contract_errors"]]
            ),
        }, notification_status="blocked", notification_reason="financialjuice_release_contract_blocked")
        return snapshot
    remote_rejected = remote_health.get("rejected_count")
    external_rejected = local_rejected + (int(remote_rejected) if isinstance(remote_rejected, (int, str, float)) else 0)
    snapshot["external_observations"] = public_financialjuice_observations(
        all_external_observations, fj_projection["events"],
    )
    # Preserve an explicit classifier input so downstream consumers cannot
    # accidentally treat editorial Creator material as FinancialJuice market
    # evidence.  This field is derived from the same release-bound set.
    checked_at = datetime.now(UTC)
    external_health: dict[str, Any] | None
    if _railway_observations_configured():
        external_health = external_source_health_from_remote(
            remote_health,
            accepted=financialjuice_observations,
            rejected=external_rejected,
            checked_at=checked_at,
        )
    else:
        external_health = external_source_health(
            path=external_path,
            accepted=financialjuice_observations,
            rejected=external_rejected,
            checked_at=checked_at,
        )
    if external_health:
        snapshot["source_health"] = merge_external_source_health(
            snapshot.get("source_health") or {}, external_health
        )
        snapshot["external_source_health"] = external_health
    # Creator feeds are optional, but their operational state belongs in the
    # same source-health contract as the published market snapshot.  Keep this
    # merge after loading the external file so the market builder remains
    # reusable for non-Creator refreshes.
    if _creator_records_path() is not None or os.getenv("CREATOR_NOTIFICATION_ENABLED", "").strip():
        from src.creator_source_health import build_creator_source_health, merge_creator_sources

        creator_rows = build_creator_source_health(
            creator_records,
            checked_at=datetime.now(UTC),
            enabled=os.getenv("CREATOR_NOTIFICATION_ENABLED", "").strip().lower() == "true",
            configured=_creator_records_path() is not None,
            failures=_creator_input_failures(),
            providers=creator_ids(enabled_only=True),
        )
        snapshot["source_health"] = merge_creator_sources(snapshot.get("source_health") or {}, creator_rows)
        snapshot["creator_source_health"] = creator_rows
    if creator_records:
        snapshot["creator_insights"] = creator_records
    mark_prepare_phase("briefing_generation")
    snapshot["briefing"] = build_briefing_snapshot(snapshot, slot)
    mark_prepare_phase("delivery_decision")
    attach_financialjuice_release_diagnostic(snapshot, fj_boundary)
    snapshot["briefing"]["delivery_policy"] = "scheduled_anchor"
    manual_resend = (
        _manual_resend_context(slot_context) and notification_requested is not False
    )
    effective_context = (
        {**slot_context, "delivery_intent": "notify_candidate"}
        if manual_resend and isinstance(slot_context, dict)
        else _closed_market_slot_context(snapshot, slot, slot_context)
    )
    if isinstance(effective_context, dict):
        snapshot["briefing"]["slot_context"] = effective_context
    if manual_resend:
        manual_briefing_record = snapshot["briefing"]
        gate_record = manual_briefing_record.get("quality_gate")
        if isinstance(gate_record, dict):
            manual_briefing_record["quality_gate"] = {
                **gate_record, "passed": True, "manual_resend_bypass": True,
            }
        manual_briefing_record["notification_eligible"] = True
        manual_briefing_record["delivery_eligible"] = True
        manual_briefing_record["status"] = "ready"
        manual_briefing_record["notification_reason"] = "manual_resend_bypass"
    if (
        slot == "pre_open"
        and isinstance(effective_context, dict)
        and effective_context.get("holiday_notice_required") is True
        and notification_requested is not False
    ):
        markets_value = snapshot.get("markets")
        markets: dict[str, Any] = markets_value if isinstance(markets_value, dict) else {}
        cash_status = markets.get("taiwan_cash") or markets.get("taiwan")
        futures_status = markets.get("taiwan_futures")
        next_dates = [
            str(value.get("next_trading_date") or "")
            for value in (cash_status, futures_status)
            if isinstance(value, dict)
        ]
        try:
            notice_digest = build_taiwan_holiday_notice_digest(
                slot=slot,
                slot_date=str(effective_context.get("slot_date") or ""),
                next_trading_date=next_dates[0] if next_dates and len(set(next_dates)) == 1 else "",
                cash_is_trading_day=(cash_status or {}).get("is_trading_day") is True,
                futures_is_trading_day=(futures_status or {}).get("is_trading_day") is True,
                calendar_evidence=[
                    {
                        "provider": (cash_status or {}).get("calendar_provider"),
                        "calendar_id": (cash_status or {}).get("calendar"),
                        "calendar_basis": (cash_status or {}).get("calendar_basis"),
                        "source_urls": (cash_status or {}).get("calendar_source_urls") or [],
                        "calendar_version": (cash_status or {}).get("calendar_version"),
                        "coverage_start": (cash_status or {}).get("calendar_coverage_start"),
                        "coverage_end": (cash_status or {}).get("calendar_coverage_end"),
                        "source_published_on": (cash_status or {}).get("calendar_source_published_on") or [],
                        "source_document": (cash_status or {}).get("calendar_source_document"),
                        "verified_on": (cash_status or {}).get("calendar_verified_on"),
                        "market": "taiwan_cash",
                        "date": str(effective_context.get("slot_date") or ""),
                        "is_trading_day": (cash_status or {}).get("is_trading_day"),
                        "next_trading_date": (cash_status or {}).get("next_trading_date"),
                    },
                    {
                        "provider": (futures_status or {}).get("calendar_provider"),
                        "calendar_id": (futures_status or {}).get("calendar"),
                        "calendar_basis": (futures_status or {}).get("calendar_basis"),
                        "source_urls": (futures_status or {}).get("calendar_source_urls") or [],
                        "calendar_version": (futures_status or {}).get("calendar_version"),
                        "coverage_start": (futures_status or {}).get("calendar_coverage_start"),
                        "coverage_end": (futures_status or {}).get("calendar_coverage_end"),
                        "source_published_on": (futures_status or {}).get("calendar_source_published_on") or [],
                        "source_document": (futures_status or {}).get("calendar_source_document"),
                        "verified_on": (futures_status or {}).get("calendar_verified_on"),
                        "market": "taifex_taiwan_index_futures_day_session",
                        "date": str(effective_context.get("slot_date") or ""),
                        "is_trading_day": (futures_status or {}).get("is_trading_day"),
                        "next_trading_date": (futures_status or {}).get("next_trading_date"),
                    },
                ],
            )
        except (TypeError, ValueError):
            effective_context = {
                **effective_context,
                "delivery_intent": "publish_only",
                "holiday_notice_required": False,
                "suppression_reason": "holiday_notice_calendar_unverifiable",
                "resolution_reason": "holiday_notice_calendar_unverifiable",
            }
            snapshot["briefing"]["slot_context"] = effective_context
        else:
            snapshot["briefing"].update(notice_digest)
            snapshot["briefing"]["slot_context"] = effective_context
            snapshot["briefing"]["holiday_notice"] = notice_digest["holiday_notice"]
            snapshot["briefing"]["notification_eligible"] = True
            snapshot["briefing"]["status"] = "ready"
            snapshot["briefing"]["notification_reason"] = "holiday_notice_required"
        if str(effective_context.get("delivery_intent") or "").strip() != "notify_candidate":
            # Keep the full briefing visible on Pages, but do not manufacture
            # an immutable alert artifact for a publish-only refresh.
            snapshot["briefing"]["notification_eligible"] = False
            snapshot["briefing"]["status"] = "suppressed"
            snapshot["briefing"]["notification_reason"] = str(
                effective_context.get("suppression_reason")
                or effective_context.get("resolution_reason")
                or "delivery_intent_not_notify"
            )
    if (
        notification_requested is False
        and isinstance(snapshot.get("briefing"), dict)
        and not str(
            (effective_context or {}).get("suppression_reason")
            or (effective_context or {}).get("resolution_reason")
            or ""
        ).strip()
    ):
        # A manual notify=false refresh is a real production publication, but
        # it is not a notification attempt. Persist that policy decision in
        # the public audit row instead of leaving a misleading candidate.
        snapshot["briefing"]["notification_eligible"] = False
        snapshot["briefing"]["status"] = "suppressed"
        snapshot["briefing"]["notification_reason"] = "manual_notification_opt_in_required"
    if (
        isinstance(snapshot.get("briefing"), dict)
        and str((effective_context or {}).get("delivery_intent") or "notify_candidate") == "notify_candidate"
        and not manual_resend
        and not (snapshot["briefing"].get("holiday_notice") if isinstance(snapshot["briefing"], dict) else False)
        and not _briefing_evidence_ready(snapshot["briefing"])
    ):
        # Keep the full evidence record on Pages, but do not turn an
        # insufficient market state into a generic Telegram placeholder.
        snapshot["briefing"]["notification_eligible"] = False
        snapshot["briefing"]["status"] = "suppressed"
        snapshot["briefing"]["notification_reason"] = _briefing_evidence_reason(snapshot["briefing"])
    # Read the latest delivered decision before publication.  This is a
    # read-only comparison, so notify=false never consumes the delivery lock.
    # The result is persisted in the same briefing object that the sender and
    # Mini App consume.
    briefing_for_comparison = snapshot.get("briefing")
    comparison_notification_key = ""
    comparison_material_changes: list[Any] = []
    comparison_delivery_eligible = False
    comparison_reason = ""
    if isinstance(briefing_for_comparison, dict) and isinstance(effective_context, dict):
        comparison_slot = str(effective_context.get("scheduled_slot") or slot or "").strip()
        comparison_date = str(effective_context.get("slot_date") or "").strip()
        comparison_fingerprint = str(briefing_for_comparison.get("decision_fingerprint") or "").strip()
        assessment_for_comparison = briefing_for_comparison.get("market_assessment")
        if (
            comparison_slot and comparison_date and comparison_fingerprint
            and isinstance(assessment_for_comparison, dict)
        ):
            comparison = EventLedger().scheduled_decision_preview(
                anchor_key(comparison_slot, comparison_date),
                decision_fingerprint=comparison_fingerprint,
                market_scope=str(assessment_for_comparison.get("market_scope") or ""),
                delivery_policy="scheduled_anchor",
            )
            briefing_for_comparison.update({
                "comparison_notification_key": comparison.get("comparison_notification_key") or "",
                "material_changes": comparison.get("material_changes") or [],
                "delivery_eligible": comparison.get("delivery_eligible") is True,
                "suppression_reason": comparison.get("suppression_reason") or "",
            })
            comparison_notification_key = str(comparison.get("comparison_notification_key") or "")
            comparison_material_changes = list(comparison.get("material_changes") or [])
            comparison_delivery_eligible = comparison.get("delivery_eligible") is True
            comparison_reason = str(comparison.get("suppression_reason") or "")
            routine_report = _is_routine_market_report(briefing_for_comparison)
            if (
                not manual_resend
                and notification_requested is not False
                and str(effective_context.get("delivery_intent") or "") == "notify_candidate"
                and comparison.get("delivery_eligible") is not True
                and not routine_report
            ):
                briefing_for_comparison["notification_eligible"] = False
                briefing_for_comparison["status"] = "suppressed"
                briefing_for_comparison["notification_reason"] = str(
                    comparison.get("suppression_reason") or "same_decision_unchanged"
                )
    raw_briefing_record = snapshot.get("briefing")
    briefing_record: dict[str, Any] = raw_briefing_record if isinstance(raw_briefing_record, dict) else {}
    briefing_suppressed = bool(
        briefing_record.get("briefing_id")
        and briefing_record.get("notification_eligible") is not True
    )
    event = None if briefing_suppressed else _pick_event(snapshot, slot)
    briefing_event = None if briefing_suppressed else _briefing_delivery_event(snapshot, slot)
    decision_event = briefing_event or event
    context_reason = ""
    if isinstance(effective_context, dict):
        context_reason = str(
            effective_context.get("suppression_reason")
            or effective_context.get("resolution_reason")
            or ""
        ).strip()
    if briefing_suppressed and not context_reason:
        context_reason = str(briefing_record.get("notification_reason") or "").strip()
    prepared_reason = (
        context_reason
        if context_reason and str((effective_context or {}).get("delivery_intent") or "") != "notify_candidate"
        else "candidate_ready"
        if decision_event
        else str((snapshot.get("briefing") or {}).get("notification_reason") or "no_eligible_candidate")
    )
    routine_report = _is_routine_market_report(briefing_record)
    delivery_eligible = bool(
        manual_resend
        or comparison_delivery_eligible
        or briefing_record.get("delivery_eligible") is True
        or routine_report
    )
    if str((effective_context or {}).get("delivery_intent") or "") != "notify_candidate":
        delivery_eligible = False
    if notification_requested is False:
        delivery_eligible = False
    completed_at = datetime.now(UTC).isoformat()
    schedule_decision = _attach_schedule_decision(
        snapshot,
        snapshot_path=snapshot_path,
        slot=slot,
        context=effective_context,
        production_started_at=production_started_at,
        completed_at=completed_at,
        decision_event=decision_event,
        briefing=briefing_record,
        comparison_notification_key=comparison_notification_key,
        material_changes=comparison_material_changes,
        delivery_eligible=delivery_eligible,
        comparison_reason=comparison_reason,
        notification_requested=notification_requested,
        delivery_policy="scheduled_anchor",
    )
    prepared_decision = decision_summary(
        event=decision_event,
        scan_status="completed",
        notification_expected=bool(schedule_decision["notification_expected"]),
        notification_status=str(schedule_decision["notification_status"]),
        notification_reason=str(schedule_decision["suppression_reason"] or prepared_reason),
    )
    snapshot["source_health"] = merge_decision_health(
        snapshot.get("source_health"), "scheduled_brief", prepared_decision,
    )
    briefing_gate = (snapshot.get("briefing") or {}).get("quality_gate") or {}
    if (
        not manual_resend
        and briefing_gate.get("passed") is False
        and not (snapshot.get("briefing") or {}).get("holiday_notice")
    ):
        reason = f"quality_gate:{briefing_gate.get('reason') or 'critical_fields_missing_majority'}:missing={','.join(briefing_gate.get('missing_fields') or [])}"
        _write_decision_output(
            {
                "prepared": "false", "sent": "false", "reason": reason,
                "delivery_obligation": schedule_decision["delivery_obligation"],
                "obligation_reason": schedule_decision["obligation_reason"],
                "notification_expected": (
                    "true" if schedule_decision["notification_expected"] else "false"
                ),
            },
            event=decision_event, notification_status="suppressed",
            notification_reason=reason,
        )
        print(f"品質門檻未通過，整則不發不更新：{reason} 缺 {briefing_gate.get('missing_fields')}")
        return snapshot
    mark_prepare_phase("snapshot_write")
    if not write_snapshot(snapshot, snapshot_path):
        _write_decision_output(
            {
                "prepared": "false", "sent": "false", "reason": "snapshot_publish_skipped",
                "delivery_obligation": schedule_decision["delivery_obligation"],
                "obligation_reason": schedule_decision["obligation_reason"],
                "notification_expected": (
                    "true" if schedule_decision["notification_expected"] else "false"
                ),
            },
            event=decision_event, notification_status="blocked", notification_reason="snapshot_publish_skipped",
        )
        return snapshot
    correlation = briefing_correlation(snapshot, slot, event)
    metadata: dict[str, object] = {
        "trace_id": correlation["trace_id"],
        "snapshot_id": correlation["snapshot_id"],
        "observation_id": correlation["observation_id"],
        "notification_id": str((decision_event or {}).get("notification_id") or ""),
    }
    snapshot.setdefault("briefing", {}).update(metadata)
    if not merge_published_metadata(metadata, destination=snapshot_path, expected_snapshot_id=correlation["snapshot_id"]):
        _write_decision_output(
            {
                "prepared": "false", "sent": "false", "reason": "snapshot_metadata_merge_skipped",
                "delivery_obligation": schedule_decision["delivery_obligation"],
                "obligation_reason": schedule_decision["obligation_reason"],
                "notification_expected": (
                    "true" if schedule_decision["notification_expected"] else "false"
                ),
            },
            event=event, notification_status="blocked", notification_reason="snapshot_metadata_merge_skipped",
        )
        return snapshot
    mark_prepare_phase("snapshot_written")
    _write_decision_output(
        {
            "prepared": "true",
            "notification_expected": "true" if schedule_decision["notification_expected"] else "false",
            "delivery_obligation": schedule_decision["delivery_obligation"],
            "obligation_reason": schedule_decision["obligation_reason"],
            "production_status": schedule_decision["production_status"],
            "schedule_contract_status": schedule_decision["contract_status"],
            "scheduled_slot": schedule_decision["scheduled_slot"],
            "effective_market_phase": schedule_decision["effective_market_phase"],
            "scheduled_for_at": schedule_decision["scheduled_for_at"],
            "dispatch_unix": schedule_decision["dispatch_unix"],
            "dispatch_trace_id": schedule_decision["dispatch_trace_id"],
            "run_started_at": schedule_decision["run_started_at"],
            "completed_at": schedule_decision["completed_at"],
            "delay_seconds": schedule_decision["delay_seconds"],
            "trigger_kind": schedule_decision["trigger_kind"],
            "comparison_notification_key": schedule_decision["comparison_notification_key"],
            "material_changes": schedule_decision["material_changes"],
            "delivery_eligible": schedule_decision["delivery_eligible"],
            "market_calendar_states": schedule_decision["market_calendar_states"],
            "source_health_status": str((snapshot.get("source_health") or {}).get("status") or "unknown"),
            "source_health_checked_at": str((snapshot.get("source_health") or {}).get("checked_at") or ""),
            "source_health_missing_count": int((snapshot.get("source_health") or {}).get("missing_source_count") or 0),
            "source_health_runtime_failure_count": int((snapshot.get("source_health") or {}).get("runtime_failure_count") or 0),
            "market_data_overall_state": str(snapshot.get("overall_state") or "unknown"),
            "market_data_unavailable_count": int((snapshot.get("scan") or {}).get("unavailable_count") or 0),
            "suppression_reason": schedule_decision["suppression_reason"],
            "delivery_policy": schedule_decision["delivery_policy"],
            "financialjuice_release_status": fj_boundary["alert_projection_status"],
            "quarantined_alert_count": fj_boundary["quarantined_alert_count"],
            "quarantined_alert_reasons": ",".join(fj_boundary["quarantined_alert_reasons"]),
            **metadata,
        },
        event=decision_event,
        notification_status=prepared_decision["notification_status"],
        notification_reason=prepared_decision["notification_reason"],
        notification_expected=bool(schedule_decision["notification_expected"]),
    )
    return snapshot


def _wait_until_anchor(slot: str, slot_key: str | None) -> None:
    """Early-prepare runs finish before the anchor; hold Telegram until it.

    Only waits when the anchor is in the near future (<=35 min, covering
    the 30-minute backup cron tier), so manual resends and late runs
    never sleep.  A 15-minute cap would send a 30-minute-early run's
    Telegram immediately instead of at the anchor.
    """
    try:
        parts = str(slot_key or "").split(":")
        slot_date = parts[1] if len(parts) >= 3 else ""
        if not slot_date:
            return
        anchor = fixed_clock_anchor(slot, slot_date)
    except (ValueError, IndexError):
        return
    remaining = (anchor - datetime.now(UTC)).total_seconds()
    if 0 < remaining <= 35 * 60:
        _time.sleep(remaining)


def send(
    snapshot_path: Path,
    slot: str,
    manifest_path: Path,
    public_url: str | None = None,
    *,
    require_production_research: bool = False,
    slot_key: str | None = None,
    run_id: str | None = None,
    allow_local_snapshot_fallback: bool = False,
    deployment_identity_verified: bool = True,
    snapshot_transport: SnapshotTransport | None = None,
    snapshot_dashboard_url: str = "",
) -> None:
    """Send after release verification, or use a verified local report on Pages outage."""
    _wait_until_anchor(slot, slot_key)
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        _write_decision_output(
            {"sent": "false", "delivery_status": "blocked", "reason": f"snapshot_unreadable:{type(exc).__name__}"},
            notification_status="blocked", notification_reason=f"snapshot_unreadable:{type(exc).__name__}",
        )
        return
    if not isinstance(snapshot, dict):
        _write_decision_output(
            {"sent": "false", "delivery_status": "blocked", "reason": "snapshot_not_object"},
            notification_status="blocked", notification_reason="snapshot_not_object",
        )
        return
    snapshot_id = str(snapshot.get("snapshot_id") or "")
    briefing_value = snapshot.get("briefing")
    briefing: dict[str, Any] = briefing_value if isinstance(briefing_value, dict) else {}
    context_value = briefing.get("slot_context")
    slot_context: dict[str, Any] = context_value if isinstance(context_value, dict) else {}
    schedule_decision_value = briefing.get("schedule_decision")
    schedule_decision = schedule_decision_value if isinstance(schedule_decision_value, dict) else {}
    delivery_obligation = str(schedule_decision.get("delivery_obligation") or "").strip()
    manual_resend = _manual_resend_context(slot_context)
    notification_expected = (
        delivery_obligation in {"report_required", "holiday_notice_required", "already_delivered"}
        if delivery_obligation
        else bool(
            str(slot_context.get("delivery_intent") or "") == "notify_candidate"
            and schedule_decision.get("notification_requested") is not False
        )
    )
    if not manual_resend and delivery_obligation in {"expected_skip", "late_publish_only"}:
        reason = str(schedule_decision.get("obligation_reason") or delivery_obligation)
        _write_decision_output(
            {
                "sent": "false",
                "delivery_status": "suppressed",
                "reason": reason,
                "delivery_obligation": delivery_obligation,
                "notification_expected": "false",
                "notification_status": "suppressed",
                "notification_reason": reason,
                "last_receipt_status": "not_attempted",
            },
            notification_status="suppressed",
            notification_reason=reason,
            notification_expected=False,
            last_receipt_status="not_attempted",
        )
        return
    if not manual_resend and delivery_obligation == "blocked":
        reason = str(schedule_decision.get("obligation_reason") or "delivery_obligation_blocked")
        _write_decision_output(
            {
                "sent": "false",
                "delivery_status": "blocked",
                "reason": reason,
                "delivery_obligation": delivery_obligation,
                "notification_expected": "false",
                "notification_status": "blocked",
                "notification_reason": reason,
                "last_receipt_status": "not_attempted",
            },
            notification_status="blocked",
            notification_reason=reason,
            notification_expected=False,
            last_receipt_status="not_attempted",
        )
        return
    routine_report_required = _routine_report_required(briefing, delivery_obligation)
    gate = verify_release_for_delivery(
        manifest_path=manifest_path,
        expected_snapshot_id=snapshot_id,
        public_url=public_url,
        require_production_research=require_production_research,
    )
    # Telegram delivery must not depend on GitHub Pages or the public
    # release gate. Any expected notification (routine, alert, or manual
    # resend) falls back to the locally prepared snapshot, text-only
    # without a Pages button, whenever Pages is unavailable, its
    # deployment identity is unverified, or the gate blocks for any
    # reason (including superseded / identity mismatch). The message
    # text comes from the local snapshot, never from Pages.
    local_snapshot_fallback = bool(
        allow_local_snapshot_fallback
        and (manual_resend or notification_expected)
        and (not gate.allowed or not public_url or not deployment_identity_verified)
    )
    if not gate.allowed and not local_snapshot_fallback:
        reason = "release_gate_blocked"
        _write_decision_output({
            "sent": "false",
            "delivery_status": "blocked",
            "reason": reason,
            "release_id": gate.release_id,
            "snapshot_id": snapshot_id,
            "release_gate_errors": ";".join(gate.errors),
            "notification_expected": "true" if notification_expected else "false",
            "notification_status": "failed" if notification_expected else "blocked",
            "notification_reason": reason,
            "public_release_verified": "false",
        }, notification_status="failed" if notification_expected else "blocked",
            notification_reason=reason,
            notification_expected=notification_expected,
            last_receipt_status="not_attempted",
        )
        print("Scheduled Telegram delivery blocked: " + ("; ".join(gate.errors) or reason))
        return

    ledger = EventLedger()
    history = ledger.delivery_history()
    release_alert_ids = _release_alert_ids(manifest_path, gate.manifest)
    delivery_intent = str(slot_context.get("delivery_intent") or "").strip()
    if (
        not manual_resend
        and delivery_intent and delivery_intent != "notify_candidate"
        and not routine_report_required
    ):
        reason = str(slot_context.get("resolution_reason") or "delivery_intent_not_notify")
        _write_decision_output(
            {
                "sent": "false",
                "delivery_status": "suppressed",
                "reason": reason,
                "notification_expected": "false",
                "notification_status": "suppressed",
                "notification_reason": reason,
                "last_receipt_status": "not_attempted",
            },
            notification_status="suppressed",
            notification_reason=reason,
            notification_expected=False,
            last_receipt_status="not_attempted",
        )
        return
    if delivery_intent == "notify_candidate" or routine_report_required:
        window_open, window_reason = _scheduled_send_window(slot, slot_context, datetime.now(UTC))
        if not window_open:
            _write_decision_output(
                {
                    "sent": "false",
                    "delivery_status": "blocked",
                    "reason": window_reason,
                    "notification_expected": "true",
                    "notification_status": "failed",
                    "notification_reason": window_reason,
                    "last_receipt_status": "not_attempted",
                },
                notification_status="failed",
                notification_reason=window_reason,
                notification_expected=True,
                last_receipt_status="not_attempted",
            )
            return
    if (
        not manual_resend
        and briefing.get("briefing_id")
        and briefing.get("notification_eligible") is not True
        and not routine_report_required
    ):
        reason = str(briefing.get("notification_reason") or "briefing_not_eligible")
        _write_decision_output(
            {
                "sent": "false",
                "delivery_status": "suppressed",
                "reason": reason,
                "notification_expected": "false",
                "notification_status": "suppressed",
                "notification_reason": reason,
                "last_receipt_status": "not_attempted",
            },
            notification_status="suppressed",
            notification_reason=reason,
            notification_expected=False,
            last_receipt_status="not_attempted",
        )
        return
    budget: dict[str, Any]
    briefing_event = _briefing_delivery_event(snapshot, slot)
    if briefing_event is not None:
        briefing_id = str(briefing_event.get("notification_id") or "")
        routine_report = briefing_event.get("routine_report") is True
        if (
            not manual_resend
            and not routine_report
            and release_alert_ids is not None and briefing_id not in release_alert_ids
        ):
            event, budget, selection_reason = None, {"allowed": False}, "briefing_alert_artifact_missing"
        else:
            event = briefing_event
            if routine_report or manual_resend:
                budget = {"allowed": True, "reason": "mandatory_scheduled_report"}
            else:
                budget = decide_alert_budget(event, history)
            selection_reason = "candidate_ready" if budget.get("allowed", False) else str(budget.get("reason") or "alert_budget_suppressed")
            if not budget.get("allowed", False):
                event = None
    else:
        event, budget, selection_reason = _select_scheduled_candidate(
            snapshot, slot, ledger, release_alert_ids=release_alert_ids,
        )
    if event is None:
        # A scheduled slot with no complete, release-bound candidate is a
        # successful scan with no Telegram attempt.  Do not turn suppression
        # into a second generic message such as "本輪無觸發".
        reason = selection_reason or "no_eligible_candidate"
        _write_decision_output(
            {
                "sent": "false",
                "delivery_status": "suppressed",
                "reason": reason,
                "notification_expected": "false",
                "notification_status": "suppressed",
                "notification_reason": reason,
                "last_receipt_status": "not_attempted",
            },
            notification_status="suppressed",
            notification_reason=reason,
            notification_expected=False,
            last_receipt_status="not_attempted",
        )
        return
    settings = get_settings()
    if not settings.telegram_ready:
        raise RuntimeError("Telegram configuration is incomplete")
    event_risk = canonical_prstk_risk_level(event)
    effective_slot_key = str(
        slot_key
        or os.getenv("SCHEDULED_SLOT_KEY")
        or str(event.get("anchor_key") or "")
        or anchor_key(slot, datetime.now().astimezone().date().isoformat())
    )
    effective_run_id = str(run_id or os.getenv("GITHUB_RUN_ID", ""))
    notification_key = notification_key_for_event(event, slot_key=effective_slot_key)
    decision_fingerprint = str(
        event.get("decision_fingerprint")
        or briefing.get("decision_fingerprint")
        or briefing.get("canonical_content_hash")
        or notification_key
    ).strip()
    send_chat_ids = settings.telegram_chat_ids
    if not notification_key:
        _write_decision_output({"sent": "false", "delivery_status": "suppressed", "reason": "notification_key_missing"}, notification_status="suppressed", notification_reason="notification_key_missing")
        return
    correlation = briefing_correlation(snapshot, slot, event)
    trace_id = str(briefing.get("trace_id") or correlation["trace_id"])
    observation_id = str(briefing.get("observation_id") or correlation["observation_id"])
    caption = str(briefing.get("preview_message") or briefing.get("public_short_message") or "").strip() if briefing_event is not None else build_brief(snapshot, slot)
    alert_id = str(
        (event or {}).get("notification_id")
        or (event or {}).get("event_cluster_key")
        or (event or {}).get("event_key")
        or notification_key
        or trace_id
    )
    # TG and Pages correspond to the same release/snapshot even when the
    # Pages deployment is not yet verified: the button always targets
    # this snapshot, Pages publication proceeds alongside, not ahead.
    try:
        target_url = alert_mini_app_url(
            settings.dashboard_url,
            alert_id=alert_id,
            release_id=gate.release_id or "",
            snapshot_id=snapshot_id,
            observation_id=observation_id,
        )
    except ValueError:
        target_url = settings.dashboard_url if settings.dashboard_url.startswith("https://") else ""
    # A local-only fallback must not point recipients at a stale Pages build.
    # Keep a verifiable internal workflow trace for the ledger when the event
    # has no independent source URL.
    if briefing_event is not None:
        if local_snapshot_fallback:
            trace_url = event_source_url(event)
            if not trace_url:
                server_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
                repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
                current_run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
                if repository and current_run_id:
                    trace_url = f"{server_url}/{repository}/actions/runs/{current_run_id}"
            if trace_url:
                event["source_url"] = trace_url
                event["source_domain"] = urlsplit(trace_url).hostname or ""
                event["source_trace"] = {
                    "kind": "github_actions_run",
                    "source_url": trace_url,
                }
        else:
            event["source_url"] = target_url
            event["source_domain"] = urlsplit(target_url).hostname or ""
    preflight = (
        ledger.preflight_delivery(event)
        if hasattr(ledger, "preflight_delivery")
        else {"ok": bool(event_source_url(event))}
    )
    if not manual_resend and not preflight.get("ok"):
        _write_decision_output(
            {
                "sent": "false",
                "delivery_status": "suppressed",
                "reason": str(preflight.get("reason") or "ledger_preflight_failed"),
                "notification_expected": "false",
                "notification_status": "suppressed",
                "notification_reason": str(preflight.get("reason") or "ledger_preflight_failed"),
                "last_receipt_status": "not_attempted",
            },
            notification_status="suppressed",
            notification_reason=str(preflight.get("reason") or "ledger_preflight_failed"),
            notification_expected=False,
            last_receipt_status="not_attempted",
        )
        return
    claim: dict[str, Any] = {}
    delivery_claim_key = ""
    if manual_resend:
        # Explicit resend is intentionally a duplicate; do not let the
        # already-delivered claim suppress it.
        delivery_claim_key = f"{notification_key}:manual:{effective_run_id or 'resend'}"
    elif str(event.get("source_key") or event.get("source") or "").strip().casefold() != "financialjuice":
        recipient_hashes = tuple(recipient_hash(chat_id) for chat_id in settings.telegram_chat_ids)
        if hasattr(ledger, "claim_scheduled_brief"):
            claim = ledger.claim_scheduled_brief(
                effective_slot_key,
                decision_fingerprint=decision_fingerprint,
                market_scope=str((briefing.get("market_assessment") or {}).get("market_scope") or ""),
                evidence_fingerprint=str(briefing.get("evidence_fingerprint") or ""),
                material_changes=tuple(
                    str(item) for item in briefing.get("material_changes") or []
                    if str(item).strip()
                ),
                delivery_policy="scheduled_anchor",
                recipient_hashes=recipient_hashes,
                run_id=effective_run_id,
            )
        elif hasattr(ledger, "claim_notification"):
            claim = ledger.claim_notification(
                notification_key,
                slot_key=effective_slot_key,
                recipient_hashes=recipient_hashes,
                run_id=effective_run_id,
            )
        else:
            # Minimal test/compatibility doubles predate the scheduled-anchor
            # claim API. The real EventLedger always takes one of the paths.
            claim = {"status": "claimed", "pending_recipient_hashes": []}
        delivery_claim_key = str(claim.get("notification_key") or "")
        if not delivery_claim_key and not hasattr(ledger, "claim_scheduled_brief") and not hasattr(ledger, "claim_notification"):
            # Compatibility-only test doubles predate durable claim identities.
            # The production EventLedger must always return its persisted key.
            delivery_claim_key = notification_key
        if manual_resend and str(claim.get("status") or "") in {
            "uncertain", "in_flight", "same_decision", "suppressed",
        }:
            # Operator resend reclaims a half-dead automatic attempt;
            # already_delivered (everyone received it) still blocks.
            delivered = {
                str(item) for item in claim.get("delivered_recipient_hashes") or []
            }
            claim = {
                **claim,
                "status": "claimed",
                "pending_recipient_hashes": [
                    item for item in recipient_hashes if item not in delivered
                ],
            }
        if claim.get("status") != "claimed":
            claim_status = str(claim.get("status") or "blocked")
            already_delivered = claim_status == "already_delivered"
            delivered_hashes = {
                str(item) for item in claim.get("delivered_recipient_hashes") or []
            }
            required_hashes = set(recipient_hashes)
            durable_receipt_verified = (
                already_delivered
                and bool(delivery_claim_key)
                and bool(required_hashes)
                and required_hashes.issubset(delivered_hashes)
            )
            public_release_verified = bool(
                not local_snapshot_fallback
                and public_url
                and deployment_identity_verified
                and gate.allowed
            )
            claim_reason = (
                "already_delivered"
                if already_delivered
                else f"notification_{claim_status}"
            )
            receipt_status = "already_delivered" if already_delivered else claim_status
            _write_decision_output(
                {
                    "sent": "false",
                    "delivery_status": (
                        "already_delivered" if already_delivered else "suppressed"
                    ),
                    "reason": claim_reason,
                    "delivery_mode": (
                        "local_prepared_snapshot_no_pages"
                        if local_snapshot_fallback else "text"
                    ),
                    "public_release_verified": str(public_release_verified).lower(),
                    "durable_receipt_verified": str(durable_receipt_verified).lower(),
                    "notification_key": delivery_claim_key,
                    "comparison_notification_key": claim.get("comparison_notification_key") or "",
                    "material_changes": claim.get("material_changes") or [],
                    "delivery_eligible": False,
                    "suppression_reason": (
                        claim.get("suppression_reason") or f"notification_{claim_status}"
                    ),
                    "notification_expected": str(already_delivered).lower(),
                    "last_receipt_status": receipt_status,
                },
                event=event,
                notification_status=claim_status if already_delivered else "suppressed",
                notification_reason=claim_reason,
                notification_expected=already_delivered,
                last_receipt_status=receipt_status,
            )
            return
        if not delivery_claim_key:
            _write_decision_output(
                {
                    "sent": "false",
                    "delivery_status": "blocked",
                    "reason": "notification_claim_key_missing",
                    "notification_expected": "true",
                    "notification_status": "blocked",
                    "notification_reason": "notification_claim_key_missing",
                    "last_receipt_status": "not_attempted",
                },
                event=event,
                notification_status="blocked",
                notification_reason="notification_claim_key_missing",
                notification_expected=True,
                last_receipt_status="not_attempted",
            )
            return
        pending_hashes = set(str(item) for item in claim.get("pending_recipient_hashes") or [])
        if pending_hashes:
            send_chat_ids = tuple(
                chat_id for chat_id in settings.telegram_chat_ids if recipient_hash(chat_id) in pending_hashes
            )
    telegram_attempted_at = datetime.now().astimezone().isoformat()
    fj_delivery: dict[str, Any] | None = None
    deliveries: tuple[Any, ...] = ()
    try:
        if isinstance(event, dict) and str(event.get("source_key") or "").strip().casefold() == "financialjuice":
            fj_delivery = deliver_financialjuice_event(
                event,
                release_id=gate.release_id or "",
                snapshot_id=snapshot_id,
                mini_app_url=settings.dashboard_url,
                release_ready=True,
                token=settings.telegram_bot_token or "",
                chat_ids=send_chat_ids,
                delivery_history=_financialjuice_delivery_history(history),
                text_sender=send_text_briefs_audited,
                ledger=ledger,
                slot_key=effective_slot_key,
                run_id=effective_run_id,
            )
        else:
            slot_context_value = briefing.get("slot_context")
            slot_context = slot_context_value if isinstance(slot_context_value, dict) else {}
            deadline = scheduled_delivery_deadline(
                slot, slot_context, slot_key=delivery_claim_key or effective_slot_key,
            )
            snapshot_options: dict[str, Any] = {}
            # The TG button opens the app (Pages dashboard deep link for
            # this exact alert/release/snapshot). The snapshot service
            # domain only hosts the plain-text archive copy; it must not
            # become the button/dashboard URL.
            button_dashboard_url = settings.dashboard_url
            snapshot_live_url = snapshot_dashboard_url or button_dashboard_url
            if snapshot_transport is not None:
                transport = snapshot_transport
                routine_snapshot_slot = ""
                if (
                    briefing_event is not None
                    and event is briefing_event
                    and briefing_event.get("routine_report") is True
                    and slot in {"morning", "pre_open", "post_close"}
                    and briefing.get("slot") == slot
                    and briefing.get("observation_id") == ""
                ):
                    routine_snapshot_slot = slot
                identity = AlertSnapshotIdentity(
                    alert_id, gate.release_id, snapshot_id, observation_id, routine_slot=routine_snapshot_slot,
                )
                data_directory = manifest_path.parent
                if data_directory.name != "data":
                    data_directory /= "data"
                verified_snapshot = None
                try:
                    verified_snapshot = load_verified_release_snapshot(data_directory, gate, identity)
                except Exception:
                    # Root cause of text_delivery_failed (run #1261): a
                    # Pages snapshot verification failure raised here and
                    # killed the Telegram send outright. Pages and TG
                    # publish the same snapshot side by side; a Pages-side
                    # failure must never block the message. Send now with
                    # the corresponding dashboard target.
                    print("scheduled_delivery_error=snapshot_verification_failed_send_anyway")
                if verified_snapshot is not None:
                    source, index_row = verified_snapshot
                    keys: dict[str, str] = {}

                    def snapshot_link(chat_id: str) -> str:
                        key, url = publish_notification_snapshot(
                            source, index_row, identity,
                            delivery_key=f"{delivery_claim_key}:{recipient_hash(chat_id)}",
                            live_url=snapshot_live_url,
                            publish=lambda key, html: transport.stage(key, html, int(deadline.timestamp())),
                            read_public=transport.read_public,
                        )
                        keys[chat_id] = key
                        return url

                    def confirm_snapshot(chat_id: str, sent_at: int) -> None:
                        key = keys.get(chat_id)
                        if key:
                            transport.confirm(key, sent_at)

                    snapshot_options = {"snapshot_link": snapshot_link, "confirm_snapshot": confirm_snapshot}
            deliveries = send_text_briefs_audited(
                token=settings.telegram_bot_token or "",
                chat_ids=send_chat_ids,
                text=caption,
                dashboard_url=button_dashboard_url,
                alert_id=alert_id,
                release_id=gate.release_id or "",
                snapshot_id=snapshot_id,
                observation_id=observation_id,
                target_url=target_url,
                prstk_risk_level=canonical_prstk_risk_level(event),
                message_kind="scheduled_brief",
                notification_key=delivery_claim_key,
                delivery_deadline=deadline,
                include_dashboard_button=True,
                **snapshot_options,
            )
    except Exception as exc:
        # Last-mile plain fallback: same text, same corresponding Pages
        # target, no snapshot staging. The delivery guard still prevents
        # duplicates, so a half-dead first attempt cannot double-send.
        deliveries = ()
        if caption.strip() and str(event.get("source_key") or event.get("source") or "").strip().casefold() != "financialjuice":
            try:
                deliveries = send_text_briefs_audited(
                    token=settings.telegram_bot_token or "",
                    chat_ids=send_chat_ids,
                    text=caption.strip()[:4096],
                    dashboard_url=settings.dashboard_url,
                    alert_id=alert_id,
                    release_id=gate.release_id or "",
                    snapshot_id=snapshot_id,
                    observation_id=observation_id,
                    target_url=target_url,
                    prstk_risk_level=event_risk,
                    message_kind="scheduled_brief",
                    notification_key=delivery_claim_key,
                    delivery_deadline=datetime.now(UTC) + timedelta(minutes=30),
                    include_dashboard_button=bool(target_url),
                )
            except Exception:
                deliveries = ()
        if not any(delivery.status == "delivered" for delivery in deliveries):
            if event is None or str(event.get("source_key") or event.get("source") or "").strip().casefold() != "financialjuice":
                ledger.complete_notification_claim(
                    delivery_claim_key,
                    uncertain=True,
                )
            _write_decision_output(
                {"sent": "false", "delivery_status": "blocked", "reason": "text_delivery_failed", "error_type": type(exc).__name__, "release_id": gate.release_id, "snapshot_id": snapshot_id, "trace_id": trace_id, "risk": event_risk, "notification_key": delivery_claim_key},
                event=event, notification_status="failed", notification_reason="text_delivery_failed",
            )
            return
        print("scheduled_delivery_error=plain_fallback_delivered")
    claim_completion: dict[str, Any] | None = None
    if fj_delivery is not None:
        fj_receipts = [row for row in fj_delivery.get("receipts", []) if isinstance(row, dict)]
        delivered = sum(str(row.get("delivery_status") or "") == "delivered" for row in fj_receipts)
        failed = len(fj_receipts) - delivered
        fj_status = str(fj_delivery.get("status") or "failed")
        if fj_status == "already_delivered":
            # The immediate lane already delivered this event.  The selector
            # skips durable delivered claims and considers the next candidate;
            # this branch only handles a race between selection and delivery.
            _write_decision_output({
                "sent": "false",
                "delivery_status": "already_delivered",
                "reason": "already_delivered",
                "notification_key": fj_delivery.get("notification_key") or "",
                "release_id": gate.release_id,
                "snapshot_id": snapshot_id,
                "trace_id": trace_id,
                "notification_expected": "true",
                "notification_status": "already_delivered",
                "notification_reason": "already_delivered",
                "risk": event_risk,
                "last_receipt_status": "already_delivered",
            }, event=event, notification_status="already_delivered", notification_reason="already_delivered", notification_expected=True, last_receipt_status="already_delivered")
            return
        if fj_status == "blocked" and not fj_receipts:
            _write_decision_output({
                "sent": "false",
                "delivery_status": "blocked",
                "reason": "financialjuice_delivery_blocked",
                "notification_key": fj_delivery.get("notification_key") or "",
                "delivery_reasons": ";".join(str(item) for item in (fj_delivery.get("reasons") or [])),
                "release_id": gate.release_id,
                "snapshot_id": snapshot_id,
                "trace_id": trace_id,
                "notification_expected": "false",
                "notification_status": "blocked",
                "notification_reason": "financialjuice_delivery_blocked",
                "risk": event_risk,
            }, event=event, notification_status="blocked", notification_reason="financialjuice_delivery_blocked")
            return
        delivery_status = "delivered" if fj_status == "delivered" else "partial" if delivered else "failed"
        failed_recipient_hashes = [
            str(row.get("recipient_hash") or row.get("chat_id_hash") or "")
            for row in fj_receipts
            if str(row.get("delivery_status") or "") != "delivered"
        ]
        if not delivered:
            failure_classes = sorted({
                str(row.get("error_class") or "").strip()
                for row in fj_receipts
                if str(row.get("error_class") or "").strip()
            })
            failure_reason = "recipient_delivery_failed"
            if failure_classes:
                failure_reason = f"{failure_reason}:{','.join(failure_classes)}"
            _write_decision_output({
                "sent": "false",
                "delivery_status": "failed",
                "reason": "all_recipients_failed",
                "failure_classes": ",".join(failure_classes),
                "release_id": gate.release_id,
                "snapshot_id": snapshot_id,
                "alert_id": alert_id,
                "trace_id": trace_id,
                "delivered_count": 0,
                "failed_count": max(failed, len(settings.telegram_chat_ids)),
                # This value is written to GITHUB_OUTPUT, where a JSON list
                # would become the literal string ``[]`` and be misread by
                # the receipt callback as one failed recipient hash.
                "failed_recipient_hashes": ",".join(failed_recipient_hashes),
                "notification_expected": "true",
                "notification_status": "failed",
                "notification_reason": failure_reason,
                "notification_key": fj_delivery.get("notification_key") or "",
                "risk": event_risk,
            }, event=event, notification_status="failed", notification_reason=failure_reason, delivered_count=0, failed_count=max(failed, len(settings.telegram_chat_ids)), last_receipt_status="failed")
            raise RuntimeError("Telegram FinancialJuice delivery failed for every configured recipient")
    else:
        delivered = sum(delivery.status == "delivered" for delivery in deliveries)
        failed = len(deliveries) - delivered
        unknown = sum(delivery.status == "delivery_unknown" for delivery in deliveries)
        delivery_status = (
            "delivered" if len(deliveries) > 0 and not failed
            else "delivery_unknown" if unknown and not delivered
            else "partial" if delivered else "failed"
        )
        failed_recipient_hashes = [delivery.chat_id_hash for delivery in deliveries if delivery.status != "delivered"]
        delivery_codes = {getattr(delivery, "error_class", None) for delivery in deliveries}
        if "snapshot_publication_failed" in delivery_codes:
            print("scheduled_delivery_error=snapshot_stage_or_readback_failed")
        if delivery_codes & {"terminal_failed", "retryable_failed", "delivery_unknown"}:
            print("scheduled_delivery_error=telegram_send_failed_or_unknown")
        if "delivery_result_persistence_unknown" in delivery_codes:
            print("scheduled_delivery_error=recipient_receipt_write_unknown")
        if hasattr(ledger, "complete_notification_claim"):
            completed = ledger.complete_notification_claim(
                delivery_claim_key,
                delivered_recipient_hashes=tuple(delivery.chat_id_hash for delivery in deliveries if delivery.status == "delivered"),
                failed_recipient_hashes=tuple(delivery.chat_id_hash for delivery in deliveries if delivery.status != "delivered"),
            )
            claim_completion = completed if isinstance(completed, dict) else None
    if fj_delivery is not None:
        all_recipients_delivered = (
            bool(delivered) and failed == 0 and delivery_status == "delivered"
        )
    elif claim_completion is not None:
        configured_hashes = {
            str(item)
            for item in (
                claim_completion.get("recipient_hashes")
                or claim.get("recipient_hashes")
                or []
            )
        }
        delivered_hashes = {
            str(item) for item in claim_completion.get("delivered_recipient_hashes") or []
        }
        all_recipients_delivered = (
            bool(configured_hashes)
            and claim_completion.get("status") == "delivered"
            and configured_hashes.issubset(delivered_hashes)
        )
        if not configured_hashes:
            # Claim completion without a configured recipient set (manual
            # resend claims were never claimed first): fall back to the
            # actual attempt counts instead of reporting sent_partial for
            # a delivery that reached every configured chat.
            all_recipients_delivered = (
                bool(deliveries)
                and len(deliveries) == len(settings.telegram_chat_ids)
                and delivered == len(settings.telegram_chat_ids)
                and failed == 0
            )
        if all_recipients_delivered:
            delivered = len(configured_hashes)
            failed = 0
            unknown = 0
            failed_recipient_hashes = []
            delivery_status = "delivered"
    else:
        all_recipients_delivered = (
            bool(deliveries)
            and len(deliveries) == len(settings.telegram_chat_ids)
            and delivered == len(settings.telegram_chat_ids)
            and failed == 0
        )
    guard_required = os.environ.get("TELEGRAM_DELIVERY_GUARD_REQUIRED", "").strip().casefold() in {"1", "true", "yes", "on"}
    public_release_verified = bool(not local_snapshot_fallback and public_url and deployment_identity_verified)
    output: dict[str, Any] = {
        "sent": "true" if all_recipients_delivered else "false",
        "reason": (
            "sent" if all_recipients_delivered
            else "sent_partial" if delivered
            else "all_recipients_failed"
        ),
        "release_id": gate.release_id,
        "trace_id": trace_id,
        "snapshot_id": snapshot_id,
        "observation_id": observation_id,
        "delivery_status": delivery_status,
        "delivery_mode": "local_prepared_snapshot_no_pages" if local_snapshot_fallback else "text",
        "public_release_verified": "true" if public_release_verified else "false",
        "durable_receipt_verified": (
            "true" if guard_required and all_recipients_delivered else "false"
        ),
        "unknown_count": unknown if fj_delivery is None else 0,
        "delivered_count": delivered,
        "failed_count": failed,
        "alert_id": alert_id,
        "alert_budget": budget,
        # Keep the workflow output comma-delimited; the callback turns it
        # back into a bounded list and an empty value remains a true empty
        # list for delivered=1/failed=0 receipts.
        "failed_recipient_hashes": ",".join(failed_recipient_hashes),
        "notification_expected": "true",
        "notification_status": ("ready" if all_recipients_delivered else delivery_status),
        "notification_reason": ("sent" if delivery_status == "delivered" else "recipient_delivery_partial" if delivery_status == "partial" else "recipient_delivery_failed") if event else "no_trigger",
        "comparison_notification_key": claim.get("comparison_notification_key") if isinstance(claim, dict) else "",
        "material_changes": claim.get("material_changes") if isinstance(claim, dict) else [],
        "delivery_eligible": True,
        "suppression_reason": "",
        "event_key": alert_id,
        "notification_key": (
            str(fj_delivery.get("notification_key") or "")
            if fj_delivery is not None else delivery_claim_key
        ),
        "risk": event_risk,
    }
    if snapshot_transport is not None and fj_delivery is None and not local_snapshot_fallback:
        snapshot_issues = [
            issue
            for delivery in deliveries
            if (issue := getattr(delivery, "snapshot_error", None) or getattr(delivery, "error_class", None))
            in {"snapshot_publication_failed", "snapshot_confirmation_failed", "snapshot_send_timestamp_missing"}
        ]
        output["snapshot_issue_count"] = str(len(snapshot_issues))
        output["snapshot_issue_codes"] = ",".join(sorted(set(snapshot_issues)))
    if isinstance(event, dict) and str(event.get("source_key") or "").strip().casefold() == "financialjuice":
        output["financialjuice_delivery_trace"] = {
            "observation_id_hash": event.get("observation_id_hash"),
            "item_id": event.get("item_id"),
            "event_cluster_key": event.get("event_cluster_key"),
            "vendor_importance": event.get("vendor_importance"),
            "prstk_risk": event.get("prstk_risk"),
            "notification_reason": event.get("notification_reason"),
            "release_id": gate.release_id,
            "snapshot_id": snapshot_id,
            "delivery_status": delivery_status,
            "notification_key": fj_delivery.get("notification_key") if fj_delivery else None,
            "delivery_reasons": fj_delivery.get("reasons", []) if fj_delivery else [],
        }
    _write_decision_output(
        output,
        event=event,
        notification_status=output["notification_status"],
        notification_reason=output["notification_reason"],
        notification_expected=True,
        delivered_count=delivered,
        failed_count=failed,
        last_telegram_attempt_at=telegram_attempted_at,
        last_receipt_status=delivery_status,
    )
    write_event_lock_key(event)
    ledger_event = {
        **event,
        "trace_id": trace_id,
        "release_id": gate.release_id,
        "snapshot_id": snapshot_id,
        "delivery_status": delivery_status,
        "notification_key": delivery_claim_key,
    }
    if fj_delivery is not None:
        ledger_event["notification_key"] = fj_delivery.get("notification_key")
        ledger_event["delivery_receipts"] = fj_delivery.get("receipts", [])
    ledger.record_delivery(
        ledger_event,
        trace_id=trace_id,
        reason="scheduled_delivery",
    )
    try:
        ledger.save()
    except (OSError, ValueError):
        print("scheduled_delivery_error=scheduled_ledger_write_failed")
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare or deliver a scheduled brief")
    parser.add_argument("--slot", required=True)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--send-only", action="store_true")
    parser.add_argument("--snapshot", type=Path, default=Path("site/data/market.json"))
    parser.add_argument("--official-close-overrides", type=Path)
    parser.add_argument("--manifest", type=Path, default=Path("site/data/release-manifest.json"))
    parser.add_argument("--public-url", default=None)
    parser.add_argument("--slot-key", default=None)
    parser.add_argument("--slot-context", default=None)
    parser.add_argument(
        "--notification-requested",
        choices=("true", "false"),
        default=None,
        help="record whether this run was explicitly allowed to notify",
    )
    parser.add_argument(
        "--allow-local-snapshot-fallback",
        action="store_true",
        help="allow only a mandatory, evidence-complete scheduled report after local artifacts pass the release gate",
    )
    parser.add_argument(
        "--deployment-identity-verified",
        action="store_true",
        help="assert that this Pages deployment identity was verified by the workflow",
    )
    parser.add_argument(
        "--require-production-research",
        action="store_true",
        help="require a fresh production research artifact for research-only delivery",
    )
    args = parser.parse_args()
    if args.prepare_only == args.send_only:
        parser.error("choose exactly one of --prepare-only or --send-only")
    if args.prepare_only:
        context = None
        if args.slot_context:
            try:
                parsed = json.loads(args.slot_context)
                context = parsed if isinstance(parsed, dict) else None
            except (TypeError, ValueError):
                parser.error("--slot-context must be a JSON object")
        notification_requested = (
            None
            if args.notification_requested is None
            else args.notification_requested == "true"
        )
        prepare(
            args.slot,
            args.snapshot,
            slot_context=context,
            notification_requested=notification_requested,
            official_close_overrides=(
                json.loads(args.official_close_overrides.read_text(encoding="utf-8"))
                if args.official_close_overrides else None
            ),
        )
    else:
        snapshot_dashboard_url = os.getenv("DETECTOR_SNAPSHOT_PUBLIC_URL", "").strip()
        transport = None
        if snapshot_dashboard_url:
            public_url = urlsplit(snapshot_dashboard_url)
            if public_url.scheme != "https" or not public_url.hostname or public_url.query or public_url.fragment:
                raise ValueError("snapshot_dashboard_url_invalid")
            transport = http_snapshot_transport(
                f"https://{public_url.netloc}/internal/snapshots",
                os.getenv("DETECTOR_SNAPSHOT_TOKEN", ""),
            )
        send(
            args.snapshot,
            args.slot,
            args.manifest,
            args.public_url,
            require_production_research=args.require_production_research,
            slot_key=args.slot_key,
            allow_local_snapshot_fallback=args.allow_local_snapshot_fallback,
            deployment_identity_verified=args.deployment_identity_verified,
            snapshot_transport=transport,
            snapshot_dashboard_url=snapshot_dashboard_url,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
