"""Unit tests for Step 3 refactored modules: media_service and runtime_config."""
from concurrent.futures import ThreadPoolExecutor
import io
import os
from pathlib import Path
import threading

from PIL import Image
import pytest

import media_service
import runtime_config


def _write_jpg(path: Path, size=(1200, 800), color='#336699') -> None:
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'JPEG', quality=90)
    path.write_bytes(buf.getvalue())


def test_key_lock_pool_runs_distinct_keys_in_parallel_and_cleans_up():
    pool = media_service.KeyLockPool()
    barrier = threading.Barrier(2, timeout=2.0)

    def worker(key: str) -> str:
        with pool.acquire(key):
            # Both threads must reach the barrier concurrently; a global lock would deadlock.
            barrier.wait()
            return key

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(worker, ('img-a', 'img-b')))

    assert results == ['img-a', 'img-b']
    assert pool._entries == {}


def test_dual_process_race_with_independent_lock_pools_uses_uuid_pending(tmp_path):
    """Simulate two Waitress processes sharing thumbnails/ without sharing in-process locks."""
    src = tmp_path / 'photo.jpg'
    thumbs = tmp_path / 'thumbnails'
    _write_jpg(src, size=(2400, 1200))

    barrier = threading.Barrier(2, timeout=3.0)
    seen_pending_names: list[str] = []
    seen_lock = threading.Lock()
    orig_render = media_service._render_jpeg

    def synchronized_render(source, clean_rel, destination, profile):
        with seen_lock:
            seen_pending_names.append(destination.name)
        barrier.wait()
        orig_render(source, clean_rel, destination, profile)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(media_service, '_render_jpeg', synchronized_render)
    try:
        def process_sim(_):
            # Each simulated process has its own KeyLockPool.
            local_pool = media_service.KeyLockPool()
            return media_service.ensure_cached_jpeg(
                src,
                'photo.jpg',
                thumbs,
                media_service.THUMBNAIL_PROFILE,
                lock_pool=local_pool,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            outputs = list(executor.map(process_sim, range(2)))
    finally:
        monkeypatch.undo()

    assert len(seen_pending_names) == 2
    assert seen_pending_names[0] != seen_pending_names[1]
    assert all(name.endswith('.pending.jpg') for name in seen_pending_names)
    assert outputs[0] == outputs[1]
    cache_dir, filename = outputs[0]
    assert Image.open(cache_dir / filename).size == (480, 240)
    assert [p for p in thumbs.rglob('*') if 'pending' in p.name] == []


def test_ensure_cached_jpeg_handles_windows_permission_error_when_target_exists(tmp_path, monkeypatch):
    src = tmp_path / 'win.jpg'
    thumbs = tmp_path / 'thumbnails'
    _write_jpg(src, size=(800, 600))

    real_replace = os.replace

    def flaky_replace(pending, target):
        # Simulate sibling process winning the race and locking target on Windows.
        real_replace(pending, target)
        Path(pending).write_bytes(b'leftover')
        raise PermissionError('target locked by reader')

    monkeypatch.setattr(media_service.os, 'replace', flaky_replace)
    cache_dir, filename = media_service.ensure_cached_jpeg(
        src,
        'win.jpg',
        thumbs,
        media_service.THUMBNAIL_PROFILE,
        lock_pool=media_service.KeyLockPool(),
    )
    assert (cache_dir / filename).is_file()
    assert [p for p in thumbs.rglob('*') if 'pending' in p.name] == []


def test_root_thumbnail_pruning_preserves_subdirs_and_inflight_pending(tmp_path):
    thumbs = tmp_path / 'thumbnails'
    thumbs.mkdir()
    heic_dir = thumbs / 'heic'
    disp_dir = thumbs / 'display'
    heic_dir.mkdir()
    disp_dir.mkdir()
    (heic_dir / 'keep_heic.jpg').write_bytes(b'h')
    (disp_dir / 'keep_disp.jpg').write_bytes(b'd')

    # Seed 5 cached root thumbnails and 1 in-flight pending file
    base_ts = 1_700_000_000
    for i in range(5):
        p = thumbs / f'root_{i:02d}.jpg'
        p.write_bytes(b'x')
        os.utime(p, (base_ts + i, base_ts + i))
    inflight = thumbs / 'abc.deadbeef.pending.jpg'
    inflight.write_bytes(b'inflight')
    os.utime(inflight, (base_ts - 100, base_ts - 100))

    # Render one new thumbnail with a small bounded profile (max_files=3, slack=2 -> threshold > 5)
    src = tmp_path / 'fresh.jpg'
    _write_jpg(src, size=(800, 600))
    bounded_thumb = media_service.TranscodeProfile(
        name='thumbnail',
        subdir='',
        key_prefix='',
        max_size=(480, 480),
        quality=83,
        background='white',
        draft_mode='non_heic',
        max_files=3,
        prune_slack=2,
    )
    cache_dir, target_name = media_service.ensure_cached_jpeg(
        src,
        'fresh.jpg',
        thumbs,
        bounded_thumb,
        lock_pool=media_service.KeyLockPool(),
    )

    root_cached = {
        p.name
        for p in cache_dir.iterdir()
        if p.is_file() and p.suffix == '.jpg' and not p.name.endswith('.pending.jpg')
    }
    assert len(root_cached) == 3
    assert target_name in root_cached
    assert 'root_00.jpg' not in root_cached
    assert 'root_01.jpg' not in root_cached
    assert 'root_02.jpg' not in root_cached
    assert 'root_04.jpg' in root_cached
    # Subdirectories and in-flight pending files must be untouched
    assert (heic_dir / 'keep_heic.jpg').is_file()
    assert (disp_dir / 'keep_disp.jpg').is_file()
    assert inflight.is_file()


def test_concurrent_write_settings_and_failed_replace_cleanup(tmp_path, monkeypatch):
    settings_path = tmp_path / 'settings.txt'

    def writer(idx: int):
        runtime_config.write_settings(settings_path, 10 + (idx % 20), 15, 1920, 1280, 0, idx % 2)
        parsed = runtime_config.read_settings(settings_path)
        assert 10 <= parsed['nextImage'] <= 29

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(writer, range(24)))

    assert [p for p in tmp_path.iterdir() if 'pending' in p.name] == []

    # Failed atomic_write_text cleans up its temporary pending file
    def fail_replace(_src, _dst):
        raise OSError('disk full')

    monkeypatch.setattr(runtime_config.os, 'replace', fail_replace)
    with pytest.raises(OSError, match='disk full'):
        runtime_config.atomic_write_text(settings_path, 'nextImage=20\n')
    assert [p for p in tmp_path.iterdir() if 'pending' in p.name] == []
