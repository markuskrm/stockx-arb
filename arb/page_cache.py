"""Keep the kernel's file cache of the data volume small, so Railway does not bill it as memory.

Railway bills a container by its cgroup memory, and that includes the page cache of files it has read. On
20 December 2026 the scanner and dashboard held about 0.34 GB, while the cache of the 3.8 GB ``state.db`` held
another 0.9 GB, and from 16 to 19 December the service sat at its 2 GB limit. The container cannot write its
cgroup's ``memory.high`` or ``memory.reclaim``, so this tells the kernel, file by file with ``posix_fadvise``
(``POSIX_FADV_DONTNEED``), that the cached pages are not needed. Only clean cached pages go; no data changes,
and SQLite reads a page from disk again when it needs it.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

CGROUP_MEMORY_STAT = Path('/sys/fs/cgroup/memory.stat')
# Trim once the file cache passes this; below it the cache stays, as it speeds up repeated reads.
LIMIT_BYTES = 256 * 1024 * 1024
INTERVAL_SECONDS = 20
# Small files hold little cache; the database and the probe sitemaps hold the rest.
MIN_FILE_BYTES = 16 * 1024 * 1024


def file_cache_bytes(stat_path: Path = CGROUP_MEMORY_STAT) -> int | None:
    """The cgroup's page cache in bytes (the ``file`` line of ``memory.stat``), or None where it cannot be read."""
    try:
        for line in stat_path.read_text(encoding='ascii').splitlines():
            key, _, value = line.partition(' ')
            if key == 'file':
                return int(value)
    except (OSError, ValueError):
        return None
    return None


def drop_file_cache(path: Path) -> None:
    """Ask the kernel to drop the clean cached pages of one file. A no-op where ``posix_fadvise`` is missing."""
    fadvise = getattr(os, 'posix_fadvise', None)
    if fadvise is None:
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(descriptor)


def _large_files(roots, min_file_bytes):
    for root in roots:
        for folder, _, names in os.walk(root):
            for name in names:
                path = Path(folder) / name
                try:
                    if path.is_file() and not path.is_symlink() and path.stat().st_size >= min_file_bytes:
                        yield path
                except OSError:
                    continue


def trim(roots, *, limit_bytes=LIMIT_BYTES, min_file_bytes=MIN_FILE_BYTES, read=file_cache_bytes,
         drop=drop_file_cache):
    """Drop the cache of every large file under ``roots`` once the cgroup's file cache passes ``limit_bytes``."""
    cached = read()
    if cached is None:
        return {'status': 'unavailable'}
    if cached <= limit_bytes:
        return {'status': 'below_limit', 'file_cache': cached}
    files = failed = 0
    for path in _large_files(roots, min_file_bytes):
        try:
            drop(path)
        except OSError:
            failed += 1
        else:
            files += 1
    return {'status': 'trimmed', 'file_cache': cached, 'files': files, 'failed': failed}


def settings(environment):
    """``(limit_bytes, interval_seconds)`` from ARB_PAGE_CACHE_LIMIT_MB and ARB_PAGE_CACHE_SECONDS; a missing,
    malformed or non-positive value keeps the default."""
    def positive(name, default, scale=1):
        value = environment.get(name, '')
        return int(value) * scale if value.isdigit() and int(value) > 0 else default

    return (positive('ARB_PAGE_CACHE_LIMIT_MB', LIMIT_BYTES, 1024 * 1024),
            positive('ARB_PAGE_CACHE_SECONDS', INTERVAL_SECONDS))


def cache_loop(roots, *, limit_bytes=LIMIT_BYTES, interval=INTERVAL_SECONDS, sleep=time.sleep, rounds=None,
               read=file_cache_bytes, drop=drop_file_cache):
    """Trim the file cache every ``interval`` seconds for the container's life. Logs a line only when it trimmed
    or failed."""
    done = 0
    while rounds is None or done < rounds:
        try:
            report = trim(roots, limit_bytes=limit_bytes, read=read, drop=drop)
        except Exception as error:  # noqa: BLE001 - the loop's own thread: logged and retried, never ended
            report = {'status': 'error', 'error': type(error).__name__}
        if report['status'] in {'trimmed', 'error'}:
            print(json.dumps({'phase': 'page_cache', **report}), flush=True)
        done += 1
        sleep(interval)
