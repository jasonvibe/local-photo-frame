import io
from pathlib import Path
import pytest
from PIL import Image

import app as module
import library_index


@pytest.fixture
def env(tmp_path, monkeypatch):
    photos = tmp_path / 'E_photos'
    recycle = tmp_path / 'E_recycle'
    thumbs = tmp_path / 'thumbnails'
    photos.mkdir()
    recycle.mkdir()
    thumbs.mkdir()
    monkeypatch.setattr(module, 'IMAGE_DIRECTORY', str(photos))
    monkeypatch.setattr(module, 'RECYCLE', recycle)
    monkeypatch.setattr(module, 'THUMBNAILS', thumbs)
    monkeypatch.setattr(module, 'SETTINGS_FILE', str(tmp_path / 'settings.txt'))
    return module.app.test_client(), photos, recycle


def make_jpg(size=(600, 400), color='#225588', orient=1):
    buf = io.BytesIO()
    im = Image.new('RGB', size, color)
    exif = Image.Exif()
    if orient != 1:
        exif[274] = orient
    im.save(buf, 'JPEG', exif=exif, quality=90)
    return buf.getvalue()


def test_recursive_scan_filters_appledouble_and_videos(env):
    client, photos, _ = env
    (photos / 'root.jpg').write_bytes(make_jpg())
    (photos / '._root.jpg').write_bytes(b'appledouble junk')
    (photos / '.DS_Store').write_bytes(b'junk')
    (photos / 'clip.mp4').write_bytes(b'video')
    cam = photos / '相机' / '2025'
    cam.mkdir(parents=True)
    (cam / 'nested.jpg').write_bytes(make_jpg((400, 600)))
    (cam / '._nested.jpg').write_bytes(b'appledouble junk')
    work = photos / '工作'
    work.mkdir()
    (work / 'site.png').write_bytes(make_jpg())
    sysdir = photos / '$RECYCLE.BIN'
    sysdir.mkdir()
    (sysdir / 'ignored.jpg').write_bytes(make_jpg())

    folders = client.get('/api/folders').json
    assert folders['online'] is True
    assert folders['total'] == 3
    assert folders['enabled_total'] == 3
    by_key = {f['key']: f for f in folders['folders']}
    assert by_key['']['count'] == 1
    assert by_key['相机']['count'] == 1
    assert by_key['工作']['count'] == 1
    assert '$RECYCLE.BIN' not in by_key

    # Nested photo and thumbnail work; AppleDouble and traversal are blocked
    assert client.get('/image/相机/2025/nested.jpg').status_code == 200
    assert client.get('/thumbnail/相机/2025/nested.jpg').status_code == 200
    assert client.get('/image/._root.jpg').status_code == 404
    assert client.get('/image/相机/2025/._nested.jpg').status_code == 404
    assert client.get('/image/../settings.txt').status_code == 404


def test_folder_exclusion_and_server_pagination(env):
    client, photos, recycle = env
    (photos / 'a.jpg').write_bytes(make_jpg())
    (photos / '家人').mkdir()
    (photos / '家人' / 'kid1.jpg').write_bytes(make_jpg())
    (photos / '家人' / 'kid2.jpg').write_bytes(make_jpg())
    (photos / '工作').mkdir()
    (photos / '工作' / 'work1.jpg').write_bytes(make_jpg())

    # Exclude 工作
    res = client.post('/api/folders', json={'excluded_folders': ['工作']})
    assert res.status_code == 200
    assert res.json['total'] == 4
    assert res.json['enabled_total'] == 3

    playlist = client.get('/api/playlist')
    names = {item['name'] for item in playlist.json}
    assert names == {'a.jpg', '家人/kid1.jpg', '家人/kid2.jpg'}
    assert '工作/work1.jpg' not in names

    # Paginated API with folder & search filters
    page1 = client.get('/api/photos?page=1&size=2&folder=__all__').json
    assert page1['total'] == 4 and page1['filtered_total'] == 4 and page1['pages'] == 2
    assert len(page1['items']) == 2

    only_enabled = client.get('/api/photos?page=1&size=10&folder=__enabled__').json
    assert only_enabled['filtered_total'] == 3

    only_kid = client.get('/api/photos?page=1&size=10&folder=家人&q=kid2').json
    assert [x['name'] for x in only_kid['items']] == ['家人/kid2.jpg']

    # Delete nested photo moves it to external recycle dir and removes from index
    deleted = client.post('/api/delete', json={'filenames': ['家人/kid1.jpg']}).json
    assert deleted == {'deleted': ['家人/kid1.jpg'], 'failed': []}
    assert not (photos / '家人' / 'kid1.jpg').exists()
    recycled_files = list(recycle.iterdir())
    assert len(recycled_files) == 1 and '家人__kid1.jpg' in recycled_files[0].name
    assert client.get('/api/folders').json['total'] == 3


def test_whitelist_hides_new_folders_by_default(env):
    client, photos, _ = env
    (photos / '家人').mkdir()
    (photos / '家人' / 'c1.jpg').write_bytes(make_jpg())
    (photos / '工作').mkdir()
    (photos / '工作' / 'w1.jpg').write_bytes(make_jpg())

    res = client.post('/api/folders', json={'included_folders': ['家人']})
    assert res.status_code == 200
    assert res.json['filter_mode'] == 'include'
    assert res.json['enabled_total'] == 1

    # Add a brand new folder later -> must stay hidden by default!
    (photos / '待复核').mkdir()
    (photos / '待复核' / 'm1.jpg').write_bytes(make_jpg())
    summary = client.get('/api/folders').json
    assert summary['total'] == 3
    assert summary['enabled_total'] == 1
    by_key = {f['key']: f for f in summary['folders']}
    assert by_key['家人']['enabled'] is True
    assert by_key['工作']['enabled'] is False
    assert by_key['待复核']['enabled'] is False
    assert {x['name'] for x in client.get('/api/playlist').json} == {'家人/c1.jpg'}


def test_large_library_sampling_mode(env, monkeypatch):
    client, photos, _ = env
    monkeypatch.setattr(library_index, 'SMALL_LIBRARY_THRESHOLD', 4)
    for i in range(8):
        (photos / f'img_{i:02d}.jpg').write_bytes(make_jpg())

    res = client.get('/api/playlist?sample=5')
    assert res.status_code == 200
    assert res.headers['X-Library-Sampled'] == '1'
    assert res.headers['X-Library-Total'] == '8'
    assert len(res.json) == 5


def test_heic_transcoding_preserves_original(env, monkeypatch):
    client, photos, _ = env
    monkeypatch.setattr(library_index, 'HEIF_SUPPORTED', True)
    # PIL can open JPEG bytes regardless of extension, simulating pillow-heif opener
    heic_file = photos / 'iphone_pic.heic'
    raw = make_jpg((800, 600), orient=6)
    heic_file.write_bytes(raw)

    resp = client.get('/image/iphone_pic.heic')
    assert resp.status_code == 200
    assert resp.mimetype == 'image/jpeg'
    decoded = Image.open(io.BytesIO(resp.data))
    assert decoded.size == (600, 800)  # EXIF transposed for browser display
    assert heic_file.read_bytes() == raw  # original untouched

    thumb = client.get('/thumbnail/iphone_pic.heic')
    assert thumb.status_code == 200


def test_offline_drive_graceful_degradation(tmp_path, monkeypatch):
    missing = tmp_path / 'nonexistent_drive'
    monkeypatch.setattr(module, 'IMAGE_DIRECTORY', str(missing))
    monkeypatch.setattr(module, 'RECYCLE', tmp_path / 'recycle')
    monkeypatch.setattr(module, 'THUMBNAILS', tmp_path / 'thumbnails')
    monkeypatch.setattr(module, 'SETTINGS_FILE', str(tmp_path / 'settings.txt'))
    client = module.app.test_client()

    pl = client.get('/api/playlist')
    assert pl.status_code == 200
    assert pl.json == []
    assert pl.headers['X-Library-Online'] == '0'

    folders = client.get('/api/folders').json
    assert folders['online'] is False
    assert folders['folders'] == []

    photos = client.get('/api/photos?page=1&size=24').json
    assert photos['online'] is False
    assert photos['items'] == []

    upload = client.post(
        '/upload',
        data={'file': (io.BytesIO(make_jpg()), 'a.jpg'), 'original': '1'},
        headers={'Accept': 'application/json'},
    )
    assert upload.status_code == 503


def test_display_mode_downscales_large_image_without_modifying_original(env):
    client, photos, _ = env
    raw = make_jpg(size=(3000, 2000), color='#338855')
    big = photos / 'big.jpg'
    big.write_bytes(raw)

    # Default returns exact original bytes
    orig_resp = client.get('/image/big.jpg')
    assert orig_resp.status_code == 200
    assert orig_resp.data == raw

    # ?display=1 returns screen-fitted JPEG <= 1920px and leaves original untouched
    disp_resp = client.get('/image/big.jpg?display=1')
    assert disp_resp.status_code == 200
    assert disp_resp.mimetype == 'image/jpeg'
    decoded = Image.open(io.BytesIO(disp_resp.data))
    assert decoded.size == (1920, 1280)
    assert big.read_bytes() == raw

    # ?v= enables immutable long-lived cache header
    v_resp = client.get('/image/big.jpg?display=1&v=12345')
    assert v_resp.status_code == 200
    assert 'immutable' in v_resp.headers.get('Cache-Control', '')


def test_playlist_meta_exif_and_idle_content_version_stability(env):
    client, photos, _ = env
    album = photos / '桂林秋游'
    album.mkdir()
    buf = io.BytesIO()
    im = Image.new('RGB', (1200, 800), '#446688')
    exif = Image.Exif()
    exif[272] = 'iPhone 15 Pro'
    exif[306] = '2024:10:03 09:30:00'
    im.save(buf, 'JPEG', exif=exif, quality=90)
    (album / 'river.jpg').write_bytes(buf.getvalue())

    # Default /api/playlist preserves legacy {name, r} contract
    legacy = client.get('/api/playlist')
    assert legacy.status_code == 200
    assert legacy.json == [{'name': '桂林秋游/river.jpg', 'r': 1.5}]
    v1 = legacy.headers['X-Library-Version']

    # ?meta=1 returns enriched EXIF & album metadata
    enriched = client.get('/api/playlist?meta=1')
    assert enriched.status_code == 200
    item = enriched.json[0]
    assert item['name'] == '桂林秋游/river.jpg'
    assert item['folder'] == '桂林秋游'
    assert item['taken_at'] == '2024-10-03'
    assert item['camera'] == 'iPhone 15 Pro'
    assert isinstance(item['v'], int) and item['v'] > 0

    # Idle sync with zero disk changes does NOT bump content_version or rewrite SQLite
    db_file = module._library_data_dir() / 'library.db'
    before_mtime = db_file.stat().st_mtime_ns
    assert module.library.sync(force=True) is True
    after_ver = client.get('/api/display-state').json['library']['content_version']
    assert after_ver == v1
    assert db_file.stat().st_mtime_ns == before_mtime
