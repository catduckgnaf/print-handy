"""The one Spoolman HTTP client. Every Spoolman call goes through here (#387).

Spoolman is filament bookkeeping. It must never be a dependency for slicing,
starting, pausing, resuming or finishing a print (#235 made the hardware
check warnings-only; #387 closes the paths that escaped it and makes the
rule structural). This module is the only place in Print Handy that opens
an HTTP connection to a Spoolman base URL:

- `request(...)` performs one call with a short timeout and raises
  `SpoolmanUnavailable` on ANY transport or HTTP error, after logging a
  WARNING. It is for callers that must distinguish "Spoolman answered" from
  "Spoolman did not answer" (operator commands, the slot-mapping workflow).
- `call(...)` and the resource helpers (`get_spool`, `list_spools`) are the
  best-effort form used by the print lifecycle: they return a default
  (None) when Spoolman is unavailable, so the caller continues on the
  recorded state and, where usage accounting is affected, records the usage
  as pending in the job record for later reconciliation.
- `health(...)` is the reachability probe for diagnostics; it never raises.

A contract test (tests/pipeline/test_spoolman_wrapper_contract.py) fails CI
if a Spoolman API path is ever combined with a direct HTTP transport
outside this module.

The base URL resolves through `printer_state.spoolman_url()` (settings
`services.spoolman_url`, or that printer's own roster entry; a URL left
in the hardware record is never read, #235) unless the caller passes
`base_url` — the runtime-side callers pass the base from their own
config, which is the same setting.
Moonraker's `/server/spoolman/spool_id` endpoint is a Moonraker call, not
a Spoolman call, and is not routed through here.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import copy
import fcntl
import json
import logging
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TIMEOUT = 5.0
READ_SCOPE_TTL = 120.0
DEFAULT_BATCH_WORKERS = 4
HEALTH_PATH = "/api/v1/health"
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
UNAVAILABLE_NOTICE = ("Spoolman unavailable; spool tracking skipped for this job and the print "
                      "continues. Check that the Spoolman service is running and that "
                      "services.spoolman_url points at it; the WARNING log line for this failure "
                      "carries the PH_SPOOLMAN_* reference marker.")

_notice_lock = threading.Lock()
_notice_shown = False
_active_scope: contextvars.ContextVar[_SpoolReadScope | None] = contextvars.ContextVar(
    "spoolman_read_scope", default=None)


class SpoolmanUnavailable(RuntimeError):
    """Spoolman did not answer: unreachable, timed out, or an HTTP error.

    The message is the underlying transport/HTTP error's message, so
    existing warning text built from it stays accurate (#235/#240).
    ``status`` carries the HTTP status when Spoolman answered with one
    (None for a timeout, a refused connection, or "not configured"), so
    callers can tell a 404 — no such record — from an outage (#839).
    ``unconfirmed`` is True when the request went out but no reply came
    back (a read timeout, a dropped connection): a write may have landed,
    so a caller must not blindly send it again.
    """

    def __init__(self, message: str = "", *, status: int | None = None, unconfirmed: bool = False):
        super().__init__(message)
        self.status = status
        self.unconfirmed = unconfirmed


def _resolve_base(base_url: str | None) -> str:
    if base_url is not None:
        return str(base_url).rstrip("/")
    from . import printer_state  # lazy: printer_state imports this module
    return printer_state.spoolman_url()


def request(method: str, path: str, body: Any = None, *,
            base_url: str | None = None, timeout: float | None = None) -> Any:
    """One Spoolman HTTP call. Returns the parsed JSON body on success.

    Raises SpoolmanUnavailable on any transport or HTTP error (a WARNING
    with the detail is logged first). Raises it too when no Spoolman URL
    is configured: "not configured" is an unavailability outcome, never a
    reason to fall back to some other transport.
    """
    base = _resolve_base(base_url)
    if not base:
        logger.warning("Spoolman %s %s skipped: services.spoolman_url is not configured",
                       method, path)
        raise SpoolmanUnavailable("Spoolman is not configured (services.spoolman_url)")
    sent = False
    try:
        # Construction is inside the protected block on purpose (P2-154): a
        # configured URL with a malformed authority (http://[::1) passes the
        # prefix-only settings validation, and urllib raises ValueError while
        # *building* the request — that is an unavailability outcome, not a
        # caller error, or a bad bookkeeping endpoint would abort slicing.
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json",
                                              "Accept": "application/json"})
        sent = True
        with urllib.request.urlopen(req, timeout=TIMEOUT if timeout is None else timeout) as resp:
            raw = resp.read().decode("utf-8") or "{}"
        return json.loads(raw)
    except Exception as exc:
        # #390: the warning carries the taxonomy marker so a support
        # conversation can start from one greppable string.
        from .. import diagnostics
        logger.warning("Spoolman %s %s failed: %s [%s]", method, path, exc,
                       diagnostics.marker("spoolman", diagnostics.classify(exc)))
        # urllib wraps every failure to connect or send in URLError (an
        # HTTPError is an answer); anything else after urlopen was called
        # (a read timeout, a reset while waiting) left the request unanswered.
        raise SpoolmanUnavailable(str(exc) or type(exc).__name__,
                                  status=getattr(exc, 'code', None),
                                  unconfirmed=sent and not isinstance(exc, urllib.error.URLError)) from exc
    finally:
        if sent and str(method).upper() not in _READ_METHODS:
            # A write can change what a later read returns, and an unanswered
            # one may still have landed: the active read scope forgets this
            # base URL's spool records, so the next read asks Spoolman (#2169).
            _forget_spool_reads(base)


def call(method: str, path: str, body: Any = None, *,
         base_url: str | None = None, timeout: float | None = None,
         default: Any = None) -> Any:
    """Best-effort `request`: returns `default` when Spoolman is unavailable."""
    try:
        return request(method, path, body, base_url=base_url, timeout=timeout)
    except SpoolmanUnavailable:
        return default


class _SpoolReadScope:
    """Short-TTL memoization and base-URL circuit breaker for one intake or slice (#2169).

    Optional ``cache_file`` shares cached spool records, tripped base URLs,
    and one-time notice state between an intake process and its heavy_worker
    slice/verify child processes via a sibling fcntl lock file.
    """

    def __init__(self, *, cache_file: Path | None = None, ttl: float = READ_SCOPE_TTL, clock=time.time):
        self.cache_file = Path(cache_file) if cache_file is not None else None
        self.ttl = float(ttl)
        self.clock = clock
        self._lock = threading.Lock()
        self._batch_lock = threading.Lock()
        self._spools: dict[tuple[str, int], tuple[float, dict[str, Any] | None]] = {}
        self._tripped: dict[str, tuple[float, str]] = {}
        self._inflight: dict[tuple[str, int], threading.Event] = {}
        # Base URL -> time of the last write to it: records read at or before
        # that time are never served, in this process or one sharing the file.
        self._dropped: dict[str, float] = {}
        self._notice_shown = False
        # (inode, mtime_ns, size) of the shared file when this scope last read
        # or wrote it; a different one means another process wrote since.
        self._seen_signature: tuple[int, int, int] | None = None
        # Set when the scope is exited. A thread or task that still holds the
        # scope then reads Spoolman directly and writes no cache file.
        self.closed = False

    def _lock_path(self) -> Path | None:
        return None if self.cache_file is None else Path(f"{self.cache_file}.lock")

    def _fetch_lock_path(self) -> Path | None:
        return None if self.cache_file is None else Path(f"{self.cache_file}.fetch.lock")

    @contextlib.contextmanager
    def _file_flock(self, lock_path: Path | None):
        if lock_path is None:
            yield
            return
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    @contextlib.contextmanager
    def _fetch_lock(self):
        with self._batch_lock:
            with self._file_flock(None if self.closed else self._fetch_lock_path()):
                yield

    def _read_disk_locked(self, now: float) -> dict[str, Any]:
        if self.cache_file is None or not self.cache_file.exists():
            return {}
        try:
            raw = json.loads(self.cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.debug("Spoolman scope cache read failed (%s): %s", self.cache_file, exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, Any] = {"spools": {}, "tripped": {}, "dropped": {},
                               "notice_shown": bool(raw.get("notice_shown"))}
        for base, ts in (raw.get("dropped") or {}).items():
            if isinstance(ts, (int, float)) and not isinstance(ts, bool) and now - float(ts) <= self.ttl:
                out["dropped"][str(base)] = float(ts)
        for k, entry in (raw.get("spools") or {}).items():
            if not isinstance(entry, dict) or "\n" not in str(k):
                continue
            ts = entry.get("ts")
            if not isinstance(ts, (int, float)) or now - float(ts) > self.ttl:
                continue
            base, _, sid_text = str(k).partition("\n")
            try:
                sid = int(sid_text)
            except ValueError:
                continue
            rec = entry.get("record")
            if rec is None or isinstance(rec, dict):
                out["spools"][(base, sid)] = (float(ts), copy.deepcopy(rec))
        for base, entry in (raw.get("tripped") or {}).items():
            if not isinstance(entry, dict):
                continue
            ts = entry.get("ts")
            if not isinstance(ts, (int, float)) or now - float(ts) > self.ttl:
                continue
            out["tripped"][str(base)] = (float(ts), str(entry.get("reason") or ""))
        return out

    def _file_signature(self) -> tuple[int, int, int] | None:
        """Identity of the cache file as it stands: every write replaces it with a new inode."""
        if self.cache_file is None:
            return None
        try:
            st = os.stat(self.cache_file)
        except OSError:
            return None
        return st.st_ino, st.st_mtime_ns, st.st_size

    def _file_changed(self) -> bool:
        """True when another process wrote the shared file since this scope last read or wrote it."""
        if self.cache_file is None or self.closed:
            return False
        return self._file_signature() != self._seen_signature

    def _merge_from_disk_locked(self, now: float) -> None:
        # Taken before the read, under the file lock: a write after this point
        # changes the signature and is merged at the next lookup.
        self._seen_signature = self._file_signature()
        disk = self._read_disk_locked(now)
        if not disk:
            return
        for base, ts in disk["dropped"].items():
            if ts > self._dropped.get(base, float("-inf")):
                self._dropped[base] = ts
        for key, (ts, rec) in disk["spools"].items():
            existing = self._spools.get(key)
            if existing is None or ts > existing[0]:
                self._spools[key] = (ts, rec)
        self._apply_dropped_locked()
        for base, (ts, reason) in disk["tripped"].items():
            existing = self._tripped.get(base)
            if existing is None or ts > existing[0]:
                self._tripped[base] = (ts, reason)
        if disk.get("notice_shown"):
            self._notice_shown = True

    def _apply_dropped_locked(self) -> None:
        if self._dropped:
            self._spools = {key: entry for key, entry in self._spools.items()
                            if entry[0] > self._dropped.get(key[0], float("-inf"))}

    def _sync_from_file(self, now: float) -> None:
        if self.cache_file is None or self.closed:
            return
        try:
            with self._file_flock(self._lock_path()):
                self._merge_from_disk_locked(now)
        except OSError as exc:
            logger.debug("Spoolman scope cache sync failed (%s): %s", self.cache_file, exc)

    def _persist_locked(self, now: float, *, reset_notice: bool = False) -> None:
        if self.cache_file is None or self.closed:
            return
        try:
            with self._file_flock(self._lock_path()):
                if not reset_notice:
                    self._merge_from_disk_locked(now)
                self._write_file_locked(now)
        except OSError as exc:
            logger.debug("Spoolman scope cache write failed (%s): %s", self.cache_file, exc)

    def _write_file_locked(self, now: float) -> None:
        """Write the cache file. The caller holds the file lock and has merged what it wants kept."""
        self._spools = {k: v for k, v in self._spools.items() if now - v[0] <= self.ttl}
        self._tripped = {k: v for k, v in self._tripped.items() if now - v[0] <= self.ttl}
        self._dropped = {k: v for k, v in self._dropped.items() if now - v <= self.ttl}
        payload = {
            "spools": {
                f"{base}\n{sid}": {"ts": ts, "record": rec}
                for (base, sid), (ts, rec) in self._spools.items()
            },
            "tripped": {
                base: {"ts": ts, "reason": reason}
                for base, (ts, reason) in self._tripped.items()
            },
            "dropped": dict(self._dropped),
            "notice_shown": bool(self._notice_shown),
        }
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{self.cache_file.name}.", dir=str(self.cache_file.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp_name, self.cache_file)
            self._seen_signature = self._file_signature()
        except OSError:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def get_cached(self, base: str, spool_id: int) -> tuple[bool, dict[str, Any] | None]:
        now = float(self.clock())
        key = (base, int(spool_id))
        with self._lock:
            # A local hit is served only while the shared file is the one this
            # scope last saw: a worker's write (or fresher read) since then is
            # merged first, so a dropped or replaced record is never served
            # stale (#2178 review). One stat() per hit; the file is read only
            # when it changed.
            synced = self._file_changed()
            if synced:
                self._sync_from_file(now)
            entry = self._spools.get(key)
            if entry is not None and now - entry[0] <= self.ttl:
                return True, copy.deepcopy(entry[1])
            if not synced:
                self._sync_from_file(now)
                entry = self._spools.get(key)
                if entry is not None and now - entry[0] <= self.ttl:
                    return True, copy.deepcopy(entry[1])
            return False, None

    def store(self, base: str, spool_id: int, record: dict[str, Any] | None, *,
              asked_at: float | None = None) -> None:
        """Keep one answer. ``asked_at`` is when its request went out: a record is as old as its
        request, so one asked for before a write finished is dropped with the others."""
        now = float(self.clock())
        key = (base, int(spool_id))
        with self._lock:
            if self.closed:
                return
            self._spools[key] = (now if asked_at is None else min(now, float(asked_at)), copy.deepcopy(record))
            self._apply_dropped_locked()
            self._persist_locked(now)

    def forget_spools(self, base: str) -> None:
        """Drop every cached spool record of ``base``: a write to it just went out."""
        now = float(self.clock())
        with self._lock:
            if self.closed:
                return
            self._dropped[base] = max(now, self._dropped.get(base, float("-inf")))
            self._apply_dropped_locked()
            self._persist_locked(now)

    def is_tripped(self, base: str) -> str | None:
        now = float(self.clock())
        with self._lock:
            entry = self._tripped.get(base)
            if entry is not None and now - entry[0] <= self.ttl:
                return entry[1]
            self._sync_from_file(now)
            entry = self._tripped.get(base)
            if entry is not None and now - entry[0] <= self.ttl:
                return entry[1]
            return None

    def trip(self, base: str, reason: str) -> None:
        now = float(self.clock())
        with self._lock:
            self._tripped[base] = (now, str(reason))
            self._persist_locked(now)

    def claim_notice(self) -> bool:
        now = float(self.clock())
        with self._lock:
            if self.cache_file is None or self.closed:
                if self._notice_shown:
                    return False
                self._notice_shown = True
                return True
            # The check and the recorded claim share one file lock, so an intake
            # and its worker that meet the outage together cannot both claim it.
            claimed = False
            try:
                with self._file_flock(self._lock_path()):
                    self._merge_from_disk_locked(now)
                    if self._notice_shown:
                        return False
                    self._notice_shown = claimed = True
                    self._write_file_locked(now)
                    return True
            except OSError as exc:
                logger.debug("Spoolman scope notice claim not recorded (%s): %s", self.cache_file, exc)
                if claimed or not self._notice_shown:
                    self._notice_shown = True
                    return True
                return False

    def reset_notice(self) -> None:
        now = float(self.clock())
        with self._lock:
            self._notice_shown = False
            if self.cache_file is not None and self.cache_file.exists():
                self._persist_locked(now, reset_notice=True)

    def close(self) -> None:
        """Stop serving and persisting: the scope's intake or slice is over."""
        with self._lock:
            self.closed = True
            self._spools.clear()
            self._tripped.clear()
            self._dropped.clear()

    def cleanup_files(self) -> None:
        for path in (self.cache_file, self._lock_path(), self._fetch_lock_path()):
            if path is None:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("Spoolman scope cleanup failed (%s): %s", path, exc)


def _current_scope() -> _SpoolReadScope | None:
    """The active read scope, or None once it was exited (a copied context can still hold it)."""
    scope = _active_scope.get()
    return None if scope is None or scope.closed else scope


def _forget_spool_reads(base: str) -> None:
    scope = _current_scope()
    if scope is not None and base:
        scope.forget_spools(base)


def enter_read_scope(*, cache_file: str | Path | None = None,
                     ttl: float = READ_SCOPE_TTL, clock=time.time) -> tuple[Any, bool]:
    """Activate a Spoolman read memoization scope if one is not already active (#2169).

    Nested callers without a different ``cache_file`` reuse the enclosing intake
    scope so cached records and circuit-breaker state survive across steps.
    """
    current = _current_scope()
    target = Path(cache_file) if cache_file is not None else None
    if current is not None and (target is None or target == current.cache_file):
        return None, False
    scope = _SpoolReadScope(cache_file=target, ttl=ttl, clock=clock)
    return _active_scope.set(scope), True


def exit_read_scope(handle: tuple[Any, bool] | None, *, cleanup: bool = False) -> None:
    """Exit a scope opened by ``enter_read_scope`` and optionally remove its backing files."""
    if not handle:
        return
    token, owned = handle
    if not owned or token is None:
        return
    scope = _active_scope.get()
    _active_scope.reset(token)
    if scope is not None:
        # Tasks and threads started inside the scope keep a copy of its
        # context; closing it here is what ends the memo for them too.
        scope.close()
        if cleanup:
            scope.cleanup_files()


@contextlib.contextmanager
def read_scope(*, cache_file: str | Path | None = None, ttl: float = READ_SCOPE_TTL,
               clock=time.time, cleanup: bool = False):
    """Context manager around ``enter_read_scope`` / ``exit_read_scope`` (#2169)."""
    handle = enter_read_scope(cache_file=cache_file, ttl=ttl, clock=clock)
    try:
        yield _current_scope()
    finally:
        exit_read_scope(handle, cleanup=cleanup)


def active_scope_file() -> str | None:
    """Path of the active cross-process Spoolman scope file, or None."""
    scope = _current_scope()
    if scope is None or scope.cache_file is None:
        return None
    return str(scope.cache_file)


def is_base_tripped(base_url: str | None = None) -> bool:
    """True when the active read scope has tripped the resolved base URL (#2169)."""
    scope = _current_scope()
    if scope is None:
        return False
    base = _resolve_base(base_url)
    return bool(base and scope.is_tripped(base) is not None)


def _fetch_spool_in_scope(scope: _SpoolReadScope, base: str, sid: int,
                          timeout: float | None = None) -> dict[str, Any] | None:
    """Fetch one spool record under an active scope with in-process single-flight dedupe."""
    found, cached = scope.get_cached(base, sid)
    if found:
        return cached
    if scope.is_tripped(base) is not None:
        logger.debug("Spoolman GET /api/v1/spool/%s skipped: circuit open for %s", sid, base)
        return None
    key = (base, sid)
    with scope._lock:
        event = scope._inflight.get(key)
        leader = event is None
        if leader:
            event = threading.Event()
            scope._inflight[key] = event
    if not leader:
        event.wait()
        _, cached = scope.get_cached(base, sid)
        return cached
    try:
        asked_at = float(scope.clock())
        try:
            result = request("GET", f"/api/v1/spool/{sid}", base_url=base, timeout=timeout)
        except SpoolmanUnavailable as exc:
            if exc.status is None:
                scope.trip(base, str(exc))
            elif exc.status == 404:
                scope.store(base, sid, None, asked_at=asked_at)
            return None
        record = result if isinstance(result, dict) else None
        scope.store(base, sid, record, asked_at=asked_at)
        return copy.deepcopy(record)
    finally:
        with scope._lock:
            done = scope._inflight.pop(key, None)
        if done is not None:
            done.set()


def get_spool(spool_id: int, *, base_url: str | None = None,
              timeout: float | None = None) -> dict[str, Any] | None:
    """One spool record, or None when Spoolman is unavailable or has no such record shape."""
    sid = int(spool_id)
    scope = _current_scope()
    if scope is None:
        result = call("GET", f"/api/v1/spool/{sid}", base_url=base_url, timeout=timeout)
        return result if isinstance(result, dict) else None
    base = _resolve_base(base_url)
    if not base:
        result = call("GET", f"/api/v1/spool/{sid}", base_url=base_url, timeout=timeout)
        return result if isinstance(result, dict) else None
    found, cached = scope.get_cached(base, sid)
    if found:
        return cached
    if scope.is_tripped(base) is not None:
        logger.debug("Spoolman GET /api/v1/spool/%s skipped: circuit open for %s", sid, base)
        return None
    with scope._fetch_lock():
        return _fetch_spool_in_scope(scope, base, sid, timeout)


_orig_get_spool = get_spool


def get_spools(spool_ids, *, base_url: str | None = None, timeout: float | None = None,
               max_workers: int = DEFAULT_BATCH_WORKERS) -> dict[int, dict[str, Any] | None]:
    """Fetch multiple spool records concurrently, sharing any active read scope (#2169)."""
    unique_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in spool_ids or ():
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0 and raw_id not in seen:
            seen.add(raw_id)
            unique_ids.append(raw_id)
    if not unique_ids:
        return {}
    base = _resolve_base(base_url)
    if not base:
        return {sid: None for sid in unique_ids}
    scope = _current_scope()
    if get_spool is not _orig_get_spool or scope is None:
        if len(unique_ids) == 1:
            sid = unique_ids[0]
            return {sid: get_spool(sid, base_url=base, timeout=timeout)}
        results: dict[int, dict[str, Any] | None] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(unique_ids))) as pool:
            futures = {pool.submit(get_spool, sid, base_url=base, timeout=timeout): sid for sid in unique_ids}
            for fut, sid in futures.items():
                results[sid] = fut.result()
        return results

    results = {}
    missing: list[int] = []
    for sid in unique_ids:
        found, cached = scope.get_cached(base, sid)
        if found:
            results[sid] = cached
        elif scope.is_tripped(base) is not None:
            logger.debug("Spoolman GET /api/v1/spool/%s skipped: circuit open for %s", sid, base)
            results[sid] = None
        else:
            missing.append(sid)
    if not missing:
        return results
    with scope._fetch_lock():
        pending: list[int] = []
        for sid in missing:
            found, cached = scope.get_cached(base, sid)
            if found:
                results[sid] = cached
            elif scope.is_tripped(base) is not None:
                logger.debug("Spoolman GET /api/v1/spool/%s skipped: circuit open for %s", sid, base)
                results[sid] = None
            else:
                pending.append(sid)
        if len(pending) == 1:
            sid = pending[0]
            results[sid] = _fetch_spool_in_scope(scope, base, sid, timeout)
        elif pending:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(pending))) as pool:
                futures = {pool.submit(_fetch_spool_in_scope, scope, base, sid, timeout): sid for sid in pending}
                for fut, sid in futures.items():
                    results[sid] = fut.result()
    return results


def list_spools(*, base_url: str | None = None, timeout: float | None = None,
                allow_archived: bool = False) -> list[Any] | None:
    """Spool records (archived ones only with allow_archived), or None when Spoolman is unavailable."""
    path = "/api/v1/spool?allow_archived=true" if allow_archived else "/api/v1/spool"
    result = call("GET", path, base_url=base_url, timeout=timeout)
    return result if isinstance(result, list) else None


def get_filament(filament_id: int, *, base_url: str | None = None,
                 timeout: float | None = None) -> dict[str, Any] | None:
    """One filament record, or None when Spoolman is unavailable or has no such record shape."""
    result = call("GET", f"/api/v1/filament/{int(filament_id)}", base_url=base_url, timeout=timeout)
    return result if isinstance(result, dict) else None


def list_filaments(*, base_url: str | None = None, timeout: float | None = None) -> list[Any] | None:
    """Filament records, or None when Spoolman is unavailable (#1536: outside Spoolman reads)."""
    result = call("GET", "/api/v1/filament", base_url=base_url, timeout=timeout)
    return result if isinstance(result, list) else None


def get_vendor(vendor_id: int, *, base_url: str | None = None,
               timeout: float | None = None) -> dict[str, Any] | None:
    """One vendor record, or None when Spoolman is unavailable or has no such record shape."""
    result = call("GET", f"/api/v1/vendor/{int(vendor_id)}", base_url=base_url, timeout=timeout)
    return result if isinstance(result, dict) else None


def list_vendors(*, base_url: str | None = None, timeout: float | None = None) -> list[Any] | None:
    """Vendor records, or None when Spoolman is unavailable (#1536: outside Spoolman reads)."""
    result = call("GET", "/api/v1/vendor", base_url=base_url, timeout=timeout)
    return result if isinstance(result, list) else None


def health(*, base_url: str | None = None, timeout: float | None = None) -> tuple[bool, str]:
    """(ok, detail) for one Spoolman base URL's /api/v1/health. Never raises.

    The detail strings match the long-standing diagnostics format:
    "HTTP <status>" for an answer, "<ErrorType>: <message>" for a failure.
    """
    base = _resolve_base(base_url)
    if not base:
        return False, "Spoolman is not configured (services.spoolman_url)"
    try:
        with urllib.request.urlopen(base + HEALTH_PATH,
                                    timeout=TIMEOUT if timeout is None else timeout) as response:
            return response.status == 200, f"HTTP {response.status}"
    except Exception as exc:  # a down service is data, not a caller error
        return False, f"{type(exc).__name__}: {exc}"


def note_unavailable_once(printer=print) -> bool:
    """Emit UNAVAILABLE_NOTICE once per active intake scope (or per process); True when emitted.

    Slicing and print start can each attempt several Spoolman calls; the
    user gets the one line from #387, not one line per attempt. The detail
    of every failure is in the WARNING log.
    """
    scope = _current_scope()
    if scope is not None:
        if not scope.claim_notice():
            return False
        printer(UNAVAILABLE_NOTICE, flush=True)
        return True
    global _notice_shown
    with _notice_lock:
        if _notice_shown:
            return False
        _notice_shown = True
    printer(UNAVAILABLE_NOTICE, flush=True)
    return True


def reset_notice() -> None:
    """Forget that the notice was shown (tests; a fresh job in a long-lived process)."""
    global _notice_shown
    with _notice_lock:
        _notice_shown = False
    scope = _current_scope()
    if scope is not None:
        scope.reset_notice()
