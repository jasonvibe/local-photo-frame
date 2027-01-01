"""Behavior-pinning tests for Proposal 3 (SQLite persistence & config resilience)."""
from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import pytest

import app as frame_app
import auto_classifier
import calendar_service
import library_index


def _make_jpg(size=(400, 300), color='#4477aa') -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'JPEG', quality=88)
    return buf.getvalue()


def test_photo_library_filter_queries_like_escape_and_broken_ratio(tmp_path):
    photos = tmp_path / 'photos'
    data_dir = tmp_path / 'frame-data'
    recycle = tmp_path / 'recycle'
    photos.mkdir()
    (photos / '家庭').mkdir()
    (photos / '旅行').mkdir()

    (photos / '100%_root.jpg').write_bytes(_make_jpg((600, 400)))
    (photos / '1000_other.jpg').write_bytes(_make_jpg((400, 600)))
    (photos / '家庭' / 'kid_a.jpg').write_bytes(_make_jpg((800, 400)))
    (photos / '旅行' / 'bad.jpg').write_bytes(b'corrupt-jpeg-bytes')

    lib = library_index.PhotoLibrary(
        root_getter=lambda: photos,
        data_dir_getter=lambda: data_dir,
        recycle_getter=lambda: recycle,
    )

    # Default filter & corrupt filter file fallback
    assert lib.read_filter() == {
        'mode': 'exclude',
        'excluded_folders': [],
        'included_folders': [],
        'version': 0,
    }
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / 'library-filter.json').write_text('{corrupt', encoding='utf-8')
    assert lib.read_filter()['mode'] == 'exclude'

    # Save exclude & include filters increment version atomically
    f1 = lib.save_filter(excluded_folders=['旅行', '旅行'])
    assert f1 == {
        'mode': 'exclude',
        'excluded_folders': ['旅行'],
        'included_folders': [],
        'version': 1,
    }
    f2 = lib.save_filter(included_folders=['', '家庭', '旅行'])
    assert f2 == {
        'mode': 'include',
        'included_folders': ['', '家庭', '旅行'],
        'excluded_folders': [],
        'version': 2,
    }

    # First playlist_batch resolves ratios: marks bad.jpg as ratio=-1.0 and excludes it
    batch = lib.playlist_batch()
    names = {item['name'] for item in batch['items']}
    assert names == {'100%_root.jpg', '1000_other.jpg', '家庭/kid_a.jpg'}
    assert '旅行/bad.jpg' not in names

    # If a file disappears on disk before ratio resolution, it is cleaned from DB
    vanished = photos / '家庭' / 'vanished.jpg'
    vanished.write_bytes(_make_jpg())
    lib.register_file('家庭/vanished.jpg')
    vanished.unlink()
    names_after = {item['name'] for item in lib.playlist_batch()['items']}
    assert '家庭/vanished.jpg' not in names_after

    # Unpaginated query_photos(page=None) and LIKE wildcard (% and _) escaping
    all_items = lib.query_photos(page=None, sort='name')
    assert isinstance(all_items, list)
    assert [item['name'] for item in all_items] == [
        '100%_root.jpg',
        '1000_other.jpg',
        '家庭/kid_a.jpg',
    ]

    like_escaped = lib.query_photos(q='100%_', page=1, size=10)
    assert [item['name'] for item in like_escaped['items']] == ['100%_root.jpg']

    root_only = lib.query_photos(folder='__root__', sort='old', page=1, size=10)
    assert {item['name'] for item in root_only['items']} == {'100%_root.jpg', '1000_other.jpg'}

    # all_names respects enabled_only filter
    lib.save_filter(included_folders=['家庭'])
    assert lib.all_names(enabled_only=True) == ['家庭/kid_a.jpg']
    assert set(lib.all_names(enabled_only=False)) == {
        '100%_root.jpg',
        '1000_other.jpg',
        '家庭/kid_a.jpg',
    }

    # In large-library mode (no inline rescan), unregister_files immediately removes DB rows
    orig_threshold = library_index.SMALL_LIBRARY_THRESHOLD
    library_index.SMALL_LIBRARY_THRESHOLD = 1
    try:
        (photos / '1000_other.jpg').unlink()
        lib.unregister_files(['1000_other.jpg'])
        assert '1000_other.jpg' not in lib.all_names(enabled_only=False)
    finally:
        library_index.SMALL_LIBRARY_THRESHOLD = orig_threshold


def test_classifier_config_and_status_persistence_contract(tmp_path, monkeypatch):
    data_dir = tmp_path / 'frame-data'
    photos = tmp_path / 'photos'
    data_dir.mkdir()
    photos.mkdir()
    monkeypatch.delenv('PHOTO_FRAME_TARGET_FOLDER', raising=False)
    monkeypatch.delenv('PHOTO_FRAME_REVIEW_FOLDER', raising=False)
    monkeypatch.delenv('PHOTO_FRAME_PROTOTYPES_FILE', raising=False)

    # Corrupt classifier-config.json falls back to defaults
    cfg_path = data_dir / 'classifier-config.json'
    cfg_path.write_text('{bad json', encoding='utf-8')
    assert auto_classifier.load_classifier_config(data_dir) == {
        'target_folder': '精选相册',
        'review_folder': '待复核',
        'prototypes_file': 'prototypes.npz',
    }

    # Env vars override classifier-config.json
    cfg_path.write_text(json.dumps({'target_folder': 'JSON相册'}), encoding='utf-8')
    monkeypatch.setenv('PHOTO_FRAME_TARGET_FOLDER', '环境变量相册')
    assert auto_classifier.load_classifier_config(data_dir)['target_folder'] == '环境变量相册'

    # Corrupt pre-existing classifier-status.json is overwritten cleanly by _write_status
    svc = auto_classifier.AutoClassifierService(
        photo_root=photos,
        data_dir=data_dir,
        models_dir=tmp_path / 'models',
        rescan_url='',
    )
    (data_dir / 'classifier-status.json').write_text('{broken', encoding='utf-8')
    status = svc.run_once()
    assert status['state'] == 'idle'
    persisted = json.loads((data_dir / 'classifier-status.json').read_text(encoding='utf-8'))
    assert persisted['state'] == 'idle'
    assert persisted['counts'] == {'high': 0, 'review': 0, 'other': 0, 'error': 0}


def test_calendar_validation_seen_and_weather_throttle_contracts(tmp_path, monkeypatch):
    monkeypatch.setattr(calendar_service, 'DATA', tmp_path)
    monkeypatch.setattr(calendar_service, 'attempts', {})
    client = frame_app.app.test_client()

    base_cfg = client.get('/api/frame').json['config']

    # Validation edges: non-bool flag, empty title, >32 char title, out-of-range year, >200 entries
    bad_payloads = [
        [],
        {**base_cfg, 'weather': 1},
        {**base_cfg, 'entries': 'not-a-list'},
        {**base_cfg, 'entries': [{'type': 'birthday', 'title': '   ', 'day': '2000-01-01'}]},
        {**base_cfg, 'entries': [{'type': 'birthday', 'title': 'a' * 33, 'day': '2000-01-01'}]},
        {**base_cfg, 'entries': [{'type': 'event', 'title': '太早', 'day': '1900-12-31'}]},
        {**base_cfg, 'entries': [{'type': 'event', 'title': '太晚', 'day': '2100-01-01'}]},
        {
            **base_cfg,
            'entries': [
                {'type': 'event', 'title': f'e{i}', 'day': '2026-05-01'} for i in range(201)
            ],
        },
    ]
    for bad in bad_payloads:
        assert client.post('/api/frame', json=bad).status_code == 400

    # Birthday entry forces yearly=True even if yearly=False is submitted
    valid = {
        **base_cfg,
        'weather': False,
        'entries': [{'type': 'birthday', 'title': ' 宝宝生日 ', 'day': '2023-06-01', 'yearly': False, 'lunar': True}],
    }
    saved = client.post('/api/frame', json=valid)
    assert saved.status_code == 200
    entry = saved.json['config']['entries'][0]
    assert entry == {
        'type': 'birthday',
        'title': '宝宝生日',
        'day': '2023-06-01',
        'yearly': True,
        'lunar': True,
    }

    # Weather disabled returns {} without calling network
    with patch.object(calendar_service, 'urlopen', side_effect=AssertionError('should not fetch when disabled')):
        assert client.get('/api/weather').json == {}

    # Re-enable weather and verify 2-minute retry throttle prevents hammering Open-Meteo
    cfg_v1 = saved.json['config']
    assert client.post('/api/frame', json={**cfg_v1, 'weather': True}).status_code == 200
    calls = {'n': 0}

    def failing_urlopen(*args, **kwargs):
        calls['n'] += 1
        raise TimeoutError('network down')

    with patch.object(calendar_service, 'urlopen', side_effect=failing_urlopen):
        assert client.get('/api/weather').json == {}
        assert client.get('/api/weather').json == {}
        assert calls['n'] == 1

    # Stale /api/frame/seen version does not overwrite screen.json
    assert client.post('/api/frame/seen', json={'version': 2}).status_code == 204
    assert client.get('/api/frame').json['screen']['version'] == 2
    assert client.post('/api/frame/seen', json={'version': 999}).status_code == 204
    assert client.get('/api/frame').json['screen']['version'] == 2
