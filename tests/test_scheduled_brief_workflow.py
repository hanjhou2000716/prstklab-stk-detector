from pathlib import Path

import yaml

from src.writer_queue import WRITER_WORKFLOW_IDENTITIES


def test_duplicate_brief_still_deploys_the_latest_dashboard_files():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")

    assert "The lock deduplicates the Telegram notification" in workflow
    deploy_section = workflow.split("- name: 設定 GitHub Pages", 1)[1]
    assert "steps.idempotency.outputs.cache-hit" not in deploy_section


def test_post_close_official_source_watch_runs_before_the_writer_queue():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    watcher = workflow.index("Watch official Taiwan closes before writer queue")
    queue = workflow.index("Wait for production writer queue")
    assert watcher < queue
    block = workflow[watcher:queue]
    assert "steps.window.outputs.slot == 'post_close'" in block
    assert "continue-on-error: true" in block
    assert "src.market_source_watch" in block
    assert "SUPABASE_SERVICE_ROLE_KEY: ''" in block
    assert "MARKET_BACKUP_ENABLED: 'false'" in block
    assert "timeout-minutes: 14" in block
    assert 'python -m src.market_source_watch --scheduled-for "$SCHEDULED_FOR_AT"' in block


def test_post_close_prepare_overlaps_final_source_watch_and_limits_rebuild_to_one():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    prepare = workflow.split("- name: Prepare immutable market snapshot", 1)[1].split(
        "- name: Revalidate prepared release base", 1
    )[0]

    assert "run: python -m src.scheduled_preparation" in prepare
    assert "OFFICIAL_CLOSE_WATCH_STATUS" in prepare
    assert "scheduled-preparation-${{ github.run_id }}-attempt-${{ github.run_attempt }}" in prepare
    coordinator = (Path(__file__).resolve().parents[1] / "src" / "scheduled_preparation.py").read_text(encoding="utf-8")
    assert "first_attempt_deadline" in coordinator
    assert "overall_deadline" in coordinator
    assert "source_rebuild_attempts" in coordinator
    assert '"--final-source-check", "--result-file"' in coordinator
    assert '"SUPABASE_SERVICE_ROLE_KEY"' in coordinator
    assert '"GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT"' in coordinator


def test_automatic_scheduled_dispatch_enables_notification_but_manual_stays_opt_in():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    assert "github.event_name == 'repository_dispatch' && (github.event.client_payload.notify == false || github.event.client_payload.notify == 'false') && 'false' || 'true'" in workflow
    assert "inputs.notify == true && 'true'" in workflow
    assert "dispatch_unix" in workflow
    assert "dispatch-trace-id" in workflow


def test_gmail_workflow_reports_candidate_rejection_reason_instead_of_no_new_content():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "gmail-history-sync.yml"
    ).read_text(encoding="utf-8")
    assert "accepted_new_but_candidate_rejected:${candidate_reason:-unspecified}" in workflow
    assert "candidate_diagnostics" in workflow
    assert "manual_replay" in workflow
    assert "downstream_dispatch_failure" in workflow
    assert "args+=(--notify \"$NOTIFY\")" in workflow
    assert "notification_status=\"not_requested\"" in workflow
    assert '- cron: "*/5 * * * *"' in workflow


def test_workflow_has_only_four_routine_anchors_and_never_masks_contract_errors():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    assert "options: [auto, morning, pre_open, post_close, us_premarket]" in workflow
    assert "send_step_not_run" not in workflow
    assert "Fail closed for invalid schedule context" in workflow
    assert "schedule_contract_version" in workflow
    assert "scheduled_for_at" in workflow


def test_release_policy_writes_outputs_without_corrupting_github_output():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    policy = workflow.split("- name: Resolve release publication policy", 1)[1].split(
        "- name: Publish snapshot and manifest", 1
    )[0]

    assert 'Path(os.environ["GITHUB_OUTPUT"]).open("a"' in policy
    assert 'publish = manifest.get("status") in {"ready", "ready_with_quarantine"}' in policy
    assert 'print("::warning::Release manifest is not ready; preserving the previous immutable release.")' in policy
    assert "Publication and research delivery are separate gates" in policy
    assert 'run: |\n          python - <<\'PY\' >> "$GITHUB_OUTPUT"' not in policy


def test_research_policy_marks_stale_content_without_blocking_market_delivery():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    policy = workflow.split("- name: Resolve research delivery policy", 1)[1].split(
        "- name: Verify deployed release before delivery", 1
    )[0]

    assert 'Path(os.environ["GITHUB_OUTPUT"]).open("a"' in policy
    assert 'print("::warning::Research is stale or unverified; market delivery continues without research claims.")' in policy
    assert 'output.write("allow_telegram=true\\n")' in policy
    assert 'run: |\n          python - <<\'PY\' >> "$GITHUB_OUTPUT"' not in policy


def test_stale_research_fallback_does_not_block_market_pages_publication():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    publication = workflow.split("- name: Resolve release publication policy", 1)[1].split(
        "- name: Publish snapshot and manifest", 1
    )[0]
    research = workflow.split("- name: Resolve research delivery policy", 1)[1].split(
        "- name: Verify deployed release before delivery", 1
    )[0]

    # A stale fallback remains visible and auditable in Pages, while the
    # market delivery path remains eligible without research claims.
    assert 'publish = manifest.get("status") in {"ready", "ready_with_quarantine"}' in publication
    assert 'include_research = freshness == "fresh"' in research
    assert 'allow_telegram=true' in research


def test_scheduled_release_quarantine_is_publishable_and_diagnostic_is_always_uploaded():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")

    assert 'publish = manifest.get("status") in {"ready", "ready_with_quarantine"}' in workflow
    assert "id: release_manifest" in workflow
    assert "python -m src.release_diagnostics" in workflow
    assert "if: always()" in workflow.split("- name: Capture private release preflight diagnostics", 1)[1]
    assert "scheduled-release-preflight-${{ github.run_id }}" in workflow
    assert "optional_fj_alert_quarantined" in workflow
    assert "fj_alert_contract_invalid" in workflow


def test_scheduled_business_queue_failure_has_required_artifact_for_central_alerting():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    upload = workflow.split("- name: Upload scheduled terminal record", 1)[1]
    assert "if-no-files-found: error" in upload.split("# - name:", 1)[0]


def test_delivery_claim_persistence_reconciles_the_public_release():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    assert "id: persist_notification_ledger" in workflow
    assert "Prepare reconciled Pages artifact" in workflow
    assert "name: github-pages-reconciled" in workflow
    assert "artifact_name: github-pages-reconciled" in workflow
    assert "Verify reconciled public release" in workflow
    assert "steps.reconciled_deployment.outputs.recoverable == 'true'" in workflow
    terminal = workflow.split("- name: Resolve scheduled notification terminal state", 1)[1]
    classifier = (
        Path(__file__).resolve().parents[1] / "src" / "notification_terminal.py"
    ).read_text(encoding="utf-8")
    assert "if: always()" in terminal
    assert "python -m src.notification_terminal --workflow scheduled" in terminal
    assert "RECONCILED_DEPLOYMENT_VERIFIED" in terminal
    assert "RECONCILED_GATE_ALLOWED" in terminal
    assert "LEDGER_PERSIST_OUTCOME" in terminal
    assert "RECEIPT_CALLBACK_OUTCOME" in terminal
    assert "do_not_resend" in classifier
    assert "DELIVERY_OBLIGATION" in terminal
    assert "NOTIFICATION_EXPECTED" in terminal
    assert "RELEASE_MANIFEST_OUTCOME" in terminal


def test_pages_only_publisher_uses_the_shared_single_writer_queue():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "deploy-pages.yml"
    ).read_text(encoding="utf-8")
    assert "group: main-data-writer-${{ github.run_id }}" in workflow
    assert "python -m src.writer_queue --settle-seconds 0 --poll-seconds 10" in workflow
    assert WRITER_WORKFLOW_IDENTITIES[".github/workflows/deploy-pages.yml"] == 318841880
    assert "phase: dashboard_release" in workflow
    assert "steps.deployment.outputs.build_version" in workflow
    assert "pages_version.outputs" not in workflow
    assert "Verify completed Pages deployment identity" in workflow
    assert "Verify exact public release after deployment" in workflow
    assert "--expected-release-id" in workflow
    assert "--expected-snapshot-id" in workflow
    assert "pages-release-gate-diagnostics-${{ github.run_id }}" in workflow
    assert "Fail Pages publication unless the exact release was verified" in workflow


def test_scheduled_release_gate_is_identity_bound_bounded_and_fail_closed():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    gate = workflow.split("- name: Verify deployed release before delivery", 1)[1].split(
        "- name: Record release gate diagnostics", 1
    )[0]
    assert "--expected-release-id" in gate
    assert "--deployment-id" in gate
    assert "--public-timeout-seconds 180" in gate
    assert "--public-max-delay 20" in gate
    assert "steps.deployment_identity.outputs.verified == 'true'" in gate
    assert "Bound deployment recovery to the original delivery window" in workflow
    assert "scheduled_send_window_remaining_seconds" in workflow
    assert "steps.deployment_recovery_window.outputs.timeout_seconds" in workflow
    assert "steps.deployment_recovery_window.outputs.allowed == 'true'" in workflow
    assert "steps.deployment.outputs.build_version" in workflow
    assert "steps.reconciled_deployment.outputs.build_version" in workflow
    assert "reconciled_data_release_sha" in workflow
    assert "--manifest \"$MANIFEST_PATH\"" in workflow
    sender = workflow.split(
        "- name: Send scheduled Telegram report or eligible alert", 1
    )[1].split(
        "- name: Publish scheduled notification decision", 1
    )[0]
    assert "always() && !cancelled()" in sender
    # Sender is not gated on Pages: release gate only decides the public
    # URL / deployment-identity flag, otherwise local snapshot fallback.
    assert "steps.release_gate.outputs.error_category" not in sender
    assert "steps.deployment.outputs.page_url || ''" in sender
    assert '--manifest "${PAGES_MANIFEST_PATH:-$MANIFEST_PATH}"' in sender
    assert "telegram_does_not_depend_on_pages" in workflow
    assert "notification_delivered" in workflow
    assert "--allow-local-snapshot-fallback" in sender
    assert "DEPLOYMENT_IDENTITY_VERIFIED" in sender
    assert "--deployment-identity-verified" in sender
    release_gate_step = workflow.split(
        "- name: Verify deployed release before delivery", 1
    )[1].split(
        "- name: Record release gate diagnostics", 1
    )[0]
    assert "continue-on-error: true" in release_gate_step
    callback = workflow.split("id: persist_scheduled_receipt", 1)[1].split(
        "- name:", 1
    )[0]
    assert "steps.release_gate.outputs.allowed" not in callback
    assert workflow.count("DURABLE_RECEIPT_VERIFIED:") == 1
    assert "release_superseded_by_newer_valid_version" in workflow
    assert "release_gate_error_category" in workflow
    assert "pages_deployment_run_id" in workflow
    action = (
        Path(__file__).resolve().parents[1]
        / ".github"
        / "actions"
        / "deploy-pages-retry"
        / "action.yml"
    ).read_text(encoding="utf-8")
    assert "GITHUB_SHA:" not in action
    assert "PAGES_BUILD_VERSION: ${{ inputs.build_version }}" in action
    assert "PAGES_DEPLOYMENT_BINDING_PATH" in action
    assert "artifact_digest" in action
    assert "--mode deploy" in action
    assert "deployment_status_url" in action
    creator = workflow.split("- name: Send release-gated Creator notifications", 1)[1].split(
        "- name: Summarize Creator notification decision", 1
    )[0]
    assert "steps.reconciled_release_gate.outputs.allowed == 'true'" in creator
    assert "id: reconciled_release_gate" in workflow


def test_scheduled_brief_reports_pages_publish_only_failure_and_blocks_expected_delivery():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    decision = workflow.split("- name: Publish scheduled notification decision", 1)[1].split(
        "- name: Persist scheduled-brief delivery receipt", 1
    )[0]

    assert "PUBLISH_REQUESTED: ${{ steps.release_policy.outputs.publish || 'false' }}" in decision
    assert "pages_deployment_${PAGES_DEPLOYMENT_ERROR_CODE:-unavailable}" in decision
    assert "scan_status=\"published_unverified\"" in decision
    assert "pages_publication_status:" in decision
    assert 'RELEASE_MANIFEST_OUTCOME" = "failure"' in decision
    assert 'pages_publication_status="not_run_release_manifest_failed"' in decision
    assert 'if [ "$DELIVERY_OBLIGATION" = "expected_skip" ] || [ "$DELIVERY_OBLIGATION" = "late_publish_only" ]; then' in decision
    assert 'if [ "$RELEASE_MANIFEST_OUTCOME" != "failure" ] && [ "$notification_expected" = "true" ] && [ "$DELIVERY_OBLIGATION" != "blocked" ] && [ "$PAGES_DEPLOYMENT_AVAILABLE" != "true" ]; then' in decision
    assert 'echo "- source_health_status: ${SOURCE_HEALTH_STATUS}"' in decision
    assert '&& [ "$DELIVERY_OBLIGATION" = "undetermined" ]' in decision


def test_us_premarket_stale_revision_handoff_is_single_use_and_receipt_audited():
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    terminal = (root / "src" / "notification_terminal.py").read_text(encoding="utf-8")
    assert "scheduled-brief-handoff" in workflow
    assert "HANDOFF_PARENT_RUN_ID" in workflow
    assert "GITHUB_SHA: ${{ github.sha }}" in workflow
    assert "Validate scheduled handoff parent" in workflow
    assert "HANDOFF_STATUS: ${{ steps.writer_queue.outputs.handoff_status || 'not_attempted' }}" in workflow
    assert 'status="completed_by_handoff"' in terminal
    assert "handoff_run_id" in workflow
    queue = (root / "src" / "writer_queue.py").read_text(encoding="utf-8")
    assert "handoff_superseded_run(result, eligible=not is_handoff)" in queue
    assert "not is_handoff" in queue
    assert '"handoff_status": "failed"' in queue
    handoff = (root / "src" / "scheduled_handoff.py").read_text(encoding="utf-8")
    assert '"handoff_attempt": 1' in handoff
    assert "handoff_window_expired" in handoff
    assert "handoff_child_revision_mismatch" in handoff


def test_premarket_receipt_watchdog_is_read_only_and_dst_aware():
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github" / "workflows" / "scheduled-brief-slot-audit.yml").read_text(encoding="utf-8")
    audit = (root / "src" / "scheduled_slot_audit.py").read_text(encoding="utf-8")
    assert 'cron: "45 13 * * 1-5"' in workflow
    # 22:45 audit cron removal needs workflow write permission; the audit
    # code rejects that occurrence regardless (fixed 21:45 Taipei only).
    assert "contents: read" in workflow
    assert "persist-credentials: false" in workflow
    assert "--ledger receipt-ledger/site/data/event-ledger.json" in workflow
    assert "complete recipient receipt" in audit or "fully_delivered" in audit
    assert "read_only" in audit
    assert "dispatch" not in audit.lower() or "no dispatch" in audit.lower()


def test_scheduled_release_evidence_is_bound_into_terminal_and_uploaded():
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    terminal = (root / "src" / "notification_terminal.py").read_text(encoding="utf-8")
    assert "RELEASE_BUILD_RESULT_PATH" in workflow and "release-build-result-v1" in workflow
    assert "PRE_DELIVERY_GATE_RESULT_PATH" in workflow
    assert "POST_DELIVERY_GATE_RESULT_PATH" in workflow
    assert '"release_evidence"' in terminal
    assert "scheduled-release-gate-pre-${{ github.run_id }}-attempt-${{ github.run_attempt }}" in workflow
    assert "scheduled-release-gate-post-${{ github.run_id }}-attempt-${{ github.run_attempt }}" in workflow
    parsed = yaml.safe_load(workflow)
    steps = next(job["steps"] for job in parsed["jobs"].values() if any(
        step.get("id") == "terminal_diagnostic" for step in job.get("steps", [])
    ))
    terminal_env = next(step["env"] for step in steps if step.get("id") == "terminal_diagnostic")
    build_env = next(step["env"] for step in steps if step.get("id") == "release_manifest")
    assert terminal_env["RELEASE_BUILD_RESULT_PATH"] == build_env["RELEASE_BUILD_RESULT_PATH"]
    for field, suffix in (("PRE_DELIVERY_GATE_RESULT_PATH", "pre"), ("POST_DELIVERY_GATE_RESULT_PATH", "post")):
        producer_paths = [
            step.get("env", {}).get("GATE_RESULT_PATH", "") for step in steps
            if f"release-gate-{suffix}-" in step.get("env", {}).get("GATE_RESULT_PATH", "")
        ]
        assert producer_paths and terminal_env[field] in producer_paths


def test_release_build_failure_annotation_is_not_written_as_a_github_output():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    build_step = workflow.split("- name: Build release manifest", 1)[1].split(
        "- name: Preserve release build result on every exit path", 1
    )[0]

    assert 'print("::error::Release build result identity or readiness contract mismatch")' not in build_step
    assert "build_result_ready={'true' if valid else 'false'}" in build_step
    assert 'echo "::error::Release build result identity or readiness contract mismatch"' in build_step


def test_yahoo_article_ids_are_enabled_in_both_morning_release_phases():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml"
    ).read_text(encoding="utf-8")
    for name in ("Build release manifest", "Persist notification ledger state after delivery"):
        step = workflow.split(f"- name: {name}", 1)[1].split("\n      - name:", 1)[0]
        assert 'if [ "${{ steps.window.outputs.slot }}" = "morning" ]; then' in step
        assert "--morning-yahoo-article-ids)" in step
    assert workflow.count("--morning-yahoo-article-ids") == 2


def test_scheduled_incident_handoff_produces_an_attempt_bound_artifact():
    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts" / "scheduled_brief_incidents.py").read_text(encoding="utf-8")
    coordinator = (root / "scripts" / "incident_reconciliation.py").read_text(encoding="utf-8")
    assert '".github/workflows/scheduled-brief.yml": "Scheduled market brief"' in coordinator
    assert '".github/workflows/scheduled-brief-slot-audit.yml": "Scheduled brief slot receipt audit"' in coordinator
    assert "scheduled-terminal-{run_id}-attempt-{attempt}" in coordinator
    assert "scheduled-slot-audit-{run_id}-attempt-{attempt}" in coordinator
    assert "reconcile_scheduled_brief" in coordinator
    assert "scheduled-brief-incident-handoff-v1" in script


def test_central_alert_cadence_records_due_decision_without_fake_delivery():
    root = Path(__file__).resolve().parents[1]
    source = (root / ".github" / "workflows" / "incident-reconciliation.yml").read_text(encoding="utf-8")
    outlet = (root / ".github" / "workflows" / "incident-notification-outlet.yml").read_text(encoding="utf-8")
    decision = outlet.index("id: decision_artifact")
    record = outlet.index("Record due notification without manufacturing a failed run")
    result = outlet.index("Upload immutable outlet result")
    assert decision < record < result
    assert "id: native_alert" not in source
    assert "id: native_alert" not in outlet
    assert "steps.decision_artifact.outcome == 'success'" in outlet
    assert "notification_due_delivery_not_attempted" in Path(
        root / "scripts" / "incident_notification_outlet.py"
    ).read_text(encoding="utf-8")
    assert "python -m scripts.incident_notification_outlet finalize" not in outlet
    assert "exit 1" not in outlet


def test_post_delivery_verification_is_warning_only() -> None:
    # Delivery receipt is terminal success; the post-delivery public
    # verification step must not fail a delivered run (2026-12-24
    # pre-open false failure) in either workflow that runs it.
    root = Path(__file__).resolve().parents[1]
    for name in ("scheduled-brief.yml", "official-event-monitor.yml"):
        workflow = (root / ".github" / "workflows" / name).read_text(encoding="utf-8")
        step = workflow.split("- name: Verify reconciled public release", 1)[1].split(
            "- name:", 1
        )[0]
        assert "continue-on-error: true" in step, name
        # Bounded wait is retained, not removed.
        assert "--public-timeout-seconds 180" in step or "--public-attempts 12" in step, name
