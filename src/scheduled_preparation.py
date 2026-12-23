"""Bounded preparation coordinator for immutable scheduled market releases."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.market_source_watch import TAIPEI, prepared_close_dates, read_prepared_close_rows, watch_quote_updates
from src.prepare_timing import TIMING_ENV, read_prepare_phases
from src.schedule_contract import is_manual_explicit_resend

SCHEMA_VERSION = "scheduled-preparation-v1"


@dataclass(frozen=True)
class PreparationWindow:
    first_attempt_deadline: float
    overall_deadline: float
    source_check_deadline: float
    delivery_deadline: float


def preparation_window(
    slot: str, scheduled_for: str, started_at: float, *, manual_resend: bool = False,
) -> PreparationWindow:
    anchor = datetime.fromisoformat(scheduled_for.replace("Z", "+00:00"))
    if anchor.tzinfo is None or anchor.utcoffset() is None:
        raise ValueError("scheduled_anchor_timezone_missing")
    anchor_epoch = anchor.timestamp()
    # 2026-12-18 prepare_timeout_budget_exhausted root cause: the budget
    # was min(started+8m, anchor+25m), so a late start (GitHub schedule
    # delay, writer-queue wait, Chromium install) shrank preparation
    # below what the data fetch needs, and even an on-time start hard-
    # killed the prepare child at eight minutes with no retry outside
    # post_close.  The workflow step already allows fourteen minutes.
    # Guarantee the full bounded budget from the actual start for every
    # run (manual resend included); the canonical anchor remains the
    # report identity, the post_close official-source cutoff stays at
    # anchor+20m, and the downstream send window still blocks a stale
    # automatic report, so a very late start cannot send old news.
    max_prepare_seconds = 13 * 60
    overall_deadline = started_at + max_prepare_seconds
    delivery_deadline = max(anchor_epoch + 30 * 60, overall_deadline + 5 * 60)
    # The source check may use the early-prepare window up to the
    # scheduled send time, never past it: waiting anchor+20m for a
    # close that never publishes trades punctuality for stale data
    # that is already labelled (2026-12-22: sent 14:41 for 14:20).
    # Hard cutoff five minutes before the anchor so a rebuild plus
    # deploy/send still lands by the scheduled time (2026-12-23).
    source_check_deadline = anchor_epoch - 5 * 60
    if slot == "post_close" and not manual_resend:
        # First attempt eight minutes, leaving at least four minutes
        # for the one rebuild after a first-attempt timeout.
        first_attempt_deadline = min(started_at + 8 * 60, overall_deadline - 4 * 60)
    else:
        # No rebuild path outside post_close: give the single attempt
        # the whole budget except one minute for base revalidation.
        # Manual post_close resend takes the same path: prepare needs
        # ~8 minutes, so hard-killing the first attempt at eight
        # minutes left only ~5 minutes for a rebuild that re-runs the
        # same ~8-minute prepare -- a guaranteed second timeout
        # (2026-12-19 runs 50457803318, 50459555352, both
        # prepare_timeout_budget_exhausted).  Give the first attempt
        # the full budget instead; total length stays bounded by the
        # 13-minute budget and the workflow's 14-minute step limit.
        first_attempt_deadline = overall_deadline - 60
    return PreparationWindow(
        first_attempt_deadline=first_attempt_deadline,
        overall_deadline=overall_deadline,
        source_check_deadline=source_check_deadline,
        delivery_deadline=delivery_deadline,
    )


def _remaining(deadline: float, clock: Callable[[], float]) -> int:
    return max(0, int(deadline - clock()))


def _utc_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat()


def _read_key_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith(" "):
            key, value = line.split("=", 1)
            if key.replace("_", "").isalnum():
                values[key] = value
    return values


def _append_output(path: str, values: dict[str, Any]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as stream:
        for key, value in values.items():
            if "\n" in str(value) or "\r" in str(value):
                continue
            stream.write(f"{key}={value}\n")


def _append_summary(path: str, result: dict[str, Any], source_result: dict[str, Any] | None) -> None:
    if not path:
        return
    rendered = json.dumps(result, ensure_ascii=False, sort_keys=True)
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write("### Scheduled preparation coordinator\n\n```json\n")
        stream.write(rendered + "\n```\n")
        if source_result is not None:
            stream.write("\n末次官方來源證據：\n\n```json\n")
            stream.write(json.dumps(source_result, ensure_ascii=False, sort_keys=True) + "\n```\n")


def _persist_result(path: str, result: dict[str, Any]) -> None:
    if not path:
        return
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(destination)


def _run_command(
    command: Sequence[str], *, timeout_seconds: int, env: dict[str, str],
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> subprocess.CompletedProcess[str]:
    # Callers inspect stdout for commands such as git rev-parse. Capture both
    # streams explicitly so result handling never depends on subprocess defaults.
    return run(
        command, timeout=max(1, timeout_seconds), env=env, check=False,
        text=True, encoding="utf-8", errors="replace", capture_output=True,
    )


def _resolved_commit(result: subprocess.CompletedProcess[str]) -> str:
    if result.returncode != 0:
        return ""
    value = (result.stdout or "").strip()
    return value.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", value) else ""


def coordinate_preparation(
    *,
    slot: str,
    scheduled_for: str,
    slot_context: str,
    notification_requested: str,
    snapshot_path: str,
    data_release_branch: str,
    initial_source_status: str,
    environ: dict[str, str] | None = None,
    clock: Callable[[], float] = time.time,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    popen: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
) -> tuple[dict[str, Any], int]:
    """Prepare, optionally rebuild once, and verify one immutable data base."""
    env = dict(os.environ if environ is None else environ)
    started_at = clock()
    try:
        parsed_context = json.loads(slot_context) if slot_context else {}
    except ValueError:
        parsed_context = {}
    manual_resend = isinstance(parsed_context, dict) and is_manual_explicit_resend(parsed_context)
    window = preparation_window(slot, scheduled_for, started_at, manual_resend=manual_resend)
    source_process: subprocess.Popen[Any] | None = None
    source_path: Path | None = None
    temp_paths: list[Path] = []
    stage = "initialize"
    stage_started_at = started_at
    stage_deadline = window.first_attempt_deadline
    stage_attempt = 0
    stage_history: list[dict[str, Any]] = []
    prepare_timings: dict[str, list[dict[str, str | int]]] = {}
    attempt = 0
    rebuild_reason = "none"
    source_status = "not_required"
    base_sha = ""
    current_sha = ""
    latest_values: dict[str, str] = {}
    source_result: dict[str, Any] | None = None
    source_probe: dict[str, Any] = {}
    source_updates: dict[str, Any] = {}
    overrides: dict[str, Any] = {}
    unapplied_source_updates: dict[str, Any] = {}
    source_conflicts: list[dict[str, Any]] = []
    regressed_closes: dict[str, str | None] = {}
    first_current_closes: set[str] = set()
    market_now = datetime.fromtimestamp(started_at, TAIPEI)
    market_date = market_now.date().isoformat()
    first_candidate: dict[str, str] = {}
    first_revalidated_base_sha = ""
    failure_reason = ""
    legacy_outer_annotation = ""

    def close_stage(current: float) -> None:
        record = {
            "stage": stage,
            "started_at": _utc_timestamp(stage_started_at),
            "finished_at": _utc_timestamp(current),
            "duration_seconds": max(0, round(current - stage_started_at, 3)),
        }
        if slot == "post_close":
            record.update({
                "attempt": stage_attempt,
                "deadline_at": _utc_timestamp(stage_deadline),
                "starting_budget_seconds": max(0, int(stage_deadline - stage_started_at)),
                "remaining_budget_seconds": max(0, int(stage_deadline - current)),
            })
        stage_history.append(record)

    def enter_stage(name: str, deadline: float) -> None:
        nonlocal stage, stage_started_at, stage_deadline, stage_attempt
        current = clock()
        close_stage(current)
        stage, stage_started_at, stage_deadline, stage_attempt = name, current, deadline, attempt

    def run_before_deadline(
        command: Sequence[str], deadline: float, *, command_env: dict[str, str] = env,
    ) -> subprocess.CompletedProcess[str]:
        remaining = _remaining(deadline, clock)
        if slot == "post_close" and remaining <= 0:
            raise subprocess.TimeoutExpired(command, 0)
        result = _run_command(command, timeout_seconds=remaining, env=command_env, run=run)
        if slot == "post_close" and clock() >= deadline:
            raise subprocess.TimeoutExpired(command, remaining)
        return result

    def source_check_context() -> dict[str, Any]:
        return {
            "rebuild_reason": rebuild_reason,
            "source_check_status": source_status,
            "source_check_changed_candidate": bool(source_updates),
            "source_check_evidence_sha256": hashlib.sha256(
                json.dumps(source_result, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest() if source_result else "",
        }

    def result_context(*, ready: bool = False) -> dict[str, Any]:
        context = {
            "started_at": _utc_timestamp(started_at),
            "finished_at": _utc_timestamp(clock()),
            "source_check_deadline": _utc_timestamp(window.source_check_deadline),
            "delivery_deadline": _utc_timestamp(window.delivery_deadline),
            "remaining_budget_seconds": _remaining(window.overall_deadline, clock),
            "rebuild_count": max(0, attempt - 1),
            "first_failure_reason": failure_reason,
            "candidate_identity": {
                "snapshot_id": latest_values.get("snapshot_id", ""),
                "data_release_sha": base_sha or "unknown",
            },
            "stage_history": list(stage_history),
        }
        if prepare_timings:
            context["prepare_phase_timings"] = prepare_timings
        if ready or slot == "post_close":
            context.update(source_check_context())
        if slot == "post_close":
            context.update({
                "preparation_deadline": _utc_timestamp(window.overall_deadline),
                "source_probe_checked_at": source_probe.get("checked_at"),
                "source_updates": source_updates,
                "unapplied_source_updates": unapplied_source_updates,
                "source_conflicts": source_conflicts,
                "first_current_close_tickers": sorted(first_current_closes),
                "regressed_close_dates": regressed_closes,
                "first_candidate_identity": first_candidate,
                "first_revalidated_base_sha": first_revalidated_base_sha,
            })
        return context

    if slot == "post_close" and initial_source_status != "both_official_closes_available":
        source_file = tempfile.NamedTemporaryFile(prefix="prstk-final-source-", suffix=".json", delete=False)
        source_file.close()
        source_path = Path(source_file.name)
        temp_paths.append(source_path)
        source_env = dict(env)
        for name in (
            "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_IDS",
            "TELEGRAM_SUBSCRIBERS_PATH", "PUBLIC_OBSERVATIONS_SHARED_SECRET", "RECEIPT_CALLBACK_URL",
            "RAILWAY_STATUS_URL", "RAILWAY_STATUS_SHARED_SECRET", "DELIVERY_RECEIPT_SHARED_SECRET",
            "RAILWAY_OBSERVATIONS_URL", "PUBLIC_OBSERVATIONS_URL", "GITHUB_TOKEN", "GH_TOKEN",
            "GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT",
        ):
            source_env[name] = ""
        try:
            source_process = popen(
                [sys.executable, "-m", "src.market_source_watch", "--scheduled-for", scheduled_for,
                 "--final-source-check", "--result-file", str(source_path)],
                env=source_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            source_status = "source_watch_start_failed"

    try:
        for attempt in (1, 2):
            deadline = window.first_attempt_deadline if attempt == 1 else window.overall_deadline
            if attempt == 2 and slot == "post_close":
                latest_values = {}
                base_sha = current_sha = ""
            enter_stage("budget_check", deadline)
            if _remaining(deadline, clock) <= 0:
                failure_reason = "prepare_budget_exhausted_reserve_required"
                break

            enter_stage("restore", deadline)
            restored = run_before_deadline(
                [sys.executable, "-m", "src.data_release", "--restore", "--branch", data_release_branch,
                 "--include", "site/data"], deadline,
            )
            if restored.returncode != 0:
                failure_reason = "data_release_restore_failed"
                break
            if slot == "post_close":
                try:
                    restore_result = json.loads(restored.stdout or "")
                except ValueError:
                    restore_result = None
                if not isinstance(restore_result, dict) or restore_result.get("restored") is not True:
                    failure_reason = "data_release_restore_failed"
                    break

            enter_stage("base_lookup", deadline)
            remote_ref = f"refs/remotes/origin/{data_release_branch}"
            fetch_command = ["git", "fetch", "--no-tags", "origin", f"refs/heads/{data_release_branch}:{remote_ref}"]
            resolve_command = ["git", "rev-parse", remote_ref]
            # Restore already fetched and checked out this ref. Pin its SHA
            # before any further fetch can move the ref past the restored data.
            if slot != "post_close" and run_before_deadline(fetch_command, deadline).returncode != 0:
                failure_reason = "data_release_base_lookup_failed"
                break
            resolved = run_before_deadline(resolve_command, deadline)
            base_sha = _resolved_commit(resolved)
            if resolved.returncode != 0:
                failure_reason = "data_release_base_lookup_failed"
                break
            if not base_sha:
                failure_reason = "data_release_base_lookup_output_invalid"
                break

            enter_stage("prepare", deadline)
            output_file = tempfile.NamedTemporaryFile(prefix="prstk-prepare-output-", delete=False)
            output_file.close()
            output_path = Path(output_file.name)
            temp_paths.append(output_path)
            child_env = dict(env)
            child_env["GITHUB_OUTPUT"] = str(output_path)
            if slot in {"pre_open", "post_close"}:
                child_env[TIMING_ENV] = "1"
            command = [
                sys.executable, "-m", "src.scheduled_delivery", "--slot", slot, "--prepare-only",
                "--slot-context", slot_context, "--notification-requested", notification_requested,
                "--snapshot", snapshot_path,
            ]
            if attempt == 2 and overrides:
                override_file = tempfile.NamedTemporaryFile(
                    prefix="prstk-official-close-overrides-", suffix=".json", delete=False,
                )
                override_file.close()
                override_path = Path(override_file.name)
                temp_paths.append(override_path)
                override_path.write_text(json.dumps(overrides, ensure_ascii=False), encoding="utf-8")
                command.extend(["--official-close-overrides", str(override_path)])
            first_prepare_timed_out = False
            try:
                prepared = run_before_deadline(command, deadline, command_env=child_env)
            except subprocess.TimeoutExpired as exc:
                if slot != "post_close" or attempt != 1:
                    raise
                first_prepare_timed_out = True
                if phases := read_prepare_phases(exc.stdout):
                    prepare_timings[str(attempt)] = phases
            else:
                if slot in {"pre_open", "post_close"} and (phases := read_prepare_phases(prepared.stdout)):
                    prepare_timings[str(attempt)] = phases
                latest_values = _read_key_values(output_path)
                if prepared.returncode != 0 or latest_values.get("prepared") != "true":
                    failure_reason = latest_values.get("reason") or "scheduled_delivery_prepare_contract_failed"
                    # One automatic retry before the anchor when the quality
                    # gate rejected a majority-missing snapshot (2026-12-23
                    # us_premarket failed 20:51 with no retry and 21:00 had
                    # no message). Fresh fetch may recover transient source
                    # failures; downstream ledger/idempotency dedupes sends.
                    if (
                        attempt == 1 and slot != "post_close" and not manual_resend
                        and failure_reason.startswith("quality_gate:")
                        and _remaining(window.overall_deadline, clock) > 4 * 60
                    ):
                        rebuild_reason = "quality_gate_retry"
                        failure_reason = ""
                        latest_values = {}
                        continue
                    break
                if not latest_values.get("snapshot_id"):
                    failure_reason = "prepared_snapshot_identity_missing"
                    break
                if attempt == 1:
                    first_candidate = {"snapshot_id": latest_values["snapshot_id"], "data_release_sha": base_sha}

            if attempt == 1 and source_process is not None:
                enter_stage("final_source_check", window.overall_deadline)
                # Keep the final watcher alive through the scheduled send
                # time when the first preparation ends early; never wait
                # past it. Its bounded source requests may finish up to
                # 45s later, subject to the shared preparation window.
                until_source_cutoff = window.source_check_deadline - clock()
                source_wait = max(0, min(
                    until_source_cutoff + 45,
                    _remaining(window.overall_deadline, clock),
                ))
                try:
                    source_process.wait(timeout=source_wait)
                except subprocess.TimeoutExpired:
                    source_status = "source_watch_deadline_exceeded"
                    source_process.terminate()
                    source_process.wait(timeout=2)
                else:
                    if source_path and source_path.is_file():
                        try:
                            parsed = json.loads(source_path.read_text(encoding="utf-8"))
                            if not isinstance(parsed, dict):
                                raise ValueError("source_watch_result_invalid")
                            source_result = parsed
                            source_status = str(source_result.get("status") or "unknown")
                            probe = source_result.get("last_probe")
                            if isinstance(probe, dict):
                                source_probe = probe
                        except (OSError, ValueError):
                            source_status = "source_watch_result_invalid"
                    else:
                        source_status = "source_watch_result_missing"

            if slot == "post_close":
                enter_stage("source_comparison", window.overall_deadline)
                if attempt == 1:
                    futures_attempts = source_probe.get("futures_attempts")
                    if isinstance(futures_attempts, list):
                        source_conflicts = [
                            item for item in futures_attempts
                            if isinstance(item, dict) and item.get("source") == "taifex_official_comparison"
                            and item.get("outcome") == "same_day_official_conflict"
                            and item.get("observed_date") == market_date
                        ]
                    if source_conflicts:
                        failure_reason = "official_close_source_conflict"
                        break
                if first_prepare_timed_out:
                    # Never read or publish a candidate produced by a timed-out child.
                    # Rebuild once from a fresh release base, within the unchanged
                    # preparation deadline; reserve at least four minutes for it.
                    if _remaining(window.overall_deadline, clock) < 4 * 60:
                        failure_reason = "prepare_timeout_budget_exhausted"
                        break
                    overrides, source_updates = watch_quote_updates(
                        source_probe, {}, now=market_now, require_complete=True,
                    )
                    rebuild_reason = "first_prepare_timeout"
                    continue
                try:
                    close_rows = read_prepared_close_rows(snapshot_path)
                except (OSError, ValueError):
                    failure_reason = "prepared_snapshot_unreadable"
                    break
                close_dates = prepared_close_dates(close_rows)
                if attempt == 1:
                    first_current_closes = {
                        ticker for ticker, observed_date in close_dates.items() if observed_date == market_date
                    }
                    overrides, source_updates = watch_quote_updates(source_probe, close_rows, now=market_now)
                else:
                    regressed_closes = {
                        ticker: close_dates.get(ticker) or None for ticker in sorted(first_current_closes)
                        if close_dates.get(ticker) != market_date
                    }
                    # Validate all verified watcher closes, including siblings
                    # that matched attempt one and did not cause its rebuild.
                    _, unapplied_source_updates = watch_quote_updates(
                        source_probe, close_rows, now=market_now, require_complete=True,
                    )
                    if regressed_closes:
                        failure_reason = "prepared_close_regressed_after_rebuild"
                        break
                    if unapplied_source_updates:
                        failure_reason = "prepared_source_superseded_after_rebuild"
                        break

            enter_stage("base_revalidation", window.overall_deadline)
            if _remaining(window.overall_deadline, clock) <= 0:
                failure_reason = "prepare_budget_exhausted_reserve_required"
                break
            fetched = run_before_deadline(fetch_command, window.overall_deadline)
            resolved = run_before_deadline(resolve_command, window.overall_deadline)
            current_sha = _resolved_commit(resolved)
            if fetched.returncode != 0 or resolved.returncode != 0:
                failure_reason = "data_release_base_lookup_failed"
                break
            if not current_sha:
                failure_reason = "data_release_base_lookup_output_invalid"
                break

            base_changed = current_sha != base_sha
            if attempt == 1:
                first_revalidated_base_sha = current_sha
            if attempt == 1 and (overrides or base_changed) and (
                slot == "post_close" or _remaining(window.overall_deadline, clock) > 0
            ):
                rebuild_reason = "source_update_and_base_update" if overrides and base_changed else (
                    "verified_source_update" if overrides else "release_base_update"
                )
                continue
            if base_changed:
                failure_reason = "prepared_base_changed_twice_during_prepare"
                break

            enter_stage("complete", window.overall_deadline)
            close_stage(clock())
            latest_values.update({
                "prepared": "true", "data_release_sha": base_sha,
                "data_release_base_sha": base_sha, "data_release_current_sha": current_sha,
                "base_current": "true", "preparation_stage": "complete",
                "preparation_attempts": str(attempt), "rebuild_attempts": str(attempt - 1),
                "source_rebuild_attempts": str(int(attempt == 2 and bool(overrides))),
            })
            latest_values.pop("reason", None)
            latest_values.pop("prepare_failure_reason", None)
            # The terminal classifier must never see a prepared run without
            # a canonical obligation: early prepare exits historically
            # omitted it and the run failed as
            # prepared_run_missing_canonical_delivery_obligation even when
            # the report was ready (or already delivered).
            if not latest_values.get("delivery_obligation"):
                latest_values["delivery_obligation"] = (
                    "report_required"
                    if latest_values.get("notification_expected") == "true"
                    else "expected_skip"
                )
                latest_values.setdefault(
                    "obligation_reason", "inferred_from_notification_expectation",
                )
            _append_output(env.get("GITHUB_OUTPUT", ""), latest_values)
            result = {
                **result_context(ready=True),
                "schema_version": SCHEMA_VERSION, "status": "ready", "reason": "prepared_release_current",
                "slot": slot, "attempts": attempt,
                "base_sha": base_sha, "snapshot_id": latest_values["snapshot_id"],
                "remaining_seconds": _remaining(window.overall_deadline, clock),
            }
            _append_summary(env.get("GITHUB_STEP_SUMMARY", ""), result, source_result)
            _persist_result(env.get("PREPARATION_RESULT_PATH", ""), result)
            return result, 0

        if not failure_reason:
            failure_reason = "scheduled_prepare_state_machine_exhausted"
    except subprocess.TimeoutExpired as exc:
        if slot in {"pre_open", "post_close"} and stage == "prepare" and (phases := read_prepare_phases(exc.stdout)):
            prepare_timings[str(attempt)] = phases
        if slot != "post_close" and stage != "prepare":
            legacy_outer_annotation = f" ({type(exc).__name__})"
        failure_reason = "prepare_timeout_budget_exhausted" if stage == "prepare" else f"{stage}_timeout"
    except OSError:
        if slot != "post_close":
            raise
        failure_reason = f"{stage}_io_error"
    finally:
        if source_process is not None and source_process.poll() is None:
            source_process.terminate()
            try:
                source_process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                source_process.kill()
                source_process.wait(timeout=2)
        for path in temp_paths:
            path.unlink(missing_ok=True)

    close_stage(clock())
    failed_values = {
        **latest_values,
        "prepared": "false", "reason": failure_reason,
        "prepare_failure_reason": failure_reason, "preparation_stage": stage,
        "preparation_attempts": str(attempt), "data_release_base_sha": base_sha or "unknown",
        "data_release_current_sha": current_sha or "unknown", "base_current": "false",
    }
    if not legacy_outer_annotation:
        failed_values["notification_expected"] = latest_values.get("notification_expected", "true")
    if not failed_values.get("delivery_obligation"):
        failed_values["delivery_obligation"] = "blocked"
        failed_values.setdefault("obligation_reason", failure_reason)
    _append_output(env.get("GITHUB_OUTPUT", ""), failed_values)
    print(f"::error::scheduled_prepare_failed:{failure_reason}{legacy_outer_annotation}")
    result = {
        **result_context(),
        "schema_version": SCHEMA_VERSION, "status": "failed", "reason": failure_reason, "stage": stage,
    }
    if not legacy_outer_annotation:
        result.update({
            "attempts": attempt, "base_sha": base_sha or "unknown",
            "current_sha": current_sha or "unknown", "source_check_status": source_status,
            "remaining_seconds": _remaining(window.overall_deadline, clock),
        })
    if slot == "post_close":
        result["slot"] = slot
    _append_summary(env.get("GITHUB_STEP_SUMMARY", ""), result, source_result)
    _persist_result(env.get("PREPARATION_RESULT_PATH", ""), result)
    return result, 1


def main() -> int:
    required = ("SLOT", "SCHEDULED_FOR_AT", "SLOT_CONTEXT", "SNAPSHOT_PATH", "DATA_RELEASE_BRANCH")
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        result = {
            "schema_version": SCHEMA_VERSION, "status": "failed",
            "reason": f"scheduled_prepare_invalid_context_{'_'.join(missing)}", "stage": "context",
        }
        _persist_result(os.environ.get("PREPARATION_RESULT_PATH", ""), result)
        print(f"::error::{result['reason']}")
        return 1
    _, status = coordinate_preparation(
        slot=os.environ["SLOT"], scheduled_for=os.environ["SCHEDULED_FOR_AT"],
        slot_context=os.environ["SLOT_CONTEXT"],
        notification_requested="true" if os.environ.get("NOTIFY") == "true" else "false",
        snapshot_path=os.environ["SNAPSHOT_PATH"], data_release_branch=os.environ["DATA_RELEASE_BRANCH"],
        initial_source_status=os.environ.get("OFFICIAL_CLOSE_WATCH_STATUS", "unknown"),
    )
    return status


if __name__ == "__main__":
    raise SystemExit(main())
