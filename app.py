import base64
import io
import ipaddress
import json
import os
import socket
import time
from functools import lru_cache
from pathlib import Path

import qrcode
from flask import Flask, abort, jsonify, redirect, render_template, request, send_from_directory, url_for
from PIL import Image

from calendar_service import api
from display_control import DisplayControl, DisplayScheduler
import library_index
from library_index import (
    DEFAULT_SAMPLE_SIZE,
    HEIF_SUPPORTED,
    PhotoLibrary,
    is_heic_filename,
    move_to_recycle,
    normalize_rel_path,
    resolve_safe_path,
)
import media_service
import runtime_config

app = Flask(__name__)
app.register_blueprint(api)
display_control = DisplayControl()
BASE = Path(__file__).resolve().parent
STORAGE_CONFIG_FILE = BASE / 'frame-data' / 'storage.json'
SETTINGS_FILE = str(BASE / 'settings.txt')
THUMBNAILS = BASE / 'thumbnails'
media_lock_pool = media_service.KeyLockPool()


def _load_storage_defaults():
    return runtime_config.load_storage_defaults(BASE, STORAGE_CONFIG_FILE)


IMAGE_DIRECTORY, RECYCLE = _load_storage_defaults()
ALLOWED_EXTENSIONS = library_index.allowed_extensions()

THUMBNAILS.mkdir(exist_ok=True)
if Path(IMAGE_DIRECTORY) == BASE / 'images':
    Path(IMAGE_DIRECTORY).mkdir(exist_ok=True)
if RECYCLE == BASE / 'recycle':
    RECYCLE.mkdir(exist_ok=True)


def configure_storage(image_dir=None, recycle_dir=None):
    global IMAGE_DIRECTORY, RECYCLE
    if image_dir:
        IMAGE_DIRECTORY = str(image_dir)
    if recycle_dir:
        RECYCLE = Path(recycle_dir)


def _library_data_dir():
    return runtime_config.library_data_dir(BASE, SETTINGS_FILE)


display_scheduler = DisplayScheduler(
    display_getter=lambda: display_control,
    data_dir_getter=_library_data_dir,
)
display_control.set_on_local_wake(lambda: display_scheduler.record_manual_state(False))


library = PhotoLibrary(
    root_getter=lambda: IMAGE_DIRECTORY,
    data_dir_getter=_library_data_dir,
    recycle_getter=lambda: RECYCLE,
)


def allowed_file(filename):
    return library_index.allowed_file(filename)


def read_settings():
    return runtime_config.read_settings(SETTINGS_FILE)


def write_settings(next_image, refresh_images, image_width, image_height, rotate_images, qr_enabled):
    runtime_config.write_settings(
        SETTINGS_FILE,
        next_image,
        refresh_images,
        image_width,
        image_height,
        rotate_images,
        qr_enabled,
    )


def image_names():
    return library.all_names(enabled_only=True)


def valid_path(filename):
    if not library.is_online():
        return None
    return resolve_safe_path(Path(IMAGE_DIRECTORY), filename)


def wants_json():
    return request.accept_mimetypes.best == 'application/json'


@app.route('/api/display', methods=['GET', 'POST'])
def display_power():
    if request.method == 'GET':
        status = dict(display_control.status())
        status['schedule'] = display_scheduler.status()
        response = jsonify(status)
        response.headers['Cache-Control'] = 'no-store'
        return response
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get('off')) is not bool:
        return jsonify(message='请指定息屏开关状态'), 400
    try:
        status = dict(display_control.set_off(data['off']))
    except OSError:
        return jsonify(message='屏幕控制失败，请稍后重试或触碰 相框设备 唤醒屏幕'), 503
    status['confirmed'] = status['off'] is data['off']
    if status['confirmed']:
        schedule = display_scheduler.record_manual_state(data['off'])
    else:
        schedule = display_scheduler.status()
    status['schedule'] = schedule
    if not status['confirmed']:
        status['message'] = '指令已发送，等待系统确认屏幕状态'
    elif schedule.get('override') == 'manual_on':
        status['message'] = '已手动亮屏，本次息屏时段内保持显示'
    elif schedule.get('override') == 'manual_off':
        status['message'] = '已手动进入兼容息屏，本次亮屏时段内保持息屏'
    else:
        status['message'] = (
            '已进入兼容息屏（黑屏、最低背光，保持联网）' if data['off'] else '已恢复照片和自动亮度'
        )
    response = jsonify(status)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/display/schedule', methods=['GET', 'POST'])
def display_schedule_api():
    if request.method == 'GET':
        response = jsonify(display_scheduler.status())
        response.headers['Cache-Control'] = 'no-store'
        return response
    data = request.get_json(silent=True)
    try:
        schedule, disp_status, applied = display_scheduler.update_schedule(data)
    except ValueError as err:
        return jsonify(message=str(err)), 400
    if not schedule['enabled']:
        message = '已关闭定时显示，屏幕状态保持不变'
    else:
        end_label = f"次日 {schedule['end']}" if schedule['cross_midnight'] else schedule['end']
        window_text = f"{schedule['start']}–{end_label}"
        if not disp_status or not disp_status.get('available'):
            message = f'已保存显示时间（{window_text}），当前设备暂不支持屏幕控制'
        elif applied:
            action_text = '已保持亮屏显示' if schedule['in_window'] else '已进入兼容息屏'
            message = f'已保存显示时间（{window_text}），当前{action_text}'
        else:
            message = f'已保存显示时间（{window_text}），将在后台重试应用'
    response = jsonify(schedule=schedule, display=disp_status, applied=applied, message=message)
    response.headers['Cache-Control'] = 'no-store'
    return response


def _serve_profile(source: Path, clean_rel: str, profile: media_service.TranscodeProfile):
    try:
        cache_dir, target_name = media_service.ensure_cached_jpeg(
            source,
            clean_rel,
            THUMBNAILS,
            profile,
            lock_pool=media_lock_pool,
        )
    except media_service.MediaTranscodeError:
        abort(422)
    return send_from_directory(str(cache_dir), target_name, max_age=profile.max_age, conditional=True)


@app.route('/image/<path:filename>')
def get_image(filename):
    clean = normalize_rel_path(filename)
    source = valid_path(clean) if clean else None
    if source is None:
        abort(404)
    if request.args.get('display') == '1' and not clean.lower().endswith('.gif'):
        return _serve_profile(source, clean, media_service.DISPLAY_PROFILE)
    if is_heic_filename(clean):
        return _serve_profile(source, clean, media_service.HEIC_PROFILE)
    return send_from_directory(str(source.parent), source.name, conditional=True)


@app.route('/thumbnail/<path:filename>')
def thumbnail(filename):
    clean = normalize_rel_path(filename)
    source = valid_path(clean) if clean else None
    if source is None:
        abort(404)
    return _serve_profile(source, clean, media_service.THUMBNAIL_PROFILE)


def _handle_file_upload(settings):
    if not library.is_online():
        msg = '照片目录暂不可访问，请检查移动硬盘连接'
        if wants_json():
            return jsonify(uploaded=[], errors=[{'name': '', 'message': msg}]), 503
        return redirect(url_for('upload_image', uploaded=0, failed=1))
    uploaded, errors = media_service.save_uploaded_files(
        request.files.getlist('file'),
        Path(IMAGE_DIRECTORY),
        settings,
        keep_original=(request.form.get('original') == '1'),
        allowed_file_fn=allowed_file,
        heif_supported=library_index.HEIF_SUPPORTED,
        register_fn=library.register_file,
    )
    if wants_json():
        return jsonify(uploaded=uploaded, errors=errors), (200 if uploaded else 400)
    return redirect(url_for('upload_image', uploaded=len(uploaded), failed=len(errors)))


def _handle_settings_update(settings):
    try:
        values = runtime_config.parse_settings_form(request.form, settings)
        write_settings(*values)
    except (KeyError, ValueError, TypeError):
        return jsonify(message='设置未保存，请检查数字范围'), 400
    if wants_json():
        return jsonify(message='播放设置已保存')
    return redirect(url_for('upload_image', saved=1))


@app.route('/upload', methods=['GET', 'POST'])
def upload_image():
    settings = read_settings()
    if request.method == 'GET':
        return render_template('upload.html', settings=settings, heif_supported=library_index.HEIF_SUPPORTED)
    if 'file' in request.files:
        return _handle_file_upload(settings)
    return _handle_settings_update(settings)


def recycle_image(filename):
    clean = normalize_rel_path(filename)
    path = valid_path(clean) if clean else None
    if path is None:
        return False
    move_to_recycle(path, Path(RECYCLE), clean)
    library.unregister_files([clean])
    return True


@app.route('/delete/<path:filename>', methods=['POST'])
def delete_image(filename):
    recycle_image(filename)
    return redirect(url_for('upload_image'))


@app.route('/api/delete', methods=['POST'])
def delete_batch():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(message='请先选择要删除的照片'), 400
    names = data.get('filenames')
    if not isinstance(names, list) or not names or len(names) > 1000 or any(not isinstance(n, str) for n in names):
        return jsonify(message='请先选择要删除的照片'), 400
    deleted, failed = [], []
    for name in dict.fromkeys(names):
        try:
            (deleted if recycle_image(name) else failed).append(name)
        except OSError:
            failed.append(name)
    return jsonify(deleted=deleted, failed=failed)


@app.route('/api/folders', methods=['GET', 'POST'])
def library_folders():
    if request.method == 'POST':
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(message='请提供有效的目录筛选列表'), 400
        if 'included_folders' in data:
            if not isinstance(data['included_folders'], list) or any(not isinstance(x, str) for x in data['included_folders']):
                return jsonify(message='目录名称格式不正确'), 400
            library.save_filter(included_folders=data['included_folders'])
        elif 'excluded_folders' in data:
            if not isinstance(data['excluded_folders'], list) or any(not isinstance(x, str) for x in data['excluded_folders']):
                return jsonify(message='目录名称格式不正确'), 400
            library.save_filter(excluded_folders=data['excluded_folders'])
        else:
            return jsonify(message='请提供有效的目录筛选列表'), 400
    response = jsonify(library.folders_summary())
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/rescan', methods=['POST'])
def library_rescan():
    if not library.is_online():
        return jsonify(message='照片目录暂不可访问，请检查移动硬盘连接', online=False), 503
    if request.args.get('sync') == '1':
        library.sync(force=True)
    else:
        library.trigger_background_scan(force=True)
    return jsonify(library.folders_summary())


@app.route('/api/classifier', methods=['GET'])
def classifier_status():
    status_file = _library_data_dir() / 'classifier-status.json'
    if not status_file.is_file():
        return jsonify(available=False, alive=False, state='unavailable')
    try:
        data = json.loads(status_file.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError('invalid json')
    except (OSError, ValueError):
        return jsonify(available=False, alive=False, state='unavailable')
    last_check = float(data.get('last_check_at') or 0)
    state = data.get('state', 'unknown')
    alive = (state == 'running') or ((time.time() - last_check) <= 420.0)
    data['available'] = True
    data['alive'] = alive
    response = jsonify(data)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/classifier/run', methods=['POST'])
def classifier_trigger():
    data_dir = _library_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    trigger = data_dir / 'classifier.trigger'
    trigger.write_text(f'{time.time():.3f}\n', encoding='utf-8')
    return jsonify(triggered=True, message='已发送立即归类指令，新照片将在数秒内开始识别')


@app.route('/api/photos')
def photo_list():
    page_arg = request.args.get('page')
    q = request.args.get('q', '')
    folder = request.args.get('folder')
    sort = request.args.get('sort', 'new')
    if page_arg is None:
        return jsonify(library.query_photos(q=q, folder=folder, sort=sort, page=None))
    try:
        page = max(1, int(page_arg))
        size = max(1, min(int(request.args.get('size', 24)), 100))
    except ValueError:
        return jsonify(message='分页参数无效'), 400
    response = jsonify(library.query_photos(q=q, folder=folder, sort=sort, page=page, size=size))
    response.headers['Cache-Control'] = 'no-store'
    return response


@lru_cache(maxsize=2048)
def image_ratio(path, modified_ns, size):
    # Kept for backward compatibility with existing tests and direct callers.
    try:
        with Image.open(path) as source:
            width, height = source.size
            if source.getexif().get(274, 1) in (5, 6, 7, 8):
                width, height = height, width
            return width / height
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


@app.route('/api/playlist')
def playback_playlist():
    try:
        sample = int(request.args.get('sample', DEFAULT_SAMPLE_SIZE))
    except ValueError:
        sample = DEFAULT_SAMPLE_SIZE
    result = library.playlist_batch(sample_size=sample)
    response = jsonify(result['items'])
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Library-Total'] = str(result['total'])
    response.headers['X-Library-Version'] = result['version']
    response.headers['X-Library-Sampled'] = '1' if result['sampled'] else '0'
    response.headers['X-Library-Online'] = '1' if result['online'] else '0'
    return response


@app.route('/images')
def get_images():
    return jsonify(image_names())


LAN_NETWORKS = tuple(map(ipaddress.ip_network, ('192.168.0.0/16', '10.0.0.0/8', '172.16.0.0/12')))


def management_url():
    host, port = app.config.get('FRAME_BIND', ('127.0.0.1', 4444))
    if app.config.get('LAN_PORT'):
        host, port = '0.0.0.0', app.config['LAN_PORT']
    try:
        if host == '0.0.0.0':
            # Ask the OS which local interface owns the default route. No packet is sent.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(('192.0.2.1', 9))
                host = sock.getsockname()[0]
        address = ipaddress.IPv4Address(host)
    except (OSError, ValueError):
        return None
    if any(address in network for network in LAN_NETWORKS):
        return f'http://{address}:{port}{url_for("upload_image")}'
    return None


@lru_cache(maxsize=4)
def qr_image(url):
    buffer = io.BytesIO()
    qrcode.make(url, box_size=6, border=4).save(buffer, format='PNG')
    return base64.b64encode(buffer.getvalue()).decode('ascii')


@app.get('/api/management-qr')
def management_qr():
    url = management_url() if read_settings()['qrEnabled'] == 1 else None
    response = jsonify(image=qr_image(url) if url else None)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/settings')
def get_settings():
    return jsonify(read_settings())


@app.route('/')
def index():
    return render_template('gallery.html', images=[], settings=read_settings())


if __name__ == '__main__':
    from waitress import serve

    library.start_periodic_scanner()
    display_scheduler.start()
    serve(app, host='127.0.0.1', port=4444, threads=8)
