import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from src import scheduled_preparation
from src.market_source_watch import TAIPEI
from src.prepare_timing import TIMING_ENV
from src.scheduled_preparation import _resolved_commit, _run_command, coordinate_preparation, preparation_window


def test_post_close_window_keeps_revalidation_budget_after_source_check():
    anchor = "2026-10-08T14:20:00+08:00"
    started = datetime.fromisoformat("2026-10-08T14:32:22+08:00").timestamp()
    window = preparation_window("post_close", anchor, started)
    assert datetime.fromtimestamp(window.first_attempt_deadline, TAIPEI).isoformat() == "2026-10-08T14:40:22+08:00"
    assert datetime.fromtimestamp(window.overall_deadline, TAIPEI).isoformat() == "2026-10-08T14:45:22+08:00"
    # Source check ends at the scheduled send time, never anchor+20m
    # (2026-12-22 post-close waited and sent 21 minutes late).
    assert datetime.fromtimestamp(window.source_check_deadline, TAIPEI).isoformat() == "2026-10-08T14:20:00+08:00"
    assert window.overall_deadline > window.first_attempt_deadline


def test_manual_post_close_resend_first_attempt_gets_full_budget():
    # 2026-12-19 runs 50457803318 / 50459555352: manual post_close
    # resend hard-killed the first prepare at eight minutes, leaving
    # ~5 minutes for a rebuild that re-runs the same ~8-minute
    # prepare -- guaranteed prepare_timeout_budget_exhausted.  Manual
    # resend gets the full budget on the first attempt; automatic
    # post_close keeps the 8-minute split with rebuild headroom.
    anchor = "2026-12-19T14:20:00+08:00"
    started = datetime.fromisoformat("2026-12-19T15:00:00+08:00").timestamp()
    manual = preparation_window("post_close", anchor, started, manual_resend=True)
    assert manual.first_attempt_deadline == started + 12 * 60
    assert manual.overall_deadline == started + 13 * 60
    automatic = preparation_window("post_close", anchor, started)
    assert automatic.first_attempt_deadline == started + 8 * 60
    assert automatic.overall_deadline == started + 13 * 60


def test_manual_explicit_resend_window_rebases_after_reserve_exhausted():
    # 2026-12-18: pre_open anchor 08:45 Taipei; explicit resend at noon
    # must not fail with prepare_budget_exhausted_reserve_required.
    anchor = "2026-12-18T08:45:00+08:00"
    started = datetime.fromisoformat("2026-12-18T12:00:00+08:00").timestamp()
    window = preparation_window("pre_open", anchor, started, manual_resend=True)
    assert window.first_attempt_deadline == started + 12 * 60
    assert window.overall_deadline == started + 13 * 60
    assert window.delivery_deadline == started + 18 * 60


def test_late_start_keeps_full_prepare_budget():
    # 2026-12-18 prepare_timeout_budget_exhausted: a late start must not
    # shrink the prepare budget below the full bounded window.  The
    # downstream send window still blocks stale automatic delivery.
    anchor = "2026-12-18T21:00:00+08:00"
    started = datetime.fromisoformat("2026-12-18T21:18:00+08:00").timestamp()
    window = preparation_window("us_premarket", anchor, started)
    assert window.first_attempt_deadline == started + 12 * 60
    assert window.overall_deadline == started + 13 * 60


def test_manual_resend_within_window_keeps_original_deadlines():
    anchor = "2026-12-18T08:45:00+08:00"
    started = datetime.fromisoformat("2026-12-18T08:50:00+08:00").timestamp()
    window = preparation_window("pre_open", anchor, started, manual_resend=True)
    assert datetime.fromtimestamp(window.delivery_deadline, TAIPEI).isoformat() == "2026-12-18T09:15:00+08:00"


@pytest.mark.parametrize(
    ("scenario", "expected_reason", "expected_rebuild"),
    [
        ("equivalent", "prepared_release_current", "none"),
        ("updated", "prepared_release_current", "verified_source_update"),
        ("first_timeout", "prepared_release_current", "first_prepare_timeout"),
        ("both_timeout", "prepare_timeout_budget_exhausted", "first_prepare_timeout"),
        ("timeout", "prepare_timeout_budget_exhausted", "verified_source_update"),
        ("late_success", "prepare_timeout_budget_exhausted", "verified_source_update"),
        ("unapplied", "prepared_source_superseded_after_rebuild", "verified_source_update"),
        ("restore_failed", "data_release_restore_failed", "verified_source_update"),
        ("base_update", "prepared_release_current", "release_base_update"),
        ("base_changed_twice", "prepared_base_changed_twice_during_prepare", "release_base_update"),
        ("txf_sibling_stale", "prepared_close_regressed_after_rebuild", "verified_source_update"),
        ("txf_sibling_missing", "prepared_close_regressed_after_rebuild", "verified_source_update"),
        ("txf_sibling_price", "prepared_source_superseded_after_rebuild", "verified_source_update"),
        ("txf_sibling_contract", "prepared_source_superseded_after_rebuild", "verified_source_update"),
        ("txf_sibling_session", "prepared_close_regressed_after_rebuild", "verified_source_update"),
        ("cash_sibling_stale", "prepared_close_regressed_after_rebuild", "verified_source_update"),
        ("cash_sibling_price", "prepared_source_superseded_after_rebuild", "verified_source_update"),
        ("base_sibling_stale", "prepared_close_regressed_after_rebuild", "release_base_update"),
        ("watch_conflict", "official_close_source_conflict", "none"),
        ("historical_watch_conflict", "prepared_release_current", "none"),
    ],
)
def test_post_close_replays_incident_budget_and_never_releases_old_candidate(
    tmp_path, scenario, expected_reason, expected_rebuild,
):
    anchor = "2026-11-26T14:20:00+08:00"
    local = datetime.fromisoformat("2026-11-26T14:32:21.043104+08:00").timestamp()
    today = "2026-11-26"
    checked_at = f"{today}T14:38:30+08:00"
    prior = {"ticker": "TAIEX", "quote_date": "2026-11-25", "price": 38195.43}
    observed = {
        "ticker": "TAIEX", "quote_date": today, "quote_time": f"{today}T13:30:00+08:00",
        "price": 39151.81, "change": 956.38, "change_percent": 2.50, "source_tier": "official",
        "instrument_id": "twse:taiex", "quote_basis": "TWSE_TAIEX_DAILY_CLOSE",
        "source_url": "https://www.twse.com.tw/exchangeReport/MI_INDEX",
        "source_attempts": [{"source": "twse_mi_index_json", "outcome": "verified",
                             "target_date": today, "observed_date": today, "checked_at": checked_at}],
    }
    yesterday = "2026-11-25"
    futures = {
        "ticker": "TXF", "quote_date": today, "quote_time": f"{today}T13:45:00+08:00",
        "price": 39200, "change": 1138, "change_percent": 2.99, "freshness": "recent_close",
        "contract_month": "202612", "session": "regular", "source_tier": "official",
        "instrument_id": "market:txf:taifex:202612:regular",
        "quote_basis": "TAIFEX_TXF_DAY|contract=202612|session=regular",
        "source_url": "https://openapi.taifex.com.tw/v1/DailyMarketReportFut",
        "source_attempts": [
            {"source": source, "outcome": outcome, "target_date": today, "observed_date": today}
            for source, outcome in (
                ("taifex_openapi", "verified"), ("taifex_daily_table", "verified"),
                ("taifex_selection", "selected:taifex_openapi"),
            )
        ],
    }
    old_futures = {**futures, "quote_date": yesterday, "quote_time": f"{yesterday}T13:45:00+08:00"}
    snapshot_path = tmp_path / "market.json"
    source_updated = expected_rebuild == "verified_source_update"
    first_timeout = scenario in {"first_timeout", "both_timeout"}
    futures_updated = scenario.startswith("cash_sibling_")
    base_updated = expected_rebuild == "release_base_update"
    prepare_timeouts = []
    restored_bases = []
    remote_sha = "a" * 40
    fetch_count = 0

    class SourceProcess:
        def wait(self, timeout=None):
            nonlocal local
            local = datetime.fromisoformat("2026-11-26T14:40:00.125563+08:00").timestamp()
            return 0

        def poll(self):
            return 0

    def popen(command, **_kwargs):
        result = Path(command[command.index("--result-file") + 1])
        probe = {"cash_quote": observed, "futures_quote": futures, "checked_at": checked_at}
        if scenario in {"watch_conflict", "historical_watch_conflict"}:
            probe["futures_quote"] = None
            probe["futures_attempts"] = [{
                "source": "taifex_official_comparison", "outcome": "same_day_official_conflict",
                "observed_date": today if scenario == "watch_conflict" else yesterday,
                "target_date": today, "checked_at": checked_at,
            }]
        if scenario == "base_sibling_stale":
            probe["futures_quote"] = None
        result.write_text(json.dumps({
            "status": "source_watch_cutoff_reached", "last_probe": probe,
        }), encoding="utf-8")
        return SourceProcess()

    def run(command, *, timeout, env, **kwargs):
        nonlocal local, remote_sha, fetch_count
        assert kwargs["capture_output"] is True
        if "src.data_release" in command:
            restored_bases.append(remote_sha)
            local += 16.148 if len(restored_bases) == 1 else 5.111
            ok = scenario != "restore_failed" or len(restored_bases) == 1
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"restored": ok}))
        if command[:2] == ["git", "rev-parse"]:
            local += 0.153 if len(restored_bases) == 1 else 0.165
            return subprocess.CompletedProcess(command, 0, stdout=remote_sha + "\n")
        if command[:2] == ["git", "fetch"]:
            fetch_count += 1
            if base_updated and fetch_count == 1:
                remote_sha = "b" * 40
            if scenario == "base_changed_twice" and fetch_count == 2:
                remote_sha = "c" * 40
            return subprocess.CompletedProcess(command, 0)
        assert "src.scheduled_delivery" in command
        prepare_timeouts.append(timeout)
        attempt = len(prepare_timeouts)
        if attempt == 1:
            if first_timeout:
                local += timeout
                snapshot_path.write_text("partial snapshot", encoding="utf-8")
                Path(env["GITHUB_OUTPUT"]).write_text("prepared=true\nsnapshot_id=partial\n")
                raise subprocess.TimeoutExpired(command, timeout, output=b"prstk-prepare-phase snapshot_start 1000\n")
            local += 438.836
        else:
            assert timeout == 315
            if first_timeout:
                overrides = Path(command[command.index("--official-close-overrides") + 1])
                assert json.loads(overrides.read_text(encoding="utf-8")) == {
                    "cash_quote": observed, "futures_quote": futures,
                }
            elif source_updated:
                overrides = Path(command[command.index("--official-close-overrides") + 1])
                expected = {"futures_quote": futures} if futures_updated else {"cash_quote": observed}
                assert json.loads(overrides.read_text(encoding="utf-8")) == expected
            else:
                assert "--official-close-overrides" not in command
            if scenario in {"timeout", "both_timeout"}:
                local += timeout
                raise subprocess.TimeoutExpired(command, timeout)
            local += 316 if scenario == "late_success" else 291
        cash_row = observed
        futures_row = futures
        if source_updated and not futures_updated and (attempt == 1 or scenario == "unapplied"):
            cash_row = prior
        if futures_updated and attempt == 1:
            futures_row = old_futures
        if attempt == 2:
            if scenario in {"txf_sibling_stale", "base_sibling_stale"}:
                futures_row = old_futures
            if scenario == "txf_sibling_price":
                futures_row = {**futures, "price": 38062}
            if scenario == "txf_sibling_contract":
                futures_row = {
                    **futures, "contract_month": "202701",
                    "instrument_id": "market:txf:taifex:202701:regular",
                    "quote_basis": "TAIFEX_TXF_DAY|contract=202701|session=regular",
                }
            if scenario == "txf_sibling_session":
                futures_row = {
                    **futures, "session": "night",
                    "instrument_id": "market:txf:taifex:202612:night",
                    "quote_basis": "TAIFEX_TXF_NIGHT|contract=202612|session=night",
                }
            if scenario == "cash_sibling_stale":
                cash_row = prior
            if scenario == "cash_sibling_price":
                cash_row = {**observed, "price": prior["price"]}
        rows = [cash_row]
        if attempt == 1 or scenario != "txf_sibling_missing":
            rows.append(futures_row)
        snapshot_path.write_text(json.dumps({"indices": rows}), encoding="utf-8")
        Path(env["GITHUB_OUTPUT"]).write_text(
            f"prepared=true\nsnapshot_id=snapshot-{attempt}\nnotification_expected=true\n",
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0)

    outputs = tmp_path / "outputs.txt"
    artifact = tmp_path / "preparation.json"
    result, status = coordinate_preparation(
        slot="post_close", scheduled_for=anchor, slot_context="{}",
        notification_requested="true", snapshot_path=str(snapshot_path),
        data_release_branch="data-release", initial_source_status="source_watch_cutoff_reached",
        environ={"GITHUB_OUTPUT": str(outputs), "PREPARATION_RESULT_PATH": str(artifact)},
        clock=lambda: local, run=run, popen=popen,
    )
    assert json.loads(artifact.read_text(encoding="utf-8")) == result
    assert result["reason"] == expected_reason
    assert result["rebuild_reason"] == expected_rebuild
    first_identity = {} if first_timeout else {"snapshot_id": "snapshot-1", "data_release_sha": "a" * 40}
    assert result["first_candidate_identity"] == first_identity
    expected_base = "" if scenario == "watch_conflict" or first_timeout else ("b" if base_updated else "a") * 40
    assert result["first_revalidated_base_sha"] == expected_base
    assert result["source_probe_checked_at"] == checked_at
    assert result["source_check_changed_candidate"] is (source_updated or first_timeout)
    stages = [row for row in result["stage_history"] if row["stage"] == "prepare"]
    if first_timeout:
        assert stages[0]["remaining_budget_seconds"] == 0
        assert len(stages) == 2
        assert result["prepare_phase_timings"]["1"] == [{"phase": "snapshot_start", "elapsed_ms": 0}]
    else:
        assert stages[0]["duration_seconds"] == 438.836
    assert stages[0]["starting_budget_seconds"] == 463
    if futures_updated:
        assert set(result["source_updates"]["TXF"]["changed_fields"]) == {"quote_date"}
    elif source_updated:
        assert result["source_updates"]["TAIEX"]["changed_fields"]["price"] == {
            "before": 38195.43, "after": 39151.81,
        }
    if scenario == "unapplied":
        assert result["unapplied_source_updates"]["TAIEX"]["changed_fields"]["quote_date"]["after"] == today
    if scenario == "watch_conflict":
        assert len(prepare_timeouts) == 1 and fetch_count == 0
        assert result["source_conflicts"][0]["observed_date"] == today
        assert result["source_conflicts"][0]["outcome"] == "same_day_official_conflict"
    elif scenario == "historical_watch_conflict":
        assert result["source_conflicts"] == []
        assert len(prepare_timeouts) == 1
    if expected_reason == "prepared_close_regressed_after_rebuild":
        ticker = "TAIEX" if futures_updated else "TXF"
        expected_date = None if scenario in {"txf_sibling_missing", "txf_sibling_session"} else yesterday
        assert ticker in result["first_current_close_tickers"]
        assert result["regressed_close_dates"] == {ticker: expected_date}
        if scenario == "base_sibling_stale":
            assert result["unapplied_source_updates"] == {}
        else:
            field = "session" if scenario == "txf_sibling_session" else "quote_date"
            assert field in result["unapplied_source_updates"][ticker]["changed_fields"]
    if scenario in {"txf_sibling_price", "txf_sibling_contract", "cash_sibling_price"}:
        ticker = "TAIEX" if futures_updated else "TXF"
        field = "contract_month" if scenario == "txf_sibling_contract" else "price"
        assert result["regressed_close_dates"] == {}
        assert set(result["unapplied_source_updates"][ticker]["changed_fields"]) == {field}
    output = outputs.read_text(encoding="utf-8")
    assert "snapshot_id=partial" not in output
    if expected_reason == "prepared_release_current":
        assert status == 0
        assert "prepared=true" in output
        assert f"snapshot_id=snapshot-{len(prepare_timeouts)}" in output
    else:
        assert status == 1
        assert "prepared=false" in output and "base_current=false" in output
        if scenario != "watch_conflict":
            assert "snapshot_id=snapshot-1" not in output
    if scenario in {"timeout", "late_success"}:
        assert stages[1]["starting_budget_seconds"] == 315
        assert stages[1]["remaining_budget_seconds"] == 0
    if base_updated:
        assert restored_bases == ["a" * 40, "b" * 40]


def test_real_git_rev_parse_captures_and_validates_commit_output(tmp_path):
    subprocess.run(
        ["git", "init", str(tmp_path)], check=True, capture_output=True,
        text=True, encoding="utf-8", errors="replace",
    )
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Fixture"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "fixture@example.invalid"], check=True)
    fixture = tmp_path / "fixture.txt"
    fixture.write_text("root commit", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "fixture.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-m", "fixture"], check=True,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )

    result = _run_command(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        timeout_seconds=5, env=dict(os.environ), run=subprocess.run,
    )
    assert result.returncode == 0
    assert re.fullmatch(r"[0-9a-f]{40}", _resolved_commit(result))

    missing = _run_command(
        ["git", "-C", str(tmp_path), "rev-parse", "missing-ref"],
        timeout_seconds=5, env=dict(os.environ), run=subprocess.run,
    )
    assert missing.returncode != 0
    assert _resolved_commit(missing) == ""


def test_restore_stdout_and_tracking_ref_bind_the_restored_bytes(tmp_path):
    remote, local = tmp_path / "upstream", tmp_path / "runner"

    def git(repo, *args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        ).stdout.strip()

    for repo, branch in ((remote, "data-release"), (local, "main")):
        repo.mkdir()
        git(repo, "init", "--initial-branch", branch)
        git(repo, "config", "user.name", "Fixture")
        git(repo, "config", "user.email", "fixture@example.invalid")
        (repo / "site/data").mkdir(parents=True)
        (repo / "site/data/market.json").write_text('{"version": 1}', encoding="utf-8")
        git(repo, "add", "site/data/market.json")
        git(repo, "commit", "-m", "Initial market data")
    first = git(remote, "rev-parse", "HEAD")
    git(local, "remote", "add", "origin", str(remote))
    (local / "site/data/market.json").write_text('{"version": 0}', encoding="utf-8")

    def restore(branch):
        return subprocess.run(
            [sys.executable, "-B", "-m", "src.data_release", "--restore", "--branch", branch,
             "--include", "site/data"],
            cwd=local,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            check=True, capture_output=True, text=True,
        )

    result = json.loads(restore("data-release").stdout)
    assert result["restored"] is True
    assert "site/data/market.json" in result["files"]
    assert git(local, "rev-parse", "refs/remotes/origin/data-release") == first
    assert json.loads((local / "site/data/market.json").read_text(encoding="utf-8")) == {"version": 1}
    assert json.loads(restore("missing-release").stdout)["restored"] is False

    (remote / "site/data/market.json").write_text('{"version": 2}', encoding="utf-8")
    git(remote, "commit", "-am", "New upstream data")
    git(local, "fetch", "--no-tags", "origin", "refs/heads/data-release:refs/remotes/origin/data-release")
    assert git(local, "rev-parse", "refs/remotes/origin/data-release") != first
    assert json.loads((local / "site/data/market.json").read_text(encoding="utf-8")) == {"version": 1}


@pytest.mark.parametrize("slot", ["morning", "pre_open"])
def test_non_post_close_keeps_existing_restore_and_fetch_paths(tmp_path, slot):
    anchor = "2026-11-26T08:40:00+08:00"
    clock = datetime.fromisoformat(anchor).timestamp()
    commands = []

    def run(command, *, env, **_kwargs):
        commands.append(command)
        if "src.scheduled_delivery" in command:
            assert "--official-close-overrides" not in command
            Path(env["GITHUB_OUTPUT"]).write_text("prepared=true\nsnapshot_id=snapshot-1\n", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="a" * 40 if "rev-parse" in command else "")

    def popen(*_args, **_kwargs):
        pytest.fail("only post-close starts an official-close watcher")

    result, status = coordinate_preparation(
        slot=slot, scheduled_for=anchor, slot_context="{}", notification_requested="true",
        snapshot_path=str(tmp_path / "market.json"), data_release_branch="data-release",
        initial_source_status="unknown", environ={}, clock=lambda: clock, run=run, popen=popen,
    )
    assert status == 0 and result["attempts"] == 1
    assert [command[:2] for command in commands].count(["git", "fetch"]) == 2


@pytest.mark.parametrize("slot", ["morning", "pre_open"])
@pytest.mark.parametrize("timed_out_stage", ["restore", "base_lookup", "prepare", "base_revalidation"])
def test_non_post_close_preserves_previous_timeout_output(tmp_path, capsys, slot, timed_out_stage):
    anchor = "2026-11-26T08:40:00+08:00"
    now = datetime.fromisoformat(anchor).timestamp()
    outputs = tmp_path / "outputs.txt"
    artifact = tmp_path / "preparation.json"
    base = "a" * 40
    fetch_count = 0

    def run(command, *, timeout, env, **_kwargs):
        nonlocal fetch_count
        if "src.data_release" in command:
            stage = "restore"
        elif "src.scheduled_delivery" in command:
            stage = "prepare"
        elif command[:2] == ["git", "fetch"]:
            fetch_count += 1
            stage = "base_lookup" if fetch_count == 1 else "base_revalidation"
        else:
            assert command[:2] == ["git", "rev-parse"]
            return subprocess.CompletedProcess(command, 0, stdout=base)
        if stage == timed_out_stage:
            raise subprocess.TimeoutExpired(command, timeout)
        if stage == "prepare":
            Path(env["GITHUB_OUTPUT"]).write_text(
                "prepared=true\nsnapshot_id=snapshot-1\nnotification_expected=false\n", encoding="utf-8",
            )
        return subprocess.CompletedProcess(command, 0)

    result, status = coordinate_preparation(
        slot=slot, scheduled_for=anchor, slot_context="{}", notification_requested="true",
        snapshot_path=str(tmp_path / "market.json"), data_release_branch="data-release",
        initial_source_status="unknown",
        environ={"GITHUB_OUTPUT": str(outputs), "PREPARATION_RESULT_PATH": str(artifact)},
        clock=lambda: now, run=run,
    )
    prepare_timeout = timed_out_stage == "prepare"
    reason = "prepare_timeout_budget_exhausted" if prepare_timeout else f"{timed_out_stage}_timeout"
    expected_output = {}
    if timed_out_stage == "base_revalidation":
        expected_output.update({"snapshot_id": "snapshot-1", "notification_expected": "false"})
    expected_output.update({
        "prepared": "false", "reason": reason, "prepare_failure_reason": reason,
        "preparation_stage": timed_out_stage, "preparation_attempts": "1",
        "data_release_base_sha": base if timed_out_stage in {"prepare", "base_revalidation"} else "unknown",
        "data_release_current_sha": "unknown", "base_current": "false",
        # A failed preparation must still emit a canonical obligation so the
        # terminal classifier never sees undetermined.
        "delivery_obligation": "blocked", "obligation_reason": reason,
    })
    if prepare_timeout:
        expected_output["notification_expected"] = "true"
    assert status == 1
    assert dict(line.split("=", 1) for line in outputs.read_text(encoding="utf-8").splitlines()) == expected_output
    suffix = "" if prepare_timeout else " (TimeoutExpired)"
    assert capsys.readouterr().out == f"::error::scheduled_prepare_failed:{reason}{suffix}\n"
    assert json.loads(artifact.read_text(encoding="utf-8")) == result
    expected_fields = {
        "schema_version", "status", "reason", "stage", "started_at", "finished_at", "source_check_deadline",
        "delivery_deadline", "remaining_budget_seconds", "rebuild_count", "first_failure_reason",
        "candidate_identity", "stage_history",
    }
    if prepare_timeout:
        expected_fields |= {"attempts", "base_sha", "current_sha", "source_check_status", "remaining_seconds"}
    assert set(result) == expected_fields
    assert all(set(row) == {"stage", "started_at", "finished_at", "duration_seconds"} for row in result["stage_history"])


@pytest.mark.parametrize("timed_out", [False, True])
def test_preopen_records_which_prepare_phase_used_the_budget(tmp_path, timed_out):
    anchor = "2026-12-01T08:45:00+08:00"
    now = datetime.fromisoformat("2026-12-01T08:47:25.581+08:00").timestamp()
    base = "a" * 40
    output = tmp_path / "outputs"
    artifact = tmp_path / "evidence.json"
    prepare_budgets = []

    def run(command, *, timeout, env, **_kwargs):
        nonlocal now
        if "src.data_release" in command:
            now += 19.413
        elif command[:2] == ["git", "rev-parse"]:
            now += 0.235
            return subprocess.CompletedProcess(command, 0, stdout=base)
        elif "src.scheduled_delivery" in command:
            assert env[TIMING_ENV] == "1"
            prepare_budgets.append(timeout)
            checkpoints = (
                "prstk-prepare-phase snapshot_start 80000\n"
                "prstk-prepare-phase market_quotes 80500\n"
                "prstk-prepare-phase official_market_feeds 92000\n"
                "prstk-prepare-phase external_observations 99500\n"
                "unstructured provider output fixture-private-field\n"
                "prstk-prepare-phase unapproved_name 99501\n"
                "prstk-prepare-phase briefing_generation 70000\n"
            )
            if timed_out:
                now += 460.116
                raise subprocess.TimeoutExpired(command, timeout, output=checkpoints.encode())
            now += 129.889
            Path(env["GITHUB_OUTPUT"]).write_text("prepared=true\nsnapshot_id=snapshot-1\n", encoding="utf-8")
            return subprocess.CompletedProcess(
                command, 0, stdout=checkpoints + "prstk-prepare-phase snapshot_written 209889\n",
            )
        return subprocess.CompletedProcess(command, 0, stdout="")

    result, status = coordinate_preparation(
        slot="pre_open", scheduled_for=anchor, slot_context="{}", notification_requested="true",
        snapshot_path=str(tmp_path / "market.json"), data_release_branch="data-release",
        initial_source_status="unknown",
        environ={"GITHUB_OUTPUT": str(output), "PREPARATION_RESULT_PATH": str(artifact)},
        clock=lambda: now, run=run,
    )

    assert prepare_budgets == [700]
    expected = [
        {"phase": "snapshot_start", "elapsed_ms": 0},
        {"phase": "market_quotes", "elapsed_ms": 500},
        {"phase": "official_market_feeds", "elapsed_ms": 12000},
        {"phase": "external_observations", "elapsed_ms": 19500},
    ]
    if not timed_out:
        expected.append({"phase": "snapshot_written", "elapsed_ms": 129889})
    assert result["prepare_phase_timings"] == {"1": expected}
    assert status == int(timed_out)
    assert result["reason"] == ("prepare_timeout_budget_exhausted" if timed_out else "prepared_release_current")
    assert "fixture-private-field" not in artifact.read_text(encoding="utf-8")
    assert f"prepared={str(not timed_out).lower()}" in output.read_text(encoding="utf-8")


@pytest.mark.parametrize(("restore_stdout", "base_stdout", "prepare_stdout", "reason", "expected_commands"), [
    ("{invalid", "", "", "data_release_restore_failed", 1),
    ('{"restored":false}', "", "", "data_release_restore_failed", 1),
    ('{"restored":true}', "ref not a commit", "", "data_release_base_lookup_output_invalid", 2),
    ('{"restored":true}', "a" * 40, "prepared=false\nreason=fixture_missing\n", "fixture_missing", 3),
    ('{"restored":true}', "a" * 40, "prepared=true\n", "prepared_snapshot_identity_missing", 3),
    ('{"restored":true}', "a" * 40, "prepared=true\nsnapshot_id=snapshot-1\n",
     "prepared_snapshot_unreadable", 3),
])
def test_post_close_never_exports_ready_snapshot_when_preparation_evidence_is_invalid(
    tmp_path, restore_stdout, base_stdout, prepare_stdout, reason, expected_commands,
):
    anchor = "2026-11-26T14:20:00+08:00"
    now = datetime.fromisoformat("2026-11-26T14:32:00+08:00").timestamp()
    commands = []
    outputs = tmp_path / "outputs.txt"

    def run(command, *, env, **_kwargs):
        commands.append(command)
        if "src.data_release" in command:
            return subprocess.CompletedProcess(command, 0, stdout=restore_stdout)
        if command[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(command, 0, stdout=base_stdout)
        assert "src.scheduled_delivery" in command and "--prepare-only" in command
        Path(env["GITHUB_OUTPUT"]).write_text(prepare_stdout, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    result, status = coordinate_preparation(
        slot="post_close", scheduled_for=anchor, slot_context="{}", notification_requested="true",
        snapshot_path=str(tmp_path / "missing-market.json"), data_release_branch="data-release",
        initial_source_status="both_official_closes_available", environ={"GITHUB_OUTPUT": str(outputs)},
        clock=lambda: now, run=run,
    )

    assert status == 1
    assert result["reason"] == reason
    assert len(commands) == expected_commands
    values = dict(line.split("=", 1) for line in outputs.read_text(encoding="utf-8").splitlines())
    assert values["prepared"] == values["base_current"] == "false"
    assert "data_release_sha" not in values


def test_preparation_cli_requires_complete_workflow_context(monkeypatch, tmp_path, capsys):
    artifact = tmp_path / "evidence" / "preparation.json"
    for name in ("SLOT", "SCHEDULED_FOR_AT", "SLOT_CONTEXT", "SNAPSHOT_PATH", "DATA_RELEASE_BRANCH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SLOT", "post_close")
    monkeypatch.setenv("PREPARATION_RESULT_PATH", str(artifact))
    monkeypatch.setattr(scheduled_preparation, "coordinate_preparation",
                        lambda **_kwargs: pytest.fail("incomplete workflow context reached coordinator"))

    assert scheduled_preparation.main() == 1
    result = json.loads(artifact.read_text(encoding="utf-8"))
    assert result["status"] == "failed"
    assert result["stage"] == "context"
    assert result["reason"] == (
        "scheduled_prepare_invalid_context_SCHEDULED_FOR_AT_SLOT_CONTEXT_SNAPSHOT_PATH_DATA_RELEASE_BRANCH"
    )
    assert capsys.readouterr().out == f"::error::{result['reason']}\n"


def test_preparation_cli_passes_original_slot_and_child_result_to_workflow(monkeypatch):
    context = '{"execution_mode":"scheduled"}'
    for key, value in {
        "SLOT": "post_close", "SCHEDULED_FOR_AT": "2026-11-26T14:20:00+08:00",
        "SLOT_CONTEXT": context, "SNAPSHOT_PATH": "market.json", "DATA_RELEASE_BRANCH": "data-release",
        "OFFICIAL_CLOSE_WATCH_STATUS": "both_official_closes_available", "NOTIFY": "true",
    }.items():
        monkeypatch.setenv(key, value)

    def coordinate(**kwargs):
        assert kwargs == {
            "slot": "post_close", "scheduled_for": "2026-11-26T14:20:00+08:00",
            "slot_context": context, "notification_requested": "true", "snapshot_path": "market.json",
            "data_release_branch": "data-release", "initial_source_status": "both_official_closes_available",
        }
        return {"status": "failed"}, 1

    monkeypatch.setattr(scheduled_preparation, "coordinate_preparation", coordinate)
    assert scheduled_preparation.main() == 1


def test_restore_io_error_cleans_up_watcher_and_never_starts_prepare(tmp_path):
    anchor = "2026-11-26T14:20:00+08:00"
    now = datetime.fromisoformat("2026-11-26T14:32:00+08:00").timestamp()
    watcher_events = []
    watcher_paths = []

    class Watcher:
        def poll(self):
            return None

        def terminate(self):
            watcher_events.append("terminate")

        def kill(self):
            watcher_events.append("kill")

        def wait(self, timeout):
            assert timeout == 2
            if watcher_events[-1] == "terminate":
                raise subprocess.TimeoutExpired("watcher", timeout)
            return 0

    def popen(command, *, env, **_kwargs):
        watcher_paths.append(Path(command[command.index("--result-file") + 1]))
        assert env["TELEGRAM_BOT_TOKEN"] == env["GITHUB_TOKEN"] == env["SUPABASE_SERVICE_ROLE_KEY"] == ""
        return Watcher()

    def restore(command, **_kwargs):
        assert "src.data_release" in command
        raise OSError("simulated restore process startup failure")

    result, status = coordinate_preparation(
        slot="post_close", scheduled_for=anchor, slot_context="{}", notification_requested="true",
        snapshot_path=str(tmp_path / "market.json"), data_release_branch="data-release",
        initial_source_status="unknown", clock=lambda: now, run=restore, popen=popen,
        environ={"TELEGRAM_BOT_TOKEN": "telegram-fixture", "GITHUB_TOKEN": "github-fixture",
                 "SUPABASE_SERVICE_ROLE_KEY": "receipt-fixture"},
    )

    assert status == 1
    assert result["reason"] == "restore_io_error"
    assert watcher_events == ["terminate", "kill"]
    assert len(watcher_paths) == 1 and not watcher_paths[0].exists()
