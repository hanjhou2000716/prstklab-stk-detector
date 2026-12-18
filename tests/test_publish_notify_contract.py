from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"


def _workflow(name: str) -> str:
    return (WORKFLOW_DIR / name).read_text(encoding="utf-8")


def _send_block(workflow: str, marker: str) -> str:
    """Return a notification step and its guard for static contract checks."""
    start = workflow.index(marker)
    end = workflow.find("\n      - name:", start + len(marker))
    return workflow[start:] if end < 0 else workflow[start:end]


def test_scheduled_notification_does_not_depend_on_pages_release_gate():
    workflow = _workflow("scheduled-brief.yml")
    block = _send_block(workflow, "- name: Send scheduled Telegram report or eligible alert")
    assert "steps.late_expiry.outputs.expired != 'true'" in block
    assert "steps.writer_queue.outputs.should_continue == 'true'" in block
    assert "steps.prepared_release.outputs.current == 'true'" in block
    # Telegram delivery does not depend on Pages: the release gate only
    # controls whether the public URL / identity flag are passed; when it
    # has not passed, the sender falls back to the local snapshot.
    assert "steps.release_gate.outputs.error_category" not in block
    assert "steps.deployment.outputs.page_url || ''" in block
    assert '--manifest "${PAGES_MANIFEST_PATH:-$MANIFEST_PATH}"' in block
    assert "--allow-local-snapshot-fallback" in block
    assert "--slot-key" in block
    assert "--send-only" in block


def test_official_event_notification_requires_public_release_gate():
    workflow = _workflow("official-event-monitor.yml")
    block = _send_block(workflow, "- name: Send new official event")
    assert "steps.release_gate.outputs.allowed == 'true'" in block
    assert "--send" in block


def test_emergency_notification_requires_public_release_gate():
    workflow = _workflow("emergency-alert.yml")
    block = _send_block(workflow, "- name: Send Telegram emergency alert")
    assert "steps.release_gate.outputs.allowed == 'true'" in block
    assert "src.emergency_alert" in block


def test_emergency_release_gate_is_independent_from_research_freshness():
    workflow = _workflow("emergency-alert.yml")
    gate = workflow.split("- name: Verify deployed release before emergency delivery", 1)[1].split(
        "- name: Record delivery gate when Pages is unavailable", 1
    )[0]
    assert "--require-production-research" not in gate


def test_creator_notification_requires_parent_release_gate():
    workflow = _workflow("scheduled-brief.yml")
    block = _send_block(workflow, "- name: Send release-gated Creator notifications")
    assert "steps.release_gate.outputs.allowed == 'true'" in block
    assert "env.NOTIFY == 'true'" in block
    assert "CREATOR_NOTIFICATION_ENABLED: 'false'" in workflow


def test_production_receipts_bind_release_and_snapshot():
    for name in ("scheduled-brief.yml", "official-event-monitor.yml", "emergency-alert.yml"):
        workflow = _workflow(name)
        assert "RELEASE_ID:" in workflow
        assert "SNAPSHOT_ID:" in workflow
        assert "python -m src.delivery_callback" in workflow


def test_failed_notification_attempts_still_persist_receipts():
    scheduled = _workflow("scheduled-brief.yml")
    official = _workflow("official-event-monitor.yml")
    assert "steps.send_brief.outcome != 'skipped'" in scheduled.split(
        "- name: Persist scheduled-brief delivery receipt", 1
    )[1].split("- name:", 1)[0]
    official_receipt = official.split(
        "- name: Persist Telegram delivery receipt", 1
    )[1].split("- name:", 1)[0]
    assert "steps.send.outcome != 'skipped'" in official_receipt
    assert "steps.send.outputs.batch_results_file != ''" in official_receipt
    assert "src.delivery_callback --results-file \"$BATCH_RESULTS_FILE\"" in official_receipt


def test_controlled_photo_input_is_text_only_and_fixed_to_editor():
    workflow = _workflow("notify.yml")
    assert 'TELEGRAM_CHAT_IDS: "8869592162"' in workflow
    assert "test_chat_id" not in workflow
    assert "steps.text_acceptance.outputs.sent == 'true'" in workflow
    assert "Persist controlled Telegram delivery receipt" in workflow
    assert "DELIVERY_RECEIPT_KIND: production" in workflow
    assert "sendPhoto" not in workflow
