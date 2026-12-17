"""Printer-independent link prefetch while the shared-channel picker is on screen (#2164)."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from ..core import makerworld_profiles, owned_worker, source_colors
from ..core.intake_resources import check_source
from ..core.site_accounts import SiteLoginNeeded
from ..core.threemf_canonical import intake_working_copy
from ..gcode import artifact as gcode_artifact
from ..jobs import audit as jobs_audit
from ..jobs import sources as jobs_sources
from .worker import _cancel_prefetch, _checked_kwargs, _heavy, _prefetch

logger = logging.getLogger(__name__)

NO_DOWNLOAD_SITES = {'cults3d'}
FILE_LIST_SITES = (
    'printables', 'thingiverse', 'myminifactory', 'cults3d', 'crealitycloud',
    'thangs', 'nexprint', 'makeronline', 'direct',
)


def _unresolved_direct(job, row):
    return job.get('site') == 'direct' and not Path(row.get('name', '')).suffix


def _is_gcode_3mf(path):
    path = Path(path)
    if path.name.lower().endswith('.gcode.3mf'):
        return True
    if path.suffix.lower() != '.3mf' or not path.is_file():
        return False
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if not any(re.fullmatch(r'Metadata/plate_\d+\.gcode', n) for n in names):
                return False
            if '3D/3dmodel.model' not in names:
                return False
            model = archive.read('3D/3dmodel.model').decode('utf-8', 'replace')
    except (OSError, zipfile.BadZipFile) as exc:
        logger.debug('gcode-3mf probe failed for %s: %s', path, exc)
        return False
    build = re.search(r'<build[^>]*>(.*?)</build>', model, re.S)
    return build is not None and '<item' not in build.group(1)


def _copy_tree(src_root: Path, dst_root: Path) -> None:
    """Copy ``src_root`` to ``dst_root`` with hardlinks when possible so in-flight reads stay valid."""
    dst_root.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src_root):
        rel = Path(root).relative_to(src_root)
        target_dir = dst_root / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for dirname in dirs:
            (target_dir / dirname).mkdir(parents=True, exist_ok=True)
        for filename in files:
            src_file = Path(root) / filename
            dst_file = target_dir / filename
            if dst_file.exists():
                continue
            try:
                os.link(src_file, dst_file)
            except OSError:
                shutil.copy2(src_file, dst_file)


class LinkPrefetch:
    """Runs printer-independent link intake stages into a scratch folder before printer selection."""

    def __init__(self, url: str, scratch: Path):
        self.url = url
        self.scratch = Path(scratch)
        self.page_done = asyncio.Event()
        self.download_done = asyncio.Event()
        self.audit_done = asyncio.Event()
        self.job = None
        self.chosen = None
        self.path: Path | None = None
        self.source_sha256: str | None = None
        self.checked = False
        self.audit = None
        self.manifest = None
        self.login_needed = False
        self.error: BaseException | None = None
        self._task: asyncio.Task | None = None

    @classmethod
    def start(cls, url: str, root: Path | str) -> 'LinkPrefetch':
        root_path = Path(root)
        root_path.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix='link-prefetch-', dir=root_path))
        instance = cls(url, scratch)
        instance._task = _prefetch(instance._run())
        return instance

    async def _run(self) -> None:
        try:
            try:
                job = await owned_worker.in_thread(jobs_sources.inventory_for_url, self.url)
            except SiteLoginNeeded:
                self.login_needed = True
                return
            except Exception as exc:
                logger.debug('link prefetch page read failed: %s', exc)
                self.error = exc
                return
            self.job = job
            self.page_done.set()

            rows = job.get('sources', []) if isinstance(job, dict) else []
            site = job.get('site') if isinstance(job, dict) else None
            if site in FILE_LIST_SITES:
                rows = [
                    r for r in rows
                    if Path(r.get('name', '')).suffix.lower() in {'.3mf', '.stl'}
                    or _unresolved_direct(job, r)
                ]
            if not rows or site in NO_DOWNLOAD_SITES or site == 'makeronline':
                return

            hint = re.fullmatch(r'profileId-(\d+)', urlsplit(self.url or '').fragment or '')
            if site == 'makerworld':
                chosen = makerworld_profiles.choose(rows, hint[1] if hint else None)
                if chosen is None:
                    return
            elif len(rows) == 1:
                chosen = rows[0]
            else:
                return
            self.chosen = chosen

            try:
                dl_path = await owned_worker.in_thread(
                    jobs_sources.download_for_site, job, chosen, self.scratch / 'source'
                )
            except SiteLoginNeeded:
                self.login_needed = True
                return
            except Exception as exc:
                logger.debug('link prefetch download failed: %s', exc)
                self.error = exc
                return

            dl_path = Path(dl_path)
            if await asyncio.to_thread(_is_gcode_3mf, dl_path):
                return

            try:
                await owned_worker.in_thread(check_source, dl_path)
                await owned_worker.in_thread(intake_working_copy, dl_path)
                sha = await asyncio.to_thread(gcode_artifact.file_sha256, dl_path)
            except Exception as exc:
                logger.debug('link prefetch source check failed: %s', exc)
                self.error = exc
                return

            self.path = dl_path
            self.source_sha256 = sha
            self.checked = True
            self.download_done.set()

            try:
                audit_res = await _heavy(
                    jobs_audit.audit, self.path, **_checked_kwargs(jobs_audit.audit, sha)
                )
                if await asyncio.to_thread(gcode_artifact.file_sha256, self.path) != sha:
                    return
                manifest = (audit_res or {}).get('color_manifest') if isinstance(audit_res, dict) else None
                if not (isinstance(manifest, dict) and manifest.get('source_sha256') == sha):
                    manifest = await _heavy(
                        source_colors.inventory, self.path, **_checked_kwargs(source_colors.inventory, sha)
                    )
                    if isinstance(manifest, dict) and not manifest.get('source_sha256'):
                        manifest['source_sha256'] = sha
            except Exception as exc:
                logger.debug('link prefetch audit failed: %s', exc)
                self.error = exc
                return

            self.audit = audit_res
            self.manifest = manifest
            self.audit_done.set()
        finally:
            self.page_done.set()
            self.download_done.set()
            self.audit_done.set()

    def adopt_source(self, dest_source_dir: Path) -> Path | None:
        """Copy or hardlink prefetched source files into ``dest_source_dir`` and verify SHA-256."""
        if not self.checked or self.path is None or not self.source_sha256:
            return None
        src_root = self.scratch / 'source'
        dest_source_dir = Path(dest_source_dir)
        try:
            _copy_tree(src_root, dest_source_dir)
            try:
                rel = self.path.resolve().relative_to(src_root.resolve())
                dest_path = dest_source_dir / rel
            except ValueError:
                dest_path = dest_source_dir / self.path.name
                if not dest_path.is_file():
                    shutil.copy2(self.path, dest_path)
            if gcode_artifact.file_sha256(dest_path) != self.source_sha256:
                shutil.rmtree(dest_source_dir, ignore_errors=True)
                return None
            return dest_path
        except OSError as exc:
            logger.debug('link prefetch adoption failed: %s', exc)
            shutil.rmtree(dest_source_dir, ignore_errors=True)
            return None

    async def wait_page(self) -> None:
        await self.page_done.wait()

    async def wait_download(self) -> None:
        await self.download_done.wait()

    async def wait_audit(self) -> None:
        await self.audit_done.wait()

    async def cleanup(self) -> None:
        await _cancel_prefetch(self._task)
        if self.scratch.exists():
            try:
                shutil.rmtree(self.scratch)
            except OSError as exc:
                logger.debug('could not remove prefetch scratch %s: %s', self.scratch, exc)


def start(url: str, root: Path | str) -> LinkPrefetch:
    """Start background link prefetch for a shared-channel picker."""
    return LinkPrefetch.start(url, root)
