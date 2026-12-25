"""Intake work that runs off the chat loop: the heavy-step child process, its log forwarding,
the background slice wait and the prefetch.
"""
import asyncio, contextlib, contextvars, hashlib, inspect, json, logging, os, re, shutil, sys, tempfile, time
from pathlib import Path

from .. import logs, settings
from ..core import owned_worker

logger = logging.getLogger(__name__)


_OFFLOAD = {('jobs.audit', 'audit'), ('jobs.slice', 'slice_job'), ('support_clearance', 'safe_analyze'),
            ('source_colors', 'inventory'),
            ('orca_adapter', 'orca_plate_capacity'), ('orca_adapter', 'fit_options'),
            ('orca_adapter', 'largest_fitting_fraction'), ('orca_adapter', 'measure_support_footprint'),
            ('jobs.slice', 'per_part_fit_options'), ('plate_merge', 'full_size_split_possible'),
            ('geometry_layout', 'inspect_geometry'), ('geometry_layout', 'arrange_and_export'),
            ('geometry_layout', 'probe_single_plate_rearrange'), ('jobs.slice', 'full_size_one_plate'),
            ('cad_split', 'check_source_against_split_plan'), ('cad_split', 'prepare_cad_split'),
            ('model_parts', 'combine'), ('ai_fix', 'fixed_copy_step'),
            # The painted-plate fit (#1153 item 8): pure-Python 3MF geometry export at each ladder
            # scale. In a thread it held the GIL for whole stretches of a chat interaction.
            ('jobs.slice', 'painted_fit_for_job'),
            # The post-slice support coverage gate walks every G-code line of each plate (#963).
            # Inline it blocked the gateway heartbeat for a minute; the gate result is unchanged.
            ('support_clearance', 'source_extent'), ('support_clearance', 'verify_coverage_by_plate'),
            ('support_clearance', 'posed_report'),
            ('support_clearance', 'extend_underside'), ('support_clearance', 'sink_model'),
            ('coverage_reuse', 'check_for_preview'), ('coverage_reuse', 'coverage_identity'),
            ('edit_plan', 'lay_flat_for_source')}
# Each step is keyed by its module as the heavy worker names it: under print_handy.core
# when it has no dot ('source_colors'), else under print_handy ('jobs.slice').
# Steps that run the slicer share one lane; the geometry-only steps share a small general lane.
_SLICER_STEPS = {('jobs.slice', 'slice_job'), ('orca_adapter', 'orca_plate_capacity'), ('orca_adapter', 'fit_options'),
                 ('orca_adapter', 'largest_fitting_fraction'), ('orca_adapter', 'measure_support_footprint')}
_STEP_LABELS = {'slice_job': 'slicing', 'audit': 'the model check', 'inventory': 'the color check',
                'orca_plate_capacity': 'the bed fit check', 'fit_options': 'the bed fit check',
                'largest_fitting_fraction': 'the bed fit check',
                'measure_support_footprint': 'the support room check',
                'per_part_fit_options': 'the per-part fit check', 'full_size_split_possible': 'the split check',
                'fixed_copy_step': 'the model fix',
                'inspect_geometry': 'the geometry check', 'arrange_and_export': 'the layout',
                'probe_single_plate_rearrange': 'the layout check', 'combine': 'combining the files',
                'check_source_against_split_plan': 'the split check', 'prepare_cad_split': 'the split',
                'painted_fit_for_job': 'the bed fit check', 'safe_analyze': 'the support clearance check',
                'posed_report': 'the support clearance check',
                'extend_underside': 'the underside repair', 'sink_model': 'the underside repair',
                'source_extent': 'the support coverage check', 'verify_coverage_by_plate': 'the support coverage check',
                'lay_flat_for_source': 'the reorientation'}


SPECULATIVE_SLICE = contextvars.ContextVar('speculative_slice', default=False)


async def _await_background_slice(runner, binding):
    """Await the background slice without losing a cancellation (P2-58).

    BackgroundSlice.take() absorbs CancelledError — it waits out its own
    slice task — so a Stop delivered as a cancellation during the wait
    would be swallowed and the intake would carry on as if the slice had
    simply found nothing. Re-raise it, so _with_stop's race turns the
    press back into the operator's Stop.
    """
    result = await runner.take(binding)
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError
    return result


def _prefetch(work):
    """Start ``work`` now and return its task, to be awaited (or abandoned) later.

    An intake that ends before awaiting it (cancel, timeout, a refusal) must not log
    "Task exception was never retrieved", so the outcome is always marked as read.
    """
    task = asyncio.ensure_future(work)
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    return task


async def _cancel_prefetch(task):
    """Cancel an unawaited prefetch task and wait for its cleanup without raising."""
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        logger.debug('cancelled unawaited prefetch task')
    except Exception as exc:
        logger.debug('cancelled prefetch task ended with %s', exc)


def _checked_kwargs(fn, sha256):
    """Return ``{'checked_sha256': sha256}`` only when ``fn`` accepts that keyword."""
    if not sha256:
        return {}
    try:
        params = inspect.signature(fn).parameters
    except (ValueError, TypeError) as exc:
        logger.debug('could not inspect %r for checked_sha256: %s', fn, exc)
        return {}
    if 'checked_sha256' in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return {'checked_sha256': sha256}
    return {}


_WORKER_LOG_LINE = re.compile(r'^\S+\s+(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(.*)$')
_LOG_LEVELS = ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')


def _forward_worker_log_lines(err):
    """Re-emit a heavy worker's stderr through this process's logging (P2-55).

    The worker configures the shared logging, so its lines are already
    formatted, timestamped and redacted; forwarding keeps them in the
    operator's log instead of dropping them whenever the JSON reply parses.
    A line that does not start a formatted record (a traceback continuation)
    follows the previous line's level, as does unformatted noise. The worker's
    timestamp and level are dropped from the message: this logger adds its own
    (2.2.5 review).
    """
    if not err:
        return
    level = logging.INFO
    for raw in err.decode(errors='replace').splitlines():
        line = raw.strip()
        if not line:
            continue
        message = line
        match = _WORKER_LOG_LINE.match(line)
        if match:
            level = getattr(logging, match.group(1))
            message = match.group(2)
        elif line.startswith('{'):
            try:
                record = json.loads(line)
            except ValueError:
                record = None
            if isinstance(record, dict) and str(record.get('level', '')).upper() in _LOG_LEVELS:
                level = getattr(logging, str(record['level']).upper())
                if isinstance(record.get('message'), str):
                    message = record['message']
        logger.log(level, '%s', message)


_WORKER_ARGV = ('-m', 'print_handy.core.heavy_worker')


def _worker_argv(warm=False):
    """The heavy worker command; ``warm`` is the pre-started spare form (#1332)."""
    return [sys.executable, *_WORKER_ARGV, *(['--warm'] if warm else [])]


def _settings_stamp():
    """What a worker reads at import: the parent's merged settings (#1332).

    A warm spare started before a settings change would run on the old
    values, so a spare is used only while this stamp is unchanged.
    """
    return hashlib.sha256(json.dumps(settings.current(), sort_keys=True, default=str).encode()).hexdigest()


def enable_warm_worker():
    """Keep one warm heavy worker ready on the running loop (#1332).

    The bot runtimes call this once their loop is up; the first spare starts
    now. Every step still runs in its own single-use process (see
    owned_worker's warm spare notes), so isolation is unchanged; only the
    0.6 to 1.1 s of start and imports leaves the user's wait.
    """
    owned_worker.enable_warm_spare(_settings_stamp, _worker_argv(warm=True), str(settings.ROOT))


def _offload_module(module):
    """The heavy worker's name for module path ``module`` (see heavy_worker.module_path)."""
    module = module or ''
    if module.startswith('print_handy.core.'):
        return module[len('print_handy.core.'):]
    return module[len('print_handy.'):] if module.startswith('print_handy.') else module


async def build_fixed_copy(source_path, proposal, dest_dir, **kwargs):
    """``ai_fix.build_fixed_copy`` in a heavy worker: the same (Path, report) and FixError.

    In a thread its whole-file XML parses and numpy sorts held the interpreter lock for up to
    1.4 s at 800,000 triangles. The staging folder is made and removed here: a worker killed
    part-way (Stop, deadline, shutdown) can clean up nothing itself.
    """
    import shutil
    from ..core import ai_fix
    build = ai_fix.build_fixed_copy  # looked up now, so a substituted one (tests) is honored
    staging = ai_fix.new_staging(dest_dir)
    try:
        if (getattr(build, '__module__', None), getattr(build, '__name__', None)) != (
                ai_fix.__name__, 'build_fixed_copy'):
            return await owned_worker.in_thread(build, source_path, proposal, dest_dir, staging=staging, **kwargs)
        reply = await _heavy(ai_fix.fixed_copy_step, source_path, proposal.geometry, proposal.mesh_repair,
                             dest_dir, staging=staging, **kwargs)
        if 'refused' in reply:
            raise ai_fix.FixError(reply['refused'])
        return Path(reply['fixed']), reply['report']
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _plain_json(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, list):
        return [_plain_json(v) for v in value]
    if isinstance(value, tuple):
        return [_plain_json(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain_json(v) for k, v in value.items()}
    return value


async def run_support_measurement(func, *args, limit_s, **kwargs):
    """Run a single-part support-room slice on the slicer lane without delaying active slices.

    A substituted callable (tests) still queues on ``owned_worker.SLICER`` as speculative so
    waiting behind another slice obeys the exact same lane rules and timeout.
    """
    import importlib
    mod, name = getattr(func, '__module__', None), getattr(func, '__name__', None)
    short = _offload_module(mod)
    real = (short, name) in _OFFLOAD and getattr(importlib.import_module(mod), name, None) is func
    if real:
        return await _heavy(func, *args, _limit_s=limit_s, _speculative=True, **kwargs)
    end = time.monotonic() + float(limit_s)
    if end <= time.monotonic():
        raise owned_worker.WorkerTimeout('the support room check ran out of time')
    async with owned_worker.SLICER.slot(speculative=True, limit_s=max(0.0, end - time.monotonic())):
        left = end - time.monotonic()
        if left <= 0:
            raise owned_worker.WorkerTimeout('the support room check ran out of time')
        try:
            return await asyncio.wait_for(
                owned_worker.in_thread(func, *args, timeout=left, **kwargs), left)
        except asyncio.TimeoutError:
            raise owned_worker.WorkerTimeout('the support room check ran out of time') from None


async def _heavy(func, *args, _limit_s=None, _speculative=None, **kwargs):
    """Run CPU-heavy intake work in a child process (own GIL) so Discord buttons answer in time.

    Threads are not enough: large 3MF XML parsing holds the GIL for ~10 s stretches and starves the
    gateway loop past Discord's 3 s interaction deadline. Substituted callables (tests) run in a thread.
    The child is owned: it has a deadline and an output limit, and a cancel stops its process group.
    """
    import importlib
    mod, name = getattr(func, '__module__', None), getattr(func, '__name__', None)
    short = _offload_module(mod)
    real = (short, name) in _OFFLOAD and getattr(importlib.import_module(mod), name, None) is func
    if not real:
        return await owned_worker.in_thread(func, *args, **kwargs)
    from ..core import spoolman_client
    request = {'module': short, 'func': name, 'args': [_plain_json(a) for a in args],
               'kwargs': {k: _plain_json(v) for k, v in kwargs.items()},
               'log_context': logs.bound_context(),
               'spool_scope_file': spoolman_client.active_scope_file()}
    slicer = (short, name) in _SLICER_STEPS
    # A slice worker leaves a record in its intake folder, so a restart mid-slice can be explained.
    record = Path(args[0]).parent / owned_worker.RECORD if (short, name) == ('jobs.slice', 'slice_job') else None
    speculative = (slicer and SPECULATIVE_SLICE.get()) if _speculative is None else bool(_speculative)
    early = {}
    if record is not None and speculative and _limit_s is None and owned_worker.may_start_early(owned_worker.SLICER):
        # The bed fit check usually still holds the slicer here. The slice prepares its input now and
        # waits for the slicer only when it needs it (#2329).
        early['gate'] = record.with_name('SLICER_TURN')
        request['slicer_gate'] = str(early['gate'])
    out, err = await owned_worker.run(
        _worker_argv(), json.dumps(request).encode(), label=_STEP_LABELS.get(name, name),
        lane=owned_worker.SLICER if slicer else owned_worker.GENERAL, cwd=str(settings.ROOT), record=record,
        warm_argv=_worker_argv(warm=True), speculative=speculative, limit_s=_limit_s, **early)
    _forward_worker_log_lines(err)
    try:
        reply = json.loads(out.decode().rstrip().rsplit('\n', 1)[-1])
    except (ValueError, IndexError):
        detail = err.decode(errors="replace")[-400:].strip() or 'it stopped without reporting why (killed or crashed)'
        raise RuntimeError(f'{name} worker failed: {detail}') from None
    if not reply.get('ok'):
        from ..core.worker_errors import decode
        if reply.get('traceback'):
            # The parent's own traceback ends at this raise; log where the child failed.
            logger.error('%s worker raised %s; worker traceback:\n%s',
                         name, reply.get('type') or 'an error', reply['traceback'].rstrip())
        raise decode(reply)
    return Path(reply['result']) if reply.get('path') else reply['result']


@contextlib.asynccontextmanager
async def _staged_copy(path):
    """A copy of ``path`` for a step to rewrite, in a scratch folder beside it that is always removed.

    A worker killed part-way (Stop, deadline, shutdown) can clean up nothing itself, and an STL is
    rewritten in place. The step gets the copy; the caller moves it over ``path`` with ``_commit_staged``
    once the step succeeded. The copy keeps the file name, which names an STL's part in the report.
    """
    path = Path(path)
    staging = Path(tempfile.mkdtemp(prefix='.repair-', dir=path.parent))
    try:
        staged = staging / path.name
        await owned_worker.in_thread(shutil.copy, path, staged)
        await owned_worker.in_thread(_keep_original, path, staging / _ORIGINAL)
        yield staged
    finally:
        shutil.rmtree(staging, ignore_errors=True)


_ORIGINAL = '.original'  # the untouched source, beside the staged copy until the scratch folder goes


def _keep_original(path, kept):
    """A second name for the file at ``path``, which stays when ``path`` is replaced; a copy where links are refused."""
    try:
        os.link(path, kept)
    except OSError:
        shutil.copy2(path, kept)


def _commit_staged(staged, path, write):
    """Move a ``_staged_copy`` over ``path`` and run ``write``; when that fails, the original goes back.

    ``write`` records the new source, and must itself change all or nothing. Putting the original
    back is a rename, so it works on a full disk too.
    """
    os.replace(staged, path)
    try:
        write()
    except BaseException:
        os.replace(staged.with_name(_ORIGINAL), path)
        raise
