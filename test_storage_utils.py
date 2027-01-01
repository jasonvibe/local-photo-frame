"""Unit and regression tests for storage_utils, SQLite handle closure, and calendar resilience."""
from __future__ import annotations

import io
import logging
import os
from pathlib import Path
import sqlite3
import time

from PIL import Image
import pytest

import app as frame_app
import auto_classifier
import calendar_service
import library_index
import storage_utils


def _make_jpg(size=(320, 240), color='#336699') -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'JPEG', quality=85)
    return buf.getvalue()


def test_sqlite_connection_commits_rolls_back_and_always_closes(tmp_path):
    db_file = tmp_path / 'unit.db'

    # 1. Normal exit commits and closes connection
    with storage_utils.sqlite_connection(
        db_file,
        init_fn=lambda c: c.execute('CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)'),
    ) as conn_ok:
        conn_ok.execute('INSERT INTO kv(k, v) VALUES (?, ?)', ('a', '1'))

    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        conn_ok.execute('SELECT 1')

    # 2. Early return from helper still commits and closes connection
    captured: list[sqlite3.Connection] = []

    def early_return_query() -> str:
        with storage_utils.sqlite_connection(db_file) as c:
            captured.append(c)
            c.execute('INSERT INTO kv(k, v) VALUES (?, ?)', ('b', '2'))
            return c.execute('SELECT v FROM kv WHERE k = ?', ('a',)).fetchone()['v']

    assert early_return_query() == '1'
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        captured[0].execute('SELECT 1')

    # 3. Raised exception rolls back uncommitted write and still closes connection
    conn_err = None
    with pytest.raises(RuntimeError, match='boom'):
        with storage_utils.sqlite_connection(db_file) as c:
            conn_err = c
            c.execute('INSERT INTO kv(k, v) VALUES (?, ?)', ('rolled_back', '999'))
            raise RuntimeError('boom')

    assert conn_err is not None
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        conn_err.execute('SELECT 1')

    # Verify committed vs rolled-back rows
    with storage_utils.sqlite_connection(db_file) as verify_conn:
        rows = {r['k']: r['v'] for r in verify_conn.execute('SELECT k, v FROM kv')}
    assert rows == {'a': '1', 'b': '2'}


def test_library_and_classifier_leave_zero_open_sqlite_connections(tmp_path, monkeypatch):
    real_connect = sqlite3.connect
    opened_connections: list[sqlite3.Connection] = []

    def tracking_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened_connections.append(conn)
        return conn

    monkeypatch.setattr(storage_utils.sqlite3, 'connect', tracking_connect)

    photos = tmp_path / 'photos'
    data_dir = tmp_path / 'frame-data'
    recycle = tmp_path / 'recycle'
    photos.mkdir()
    img_a = photos / 'a.jpg'
    img_b = photos / 'b.jpg'
    img_a.write_bytes(_make_jpg())
    img_b.write_bytes(_make_jpg())
    old_ts = time.time() - 180
    os.utime(img_a, (old_ts, old_ts))
    os.utime(img_b, (old_ts, old_ts))

    lib = library_index.PhotoLibrary(
        root_getter=lambda: photos,
        data_dir_getter=lambda: data_dir,
        recycle_getter=lambda: recycle,
    )
    assert lib.sync(force=True) is True
    assert len(lib.playlist_batch()['items']) == 2
    assert lib.folders_summary()['total'] == 2
    assert len(lib.query_photos(page=None)) == 2
    assert lib.query_photos(page=1, size=10)['total'] == 2
    assert len(lib.all_names(enabled_only=True)) == 2

    img_c = photos / 'c.jpg'
    img_c.write_bytes(_make_jpg())
    lib.register_file('c.jpg')
    img_c.unlink()
    lib.unregister_files(['c.jpg'])

    svc = auto_classifier.AutoClassifierService(
        photo_root=photos,
        data_dir=data_dir,
        models_dir=tmp_path / 'models',
        rescan_url='',
        detector_factory=lambda: type(
            'NoFaceDet',
            (),
            {'detect_crops': lambda self, p, score_thresh=0.52: [], 'close': lambda self: None},
        )(),
    )
    assert svc.seed_before(old_ts - 60) == 0
    assert svc.run_once()['state'] == 'idle'

    # Every single sqlite3.Connection opened across both services must now be closed
    assert len(opened_connections) >= 10
    for idx, conn in enumerate(opened_connections):
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            conn.execute('SELECT 1')


def test_read_json_dict_and_atomic_write_json_edge_cases(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    missing = tmp_path / 'missing.json'
    default_template = {'k': 1}

    # Missing file returns fresh copy quietly (zero warning logs)
    res_missing = storage_utils.read_json_dict(missing, default=default_template)
    assert res_missing == {'k': 1}
    res_missing['k'] = 99
    assert default_template == {'k': 1}
    assert storage_utils.read_json_dict(missing, default=None) is None
    assert caplog.records == []

    # Atomic write JSON + UTF-8 BOM read
    target = tmp_path / 'nested' / 'cfg.json'
    storage_utils.atomic_write_json(target, {'name': '相册', 'v': 2}, indent=2)
    assert target.read_text(encoding='utf-8').endswith('\n')
    assert storage_utils.read_json_dict(target, default={}) == {'name': '相册', 'v': 2}

    bom_file = tmp_path / 'bom.json'
    bom_file.write_text('\ufeff{"ok": true}', encoding='utf-8')
    assert storage_utils.read_json_dict(bom_file, default={}) == {'ok': True}

    # Corrupt JSON and non-object JSON emit warnings and return fallback
    for bad in ('{truncated', '["list"]', '123', 'null'):
        caplog.clear()
        bom_file.write_text(bad, encoding='utf-8')
        assert storage_utils.read_json_dict(bom_file, default={'fallback': True}) == {'fallback': True}
        assert len(caplog.records) == 1

    # Failed atomic_write_json leaves no .pending files behind
    monkeypatch.setattr(storage_utils.os, 'replace', lambda _s, _d: (_ for _ in ()).throw(OSError('io fail')))
    with pytest.raises(OSError, match='io fail'):
        storage_utils.atomic_write_json(tmp_path / 'fail.json', {'x': 1})
    assert [p for p in tmp_path.iterdir() if 'pending' in p.name] == []


def test_calendar_service_survives_corrupt_json_and_rejects_malformed_seen(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(calendar_service, 'DATA', tmp_path)
    monkeypatch.setattr(calendar_service, 'attempts', {'中山南头': time.time()})
    client = frame_app.app.test_client()

    # Corrupt preferences.json, screen.json, and weather cache must NOT trigger HTTP 500
    (tmp_path / 'preferences.json').write_text('{power-loss-truncated', encoding='utf-8')
    (tmp_path / 'screen.json').write_text('["not-a-dict"]', encoding='utf-8')
    (tmp_path / 'weather-22.722-113.293.json').write_text('{bad-weather', encoding='utf-8')

    frame_resp = client.get('/api/frame')
    assert frame_resp.status_code == 200
    assert frame_resp.json['config']['city'] == '中山南头'
    assert frame_resp.json['screen'] == {}
    assert any('preferences.json' in rec.message for rec in caplog.records)

    assert client.get('/api/day').status_code == 200
    assert client.get('/api/weather').status_code == 200

    # Valid JSON dict with corrupt non-numeric 'at' field in weather cache also degrades safely
    (tmp_path / 'weather-22.722-113.293.json').write_text('{"at": "corrupt-ts"}', encoding='utf-8')
    w_resp = client.get('/api/weather')
    assert w_resp.status_code == 200

    # Repairing preferences via POST /api/frame works cleanly over corrupted file
    repaired_payload = dict(frame_resp.json['config'])
    save_resp = client.post('/api/frame', json=repaired_payload)
    assert save_resp.status_code == 200
    assert save_resp.json['config']['version'] == 1

    # /api/frame/seen rejects non-JSON, non-dict, missing version, string version, and bool version with 400
    assert client.post('/api/frame/seen', data='not-json', content_type='text/plain').status_code == 400
    assert client.post('/api/frame/seen', data='{broken', content_type='application/json').status_code == 400
    for invalid_seen in (None, [], 'str', {}, {'version': '1'}, {'version': True}):
        resp = client.post('/api/frame/seen', json=invalid_seen)
        assert resp.status_code == 400, f'expected 400 for {invalid_seen!r}, got {resp.status_code}'

    # Valid integer version succeeds with 204
    assert client.post('/api/frame/seen', json={'version': 1}).status_code == 204
    assert client.get('/api/frame').json['screen']['version'] == 1
