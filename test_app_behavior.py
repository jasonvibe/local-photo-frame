"""Behavior-pinning tests for Proposal 1 (splitting app.py & unifying media transcode cache)."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import io
import json
import os
from pathlib import Path
import time

from flask import url_for
from PIL import Image
import pytest

import app as module
import auto_classifier
from display_control import DisplayScheduler
import library_index


@pytest.fixture
def env(tmp_path, monkeypatch):
    photos = tmp_path / 'images'
    recycle = tmp_path / 'recycle'
    thumbs = tmp_path / 'thumbnails'
    photos.mkdir()
    recycle.mkdir()
    thumbs.mkdir()
    monkeypatch.setattr(module, 'IMAGE_DIRECTORY', str(photos))
    monkeypatch.setattr(module, 'RECYCLE', recycle)
    monkeypatch.setattr(module, 'THUMBNAILS', thumbs)
    monkeypatch.setattr(module, 'SETTINGS_FILE', str(tmp_path / 'settings.txt'))
    return module.app.test_client(), photos, recycle, thumbs, tmp_path


def _make_jpg(size=(600, 400), color='#336699', orient=1):
    buf = io.BytesIO()
    im = Image.new('RGB', size, color)
    exif = Image.Exif()
    if orient != 1:
        exif[274] = orient
    im.save(buf, 'JPEG', exif=exif, quality=92)
    return buf.getvalue()


def _make_rgba_png(size=(2400, 1200)):
    im = Image.new('RGBA', size, (0, 0, 0, 0))
    solid = Image.new('RGBA', (size[0] // 2, size[1]), (30, 90, 200, 255))
    im.paste(solid, (size[0] // 2, 0))
    buf = io.BytesIO()
    im.save(buf, 'PNG')
    return buf.getvalue()


def _make_palette_png_with_transparency(size=(200, 100)):
    im = Image.new('P', size, 0)
    im.putpalette([255, 0, 0, 0, 255, 0] + [0, 0, 0] * 254)
    for x in range(size[0] // 2, size[0]):
        for y in range(size[1]):
            im.putpixel((x, y), 1)
    buf = io.BytesIO()
    im.save(buf, 'PNG', transparency=0)
    return buf.getvalue()


def _make_gif(size=(320, 240)):
    buf = io.BytesIO()
    f1 = Image.new('P', size, 1)
    f1.putpalette([0, 0, 0, 220, 40, 40] + [0, 0, 0] * 254)
    f2 = Image.new('P', size, 1)
    f2.putpalette([0, 0, 0, 40, 220, 40] + [0, 0, 0] * 254)
    f1.save(buf, 'GIF', save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Storage configuration & runtime settings
# ---------------------------------------------------------------------------


def test_storage_defaults_and_auto_classifier_photo_root_precedence(tmp_path, monkeypatch):
    storage_file = tmp_path / 'frame-data' / 'storage.json'
    monkeypatch.setattr(module, 'STORAGE_CONFIG_FILE', storage_file)
    monkeypatch.setattr(auto_classifier, 'DEFAULT_DATA_DIR', tmp_path / 'frame-data')
    monkeypatch.delenv('PHOTO_FRAME_IMAGE_DIR', raising=False)
    monkeypatch.delenv('PHOTO_FRAME_RECYCLE_DIR', raising=False)

    # Missing storage.json -> module defaults
    assert module._load_storage_defaults() == (str(module.BASE / 'images'), module.BASE / 'recycle')
    assert auto_classifier.load_photo_root() == auto_classifier.BASE / 'images'

    # Valid storage.json with UTF-8 BOM
    storage_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_img = str(tmp_path / 'ext_photos')
    cfg_rec = str(tmp_path / 'ext_recycle')
    storage_file.write_text(
        '\ufeff' + json.dumps({'image_dir': cfg_img, 'recycle_dir': cfg_rec}),
        encoding='utf-8',
    )
    assert module._load_storage_defaults() == (cfg_img, Path(cfg_rec))
    assert auto_classifier.load_photo_root() == Path(cfg_img)

    # Environment variables take precedence over storage.json
    env_img = str(tmp_path / 'env_photos')
    env_rec = str(tmp_path / 'env_recycle')
    monkeypatch.setenv('PHOTO_FRAME_IMAGE_DIR', env_img)
    monkeypatch.setenv('PHOTO_FRAME_RECYCLE_DIR', env_rec)
    assert module._load_storage_defaults() == (env_img, Path(env_rec))
    assert auto_classifier.load_photo_root() == Path(env_img)

    # Corrupt JSON falls back cleanly to defaults
    monkeypatch.delenv('PHOTO_FRAME_IMAGE_DIR', raising=False)
    monkeypatch.delenv('PHOTO_FRAME_RECYCLE_DIR', raising=False)
    storage_file.write_text('{bad json', encoding='utf-8')
    assert module._load_storage_defaults() == (str(module.BASE / 'images'), module.BASE / 'recycle')
    assert auto_classifier.load_photo_root() == auto_classifier.BASE / 'images'

    # Non-dict JSON in storage.json falls back cleanly in app._load_storage_defaults
    storage_file.write_text('["not", "a", "dict"]', encoding='utf-8')
    assert module._load_storage_defaults() == (str(module.BASE / 'images'), module.BASE / 'recycle')


def test_configure_storage_updates_independently(tmp_path, monkeypatch):
    orig_img = str(tmp_path / 'orig_img')
    orig_rec = tmp_path / 'orig_rec'
    monkeypatch.setattr(module, 'IMAGE_DIRECTORY', orig_img)
    monkeypatch.setattr(module, 'RECYCLE', orig_rec)

    new_img = tmp_path / 'new_img'
    module.configure_storage(image_dir=new_img)
    assert module.IMAGE_DIRECTORY == str(new_img)
    assert module.RECYCLE == orig_rec

    new_rec = str(tmp_path / 'new_rec')
    module.configure_storage(recycle_dir=new_rec)
    assert module.IMAGE_DIRECTORY == str(new_img)
    assert module.RECYCLE == Path(new_rec)

    module.configure_storage()
    assert module.IMAGE_DIRECTORY == str(new_img)
    assert module.RECYCLE == Path(new_rec)


def test_settings_read_write_defaults_bom_and_endpoint(env):
    client, _, _, _, tmp_path = env
    expected_defaults = {
        'nextImage': 15,
        'refreshImages': 10,
        'imageWidth': 1920,
        'imageHeight': 1280,
        'rotateImages': 0,
        'qrEnabled': 1,
    }
    assert module.read_settings() == expected_defaults
    assert client.get('/settings').json == expected_defaults

    # BOM + unknown keys + malformed integer lines are ignored safely
    settings_path = tmp_path / 'settings.txt'
    settings_path.write_text(
        '\ufeffnextImage=25\nrefreshImages=bad\nunknownKey=999\nrotateImages=90\nqrEnabled=0\n',
        encoding='utf-8',
    )
    assert module.read_settings() == {
        'nextImage': 25,
        'refreshImages': 10,
        'imageWidth': 1920,
        'imageHeight': 1280,
        'rotateImages': 90,
        'qrEnabled': 0,
    }

    module.write_settings(30, 60, 1600, 900, 180, 1)
    assert not (tmp_path / 'settings.txt.pending').exists()
    assert client.get('/settings').json == {
        'nextImage': 30,
        'refreshImages': 60,
        'imageWidth': 1600,
        'imageHeight': 900,
        'rotateImages': 180,
        'qrEnabled': 1,
    }


# ---------------------------------------------------------------------------
# 2. Media transcode & cache pipeline
# ---------------------------------------------------------------------------


def test_rgba_and_palette_png_background_compositing_and_dimensions(env):
    client, photos, _, _, _ = env
    alpha_bytes = _make_rgba_png((2400, 1200))
    (photos / 'alpha.png').write_bytes(alpha_bytes)

    # Thumbnail composites transparency onto WHITE and scales to <= 480
    thumb_resp = client.get('/thumbnail/alpha.png')
    assert thumb_resp.status_code == 200
    assert thumb_resp.mimetype == 'image/jpeg'
    assert 'max-age=86400' in thumb_resp.headers.get('Cache-Control', '')
    thumb_img = Image.open(io.BytesIO(thumb_resp.data))
    assert thumb_img.size == (480, 240)
    tr, tg, tb = thumb_img.getpixel((10, 10))
    assert min(tr, tg, tb) >= 245

    # Display mode composites transparency onto BLACK and downscales to <= 1920
    disp_resp = client.get('/image/alpha.png?display=1')
    assert disp_resp.status_code == 200
    assert disp_resp.mimetype == 'image/jpeg'
    assert 'max-age=86400' in disp_resp.headers.get('Cache-Control', '')
    assert 'ETag' in disp_resp.headers
    disp_img = Image.open(io.BytesIO(disp_resp.data))
    assert disp_img.size == (1920, 960)
    dr, dg, db = disp_img.getpixel((10, 10))
    assert max(dr, dg, db) <= 10
    assert (photos / 'alpha.png').read_bytes() == alpha_bytes

    # Conditional 304 for display cache
    cached = client.get('/image/alpha.png?display=1', headers={'If-None-Match': disp_resp.headers['ETag']})
    assert cached.status_code == 304

    # Small RGBA PNG is NOT upscaled in display mode
    (photos / 'small.png').write_bytes(_make_rgba_png((400, 300)))
    small_resp = client.get('/image/small.png?display=1')
    assert small_resp.status_code == 200
    assert Image.open(io.BytesIO(small_resp.data)).size == (400, 300)

    # Palette PNG with transparency composites onto BLACK in display mode
    (photos / 'pal.png').write_bytes(_make_palette_png_with_transparency((200, 100)))
    pal_resp = client.get('/image/pal.png?display=1')
    assert pal_resp.status_code == 200
    pal_img = Image.open(io.BytesIO(pal_resp.data))
    pr, pg, pb = pal_img.getpixel((10, 10))
    assert max(pr, pg, pb) <= 10


def test_gif_display_mode_serves_original_without_transcode(env):
    client, photos, _, thumbs, _ = env
    raw_gif = _make_gif((320, 240))
    (photos / 'anim.gif').write_bytes(raw_gif)

    resp = client.get('/image/anim.gif?display=1')
    assert resp.status_code == 200
    assert resp.mimetype == 'image/gif'
    assert resp.data == raw_gif
    assert not (thumbs / 'display').exists() or list((thumbs / 'display').glob('*.jpg')) == []


def test_heic_full_vs_display_transcode_and_etag(env, monkeypatch):
    client, photos, _, thumbs, _ = env
    monkeypatch.setattr(library_index, 'HEIF_SUPPORTED', True)
    raw = _make_jpg(size=(2400, 1600), orient=6)
    (photos / 'large.heic').write_bytes(raw)

    # Default HEIC route preserves full transposed dimensions in thumbnails/heic
    full_resp = client.get('/image/large.heic')
    assert full_resp.status_code == 200
    assert full_resp.mimetype == 'image/jpeg'
    assert 'max-age=86400' in full_resp.headers.get('Cache-Control', '')
    assert Image.open(io.BytesIO(full_resp.data)).size == (1600, 2400)
    assert len(list((thumbs / 'heic').glob('*.jpg'))) == 1
    assert client.get('/image/large.heic', headers={'If-None-Match': full_resp.headers['ETag']}).status_code == 304

    # ?display=1 HEIC downscales <= 1920 in thumbnails/display
    disp_resp = client.get('/image/large.heic?display=1')
    assert disp_resp.status_code == 200
    assert disp_resp.mimetype == 'image/jpeg'
    assert Image.open(io.BytesIO(disp_resp.data)).size == (1280, 1920)
    assert len(list((thumbs / 'display').glob('*.jpg'))) == 1
    assert (photos / 'large.heic').read_bytes() == raw


def test_media_cache_hits_avoid_redecoding_and_invalidate_on_source_change(env, monkeypatch):
    client, photos, _, _, _ = env
    monkeypatch.setattr(library_index, 'HEIF_SUPPORTED', True)
    (photos / 'pic.jpg').write_bytes(_make_jpg(size=(2400, 1200)))
    (photos / 'pic.heic').write_bytes(_make_jpg(size=(800, 600)))

    assert client.get('/thumbnail/pic.jpg').status_code == 200
    assert client.get('/image/pic.jpg?display=1').status_code == 200
    assert client.get('/image/pic.heic').status_code == 200

    def forbid_open(*args, **kwargs):
        raise AssertionError('cache hit should not reopen source image')

    with monkeypatch.context() as m:
        m.setattr(Image, 'open', forbid_open)
        assert client.get('/thumbnail/pic.jpg').status_code == 200
        assert client.get('/image/pic.jpg?display=1').status_code == 200
        assert client.get('/image/pic.heic').status_code == 200

    # Replace source file with different size/dimensions -> cache key changes
    (photos / 'pic.jpg').write_bytes(_make_jpg(size=(1000, 1000), color='#993322'))
    refreshed = client.get('/thumbnail/pic.jpg')
    assert refreshed.status_code == 200
    assert Image.open(io.BytesIO(refreshed.data)).size == (480, 480)


def test_corrupt_media_returns_422_and_leaves_no_pending_files(env, monkeypatch):
    client, photos, _, thumbs, _ = env
    monkeypatch.setattr(library_index, 'HEIF_SUPPORTED', True)
    for name in ('broken.jpg', 'broken.png', 'broken.heic'):
        (photos / name).write_bytes(b'not-a-valid-image-file')

    assert client.get('/thumbnail/broken.jpg').status_code == 422
    assert client.get('/image/broken.jpg?display=1').status_code == 422
    assert client.get('/image/broken.png?display=1').status_code == 422
    assert client.get('/image/broken.heic').status_code == 422
    assert client.get('/thumbnail/broken.heic').status_code == 422

    pending_leftovers = [p for p in thumbs.rglob('*') if 'pending' in p.name]
    assert pending_leftovers == []

    # Missing, ignored, and traversal paths return 404 on both endpoints
    for bad in ('missing.jpg', '._hidden.jpg', '../settings.txt'):
        assert client.get('/image/' + bad).status_code == 404
        assert client.get('/thumbnail/' + bad).status_code == 404


def test_concurrent_media_requests_same_and_distinct_images(env):
    _, photos, _, thumbs, _ = env
    for idx in range(4):
        (photos / f'c{idx}.jpg').write_bytes(_make_jpg(size=(2200, 1100), color=f'#{idx * 50:02x}6688'))

    targets = [
        ('/thumbnail/c0.jpg', (480, 240)),
        ('/thumbnail/c0.jpg', (480, 240)),
        ('/thumbnail/c0.jpg', (480, 240)),
        ('/thumbnail/c0.jpg', (480, 240)),
        ('/image/c0.jpg?display=1', (1920, 960)),
        ('/image/c0.jpg?display=1', (1920, 960)),
        ('/thumbnail/c1.jpg', (480, 240)),
        ('/thumbnail/c2.jpg', (480, 240)),
        ('/image/c3.jpg?display=1', (1920, 960)),
    ]

    def fetch(item):
        url, expected_size = item
        with module.app.test_client() as local_client:
            resp = local_client.get(url)
            assert resp.status_code == 200
            img = Image.open(io.BytesIO(resp.data))
            assert img.size == expected_size
            return resp.status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fetch, targets))

    assert results == [200] * len(targets)
    assert [p for p in thumbs.rglob('*') if 'pending' in p.name] == []


def test_display_cache_prunes_oldest_files_beyond_threshold(env):
    import media_service

    client, photos, _, thumbs, _ = env
    disp_dir = thumbs / 'display'
    disp_dir.mkdir(parents=True, exist_ok=True)
    base_ts = 1_700_000_000

    # Pre-seed 600 dummy cache entries (display max_files=500, prune_slack=100 -> trigger threshold > 600)
    for i in range(600):
        p = disp_dir / f'seed_{i:03d}.jpg'
        p.write_bytes(b'x')
        os.utime(p, (base_ts + i, base_ts + i))

    # 1st new display render produces 601st entry (> 600) -> async background prune down to 500
    (photos / 'trigger.jpg').write_bytes(_make_jpg(size=(2400, 1200)))
    resp = client.get('/image/trigger.jpg?display=1')
    assert resp.status_code == 200
    media_service.wait_for_prune()

    remaining = {p.name for p in disp_dir.glob('*.jpg')}
    assert len(remaining) == 500
    assert 'seed_000.jpg' not in remaining
    assert 'seed_100.jpg' not in remaining
    assert 'seed_599.jpg' in remaining


def test_image_ratio_compat_helper(tmp_path):
    portrait_exif = tmp_path / 'rot.jpg'
    portrait_exif.write_bytes(_make_jpg(size=(1200, 800), orient=6))
    normal = tmp_path / 'norm.jpg'
    normal.write_bytes(_make_jpg(size=(1200, 800), orient=1))
    broken = tmp_path / 'broken.jpg'
    broken.write_bytes(b'corrupt')

    module.image_ratio.cache_clear()
    st_rot = portrait_exif.stat()
    st_norm = normal.stat()
    st_broken = broken.stat()
    assert module.image_ratio(str(portrait_exif), st_rot.st_mtime_ns, st_rot.st_size) == pytest.approx(800 / 1200)
    assert module.image_ratio(str(normal), st_norm.st_mtime_ns, st_norm.st_size) == pytest.approx(1200 / 800)
    assert module.image_ratio(str(broken), st_broken.st_mtime_ns, st_broken.st_size) is None
    assert module.image_ratio(str(tmp_path / 'missing.jpg'), 0, 0) is None


# ---------------------------------------------------------------------------
# 3. Upload, settings form validation, and delete endpoints
# ---------------------------------------------------------------------------


def test_upload_non_original_resizes_raster_but_preserves_heic(env, monkeypatch):
    client, photos, _, _, _ = env
    monkeypatch.setattr(library_index, 'HEIF_SUPPORTED', True)
    module.write_settings(15, 10, 640, 480, 0, 1)

    # JPEG with EXIF orient=6 (1600x1200 -> transposed 1200x1600 -> fits 640x480 as 360x480)
    res_jpg = client.post(
        '/upload',
        data={'file': (io.BytesIO(_make_jpg(size=(1600, 1200), orient=6)), 'tall.jpg'), 'original': '0'},
        headers={'Accept': 'application/json'},
    )
    assert res_jpg.status_code == 200
    jpg_name = res_jpg.json['uploaded'][0]
    with Image.open(photos / jpg_name) as saved_jpg:
        assert saved_jpg.size == (360, 480)

    # PNG resized within 640x480
    res_png = client.post(
        '/upload',
        data={'file': (io.BytesIO(_make_rgba_png((1600, 1200))), 'wide.png'), 'original': '0'},
        headers={'Accept': 'application/json'},
    )
    assert res_png.status_code == 200
    png_name = res_png.json['uploaded'][0]
    with Image.open(photos / png_name) as saved_png:
        assert saved_png.format == 'PNG'
        assert saved_png.size == (640, 480)

    # GIF resized within 640x480 and stays GIF
    res_gif = client.post(
        '/upload',
        data={'file': (io.BytesIO(_make_gif((800, 600))), 'big.gif'), 'original': '0'},
        headers={'Accept': 'application/json'},
    )
    assert res_gif.status_code == 200
    gif_name = res_gif.json['uploaded'][0]
    with Image.open(photos / gif_name) as saved_gif:
        assert saved_gif.format == 'GIF'
        assert saved_gif.size == (640, 480)

    # HEIC skips resize even when original='0'
    raw_heic = _make_jpg(size=(1600, 1200))
    res_heic = client.post(
        '/upload',
        data={'file': (io.BytesIO(raw_heic), 'keep.heic'), 'original': '0'},
        headers={'Accept': 'application/json'},
    )
    assert res_heic.status_code == 200
    heic_name = res_heic.json['uploaded'][0]
    assert (photos / heic_name).read_bytes() == raw_heic


def test_upload_rejects_file_over_50mb_without_leftover_pending(env):
    client, photos, _, _, _ = env
    oversized = io.BytesIO(b'\x00' * (50 * 1024 * 1024 + 1))
    res = client.post(
        '/upload',
        data={'file': (oversized, 'huge.jpg'), 'original': '1'},
        headers={'Accept': 'application/json'},
    )
    assert res.status_code == 400
    assert res.json['uploaded'] == []
    assert '50 MB' in res.json['errors'][0]['message']
    assert list(photos.iterdir()) == []


def test_html_form_redirects_for_upload_settings_and_delete(env, monkeypatch):
    client, photos, recycle, _, tmp_path = env
    html_headers = {'Accept': 'text/html'}

    # HTML file upload -> 302 redirect to /upload?uploaded=1&failed=0
    up = client.post(
        '/upload',
        data={'file': (io.BytesIO(_make_jpg()), 'photo.jpg'), 'original': '1'},
        headers=html_headers,
    )
    assert up.status_code == 302
    assert up.headers['Location'].endswith('/upload?uploaded=1&failed=0')
    saved_names = client.get('/images').json
    assert len(saved_names) == 1

    # HTML settings update -> 302 redirect to /upload?saved=1
    form = dict(nextImage='20', refreshImages='30', imageWidth='1280', imageHeight='720', rotateImages='90')
    st = client.post('/upload', data=form, headers=html_headers)
    assert st.status_code == 302
    assert st.headers['Location'].endswith('/upload?saved=1')
    assert module.read_settings()['nextImage'] == 20

    # POST /delete/<path> -> 302 redirect to /upload & moves to recycle
    dl = client.post('/delete/' + saved_names[0], headers=html_headers)
    assert dl.status_code == 302
    assert dl.headers['Location'].endswith('/upload')
    assert client.get('/images').json == []
    assert len(list(recycle.iterdir())) == 1

    # Offline HTML upload -> 302 redirect to /upload?uploaded=0&failed=1
    monkeypatch.setattr(module, 'IMAGE_DIRECTORY', str(tmp_path / 'offline_dir'))
    off = client.post(
        '/upload',
        data={'file': (io.BytesIO(_make_jpg()), 'offline.jpg'), 'original': '1'},
        headers=html_headers,
    )
    assert off.status_code == 302
    assert off.headers['Location'].endswith('/upload?uploaded=0&failed=1')


def test_settings_boundaries_and_qr_preservation(env):
    client, _, _, _, _ = env
    json_headers = {'Accept': 'application/json'}

    # Inclusive lower bounds + qrEnabled=0
    low = dict(nextImage='3', refreshImages='5', imageWidth='320', imageHeight='320', rotateImages='0', qrEnabled='0')
    r_low = client.post('/upload', data=low, headers=json_headers)
    assert r_low.status_code == 200
    assert r_low.json == {'message': '播放设置已保存'}
    assert module.read_settings()['qrEnabled'] == 0

    # Omitting qrEnabled preserves existing value (0)
    high = dict(nextImage='300', refreshImages='3600', imageWidth='8192', imageHeight='8192', rotateImages='270')
    assert client.post('/upload', data=high, headers=json_headers).status_code == 200
    assert module.read_settings() == {
        'nextImage': 300,
        'refreshImages': 3600,
        'imageWidth': 8192,
        'imageHeight': 8192,
        'rotateImages': 270,
        'qrEnabled': 0,
    }

    # Out-of-bounds values all rejected with 400
    valid = dict(nextImage='15', refreshImages='10', imageWidth='1920', imageHeight='1280', rotateImages='0', qrEnabled='1')
    bad_overrides = [
        {'nextImage': '2'},
        {'nextImage': '301'},
        {'refreshImages': '4'},
        {'refreshImages': '3601'},
        {'imageWidth': '319'},
        {'imageWidth': '8193'},
        {'imageHeight': '319'},
        {'imageHeight': '8193'},
        {'rotateImages': '45'},
        {'qrEnabled': '2'},
    ]
    for override in bad_overrides:
        res = client.post('/upload', data={**valid, **override}, headers=json_headers)
        assert res.status_code == 400, f'expected 400 for {override}'


def test_delete_batch_validation_edges(env):
    client, _, _, _, _ = env
    for payload in ([], {}, {'filenames': [123]}, {'filenames': [f'{i}.jpg' for i in range(1001)]}):
        res = client.post('/api/delete', json=payload)
        assert res.status_code == 400
        assert res.json == {'message': '请先选择要删除的照片'}


# ---------------------------------------------------------------------------
# 4. Library, classifier, display, QR & compatibility facade contracts
# ---------------------------------------------------------------------------


def test_folders_rescan_photos_and_playlist_edges(env, monkeypatch):
    client, photos, _, _, tmp_path = env

    # /api/folders validation & no-store header
    for bad in ([], {}, {'included_folders': 'root'}, {'included_folders': [1]}, {'excluded_folders': [1]}):
        assert client.post('/api/folders', json=bad).status_code == 400
    get_folders = client.get('/api/folders')
    assert get_folders.status_code == 200
    assert get_folders.headers['Cache-Control'] == 'no-store'

    # /api/rescan?sync=1 picks up newly added file synchronously; async returns 200
    (photos / 'fresh.jpg').write_bytes(_make_jpg())
    sync_res = client.post('/api/rescan?sync=1')
    assert sync_res.status_code == 200
    assert sync_res.json['total'] == 1
    assert client.post('/api/rescan').status_code == 200

    # /api/photos invalid page/size -> 400; clamping + Cache-Control: no-store
    assert client.get('/api/photos?page=abc').status_code == 400
    assert client.get('/api/photos?page=1&size=xyz').status_code == 400
    clamped = client.get('/api/photos?page=0&size=999')
    assert clamped.status_code == 200
    assert clamped.headers['Cache-Control'] == 'no-store'
    assert clamped.json['page'] == 1 and clamped.json['size'] == 100

    # /api/playlist invalid sample param falls back gracefully with all 5 headers
    pl = client.get('/api/playlist?sample=notanint')
    assert pl.status_code == 200
    assert pl.headers['Cache-Control'] == 'no-store'
    assert pl.headers['X-Library-Total'] == '1'
    assert pl.headers['X-Library-Version']
    assert pl.headers['X-Library-Sampled'] == '0'
    assert pl.headers['X-Library-Online'] == '1'

    # Offline /api/rescan -> 503
    monkeypatch.setattr(module, 'IMAGE_DIRECTORY', str(tmp_path / 'offline_dir'))
    offline = client.post('/api/rescan')
    assert offline.status_code == 503
    assert offline.json['online'] is False


def test_classifier_status_corrupt_and_liveness(env):
    client, _, _, _, tmp_path = env
    data_dir = tmp_path / 'frame-data'
    data_dir.mkdir(exist_ok=True)
    status_file = data_dir / 'classifier-status.json'

    for bad_text in ('{broken', '[]'):
        status_file.write_text(bad_text, encoding='utf-8')
        resp = client.get('/api/classifier')
        assert resp.status_code == 200
        assert resp.json == {'available': False, 'alive': False, 'state': 'unavailable'}

    # Stale idle -> alive=False
    old_ts = int(time.time()) - 500
    status_file.write_text(json.dumps({'state': 'idle', 'last_check_at': old_ts}), encoding='utf-8')
    stale = client.get('/api/classifier')
    assert stale.status_code == 200
    assert stale.headers['Cache-Control'] == 'no-store'
    assert stale.json['available'] is True and stale.json['alive'] is False

    # Running stays alive even if last_check_at is old
    status_file.write_text(json.dumps({'state': 'running', 'last_check_at': old_ts}), encoding='utf-8')
    running = client.get('/api/classifier')
    assert running.json['available'] is True and running.json['alive'] is True


def test_display_and_schedule_message_branches(env, monkeypatch):
    client, _, _, _, tmp_path = env

    class FakeDisplay:
        def __init__(self, *, available=True, off=False, fail_set=False, ignore_set=False):
            self.available = available
            self.off = off
            self.fail_set = fail_set
            self.ignore_set = ignore_set

        def status(self):
            return {'available': self.available, 'off': self.off, 'state': 'off' if self.off else 'on', 'message': None}

        def set_off(self, off):
            if self.fail_set:
                raise OSError('set_off failed')
            if not self.ignore_set:
                self.off = bool(off)
            return self.status()

    # Normal messages when schedule disabled
    now = [datetime(2026, 12, 28, 12, 0)]
    display = FakeDisplay(off=False)
    scheduler = DisplayScheduler(lambda: display, lambda: tmp_path / 'frame-data', now_getter=lambda: now[0])
    monkeypatch.setattr(module, 'display_control', display)
    monkeypatch.setattr(module, 'display_scheduler', scheduler)

    r_off = client.post('/api/display', json={'off': True})
    assert r_off.status_code == 200 and r_off.headers['Cache-Control'] == 'no-store'
    assert '已进入兼容息屏' in r_off.json['message']
    r_on = client.post('/api/display', json={'off': False})
    assert '已恢复照片和自动亮度' in r_on.json['message']

    # Enable daytime schedule 08:00-22:00 at 12:00, then manual off -> manual_off override message
    client.post('/api/display/schedule', json={'enabled': True, 'start': '08:00', 'end': '22:00'})
    m_off = client.post('/api/display', json={'off': True})
    assert m_off.json['schedule']['override'] == 'manual_off'
    assert '本次亮屏时段内保持息屏' in m_off.json['message']

    # Cross-midnight schedule message includes "次日"
    cm = client.post('/api/display/schedule', json={'enabled': True, 'start': '18:00', 'end': '02:00'})
    assert cm.status_code == 200
    assert '次日 02:00' in cm.json['message']

    # Available display whose apply fails -> applied=False & retry message
    display.fail_set = True
    retry = client.post('/api/display/schedule', json={'enabled': True, 'start': '08:00', 'end': '22:00'})
    assert retry.status_code == 200
    assert retry.json['applied'] is False
    assert '将在后台重试应用' in retry.json['message']

    # Unconfirmed manual toggle returns waiting message
    unconfirmed = FakeDisplay(off=False, ignore_set=True)
    monkeypatch.setattr(module, 'display_control', unconfirmed)
    unc = client.post('/api/display', json={'off': True})
    assert unc.json['confirmed'] is False
    assert '等待系统确认屏幕状态' in unc.json['message']


def test_endpoint_names_management_url_and_compat_exports(env, monkeypatch):
    client, _, _, _, _ = env

    # Endpoint name 'upload_image' must remain resolvable after Blueprint split
    with module.app.test_request_context('/'):
        assert url_for('upload_image') == '/upload'

    # Explicit private FRAME_BIND (10.x / 172.16.x) works without LAN_PORT or socket
    monkeypatch.setitem(module.app.config, 'LAN_PORT', None)
    for host, port in (('10.0.0.5', 8080), ('172.16.0.9', 4567)):
        monkeypatch.setitem(module.app.config, 'FRAME_BIND', (host, port))
        with module.app.test_request_context('/'):
            assert module.management_url() == f'http://{host}:{port}/upload'

    # Public IP and socket error return None
    monkeypatch.setitem(module.app.config, 'FRAME_BIND', ('8.8.8.8', 4444))
    with module.app.test_request_context('/'):
        assert module.management_url() is None

    monkeypatch.setitem(module.app.config, 'FRAME_BIND', ('0.0.0.0', 4444))

    class FailingSocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def connect(self, target):
            raise OSError('no route')

    monkeypatch.setattr(module.socket, 'socket', lambda *args: FailingSocket())
    with module.app.test_request_context('/'):
        assert module.management_url() is None

    qr_resp = client.get('/api/management-qr')
    assert qr_resp.status_code == 200
    assert qr_resp.headers['Cache-Control'] == 'no-store'

    # Module-level compatibility facade symbols required by server.py and existing tests
    required_symbols = (
        'app',
        'IMAGE_DIRECTORY',
        'RECYCLE',
        'THUMBNAILS',
        'SETTINGS_FILE',
        'display_control',
        'display_scheduler',
        'library',
        'read_settings',
        'write_settings',
        'image_ratio',
        'management_url',
        'qr_image',
        'configure_storage',
        'allowed_file',
        'valid_path',
        'recycle_image',
    )
    for sym in required_symbols:
        assert hasattr(module, sym), f'missing compatibility export: app.{sym}'

    # Smoke-check compat helper behaviors
    assert module.allowed_file('a.jpg') is True
    assert module.allowed_file('a.bmp') is False
    photos = Path(module.IMAGE_DIRECTORY)
    (photos / 'compat.jpg').write_bytes(_make_jpg())
    assert module.valid_path('compat.jpg') == (photos / 'compat.jpg').resolve()
    assert module.valid_path('../settings.txt') is None
    assert module.recycle_image('compat.jpg') is True
    assert module.recycle_image('compat.jpg') is False
