from scripts.official_monitor_dispatch import candidate_ready, resolve_dispatch


def test_scheduled_sync_without_candidate_relies_on_monitor_schedule() -> None:
    decision = resolve_dispatch(
        event_name="schedule",
        notify=True,
        latest_financialjuice=False,
        manual_replay_count=0,
        has_candidate=False,
    )

    assert decision.should_dispatch is False
    assert decision.reason == "monitor_schedule_covers_poll"


def test_repository_dispatch_without_candidate_does_not_create_an_extra_wakeup() -> None:
    decision = resolve_dispatch(
        event_name="repository_dispatch",
        notify=True,
        latest_financialjuice=False,
        manual_replay_count=0,
        has_candidate=False,
    )

    assert decision.should_dispatch is False
    assert decision.reason == "monitor_schedule_covers_poll"


def test_durable_recovery_still_gets_an_immediate_wakeup() -> None:
    decision = resolve_dispatch(
        event_name="schedule",
        notify=True,
        latest_financialjuice=False,
        manual_replay_count=0,
        has_candidate=False,
        has_durable_recovery=True,
    )

    assert decision.should_dispatch is True
    assert decision.reason == "durable_recovery_pending"
    assert decision.payload_reason == "gmail-durable-recovery-pending"


def test_candidate_uses_one_candidate_dispatch_instead_of_additional_poll() -> None:
    decision = resolve_dispatch(
        event_name="schedule",
        notify=True,
        latest_financialjuice=False,
        manual_replay_count=0,
        has_candidate=True,
    )

    assert decision.should_dispatch is True
    assert decision.reason == "reviewed_candidate"
    assert decision.payload_reason == "gmail-reviewed-observation-or-recovery"


def test_manual_workflow_dispatch_without_candidate_stays_opt_in_and_quiet() -> None:
    decision = resolve_dispatch(
        event_name="workflow_dispatch",
        notify=True,
        latest_financialjuice=False,
        manual_replay_count=0,
        has_candidate=False,
    )

    assert decision.should_dispatch is False
    assert decision.reason == "manual_run_without_candidate"


def test_notify_false_blocks_periodic_and_candidate_dispatches() -> None:
    for event_name, has_candidate in (
        ("schedule", False),
        ("repository_dispatch", False),
        ("workflow_dispatch", True),
    ):
        decision = resolve_dispatch(
            event_name=event_name,
            notify=False,
            latest_financialjuice=False,
            manual_replay_count=0,
            has_candidate=has_candidate,
        )
        assert decision.should_dispatch is False
        assert decision.reason == "notify_disabled"


def test_latest_financialjuice_replay_never_triggers_monitor() -> None:
    decision = resolve_dispatch(
        event_name="repository_dispatch",
        notify=True,
        latest_financialjuice=True,
        manual_replay_count=0,
        has_candidate=True,
    )

    assert decision.should_dispatch is False
    assert decision.reason == "manual_replay_suppressed"


def test_manual_replay_marker_never_triggers_monitor() -> None:
    decision = resolve_dispatch(
        event_name="schedule",
        notify=True,
        latest_financialjuice=False,
        manual_replay_count=1,
        has_candidate=True,
    )

    assert decision.should_dispatch is False
    assert decision.reason == "manual_replay_suppressed"


def test_durable_pending_refs_and_counts_are_recovery_work() -> None:
    from scripts.official_monitor_dispatch import durable_recovery_pending

    assert not candidate_ready({
        "priority_pending_count": 1,
        "candidate_diagnostics": {"counts": {}},
    })
    assert durable_recovery_pending({
        "priority_pending_count": 1,
        "candidate_diagnostics": {"counts": {}},
    })
    assert durable_recovery_pending({
        "candidate_diagnostics": {
            "counts": {},
            "priority_pending_refs": ["pending-1"],
        },
    })


def test_boolean_is_not_accepted_as_candidate_count() -> None:
    assert candidate_ready({
        "material_candidate_count": True,
        "priority_candidate_count": False,
        "candidate_diagnostics": {"counts": {"priority_candidate_detected": True}},
    }) is False


def test_intraday_backup_only_fills_missing_current_scan(monkeypatch):
    import json
    from datetime import UTC, datetime, timedelta

    import pytest

    from scripts import official_monitor_dispatch as monitor

    now = datetime(2026, 12, 11, 1, 50, 30, tzinfo=UTC)
    for name, value in {"EVENT_NAME": "repository_dispatch", "RUN_ATTEMPT": "1",
                        "REF": "refs/heads/main", "RUN_ID": "57"}.items():
        monkeypatch.setenv("GITHUB_" + name, value)
    decision = resolve_dispatch(event_name="repository_dispatch", notify=True, latest_financialjuice=False,
                                manual_replay_count=0, has_candidate=False)
    run = {"id": 57, "created_at": "2026-12-11T01:50:02Z"}
    history = {"total_count": 0, "workflow_runs": []}
    calls = []

    def api(args, **kwargs):
        calls.append(args[-1])
        return json.dumps(run if args[-1].endswith("runs/57") else history)

    monkeypatch.setattr(monitor.subprocess, "check_output", api)
    backup = monitor.intraday_backup
    assert backup(decision, now + timedelta(days=1)) == decision
    assert backup(decision, now + timedelta(hours=4)) == decision
    for reason in ("manual_replay_suppressed", "notify_disabled", "reviewed_candidate", "durable_recovery_pending"):
        prior = monitor.DispatchDecision(reason in ("reviewed_candidate", "durable_recovery_pending"), reason, "")
        assert backup(prior, now) == prior
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    assert backup(decision, now) == decision
    assert not calls
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    assert backup(decision, now).should_dispatch
    assert "official-event-monitor.yml" in calls[-1] and "2026-12-11T01:50:00Z" in calls[-1]
    for event in ("schedule", "repository_dispatch"):
        history.update(total_count=1, workflow_runs=[{"event": event}])
        assert not backup(decision, now).should_dispatch
    history.update(total_count=2)
    with pytest.raises(SystemExit, match="intraday_monitor_history_unavailable"):
        backup(decision, now)
    assert backup(decision, now + timedelta(minutes=5)).reason == "intraday_tick_stale"
