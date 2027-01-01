"""Flask application assembly root and module-level compatibility facade."""
import base64
import io
import ipaddress
import socket
from functools import lru_cache
from pathlib import Path

import qrcode
from flask import Flask, url_for
from PIL import Image

import board_service
from board_service import BoardStore, create_board_blueprint
import calendar_service
from calendar_service import api as calendar_api
from display_control import DisplayControl, DisplayScheduler
import library_index
from library_index import (
    PhotoLibrary,
    move_to_recycle,
    normalize_rel_path,
    resolve_safe_path,
)
import media_service
from routes_display import DisplayRuntime, create_display_blueprint
from routes_library import LibraryRuntime, register_library_routes
import runtime_config

app = Flask(__name__)
app.register_blueprint(calendar_api)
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
board_store = BoardStore(data_dir_getter=_library_data_dir)
app.register_blueprint(create_board_blueprint(lambda: board_store))


def asset_version() -> str:
    """Compute a unified static asset version stamp from file mtimes."""
    static_dir = BASE / 'static'
    latest = 0
    try:
        for entry in static_dir.iterdir():
            if entry.is_file():
                latest = max(latest, entry.stat().st_mtime_ns)
    except OSError:
        return '1'
    return str(latest // 1_000_000) if latest else '1'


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


def recycle_image(filename):
    clean = normalize_rel_path(filename)
    path = valid_path(clean) if clean else None
    if path is None:
        return False
    move_to_recycle(path, Path(RECYCLE), clean)
    library.unregister_files([clean])
    return True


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


register_library_routes(
    app,
    LibraryRuntime(
        get_image_dir=lambda: IMAGE_DIRECTORY,
        get_thumbnails_dir=lambda: THUMBNAILS,
        get_data_dir=_library_data_dir,
        get_library=lambda: library,
        get_lock_pool=lambda: media_lock_pool,
        read_settings=read_settings,
        write_settings=write_settings,
        allowed_file=allowed_file,
        valid_path=valid_path,
        recycle_image=recycle_image,
        image_names=image_names,
        get_asset_version=asset_version,
    ),
)

app.register_blueprint(
    create_display_blueprint(
        DisplayRuntime(
            get_display_control=lambda: display_control,
            get_display_scheduler=lambda: display_scheduler,
            get_library=lambda: library,
            get_board_store=lambda: board_store,
            get_frame_prefs=calendar_service.prefs,
            read_settings=read_settings,
            management_url=management_url,
            qr_image=qr_image,
            get_asset_version=asset_version,
        )
    )
)


if __name__ == '__main__':
    from waitress import serve

    library.start_periodic_scanner()
    display_scheduler.start()
    serve(app, host='127.0.0.1', port=4444, threads=8)
