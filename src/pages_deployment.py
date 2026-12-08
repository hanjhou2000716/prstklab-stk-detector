"""Verify the GitHub Pages build-version status created by this run."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from src.pages_budget import DEFAULT_MAX_BYTES, MAX_FILES
from src.scheduled_slot_audit import _open_artifact_url


class PagesDeploymentError(RuntimeError):
    """Raised when the completed Pages deployment cannot be identified safely."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        error_code: str = "pages_deployment_error",
        request_outcome: str = "not_started",
        deployment_id: str = "",
        status_url: str = "",
        page_url: str = "",
        artifact_id: str = "",
        artifact_digest: str = "",
        manifest_sha256: str = "",
        build_version: str = "",
        release_id: str = "",
        snapshot_id: str = "",
        phase: str = "",
        recoverable: bool = False,
        status_url_shape: str = "",
        artifact_manifest_sha256: str = "",
        release_binding_id: str = "",
        request_id: str = "",
        artifact_read_attempts: int = 0,
        artifact_read_http_status: int = 0,
        artifact_read_response_host: str = "",
        artifact_read_request_id: str = "",
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.error_code = error_code
        self.request_outcome = request_outcome
        self.deployment_id = deployment_id
        self.status_url = status_url
        self.page_url = page_url
        self.artifact_id = artifact_id
        self.artifact_digest = artifact_digest
        self.manifest_sha256 = manifest_sha256
        self.build_version = build_version
        self.release_id = release_id
        self.snapshot_id = snapshot_id
        self.phase = phase
        self.recoverable = recoverable
        self.status_url_shape = status_url_shape
        self.artifact_manifest_sha256 = artifact_manifest_sha256
        self.release_binding_id = release_binding_id
        self.request_id = request_id
        self.artifact_read_attempts = artifact_read_attempts
        self.artifact_read_http_status = artifact_read_http_status
        self.artifact_read_response_host = artifact_read_response_host
        self.artifact_read_request_id = artifact_read_request_id


def _safe_error_detail(raw: bytes, secrets: tuple[str, ...] = ()) -> str:
    """Keep short, non-secret GitHub API error details for workflow diagnostics."""
    try:
        payload = json.loads(raw[:8192].decode("utf-8", errors="replace"))
    except (ValueError, UnicodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    parts: list[str] = []
    message = payload.get("message")
    if isinstance(message, str):
        parts.append(message)
    errors = payload.get("errors")
    if isinstance(errors, list):
        for item in errors[:3]:
            if not isinstance(item, dict):
                continue
            allowed = [item.get(key) for key in ("resource", "field", "code")]
            fields = [str(value) for value in allowed if isinstance(value, str) and value]
            if fields:
                parts.append("/".join(fields))
    detail = "; ".join(parts)
    for secret in secrets:
        if secret and len(secret) >= 6:
            detail = detail.replace(secret, "[redacted]")
    detail = re.sub(r"(?i)bearer\s+\S+", "[redacted]", detail)
    detail = re.sub(r"\b[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", "[redacted]", detail)
    detail = re.sub(r"https?://\S+", "[url]", detail)
    detail = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[email]", detail)
    detail = re.sub(r"\s+", " ", detail).strip()
    return detail[:240]


def _safe_github_request_id(value: Any) -> str:
    """Return a bounded GitHub request ID without logging arbitrary headers."""
    text = str(value or "").strip()
    return text if len(text) <= 128 and re.fullmatch(r"[A-Za-z0-9:._-]{1,128}", text) else ""


def _safe_status_url_shape(
    value: str, *, api_url: str, repository: str, deployment_id: str,
) -> str:
    """Describe a returned status URL without logging its value."""
    if not str(value or "").strip():
        return "missing"
    try:
        parsed = urlparse(str(value).strip())
        api = urlparse(api_url)
        route = _status_url_path_route(
            path=parsed.path,
            repository=repository,
            deployment_id=deployment_id,
        ) or "other"
        same_api_host = parsed.netloc.casefold() == api.netloc.casefold()
        has_userinfo = parsed.username is not None or parsed.password is not None
    except ValueError:
        return "scheme=invalid;host=other;route=other;userinfo=unknown;query=no;fragment=no"
    return ";".join((
        f"scheme={parsed.scheme.casefold() or 'missing'}",
        f"host={'api' if same_api_host else 'other'}",
        f"route={route}",
        f"userinfo={'yes' if has_userinfo else 'no'}",
        f"query={'yes' if parsed.query else 'no'}",
        f"fragment={'yes' if parsed.fragment else 'no'}",
    ))


def _status_url_path_route(*, path: str, repository: str, deployment_id: str) -> str | None:
    return {
        f"/repos/{repository}/pages/deployments/{deployment_id}": "deployment",
        f"/repos/{repository}/pages/deployments/{deployment_id}/status": "deployment_status",
        f"/repos/{repository}/pages/deployment/status/{deployment_id}": "legacy_deployment_status",
    }.get(path)


def _status_url_route(
    value: str, *, api_url: str, repository: str, deployment_id: str,
) -> str | None:
    """Return the name of a known GitHub Pages status URL shape, if trusted."""
    try:
        parsed_status = urlparse(str(value or "").strip())
        parsed_api = urlparse(str(api_url or "").strip())
        # Accessing parsed credentials validates malformed authority syntax.
        has_userinfo = parsed_status.username is not None or parsed_status.password is not None
    except ValueError:
        return None
    if (
        parsed_api.scheme.casefold() != "https"
        or not parsed_api.netloc
        or parsed_status.scheme.casefold() != "https"
        or parsed_status.netloc.casefold() != parsed_api.netloc.casefold()
        or has_userinfo
        or parsed_status.query
        or parsed_status.fragment
    ):
        return None
    return _status_url_path_route(
        path=parsed_status.path,
        repository=repository,
        deployment_id=deployment_id,
    )


@dataclass(frozen=True)
class PagesDeployment:
    deployment_id: str
    status: str
    build_version: str
    status_url: str = ""
    page_url: str = ""
    artifact_id: str = ""
    artifact_digest: str = ""
    manifest_sha256: str = ""
    release_id: str = ""
    snapshot_id: str = ""
    run_id: str = ""
    run_attempt: int = 0
    phase: str = ""
    artifact_manifest_sha256: str = ""
    release_binding_id: str = ""
    artifact_read_attempts: int = 0
    artifact_read_http_status: int = 0
    artifact_read_response_host: str = ""
    artifact_read_request_id: str = ""


def derive_release_binding_id(
    *, source_revision: str, release_id: str, snapshot_id: str,
    run_id: str, run_attempt: int, phase: str, manifest_sha256: str,
    artifact_id: str, artifact_digest: str,
) -> str:
    """Build a unique local identity for the exact Pages artifact and run."""
    revision = str(source_revision or "").strip().lower()
    release = str(release_id or "").strip()
    snapshot = str(snapshot_id or "").strip()
    run = str(run_id or "").strip()
    artifact = str(artifact_id or "").strip()
    digest = str(artifact_digest or "").strip().lower()
    manifest_hash = str(manifest_sha256 or "").strip().lower()
    normalized_phase = str(phase or "").strip()
    if (
        not re.fullmatch(r"[0-9a-f]{40,64}", revision)
        or not release
        or not snapshot
        or not re.fullmatch(r"[1-9][0-9]{0,19}", run)
        or not isinstance(run_attempt, int) or run_attempt <= 0
        or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", normalized_phase)
        or not re.fullmatch(r"[0-9a-f]{64}", manifest_hash)
        or not re.fullmatch(r"[1-9][0-9]{0,19}", artifact)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
    ):
        raise PagesDeploymentError("complete run, release, manifest, and Pages artifact identity are required")
    identity = {
        "schema_version": "pages-build-identity-v1",
        "source_revision": revision,
        "release_id": release,
        "snapshot_id": snapshot,
        "run_id": str(int(run)),
        "run_attempt": run_attempt,
        "phase": normalized_phase,
        "manifest_sha256": manifest_hash,
        "artifact_id": str(int(artifact)),
        "artifact_digest": digest,
    }
    digest = hashlib.sha256(json.dumps(
        identity, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return f"prstk-v1-{digest[:48]}"


def derive_build_version(
    *, source_revision: str, release_id: str, snapshot_id: str,
    run_id: str, run_attempt: int, phase: str, manifest_sha256: str,
    artifact_id: str, artifact_digest: str,
) -> str:
    """Return the checked-out Git SHA used by GitHub Pages build creation."""
    derive_release_binding_id(
        source_revision=source_revision, release_id=release_id,
        snapshot_id=snapshot_id, run_id=run_id, run_attempt=run_attempt,
        phase=phase, manifest_sha256=manifest_sha256, artifact_id=artifact_id,
        artifact_digest=artifact_digest,
    )
    return str(source_revision).strip().lower()


def _request_json(
    url: str,
    *,
    token: str,
    timeout: float = 15.0,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "PRStK-pages-deployment-verifier",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        status = int(exc.code)
        retryable = status in {404, 408, 425, 429} or status >= 500
        request_secrets = (token, *(str(value) for value in (payload or {}).values()))
        detail = _safe_error_detail(exc.read(8192), request_secrets)
        request_outcome = "rejected" if 400 <= status < 500 and status not in {408, 425, 429} else "unknown"
        error_code = f"pages_http_{status}"
        raw_request_id = str(exc.headers.get("X-GitHub-Request-Id") or "").strip()
        request_id = raw_request_id if re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", raw_request_id) else ""
        message = f"GitHub Pages request returned HTTP {status}"
        if detail:
            message = f"{message}: {detail}"
        request_id = _safe_github_request_id(
            exc.headers.get("X-GitHub-Request-Id") if exc.headers is not None else "",
        )
        if request_id:
            message = f"{message} (GitHub request ID: {request_id})"
        raise PagesDeploymentError(
            message,
            retryable=retryable,
            error_code=error_code,
            request_outcome=request_outcome,
            request_id=request_id,
        ) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise PagesDeploymentError(
            f"GitHub Pages request failed: {type(exc).__name__}",
            retryable=True,
            error_code="pages_network_error",
            request_outcome="unknown",
        ) from exc
    except ValueError as exc:
        raise PagesDeploymentError("GitHub Pages deployment response is invalid JSON") from exc


def inspect_pages_site(
    *,
    api_url: str,
    repository: str,
    token: str,
    timeout_seconds: float = 15.0,
    request_json: Callable[..., Any] = _request_json,
) -> dict[str, Any]:
    """Read the effective Pages site configuration without changing it."""
    try:
        parsed_api_url = urlparse(str(api_url or "").strip())
        api_has_userinfo = parsed_api_url.username is not None or parsed_api_url.password is not None
    except ValueError:
        parsed_api_url = urlparse("")
        api_has_userinfo = True
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", str(repository or ""))
        or not token
        or timeout_seconds <= 0
        or parsed_api_url.scheme != "https"
        or not parsed_api_url.netloc
        or api_has_userinfo
        or parsed_api_url.query
        or parsed_api_url.fragment
    ):
        raise PagesDeploymentError(
            "repository, GitHub token, and positive timeout are required for Pages preflight",
            error_code="pages_site_preflight_inputs_invalid",
        )
    site = request_json(
        f"{api_url.rstrip('/')}/repos/{repository}/pages",
        token=token,
        timeout=timeout_seconds,
    )
    if not isinstance(site, dict):
        raise PagesDeploymentError(
            "GitHub Pages site configuration response is invalid",
            error_code="pages_site_preflight_response_invalid",
        )

    def safe_value(value: Any, pattern: str, limit: int = 128) -> str:
        text = str(value or "").strip()
        return text if len(text) <= limit and re.fullmatch(pattern, text) else "unknown"

    source_value = site.get("source")
    source: dict[str, Any] = source_value if isinstance(source_value, dict) else {}
    raw_html_url = str(site.get("html_url") or "").strip()
    html_url = "unknown"
    try:
        parsed = urlparse(raw_html_url)
        port = parsed.port
        hostname = parsed.hostname or ""
        safe_host = re.fullmatch(r"[A-Za-z0-9.-]{1,253}", hostname) is not None
        safe_port = port is None or 1 <= port <= 65535
        safe_path = re.fullmatch(r"/?[A-Za-z0-9._~/-]{0,240}", parsed.path) is not None
        if (
            parsed.scheme == "https"
            and safe_host
            and safe_port
            and safe_path
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
        ):
            port_suffix = f":{port}" if port is not None else ""
            html_url = f"https://{hostname}{port_suffix}{parsed.path}"
    except ValueError:
        pass
    return {
        "preflight_passed": True,
        "preflight_http_status": "200",
        "pages_status": safe_value(site.get("status"), r"[A-Za-z0-9._-]{1,32}"),
        "pages_build_type": safe_value(site.get("build_type"), r"[A-Za-z0-9._-]{1,32}"),
        "pages_source_branch": safe_value(source.get("branch"), r"[A-Za-z0-9._/-]{1,128}"),
        "pages_source_path": safe_value(source.get("path"), r"[A-Za-z0-9._/-]{1,128}"),
        "pages_html_url": html_url,
    }


def _manifest_match_status(manifest_sha256: str, artifact_manifest_sha256: str) -> str:
    if not (
        re.fullmatch(r"[0-9a-f]{64}", str(manifest_sha256 or "").lower())
        and re.fullmatch(r"[0-9a-f]{64}", str(artifact_manifest_sha256 or "").lower())
    ):
        return "not_checked"
    return (
        "verified_match"
        if manifest_sha256.lower() == artifact_manifest_sha256.lower()
        else "verified_mismatch"
    )


def verify_deployment(
    *,
    api_url: str,
    repository: str,
    token: str,
    expected_build_version: str,
    deployment_id: str,
    status_url: str,
    timeout_seconds: float = 180.0,
    poll_seconds: float = 2.0,
    request_json: Callable[..., Any] = _request_json,
    sleeper: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> PagesDeployment:
    """Poll a trusted deployment ID through GitHub's official status endpoint.

    The create response's ``status_url`` is checked as an identity assertion;
    GitHub's status API itself is addressed by deployment ID.
    """
    if (
        not repository
        or not token
        or not str(expected_build_version or "").strip()
        or not str(deployment_id or "").strip()
    ):
        raise PagesDeploymentError("repository, token, build version, and returned deployment ID are required")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", str(deployment_id)):
        raise PagesDeploymentError("returned Pages deployment ID is invalid")
    status_url = str(status_url or "").strip()
    if not _status_url_route(
        status_url,
        api_url=api_url,
        repository=repository,
        deployment_id=deployment_id,
    ):
        raise PagesDeploymentError("returned Pages status URL does not match the deployment ID")
    status_endpoint = f"{api_url.rstrip('/')}/repos/{repository}/pages/deployments/{deployment_id}"
    started = monotonic()
    deadline = started + max(0.0, timeout_seconds)
    delay = max(0.0, poll_seconds)
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise PagesDeploymentError(
                "successful Pages deployment status was not observed before timeout",
                retryable=True,
                error_code="pages_deployment_status_timeout",
                request_outcome="created",
                deployment_id=deployment_id,
                status_url=status_url,
                recoverable=True,
            )
        status_available = False
        try:
            status_payload = request_json(
                status_endpoint,
                token=token,
                timeout=min(15.0, remaining),
            )
            status_available = True
        except PagesDeploymentError as exc:
            if not exc.retryable:
                raise
            status_payload = None
        if status_available:
            if not isinstance(status_payload, dict):
                raise PagesDeploymentError("GitHub Pages deployment status is invalid")
            status = str(status_payload.get("status") or "").strip().casefold()
            if status == "succeed":
                return PagesDeployment(deployment_id, status, expected_build_version, status_url)
            if status in {
                "error", "failure", "inactive", "deployment_failed",
                "deployment_perms_error", "deployment_content_failed",
                "deployment_cancelled", "deployment_lost",
            }:
                raise PagesDeploymentError(f"GitHub Pages deployment ended with status {status}")
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise PagesDeploymentError(
                "successful Pages deployment status was not observed before timeout",
                retryable=True,
                error_code="pages_deployment_status_timeout",
                request_outcome="created",
                deployment_id=deployment_id,
                status_url=status_url,
                recoverable=True,
            )
        sleeper(min(delay, remaining))
        delay = min(15.0, max(1.0, delay * 2))


def _get_oidc_token(
    *,
    request_url: str,
    request_token: str,
    request_json: Callable[..., Any] = _request_json,
) -> str:
    if not request_url or not request_token:
        raise PagesDeploymentError("GitHub Actions OIDC request context is unavailable")
    payload = request_json(
        request_url,
        token=request_token,
    )
    token = str(payload.get("value") or "").strip() if isinstance(payload, dict) else ""
    if not token:
        raise PagesDeploymentError("GitHub Actions returned an empty OIDC token")
    return token


def _select_run_artifact(
    *,
    api_url: str,
    repository: str,
    token: str,
    run_id: str,
    artifact_name: str,
    request_json: Callable[..., Any],
) -> str:
    artifact_id, _digest = _select_run_artifact_binding(
        api_url=api_url, repository=repository, token=token, run_id=run_id,
        artifact_name=artifact_name, request_json=request_json,
    )
    return artifact_id


def _select_run_artifact_binding(
    *,
    api_url: str,
    repository: str,
    token: str,
    run_id: str,
    artifact_name: str,
    request_json: Callable[..., Any],
    expected_source_revision: str = "",
    expected_artifact_id: str = "",
    remaining_budget: Callable[[], float] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> tuple[str, str]:
    if not run_id or not artifact_name:
        raise PagesDeploymentError("workflow run ID and Pages artifact name are required")
    expected_id = str(expected_artifact_id or "").strip()
    def selection_error(message: str, code: str) -> PagesDeploymentError:
        return PagesDeploymentError(message, error_code=f"pages_artifact_{code}", artifact_id=expected_id)

    if expected_id and not re.fullmatch(r"[1-9][0-9]*", expected_id):
        raise PagesDeploymentError("uploaded Pages artifact ID is invalid", error_code="pages_artifact_id_invalid")
    remaining = remaining_budget or _artifact_read_budget(
        PAGES_ARTIFACT_READ_MAX_TIMEOUT_SECONDS, None, time.monotonic, time.time,
    )
    for attempt in range(PAGES_ARTIFACT_READ_MAX_ATTEMPTS if expected_id else 1):
        artifacts: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        total_count: int | None = None
        for page in range(1, 11):
            timeout = min(15, math.floor(remaining()))
            if timeout < 1:
                raise selection_error("workflow artifact listing ran out of time", "selection_deadline_exhausted")
            payload = request_json(
                f"{api_url.rstrip('/')}/repos/{repository}/actions/runs/{run_id}/artifacts?per_page=100&page={page}",
                token=token, timeout=timeout,
            )
            if remaining() <= 0:
                raise selection_error("workflow artifact listing ran out of time", "selection_deadline_exhausted")
            if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
                raise selection_error("workflow artifact listing response is invalid", "listing_invalid")
            batch = payload["artifacts"]
            count = payload.get("total_count")
            if count is not None and (type(count) is not int or count < 0):
                raise selection_error("workflow artifact listing count is invalid", "listing_invalid")
            if page == 1:
                total_count = count
            if count != total_count or len(batch) > 100:
                raise selection_error("workflow artifact listing changed during pagination", "listing_incomplete")
            for row in batch:
                row_id = str(row.get("id") or "") if isinstance(row, dict) else ""
                if not re.fullmatch(r"[1-9][0-9]*", row_id):
                    raise selection_error("workflow artifact listing contains an invalid ID", "listing_invalid")
                if row_id in seen_ids:
                    raise selection_error("workflow artifact listing repeated an artifact ID", "listing_duplicate_id")
                seen_ids.add(row_id)
                if row_id == expected_id and row.get("name") != artifact_name:
                    raise selection_error("uploaded Pages artifact has a different name", "name_mismatch")
            artifacts.extend(batch)
            if total_count is not None and len(artifacts) > total_count:
                raise selection_error("workflow artifact listing exceeded its reported count", "listing_incomplete")
            if len(artifacts) == total_count or len(batch) < 100:
                if total_count is not None and len(artifacts) != total_count:
                    raise selection_error("workflow artifact listing ended before its reported count", "listing_incomplete")
                break
        else:
            raise selection_error("workflow artifact listing exceeded the bounded page limit", "listing_incomplete")
        matches = [row for row in artifacts if row.get("name") == artifact_name]
        if len(matches) > 1:
            raise selection_error("expected exactly one matching Pages artifact, found multiple", "name_ambiguous")
        if matches:
            break
        if not expected_id or attempt == PAGES_ARTIFACT_READ_MAX_ATTEMPTS - 1:
            raise selection_error("expected exactly one matching Pages artifact, found none", "not_visible")
        delay = PAGES_ARTIFACT_READ_BACKOFF_SECONDS[attempt]
        if remaining() < delay + 1:
            raise selection_error("workflow artifact listing ran out of time before recheck", "selection_deadline_exhausted")
        sleeper(delay)
    artifact = matches[0]
    artifact_id = str(artifact.get("id") or "").strip()
    if expected_id and artifact_id != expected_id:
        raise selection_error("the listed Pages artifact ID differs from the upload step output", "id_mismatch")
    if artifact.get("expired") is True:
        raise selection_error("the matching Pages artifact has expired", "expired")
    if artifact.get("expired") is not False:
        raise selection_error("the matching Pages artifact lacks valid expiry metadata", "listing_invalid")
    artifact_digest = str(artifact.get("digest") or "").strip().lower()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact_digest):
        raise selection_error("the matching Pages artifact has no verified SHA-256 digest", "digest_invalid")
    workflow_run = artifact.get("workflow_run")
    artifact_run_id = str(workflow_run.get("id") or "").strip() if isinstance(workflow_run, dict) else ""
    artifact_revision = str(workflow_run.get("head_sha") or "").strip().lower() if isinstance(workflow_run, dict) else ""
    if artifact_run_id != str(run_id):
        raise selection_error("the matching Pages artifact belongs to a different run or source revision", "run_mismatch")
    if expected_source_revision and artifact_revision != expected_source_revision.lower():
        raise selection_error("the matching Pages artifact belongs to a different run or source revision", "revision_mismatch")
    return artifact_id, artifact_digest


MAX_PAGES_ARTIFACT_ARCHIVE_BYTES = DEFAULT_MAX_BYTES
MAX_PAGES_ARTIFACT_TAR_BYTES = DEFAULT_MAX_BYTES
MAX_PAGES_ARTIFACT_TAR_MEMBERS = MAX_FILES
MAX_PAGES_MANIFEST_BYTES = 1_000_000
PAGES_ARTIFACT_READ_CHUNK_BYTES = 1024 * 1024
PAGES_ARTIFACT_READ_MAX_ATTEMPTS = 3
PAGES_ARTIFACT_READ_BACKOFF_SECONDS = (1.0, 2.0)
PAGES_ARTIFACT_READ_RETRYABLE_HTTP_STATUSES = frozenset({404, 408, 429, 500, 502, 503, 504})
PAGES_ARTIFACT_READ_MAX_TIMEOUT_SECONDS = 30.0
PAGES_MANIFEST_MEMBER = "data/release-manifest.json"


def _manifest_identity_from_bytes(raw: bytes) -> tuple[dict[str, Any], str]:
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise PagesDeploymentError(f"release manifest invalid: {type(exc).__name__}") from exc
    if not isinstance(manifest, dict):
        raise PagesDeploymentError("release manifest identity is invalid")
    release_id = str(manifest.get("release_id") or "").strip()
    snapshot_id = str(manifest.get("market_snapshot_id") or "").strip()
    if not release_id or not snapshot_id:
        raise PagesDeploymentError("release manifest is missing release or market snapshot identity")
    return manifest, hashlib.sha256(raw).hexdigest()


def _read_manifest_identity(path: Path) -> tuple[dict[str, Any], str]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PagesDeploymentError(f"release manifest unavailable: {type(exc).__name__}") from exc
    return _manifest_identity_from_bytes(raw)


def _normalized_tar_path(value: str) -> str:
    name = value.replace("\\", "/")
    if not name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise PagesDeploymentError("Pages artifact tar contains an absolute path")
    parts = [part for part in name.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise PagesDeploymentError("Pages artifact tar contains a path traversal")
    return "/".join(parts)


def _extract_manifest_from_pages_tar(tar_path: Path) -> bytes:
    try:
        if tar_path.stat().st_size > MAX_PAGES_ARTIFACT_ARCHIVE_BYTES:
            raise PagesDeploymentError("Pages artifact archive exceeds the verification size budget")
        with tarfile.open(tar_path, mode="r:") as packed:
            members = packed.getmembers()
            if len(members) > MAX_PAGES_ARTIFACT_TAR_MEMBERS:
                raise PagesDeploymentError("Pages artifact tar contains too many entries")
            normalized: dict[str, tarfile.TarInfo] = {}
            total_member_bytes = 0
            for item in members:
                # upload-pages-artifact archives "." itself before its children.
                # Only a zero-sized directory may represent that archive root.
                if item.name in {".", "./"} and item.isdir():
                    if item.size != 0:
                        raise PagesDeploymentError("Pages artifact tar root directory has an invalid size")
                    name = "."
                else:
                    name = _normalized_tar_path(item.name)
                if name in normalized:
                    raise PagesDeploymentError("Pages artifact tar contains duplicate paths")
                if not (item.isfile() or item.isdir()):
                    raise PagesDeploymentError("Pages artifact tar contains an unsupported file type")
                if item.size < 0 or item.size > MAX_PAGES_ARTIFACT_TAR_BYTES:
                    raise PagesDeploymentError("Pages artifact tar member exceeds the verification size limit")
                if item.isfile():
                    total_member_bytes += item.size
                    if total_member_bytes > DEFAULT_MAX_BYTES:
                        raise PagesDeploymentError("Pages artifact contents exceed the verification size budget")
                normalized[name] = item
            manifest = normalized.get(PAGES_MANIFEST_MEMBER)
            if manifest is None or not manifest.isfile() or manifest.size > MAX_PAGES_MANIFEST_BYTES:
                raise PagesDeploymentError("Pages artifact manifest member is missing or ambiguous")
            member = packed.extractfile(manifest)
            if member is None:
                raise PagesDeploymentError("Pages artifact manifest member cannot be read")
            raw = member.read(MAX_PAGES_MANIFEST_BYTES + 1)
            if len(raw) > MAX_PAGES_MANIFEST_BYTES:
                raise PagesDeploymentError("Pages artifact manifest exceeds the verification size limit")
            if len(raw) != manifest.size:
                raise PagesDeploymentError("Pages artifact manifest size does not match its tar header")
            return raw
    except PagesDeploymentError:
        raise
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise PagesDeploymentError(
            f"Pages artifact tar is invalid: {type(exc).__name__}",
            error_code="pages_artifact_archive_invalid",
        ) from exc


def _manifest_from_pages_artifact_archive_file(archive_path: Path, *, expected_digest: str) -> bytes:
    """Verify a Pages ZIP on disk, then stream its tar member to bounded disk storage."""
    try:
        archive_size = archive_path.stat().st_size
        if archive_size > MAX_PAGES_ARTIFACT_ARCHIVE_BYTES:
            raise PagesDeploymentError("Pages artifact archive exceeds the verification size limit")
        digest = hashlib.sha256()
        with archive_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(PAGES_ARTIFACT_READ_CHUNK_BYTES), b""):
                digest.update(chunk)
        actual_digest = "sha256:" + digest.hexdigest()
        if actual_digest != expected_digest:
            raise PagesDeploymentError(
                "downloaded Pages artifact digest does not match GitHub metadata",
                error_code="pages_artifact_digest_mismatch",
            )
        with zipfile.ZipFile(archive_path) as archive:
            entries = archive.infolist()
            if len(entries) != 1 or entries[0].filename != "artifact.tar" or entries[0].is_dir():
                raise PagesDeploymentError("Pages artifact ZIP does not contain exactly one artifact.tar")
            info = entries[0]
            if info.flag_bits & 0x1:
                raise PagesDeploymentError("Pages artifact ZIP member is encrypted")
            if info.file_size > MAX_PAGES_ARTIFACT_TAR_BYTES:
                raise PagesDeploymentError("Pages artifact tar exceeds the verification size limit")
            with tempfile.TemporaryDirectory(prefix="prstk-pages-verify-") as temp_dir:
                tar_path = Path(temp_dir) / "artifact.tar"
                written = 0
                with archive.open(info, "r") as source, tar_path.open("wb") as target:
                    while True:
                        chunk = source.read(PAGES_ARTIFACT_READ_CHUNK_BYTES)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_PAGES_ARTIFACT_TAR_BYTES:
                            raise PagesDeploymentError("Pages artifact tar exceeds the verification size limit")
                        target.write(chunk)
                    target.flush()
                    os.fsync(target.fileno())
                if written != info.file_size:
                    raise PagesDeploymentError("Pages artifact tar size does not match its ZIP header")
                return _extract_manifest_from_pages_tar(tar_path)
    except PagesDeploymentError:
        raise
    except (OSError, tarfile.TarError, zipfile.BadZipFile, EOFError, RuntimeError) as exc:
        raise PagesDeploymentError(
            f"Pages artifact archive is invalid: {type(exc).__name__}",
            error_code="pages_artifact_archive_invalid",
        ) from exc


def _manifest_from_pages_artifact_archive(archive_bytes: bytes, *, expected_digest: str) -> bytes:
    """Compatibility wrapper for bounded fixtures; production reads directly to disk."""
    if len(archive_bytes) > MAX_PAGES_ARTIFACT_ARCHIVE_BYTES:
        raise PagesDeploymentError("Pages artifact archive exceeds the verification size limit")
    with tempfile.TemporaryDirectory(prefix="prstk-pages-fixture-") as temp_dir:
        archive_path = Path(temp_dir) / "artifact.zip"
        archive_path.write_bytes(archive_bytes)
        return _manifest_from_pages_artifact_archive_file(archive_path, expected_digest=expected_digest)


def _artifact_response_host_class(value: str) -> str:
    host = (urlparse(value).hostname or "").casefold()
    if host == "api.github.com":
        return "github_api"
    if re.fullmatch(r"productionresultssa\d+\.blob\.core\.windows\.net", host):
        return "github_artifact_blob"
    return "other"


def _safe_artifact_request_id(headers: Any, host_class: str) -> str:
    if headers is None:
        return ""
    candidates = (
        ("X-GitHub-Request-Id",) if host_class == "github_api"
        else ("x-ms-request-id",) if host_class == "github_artifact_blob"
        else ()
    )
    for header in candidates:
        value = str(headers.get(header, "") or "").strip()
        if re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value):
            return value
    return ""


def _artifact_read_budget(
    timeout: float,
    deadline_epoch: float | None,
    monotonic: Callable[[], float],
    wall_clock: Callable[[], float],
) -> Callable[[], float]:
    try:
        timeout_value = float(timeout)
        deadline_value = float(deadline_epoch) if deadline_epoch is not None else None
    except (TypeError, ValueError, OverflowError) as exc:
        raise PagesDeploymentError(
            "Pages artifact read budget is invalid",
            error_code="pages_artifact_read_budget_invalid",
        ) from exc
    if (
        not math.isfinite(timeout_value)
        or timeout_value < 0
        or (deadline_value is not None and not math.isfinite(deadline_value))
    ):
        raise PagesDeploymentError(
            "Pages artifact read budget is invalid",
            error_code="pages_artifact_read_budget_invalid",
        )
    total_budget = min(PAGES_ARTIFACT_READ_MAX_TIMEOUT_SECONDS, timeout_value)
    started = monotonic()

    def remaining_budget() -> float:
        remaining = total_budget - max(0.0, monotonic() - started)
        if deadline_value is not None:
            remaining = min(remaining, deadline_value - wall_clock())
        return max(0.0, remaining)

    return remaining_budget


def _download_pages_artifact_manifest(
    *,
    api_url: str,
    repository: str,
    token: str,
    artifact_id: str,
    artifact_digest: str,
    timeout: float = PAGES_ARTIFACT_READ_MAX_TIMEOUT_SECONDS,
    deadline_epoch: float | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    diagnostics: dict[str, Any] | None = None,
    remaining_budget: Callable[[], float] | None = None,
) -> bytes:
    """Read the exact artifact ID with bounded transient GET retries."""
    endpoint = f"{api_url.rstrip('/')}/repos/{repository}/actions/artifacts/{artifact_id}/zip"
    remaining_budget = remaining_budget or _artifact_read_budget(timeout, deadline_epoch, monotonic, wall_clock)
    result = diagnostics if diagnostics is not None else {}

    def set_diagnostics(attempts: int, status: int, host_class: str, request_id: str) -> None:
        result.update({
            "artifact_read_attempts": attempts,
            "artifact_read_http_status": status,
            "artifact_read_response_host": host_class,
            "artifact_read_request_id": request_id,
        })

    if remaining_budget() <= 0:
        set_diagnostics(0, 0, "unknown", "")
        raise PagesDeploymentError(
            "Pages artifact read window expired before download began",
            error_code="pages_artifact_download_deadline_exhausted",
        )

    last_http_error: HTTPError | None = None
    last_host_class = "unknown"
    last_request_id = ""
    attempts_made = 0
    for attempt in range(1, PAGES_ARTIFACT_READ_MAX_ATTEMPTS + 1):
        budget = remaining_budget()
        if budget <= 0:
            break
        # urllib's typed API accepts integer seconds. Floor rather than round
        # so an individual blocking read never receives more time than the
        # remaining original-slot budget. If less than one second remains,
        # stop instead of extending the delivery window.
        request_timeout = math.floor(budget)
        if request_timeout < 1:
            break
        attempts_made = attempt
        request = Request(endpoint, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "PRStK-pages-deployment-verifier",
        })
        try:
            with _open_artifact_url(request, timeout=request_timeout) as response:
                response_url = str(response.geturl() if hasattr(response, "geturl") else endpoint)
                host_class = _artifact_response_host_class(response_url)
                status = int(response.getcode() or 200) if hasattr(response, "getcode") else 200
                request_id = _safe_artifact_request_id(
                    getattr(response, "headers", None), host_class,
                )
                set_diagnostics(attempt, status, host_class, request_id)
                with tempfile.TemporaryDirectory(prefix="prstk-pages-download-") as temp_dir:
                    archive_path = Path(temp_dir) / "artifact.zip"
                    total = 0
                    digest = hashlib.sha256()
                    with archive_path.open("wb") as handle:
                        while True:
                            if remaining_budget() <= 0:
                                raise PagesDeploymentError(
                                    "Pages artifact read exceeded its bounded deadline",
                                    error_code="pages_artifact_download_deadline_exhausted",
                                )
                            chunk = response.read(PAGES_ARTIFACT_READ_CHUNK_BYTES)
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > MAX_PAGES_ARTIFACT_ARCHIVE_BYTES:
                                raise PagesDeploymentError(
                                    "Pages artifact archive exceeds the verification size limit",
                                )
                            digest.update(chunk)
                            handle.write(chunk)
                        handle.flush()
                        os.fsync(handle.fileno())
                    if "sha256:" + digest.hexdigest() != artifact_digest:
                        raise PagesDeploymentError(
                            "downloaded Pages artifact digest does not match GitHub metadata",
                            error_code="pages_artifact_digest_mismatch",
                        )
                    manifest_bytes = _manifest_from_pages_artifact_archive_file(
                        archive_path, expected_digest=artifact_digest,
                    )
                set_diagnostics(attempt, status, host_class, request_id)
                print(
                    f"pages_artifact_read attempt={attempt} status={status} "
                    f"response_host={host_class} request_id={request_id or 'unknown'} outcome=verified",
                    file=sys.stderr,
                )
                return manifest_bytes
        except HTTPError as exc:
            last_http_error = exc
            last_host_class = _artifact_response_host_class(str(getattr(exc, "url", "") or endpoint))
            last_request_id = _safe_artifact_request_id(
                getattr(exc, "headers", None), last_host_class,
            )
            status = int(exc.code)
            set_diagnostics(attempt, status, last_host_class, last_request_id)
            retryable = status in PAGES_ARTIFACT_READ_RETRYABLE_HTTP_STATUSES
            print(
                f"pages_artifact_read attempt={attempt} status={status} "
                f"response_host={last_host_class} request_id={last_request_id or 'unknown'} "
                f"outcome={'retry' if retryable and attempt < PAGES_ARTIFACT_READ_MAX_ATTEMPTS else 'stop'}",
                file=sys.stderr,
            )
            try:
                exc.close()
            except OSError:
                pass
            if not retryable or attempt >= PAGES_ARTIFACT_READ_MAX_ATTEMPTS:
                break
            delay = PAGES_ARTIFACT_READ_BACKOFF_SECONDS[attempt - 1]
            if remaining_budget() <= delay:
                break
            sleeper(delay)
        except PagesDeploymentError as exc:
            exc.artifact_read_attempts = attempt
            exc.artifact_read_http_status = int(result.get("artifact_read_http_status") or 200)
            exc.artifact_read_response_host = str(result.get("artifact_read_response_host") or "unknown")
            exc.artifact_read_request_id = str(result.get("artifact_read_request_id") or "")
            raise
        except (URLError, TimeoutError, ConnectionError) as exc:
            set_diagnostics(attempt, 0, "unknown", "")
            retry = attempt < PAGES_ARTIFACT_READ_MAX_ATTEMPTS
            delay = PAGES_ARTIFACT_READ_BACKOFF_SECONDS[attempt - 1] if retry else 0
            if retry and remaining_budget() > delay:
                print(
                    f"pages_artifact_read attempt={attempt} status=0 response_host=unknown "
                    f"request_id=unknown outcome=retry transport={type(exc).__name__}",
                    file=sys.stderr,
                )
                sleeper(delay)
                continue
            print(
                f"pages_artifact_read attempt={attempt} status=0 response_host=unknown "
                f"request_id=unknown outcome=stop transport={type(exc).__name__}",
                file=sys.stderr,
            )
            raise PagesDeploymentError(
                f"Pages artifact download failed: {type(exc).__name__}",
                error_code="pages_artifact_download_failed",
                artifact_read_attempts=attempt,
            ) from exc

    if remaining_budget() <= 0:
        error_code = "pages_artifact_download_deadline_exhausted"
        message = "Pages artifact read window expired before a verified artifact was available"
        status = int(last_http_error.code) if last_http_error is not None else 0
    elif last_http_error is not None:
        status = int(last_http_error.code)
        error_code = f"pages_artifact_download_http_{status}"
        message = (
            f"Pages artifact download returned HTTP {status} after {attempts_made} attempt(s) "
            f"(response_host={last_host_class})"
        )
    else:
        status = 0
        error_code = "pages_artifact_download_deadline_exhausted"
        message = "Pages artifact read window expired before download completed"
    set_diagnostics(attempts_made, status, last_host_class, last_request_id)
    raise PagesDeploymentError(
        message,
        error_code=error_code,
        request_outcome="not_started",
        artifact_read_attempts=attempts_made,
        artifact_read_http_status=status,
        artifact_read_response_host=last_host_class,
        artifact_read_request_id=last_request_id,
    ) from last_http_error


def create_deployment(
    *,
    api_url: str,
    repository: str,
    token: str,
    run_id: str,
    artifact_name: str,
    source_revision: str,
    build_version: str = "",
    manifest_path: Path = Path("site/data/release-manifest.json"),
    run_attempt: int = 1,
    phase: str = "release",
    oidc_request_url: str,
    oidc_request_token: str,
    timeout_seconds: float = 180.0,
    poll_seconds: float = 2.0,
    expected_artifact_id: str = "",
    artifact_read_timeout_seconds: float = PAGES_ARTIFACT_READ_MAX_TIMEOUT_SECONDS,
    artifact_read_deadline_epoch: float | None = None,
    request_json: Callable[..., Any] = _request_json,
    sleeper: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
) -> PagesDeployment:
    """Create one Pages deployment using this run's artifact and real API response.

    The create request is never retried: a lost response is ambiguous and must
    fail closed rather than potentially creating a second deployment.
    """
    revision = str(source_revision or "").strip().lower()
    if not repository or not token or not re.fullmatch(r"[0-9a-f]{40,64}", revision):
        raise PagesDeploymentError("repository, GitHub token, and full source revision are required")
    artifact_budget = _artifact_read_budget(
        artifact_read_timeout_seconds, artifact_read_deadline_epoch, monotonic, wall_clock,
    )
    artifact_id, artifact_digest = _select_run_artifact_binding(
        api_url=api_url,
        repository=repository,
        token=token,
        run_id=run_id,
        artifact_name=artifact_name,
        request_json=request_json,
        expected_source_revision=revision,
        expected_artifact_id=expected_artifact_id,
        remaining_budget=artifact_budget,
        sleeper=sleeper,
    )
    artifact_read_diagnostics: dict[str, Any] = {}
    try:
        manifest, manifest_sha256 = _read_manifest_identity(manifest_path)
        deployed_manifest_bytes = _download_pages_artifact_manifest(
            api_url=api_url, repository=repository, token=token,
            artifact_id=artifact_id, artifact_digest=artifact_digest,
            sleeper=sleeper,
            diagnostics=artifact_read_diagnostics,
            remaining_budget=artifact_budget,
        )
        deployed_manifest, artifact_manifest_sha256 = _manifest_identity_from_bytes(deployed_manifest_bytes)
    except PagesDeploymentError as exc:
        raise PagesDeploymentError(
            str(exc), error_code=exc.error_code, request_outcome="not_started",
            artifact_id=artifact_id, artifact_digest=artifact_digest, phase=phase,
            manifest_sha256=locals().get("manifest_sha256", ""),
            artifact_manifest_sha256=locals().get("artifact_manifest_sha256", ""),
            release_id=str(locals().get("manifest", {}).get("release_id") or ""),
            snapshot_id=str(locals().get("manifest", {}).get("market_snapshot_id") or ""),
            artifact_read_attempts=exc.artifact_read_attempts or int(
                artifact_read_diagnostics.get("artifact_read_attempts") or 0
            ),
            artifact_read_http_status=exc.artifact_read_http_status or int(
                artifact_read_diagnostics.get("artifact_read_http_status") or 0
            ),
            artifact_read_response_host=exc.artifact_read_response_host or str(
                artifact_read_diagnostics.get("artifact_read_response_host") or ""
            ),
            artifact_read_request_id=exc.artifact_read_request_id or str(
                artifact_read_diagnostics.get("artifact_read_request_id") or ""
            ),
        ) from exc
    if artifact_manifest_sha256 != manifest_sha256:
        raise PagesDeploymentError(
            "selected Pages artifact manifest differs from the frozen local manifest",
            error_code="pages_artifact_manifest_mismatch",
            request_outcome="not_started", artifact_id=artifact_id,
            artifact_digest=artifact_digest, manifest_sha256=manifest_sha256,
            artifact_manifest_sha256=artifact_manifest_sha256,
            release_id=str(manifest.get("release_id") or ""),
            snapshot_id=str(manifest.get("market_snapshot_id") or ""), phase=phase,
        )
    if (
        str(deployed_manifest.get("release_id") or "") != str(manifest.get("release_id") or "")
        or str(deployed_manifest.get("market_snapshot_id") or "") != str(manifest.get("market_snapshot_id") or "")
    ):
        raise PagesDeploymentError(
            "selected Pages artifact release identity differs from the frozen manifest",
            error_code="pages_artifact_release_identity_mismatch",
            request_outcome="not_started", artifact_id=artifact_id,
            artifact_digest=artifact_digest, manifest_sha256=manifest_sha256,
            artifact_manifest_sha256=artifact_manifest_sha256,
            release_id=str(manifest.get("release_id") or ""),
            snapshot_id=str(manifest.get("market_snapshot_id") or ""), phase=phase,
        )
    release_id = str(manifest.get("release_id") or "")
    snapshot_id = str(manifest.get("market_snapshot_id") or "")
    bound_build_version = derive_build_version(
        source_revision=revision,
        release_id=release_id,
        snapshot_id=snapshot_id,
        run_id=run_id,
        run_attempt=run_attempt,
        phase=phase,
        manifest_sha256=manifest_sha256,
        artifact_id=artifact_id,
        artifact_digest=artifact_digest,
    )
    release_binding_id = derive_release_binding_id(
        source_revision=revision,
        release_id=release_id,
        snapshot_id=snapshot_id,
        run_id=run_id,
        run_attempt=run_attempt,
        phase=phase,
        manifest_sha256=manifest_sha256,
        artifact_id=artifact_id,
        artifact_digest=artifact_digest,
    )
    def require_open_delivery_window() -> None:
        if artifact_read_deadline_epoch is None:
            return
        try:
            deadline = float(artifact_read_deadline_epoch)
        except (TypeError, ValueError, OverflowError) as exc:
            raise PagesDeploymentError(
                "scheduled Pages release deadline is invalid",
                error_code="pages_artifact_read_budget_invalid",
                request_outcome="not_started",
            ) from exc
        if not math.isfinite(deadline) or wall_clock() >= deadline:
            raise PagesDeploymentError(
                "scheduled Pages release window expired before deployment creation",
                error_code="pages_artifact_download_deadline_exhausted",
                request_outcome="not_started",
                artifact_id=artifact_id,
                artifact_digest=artifact_digest,
                manifest_sha256=manifest_sha256,
                artifact_manifest_sha256=artifact_manifest_sha256,
                build_version=bound_build_version,
                release_id=release_id,
                snapshot_id=snapshot_id,
                phase=phase,
                release_binding_id=release_binding_id,
                artifact_read_attempts=int(artifact_read_diagnostics.get("artifact_read_attempts") or 0),
                artifact_read_http_status=int(artifact_read_diagnostics.get("artifact_read_http_status") or 0),
                artifact_read_response_host=str(artifact_read_diagnostics.get("artifact_read_response_host") or ""),
                artifact_read_request_id=str(artifact_read_diagnostics.get("artifact_read_request_id") or ""),
            )

    require_open_delivery_window()
    if build_version and build_version != bound_build_version:
        raise PagesDeploymentError(
            "requested Pages build version does not match the frozen deployment identity",
            error_code="pages_artifact_build_version_mismatch",
            artifact_id=artifact_id,
        )
    try:
        oidc = _get_oidc_token(
            request_url=oidc_request_url,
            request_token=oidc_request_token,
            request_json=request_json,
        )
    except PagesDeploymentError as exc:
        raise PagesDeploymentError(
            str(exc), retryable=exc.retryable, error_code=exc.error_code,
            request_outcome="not_started", artifact_id=artifact_id,
            artifact_digest=artifact_digest, manifest_sha256=manifest_sha256,
            artifact_manifest_sha256=artifact_manifest_sha256,
            build_version=bound_build_version, release_id=release_id,
            snapshot_id=snapshot_id, phase=phase,
            release_binding_id=release_binding_id, request_id=exc.request_id,
        ) from exc
    require_open_delivery_window()
    deployment_url = f"{api_url.rstrip('/')}/repos/{repository}/pages/deployments"
    try:
        created = request_json(
            deployment_url,
            token=token,
            method="POST",
            payload={
                "artifact_id": int(artifact_id),
                "pages_build_version": bound_build_version,
                "oidc_token": oidc,
            },
        )
    except PagesDeploymentError as exc:
        if exc.request_outcome == "rejected":
            raise PagesDeploymentError(
                f"Pages deployment create was rejected ({exc.error_code}): {exc}",
                retryable=False,
                error_code=exc.error_code,
                request_outcome="rejected",
                artifact_id=artifact_id,
                artifact_digest=artifact_digest,
                manifest_sha256=manifest_sha256,
                artifact_manifest_sha256=artifact_manifest_sha256,
                build_version=bound_build_version,
                release_id=release_id,
                snapshot_id=snapshot_id,
                phase=phase,
                release_binding_id=release_binding_id,
                request_id=exc.request_id,
            ) from exc
        raise PagesDeploymentError(
            f"Pages deployment create result is unknown; refusing a duplicate create ({exc})",
            error_code=exc.error_code,
            request_outcome="unknown",
            artifact_id=artifact_id,
            artifact_digest=artifact_digest,
            manifest_sha256=manifest_sha256,
            artifact_manifest_sha256=artifact_manifest_sha256,
            build_version=bound_build_version,
            release_id=release_id,
            snapshot_id=snapshot_id,
            phase=phase,
            release_binding_id=release_binding_id,
            request_id=exc.request_id,
        ) from exc
    if not isinstance(created, dict):
        raise PagesDeploymentError("Pages deployment create response is invalid")
    deployment_id = str(created.get("id") or "").strip()
    status_url = str(created.get("status_url") or "").strip()
    page_url = str(created.get("page_url") or "").strip()
    if not deployment_id or not status_url or not page_url:
        raise PagesDeploymentError(
            "Pages deployment create response omitted its trusted identity",
            error_code="pages_create_identity_missing", request_outcome="unknown",
            artifact_id=artifact_id, artifact_digest=artifact_digest,
            manifest_sha256=manifest_sha256, artifact_manifest_sha256=artifact_manifest_sha256,
            build_version=bound_build_version,
            release_id=release_id, snapshot_id=snapshot_id, phase=phase,
            release_binding_id=release_binding_id,
        )
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", deployment_id):
        raise PagesDeploymentError(
            "Pages deployment create response returned an invalid deployment ID",
            error_code="pages_deployment_id_invalid", request_outcome="unknown",
            artifact_id=artifact_id, artifact_digest=artifact_digest,
            manifest_sha256=manifest_sha256, artifact_manifest_sha256=artifact_manifest_sha256,
            build_version=bound_build_version,
            release_id=release_id, snapshot_id=snapshot_id, phase=phase,
            release_binding_id=release_binding_id,
        )
    if not _status_url_route(
        status_url,
        api_url=api_url,
        repository=repository,
        deployment_id=deployment_id,
    ):
        shape = _safe_status_url_shape(
            status_url, api_url=api_url, repository=repository, deployment_id=deployment_id,
        )
        raise PagesDeploymentError(
            f"Pages deployment returned an unexpected status URL (shape: {shape})",
            error_code="pages_status_url_identity_mismatch",
            request_outcome="created",
            deployment_id=deployment_id,
            page_url=page_url,
            artifact_id=artifact_id,
            artifact_digest=artifact_digest,
            manifest_sha256=manifest_sha256,
            artifact_manifest_sha256=artifact_manifest_sha256,
            build_version=bound_build_version,
            release_id=release_id,
            snapshot_id=snapshot_id,
            phase=phase,
            status_url_shape=shape,
            release_binding_id=release_binding_id,
        )
    parsed_page = urlparse(page_url if "://" in page_url else f"https://{page_url}")
    if (
        parsed_page.scheme != "https"
        or not parsed_page.netloc
        or parsed_page.username is not None
        or parsed_page.password is not None
    ):
        raise PagesDeploymentError(
            "Pages deployment returned an invalid public page URL",
            error_code="pages_public_url_invalid", request_outcome="created",
            deployment_id=deployment_id, status_url=status_url,
            artifact_id=artifact_id, artifact_digest=artifact_digest,
            manifest_sha256=manifest_sha256, artifact_manifest_sha256=artifact_manifest_sha256,
            build_version=bound_build_version,
            release_id=release_id, snapshot_id=snapshot_id, phase=phase,
            release_binding_id=release_binding_id,
        )
    page_url = parsed_page.geturl()
    try:
        verified = verify_deployment(
            api_url=api_url,
            repository=repository,
            token=token,
            expected_build_version=bound_build_version,
            deployment_id=deployment_id,
            status_url=status_url,
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
            request_json=request_json,
            sleeper=sleeper,
            monotonic=monotonic,
        )
    except PagesDeploymentError as exc:
        raise PagesDeploymentError(
            str(exc),
            retryable=exc.retryable,
            error_code=exc.error_code,
            request_outcome="created",
            deployment_id=deployment_id,
            status_url=status_url,
            page_url=page_url,
            artifact_id=artifact_id,
            artifact_digest=artifact_digest,
            manifest_sha256=manifest_sha256,
            artifact_manifest_sha256=artifact_manifest_sha256,
            build_version=bound_build_version,
            release_id=release_id,
            snapshot_id=snapshot_id,
            phase=phase,
            recoverable=exc.recoverable or exc.retryable,
            release_binding_id=release_binding_id,
            request_id=exc.request_id,
        ) from exc
    return PagesDeployment(
        verified.deployment_id,
        verified.status,
        verified.build_version,
        verified.status_url,
        page_url,
        artifact_id,
        artifact_digest,
        manifest_sha256,
        release_id,
        snapshot_id,
        run_id,
        run_attempt,
        phase,
        artifact_manifest_sha256,
        release_binding_id,
        int(artifact_read_diagnostics.get("artifact_read_attempts") or 0),
        int(artifact_read_diagnostics.get("artifact_read_http_status") or 0),
        str(artifact_read_diagnostics.get("artifact_read_response_host") or ""),
        str(artifact_read_diagnostics.get("artifact_read_request_id") or ""),
    )


def _write_outputs(values: dict[str, Any]) -> None:
    lines = [
        f"{key}={str(value).lower() if isinstance(value, bool) else str(value).replace(chr(10), ' ').replace(chr(13), ' ')}"
        for key, value in values.items()
    ]
    destination = os.getenv("GITHUB_OUTPUT")
    if destination:
        with Path(destination).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    else:
        print("\n".join(lines))


def _write_binding(path: Path | None, value: dict[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def finalize_binding_public_observation(
    *, binding_path: Path, phase: str, gate_outcome: str, gate_allowed: bool,
    gate_status: str, expected_release_id: str = "", actual_release_id: str = "",
    expected_snapshot_id: str = "", actual_snapshot_id: str = "",
    http_status: str = "", attempts_json: str = "[]",
) -> dict[str, Any]:
    """Attach the public release-gate result to this exact deployment binding."""
    try:
        binding = json.loads(binding_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PagesDeploymentError(
            f"Pages deployment binding unavailable: {type(exc).__name__}",
            error_code="pages_deployment_binding_unavailable",
        ) from exc
    if (
        not isinstance(binding, dict)
        or binding.get("schema_version") != "pages-deployment-binding-v1"
        or not str(binding.get("repository") or "")
        or not re.fullmatch(r"[1-9][0-9]{0,19}", str(binding.get("workflow_run_id") or ""))
        or not isinstance(binding.get("workflow_run_attempt"), int)
        or binding.get("workflow_run_attempt", 0) <= 0
        or not re.fullmatch(r"[0-9a-f]{40,64}", str(binding.get("source_revision") or "").lower())
        or not str(binding.get("phase") or "")
        or str(binding.get("phase") or "") != str(phase or "")
    ):
        raise PagesDeploymentError(
            "Pages deployment binding identity is invalid",
            error_code="pages_deployment_binding_identity_invalid",
        )
    try:
        attempts = json.loads(attempts_json)
    except json.JSONDecodeError as exc:
        raise PagesDeploymentError(
            "Pages public observation attempts are invalid JSON",
            error_code="pages_public_observation_attempts_invalid",
        ) from exc
    if not isinstance(attempts, list) or len(attempts) > 24:
        raise PagesDeploymentError(
            "Pages public observation attempts exceed the contract",
            error_code="pages_public_observation_attempts_invalid",
        )
    safe_attempts: list[dict[str, Any]] = []
    allowed_attempt_fields = {
        "attempt", "at", "http_status", "expected_release_id", "actual_release_id",
        "expected_snapshot_id", "actual_snapshot_id", "error_category", "retryable",
        "superseded", "deployment_id",
    }
    for row in attempts:
        if not isinstance(row, dict):
            raise PagesDeploymentError(
                "Pages public observation attempt has an invalid shape",
                error_code="pages_public_observation_attempts_invalid",
            )
        safe_attempts.append({
            key: value if isinstance(value, (str, bool, int, float)) or value is None else "invalid"
            for key, value in row.items() if key in allowed_attempt_fields
        })
    outcome = str(gate_outcome or "not_run").casefold()
    status = str(gate_status or "not_run").casefold()
    allowed = bool(gate_allowed)
    if allowed and (
        outcome != "success"
        or not expected_release_id
        or not actual_release_id
        or not expected_snapshot_id
        or not actual_snapshot_id
        or actual_release_id != expected_release_id
        or actual_snapshot_id != expected_snapshot_id
    ):
        raise PagesDeploymentError(
            "Pages public release gate allowed a contradictory identity",
            error_code="pages_public_observation_identity_conflict",
        )
    observation_status = "verified" if allowed else "blocked" if outcome != "not_run" else "not_run"
    binding["public_observation"] = {
        "schema_version": "pages-public-observation-v1",
        "source": "release_gate",
        "status": observation_status,
        "gate_outcome": outcome,
        "gate_status": status,
        "allowed": allowed,
        "expected_release_id": str(expected_release_id or "")[:160],
        "actual_release_id": str(actual_release_id or "")[:160],
        "expected_snapshot_id": str(expected_snapshot_id or "")[:160],
        "actual_snapshot_id": str(actual_snapshot_id or "")[:160],
        "http_status": str(http_status or "")[:8],
        "attempts": safe_attempts,
        "observed_at": datetime.now(UTC).isoformat(),
    }
    _write_binding(binding_path, binding)
    return binding


def main() -> int:
    parser = argparse.ArgumentParser(description="Create and verify an identity-bound GitHub Pages deployment")
    parser.add_argument("--mode", choices=("derive-version", "deploy", "verify", "observe", "preflight"), required=True)
    parser.add_argument("--repository", default=os.getenv("GITHUB_REPOSITORY", ""))
    parser.add_argument("--api-url", default=os.getenv("GITHUB_API_URL", "https://api.github.com"))
    parser.add_argument("--token", default=os.getenv("GITHUB_TOKEN", ""))
    parser.add_argument("--source-revision", default=os.getenv("GITHUB_SHA", ""))
    parser.add_argument("--release-id", default=os.getenv("RELEASE_ID", ""))
    parser.add_argument("--manifest", type=Path, default=Path("site/data/release-manifest.json"))
    parser.add_argument("--phase", default=os.getenv("PAGES_DEPLOYMENT_PHASE", "release"))
    parser.add_argument("--run-attempt", type=int, default=int(os.getenv("GITHUB_RUN_ATTEMPT", "0") or "0"))
    parser.add_argument(
        "--binding-path",
        type=Path,
        default=Path(os.environ["PAGES_DEPLOYMENT_BINDING_PATH"]) if os.getenv("PAGES_DEPLOYMENT_BINDING_PATH") else None,
    )
    parser.add_argument(
        "--expected-build-version",
        default=os.getenv("PAGES_BUILD_VERSION", ""),
    )
    parser.add_argument("--deployment-id", default=os.getenv("PAGES_DEPLOYMENT_ID", ""))
    parser.add_argument("--status-url", default=os.getenv("PAGES_DEPLOYMENT_STATUS_URL", ""))
    parser.add_argument("--artifact-name", default=os.getenv("PAGES_ARTIFACT_NAME", "github-pages"))
    parser.add_argument("--expected-artifact-id", default=os.getenv("PAGES_ARTIFACT_ID", ""))
    parser.add_argument(
        "--artifact-read-timeout-seconds",
        type=float,
        default=float(os.getenv("PAGES_ARTIFACT_READ_TIMEOUT_SECONDS", "30") or "30"),
    )
    parser.add_argument(
        "--artifact-read-deadline-epoch",
        type=float,
        default=float(os.getenv("PAGES_ARTIFACT_READ_DEADLINE_EPOCH", "0") or "0"),
    )
    parser.add_argument("--run-id", default=os.getenv("GITHUB_RUN_ID", ""))
    parser.add_argument("--timeout-seconds", type=float, default=180.0)
    parser.add_argument("--gate-outcome", default=os.getenv("PAGES_GATE_OUTCOME", "not_run"))
    parser.add_argument("--gate-allowed", default=os.getenv("PAGES_GATE_ALLOWED", "false"))
    parser.add_argument("--gate-status", default=os.getenv("PAGES_GATE_STATUS", "not_run"))
    parser.add_argument("--expected-release-id", default=os.getenv("PAGES_GATE_EXPECTED_RELEASE_ID", ""))
    parser.add_argument("--actual-release-id", default=os.getenv("PAGES_GATE_ACTUAL_RELEASE_ID", ""))
    parser.add_argument("--expected-snapshot-id", default=os.getenv("PAGES_GATE_EXPECTED_SNAPSHOT_ID", ""))
    parser.add_argument("--actual-snapshot-id", default=os.getenv("PAGES_GATE_ACTUAL_SNAPSHOT_ID", ""))
    parser.add_argument("--gate-http-status", default=os.getenv("PAGES_GATE_HTTP_STATUS", ""))
    parser.add_argument("--gate-attempts", default=os.getenv("PAGES_GATE_ATTEMPTS", "[]"))
    args = parser.parse_args()
    if args.mode == "preflight":
        try:
            pages_site = inspect_pages_site(
                api_url=args.api_url,
                repository=args.repository,
                token=args.token,
                timeout_seconds=args.timeout_seconds,
            )
        except PagesDeploymentError as exc:
            status_match = re.search(r"pages_http_(\d{3})", exc.error_code)
            _write_outputs({
                "preflight_passed": False,
                "preflight_http_status": status_match.group(1) if status_match else "unknown",
                "preflight_error_code": exc.error_code,
                "pages_status": "unknown",
                "pages_build_type": "unknown",
                "pages_source_branch": "unknown",
                "pages_source_path": "unknown",
                "pages_html_url": "unknown",
            })
            return 1
        _write_outputs(pages_site)
        return 0
    if args.mode == "observe":
        try:
            binding = finalize_binding_public_observation(
                binding_path=args.binding_path,
                phase=args.phase,
                gate_outcome=args.gate_outcome,
                gate_allowed=args.gate_allowed.casefold() == "true",
                gate_status=args.gate_status,
                expected_release_id=args.expected_release_id,
                actual_release_id=args.actual_release_id,
                expected_snapshot_id=args.expected_snapshot_id,
                actual_snapshot_id=args.actual_snapshot_id,
                http_status=args.gate_http_status,
                attempts_json=args.gate_attempts,
            )
        except PagesDeploymentError as exc:
            _write_outputs({"observed": False, "error_code": exc.error_code, "error": str(exc)})
            return 1
        _write_outputs({
            "observed": True,
            "binding_schema": binding["schema_version"],
            "public_observation_status": binding["public_observation"]["status"],
        })
        return 0
    if args.mode == "derive-version":
        try:
            manifest, manifest_sha256 = _read_manifest_identity(args.manifest)
            release_id = str(args.release_id or manifest.get("release_id") or "")
            artifact_id = os.getenv("PAGES_ARTIFACT_ID", "")
            artifact_digest = os.getenv("PAGES_ARTIFACT_DIGEST", "")
            build_version = derive_build_version(
                source_revision=args.source_revision,
                release_id=release_id,
                snapshot_id=str(manifest.get("market_snapshot_id") or ""),
                run_id=args.run_id,
                run_attempt=args.run_attempt,
                phase=args.phase,
                manifest_sha256=manifest_sha256,
                artifact_id=artifact_id,
                artifact_digest=artifact_digest,
            )
            release_binding_id = derive_release_binding_id(
                source_revision=args.source_revision,
                release_id=release_id,
                snapshot_id=str(manifest.get("market_snapshot_id") or ""),
                run_id=args.run_id,
                run_attempt=args.run_attempt,
                phase=args.phase,
                manifest_sha256=manifest_sha256,
                artifact_id=artifact_id,
                artifact_digest=artifact_digest,
            )
        except PagesDeploymentError as exc:
            _write_outputs({"derived": False, "error": str(exc)})
            return 1
        _write_outputs({
            "derived": True,
            "pages_build_version": build_version,
            "release_binding_id": release_binding_id,
            "source_revision": args.source_revision.strip().lower(),
            "release_id": release_id,
            "snapshot_id": str(manifest.get("market_snapshot_id") or ""),
            "manifest_sha256": manifest_sha256,
            "artifact_id": artifact_id,
            "artifact_digest": artifact_digest,
            "phase": args.phase,
            "error": "",
        })
        return 0
    try:
        if args.mode == "deploy":
            deployment = create_deployment(
                api_url=args.api_url,
                repository=args.repository,
                token=args.token,
                run_id=args.run_id,
                artifact_name=args.artifact_name,
                source_revision=args.source_revision,
                build_version=args.expected_build_version,
                expected_artifact_id=args.expected_artifact_id,
                artifact_read_timeout_seconds=args.artifact_read_timeout_seconds,
                artifact_read_deadline_epoch=(args.artifact_read_deadline_epoch or None),
                manifest_path=args.manifest,
                run_attempt=args.run_attempt,
                phase=args.phase,
                oidc_request_url=os.getenv("ACTIONS_ID_TOKEN_REQUEST_URL", ""),
                oidc_request_token=os.getenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", ""),
                timeout_seconds=args.timeout_seconds,
            )
            _write_outputs({
                "available": True,
                "verified": True,
                "recoverable": False,
                "request_outcome": "created",
                "deployment_id": deployment.deployment_id,
                "deployment_status_url": deployment.status_url,
                "deployment_status_url_shape": _safe_status_url_shape(
                    deployment.status_url,
                    api_url=args.api_url,
                    repository=args.repository,
                    deployment_id=deployment.deployment_id,
                ),
                "deployment_status": deployment.status,
                "deployment_build_version": deployment.build_version,
                "release_binding_id": deployment.release_binding_id,
                "artifact_id": deployment.artifact_id,
                "artifact_digest": deployment.artifact_digest,
                "artifact_read_attempts": deployment.artifact_read_attempts,
                "artifact_read_http_status": deployment.artifact_read_http_status,
                "artifact_read_response_host": deployment.artifact_read_response_host or "unknown",
                "artifact_read_request_id": deployment.artifact_read_request_id,
                "manifest_sha256": deployment.manifest_sha256,
                "artifact_manifest_sha256": deployment.artifact_manifest_sha256,
                "artifact_manifest_match_status": _manifest_match_status(
                    deployment.manifest_sha256, deployment.artifact_manifest_sha256,
                ),
                "artifact_manifest_matches_frozen": _manifest_match_status(
                    deployment.manifest_sha256, deployment.artifact_manifest_sha256,
                ) == "verified_match",
                "release_id": deployment.release_id,
                "snapshot_id": deployment.snapshot_id,
                "deployment_phase": deployment.phase,
                "source_revision": args.source_revision.strip().lower(),
                "page_url": deployment.page_url,
                "workflow_run_id": args.run_id,
                "workflow_run_attempt": args.run_attempt,
                "error": "",
            })
            _write_binding(args.binding_path, {
                "schema_version": "pages-deployment-binding-v1",
                "repository": args.repository,
                "workflow_run_id": args.run_id,
                "workflow_run_attempt": args.run_attempt,
                "source_revision": args.source_revision.strip().lower(),
                "phase": deployment.phase,
                "artifact_id": deployment.artifact_id,
                "artifact_digest": deployment.artifact_digest,
                "manifest_sha256": deployment.manifest_sha256,
                "artifact_manifest_sha256": deployment.artifact_manifest_sha256,
                "artifact_manifest_match_status": _manifest_match_status(
                    deployment.manifest_sha256, deployment.artifact_manifest_sha256,
                ),
                "release_id": deployment.release_id,
                "snapshot_id": deployment.snapshot_id,
                "pages_build_version": deployment.build_version,
                "release_binding_id": deployment.release_binding_id,
                "request_outcome": "created",
                "deployment_id": deployment.deployment_id,
                "deployment_status": deployment.status,
                "public_observation": "pages_deployment_status_succeeded; content_release_gate_pending",
                "artifact_read_attempts": deployment.artifact_read_attempts,
                "artifact_read_http_status": deployment.artifact_read_http_status,
                "artifact_read_response_host": deployment.artifact_read_response_host,
                "artifact_read_request_id": deployment.artifact_read_request_id,
            })
            return 0
        deployment = verify_deployment(
            api_url=args.api_url,
            repository=args.repository,
            token=args.token,
            expected_build_version=args.expected_build_version,
            deployment_id=args.deployment_id,
            status_url=args.status_url,
            timeout_seconds=args.timeout_seconds,
        )
        _write_outputs({
            "verified": True,
            "recoverable": False,
            "request_outcome": "created",
            "deployment_id": deployment.deployment_id,
            "deployment_status": deployment.status,
            "deployment_build_version": deployment.build_version,
            "deployment_status_url": deployment.status_url,
            "deployment_status_url_shape": _safe_status_url_shape(
                deployment.status_url,
                api_url=args.api_url,
                repository=args.repository,
                deployment_id=deployment.deployment_id,
            ),
            "workflow_run_id": os.getenv("GITHUB_RUN_ID", ""),
            "error": "",
        })
    except PagesDeploymentError as exc:
        candidate_id = exc.deployment_id or (args.deployment_id if args.mode == "verify" else "")
        deployment_id = candidate_id if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", candidate_id) else ""
        status_url_for_shape = exc.status_url or (args.status_url if args.mode == "verify" else "")
        status_url_shape = exc.status_url_shape or _safe_status_url_shape(
            status_url_for_shape,
            api_url=args.api_url,
            repository=args.repository,
            deployment_id=deployment_id,
        )
        _write_outputs({
            "available": False,
            "verified": False,
            "recoverable": exc.recoverable,
            "request_outcome": exc.request_outcome,
            "deployment_id": deployment_id,
            "deployment_status_url": exc.status_url,
            "deployment_status_url_shape": status_url_shape,
            "page_url": exc.page_url,
            "artifact_id": exc.artifact_id,
            "deployment_status": "unknown",
            "deployment_build_version": exc.build_version,
            "release_binding_id": exc.release_binding_id,
            "request_id": exc.request_id,
            "artifact_read_attempts": exc.artifact_read_attempts,
            "artifact_read_http_status": exc.artifact_read_http_status,
            "artifact_read_response_host": exc.artifact_read_response_host or "unknown",
            "artifact_read_request_id": exc.artifact_read_request_id,
            "artifact_digest": exc.artifact_digest,
            "manifest_sha256": exc.manifest_sha256,
            "artifact_manifest_sha256": exc.artifact_manifest_sha256,
            "artifact_manifest_match_status": _manifest_match_status(
                exc.manifest_sha256, exc.artifact_manifest_sha256,
            ),
            "artifact_manifest_matches_frozen": _manifest_match_status(
                exc.manifest_sha256, exc.artifact_manifest_sha256,
            ) == "verified_match",
            "release_id": exc.release_id,
            "snapshot_id": exc.snapshot_id,
            "deployment_phase": exc.phase or args.phase,
            "error": str(exc),
            "error_code": exc.error_code,
        })
        if args.mode == "deploy":
            try:
                manifest, manifest_sha256 = _read_manifest_identity(args.manifest)
                release_id = str(manifest.get("release_id") or "")
                snapshot_id = str(manifest.get("market_snapshot_id") or "")
            except PagesDeploymentError:
                manifest_sha256, release_id, snapshot_id = "", "", ""
            _write_binding(args.binding_path, {
                "schema_version": "pages-deployment-binding-v1",
                "repository": args.repository,
                "workflow_run_id": args.run_id,
                "workflow_run_attempt": args.run_attempt,
                "source_revision": args.source_revision.strip().lower(),
                "phase": exc.phase or args.phase,
                "artifact_id": exc.artifact_id,
                "artifact_digest": exc.artifact_digest,
                "manifest_sha256": exc.manifest_sha256 or manifest_sha256,
                "artifact_manifest_sha256": exc.artifact_manifest_sha256,
                "artifact_manifest_match_status": _manifest_match_status(
                    exc.manifest_sha256 or manifest_sha256, exc.artifact_manifest_sha256,
                ),
                "release_id": exc.release_id or release_id,
                "snapshot_id": exc.snapshot_id or snapshot_id,
                "pages_build_version": exc.build_version,
                "release_binding_id": exc.release_binding_id,
                "request_id": exc.request_id,
                "artifact_read_attempts": exc.artifact_read_attempts,
                "artifact_read_http_status": exc.artifact_read_http_status,
                "artifact_read_response_host": exc.artifact_read_response_host or "unknown",
                "artifact_read_request_id": exc.artifact_read_request_id,
                "request_outcome": exc.request_outcome,
                "deployment_id": deployment_id,
                "deployment_status": "unknown",
                "public_observation": "not_observed",
                "error_code": exc.error_code,
            })
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
