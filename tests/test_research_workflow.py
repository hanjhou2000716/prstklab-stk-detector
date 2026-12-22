from pathlib import Path


def test_research_workflow_deploys_the_new_research_snapshot_to_pages():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "unified-research-report.yml").read_text(encoding="utf-8")

    assert "group: main-data-writer-${{ github.run_id }}" in workflow
    assert "python -m src.writer_queue" in workflow
    assert "types: [unified-research-report]" in workflow
    assert "github.event.client_payload.taiwan_limit" in workflow
    assert "pages: write" in workflow
    assert "id-token: write" in workflow
    assert "actions/upload-pages-artifact@56afc609e74202658d3ffba0e8f6dda462b719fa" in workflow
    assert "uses: ./.github/actions/deploy-pages-retry" in workflow
    assert "id: deployment" in workflow
    assert "scan_mode" in workflow
    assert "--scan-mode \"$SCAN_MODE\"" in workflow
    assert "backtest_release_path" in workflow
    assert "--backtest-release \"$BACKTEST_RELEASE_PATH\"" in workflow
    assert "isolated artifact only; skipping data-release publication" in workflow


def test_research_workflow_clears_previous_scan_artifacts_and_fails_closed_on_invalid_release():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "unified-research-report.yml").read_text(encoding="utf-8")

    assert "Clear previous research scan artifacts" in workflow
    assert "rm -f data/*-scan*.csv data/*-summary*.json" in workflow
    assert "python -m src.release_manifest" in workflow
    assert "--require-production-research" in workflow
    assert "src.release_manifest ||" not in workflow


def test_incomplete_research_keeps_last_successful_snapshot_and_uploads_diagnostic():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "unified-research-report.yml").read_text(encoding="utf-8")

    assert "Save last successful research snapshot" in workflow
    assert "Gate research publication and preserve previous success" in workflow
    assert "research-report-latest.json" in workflow
    assert "no public release will be published" in workflow
    assert "steps.research_gate.outputs.publish == 'true'" in workflow


def test_research_gate_reuses_production_acceptance_before_manifest_publish():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "unified-research-report.yml").read_text(encoding="utf-8")

    assert "production_research_contract_errors" in workflow
    assert "production_strategy_matrix_errors" in workflow
    assert "and not contract_errors" in workflow


def test_incomplete_research_cannot_publish_data_release_after_market_refresh():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "unified-research-report.yml").read_text(encoding="utf-8")

    # There is now a cache-only publish path for incomplete runs.  Locate the
    # actual public site/data release rather than the preceding cache commit.
    publish_marker = "python -m src.data_release --publish --branch \"$DATA_RELEASE_BRANCH\" --include site/data"
    publish_index = workflow.index(publish_marker)
    before_publish = workflow[max(0, publish_index - 260):publish_index]
    assert "steps.research_gate.outputs.publish == 'true'" in before_publish
    assert "publish=false" in workflow


def test_post_close_brief_is_scheduled_for_1420_taipei_time():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduled-brief.yml").read_text(encoding="utf-8")
    # 14:05 Taipei early-prepare cron for the 14:20 post-close anchor.
    assert 'cron: "5 6 * * 1-5"' in workflow


def test_research_scan_uses_exchange_close_slots_instead_of_old_fixed_morning_run():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "unified-research-report.yml").read_text(encoding="utf-8")
    assert "cron: '30 7 * * 1-5'" in workflow
    assert "cron: '0 20 * * 1-6'" in workflow
    assert "cron: '0 21 * * 1-6'" in workflow
    assert "cron: '0 22 * * 1-6'" in workflow
    assert "cron: '0 2 * * 1-5'" not in workflow
