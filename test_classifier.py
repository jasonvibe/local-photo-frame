import json
import os
import time
from pathlib import Path

import pytest
from PIL import Image

import app as module
import auto_classifier


def _write_jpg(path: Path, age_seconds: float = 120.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new('RGB', (64, 64), '#336699')
    im.save(path, 'JPEG')
    ts = time.time() - age_seconds
    os.utime(path, (ts, ts))


class _FakeDetector:
    def __init__(self, face_map: dict[str, list]):
        self.face_map = face_map
        self.closed = False

    def detect_crops(self, path: Path, score_thresh: float = 0.52):
        return self.face_map.get(path.name, [])

    def close(self):
        self.closed = True


class _FakeRecognizer:
    def __init__(self, score_seq: list[tuple[float, float]]):
        self.score_seq = list(score_seq)
        self.closed = False

    def score_crop(self, crop_u8):
        return self.score_seq.pop(0)

    def close(self):
        self.closed = True


def _dummy_crop():
    return b'crop112'


def test_two_stage_skips_recognizer_when_no_faces(tmp_path):
    photos = tmp_path / 'photos'
    data = tmp_path / 'data'
    _write_jpg(photos / 'landscape.jpg')
    rec_called = {'count': 0}

    def rec_factory():
        rec_called['count'] += 1
        return _FakeRecognizer([])

    svc = auto_classifier.AutoClassifierService(
        photo_root=photos,
        data_dir=data,
        models_dir=tmp_path / 'models',
        rescan_url='',
        detector_factory=lambda: _FakeDetector({'landscape.jpg': []}),
        recognizer_factory=rec_factory,
    )
    res = svc.run_once()
    assert res['state'] == 'idle'
    assert res['last_batch']['scanned'] == 1
    assert res['last_batch']['other'] == 1
    assert rec_called['count'] == 0
    assert (photos / 'landscape.jpg').exists()


def test_routing_collision_manifest_and_rescan(tmp_path, monkeypatch):
    photos = tmp_path / 'photos'
    data = tmp_path / 'data'
    _write_jpg(photos / 'kid.jpg')
    _write_jpg(photos / 'maybe.jpg')
    _write_jpg(photos / 'other.jpg')
    # Pre-create collision file in AI归档\根目录
    _write_jpg(photos / '精选相册' / 'AI归档' / '根目录' / 'kid.jpg')

    rescanned = {'called': 0}
    monkeypatch.setattr(auto_classifier.AutoClassifierService, '_notify_rescan', lambda self: rescanned.__setitem__('called', rescanned['called'] + 1))

    det_map = {
        'kid.jpg': [(_dummy_crop(), 0.90, 80.0)],
        'maybe.jpg': [(_dummy_crop(), 0.70, 50.0)],
        'other.jpg': [(_dummy_crop(), 0.85, 70.0)],
    }
    # Pending sorted newest-first; make exact mtimes deterministic
    now = time.time()
    for idx, name in enumerate(('kid.jpg', 'maybe.jpg', 'other.jpg')):
        ts = now - 100 - idx * 10
        os.utime(photos / name, (ts, ts))

    scores = [(0.68, 0.62), (0.43, 0.36), (0.12, 0.08)]
    det = _FakeDetector(det_map)
    rec = _FakeRecognizer(scores)

    svc = auto_classifier.AutoClassifierService(
        photo_root=photos,
        data_dir=data,
        models_dir=tmp_path / 'models',
        rescan_url='http://127.0.0.1:4567/api/rescan',
        detector_factory=lambda: det,
        recognizer_factory=lambda: rec,
        free_ram_fn=lambda: 500,
    )
    res = svc.run_once()
    assert det.closed is True and rec.closed is True
    assert res['counts'] == {'high': 1, 'review': 1, 'other': 1, 'error': 0}
    assert rescanned['called'] == 1
    assert not (photos / 'kid.jpg').exists()
    assert (photos / '精选相册' / 'AI归档' / '根目录' / 'kid_ai1.jpg').exists()
    assert (photos / '待复核' / '根目录' / 'maybe.jpg').exists()
    assert (photos / 'other.jpg').exists()

    manifest = (photos / '.archive_manifest_auto.jsonl').read_text(encoding='utf-8').splitlines()
    assert len(manifest) == 2


def test_settle_guard_and_seed_before_and_low_ram_defer(tmp_path):
    photos = tmp_path / 'photos'
    data = tmp_path / 'data'
    _write_jpg(photos / 'old.jpg', age_seconds=500)
    _write_jpg(photos / 'fresh.jpg', age_seconds=5)
    _write_jpg(photos / 'ready.jpg', age_seconds=120)

    svc = auto_classifier.AutoClassifierService(
        photo_root=photos,
        data_dir=data,
        models_dir=tmp_path / 'models',
        rescan_url='',
        min_age_seconds=45.0,
        min_free_ram_mb=200,
        detector_factory=lambda: _FakeDetector({'ready.jpg': [(_dummy_crop(), 0.9, 60.0)]}),
        recognizer_factory=lambda: (_ for _ in ()).throw(AssertionError('should defer when low RAM')),
        free_ram_fn=lambda: 120,
    )
    seeded = svc.seed_before(time.time() - 300)
    assert seeded == 1  # only old.jpg

    res = svc.run_once()
    assert res['state'] == 'deferred_low_ram'
    assert res['pending'] == 1
    assert (photos / 'fresh.jpg').exists()
    assert (photos / 'ready.jpg').exists()


def test_offline_drive_sets_offline_state(tmp_path):
    svc = auto_classifier.AutoClassifierService(
        photo_root=tmp_path / 'missing_drive',
        data_dir=tmp_path / 'data',
        models_dir=tmp_path / 'models',
        rescan_url='',
    )
    res = svc.run_once()
    assert res['state'] == 'offline'


def test_classifier_api_endpoints(tmp_path, monkeypatch):
    photos = tmp_path / 'photos'
    photos.mkdir()
    monkeypatch.setattr(module, 'IMAGE_DIRECTORY', str(photos))
    monkeypatch.setattr(module, 'RECYCLE', tmp_path / 'recycle')
    monkeypatch.setattr(module, 'SETTINGS_FILE', str(tmp_path / 'settings.txt'))
    client = module.app.test_client()

    # Initially unavailable
    r0 = client.get('/api/classifier').json
    assert r0['available'] is False and r0['alive'] is False

    # Write status file
    data_dir = tmp_path / 'frame-data'
    data_dir.mkdir(exist_ok=True)
    (data_dir / 'classifier-status.json').write_text(
        json.dumps({'state': 'idle', 'last_check_at': int(time.time()), 'counts': {'high': 5, 'review': 2, 'other': 10, 'error': 0}}),
        encoding='utf-8',
    )
    r1 = client.get('/api/classifier').json
    assert r1['available'] is True and r1['alive'] is True and r1['counts']['high'] == 5

    # Trigger run creates trigger file
    r2 = client.post('/api/classifier/run')
    assert r2.status_code == 200 and r2.json['triggered'] is True
    assert (data_dir / 'classifier.trigger').is_file()


def test_classifier_config_json_overrides_defaults(tmp_path):
    photos = tmp_path / 'photos'
    data_dir = tmp_path / 'data'
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / 'classifier-config.json').write_text(
        json.dumps({
            'target_folder': '宝宝相册',
            'review_folder': '宝宝待确认',
            'prototypes_file': 'custom_prototypes.npz',
        }, ensure_ascii=False),
        encoding='utf-8',
    )
    svc = auto_classifier.AutoClassifierService(
        photo_root=photos,
        data_dir=data_dir,
        models_dir=tmp_path / 'models',
        rescan_url='',
    )
    assert svc.target_folder == '宝宝相册'
    assert svc.review_folder == '宝宝待确认'
    assert svc.prototypes_file == 'custom_prototypes.npz'
    assert svc.skip_top_folders == {'宝宝相册', '宝宝待确认'}
