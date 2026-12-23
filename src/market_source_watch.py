"""Bounded, read-only pre-queue watch for official Taiwan close publication."""

from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from datetime import time as wall_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

TAIPEI = ZoneInfo("Asia/Taipei")
# Hard cutoffs before the 14:20 anchor (2026-12-23: the pre-queue watch
# waited until 14:21 for both official closes, so prepare/deploy/send
# could not start until after the scheduled time and TG went out 14:26).
# Release by 14:12 pre-queue / 14:15 overlapped-final with whatever is
# already verified; stale values stay date-labelled downstream.
WATCH_CUTOFF_BEFORE_ANCHOR = timedelta(minutes=8)
FINAL_SOURCE_CHECK_CUTOFF_BEFORE_ANCHOR = timedelta(minutes=5)
POLL_SECONDS = 60


def _parse_anchor(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("scheduled_for_must_include_timezone")
    return parsed.astimezone(TAIPEI)


def _latest_twse_session(anchor: datetime) -> str | None:
    from src.market_data import get_market_status

    candidate = anchor.date()
    for _ in range(20):
        status = get_market_status("taiwan", today=candidate)
        if status.get("calendar_status") == "confirmed_open":
            if candidate < anchor.date() or anchor.time() >= wall_time(13, 30):
                return candidate.isoformat()
        elif status.get("calendar_status") != "confirmed_closed":
            return None
        candidate -= timedelta(days=1)
    return None


def _latest_taifex_session(anchor: datetime) -> str | None:
    from src.taifex_calendar import get_taifex_index_futures_status

    candidate = anchor.date()
    for _ in range(20):
        status = get_taifex_index_futures_status(
            today=candidate,
            now=datetime.combine(candidate, anchor.timetz().replace(tzinfo=None), TAIPEI),
        )
        if status.get("calendar_status") == "confirmed_open":
            if candidate < anchor.date() or anchor.time() >= wall_time(13, 45):
                return candidate.isoformat()
        elif status.get("calendar_status") != "confirmed_closed":
            return None
        candidate -= timedelta(days=1)
    return None


def _probe(
    cash_target: str, futures_target: str, *, reference_now: datetime | None = None,
) -> dict[str, Any]:
    from src.taifex_daily import fetch_latest_verified_txf
    from src.taiwan_market_statistics import fetch_twse_taiex_recent_close

    session = requests.Session()
    cash_attempts: list[dict[str, str]] = []
    futures_attempts: list[dict[str, str]] = []
    cash_quote = fetch_twse_taiex_recent_close(
        target_date=cash_target, session=session, diagnostics=cash_attempts,
    )
    futures_quote = fetch_latest_verified_txf(
        session=session, now=reference_now or datetime.now(TAIPEI),
        diagnostics=futures_attempts, target_date=futures_target,
    )
    cash_date = str(cash_quote.get("quote_date") or "")[:10] if cash_quote else ""
    futures_date = str(futures_quote.get("quote_date") or "")[:10] if futures_quote else ""

    def compact_quote(quote: dict[str, Any] | None) -> dict[str, Any] | None:
        if not quote:
            return None
        fields = (
            "ticker", "name", "market", "currency", "quote_date", "price", "change", "change_percent",
            "previous_close", "quote_time", "quote_basis", "instrument_id", "freshness",
            "data_status", "source", "source_tier", "quote_source", "source_label", "source_url",
            "contract_month", "session", "contract_basis", "quote_delayed", "backup_used",
            "official_fallback_used", "routine_eligible", "alert_eligible",
        )
        compact = {key: quote[key] for key in fields if key in quote}
        attempts = cash_attempts if str(quote.get("ticker") or "") == "TAIEX" else futures_attempts
        compact["source_attempts"] = attempts
        return compact

    return {
        "checked_at": datetime.now(TAIPEI).isoformat(),
        "cash_target_date": cash_target,
        "cash_observed_date": cash_date or None,
        "cash_target_available": cash_date == cash_target,
        "cash_quote": compact_quote(cash_quote),
        "cash_attempts": cash_attempts,
        "futures_target_date": futures_target,
        "futures_observed_date": futures_date or None,
        "futures_target_available": futures_date == futures_target,
        "futures_quote": compact_quote(futures_quote),
        "futures_attempts": futures_attempts,
    }


def _snapshot_quote_date(row: dict[str, Any]) -> str:
    for field in ("quote_date", "quote_time"):
        try:
            return date.fromisoformat(str(row.get(field) or "")[:10]).isoformat()
        except ValueError:
            continue
    return ""


def read_prepared_close_rows(snapshot_path: str) -> dict[str, dict[str, Any]]:
    snapshot = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
    rows = snapshot.get("indices") if isinstance(snapshot, dict) else None
    if not isinstance(rows, list):
        raise ValueError("prepared_snapshot_indices_missing")
    return {
        str(row["ticker"]).upper(): row for row in rows
        if isinstance(row, dict) and str(row.get("ticker") or "").upper() in {"TAIEX", "TXF"}
    }


def prepared_close_dates(rows: dict[str, dict[str, Any]]) -> dict[str, str]:
    from src.market_data import close_number

    return {
        ticker: _snapshot_quote_date(row) for ticker, row in rows.items()
        if (close_number(row.get("price")) or 0) > 0
        and (ticker != "TXF" or row.get("session") == "regular")
    }


def watch_quote_updates(
    probe: dict[str, Any], existing: dict[str, dict[str, Any]], *, now: datetime,
    require_complete: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return verified same-day overrides and the fields justifying each one."""
    from src.market_data import close_number, verified_same_day_close

    overrides: dict[str, Any] = {}
    updates: dict[str, Any] = {}
    for ticker, key in (("TAIEX", "cash_quote"), ("TXF", "futures_quote")):
        candidate = verified_same_day_close(probe.get(key), ticker, now=now)
        if candidate is None:
            continue
        previous = existing.get(ticker, {})
        candidate_date = candidate["quote_date"]
        previous_date = _snapshot_quote_date(previous)
        if previous_date > candidate_date and not require_complete:
            continue
        differences: dict[str, Any] = {}
        if previous_date != candidate_date:
            differences["quote_date"] = {"before": previous_date or None, "after": candidate_date}
        for field in ("price", "change", "change_percent"):
            before = close_number(previous.get(field))
            after = close_number(candidate.get(field))
            # A same-close provider can omit calculated changes. An absent
            # price is distinct because the snapshot lacks the close itself.
            if after is not None and before != after and (before is not None or field == "price" or require_complete):
                differences[field] = {"before": before, "after": after}
        if ticker == "TXF":
            for field in ("contract_month", "session"):
                before_label = str(previous.get(field) or "")
                after_label = str(candidate.get(field) or "")
                if before_label != after_label:
                    differences[field] = {"before": before_label or None, "after": after_label}
        if differences:
            overrides[key] = candidate
            updates[ticker] = {
                "quote_date": candidate_date,
                "quote_time": candidate.get("quote_time"),
                "source_attempts": candidate["source_attempts"],
                "changed_fields": differences,
            }
    return overrides, updates


def watch_until(
    *, deadline: datetime, probe: Callable[[], dict[str, Any]],
    now: Callable[[], datetime] = lambda: datetime.now(TAIPEI),
    sleep: Callable[[float], None] = time.sleep,
    interval_seconds: int = POLL_SECONDS,
    stop_when_complete: bool = True,
) -> dict[str, Any]:
    """Probe immediately, then at a bounded cadence through the fixed cutoff."""
    started = now()
    attempts = 0
    last: dict[str, Any] = {}
    while True:
        current = now()
        if current > deadline:
            return {
                "status": "source_watch_cutoff_reached",
                "attempts": attempts,
                "last_probe": last,
                "watch_started_at": started.isoformat(),
                "watch_finished_at": current.isoformat(),
            }
        attempts += 1
        try:
            last = probe()
        except Exception as exc:  # A read-only probe must never bypass normal prepare.
            last = {"probe_error": type(exc).__name__}
        if (
            stop_when_complete
            and last.get("cash_target_available") is True
            and last.get("futures_target_available") is True
        ):
            return {
                "status": "both_official_closes_available",
                "attempts": attempts,
                "last_probe": last,
                "watch_started_at": started.isoformat(),
                "watch_finished_at": now().isoformat(),
            }
        current = now()
        remaining = (deadline - current).total_seconds()
        if remaining <= 0:
            return {
                "status": "source_watch_cutoff_reached",
                "attempts": attempts,
                "last_probe": last,
                "watch_started_at": started.isoformat(),
                "watch_finished_at": current.isoformat(),
            }
        sleep(min(float(interval_seconds), remaining))


def run_watch(
    scheduled_for: str, *, probe: Callable[..., dict[str, Any]] = _probe,
    final_source_check: bool = False,
) -> dict[str, Any]:
    anchor = _parse_anchor(scheduled_for)
    cash_target = _latest_twse_session(anchor)
    futures_target = _latest_taifex_session(anchor)
    if not cash_target or not futures_target:
        return {
            "status": "exchange_calendar_unverified",
            "cash_target_date": cash_target,
            "futures_target_date": futures_target,
            "attempts": 0,
        }
    deadline = anchor - (
        FINAL_SOURCE_CHECK_CUTOFF_BEFORE_ANCHOR
        if final_source_check else WATCH_CUTOFF_BEFORE_ANCHOR
    )
    # A closed-market anchor has no new same-day close to wait for. Still make
    # one read-only check so the final snapshot can reuse safely available data.
    if cash_target < anchor.date().isoformat() and futures_target < anchor.date().isoformat():
        try:
            result = probe(cash_target, futures_target)
            return {"status": "no_same_day_session_to_wait_for", "attempts": 1, "last_probe": result}
        except Exception as exc:
            return {"status": "read_only_probe_failed", "attempts": 1, "error": type(exc).__name__}
    probe_call = (
        (lambda: probe(cash_target, futures_target, reference_now=anchor))
        if probe is _probe
        else (lambda: probe(cash_target, futures_target))
    )
    return watch_until(
        deadline=deadline,
        probe=probe_call,
        # Stop as soon as both closes are verified: waiting out the
        # full cutoff after completion only delayed delivery
        # (2026-12-22 post-close sent 21 minutes late).
        stop_when_complete=True,
    ) | {"cash_target_date": cash_target, "futures_target_date": futures_target, "cutoff_at": deadline.isoformat()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scheduled-for", required=True)
    parser.add_argument(
        "--final-source-check", action="store_true",
        help="Preparation-overlapped read-only watch, hard cutoff anchor -5 minutes.",
    )
    parser.add_argument("--result-file")
    args = parser.parse_args()
    try:
        result = run_watch(args.scheduled_for, final_source_check=args.final_source_check)
    except (ValueError, OverflowError) as exc:
        result = {"status": "invalid_schedule_anchor", "error": type(exc).__name__, "attempts": 0}
    rendered = json.dumps(result, ensure_ascii=False, sort_keys=True)
    print(rendered)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write("### 台股官方收盤唯讀查詢\n\n```json\n" + rendered + "\n```\n")
    if args.result_file:
        with open(args.result_file, "w", encoding="utf-8") as result_file:
            result_file.write(rendered)
    outputs_path = os.environ.get("GITHUB_OUTPUT") if not args.result_file else None
    if outputs_path:
        with open(outputs_path, "a", encoding="utf-8") as output:
            output.write(f"status={result.get('status', 'unknown')}\n")
            output.write(f"attempts={result.get('attempts', 0)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
