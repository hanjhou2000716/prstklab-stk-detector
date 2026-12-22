from pathlib import Path

WORKFLOW = Path(__file__).parents[1] / ".github" / "workflows" / "quality.yml"


def test_quality_workflow_runs_tests_and_non_network_smoke_validation():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    preflight = (WORKFLOW.parents[2] / "scripts" / "quality_preflight.py").read_text(encoding="utf-8")
    assert 'python -m pip install "uv==0.9.5"' in workflow
    assert "uv sync --locked --all-groups" in workflow
    assert "uv_version" in workflow
    assert "python_version" in workflow
    assert "scripts/quality_preflight.py --full" in workflow
    assert "pytest\",\n                    \"-q\"" in preflight
    assert "compileall" in preflight
    assert "src.delivery_smoke_test" in preflight
    assert "src.production_e2e" in preflight
    assert "TELEGRAM_BOT_TOKEN: \"\"" in workflow
    assert "--send" not in workflow


def test_quality_workflow_requires_same_sha_isolated_validation_before_a_pr():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "candidate_sha:" in workflow
    assert "base_sha:" in workflow
    assert "actions: read" in workflow
    assert "Verify exact-SHA isolated validation before PR checks" in workflow
    assert "scripts/verify_quality_validation.py" in workflow
    assert "scripts/write_quality_validation_evidence.py" in workflow
    assert "quality-candidate-validation" in workflow
    assert "retention-days: 14" in workflow


def test_notify_workflow_uses_the_fixed_editor_for_controlled_smoke_test():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "notify.yml").read_text(encoding="utf-8")
    assert "test_chat_id:" not in workflow
    assert 'TELEGRAM_CHAT_IDS: "8869592162"' in workflow
    assert "secrets.TELEGRAM_CHAT_IDS" not in workflow
    assert "photo_test:" in workflow
    assert "fixed editor channel" in workflow
    assert "TELEGRAM_DELIVERY_GUARD_REQUIRED: \"true\"" in workflow
    assert "Persist controlled Telegram delivery receipt" in workflow


def test_scheduled_production_workflow_installs_renderer_browser():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    assert "send-only" in workflow
    assert "requirements-production.txt" in workflow
    assert "playwright install --with-deps chromium" in workflow


def test_manual_scheduled_run_is_publish_only_by_default():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    assert "notify:" in workflow
    assert "default: false" in workflow
    assert "NOTIFY:" in workflow
    assert "env.NOTIFY == 'true'" in workflow


def test_manual_scheduled_delivery_uses_subscription_source():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    assert "test_chat_id:" not in workflow
    assert 'TELEGRAM_SUBSCRIPTIONS_ENABLED: "true"' in workflow
    assert 'TELEGRAM_DELIVERY_GUARD_REQUIRED: "true"' in workflow
    assert "FAILED_RECIPIENT_HASHES: ${{ steps.send_brief.outputs.failed_recipient_hashes }}" in workflow
    assert "FAILED_COUNT: ${{ steps.send_brief.outputs.failed_count || '0' }}" in workflow


def test_scheduled_workflow_only_passes_explicit_external_creator_records():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    assert "CREATOR_RECORDS_PATH" in workflow
    assert "-f \"$CREATOR_RECORDS_PATH\"" in workflow
    assert "--creator-records \"$CREATOR_RECORDS_PATH\"" in workflow


def test_scheduled_market_delivery_is_not_blocked_by_stale_research():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    send = workflow.split("- name: Send scheduled Telegram report or eligible alert", 1)[1].split("- name: Persist scheduled-brief delivery receipt", 1)[0]
    assert "env.NOTIFY == 'true'" in send
    assert "steps.prepare.outputs.notification_expected == 'true'" in send
    assert "steps.research_policy.outputs.allow_telegram" not in send
    assert "market delivery continues without research claims" in workflow


def test_scheduled_morning_slot_binds_creator_batch_to_release_manifest():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    assert 'steps.window.outputs.slot' in workflow
    assert 'arguments+=(--creator-morning-batch)' in workflow


def test_scheduled_workflow_has_only_four_fixed_production_anchors():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    # Early-prepare crons fire 15 minutes before each fixed anchor
    # (06:00/08:45/14:20/21:00 Taipei); anchor identity is in code.
    assert 'cron: "45 21 * * *"' in workflow
    assert 'cron: "30 0 * * 1-5"' in workflow
    assert 'cron: "5 6 * * 1-5"' in workflow
    assert 'cron: "45 12 * * 1-5"' in workflow
    assert 'cron: "30 2 * * 1-5"' not in workflow
    assert 'cron: "45 3 * * 1-5"' not in workflow
    assert 'cron: "15 5 * * 1-5"' not in workflow
    assert 'SCHEDULED_FOR_AT' in workflow
    assert "WINDOW_DELIVERY_INTENT" in workflow


def test_scheduled_workflow_exposes_only_sanitized_external_observations_path():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    assert "EXTERNAL_OBSERVATIONS_PATH" in workflow
    assert "sanitized" in workflow


def test_scheduled_workflow_creator_notification_is_opt_in_and_release_gated():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    assert "CREATOR_NOTIFICATION_ENABLED" in workflow
    assert "CREATOR_NOTIFICATION_ENABLED: 'false'" in workflow
    assert "steps.release_gate.outputs.allowed == 'true' && env.NOTIFY == 'true'" in workflow
    assert "python -m src.creator_dispatch" in workflow
    assert ">> \"$GITHUB_OUTPUT\"" in workflow
    assert "DELIVERY_RECEIPT_KIND: creator" in workflow


def test_event_production_workflows_install_renderer_browser():
    root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    for name in ("official-event-monitor.yml", "emergency-alert.yml"):
        workflow = (root / name).read_text(encoding="utf-8")
        assert "requirements-production.txt" in workflow
        assert "playwright install --with-deps chromium" in workflow


def test_public_release_smoke_workflow_is_read_only_and_non_delivery():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "public-release-smoke.yml").read_text(encoding="utf-8")
    assert "contents: read" in workflow
    assert "src.public_release_smoke" in workflow
    assert "TELEGRAM" not in workflow


def test_security_workflow_uses_current_pinned_sbom_action():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "security.yml").read_text(encoding="utf-8")
    assert "anchore/sbom-action@e22c389904149dbc22b58101806040fa8d37a610" in workflow
    assert "fallback_sbom.py" in workflow
    assert "steps.syft.outcome == 'failure'" in workflow


def test_quality_workflow_validates_explicit_candidates_without_per_push_branch_runs():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "branches: [main]" in workflow
    assert "validation/**" not in workflow
    assert "ready_for_review" in workflow
    assert "github.event.pull_request.draft == false" in workflow
    assert "workflow_dispatch" in workflow
    assert "base_sha:" in workflow
    assert "QUALITY_PREFLIGHT_BASE_SHA" in workflow
    assert "candidate_base=" in workflow


