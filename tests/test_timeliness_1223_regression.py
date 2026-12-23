"""2026-12-23 five-report timeliness regressions."""
from src.briefing_cards import build_briefing_snapshot


def test_delayed_us_rows_displayed_are_not_counted_missing_by_gate():
    # Yahoo delayed bars: cash recent_close + premarket futures. Display
    # layer shows all of them; the gate must not count them missing.
    cash = [
        {"ticker": t, "price": 100, "change": 1, "change_percent": 0.5,
         "quote_date": "2026-12-22", "quote_time": "2026-12-22T16:00:00-05:00",
         "freshness": "recent_close", "quote_delayed": True}
        for t in ("S&P 500", "NASDAQ", "DJIA", "SOX")
    ]
    futures = [
        {"ticker": t, "price": 100, "change": 1, "change_percent": 0.5,
         "quote_date": "2026-12-23", "quote_time": "2026-12-23T07:30:00-05:00",
         "freshness": "live", "quote_delayed": True, "session": "premarket",
         "contract_basis": "continuous_contract", "quote_source": "Yahoo Finance"}
        for t in ("ES", "NQ", "YM")
    ]
    briefing = build_briefing_snapshot({
        "as_of": "2026-12-23T07:45:00-05:00",
        "indices": cash + futures + [
            {"ticker": t, "price": 100, "change": 1, "change_percent": 0.5,
             "quote_date": "2026-12-22", "freshness": "recent_close",
             "contract_month": "202701"}
            for t in ("NVDA", "TSM", "TXF")
        ], "quotes": [], "events": {"items": []},
    }, "us_premarket")
    assert briefing["quality_gate"]["passed"] is True
    assert briefing["quality_gate"]["missing_fields"] == []


def test_quality_gate_failure_retries_once_before_anchor(tmp_path):
    import subprocess
    from datetime import datetime
    from pathlib import Path

    from src.market_source_watch import TAIPEI
    from src.scheduled_preparation import coordinate_preparation

    now = datetime(2026, 12, 23, 20, 47, tzinfo=TAIPEI).timestamp()
    prepares = []

    def run(command, *, env, **_kwargs):
        if "src.data_release" in command:
            return subprocess.CompletedProcess(command, 0, stdout='{"restored":true}')
        if command[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(command, 0, stdout="a" * 40)
        if command[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(command, 0, stdout="")
        prepares.append(command)
        if len(prepares) == 1:
            Path(env["GITHUB_OUTPUT"]).write_text(
                "prepared=false\nreason=quality_gate:critical_fields_missing_majority:missing=ES,NQ\n",
                encoding="utf-8",
            )
        else:
            Path(env["GITHUB_OUTPUT"]).write_text(
                "prepared=true\nsnapshot_id=snapshot-1\nnotification_expected=true\n",
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(command, 0)

    result, status = coordinate_preparation(
        slot="us_premarket", scheduled_for="2026-12-23T21:00:00+08:00",
        slot_context="{}", notification_requested="true",
        snapshot_path=str(tmp_path / "market.json"), data_release_branch="data-release",
        initial_source_status="unknown",
        environ={"GITHUB_OUTPUT": str(tmp_path / "outputs.txt")},
        clock=lambda: now, run=run,
    )
    assert status == 0
    assert len(prepares) == 2
    assert result["rebuild_reason"] == "quality_gate_retry"
