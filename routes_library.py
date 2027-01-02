"""Flask routes for media serving, uploads, library management, and classifier IPC."""
from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import time
from typing import Callable

from flask import Blueprint, Flask, abort, jsonify, redirect, render_template, request, send_from_directory, url_for

import library_index
from library_index import DEFAULT_SAMPLE_SIZE, PhotoLibrary, is_heic_filename, normalize_rel_path
import media_service
import runtime_config
from storage_utils import read_json_dict

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LibraryRuntime:
    """Dynamic runtime accessors bound by app.py so monkeypatches remain live."""

    get_image_dir: Callable[[], str]
    get_thumbnails_dir: Callable[[], Path]
    get_data_dir: Callable[[], Path]
    get_library: Callable[[], PhotoLibrary]
    get_lock_pool: Callable[[], media_service.KeyLockPool]
    read_settings: Callable[[], dict[str, int]]
    write_settings: Callable[[int, int, int, int, int, int], None]
    allowed_file: Callable[[str], bool]
    valid_path: Callable[[str], Path | None]
    recycle_image: Callable[[str], bool]
    image_names: Callable[[], list[str]]
    get_asset_version: Callable[[], str] = lambda: '1'


def _wants_json() -> bool:
    return request.accept_mimetypes.best == 'application/json'


def register_library_routes(flask_app: Flask, runtime: LibraryRuntime) -> Blueprint:
    """Create and register library/media Blueprint plus compatibility /upload endpoint."""
    bp = Blueprint('library', __name__)

    def _serve_profile(source: Path, clean_rel: str, profile: media_service.TranscodeProfile):
        try:
            cache_dir, target_name = media_service.ensure_cached_jpeg(
                source,
                clean_rel,
                runtime.get_thumbnails_dir(),
                profile,
                lock_pool=runtime.get_lock_pool(),
                async_prune=True,
            )
        except media_service.MediaTranscodeError:
            abort(422)
        has_version = bool(request.args.get('v'))
        max_age = 31536000 if has_version else profile.max_age
        response = send_from_directory(str(cache_dir), target_name, max_age=max_age, conditional=True)
        if has_version:
            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        return response

    @bp.route('/image/<path:filename>')
    def get_image(filename):
        clean = normalize_rel_path(filename)
        source = runtime.valid_path(clean) if clean else None
        if source is None:
            abort(404)
        if request.args.get('display') == '1' and not clean.lower().endswith('.gif'):
            return _serve_profile(source, clean, media_service.DISPLAY_PROFILE)
        if is_heic_filename(clean):
            return _serve_profile(source, clean, media_service.HEIC_PROFILE)
        response = send_from_directory(str(source.parent), source.name, conditional=True)
        if request.args.get('v'):
            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        return response

    @bp.route('/thumbnail/<path:filename>')
    def thumbnail(filename):
        clean = normalize_rel_path(filename)
        source = runtime.valid_path(clean) if clean else None
        if source is None:
            abort(404)
        return _serve_profile(source, clean, media_service.THUMBNAIL_PROFILE)

    def _handle_file_upload(settings: dict[str, int]):
        library = runtime.get_library()
        if not library.is_online():
            msg = '照片目录暂不可访问，请检查移动硬盘连接'
            if _wants_json():
                return jsonify(uploaded=[], errors=[{'name': '', 'message': msg}]), 503
            return redirect(url_for('upload_image', uploaded=0, failed=1))
        uploaded, errors = media_service.save_uploaded_files(
            request.files.getlist('file'),
            Path(runtime.get_image_dir()),
            settings,
            keep_original=(request.form.get('original') == '1'),
            allowed_file_fn=runtime.allowed_file,
            heif_supported=library_index.HEIF_SUPPORTED,
            register_fn=library.register_file,
        )
        if _wants_json():
            return jsonify(uploaded=uploaded, errors=errors), (200 if uploaded else 400)
        return redirect(url_for('upload_image', uploaded=len(uploaded), failed=len(errors)))

    def _handle_settings_update(settings: dict[str, int]):
        try:
            values = runtime_config.parse_settings_form(request.form, settings)
            runtime.write_settings(*values)
        except (KeyError, ValueError, TypeError):
            return jsonify(message='设置未保存，请检查数字范围'), 400
        if _wants_json():
            return jsonify(message='播放设置已保存')
        return redirect(url_for('upload_image', saved=1))

    def upload_image():
        settings = runtime.read_settings()
        if request.method == 'GET':
            return render_template(
                'upload.html',
                settings=settings,
                heif_supported=library_index.HEIF_SUPPORTED,
                asset_version=runtime.get_asset_version(),
            )
        if 'file' in request.files:
            return _handle_file_upload(settings)
        return _handle_settings_update(settings)

    @bp.route('/delete/<path:filename>', methods=['POST'])
    def delete_image(filename):
        runtime.recycle_image(filename)
        return redirect(url_for('upload_image'))

    @bp.route('/api/delete', methods=['POST'])
    def delete_batch():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify(message='请先选择要删除的照片'), 400
        names = data.get('filenames')
        if (
            not isinstance(names, list)
            or not names
            or len(names) > 1000
            or any(not isinstance(n, str) for n in names)
        ):
            return jsonify(message='请先选择要删除的照片'), 400
        deleted, failed = [], []
        for name in dict.fromkeys(names):
            try:
                (deleted if runtime.recycle_image(name) else failed).append(name)
            except OSError as exc:
                logger.warning('Failed to recycle %s: %s', name, exc)
                failed.append(name)
        return jsonify(deleted=deleted, failed=failed)

    @bp.route('/api/folders', methods=['GET', 'POST'])
    def library_folders():
        library = runtime.get_library()
        if request.method == 'POST':
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify(message='请提供有效的目录筛选列表'), 400
            if 'included_folders' in data:
                if not isinstance(data['included_folders'], list) or any(
                    not isinstance(x, str) for x in data['included_folders']
                ):
                    return jsonify(message='目录名称格式不正确'), 400
                library.save_filter(included_folders=data['included_folders'])
            elif 'excluded_folders' in data:
                if not isinstance(data['excluded_folders'], list) or any(
                    not isinstance(x, str) for x in data['excluded_folders']
                ):
                    return jsonify(message='目录名称格式不正确'), 400
                library.save_filter(excluded_folders=data['excluded_folders'])
            else:
                return jsonify(message='请提供有效的目录筛选列表'), 400
        response = jsonify(library.folders_summary())
        response.headers['Cache-Control'] = 'no-store'
        return response

    @bp.route('/api/rescan', methods=['POST'])
    def library_rescan():
        library = runtime.get_library()
        if not library.is_online():
            return jsonify(message='照片目录暂不可访问，请检查移动硬盘连接', online=False), 503
        if request.args.get('sync') == '1':
            library.sync(force=True)
        else:
            library.trigger_background_scan(force=True)
        return jsonify(library.folders_summary())

    @bp.route('/api/classifier', methods=['GET'])
    def classifier_status():
        status_file = runtime.get_data_dir() / 'classifier-status.json'
        if not status_file.is_file():
            return jsonify(available=False, alive=False, state='unavailable')
        data = read_json_dict(status_file, default=None, logger=logger)
        if data is None:
            return jsonify(available=False, alive=False, state='unavailable')
        last_check = float(data.get('last_check_at') or 0)
        state = data.get('state', 'unknown')
        alive = (state == 'running') or ((time.time() - last_check) <= 420.0)
        data['available'] = True
        data['alive'] = alive
        response = jsonify(data)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @bp.route('/api/classifier/run', methods=['POST'])
    def classifier_trigger():
        trigger = runtime.get_data_dir() / 'classifier.trigger'
        runtime_config.atomic_write_text(trigger, f'{time.time():.3f}\n', encoding='utf-8')
        return jsonify(triggered=True, message='已发送立即归类指令，新照片将在数秒内开始识别')

    @bp.route('/api/photos')
    def photo_list():
        library = runtime.get_library()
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

    @bp.route('/api/playlist')
    def playback_playlist():
        library = runtime.get_library()
        try:
            sample = int(request.args.get('sample', DEFAULT_SAMPLE_SIZE))
        except ValueError:
            sample = DEFAULT_SAMPLE_SIZE
        include_meta = request.args.get('meta') == '1'
        result = library.playlist_batch(sample_size=sample, include_meta=include_meta)
        response = jsonify(result['items'])
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Library-Total'] = str(result['total'])
        response.headers['X-Library-Version'] = result['version']
        response.headers['X-Library-Sampled'] = '1' if result['sampled'] else '0'
        response.headers['X-Library-Online'] = '1' if result['online'] else '0'
        return response

    @bp.route('/images')
    def get_images():
        return jsonify(runtime.image_names())

    flask_app.register_blueprint(bp)
    # Keep unprefixed endpoint name 'upload_image' for url_for('upload_image') compatibility.
    flask_app.add_url_rule('/upload', endpoint='upload_image', view_func=upload_image, methods=['GET', 'POST'])
    return bp
