"""Capture bounded, payload-free phase checkpoints from the prepare child."""

import os
import time

TIMING_ENV = "PRSTK_PREPARE_TIMING"
_PREFIX = "prstk-prepare-phase"
_PHASES = frozenset({
    "snapshot_start", "market_quotes", "official_market_feeds", "official_events",
    "risk_feeds", "news_feeds", "secondary_market_feeds", "snapshot_event_projection",
    "snapshot_assembly", "snapshot_observation", "external_observations",
    "external_projection_validation", "briefing_generation", "delivery_decision",
    "snapshot_write", "snapshot_written",
})


def mark_prepare_phase(phase: str) -> None:
    if os.environ.get(TIMING_ENV) == "1" and phase in _PHASES:
        print(f"{_PREFIX} {phase} {time.monotonic_ns() // 1_000_000}", flush=True)


def read_prepare_phases(output: str | bytes | None) -> list[dict[str, str | int]]:
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    checkpoints: list[dict[str, str | int]] = []
    start_ms: int | None = None
    last_ms = 0
    seen: set[str] = set()
    for line in (output or "").splitlines():
        prefix, _, fields = line.partition(" ")
        if prefix != _PREFIX:
            continue
        phase, _, timestamp = fields.partition(" ")
        if phase not in _PHASES or phase in seen or not 1 <= len(timestamp) <= 16:
            continue
        if not timestamp.isascii() or not timestamp.isdecimal():
            continue
        timestamp_ms = int(timestamp)
        if timestamp_ms < last_ms:
            continue
        if start_ms is None:
            if phase != "snapshot_start":
                continue
            start_ms = timestamp_ms
        seen.add(phase)
        last_ms = timestamp_ms
        checkpoints.append({"phase": phase, "elapsed_ms": timestamp_ms - start_ms})
    return checkpoints
