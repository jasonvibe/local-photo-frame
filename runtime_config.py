"""Runtime storage paths and playback settings persistence."""
from __future__ import annotations

import logging
import os
from pathlib import Path

from storage_utils import atomic_write_json, atomic_write_text, read_json_dict

logger = logging.getLogger(__name__)

__all__ = [
    'DEFAULT_SETTINGS',
    'SETTINGS_BOUNDS',
    'SETTINGS_KEYS',
    'VALID_QR_FLAGS',
    'VALID_ROTATIONS',
    'atomic_write_json',
    'atomic_write_text',
    'library_data_dir',
    'load_photo_root',
    'load_storage_defaults',
    'parse_settings_form',
    'read_settings',
    'write_settings',
]

DEFAULT_SETTINGS: dict[str, int] = {
    'nextImage': 15,
    'refreshImages': 10,
    'imageWidth': 1920,
    'imageHeight': 1280,
    'rotateImages': 0,
    'qrEnabled': 1,
}

SETTINGS_KEYS: tuple[str, ...] = (
    'nextImage',
    'refreshImages',
    'imageWidth',
    'imageHeight',
    'rotateImages',
    'qrEnabled',
)

SETTINGS_BOUNDS: dict[str, tuple[int, int]] = {
    'nextImage': (3, 300),
    'refreshImages': (5, 3600),
    'imageWidth': (320, 8192),
    'imageHeight': (320, 8192),
}

VALID_ROTATIONS: frozenset[int] = frozenset((0, 90, 180, 270))
VALID_QR_FLAGS: frozenset[int] = frozenset((0, 1))


def load_storage_defaults(
    base_dir: Path,
    storage_config_file: Path | None = None,
) -> tuple[str, Path]:
    """Resolve photo library and recycle directories from env vars, storage.json, or defaults."""
    base = Path(base_dir)
    config_path = (
        Path(storage_config_file)
        if storage_config_file is not None
        else (base / 'frame-data' / 'storage.json')
    )
    cfg = read_json_dict(config_path, default={}, logger=logger)
    image_dir = os.environ.get('PHOTO_FRAME_IMAGE_DIR') or cfg.get('image_dir') or str(base / 'images')
    recycle_dir = os.environ.get('PHOTO_FRAME_RECYCLE_DIR') or cfg.get('recycle_dir') or str(base / 'recycle')
    return str(image_dir), Path(recycle_dir)


def load_photo_root(base_dir: Path, data_dir: Path | None = None) -> Path:
    """Resolve only the configured photo library root directory."""
    config_file = (Path(data_dir) / 'storage.json') if data_dir is not None else None
    image_dir, _ = load_storage_defaults(base_dir, config_file)
    return Path(image_dir)


def library_data_dir(base_dir: Path, settings_file: str | Path) -> Path:
    """Derive the frame-data directory alongside settings_file."""
    base = Path(base_dir)
    settings_parent = Path(settings_file).resolve().parent
    if settings_parent != base:
        return settings_parent / 'frame-data'
    return base / 'frame-data'


def read_settings(settings_file: str | Path) -> dict[str, int]:
    """Read playback settings from settings.txt, falling back to defaults for missing/invalid keys."""
    settings = dict(DEFAULT_SETTINGS)
    path = Path(settings_file)
    if path.exists():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            key, _, value = line.partition('=')
            if key in settings:
                try:
                    settings[key] = int(value)
                except ValueError:
                    logger.warning('Ignoring invalid integer for %s in %s: %r', key, path, value)
    return settings


def write_settings(
    settings_file: str | Path,
    next_image: int,
    refresh_images: int,
    image_width: int,
    image_height: int,
    rotate_images: int,
    qr_enabled: int,
) -> None:
    """Persist playback settings atomically."""
    values = (next_image, refresh_images, image_width, image_height, rotate_images, qr_enabled)
    content = ''.join(f'{k}={v}\n' for k, v in zip(SETTINGS_KEYS, values))
    atomic_write_text(settings_file, content, encoding='utf-8')


def parse_settings_form(form, current_settings: dict[str, int]) -> tuple[int, int, int, int, int, int]:
    """Parse and validate playback settings submitted via form data."""
    parsed = [int(form[key]) for key in SETTINGS_KEYS[:5]]
    for key, value in zip(SETTINGS_KEYS[:4], parsed[:4]):
        low, high = SETTINGS_BOUNDS[key]
        if not low <= value <= high:
            raise ValueError(f'{key} out of range [{low}, {high}]')
    if parsed[4] not in VALID_ROTATIONS:
        raise ValueError(f'rotateImages must be one of {sorted(VALID_ROTATIONS)}')
    qr_enabled = int(form.get('qrEnabled', current_settings['qrEnabled']))
    if qr_enabled not in VALID_QR_FLAGS:
        raise ValueError('qrEnabled must be 0 or 1')
    return (parsed[0], parsed[1], parsed[2], parsed[3], parsed[4], qr_enabled)
