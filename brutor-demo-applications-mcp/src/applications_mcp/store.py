"""JSON file store for applications.

One file, `applications.json`, holds every application plus the generator counters.
Writes are atomic (write to a temporary file in the same directory, then `os.replace`)
and every read-modify-write runs under a re-entrant lock so the generator thread and
the request handlers never interleave. A change that could not be written is dropped
from memory too, so the store never shows what the file does not hold.

A file that cannot be parsed is renamed to `applications.json.damaged-<UTC time>`
before anything is written, so it can still be repaired by hand.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("applications_mcp.store")

STORE_VERSION = 2
FILE_NAME = "applications.json"


def resolve_data_dir(preferred: str | None = None) -> Path:
    """Pick the data directory.

    `DATA_DIR` (default `/data`) is used when it exists or can be created and is
    writable. Otherwise fall back to `./data` relative to the working directory, which
    is what happens when the server runs on a developer machine without a `/data`
    volume.
    """
    candidates = [preferred or os.environ.get("DATA_DIR") or "/data", "./data"]
    for candidate in candidates:
        path = Path(candidate)
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return path.resolve()
        except OSError as exc:
            log.warning("data dir %s not writable (%s), trying next", path, exc)
    raise RuntimeError("no writable data directory found (tried DATA_DIR and ./data)")


def _empty_state() -> dict[str, Any]:
    return {
        "version": STORE_VERSION,
        "generator": {"seq": 0, "batches": 0, "seed": None},
        "applications": {},
    }


class Store:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / FILE_NAME
        self._lock = threading.RLock()
        self._mtime_ns: int | None = None
        self._state: dict[str, Any] = self._load()

    # ---- persistence -------------------------------------------------------------------

    def _stat_mtime_ns(self) -> int | None:
        try:
            return self.path.stat().st_mtime_ns
        except OSError:
            return None

    def _load(self, current: dict[str, Any] | None = None) -> dict[str, Any]:
        """The state in the file. `current` is what a running store already holds: it is
        kept when the file turns out to be damaged. A file that exists but cannot be
        opened raises OSError: its content may be fine, so it is neither replaced nor
        taken for an empty store."""
        mtime_ns = self._stat_mtime_ns()
        base = _empty_state()
        if mtime_ns is not None:
            try:
                with self.path.open("r", encoding="utf-8") as fh:
                    state = json.load(fh)
                base["generator"].update(state.get("generator") or {})
                base["applications"] = dict(state.get("applications") or {})
            except (ValueError, TypeError, AttributeError) as exc:  # not JSON, or not a store
                self._set_aside(exc)
                mtime_ns = None
                base = current if current is not None else _empty_state()
        self._mtime_ns = mtime_ns
        return base

    def _set_aside(self, reason: Exception) -> None:
        """Rename a damaged file, so the next write does not replace it."""
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        damaged = self.path.with_name(f"{self.path.name}.damaged-{stamp}")
        os.replace(self.path, damaged)
        log.error("%s is damaged (%s); kept as %s", self.path, reason, damaged.name)

    def _write(self, state: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        self._mtime_ns = self._stat_mtime_ns()

    def _refresh(self) -> None:
        """Reload if another process (the `generate` CLI) rewrote the file."""
        if self._stat_mtime_ns() != self._mtime_ns:
            self._state = self._load(current=self._state)

    # ---- access ------------------------------------------------------------------------

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def mutate(self, fn: Callable[[dict[str, Any]], Any]) -> Any:
        """Run `fn(state)` under the lock and persist it. The change is kept only once it
        is written: when `fn` or the write fails, the store stays as it was."""
        with self._lock:
            self._refresh()
            state = copy.deepcopy(self._state)
            result = fn(state)
            self._write(state)
            self._state = state
            return result

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._refresh()
            return json.loads(json.dumps(self._state))

    def get(self, application_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._refresh()
            record = self._state["applications"].get(application_id)
            return json.loads(json.dumps(record)) if record is not None else None

    def all_applications(self) -> list[dict[str, Any]]:
        with self._lock:
            self._refresh()
            return [json.loads(json.dumps(r)) for r in self._state["applications"].values()]

    def count(self) -> int:
        with self._lock:
            self._refresh()
            return len(self._state["applications"])

    def generator_state(self) -> dict[str, Any]:
        with self._lock:
            self._refresh()
            return dict(self._state["generator"])
