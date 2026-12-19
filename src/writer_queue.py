"""Serialize production data writers without GitHub's one-pending-run trap.

GitHub Actions concurrency keeps one running and one pending run per group;
when a third run arrives it replaces the pending run.  Production refreshes
therefore use a unique concurrency key and this bounded GitHub-run queue to
wait for older writer runs before touching ``data-release``.  The queue is
fail-closed: an unavailable Actions API never permits a concurrent publish.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import io
import json
import os
import re
import time
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request, urlopen

from src.scheduled_slot_audit import _open_artifact_url

# The run name is user-configurable (`run-name:`) and scheduled-brief uses it
# to include the slot. Identify writers by the immutable workflow path and ID
# returned by GitHub's Actions API instead.
WRITER_WORKFLOW_IDENTITIES = {
    ".github/workflows/scheduled-brief.yml": 318853044,
    ".github/workflows/emergency-alert.yml": 319337480,
    ".github/workflows/refresh-dashboard.yml": 318848659,
    ".github/workflows/monitor-health.yml": 326066489,
    ".github/workflows/official-event-monitor.yml": 320209983,
    ".github/workflows/unified-research-report.yml": 319283753,
    # Static Pages publishers share the same fence because they can replace
    # the public site while a release gate is reading it.
    ".github/workflows/deploy-pages.yml": 318841880,
}
# A run holds the shared publication queue only after this exact job reaches
# its publication gate. Keep job and step names beside the immutable workflow
# identity so a newly added publisher cannot silently escape serialization.
WRITER_QUEUE_GATES = {
    ".github/workflows/scheduled-brief.yml": {
        "workflow_id": 318853044,
        "job_name": "refresh-notify-deploy",
        "step_name": "Wait for production writer queue",
    },
    ".github/workflows/emergency-alert.yml": {
        "workflow_id": 319337480,
        "job_name": "send-emergency-alert",
        "step_name": "Wait for production writer queue",
    },
    ".github/workflows/refresh-dashboard.yml": {
        "workflow_id": 318848659,
        "job_name": "refresh-and-deploy",
        "step_name": "Wait for production writer queue",
    },
    ".github/workflows/monitor-health.yml": {
        "workflow_id": 326066489,
        "job_name": "publish-monitor-health",
        "step_name": "Wait for production writer queue",
    },
    ".github/workflows/official-event-monitor.yml": {
        "workflow_id": 320209983,
        "job_name": "monitor-send-deploy",
        "step_name": "Wait for production writer queue",
    },
    ".github/workflows/unified-research-report.yml": {
        "workflow_id": 319283753,
        "job_name": "build-and-deploy",
        "step_name": "Recheck production revision before persistence",
    },
    ".github/workflows/deploy-pages.yml": {
        "workflow_id": 318841880,
        "job_name": "deploy",
        "step_name": "Wait for the production writer queue",
    },
}
WRITER_PRE_GATE_JOBS = {
    ".github/workflows/scheduled-brief.yml": ("occurrence",),
    ".github/workflows/official-event-monitor.yml": ("monitor-admission",),
}
_WORKFLOW_CONTRACTS_PATH = Path(__file__).with_name("writer_workflow_contracts.json")
_WORKFLOW_CONTENT_HASH_CACHE: dict[tuple[str, str], dict[str, object]] = {}


def publication_gate_contract_fingerprint(
    path: str, gate: Mapping[str, object], workflow_content_sha256: str = "",
) -> str:
    """Fingerprint the gate identity together with the exact workflow source bytes."""
    canonical = "\n".join((
        "writer-publication-gate-v2",
        path,
        str(gate.get("workflow_id") or ""),
        str(gate.get("job_name") or ""),
        str(gate.get("step_name") or ""),
        str(workflow_content_sha256 or ""),
    ))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _workflow_path_from_env() -> str:
    workflow_ref = os.environ.get("GITHUB_WORKFLOW_REF", "")
    match = re.search(r"(\.github/workflows/[^@]+\.ya?ml)@", workflow_ref)
    return match.group(1) if match else ""


def _workflow_content_hash(path: str) -> str:
    workspace = Path(os.environ.get("GITHUB_WORKSPACE", "."))
    source = workspace / path
    try:
        workflow_bytes = source.read_bytes().replace(b"\r\n", b"\n")
        return hashlib.sha256(workflow_bytes).hexdigest()
    except OSError as exc:
        raise WriterQueueError("writer_publication_admission_workflow_unreadable") from exc


def _known_workflow_contracts() -> dict[str, object]:
    try:
        value = json.loads(_WORKFLOW_CONTRACTS_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise WriterQueueError("writer_workflow_contract_unavailable") from exc
    if not isinstance(value, Mapping) or value.get("schema_version") != "writer-workflow-contracts-v1":
        raise WriterQueueError("writer_workflow_contract_schema_invalid")
    current = value.get("writer_workflows")
    legacy = value.get("verified_legacy_commits")
    if not isinstance(current, Mapping) or not isinstance(legacy, Mapping):
        raise WriterQueueError("writer_workflow_contract_shape_invalid")
    return dict(value)


def _contract_for_content_hash(path: str, content_hash: str) -> dict[str, object]:
    data = _known_workflow_contracts()
    matches: list[Mapping[str, object]] = []
    active = data.get("writer_workflows")
    if isinstance(active, Mapping):
        contract = active.get(path)
        if isinstance(contract, Mapping) and contract.get("workflow_content_sha256") == content_hash:
            matches.append(contract)
    legacy = data.get("verified_legacy_commits")
    if isinstance(legacy, Mapping):
        for revision, workflow_map in legacy.items():
            if not isinstance(revision, str) or not isinstance(workflow_map, Mapping):
                continue
            contract = workflow_map.get(path)
            if isinstance(contract, Mapping) and contract.get("workflow_content_sha256") == content_hash:
                matches.append(contract)
    canonical = {
        json.dumps(item, sort_keys=True, separators=(",", ":"))
        for item in matches
    }
    if not matches:
        raise WriterQueueError("writer_workflow_contract_sha_unknown")
    if len(canonical) != 1:
        raise WriterQueueError("writer_workflow_contract_ambiguous")
    return dict(matches[0])


def _verified_workflow_contract(
    run: Mapping[str, object], *, api_url: str, repository: str, token: str,
    deadline_monotonic: float | None,
) -> dict[str, object]:
    """Resolve the workflow contract from immutable source bytes at run.head_sha."""
    path = str(run.get("path") or "")
    revision = str(run.get("head_sha") or "").strip().lower()
    workflow_id = _positive_int(run.get("workflow_id"))
    if path not in WRITER_QUEUE_GATES or workflow_id != WRITER_WORKFLOW_IDENTITIES.get(path):
        raise WriterQueueError("writer_workflow_contract_identity_invalid")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise WriterQueueError("writer_workflow_contract_revision_invalid")
    key = (revision, path)
    cached = _WORKFLOW_CONTENT_HASH_CACHE.get(key)
    if cached is not None:
        return dict(cached)
    endpoint = (
        f"{api_url.rstrip('/')}/repos/{repository}/contents/"
        f"{quote(path, safe='/')}?ref={revision}"
    )
    payload, _link = _request_json(
        endpoint, token=token, deadline_monotonic=deadline_monotonic,
    )
    if not isinstance(payload, Mapping):
        raise RetryableQueueSnapshotError("writer_workflow_contract_response_invalid")
    size = _positive_int(payload.get("size"))
    if (
        str(payload.get("path") or "") != path
        or str(payload.get("type") or "") != "file"
        or str(payload.get("encoding") or "") != "base64"
        or size is None or size > 512_000
    ):
        raise WriterQueueError("writer_workflow_contract_source_invalid")
    try:
        # GitHub's Contents API may line-wrap base64 content for older
        # workflow blobs. Ignore ASCII whitespace only, then keep strict
        # alphabet/padding validation so malformed content still fails closed.
        encoded_content = str(payload.get("content") or "").encode("ascii")
        compact_content = encoded_content.translate(None, b" \t\r\n\v\f")
        source = base64.b64decode(compact_content, validate=True)
    except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
        raise WriterQueueError("writer_workflow_contract_source_encoding_invalid") from exc
    if len(source) != size:
        raise WriterQueueError("writer_workflow_contract_source_size_mismatch")
    git_blob_sha = hashlib.sha1(b"blob " + str(size).encode("ascii") + b"\0" + source).hexdigest()
    if not re.fullmatch(r"[0-9a-f]{40}", str(payload.get("sha") or "")) or git_blob_sha != str(payload.get("sha")):
        raise WriterQueueError("writer_workflow_contract_blob_sha_mismatch")
    content_hash = hashlib.sha256(source).hexdigest()
    contract = _contract_for_content_hash(path, content_hash)
    if (
        _positive_int(contract.get("workflow_id")) != workflow_id
        or str(contract.get("workflow_path") or "") != path
    ):
        raise WriterQueueError("writer_workflow_contract_definition_mismatch")
    contract["workflow_content_sha256"] = content_hash
    contract["source_commit_sha"] = revision
    _WORKFLOW_CONTENT_HASH_CACHE[key] = dict(contract)
    return contract


def create_publication_admission() -> dict[str, object]:
    """Write an attempt-bound record immediately before entering the writer queue."""
    path = _workflow_path_from_env()
    gate = WRITER_QUEUE_GATES.get(path)
    if not gate:
        raise WriterQueueError("writer_publication_admission_workflow_unregistered")
    try:
        run_id = int(os.environ.get("GITHUB_RUN_ID", "0"))
        attempt = int(os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
    except (TypeError, ValueError) as exc:
        raise WriterQueueError("writer_publication_admission_attempt_invalid") from exc
    run_sha = os.environ.get("GITHUB_SHA", "").strip().lower()
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").strip()
    if run_id <= 0 or attempt <= 0 or not re.fullmatch(r"[0-9a-f]{40}", run_sha) or not repository or not token:
        raise WriterQueueError("writer_publication_admission_identity_invalid")
    content_hash = _workflow_content_hash(path)
    contract = _contract_for_content_hash(path, content_hash)
    if (
        _positive_int(contract.get("workflow_id")) != _positive_int(gate.get("workflow_id"))
        or str(contract.get("gate_job") or "") != str(gate.get("job_name") or "")
        or str(contract.get("gate_step") or "") != str(gate.get("step_name") or "")
    ):
        raise WriterQueueError("writer_publication_admission_contract_mismatch")
    jobs = _fetch_attempt_jobs(
        run_id=run_id, attempt=attempt, api_url=api_url,
        repository=repository, token=token,
        deadline_monotonic=time.monotonic() + 30,
    )
    matches = [job for job in jobs if str(job.get("name") or "") == str(gate["job_name"])]
    if len(matches) != 1 or _positive_int(matches[0].get("id")) is None:
        raise WriterQueueError("writer_publication_admission_job_identity_invalid")
    workflow_id = _positive_int(gate.get("workflow_id"))
    if workflow_id is None:
        raise WriterQueueError("writer_publication_admission_workflow_unregistered")
    record: dict[str, object] = {
        "schema_version": "writer-publication-admission-v1",
        "run_id": run_id,
        "attempt": attempt,
        "job_id": _positive_int(matches[0].get("id")),
        "job_name": str(gate["job_name"]),
        "workflow_id": workflow_id,
        "workflow_path": path,
        "workflow_sha": run_sha,
        "workflow_content_sha256": content_hash,
        "contract_fingerprint": publication_gate_contract_fingerprint(path, gate, content_hash),
    }
    output = Path(os.environ.get("WRITER_ADMISSION_PATH", "writer-publication-admission.json"))
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    os.replace(temporary, output)
    return record


_WRITER_WORKFLOW_PATH_BY_ID = {value: key for key, value in WRITER_WORKFLOW_IDENTITIES.items()}
ACTIVE_STATUSES = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
_RUNS_PER_PAGE = 100
_MAX_RUN_PAGES_PER_STATUS = 100
# A live Actions queue can move runs between states during paginated reads.
# Retry incomplete snapshots for a bounded settle window before failing closed.
_QUEUE_SNAPSHOT_RECOVERY_DELAYS = (2.0, 5.0, 10.0, 15.0, 20.0)


def _next_jobs_page_url(
    link_header: str | None,
    *,
    api_url: str,
    repository: str,
    run_id: int,
    attempt: int,
    current_page: int,
) -> str | None:
    """Validate a jobs endpoint pagination link before following it."""
    next_links = _extract_next_links(link_header, error_prefix="writer_queue_jobs_pagination")
    if not next_links:
        return None
    if len(next_links) != 1:
        raise WriterQueueError("writer_queue_jobs_pagination_ambiguous")
    next_url = next_links[0]
    parsed = urlsplit(next_url)
    api = urlsplit(api_url)
    expected_path = (
        f"{api.path.rstrip('/')}/repos/{repository}/actions/runs/"
        f"{run_id}/attempts/{attempt}/jobs"
    )
    if (
        parsed.scheme.casefold() != api.scheme.casefold()
        or parsed.netloc.casefold() != api.netloc.casefold()
        or parsed.path != expected_path
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise WriterQueueError("writer_queue_jobs_pagination_identity_invalid")
    try:
        query = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
        if (
            set(query) != {"per_page", "page"}
            or query["per_page"] != [str(_RUNS_PER_PAGE)]
            or query["page"] != [str(current_page + 1)]
        ):
            raise ValueError("unexpected jobs page query")
    except ValueError:
        raise WriterQueueError("writer_queue_jobs_pagination_query_invalid") from None
    return next_url


def _next_page_url(
    link_header: str | None,
    *,
    api_url: str,
    repository: str,
    status: str,
    current_page: int,
) -> str | None:
    """Return GitHub's next-page URL after validating its API identity."""
    next_links = _extract_next_links(link_header, error_prefix="writer_queue_pagination")
    if not next_links:
        return None
    if len(next_links) != 1:
        raise WriterQueueError("GitHub Actions queue pagination link is ambiguous")

    next_url = next_links[0]
    parsed = urlsplit(next_url)
    api = urlsplit(api_url)
    expected_path = f"{api.path.rstrip('/')}/repos/{repository}/actions/runs"
    if (
        parsed.scheme.casefold() != api.scheme.casefold()
        or parsed.netloc.casefold() != api.netloc.casefold()
        or parsed.path != expected_path
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise WriterQueueError("GitHub Actions queue pagination link identity invalid")

    try:
        query = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
        if (
            set(query) != {"per_page", "status", "page"}
            or query["per_page"] != [str(_RUNS_PER_PAGE)]
            or query["status"] != [status]
            or query["page"] != [str(current_page + 1)]
        ):
            raise ValueError("unexpected page query")
    except ValueError:
        raise WriterQueueError("GitHub Actions queue pagination link query invalid") from None
    return next_url


def _extract_next_links(link_header: str | None, *, error_prefix: str) -> list[str]:
    """Parse every Link entry strictly so malformed pagination cannot look complete."""
    if not link_header:
        return []
    next_links: list[str] = []
    for entry in link_header.split(","):
        match = re.fullmatch(
            r'\s*<([^<>]+)>\s*;\s*rel="([^"]+)"(?:\s*;\s*[A-Za-z0-9_-]+="[^"]*")*\s*',
            entry,
        )
        if not match:
            raise WriterQueueError(f"{error_prefix}_link_invalid")
        if "next" in match.group(2).split():
            next_links.append(match.group(1))
    if len(next_links) > 1:
        raise WriterQueueError(f"{error_prefix}_link_ambiguous")
    return next_links


class WriterQueueError(RuntimeError):
    """Raised when the production writer queue cannot be established."""


class WriterQueueTimeout(WriterQueueError):
    """A bounded queue wait ended while verified publication blockers remained."""

    def __init__(
        self,
        blockers: Iterable[int],
        waited_seconds: int,
        complete_snapshots: int,
        *,
        recovery_rounds: int = 0,
        deferred_candidates: Iterable[Mapping[str, object]] = (),
        blocker_details: Iterable[Mapping[str, object]] = (),
    ) -> None:
        self.blockers = tuple(sorted({int(value) for value in blockers}))
        self.waited_seconds = max(0, int(waited_seconds))
        self.complete_snapshots = max(0, int(complete_snapshots))
        self.recovery_rounds = max(0, int(recovery_rounds))
        self.deferred_candidates = tuple(dict(row) for row in deferred_candidates)
        self.blocker_details = tuple(dict(row) for row in blocker_details)
        super().__init__(
            "writer queue timed out; active blockers="
            f"{','.join(map(str, self.blockers))}; waited_seconds={self.waited_seconds}; "
            f"complete_snapshots={self.complete_snapshots}; recovery_rounds={self.recovery_rounds}; "
            f"deferred_candidates={len(self.deferred_candidates)}; reason=writer_queue_timeout"
        )


class RetryableQueueSnapshotError(WriterQueueError):
    """A complete queue snapshot could not be read consistently; restart at page one."""


def queue_error_is_degraded(exc: WriterQueueError) -> bool:
    """Return true only for bounded queue waits/reads that safely block publication.

    These results have ``should_continue=false`` and are fully recorded for the
    incident reconciler. Contract, identity, and authorization failures remain
    hard workflow failures.
    """
    return isinstance(exc, (WriterQueueTimeout, RetryableQueueSnapshotError))


class QueueRuns(list[dict[str, object]]):
    """A complete queue snapshot with bounded recovery diagnostics."""

    def __init__(
        self,
        values: Iterable[dict[str, object]] = (),
        *,
        recovery_rounds: int = 0,
        deferred_candidates: Iterable[dict[str, object]] = (),
    ) -> None:
        super().__init__(values)
        self.recovery_rounds = recovery_rounds
        self.deferred_candidates = tuple(dict(row) for row in deferred_candidates)


@dataclass(frozen=True)
class QueueResult:
    waited_seconds: int
    checks: int
    blockers: tuple[int, ...]
    status: str = "acquired"
    reason: str = "queue_acquired"
    run_sha: str = ""
    main_sha: str = ""
    recovery_rounds: int = 0
    complete_snapshots: int = 0
    verified_blockers: tuple[int, ...] = ()
    deferred_candidates: tuple[int, ...] = ()
    admission_at: str = ""
    deferred_candidate_reasons: tuple[str, ...] = ()
    deferred_candidate_details: tuple[dict[str, object], ...] = ()
    queue_budget_seconds: int = 0
    remaining_seconds: int = 0


def _timestamp(run: Mapping[str, object], field: str) -> datetime | None:
    value = run.get(field)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _attempt_started(run: Mapping[str, object]) -> datetime | None:
    """Return the actual publication-gate entry time when available."""
    return _timestamp(run, "queue_gate_started_at") or _timestamp(run, "run_started_at") or _timestamp(run, "created_at")


def _run_id(run: Mapping[str, object]) -> int | None:
    try:
        return int(str(run.get("id") or ""))
    except (TypeError, ValueError):
        return None


def _workflow_identity(run: Mapping[str, object]) -> bool:
    """Validate a GitHub run's immutable workflow path/ID pair."""
    path = str(run.get("path") or "").strip()
    raw_id = run.get("workflow_id")
    try:
        workflow_id = int(str(raw_id))
    except (TypeError, ValueError):
        workflow_id = None
    expected_id = WRITER_WORKFLOW_IDENTITIES.get(path)
    expected_path = _WRITER_WORKFLOW_PATH_BY_ID.get(workflow_id) if workflow_id is not None else None
    if expected_id is not None and workflow_id != expected_id:
        raise WriterQueueError("writer_workflow_identity_mismatch")
    if expected_path is not None and path != expected_path:
        raise WriterQueueError("writer_workflow_identity_mismatch")
    return expected_id is not None and workflow_id == expected_id


def blocking_runs(
    runs: Iterable[Mapping[str, object]],
    *,
    current_run_id: int,
    current_created_at: datetime | None = None,
    current_attempt_started_at: datetime | None = None,
    ignored_run_ids: Iterable[int] = (),
) -> list[dict[str, object]]:
    """Return older active production writers in publication-gate FIFO order."""
    ignored = {int(value) for value in ignored_run_ids}
    blockers: list[dict[str, object]] = []
    current_rows: list[Mapping[str, object]] = []
    candidates: list[Mapping[str, object]] = []
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        run_id = _run_id(run)
        if run_id is None:
            continue
        if not _workflow_identity(run):
            continue
        if str(run.get("status") or "").casefold() not in ACTIVE_STATUSES:
            continue
        if run_id == current_run_id:
            current_rows.append(run)
            continue
        if run_id in ignored:
            continue
        candidates.append(run)

    if len(current_rows) > 1:
        attempts = {str(row.get("run_attempt") or "") for row in current_rows}
        if len(attempts) > 1:
            raise WriterQueueError("current_run_attempt_identity_ambiguous")
    if current_rows and str(current_rows[0].get("queue_gate_state") or "") != "admitted":
        raise WriterQueueError("current_publication_gate_not_verified")
    current_started = (
        _timestamp(current_rows[0], "queue_gate_started_at") if current_rows else None
    ) or current_attempt_started_at or current_created_at
    if current_started is None:
        raise WriterQueueError("current_run_attempt_start_unavailable")
    current_job_id = _positive_int(current_rows[0].get("queue_gate_job_id")) if current_rows else None
    if current_rows and current_job_id is None:
        raise WriterQueueError("current_publication_gate_job_id_unavailable")
    for run in candidates:
        gate_state = str(run.get("queue_gate_state") or "unknown")
        if gate_state == "deferred":
            continue
        if gate_state != "admitted":
            raise WriterQueueError("writer_publication_gate_state_unknown")
        started = _timestamp(run, "queue_gate_started_at")
        if started is None:
            raise WriterQueueError("writer_publication_gate_start_unavailable")
        if started > current_started:
            continue
        if started == current_started:
            candidate_job_id = _positive_int(run.get("queue_gate_job_id"))
            if candidate_job_id is None or current_job_id is None:
                raise WriterQueueError("writer_publication_gate_order_ambiguous")
            if candidate_job_id == current_job_id:
                continue
            if candidate_job_id > current_job_id:
                continue
        blockers.append(dict(run))

    def queue_order(run: Mapping[str, object]) -> tuple[datetime, int, int]:
        started = _timestamp(run, "queue_gate_started_at")
        if started is None:
            raise WriterQueueError("writer_publication_gate_start_unavailable")
        job_id = _positive_int(run.get("queue_gate_job_id"))
        if job_id is None:
            raise WriterQueueError("writer_publication_gate_job_id_unavailable")
        return started, job_id, _run_id(run) or 0

    return sorted(blockers, key=queue_order)


def _positive_int(value: object) -> int | None:
    try:
        parsed = int(str(value or ""))
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _request_json(
    url: str,
    *,
    token: str,
    deadline_monotonic: float | None,
) -> tuple[object, str | None]:
    request = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "prstk-production-writer-queue",
    })
    timeout = 15.0
    if deadline_monotonic is not None:
        remaining = deadline_monotonic - time.monotonic()
        if remaining <= 0:
            raise RetryableQueueSnapshotError("writer_queue_snapshot_deadline_exhausted")
        timeout = min(timeout, remaining)
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
            headers = getattr(response, "headers", None)
            header_getter = getattr(headers, "get", None) if headers is not None else None
            link = header_getter("Link") if callable(header_getter) else None
            if link is None and callable(getattr(response, "getheader", None)):
                link = response.getheader("Link")
            return payload, str(link) if link is not None else None
    except HTTPError as exc:
        if exc.code == 429 or 500 <= exc.code <= 599:
            raise RetryableQueueSnapshotError(f"writer_queue_transient_http_{exc.code}") from exc
        raise WriterQueueError(f"writer_queue_api_http_{exc.code}") from exc
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise RetryableQueueSnapshotError(
            f"writer_queue_api_temporary_error:{type(exc).__name__}"
        ) from exc


def _fetch_attempt_jobs(
    *,
    run_id: int,
    attempt: int,
    api_url: str,
    repository: str,
    token: str,
    deadline_monotonic: float | None = None,
) -> list[dict[str, object]]:
    """Read all jobs for one immutable attempt, restarting is handled by the caller."""
    expected_total: int | None = None
    rows: dict[int, dict[str, object]] = {}
    page = 1
    url = (
        f"{api_url.rstrip('/')}/repos/{repository}/actions/runs/{run_id}"
        f"/attempts/{attempt}/jobs?per_page={_RUNS_PER_PAGE}&page={page}"
    )
    seen_urls: set[str] = set()
    while page <= _MAX_RUN_PAGES_PER_STATUS:
        if url in seen_urls:
            raise WriterQueueError("writer_queue_jobs_pagination_cycle")
        seen_urls.add(url)
        payload, link = _request_json(
            url, token=token, deadline_monotonic=deadline_monotonic,
        )
        values = payload.get("jobs") if isinstance(payload, Mapping) else None
        count = payload.get("total_count") if isinstance(payload, Mapping) else None
        if not isinstance(values, list) or not isinstance(count, int) or count < 0:
            raise WriterQueueError("writer_queue_jobs_response_contract_invalid")
        if expected_total is None:
            expected_total = count
        elif expected_total != count:
            raise RetryableQueueSnapshotError("writer_queue_jobs_total_changed_during_read")
        for item in values:
            if not isinstance(item, dict):
                raise WriterQueueError("writer_queue_job_contract_invalid")
            job_id = _positive_int(item.get("id"))
            if job_id is None:
                raise WriterQueueError("writer_queue_job_id_invalid")
            previous = rows.get(job_id)
            if previous is not None and previous != item:
                raise RetryableQueueSnapshotError("writer_queue_job_changed_during_read")
            rows[job_id] = item
        next_url = _next_jobs_page_url(
            link,
            api_url=api_url,
            repository=repository,
            run_id=run_id,
            attempt=attempt,
            current_page=page,
        )
        if next_url is None:
            if len(rows) < expected_total:
                raise RetryableQueueSnapshotError("writer_queue_jobs_pagination_incomplete")
            break
        url = next_url
        page += 1
    else:
        raise WriterQueueError("writer_queue_jobs_pagination_limit_exceeded")
    return list(rows.values())


def _read_publication_admission(
    *,
    run: Mapping[str, object],
    gate: Mapping[str, object],
    job_id: int,
    api_url: str,
    repository: str,
    token: str,
    deadline_monotonic: float | None,
    trusted_contract: Mapping[str, object] | None = None,
) -> dict[str, object] | None:
    """Read and verify the exact attempt's admission artifact, if one exists."""
    run_id = _run_id(run)
    attempt = _positive_int(run.get("run_attempt")) or 1
    path = str(run.get("path") or "")
    workflow_sha = str(run.get("head_sha") or "").lower()
    if run_id is None or not workflow_sha:
        raise WriterQueueError("writer_publication_admission_run_identity_invalid")
    contract = dict(trusted_contract) if trusted_contract is not None else _verified_workflow_contract(
        run, api_url=api_url, repository=repository, token=token,
        deadline_monotonic=deadline_monotonic,
    )
    trusted_hash = str(contract.get("workflow_content_sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", trusted_hash):
        raise WriterQueueError("writer_workflow_contract_hash_invalid")
    expected_name = f"writer-publication-admission-{run_id}-{attempt}"
    endpoint = (
        f"{api_url.rstrip('/')}/repos/{repository}/actions/runs/{run_id}/artifacts"
        "?per_page=100&page=1"
    )
    payload, _link = _request_json(
        endpoint, token=token, deadline_monotonic=deadline_monotonic,
    )
    rows = payload.get("artifacts") if isinstance(payload, Mapping) else None
    total = payload.get("total_count") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list) or not isinstance(total, int) or total != len(rows) or total > 100:
        raise RetryableQueueSnapshotError("writer_publication_admission_artifact_list_incomplete")
    matches = [item for item in rows if isinstance(item, Mapping) and item.get("name") == expected_name]
    if len(matches) > 1:
        raise WriterQueueError("writer_publication_admission_artifact_ambiguous")
    if not matches:
        return None
    artifact = matches[0]
    artifact_id = _positive_int(artifact.get("id"))
    created_at = _timestamp(artifact, "created_at")
    workflow_run = artifact.get("workflow_run")
    if (
        artifact_id is None or created_at is None or artifact.get("expired") is True
        or (isinstance(workflow_run, Mapping) and _positive_int(workflow_run.get("id")) != run_id)
        or (isinstance(workflow_run, Mapping) and str(workflow_run.get("head_sha") or "").lower() != workflow_sha)
    ):
        raise WriterQueueError("writer_publication_admission_artifact_identity_invalid")
    remaining = 15.0 if deadline_monotonic is None else deadline_monotonic - time.monotonic()
    if remaining <= 0:
        raise RetryableQueueSnapshotError("writer_publication_admission_download_deadline_exhausted")
    archive_url = f"{api_url.rstrip('/')}/repos/{repository}/actions/artifacts/{artifact_id}/zip"
    request = Request(archive_url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "prstk-publication-admission-audit",
    })
    try:
        with _open_artifact_url(request, timeout=max(1, int(min(15.0, remaining)))) as response:
            archive = response.read(1_048_577)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise RetryableQueueSnapshotError(
            f"writer_publication_admission_download_unavailable:{type(exc).__name__}"
        ) from exc
    if len(archive) > 1_048_576:
        raise WriterQueueError("writer_publication_admission_archive_too_large")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            names = [name for name in bundle.namelist() if not name.endswith("/")]
            if names != ["writer-publication-admission.json"]:
                raise WriterQueueError("writer_publication_admission_archive_contract_invalid")
            info = bundle.getinfo(names[0])
            if info.file_size > 65_536:
                raise WriterQueueError("writer_publication_admission_record_too_large")
            record = json.loads(bundle.read(info).decode("utf-8"))
    except (zipfile.BadZipFile, KeyError, UnicodeError, json.JSONDecodeError) as exc:
        raise WriterQueueError("writer_publication_admission_archive_invalid") from exc
    if not isinstance(record, Mapping):
        raise WriterQueueError("writer_publication_admission_record_invalid")
    content_hash = str(record.get("workflow_content_sha256") or "")
    expected_fingerprint = publication_gate_contract_fingerprint(path, gate, trusted_hash)
    if (
        record.get("schema_version") != "writer-publication-admission-v1"
        or _positive_int(record.get("run_id")) != run_id
        or _positive_int(record.get("attempt")) != attempt
        or _positive_int(record.get("job_id")) != job_id
        or _positive_int(record.get("workflow_id")) != _positive_int(run.get("workflow_id"))
        or str(record.get("job_name") or "") != str(gate.get("job_name") or "")
        or str(record.get("workflow_path") or "") != path
        or str(record.get("workflow_sha") or "").lower() != workflow_sha
        or not re.fullmatch(r"[0-9a-f]{64}", content_hash)
        or content_hash != trusted_hash
        or str(record.get("contract_fingerprint") or "") != expected_fingerprint
    ):
        raise WriterQueueError("writer_publication_admission_record_identity_invalid")
    return {
        "artifact_id": artifact_id,
        "artifact_name": expected_name,
        "created_at": created_at.isoformat(),
        "job_id": job_id,
        "contract_fingerprint": expected_fingerprint,
        "workflow_content_sha256": content_hash,
        "contract_source": str(contract.get("source_commit_sha") or "fixed_sha_workflow_api"),
    }


def _publication_admission_artifact_exists(
    *, run: Mapping[str, object], api_url: str, repository: str, token: str,
    deadline_monotonic: float | None,
) -> bool:
    """Check admission identity even during the API's multi-job visibility gap."""
    run_id = _run_id(run)
    attempt = _positive_int(run.get("run_attempt")) or 1
    sha = str(run.get("head_sha") or "").lower()
    if run_id is None or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise WriterQueueError("writer_publication_admission_run_identity_invalid")
    endpoint = (
        f"{api_url.rstrip('/')}/repos/{repository}/actions/runs/{run_id}/artifacts"
        "?per_page=100&page=1"
    )
    payload, _link = _request_json(
        endpoint, token=token, deadline_monotonic=deadline_monotonic,
    )
    rows = payload.get("artifacts") if isinstance(payload, Mapping) else None
    total = payload.get("total_count") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list) or not isinstance(total, int) or total != len(rows) or total > 100:
        raise RetryableQueueSnapshotError("writer_publication_admission_artifact_list_incomplete")
    name = f"writer-publication-admission-{run_id}-{attempt}"
    matches = [item for item in rows if isinstance(item, Mapping) and item.get("name") == name]
    if len(matches) > 1:
        raise WriterQueueError("writer_publication_admission_artifact_ambiguous")
    if not matches:
        return False
    artifact = matches[0]
    workflow_run = artifact.get("workflow_run")
    if (
        artifact.get("expired") is True
        or not isinstance(workflow_run, Mapping)
        or _positive_int(workflow_run.get("id")) != run_id
        or str(workflow_run.get("head_sha") or "").lower() != sha
    ):
        raise WriterQueueError("writer_publication_admission_artifact_identity_invalid")
    return True


def _protected_publication_started(
    jobs: Iterable[Mapping[str, object]],
    contract: Mapping[str, object],
) -> bool:
    """Return whether any contract-listed protected step actually ran.

    GitHub may attach ``started_at`` to skipped steps and later diagnostic
    steps can execute after a skipped publication gate. Neither is evidence
    that a writer entered protected work. Resolve every protected step from
    the fixed workflow contract and fail closed on incomplete API evidence.
    """
    raw_jobs = contract.get("protected_jobs")
    raw_steps = contract.get("protected_steps")
    if (
        not isinstance(raw_jobs, list)
        or not raw_jobs
        or any(not isinstance(name, str) or not name for name in raw_jobs)
        or not isinstance(raw_steps, list)
        or not raw_steps
    ):
        raise WriterQueueError("writer_workflow_contract_protected_steps_invalid")
    by_name: dict[str, Mapping[str, object]] = {}
    for job in jobs:
        name = str(job.get("name") or "")
        if not name:
            raise RetryableQueueSnapshotError("writer_queue_protected_job_identity_missing")
        if name in by_name:
            raise WriterQueueError("writer_queue_protected_job_identity_ambiguous")
        by_name[name] = job
    protected_names = tuple(raw_jobs)
    if not set(protected_names).issubset(by_name):
        raise RetryableQueueSnapshotError("writer_queue_protected_job_snapshot_incomplete")
    for job_name in protected_names:
        job = by_name[job_name]
        job_status = str(job.get("status") or "").casefold()
        job_conclusion = str(job.get("conclusion") or "").casefold()
        if job_status == "completed" and job_conclusion == "skipped":
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            raise RetryableQueueSnapshotError("writer_queue_protected_steps_unavailable")
        expected_steps = [
            item for item in raw_steps
            if isinstance(item, Mapping) and str(item.get("job") or "") == job_name
        ]
        if not expected_steps:
            raise WriterQueueError("writer_workflow_contract_protected_job_steps_missing")
        for expected in expected_steps:
            step_name = str(expected.get("name") or "")
            if not step_name:
                raise WriterQueueError("writer_workflow_contract_protected_step_identity_invalid")
            matches = [
                step for step in steps
                if isinstance(step, Mapping) and str(step.get("name") or "") == step_name
            ]
            if len(matches) != 1:
                raise RetryableQueueSnapshotError("writer_queue_protected_step_snapshot_incomplete")
            step = matches[0]
            step_status = str(step.get("status") or "").casefold()
            step_conclusion = str(step.get("conclusion") or "").casefold()
            if step_status == "completed" and step_conclusion == "skipped":
                continue
            if step_status == "in_progress":
                return True
            if step_status == "completed" and step_conclusion in {
                "success", "failure", "cancelled", "timed_out", "action_required", "neutral",
            }:
                return True
            raise RetryableQueueSnapshotError("writer_queue_protected_step_state_unresolved")
    return False


def _annotate_publication_gate(
    run: dict[str, object],
    *,
    api_url: str,
    repository: str,
    token: str,
    deadline_monotonic: float | None,
) -> dict[str, object] | None:
    """Attach verified gate evidence; return a safe deferred-candidate record."""
    path = str(run.get("path") or "")
    gate = WRITER_QUEUE_GATES.get(path)
    if gate is None:
        return None
    if _positive_int(run.get("workflow_id")) != gate["workflow_id"]:
        raise WriterQueueError("writer_publication_gate_workflow_identity_mismatch")
    workflow_contract = _verified_workflow_contract(
        run, api_url=api_url, repository=repository, token=token,
        deadline_monotonic=deadline_monotonic,
    )
    contract_gate_job = str(workflow_contract.get("gate_job") or "")
    contract_gate_step = str(workflow_contract.get("gate_step") or "")
    if not contract_gate_job or not contract_gate_step:
        raise WriterQueueError("writer_workflow_contract_gate_missing")
    gate = {**gate, "job_name": contract_gate_job, "step_name": contract_gate_step}
    workflow_content_hash = str(workflow_contract.get("workflow_content_sha256") or "")
    contract_fingerprint = publication_gate_contract_fingerprint(path, gate, workflow_content_hash)
    run["queue_gate_contract_fingerprint"] = contract_fingerprint
    run["queue_gate_workflow_sha"] = str(run.get("head_sha") or "")
    run["queue_gate_workflow_content_sha256"] = workflow_content_hash
    run["queue_gate_contract_source"] = str(workflow_contract.get("source_commit_sha") or "verified_workflow_bytes")
    run_id = _run_id(run)
    try:
        attempt = int(str(run.get("run_attempt") or "1"))
    except (TypeError, ValueError):
        attempt = 0
    if run_id is None or attempt <= 0:
        raise WriterQueueError("writer_publication_gate_attempt_identity_invalid")
    jobs = _fetch_attempt_jobs(
        run_id=run_id,
        attempt=attempt,
        api_url=api_url,
        repository=repository,
        token=token,
        deadline_monotonic=deadline_monotonic,
    )
    protected_names_raw = workflow_contract.get("protected_jobs")
    protected_names = tuple(
        name for name in protected_names_raw if isinstance(name, str)
    ) if isinstance(protected_names_raw, list) else ()
    protected_rows = [item for item in jobs if str(item.get("name") or "") in protected_names]
    run.update({
        "queue_gate_jobs_snapshot_complete": True,
        "queue_gate_protected_jobs_complete": (
            bool(protected_names)
            and len(protected_rows) == len(protected_names)
            and len({str(item.get("name") or "") for item in protected_rows}) == len(protected_names)
        ),
        "queue_gate_protected_job_states": [
            {
                "job": str(item.get("name") or ""),
                "status": str(item.get("status") or "unknown"),
                "conclusion": str(item.get("conclusion") or ""),
            }
            for item in sorted(protected_rows, key=lambda value: str(value.get("name") or ""))
        ],
    })
    gate_jobs = [job for job in jobs if str(job.get("name") or "") == gate["job_name"]]
    if len(gate_jobs) > 1:
        raise WriterQueueError("writer_publication_gate_job_ambiguous")
    status = str(run.get("status") or "").casefold()
    # GitHub may populate run/job started_at before a runner is assigned.
    # Those timestamps are diagnostic only; the runner and step state are the
    # evidence for whether this writer reached its publication gate.
    # `waiting` can mean that GitHub has not assigned a runner yet.  A
    # non-empty started_at is not evidence of execution: the complete,
    # attempt-scoped runner and step fields are authoritative.
    run_active = status in ACTIVE_STATUSES
    if not gate_jobs:
        if run_active and not jobs:
            run.update({"queue_gate_state": "deferred", "queue_gate_reason": "workflow_not_started"})
            return {
                "run_id": run_id, "attempt": attempt, "reason": "workflow_not_started",
                "workflow_sha": str(run.get("head_sha") or ""),
                "contract_fingerprint": contract_fingerprint,
                "observed_status": status,
                "runner_assigned": False,
                "observed_steps": 0,
            }
        if run_active:
            has_admission = _publication_admission_artifact_exists(
                run=run, api_url=api_url, repository=repository, token=token,
                deadline_monotonic=deadline_monotonic,
            )
            if has_admission:
                raise RetryableQueueSnapshotError("writer_publication_gate_job_missing_after_admission")
            predecessor_names = WRITER_PRE_GATE_JOBS.get(path, ())
            by_name = {str(item.get("name") or ""): item for item in jobs}
            if predecessor_names and set(by_name) == set(predecessor_names) and all(
                str(by_name[name].get("status") or "").casefold() == "completed"
                and str(by_name[name].get("conclusion") or "").casefold() in {"success", "skipped"}
                for name in predecessor_names
            ):
                observed_steps = 0
                for item in jobs:
                    item_steps = item.get("steps")
                    if isinstance(item_steps, list):
                        observed_steps += len(item_steps)
                run.update({
                    "queue_gate_state": "deferred",
                    "queue_gate_reason": "protected_job_handoff_not_visible",
                    "queue_gate_job_terminal": "pre_gate_complete",
                })
                return {
                    "run_id": run_id, "attempt": attempt,
                    "reason": "protected_job_handoff_not_visible",
                    "workflow_sha": str(run.get("head_sha") or ""),
                    "contract_fingerprint": contract_fingerprint,
                    "observed_status": status, "runner_assigned": False,
                    "observed_steps": observed_steps,
                }
            raise RetryableQueueSnapshotError("writer_publication_gate_job_not_visible")
        raise WriterQueueError("writer_publication_gate_job_missing")
    job = gate_jobs[0]
    job_id = _positive_int(job.get("id"))
    steps = job.get("steps")
    job_status = str(job.get("status") or "").casefold()
    runner_id = job.get("runner_id")
    if runner_id not in (None, "", 0, "0") and _positive_int(runner_id) is None:
        raise WriterQueueError("writer_publication_gate_runner_identity_invalid")
    no_runner = runner_id in (None, "", 0, "0")
    if job_id is None:
        raise WriterQueueError("writer_publication_gate_job_contract_invalid")
    run["queue_gate_job_id"] = job_id
    run.update({
        "queue_gate_job_conclusion": str(job.get("conclusion") or ""),
        "queue_gate_protected_job_states": [
            {
                "job": str(item.get("name") or ""),
                "status": str(item.get("status") or "unknown"),
                "conclusion": str(item.get("conclusion") or ""),
            }
            for item in sorted(protected_rows, key=lambda value: str(value.get("name") or ""))
        ],
        "queue_gate_protected_jobs_complete": (
            bool(protected_names)
            and len(protected_rows) == len(protected_names)
            and len({str(item.get("name") or "") for item in protected_rows}) == len(protected_names)
        ),
        "queue_gate_jobs_snapshot_complete": True,
    })
    admission = _read_publication_admission(
        run=run, gate=gate, job_id=job_id,
        api_url=api_url, repository=repository, token=token,
        deadline_monotonic=deadline_monotonic,
        trusted_contract=workflow_contract,
    )
    if admission:
        run.update({
            "queue_gate_admission": admission,
            "queue_gate_contract_fingerprint": admission["contract_fingerprint"],
            "queue_gate_state": "admitted",
            "queue_gate_started_at": str(admission["created_at"]),
            "queue_gate_evidence": "writer_publication_admission_artifact",
        })
    run.update({
        "queue_gate_observed_status": status,
        "queue_gate_job_status": job_status,
        "queue_gate_runner_assigned": not no_runner,
        "queue_gate_observed_steps": len(steps) if isinstance(steps, list) else "unknown",
    })
    if not isinstance(steps, list):
        if job_status == "completed":
            if admission:
                raise WriterQueueError("writer_publication_admission_job_terminal_conflict")
            run.update({
                "queue_gate_state": "deferred",
                "queue_gate_reason": "protected_job_terminal",
                "queue_gate_job_terminal": str(job.get("conclusion") or "unknown"),
            })
            return {"run_id": run_id, "attempt": attempt, "reason": "protected_job_terminal"}
        if admission:
            return None
        if run_active or job_status in ACTIVE_STATUSES:
            raise RetryableQueueSnapshotError("writer_publication_gate_steps_unavailable")
        raise WriterQueueError("writer_publication_gate_steps_unavailable")
    if admission and not steps:
        return None
    steps_started = any(
        _timestamp(step, "started_at") is not None
        for step in steps
        if isinstance(step, Mapping)
    )
    current_invocation = (
        str(os.environ.get("GITHUB_RUN_ID") or "") == str(run_id)
        and str(os.environ.get("GITHUB_RUN_ATTEMPT") or "1") == str(attempt)
        and str(os.environ.get("GITHUB_JOB") or "") == str(gate["job_name"])
        and str(os.environ.get("GITHUB_SHA") or "") == str(run.get("head_sha") or "")
    )
    if current_invocation and run_active and job_status == "in_progress":
        # This process is running inside the registered queue step itself.
        # GitHub's Jobs API can lag and temporarily return steps=[] for the
        # running job. The local invocation plus exact run/attempt/job/SHA is
        # execution evidence for this writer only; it does not grant publish
        # permission or remove any other blocker from the queue.
        gate_started_at = (
            str(admission["created_at"]) if admission
            else (_timestamp(job, "started_at") or datetime.now(UTC)).isoformat()
        )
        run.update({
            "queue_gate_state": "admitted",
            "queue_gate_started_at": gate_started_at,
            "queue_gate_job_id": job_id,
            "queue_gate_step_status": "in_progress_api_steps_delayed",
            "queue_gate_evidence": (
                "writer_publication_admission_artifact" if admission
                else "current_registered_gate_invocation"
            ),
        })
        return None
    if run_active and job_status in ACTIVE_STATUSES and no_runner and not steps_started:
        run.update({
            "queue_gate_state": "deferred",
            "queue_gate_reason": "writer_job_not_started",
            "queue_gate_observed_status": status,
            "queue_gate_job_status": job_status,
            "queue_gate_runner_assigned": False,
            "queue_gate_observed_steps": len(steps),
        })
        return {
            "run_id": run_id,
            "attempt": attempt,
            "reason": "writer_job_not_started",
            "workflow_sha": str(run.get("head_sha") or ""),
            "contract_fingerprint": contract_fingerprint,
            "observed_status": status,
            "job_status": job_status,
            "runner_assigned": False,
            "observed_steps": len(steps),
        }
    gate_steps = [step for step in steps if isinstance(step, Mapping) and str(step.get("name") or "") == gate["step_name"]]
    if len(gate_steps) > 1:
        raise WriterQueueError("writer_publication_gate_step_ambiguous")
    if not gate_steps:
        if admission:
            return None
        if run_active or job_status in ACTIVE_STATUSES:
            raise RetryableQueueSnapshotError("writer_publication_gate_step_not_visible")
        raise WriterQueueError("writer_publication_gate_step_missing")
    step = gate_steps[0]
    step_status = str(step.get("status") or "").casefold()
    step_conclusion = str(step.get("conclusion") or "").casefold()
    run["queue_gate_step_conclusion"] = step_conclusion
    if step_status == "completed" and step_conclusion == "skipped":
        if admission:
            raise WriterQueueError("writer_publication_admission_skipped_gate_conflict")
        if _protected_publication_started(jobs, workflow_contract):
            raise WriterQueueError("writer_publication_skipped_gate_followed_by_execution")
        run.update({
            "queue_gate_state": "deferred",
            "queue_gate_reason": "publication_gate_skipped",
            "queue_gate_step_status": "completed",
            "queue_gate_step_conclusion": "skipped",
        })
        return {"run_id": run_id, "attempt": attempt, "reason": "publication_gate_skipped"}
    if job_status == "completed":
        if admission and not steps_started:
            raise WriterQueueError("writer_publication_admission_completed_without_gate_execution")
        run.update({
            "queue_gate_state": "deferred",
            "queue_gate_reason": "protected_job_terminal",
            "queue_gate_job_terminal": str(job.get("conclusion") or "unknown"),
        })
        return {"run_id": run_id, "attempt": attempt, "reason": "protected_job_terminal"}
    gate_step_started = _timestamp(step, "started_at")
    if gate_step_started is None:
        if admission:
            return None
        gate_index = steps.index(step)
        later_steps_started = any(
            _timestamp(item, "started_at") is not None
            for item in steps[gate_index + 1:]
            if isinstance(item, Mapping)
        )
        if step_status in {"queued", "pending", ""} and not later_steps_started:
            run.update({"queue_gate_state": "deferred", "queue_gate_reason": "publication_gate_not_reached"})
            return {"run_id": run_id, "attempt": attempt, "reason": "publication_gate_not_reached"}
        if step_status in {"queued", "pending", ""}:
            raise RetryableQueueSnapshotError("writer_publication_gate_state_conflicts_with_later_step")
        raise WriterQueueError("writer_publication_gate_started_at_unavailable")
    run.update({
        "queue_gate_state": "admitted",
        "queue_gate_started_at": (
            str(admission["created_at"]) if admission else gate_step_started.isoformat()
        ),
        "queue_gate_job_id": job_id,
        "queue_gate_step_status": str(step.get("status") or "unknown"),
        "queue_gate_evidence": (
            "writer_publication_admission_artifact" if admission else "workflow_gate_step"
        ),
    })
    return None


def _fetch_runs_once(
    *, api_url: str, repository: str, token: str,
    deadline_monotonic: float | None = None,
) -> QueueRuns:
    if not repository or not token:
        raise WriterQueueError("GITHUB_REPOSITORY and GITHUB_TOKEN are required for the writer queue")
    rows_by_attempt: dict[tuple[int, str], dict[str, object]] = {}
    for status in ("queued", "in_progress", "waiting", "pending", "requested"):
        page = 1
        fetched = 0
        total_count: int | None = None
        url = (
            f"{api_url.rstrip('/')}/repos/{repository}/actions/runs"
            f"?per_page={_RUNS_PER_PAGE}&status={status}&page={page}"
        )
        requested_urls: set[str] = set()
        while page <= _MAX_RUN_PAGES_PER_STATUS:
            if url in requested_urls:
                raise WriterQueueError("GitHub Actions queue pagination link cycle")
            requested_urls.add(url)
            request = Request(
                url,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "prstk-production-writer-queue",
                },
            )
            try:
                request_timeout = 15.0
                if deadline_monotonic is not None:
                    remaining = deadline_monotonic - time.monotonic()
                    if remaining <= 0:
                        raise RetryableQueueSnapshotError("writer_queue_recovery_deadline_exhausted")
                    request_timeout = min(request_timeout, remaining)
                with urlopen(request, timeout=request_timeout) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                    response_headers = getattr(response, "headers", None)
                    header_get = getattr(response_headers, "get", None)
                    link_header = header_get("Link") if callable(header_get) else None
                    if link_header is None:
                        getheader = getattr(response, "getheader", None)
                        if callable(getheader):
                            link_header = getheader("Link")
            except HTTPError as exc:
                if exc.code == 429 or 500 <= exc.code <= 599:
                    raise RetryableQueueSnapshotError(
                        f"writer_queue_transient_http_{exc.code}"
                    ) from exc
                raise WriterQueueError(
                    f"GitHub Actions queue lookup failed: HTTPError_{exc.code}"
                ) from exc
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                raise RetryableQueueSnapshotError(
                    f"GitHub Actions queue lookup failed: {type(exc).__name__}"
                ) from exc
            values = payload.get("workflow_runs") if isinstance(payload, Mapping) else None
            count = payload.get("total_count") if isinstance(payload, Mapping) else None
            if not isinstance(values, list) or not isinstance(count, int) or count < 0:
                raise WriterQueueError("GitHub Actions queue response contract invalid")
            if total_count is None:
                total_count = count
            elif total_count != count:
                raise RetryableQueueSnapshotError(
                    "GitHub Actions queue pagination changed during read: "
                    f"status={status} page={page}"
                )
            fetched += len(values)
            for item in values:
                if not isinstance(item, dict):
                    raise WriterQueueError("GitHub Actions queue row contract invalid")
                run_id = _run_id(item)
                if run_id is None:
                    raise WriterQueueError("GitHub Actions queue row has no run ID")
                attempt = str(item.get("run_attempt") or "1")
                key = (run_id, attempt)
                previous = rows_by_attempt.get(key)
                if previous is None:
                    rows_by_attempt[key] = item
                    continue
                immutable_fields = (
                    "path", "workflow_id", "head_sha", "run_attempt",
                    "created_at", "run_started_at",
                )
                if any(previous.get(field) != item.get(field) for field in immutable_fields):
                    raise WriterQueueError("GitHub Actions queue row identity changed during read")
                previous_updated = _timestamp(previous, "updated_at")
                item_updated = _timestamp(item, "updated_at")
                if item_updated is not None and (previous_updated is None or item_updated > previous_updated):
                    rows_by_attempt[key] = item
                elif item_updated == previous_updated and previous.get("status") != item.get("status"):
                    raise RetryableQueueSnapshotError("GitHub Actions queue state ambiguous during read")
            next_url = _next_page_url(
                str(link_header) if link_header is not None else None,
                api_url=api_url,
                repository=repository,
                status=status,
                current_page=page,
            )
            if next_url is None:
                if fetched < total_count:
                    raise RetryableQueueSnapshotError(
                        "GitHub Actions queue pagination incomplete: "
                        f"status={status} page={page} fetched={fetched} total_count={total_count}"
                    )
                break
            url = next_url
            page += 1
        else:
            raise WriterQueueError("GitHub Actions queue pagination limit exceeded")
    deferred: list[dict[str, object]] = []
    for run in rows_by_attempt.values():
        if not _workflow_identity(run):
            continue
        try:
            reason = _annotate_publication_gate(
                run,
                api_url=api_url,
                repository=repository,
                token=token,
                deadline_monotonic=deadline_monotonic,
            )
        except WriterQueueError as exc:
            run_id = _run_id(run)
            try:
                diagnostic_attempt = int(str(run.get("run_attempt") or "1"))
            except (TypeError, ValueError):
                diagnostic_attempt = 0
            job_id = _positive_int(run.get("queue_gate_job_id"))
            identity = (
                f"run_id={run_id or 'unknown'};attempt={diagnostic_attempt or 'unknown'};"
                f"job_id={job_id or 'unknown'};workflow_sha={str(run.get('head_sha') or 'unknown')};"
                f"status={str(run.get('status') or 'unknown')};"
                f"job_status={str(run.get('queue_gate_job_status') or '')};"
                f"runner_assigned={str(bool(run.get('queue_gate_runner_assigned'))).lower()};"
                f"observed_steps={str(run.get('queue_gate_observed_steps') or '')};"
                f"gate_conclusion={str(run.get('queue_gate_step_conclusion') or '')};"
                f"contract_source={str(run.get('queue_gate_contract_source') or '')};"
                f"workflow_content_sha256={str(run.get('queue_gate_workflow_content_sha256') or '')};"
                f"contract_fingerprint={str(run.get('queue_gate_contract_fingerprint') or '')}"
            )
            raise type(exc)(f"{str(exc).split(':', 1)[0]}:{identity}") from exc
        if reason is not None:
            deferred.append(reason)
    return QueueRuns(rows_by_attempt.values(), deferred_candidates=deferred)


def _fetch_runs(
    *, api_url: str, repository: str, token: str,
    deadline_monotonic: float | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> QueueRuns:
    """Read a complete queue snapshot, restarting from page one on transient inconsistency."""
    if not repository or not token:
        raise WriterQueueError("GITHUB_REPOSITORY and GITHUB_TOKEN are required for the writer queue")
    sleep = sleeper or time.sleep
    started = time.monotonic()
    deadline = min(started + 90.0, deadline_monotonic) if deadline_monotonic is not None else started + 90.0
    delays = _QUEUE_SNAPSHOT_RECOVERY_DELAYS
    last_error: RetryableQueueSnapshotError | None = None
    attempts = 0
    for round_index in range(len(delays) + 1):
        attempts = round_index + 1
        try:
            rows = _fetch_runs_once(
                api_url=api_url,
                repository=repository,
                token=token,
                deadline_monotonic=deadline,
            )
            return QueueRuns(
                rows,
                recovery_rounds=round_index,
                deferred_candidates=getattr(rows, "deferred_candidates", ()),
            )
        except RetryableQueueSnapshotError as exc:
            last_error = exc
            if round_index >= len(delays):
                break
            delay = delays[round_index]
            remaining = deadline - time.monotonic()
            if remaining <= delay:
                break
            print(json.dumps({
                "writer_queue": "snapshot_recovering",
                "recovery_round": round_index + 1,
                "error_code": str(exc).split(":", 1)[0][:80],
                "remaining_seconds": max(0, int(remaining)),
            }, sort_keys=True))
            sleep(delay)
    reason = str(last_error or "writer_queue_snapshot_unavailable")
    raise WriterQueueError(
        f"{reason}; writer_queue_recovery_exhausted; recovery_rounds={attempts}"
    ) from last_error


def _fetch_run_attempt(
    run: Mapping[str, object], *, api_url: str, repository: str, token: str,
    deadline_monotonic: float | None = None,
) -> bool:
    """Return whether a previously observed writer attempt is still active."""
    run_id = _run_id(run)
    try:
        attempt = int(str(run.get("run_attempt") or "1"))
    except (TypeError, ValueError):
        attempt = 0
    if run_id is None or attempt <= 0 or not repository or not token:
        raise WriterQueueError("writer_queue_blocker_identity_invalid")
    url = (
        f"{api_url.rstrip('/')}/repos/{repository}/actions/runs/"
        f"{run_id}/attempts/{attempt}"
    )
    request = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "prstk-production-writer-queue",
    })
    timeout = 15.0
    if deadline_monotonic is not None:
        timeout = min(timeout, deadline_monotonic - time.monotonic())
    if timeout <= 0:
        raise WriterQueueError("writer_queue_blocker_verification_deadline_exhausted")
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        raise WriterQueueError(
            f"writer_queue_blocker_verification_failed:{type(exc).__name__}"
        ) from exc
    if not isinstance(payload, Mapping):
        raise WriterQueueError("writer_queue_blocker_response_invalid")
    if (
        _run_id(payload) != run_id
        or str(payload.get("run_attempt") or "") != str(attempt)
        or not _workflow_identity(payload)
    ):
        raise WriterQueueError("writer_queue_blocker_identity_mismatch")
    status = str(payload.get("status") or "").casefold()
    if status in ACTIVE_STATUSES:
        # The run can remain in_progress after its protected writer job ends
        # while unrelated diagnostics settle. Release from the exact attempt's
        # complete jobs response, never from the top-level run timestamp.
        path = str(payload.get("path") or run.get("path") or "")
        gate = WRITER_QUEUE_GATES.get(path)
        if gate is None or _positive_int(payload.get("workflow_id")) != gate["workflow_id"]:
            raise WriterQueueError("writer_queue_blocker_workflow_contract_unknown")
        contract = _verified_workflow_contract(
            payload, api_url=api_url, repository=repository, token=token,
            deadline_monotonic=deadline_monotonic,
        )
        protected_names_raw = contract.get("protected_jobs")
        protected_names = tuple(
            name for name in protected_names_raw if isinstance(name, str)
        ) if isinstance(protected_names_raw, list) else ()
        if not protected_names:
            raise WriterQueueError("writer_queue_blocker_protected_job_contract_missing")
        gate = {
            **gate,
            "job_name": str(contract.get("gate_job") or ""),
            "step_name": str(contract.get("gate_step") or ""),
            "protected_jobs": protected_names,
        }
        jobs = _fetch_attempt_jobs(
            run_id=run_id, attempt=attempt, api_url=api_url,
            repository=repository, token=token,
            deadline_monotonic=deadline_monotonic,
        )
        protected = [job for job in jobs if str(job.get("name") or "") in protected_names]
        by_name = {str(job.get("name") or ""): job for job in protected}
        if len(by_name) != len(protected) or set(by_name) != set(protected_names):
            return True
        if any(str(job.get("status") or "").casefold() != "completed" for job in protected):
            return True
        admission = run.get("queue_gate_admission")
        had_admission = isinstance(admission, Mapping) or (
            str(run.get("queue_gate_evidence") or "") == "writer_publication_admission_artifact"
        )
        gate_jobs = [job for job in protected if str(job.get("name") or "") == gate["job_name"]]
        if len(gate_jobs) != 1:
            if had_admission:
                raise WriterQueueError("writer_queue_blocker_gate_job_identity_conflict")
            raise RetryableQueueSnapshotError("writer_queue_blocker_gate_job_identity_unavailable")
        gate_steps = gate_jobs[0].get("steps")
        if not isinstance(gate_steps, list):
            if had_admission:
                raise WriterQueueError("writer_queue_blocker_terminal_steps_unavailable")
            raise RetryableQueueSnapshotError("writer_queue_blocker_terminal_steps_unavailable")
        matches = [
            step for step in gate_steps
            if isinstance(step, Mapping) and str(step.get("name") or "") == gate["step_name"]
        ]
        if len(matches) != 1:
            if had_admission:
                raise WriterQueueError("writer_queue_blocker_gate_step_identity_conflict")
            raise RetryableQueueSnapshotError("writer_queue_blocker_gate_step_identity_unavailable")
        gate_step = matches[0]
        if (
            str(gate_step.get("status") or "").casefold() == "completed"
            and str(gate_step.get("conclusion") or "").casefold() == "skipped"
        ):
            if had_admission:
                raise WriterQueueError("writer_publication_admission_skipped_gate_conflict")
            if _protected_publication_started(protected, contract):
                raise WriterQueueError("writer_publication_skipped_gate_followed_by_execution")
        if isinstance(run, dict):
            gate_step_rows: list[Mapping[str, object]] = []
            for gate_job in gate_jobs:
                gate_job_steps = gate_job.get("steps")
                if isinstance(gate_job_steps, list):
                    gate_step_rows.extend(
                        step for step in gate_job_steps
                        if isinstance(step, Mapping) and str(step.get("name") or "") == gate["step_name"]
                    )
            run.update({
                "queue_gate_release_reason": "all_protected_jobs_terminal_after_complete_attempt_read",
                "queue_gate_jobs_snapshot_complete": True,
                "queue_gate_protected_jobs_complete": True,
                "queue_gate_protected_job_states": [
                    {
                        "job": str(job.get("name") or ""),
                        "status": str(job.get("status") or "unknown"),
                        "conclusion": str(job.get("conclusion") or ""),
                    }
                    for job in sorted(protected, key=lambda value: str(value.get("name") or ""))
                ],
                "queue_gate_job_conclusion": str(gate_jobs[0].get("conclusion") or "") if len(gate_jobs) == 1 else "",
                "queue_gate_step_conclusion": str(gate_step_rows[0].get("conclusion") or "") if len(gate_step_rows) == 1 else "",
            })
        return False
    if status != "completed":
        raise WriterQueueError("writer_queue_blocker_terminal_state_unknown")
    return False


def _scheduled_queue_budget(
    slot_context: Mapping[str, object],
    *,
    requested_seconds: int,
    now: datetime | None = None,
) -> tuple[int, str]:
    """Keep scheduled queue waiting inside the original slot's delivery reserve."""
    slot = str(slot_context.get("scheduled_slot") or slot_context.get("effective_slot") or "")
    if str(slot_context.get("delivery_intent") or "") != "notify_candidate":
        return max(0, requested_seconds), ""
    raw_anchor = str(slot_context.get("scheduled_for_at") or "").strip()
    if slot not in {"morning", "pre_open", "post_close", "us_premarket"}:
        raise WriterQueueError("scheduled_queue_slot_invalid")
    if not raw_anchor:
        # Manual workflow_dispatch contexts historically omitted the anchor
        # while still requesting notification, which blocked refresh+TG.
        # Derive only the canonical fixed anchor for that slot/date; all
        # downstream data/delivery validation remains fail-closed.
        trigger = str(slot_context.get("trigger_kind") or "").strip().casefold()
        slot_date = str(slot_context.get("slot_date") or "").strip()
        if trigger not in {"workflow_dispatch", "manual"} or not slot_date:
            raise WriterQueueError("scheduled_queue_anchor_missing")
        try:
            from src.schedule_contract import fixed_clock_anchor, fixed_scheduled_for

            try:
                raw_anchor = fixed_scheduled_for(slot, slot_date).isoformat()
            except ValueError:
                if str(slot_context.get("resolution_reason") or "") != "manual_explicit_anchor_slot":
                    raise
                # Non-session date named by an explicit manual resend:
                # fixed clock anchor is the report identity.
                raw_anchor = fixed_clock_anchor(slot, slot_date).isoformat()
        except (ImportError, OSError, ValueError):
            raise WriterQueueError("scheduled_queue_anchor_missing") from None
    try:
        anchor = datetime.fromisoformat(raw_anchor.replace("Z", "+00:00"))
    except ValueError:
        raise WriterQueueError("scheduled_queue_anchor_invalid") from None
    if anchor.tzinfo is None or anchor.utcoffset() is None:
        raise WriterQueueError("scheduled_queue_anchor_invalid")
    current = (now or datetime.now(UTC)).astimezone(UTC)
    trigger = str(slot_context.get("trigger_kind") or "").strip().casefold()
    manual_explicit = (
        trigger in {"workflow_dispatch", "manual"}
        and str(slot_context.get("resolution_reason") or "") == "manual_explicit_anchor_slot"
    )
    if slot == "us_premarket":
        try:
            from src.schedule_contract import NEW_YORK, us_session_bounds
            open_at, _close_at = us_session_bounds(anchor.astimezone(NEW_YORK).date())
            deadline = open_at.astimezone(UTC)
        except (ImportError, OSError, ValueError) as exc:
            if not manual_explicit:
                raise WriterQueueError("scheduled_queue_market_deadline_unavailable") from exc
            # An explicit manual resend can name a non-session date (e.g.
            # Saturday us_premarket verification): there is no exchange
            # open to reserve against, so grant the requested queue budget
            # plus the usual prepare/delivery reserve from now, matching
            # the expired-reserve override below.  Automatic occurrences
            # stay fail-closed above.
            deadline = current + timedelta(seconds=max(0, requested_seconds) + 13 * 60)
    else:
        deadline = anchor.astimezone(UTC) + timedelta(minutes=30)
    # Preserve up to eight minutes for bounded preparation plus the final
    # five-minute publish/public-gate/delivery window.
    available = int((deadline - current).total_seconds()) - 13 * 60
    budget = max(0, min(max(0, requested_seconds), available))
    if budget < max(0, requested_seconds) and manual_explicit:
        # An operator explicitly dispatching an anchor slot with
        # force+notify is resending a missed report (e.g. pre_open after
        # 09:02 Taipei).  The canonical anchor stays as report identity,
        # but the automatic occurrence's delivery reserve must not block
        # the resend: scheduled_expiry likewise only expires automatic
        # occurrences.  Anchor/slot identity above and all downstream
        # data/delivery gates remain fail-closed.
        budget = max(0, requested_seconds)
        deadline = current + timedelta(seconds=budget + 13 * 60)
    return budget, deadline.isoformat()


def _fetch_main_revision(
    *, api_url: str, repository: str, token: str, deadline_monotonic: float | None = None,
) -> str:
    """Return the current production ``main`` SHA from GitHub."""
    if not repository or not token:
        raise WriterQueueError("GITHUB_REPOSITORY and GITHUB_TOKEN are required for the revision fence")
    url = f"{api_url.rstrip('/')}/repos/{repository}/commits/main"
    request = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "prstk-production-revision-fence",
        },
    )
    timeout = 15.0
    if deadline_monotonic is not None:
        remaining = deadline_monotonic - time.monotonic()
        if remaining <= 0:
            raise WriterQueueError("writer_queue_revision_deadline_exhausted")
        timeout = min(timeout, remaining)
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        raise WriterQueueError(f"GitHub production revision lookup failed: {type(exc).__name__}") from exc
    revision = str(payload.get("sha") or "").strip().lower() if isinstance(payload, Mapping) else ""
    if not revision:
        raise WriterQueueError("GitHub production revision lookup returned no SHA")
    return revision


def evaluate_production_revision(*, run_sha: str | None, main_sha: str | None) -> dict[str, object]:
    """Fail closed when a workflow is no longer running current production code."""
    run_revision = str(run_sha or "").strip().lower()
    main_revision = str(main_sha or "").strip().lower()
    if not run_revision or not main_revision:
        return {"allowed": False, "reason": "production_revision_unavailable"}
    if run_revision != main_revision:
        return {"allowed": False, "reason": "stale_workflow_revision"}
    return {"allowed": True, "reason": "current_production_revision"}


def _run_ids(runs: Iterable[Mapping[str, object]]) -> tuple[int, ...]:
    ids: list[int] = []
    for run in runs:
        run_id = _run_id(run)
        if run_id is not None:
            ids.append(run_id)
    return tuple(ids)


def _blocker_details(runs: Iterable[Mapping[str, object]]) -> tuple[dict[str, object], ...]:
    """Keep bounded, non-secret identity for each actual queue blocker."""
    details = []
    for row in runs:
        run_id = _run_id(row)
        if run_id is None:
            continue
        details.append({
            "run_id": run_id,
            "attempt": str(row.get("run_attempt") or "1"),
            "job_id": _positive_int(row.get("queue_gate_job_id")),
            "workflow_id": _positive_int(row.get("workflow_id")),
            "workflow_path": str(row.get("path") or ""),
            "workflow_sha": str(row.get("queue_gate_workflow_sha") or row.get("head_sha") or ""),
            "contract_fingerprint": str(row.get("queue_gate_contract_fingerprint") or ""),
            "workflow_contract_source": str(row.get("queue_gate_contract_source") or "unknown"),
            "workflow_content_sha256": str(row.get("queue_gate_workflow_content_sha256") or ""),
            "jobs_snapshot_complete": bool(row.get("queue_gate_jobs_snapshot_complete")),
            "protected_jobs_complete": bool(row.get("queue_gate_protected_jobs_complete")),
            "protected_job_states": row.get("queue_gate_protected_job_states", []),
            "observed_status": str(row.get("status") or "unknown"),
            "job_status": str(row.get("queue_gate_job_status") or "unknown"),
            "job_conclusion": str(row.get("queue_gate_job_conclusion") or ""),
            "runner_assigned": bool(row.get("queue_gate_runner_assigned")),
            "observed_steps": row.get("queue_gate_observed_steps", "unknown"),
            "gate_state": str(row.get("queue_gate_state") or "unknown"),
            "gate_reason": str(row.get("queue_gate_reason") or ""),
            "gate_conclusion": str(row.get("queue_gate_step_conclusion") or ""),
            "release_reason": str(row.get("queue_gate_release_reason") or ""),
            "publication_gate_started_at": str(row.get("queue_gate_started_at") or ""),
        })
    return tuple(details)


def _queue_revision(
    *,
    run_sha: str | None,
    api_url: str,
    repository: str,
    token: str,
    revision_fetcher: Callable[..., str] | None,
    waited_seconds: int,
    checks: int,
    blockers: tuple[int, ...] = (),
    deadline_monotonic: float | None = None,
) -> QueueResult | None:
    """Return a terminal superseded result when main moved during the wait.

    A workflow that no longer runs the current production revision must never
    publish.  It is nevertheless a normal, successful no-op: treating this
    expected race as a failed job produces misleading GitHub failure alerts.
    Infrastructure failures remain exceptions and therefore keep the
    fail-closed behavior.
    """
    if not run_sha or revision_fetcher is None:
        return None
    main_sha = revision_fetcher(
        api_url=api_url, repository=repository, token=token, deadline_monotonic=deadline_monotonic,
    )
    verdict = evaluate_production_revision(run_sha=run_sha, main_sha=main_sha)
    if verdict["allowed"]:
        return None
    reason = str(verdict["reason"])
    if reason != "stale_workflow_revision":
        raise WriterQueueError(reason)
    result = QueueResult(
        waited_seconds,
        checks,
        blockers,
        status="superseded",
        reason=reason,
        run_sha=str(run_sha),
        main_sha=str(main_sha),
    )
    print(json.dumps({
        "writer_queue": result.status,
        "reason": result.reason,
        "should_continue": False,
        "waited_seconds": result.waited_seconds,
        "checks": result.checks,
        "blockers": list(result.blockers),
        "run_sha": result.run_sha,
        "main_sha": result.main_sha,
    }))
    return result


def wait_for_slot(
    *,
    current_run_id: int,
    current_created_at: datetime | None = None,
    current_attempt_started_at: datetime | None = None,
    api_url: str | None = None,
    repository: str | None = None,
    token: str | None = None,
    timeout_seconds: int = 3300,
    poll_seconds: int = 20,
    settle_seconds: int = 10,
    fetcher=_fetch_runs,
    sleeper=time.sleep,
    run_sha: str | None = None,
    revision_fetcher: Callable[..., str] | None = None,
    ignored_run_ids: Iterable[int] = (),
    blocker_verifier: Callable[..., bool] | None = None,
    stable_empty_snapshots: int = 2,
    current_attempt: int | None = None,
    require_current_attempt: bool = False,
    deadline_monotonic: float | None = None,
) -> QueueResult:
    """Wait for two complete queue snapshots and verify disappeared blockers."""
    resolved_api_url: str = api_url or os.getenv("GITHUB_API_URL") or "https://api.github.com"
    resolved_repository: str = repository or os.getenv("GITHUB_REPOSITORY") or ""
    resolved_token: str = token or os.getenv("GITHUB_TOKEN") or ""
    started = time.monotonic()
    queue_deadline = started + timeout_seconds
    if deadline_monotonic is not None:
        queue_deadline = min(queue_deadline, deadline_monotonic)
    checks = 0
    complete_snapshots = 0
    recovery_rounds = 0
    stable_empty = 0
    known_blockers: dict[tuple[int, str], dict[str, object]] = {}
    deferred_candidates: dict[tuple[int, str], dict[str, object]] = {}
    last_transient_502: WriterQueueError | None = None
    run_sha = str(run_sha or "").strip().lower()
    if revision_fetcher is not None:
        early_revision = _queue_revision(
            run_sha=run_sha,
            api_url=resolved_api_url,
            repository=resolved_repository,
            token=resolved_token,
            revision_fetcher=revision_fetcher,
            waited_seconds=0,
            checks=0,
            deadline_monotonic=queue_deadline,
        )
        if early_revision is not None:
            return early_revision
    if settle_seconds > 0:
        sleeper(min(settle_seconds, max(0.0, queue_deadline - time.monotonic())))
    while True:
        elapsed = int(max(0, time.monotonic() - started))
        remaining = queue_deadline - time.monotonic()
        if remaining <= 0:
            if last_transient_502 is not None:
                raise last_transient_502
            ids = tuple(sorted({key[0] for key in known_blockers}))
            raise WriterQueueTimeout(
                ids, elapsed, complete_snapshots,
                recovery_rounds=recovery_rounds,
                blocker_details=_blocker_details(known_blockers.values()),
                deferred_candidates=(
                    {"run_id": run_id, "attempt": attempt, **details}
                    for (run_id, attempt), details in deferred_candidates.items()
                ),
            )
        checks += 1
        try:
            rows = fetcher(
                api_url=resolved_api_url,
                repository=resolved_repository,
                token=resolved_token,
                deadline_monotonic=queue_deadline,
            )
        except WriterQueueError as exc:
            reason = str(exc)
            if not (
                reason.startswith("writer_queue_transient_http_502")
                and "writer_queue_recovery_exhausted" in reason
            ):
                raise
            # Never admit using a partial snapshot.  A recovered 502 must be
            # followed by two new complete empty snapshots, inside the
            # existing scheduled queue budget and its delivery reserve.
            stable_empty = 0
            last_transient_502 = exc
            recovery_match = re.search(r"(?:^|;)\s*recovery_rounds=(\d+)", reason)
            recovery_rounds += int(recovery_match.group(1)) if recovery_match else 1
            retry_remaining = queue_deadline - time.monotonic()
            if retry_remaining <= 0:
                raise
            sleeper(min(5.0, retry_remaining))
            continue
        last_transient_502 = None
        recovery_rounds += int(getattr(rows, "recovery_rounds", 0) or 0)
        complete_snapshots += 1
        for candidate in getattr(rows, "deferred_candidates", ()):
            run_id = _positive_int(candidate.get("run_id"))
            attempt = str(candidate.get("attempt") or "1")
            if run_id is not None:
                deferred_candidates[(run_id, attempt)] = {
                    **dict(candidate),
                    "run_id": run_id,
                    "attempt": attempt,
                    "reason": str(candidate.get("reason") or "publication_gate_not_reached"),
                }
        current_rows = [
            row for row in rows
            if _run_id(row) == current_run_id
            and (current_attempt is None or str(row.get("run_attempt") or "1") == str(current_attempt))
        ]
        if require_current_attempt:
            if len(current_rows) != 1:
                raise WriterQueueError("current_run_attempt_missing_or_ambiguous_in_queue_snapshot")
            if str(current_rows[0].get("queue_gate_state") or "") != "admitted":
                raise WriterQueueError("current_publication_gate_not_verified")
            if (
                _timestamp(current_rows[0], "queue_gate_started_at") is None
                or _positive_int(current_rows[0].get("queue_gate_job_id")) is None
            ):
                raise WriterQueueError("current_publication_gate_identity_incomplete")
        blockers = blocking_runs(
            rows,
            current_run_id=current_run_id,
            current_created_at=current_created_at,
            current_attempt_started_at=current_attempt_started_at,
            ignored_run_ids=ignored_run_ids,
        )
        present_keys = {
            (_run_id(row) or 0, str(row.get("run_attempt") or "1"))
            for row in blockers
        }
        for key, previous in list(known_blockers.items()):
            if key in present_keys:
                continue
            if blocker_verifier is not None:
                still_active = blocker_verifier(
                    previous,
                    api_url=resolved_api_url,
                    repository=resolved_repository,
                    token=resolved_token,
                    deadline_monotonic=queue_deadline,
                )
            elif fetcher is _fetch_runs:
                still_active = _fetch_run_attempt(
                    previous,
                    api_url=resolved_api_url,
                    repository=resolved_repository,
                    token=resolved_token,
                    deadline_monotonic=queue_deadline,
                )
            else:
                # An injected fetcher is a deterministic test seam; production
                # always uses the authoritative attempt endpoint above.
                still_active = False
            if still_active:
                blockers.append(previous)
                present_keys.add(key)
            else:
                known_blockers.pop(key, None)
        for row in blockers:
            run_id = _run_id(row)
            key = (run_id or 0, str(row.get("run_attempt") or "1"))
            if run_id:
                known_blockers[key] = dict(row)
        blockers.sort(key=lambda row: (
            _timestamp(row, "queue_gate_started_at") or datetime.max.replace(tzinfo=UTC),
            _positive_int(row.get("queue_gate_job_id")) or 0,
            _run_id(row) or 0,
        ))
        elapsed = int(max(0, time.monotonic() - started))
        revision = _queue_revision(
            run_sha=run_sha,
            api_url=resolved_api_url,
            repository=resolved_repository,
            token=resolved_token,
            revision_fetcher=revision_fetcher,
            waited_seconds=elapsed,
            checks=checks,
            blockers=_run_ids(blockers),
            deadline_monotonic=queue_deadline,
        )
        if revision is not None:
            return revision
        # The snapshot, blocker verification, or revision lookup can finish
        # at the deadline.  Never grant admission based on a result that
        # arrived after the reserved preparation/delivery window began.
        elapsed_seconds = max(0.0, time.monotonic() - started)
        elapsed = int(elapsed_seconds)
        if started + elapsed_seconds >= queue_deadline:
            raise WriterQueueTimeout(
                _run_ids(blockers), elapsed, complete_snapshots,
                recovery_rounds=recovery_rounds,
                blocker_details=_blocker_details(blockers),
                deferred_candidates=(
                    {"run_id": run_id, "attempt": attempt, **details}
                    for (run_id, attempt), details in deferred_candidates.items()
                ),
            )
        if not blockers:
            stable_empty += 1
            if stable_empty >= max(2, stable_empty_snapshots):
                print(json.dumps({
                    "writer_queue": "acquired",
                    "waited_seconds": elapsed,
                    "checks": checks,
                    "complete_snapshots": complete_snapshots,
                    "recovery_rounds": recovery_rounds,
                    "verified_blockers": sorted({key[0] for key in known_blockers}),
                    "deferred_candidates": [
                        details
                        for _key, details in sorted(deferred_candidates.items())
                    ],
                    "queue_budget_seconds": timeout_seconds,
                    "remaining_seconds": max(0, int(queue_deadline - time.monotonic())),
                }, sort_keys=True))
                return QueueResult(
                    elapsed,
                    checks,
                    (),
                    status="acquired",
                    reason="queue_acquired",
                    run_sha=run_sha,
                    recovery_rounds=recovery_rounds,
                    complete_snapshots=complete_snapshots,
                    verified_blockers=tuple(sorted({key[0] for key in known_blockers})),
                    deferred_candidates=tuple(sorted({key[0] for key in deferred_candidates})),
                    admission_at=datetime.now(UTC).isoformat(),
                    deferred_candidate_reasons=tuple(sorted({
                        str(details.get("reason") or "unknown")
                        for details in deferred_candidates.values()
                    })),
                    deferred_candidate_details=tuple(
                        details
                        for _key, details in sorted(deferred_candidates.items())
                    ),
                    queue_budget_seconds=timeout_seconds,
                    remaining_seconds=max(0, int(queue_deadline - time.monotonic())),
                )
            sleeper(min(2, max(0.0, queue_deadline - time.monotonic())))
            continue
        stable_empty = 0
        remaining = queue_deadline - time.monotonic()
        if remaining <= 0:
            ids = _run_ids(blockers)
            raise WriterQueueTimeout(
                ids, elapsed, complete_snapshots,
                recovery_rounds=recovery_rounds,
                blocker_details=_blocker_details(blockers),
                deferred_candidates=(
                    {"run_id": run_id, "attempt": attempt, **details}
                    for (run_id, attempt), details in deferred_candidates.items()
                ),
            )
        ids = _run_ids(blockers)
        print(json.dumps({
            "writer_queue": "waiting",
            "blockers": ids,
            "waited_seconds": elapsed,
            "complete_snapshots": complete_snapshots,
            "recovery_rounds": recovery_rounds,
            "deferred_candidate_run_ids": sorted({key[0] for key in deferred_candidates}),
        }, sort_keys=True))
        sleeper(min(max(1, poll_seconds), remaining))


def main() -> int:
    parser = argparse.ArgumentParser(description="Wait for the production data-writer queue")
    parser.add_argument("--run-id", type=int, default=int(os.getenv("GITHUB_RUN_ID", "0") or 0))
    parser.add_argument(
        "--create-admission", action="store_true",
        help="write the exact attempt/job/workflow admission artifact before queueing",
    )
    parser.add_argument("--timeout-seconds", type=int, default=3300)
    parser.add_argument("--poll-seconds", type=int, default=20)
    parser.add_argument("--settle-seconds", type=int, default=10)
    args = parser.parse_args()
    if args.create_admission:
        try:
            record = create_publication_admission()
        except WriterQueueError as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps({
            "schema_version": record["schema_version"],
            "run_id": record["run_id"], "attempt": record["attempt"],
            "job_id": record["job_id"],
            "contract_fingerprint": record["contract_fingerprint"],
        }, sort_keys=True))
        return 0
    if args.run_id <= 0:
        raise SystemExit("GITHUB_RUN_ID is required")
    created_raw = os.getenv("GITHUB_RUN_ATTEMPT_CREATED_AT")
    created = _timestamp({"created_at": created_raw}, "created_at") if created_raw else None
    attempt_started_raw = os.getenv("GITHUB_RUN_ATTEMPT_STARTED_AT", "")
    attempt_started = _timestamp({"run_started_at": attempt_started_raw}, "run_started_at") if attempt_started_raw else None
    run_sha = os.getenv("GITHUB_SHA", "").strip().lower()

    def write_outputs(values: Mapping[str, object]) -> None:
        destination = os.getenv("GITHUB_OUTPUT", "").strip()
        if not destination:
            return
        workflow_ref = os.getenv("GITHUB_WORKFLOW_REF", "")
        workflow_match = re.search(r"(\.github/workflows/[^@]+\.ya?ml)@", workflow_ref)
        workflow_path = workflow_match.group(1) if workflow_match else ""
        workflow_gate = WRITER_QUEUE_GATES.get(workflow_path, {})
        workflow_content_hash = _workflow_content_hash(workflow_path) if workflow_gate else ""
        outputs: dict[str, object] = {
            "queue_diagnostic_schema_version": "writer-queue-v3",
            "queue_entry_at": queue_entry_at,
            "queue_current_attempt": os.getenv("GITHUB_RUN_ATTEMPT", "1"),
            "queue_workflow_path": workflow_path,
            "queue_workflow_sha": run_sha,
            "queue_gate_contract_fingerprint": (
                publication_gate_contract_fingerprint(workflow_path, workflow_gate, workflow_content_hash)
                if workflow_gate else ""
            ),
            "queue_workflow_contract_source": run_sha if workflow_gate else "",
            "queue_workflow_content_sha256": workflow_content_hash,
            "queue_snapshot_complete": "false",
            "queue_gate_conclusion": "",
            "queue_gate_job_conclusion": "",
            "queue_gate_protected_job_states": "[]",
            "queue_gate_jobs_snapshot_complete": "false",
            "queue_gate_protected_jobs_complete": "false",
            "queue_gate_release_reason": "",
        }
        outputs.update(values)
        with open(destination, "a", encoding="utf-8") as handle:
            for key, value in outputs.items():
                handle.write(f"{key}={value}\n")

    def handoff_superseded_run(result: QueueResult, *, eligible: bool) -> bool:
        """Attempt one bounded successor only for an in-window US premarket obligation."""
        if not eligible or result.status != "superseded":
            return False
        if (
            str(slot_context.get("scheduled_slot") or slot_context.get("effective_slot") or "") != "us_premarket"
            or str(slot_context.get("delivery_intent") or "") != "notify_candidate"
        ):
            return False
        from src.scheduled_handoff import HandoffError, build_handoff_payload, dispatch_and_wait, handoff_deadline

        try:
            payload = build_handoff_payload(
                slot_context,
                parent_run_id=args.run_id,
                parent_sha=run_sha,
                target_sha=result.main_sha,
            )
            client_payload = payload["client_payload"]
            assert isinstance(client_payload, Mapping)
            handoff_state = dispatch_and_wait(
                payload,
                repository=os.getenv("GITHUB_REPOSITORY", ""),
                token=os.getenv("GITHUB_TOKEN", ""),
                api_url=os.getenv("GITHUB_API_URL", "https://api.github.com"),
                deadline=handoff_deadline(slot_context),
            )
            handoff_status = str(handoff_state.get("status") or "unconfirmed")
            write_outputs({
                "queue_status": "handoff_completed" if handoff_status == "delivered" else "handoff_failed",
                "should_continue": "false",
                "reason": str(handoff_state.get("reason") or "handoff_unconfirmed"),
                "waited_seconds": result.waited_seconds,
                "blocker_run_ids": ",".join(str(item) for item in result.blockers),
                "run_sha": result.run_sha,
                "main_sha": result.main_sha,
                "handoff_status": handoff_status,
                "handoff_run_id": handoff_state.get("child_run_id", ""),
                "handoff_id": handoff_state.get("handoff_id", client_payload.get("handoff_id", "")),
                "handoff_request_outcome": handoff_state.get("request_outcome", "unknown"),
            })
            print(json.dumps({"writer_queue": "handoff", **handoff_state}, sort_keys=True))
        except HandoffError as exc:
            write_outputs({
                "queue_status": "handoff_failed",
                "should_continue": "false",
                "reason": str(exc),
                "waited_seconds": result.waited_seconds,
                "blocker_run_ids": ",".join(str(item) for item in result.blockers),
                "run_sha": result.run_sha,
                "main_sha": result.main_sha,
                "handoff_status": "failed",
                "handoff_run_id": "",
                "handoff_id": "",
                "handoff_request_outcome": "rejected_or_unknown",
            })
            print(f"::error::scheduled_handoff_failed:{exc}")
        return True

    queue_started = time.monotonic()
    queue_entry_at = datetime.now(UTC).isoformat()
    queue_timeout_seconds = max(0, args.timeout_seconds)
    queue_deadline_at = ""
    try:
        context_raw = os.getenv("SLOT_CONTEXT", "{}")
        try:
            slot_context = json.loads(context_raw)
        except ValueError:
            slot_context = {}
        if not isinstance(slot_context, Mapping):
            slot_context = {}
        ignored_parent: tuple[int, ...] = ()
        raw_parent = os.getenv("HANDOFF_PARENT_RUN_ID", "").strip()
        is_handoff = bool(raw_parent)
        if is_handoff:
            if os.getenv("HANDOFF_PARENT_VERIFIED", "").strip().casefold() != "true":
                raise WriterQueueError("handoff_parent_not_verified")
            try:
                ignored_parent = (int(raw_parent),)
            except ValueError as exc:
                raise WriterQueueError("handoff_parent_id_invalid") from exc
        queue_timeout_seconds, queue_deadline_at = _scheduled_queue_budget(
            slot_context,
            requested_seconds=max(0, args.timeout_seconds),
        )
        if queue_timeout_seconds <= 0 and str(slot_context.get("delivery_intent") or "") == "notify_candidate":
            raise WriterQueueError("scheduled_queue_delivery_reserve_exhausted")
        result = wait_for_slot(
            current_run_id=args.run_id,
            current_attempt=_positive_int(os.getenv("GITHUB_RUN_ATTEMPT", "1")),
            current_created_at=created,
            current_attempt_started_at=attempt_started,
            timeout_seconds=queue_timeout_seconds,
            deadline_monotonic=queue_started + queue_timeout_seconds,
            poll_seconds=max(1, args.poll_seconds),
            settle_seconds=max(0, args.settle_seconds),
            run_sha=run_sha,
            revision_fetcher=_fetch_main_revision,
            ignored_run_ids=ignored_parent,
            require_current_attempt=True,
        )
        if result is not None and result.status == "superseded":
            if handoff_superseded_run(result, eligible=not is_handoff):
                return 0
            write_outputs({
                "queue_status": result.status,
                "should_continue": "false",
                "reason": result.reason,
                "waited_seconds": result.waited_seconds,
                "blocker_run_ids": ",".join(str(item) for item in result.blockers),
                "run_sha": result.run_sha,
                "main_sha": result.main_sha,
                "handoff_status": "not_attempted",
            })
            print("::notice::stale_workflow_superseded; Telegram and data publication skipped")
            return 0
        waited_seconds = result.waited_seconds if result is not None else 0
        main_revision = (result.main_sha if result is not None else "") or _fetch_main_revision(
            api_url=os.getenv("GITHUB_API_URL", "https://api.github.com"),
            repository=os.getenv("GITHUB_REPOSITORY", ""),
            token=os.getenv("GITHUB_TOKEN", ""),
            deadline_monotonic=queue_started + queue_timeout_seconds,
        )
        if time.monotonic() >= queue_started + queue_timeout_seconds:
            raise WriterQueueError("writer_queue_revision_deadline_exhausted")
        revision = evaluate_production_revision(
            run_sha=run_sha,
            main_sha=main_revision,
        )
        if not revision["allowed"]:
            reason = str(revision["reason"])
            if reason == "stale_workflow_revision":
                late_result = QueueResult(
                    waited_seconds, result.checks if result is not None else 0, (),
                    status="superseded", reason=reason, run_sha=run_sha, main_sha=main_revision,
                )
                if handoff_superseded_run(late_result, eligible=not is_handoff):
                    return 0
                write_outputs({
                    "queue_status": "superseded",
                    "should_continue": "false",
                    "reason": reason,
                    "waited_seconds": waited_seconds,
                    "blocker_run_ids": "",
                    "run_sha": run_sha,
                    "main_sha": main_revision,
                })
                print("::notice::stale_workflow_superseded; Telegram and data publication skipped")
                return 0
            raise WriterQueueError(reason)
        write_outputs({
            "queue_status": "acquired",
            "should_continue": "true",
            "reason": "current_production_revision",
            "waited_seconds": waited_seconds,
            "queue_budget_seconds": queue_timeout_seconds,
            "queue_deadline_at": queue_deadline_at,
            "remaining_seconds": result.remaining_seconds if result is not None else queue_timeout_seconds,
            "complete_snapshots": result.complete_snapshots if result is not None else 0,
            "queue_snapshot_complete": "true" if result is not None and result.complete_snapshots >= 2 else "false",
            "recovery_rounds": result.recovery_rounds if result is not None else 0,
            "admission_at": result.admission_at if result is not None else datetime.now(UTC).isoformat(),
            "blocker_details": "[]",
            "deferred_candidate_run_ids": ",".join(str(item) for item in (result.deferred_candidates if result is not None else ())),
            "deferred_candidate_reasons": ",".join(result.deferred_candidate_reasons if result is not None else ()),
            "deferred_candidate_details": json.dumps(result.deferred_candidate_details if result is not None else (), sort_keys=True),
            "blocker_run_ids": "",
            "run_sha": run_sha,
            "main_sha": main_revision,
        })
        print(json.dumps({"production_revision": revision["reason"]}))
    except WriterQueueError as exc:
        recovery_match = re.search(r"recovery_rounds=(\d+)", str(exc))
        timeout_error = exc if isinstance(exc, WriterQueueTimeout) else None
        timeout_match = timeout_error is not None
        blockers = timeout_error.blockers if timeout_error is not None else ()
        waited_seconds = (
            timeout_error.waited_seconds
            if timeout_error is not None
            else max(0, int(time.monotonic() - queue_started))
        )
        deferred_details = timeout_error.deferred_candidates if timeout_error is not None else ()
        error_candidate = re.search(r"run_id=(\d+);attempt=(\d+);job_id=(\d+)", str(exc))
        error_text = str(exc)
        error_code = "writer_queue_timeout" if timeout_match else error_text.split(";", 1)[0].split(":", 1)[0][:100]
        def candidate_field(field: str) -> str:
            match = re.search(rf"(?:^|;){field}=([^;]+)", error_text)
            return match.group(1) if match else ""

        write_outputs({
            "queue_status": "failed",
            "business_status": "degraded" if queue_error_is_degraded(exc) else "blocked",
            "should_continue": "false",
            "reason": error_text.replace("\n", " "),
            "queue_error_code": error_code,
            "recovery_rounds": timeout_error.recovery_rounds if timeout_error is not None else (recovery_match.group(1) if recovery_match else ""),
            "complete_snapshots": timeout_error.complete_snapshots if timeout_error is not None else "",
            "queue_snapshot_complete": "true" if timeout_error is not None and timeout_error.complete_snapshots > 0 else "false",
            "queue_budget_seconds": queue_timeout_seconds,
            "queue_deadline_at": queue_deadline_at,
            "remaining_seconds": max(0, queue_timeout_seconds - waited_seconds),
            "waited_seconds": waited_seconds,
            "blocker_run_ids": ",".join(str(item) for item in blockers),
            "queue_error_candidate_run_id": error_candidate.group(1) if error_candidate else "",
            "queue_error_candidate_attempt": error_candidate.group(2) if error_candidate else "",
            "queue_error_candidate_job_id": error_candidate.group(3) if error_candidate else "",
            "queue_error_candidate_status": candidate_field("status"),
            "queue_error_candidate_job_status": candidate_field("job_status"),
            "queue_error_candidate_runner_assigned": candidate_field("runner_assigned"),
            "queue_error_candidate_observed_steps": candidate_field("observed_steps"),
            "queue_error_candidate_workflow_sha": candidate_field("workflow_sha"),
            "queue_error_candidate_contract_fingerprint": candidate_field("contract_fingerprint"),
            "blocker_details": json.dumps(
                timeout_error.blocker_details if timeout_error is not None else (),
                sort_keys=True,
            ),
            "deferred_candidate_run_ids": ",".join(str(item.get("run_id")) for item in deferred_details),
            "deferred_candidate_reasons": ",".join(sorted({str(item.get("reason")) for item in deferred_details})),
            "deferred_candidate_details": json.dumps(deferred_details, sort_keys=True),
            "run_attempt": os.getenv("GITHUB_RUN_ATTEMPT", "1"),
            "run_sha": run_sha,
            "main_sha": "",
        })
        if queue_error_is_degraded(exc):
            print(f"::warning::{exc}; publication and delivery were safely blocked for central incident reconciliation")
            return 0
        print(f"::error::{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
