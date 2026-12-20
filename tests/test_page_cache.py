"""Page-cache trimming that keeps Railway from billing the database's cache as memory."""
import json
import os
from pathlib import Path

import pytest

from arb import page_cache
from arb.page_cache import cache_loop, file_cache_bytes, trim


def _stat(tmp_path, file_bytes):
    path = tmp_path / 'memory.stat'
    path.write_text(f'anon 1000\nfile {file_bytes}\nkernel 5\n', encoding='ascii')
    return path


def test_file_cache_bytes_reads_the_cgroup_file_line(tmp_path):
    assert file_cache_bytes(_stat(tmp_path, 930385920)) == 930385920


def test_file_cache_bytes_is_none_without_a_readable_cgroup(tmp_path):
    assert file_cache_bytes(tmp_path / 'missing') is None
    (tmp_path / 'bad').write_text('anon 1\n', encoding='ascii')
    assert file_cache_bytes(tmp_path / 'bad') is None


def test_trim_drops_only_large_files_once_the_cache_passes_the_limit(tmp_path):
    big = tmp_path / 'state.db'
    big.write_bytes(b'x' * 2048)
    (tmp_path / 'small.json').write_bytes(b'{}')
    nested = tmp_path / 'probes' / 'sitemap.xml'
    nested.parent.mkdir()
    nested.write_bytes(b'y' * 4096)
    dropped = []

    below = trim([tmp_path], limit_bytes=10_000, min_file_bytes=1024, read=lambda: 9_999, drop=dropped.append)
    assert below == {'status': 'below_limit', 'file_cache': 9_999}
    assert dropped == []

    above = trim([tmp_path], limit_bytes=10_000, min_file_bytes=1024, read=lambda: 50_000, drop=dropped.append)
    assert above == {'status': 'trimmed', 'file_cache': 50_000, 'files': 2, 'failed': 0}
    assert sorted(dropped) == sorted([big, nested])


def test_trim_skips_when_the_cache_cannot_be_read(tmp_path):
    dropped = []
    assert trim([tmp_path], limit_bytes=1, read=lambda: None, drop=dropped.append) == {'status': 'unavailable'}
    assert dropped == []


def test_trim_keeps_going_past_a_file_it_cannot_open(tmp_path):
    (tmp_path / 'a').write_bytes(b'x' * 10)
    (tmp_path / 'b').write_bytes(b'x' * 10)
    seen = []

    def drop(path):
        seen.append(path.name)
        if path.name == 'a':
            raise PermissionError('no')

    report = trim([tmp_path, tmp_path / 'missing'], limit_bytes=1, min_file_bytes=1, read=lambda: 5, drop=drop)
    assert sorted(seen) == ['a', 'b']
    assert report['files'] == 1
    assert report['failed'] == 1


@pytest.mark.skipif(not hasattr(os, 'posix_fadvise'), reason='posix_fadvise is Linux only')
def test_drop_file_cache_runs_on_a_real_file(tmp_path):
    path = tmp_path / 'db'
    path.write_bytes(b'x' * 8192)
    page_cache.drop_file_cache(path)
    assert path.read_bytes() == b'x' * 8192


def test_drop_file_cache_is_a_no_op_without_fadvise(tmp_path, monkeypatch):
    monkeypatch.delattr(os, 'posix_fadvise', raising=False)
    path = tmp_path / 'db'
    path.write_bytes(b'x')
    page_cache.drop_file_cache(path)


def test_the_cache_loop_trims_round_after_round_and_logs_only_trims(tmp_path, capsys):
    readings = iter([100, 5])
    sleeps = []
    cache_loop([tmp_path], limit_bytes=50, interval=20, rounds=2, sleep=sleeps.append,
               read=lambda: next(readings), drop=lambda _: None)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line['status'] for line in lines] == ['trimmed']
    assert lines[0]['phase'] == 'page_cache'
    assert sleeps == [20, 20]


def test_the_cache_loop_survives_an_error_in_a_round(tmp_path, capsys):
    def read():
        raise RuntimeError('boom')

    sleeps = []
    cache_loop([tmp_path], limit_bytes=1, interval=7, rounds=2, sleep=sleeps.append, read=read)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line['status'] for line in lines] == ['error', 'error']
    assert sleeps == [7, 7]


def test_settings_come_from_the_environment_with_safe_defaults():
    assert page_cache.settings({}) == (page_cache.LIMIT_BYTES, page_cache.INTERVAL_SECONDS)
    assert page_cache.settings({'ARB_PAGE_CACHE_LIMIT_MB': '256', 'ARB_PAGE_CACHE_SECONDS': '10'}) == (
        256 * 1024 * 1024, 10)
    assert page_cache.settings({'ARB_PAGE_CACHE_LIMIT_MB': 'nope', 'ARB_PAGE_CACHE_SECONDS': '0'}) == (
        page_cache.LIMIT_BYTES, page_cache.INTERVAL_SECONDS)


def test_the_runtime_trims_the_data_directory_and_the_temporary_folder(tmp_path):
    from tempfile import gettempdir

    from arb.railway_runtime import cache_roots

    assert cache_roots(tmp_path) == [tmp_path, Path(gettempdir())]


def test_start_cache_trim_runs_a_daemon_thread(tmp_path, monkeypatch):
    from arb import railway_runtime

    calls = []
    monkeypatch.setattr(railway_runtime.page_cache, 'cache_loop', lambda roots, **kw: calls.append((roots, kw)))
    thread = railway_runtime.start_cache_trim(tmp_path, {'ARB_PAGE_CACHE_SECONDS': '5'})
    thread.join(timeout=5)
    assert thread.daemon
    assert calls == [([tmp_path, Path(__import__('tempfile').gettempdir())],
                      {'limit_bytes': page_cache.LIMIT_BYTES, 'interval': 5})]
