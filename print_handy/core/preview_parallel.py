"""When the two preview slices (without and with supports) may run at the same time (#1779, #2166).

Parallel previews are enabled by default when the host has room for two slicer runs
and a slicer that tolerates them: ``[slicer] parallel_preview`` is not ``false``,
``os.cpu_count()`` is known and at least ``MIN_CPUS``, the container's CPU quota (when
one is set) is not below that, available host/cgroup memory (when known) is at least
``MIN_MEMORY_GIB``, and the Orca command is not a Flatpak (concurrent Flatpak Orca runs
collide, exit 243). Anything else slices one run at a time. ``MAX_SLICER_RUNS`` is the
most slicer steps ever running at once across every intake: the slicer lane takes its
slot count from ``slicer_slots()``.
"""
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

MIN_CPUS = 4
MIN_MEMORY_GIB = 4.0
MAX_SLICER_RUNS = 2
_GIB = 1024 ** 3


def _memory_limit_gib():
    """Return the effective host/container memory limit in GiB, or None if unavailable."""
    candidates = []
    for path in (
        Path('/sys/fs/cgroup/memory.max'),
        Path('/sys/fs/cgroup/memory/memory.limit_in_bytes'),
    ):
        try:
            raw = path.read_text(encoding='utf-8').strip()
        except OSError as exc:
            logger.debug('could not read cgroup memory limit %s: %s', path, exc)
            continue
        if not raw or raw == 'max':
            continue
        try:
            limit_bytes = int(raw)
        except ValueError as exc:
            logger.debug('invalid cgroup memory limit %r in %s: %s', raw, path, exc)
            continue
        # Kernel reports ~2**63-4096 when unlimited in cgroup v1.
        if 0 < limit_bytes < (1 << 60):
            candidates.append(limit_bytes / _GIB)
    meminfo = Path('/proc/meminfo')
    try:
        for line in meminfo.read_text(encoding='utf-8').splitlines():
            if line.startswith('MemTotal:'):
                kb = int(line.split()[1])
                if kb > 0:
                    candidates.append((kb * 1024) / _GIB)
                break
    except (OSError, ValueError, IndexError) as exc:
        logger.debug('could not read /proc/meminfo: %s', exc)
    return min(candidates) if candidates else None


def _orca_command(cfg):
    override = os.environ.get('PRINT_HANDY_ORCA_CMD')
    if override:
        return [override]
    return list(((cfg.get('orca') or {}).get('command')) or [])


def host_has_room(cpu_count='unset', budget='unset', mem_gib='unset'):
    """True when the CPUs, the CPU quota and the memory allow two heavy steps at once."""
    from . import resources
    cpus = os.cpu_count() if cpu_count == 'unset' else cpu_count
    if not isinstance(cpus, int) or cpus < MIN_CPUS:
        return False  # unknown or small host: serial
    limit = resources.thread_budget() if budget == 'unset' else budget
    if limit is not None and limit < MIN_CPUS:
        return False
    mem = _memory_limit_gib() if mem_gib == 'unset' else mem_gib
    return mem is None or mem >= MIN_MEMORY_GIB


def enabled(cpu_count='unset', cfg=None, budget='unset', mem_gib='unset'):
    """True when this host runs the two preview slices concurrently."""
    from .. import settings
    cfg = settings.current() if cfg is None else cfg
    if (cfg.get('slicer') or {}).get('parallel_preview', True) is not True:
        return False
    if not host_has_room(cpu_count, budget, mem_gib):
        return False
    command = _orca_command(cfg)
    return not (command and Path(command[0]).name == 'flatpak')


def slicer_slots():
    """Slicer runs allowed at once: 2 when previews run in parallel, otherwise 1."""
    try:
        return MAX_SLICER_RUNS if enabled() else 1
    except Exception:  # noqa: BLE001 - an unreadable setting keeps the safe serial lane
        logger.warning('parallel_preview setting unreadable; using one slicer run', exc_info=True)
        return 1
