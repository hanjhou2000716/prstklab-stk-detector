"""Choose one safe Official monitor dispatch for a completed Gmail sync."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class DispatchDecision:
    should_dispatch: bool
    reason: str
    payload_reason: str


def _is_true(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.strip().casefold() == "true")


def _positive_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _has_refs(value: Any) -> bool:
    return isinstance(value, list) and bool(value)


def candidate_ready(result: dict[str, Any]) -> bool:
    diagnostics = result.get("candidate_diagnostics")
    if not isinstance(diagnostics, dict):
        diagnostics = {}
    counts = diagnostics.get("counts")
    if not isinstance(counts, dict):
        counts = {}

    if any(
        _positive_integer(result.get(key))
        for key in ("material_candidate_count", "priority_candidate_count")
    ):
        return True
    if _positive_integer(counts.get("priority_candidate_detected")):
        return True

    return any(
        _has_refs(value)
        for value in (
            result.get("priority_event_refs"),
            diagnostics.get("priority_event_refs"),
        )
    )


def durable_recovery_pending(result: dict[str, Any]) -> bool:
    """Return whether durable delivery work needs an immediate monitor wakeup."""
    diagnostics = result.get("candidate_diagnostics")
    if not isinstance(diagnostics, dict):
        diagnostics = {}

    if _positive_integer(result.get("priority_pending_count")):
        return True
    if any(
        _has_refs(value)
        for value in (
            result.get("priority_pending_refs"),
            diagnostics.get("priority_pending_refs"),
        )
    ):
        return True
    return str(result.get("priority_recovery_status") or "").strip().casefold() in {
        "retry_pending",
        "pending",
        "recovery_pending",
    } or str(result.get("recovery_status") or "").strip().casefold() == "retry_pending"


def resolve_dispatch(
    *,
    event_name: str,
    notify: bool,
    latest_financialjuice: bool,
    manual_replay_count: int,
    has_candidate: bool,
    has_durable_recovery: bool = False,
) -> DispatchDecision:
    """Return one wakeup for new work; intraday gaps are checked separately."""
    if latest_financialjuice or manual_replay_count > 0:
        return DispatchDecision(False, "manual_replay_suppressed", "")
    if not notify:
        return DispatchDecision(False, "notify_disabled", "")
    if has_candidate:
        return DispatchDecision(
            True,
            "reviewed_candidate",
            "gmail-reviewed-observation-or-recovery",
        )
    if has_durable_recovery:
        return DispatchDecision(
            True,
            "durable_recovery_pending",
            "gmail-durable-recovery-pending",
        )
    if event_name in {"schedule", "repository_dispatch"}:
        return DispatchDecision(False, "monitor_schedule_covers_poll", "")
    return DispatchDecision(False, "manual_run_without_candidate", "")


def _event_latest_replay(event: dict[str, Any]) -> bool:
    inputs = event.get("inputs")
    payload = event.get("client_payload")
    return any(
        _is_true(container.get("latest_financialjuice"))
        for container in (inputs, payload)
        if isinstance(container, dict)
    )


def _manual_replay_count(result: dict[str, Any]) -> int:
    diagnostics = result.get("candidate_diagnostics")
    if not isinstance(diagnostics, dict):
        return 0
    counts = diagnostics.get("counts")
    if not isinstance(counts, dict):
        return 0
    value = counts.get("manual_replay")
    return value if _positive_integer(value) else 0


def _metadata(path: str) -> dict[str, Any]:
    raw = subprocess.check_output(
        ["gh", "api", "repos/{owner}/{repo}/actions/" + path],
        timeout=10, stderr=subprocess.DEVNULL,
    )
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid Actions metadata")
    return data


def intraday_backup(decision: DispatchDecision, now: datetime) -> DispatchDecision:
    """Only fill a missing automatic scan in the current Taiwan five-minute bucket."""
    if (decision.reason != "monitor_schedule_covers_poll"
            or os.getenv("GITHUB_EVENT_NAME") != "repository_dispatch"
            or os.getenv("GITHUB_RUN_ATTEMPT") != "1"
            or os.getenv("GITHUB_REF") != "refs/heads/main"):
        return decision
    local = now.astimezone(ZoneInfo("Asia/Taipei"))
    if local.weekday() >= 5 or not time(8, 45) <= local.time() <= time(13, 30):
        return decision
    start = now.astimezone(UTC).replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    run_id = os.environ["GITHUB_RUN_ID"]
    try:
        run = _metadata(f"runs/{int(run_id)}")
        created = datetime.fromisoformat(str(run["created_at"]))
        if str(run["id"]) != run_id or not start <= created <= now:
            return DispatchDecision(False, "intraday_tick_stale", "")
        result = _metadata(
            "workflows/official-event-monitor.yml/runs?branch=main&per_page=100"
            f"&created=%3E%3D{start:%Y-%m-%dT%H:%M:%SZ}"
        )
        rows = result["workflow_runs"]
        if not isinstance(rows, list) or len(rows) != result["total_count"]:
            raise ValueError("incomplete monitor history")
        if any(row["event"] in ("schedule", "repository_dispatch") for row in rows):
            return DispatchDecision(False, "intraday_scan_present", "")
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as exc:
        raise SystemExit("intraday_monitor_history_unavailable") from exc
    return DispatchDecision(True, "intraday_scan_missing", "taiwan-intraday-backup")


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("usage: official_monitor_dispatch.py <gmail-sync-result.json>")

    result = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if not event_path:
        raise SystemExit("GITHUB_EVENT_PATH is required")
    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    if not isinstance(result, dict) or not isinstance(event, dict):
        raise SystemExit("Gmail result and GitHub event must be JSON objects")

    decision = resolve_dispatch(
        event_name=os.environ.get("GITHUB_EVENT_NAME", ""),
        notify=_is_true(os.environ.get("NOTIFY")),
        latest_financialjuice=_event_latest_replay(event),
        manual_replay_count=_manual_replay_count(result),
        has_candidate=candidate_ready(result),
        has_durable_recovery=durable_recovery_pending(result),
    )
    now = datetime.now(UTC)
    decision = intraday_backup(decision, now)
    if decision.reason == "intraday_scan_missing" and int(datetime.now(UTC).timestamp()) // 300 != int(now.timestamp()) // 300:
        decision = DispatchDecision(False, "intraday_tick_stale", "")
    print(json.dumps(asdict(decision), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
