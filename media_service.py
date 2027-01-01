"""Unified media transcoding cache pipeline and upload file processor."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import threading
import time
import uuid

from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.utils import secure_filename

from library_index import is_heic_filename

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
UPLOAD_FORMATS: dict[str, str] = {
    'jpg': 'JPEG',
    'jpeg': 'JPEG',
    'png': 'PNG',
    'gif': 'GIF',
}


class MediaTranscodeError(Exception):
    """Raised when an image cannot be decoded or transcoded."""


class KeyLockPool:
    """Per-key mutual exclusion pool with automatic cleanup of idle keys."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[str, list] = {}

    @contextmanager
    def acquire(self, key: str):
        with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._entries[key] = entry
            entry[1] += 1
            lock = entry[0]
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._guard:
                entry[1] -= 1
                if entry[1] == 0:
                    self._entries.pop(key, None)


@dataclass(frozen=True)
class TranscodeProfile:
    """Declarative specification for a cached JPEG render target."""

    name: str
    subdir: str
    key_prefix: str
    max_size: tuple[int, int] | None
    quality: int
    background: str | None
    draft_mode: str
    max_files: int | None
    prune_slack: int = 100
    max_age: int = 86400


HEIC_PROFILE = TranscodeProfile(
    name='heic',
    subdir='heic',
    key_prefix='heic:',
    max_size=None,
    quality=92,
    background=None,
    draft_mode='none',
    max_files=500,
    prune_slack=100,
)

DISPLAY_PROFILE = TranscodeProfile(
    name='display',
    subdir='display',
    key_prefix='disp:',
    max_size=(1920, 1920),
    quality=88,
    background='black',
    draft_mode='jpeg',
    max_files=500,
    prune_slack=100,
)

THUMBNAIL_PROFILE = TranscodeProfile(
    name='thumbnail',
    subdir='',
    key_prefix='',
    max_size=(480, 480),
    quality=83,
    background='white',
    draft_mode='non_heic',
    max_files=2000,
    prune_slack=200,
)

DEFAULT_LOCK_POOL = KeyLockPool()
LRU_TOUCH_INTERVAL_SECONDS = 3600.0
_PRUNE_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='media-prune')
_PRUNE_GUARD = threading.Lock()
_PRUNE_QUEUED: set[Path] = set()
_PRUNE_FUTURES: list = []


def _touch_lru(target: Path) -> None:
    """Refresh cached file mtime at most once per hour to provide real LRU eviction."""
    try:
        mtime = target.stat().st_mtime
        if (time.time() - mtime) >= LRU_TOUCH_INTERVAL_SECONDS:
            os.utime(target, None)
    except OSError:
        pass


def schedule_cache_prune(cache_dir: Path, max_files: int, prune_slack: int = 100) -> None:
    """Schedule cache directory pruning on a single background worker without blocking requests."""
    resolved = cache_dir.resolve()
    with _PRUNE_GUARD:
        if resolved in _PRUNE_QUEUED:
            return
        _PRUNE_QUEUED.add(resolved)

        def _run() -> int:
            try:
                return prune_cache_dir(cache_dir, max_files=max_files, prune_slack=prune_slack)
            finally:
                with _PRUNE_GUARD:
                    _PRUNE_QUEUED.discard(resolved)

        future = _PRUNE_EXECUTOR.submit(_run)
        _PRUNE_FUTURES[:] = [f for f in _PRUNE_FUTURES if not f.done()]
        _PRUNE_FUTURES.append(future)


def wait_for_prune(timeout: float = 5.0) -> None:
    """Wait for any queued background cache prune tasks (primarily for tests)."""
    with _PRUNE_GUARD:
        futures = list(_PRUNE_FUTURES)
    for future in futures:
        future.result(timeout=timeout)


def prune_cache_dir(cache_dir: Path, max_files: int, prune_slack: int = 100) -> int:
    """Remove oldest cached JPEG files once count exceeds max_files + prune_slack."""
    try:
        entries = [
            p
            for p in cache_dir.iterdir()
            if p.is_file() and p.suffix == '.jpg' and not p.name.endswith('.pending.jpg')
        ]
        if len(entries) <= max_files + prune_slack:
            return 0
        stamped: list[tuple[int, Path]] = []
        for entry in entries:
            try:
                stamped.append((entry.stat().st_mtime_ns, entry))
            except FileNotFoundError:
                continue
        if len(stamped) <= max_files + prune_slack:
            return 0
        stamped.sort(key=lambda item: item[0])
        removed = 0
        for _, stale in stamped[: len(stamped) - max_files]:
            try:
                stale.unlink(missing_ok=True)
                removed += 1
            except OSError as exc:
                logger.warning('Failed to prune cache file %s: %s', stale, exc)
        return removed
    except OSError as exc:
        logger.warning('Failed to inspect cache directory %s for pruning: %s', cache_dir, exc)
        return 0


def _render_jpeg(source: Path, clean_rel: str, destination: Path, profile: TranscodeProfile) -> None:
    with Image.open(source) as original:
        if profile.max_size is not None:
            if profile.draft_mode == 'non_heic' and not is_heic_filename(clean_rel):
                original.draft('RGB', profile.max_size)
            elif (
                profile.draft_mode == 'jpeg'
                and not is_heic_filename(clean_rel)
                and clean_rel.lower().endswith(('.jpg', '.jpeg'))
            ):
                original.draft('RGB', profile.max_size)

        image = ImageOps.exif_transpose(original)
        if profile.max_size is not None and (
            image.width > profile.max_size[0] or image.height > profile.max_size[1]
        ):
            image.thumbnail(profile.max_size, Image.Resampling.LANCZOS)

        if profile.background is not None:
            has_alpha = (
                'A' in image.getbands()
                or image.mode in ('RGBA', 'LA', 'P', 'PA')
                or 'transparency' in image.info
            )
            if has_alpha:
                rgba = image.convert('RGBA')
                output = Image.new('RGB', rgba.size, profile.background)
                output.paste(rgba, mask=rgba.getchannel('A'))
                image = output
            elif image.mode != 'RGB':
                image = image.convert('RGB')
        elif image.mode != 'RGB':
            image = image.convert('RGB')

        image.save(destination, 'JPEG', quality=profile.quality)


def ensure_cached_jpeg(
    source: Path,
    clean_rel: str,
    thumbnails_root: Path,
    profile: TranscodeProfile,
    lock_pool: KeyLockPool | None = None,
    *,
    async_prune: bool = False,
) -> tuple[Path, str]:
    """Ensure a cached JPEG exists for source under profile and return (cache_dir, filename)."""
    cache_dir = thumbnails_root / profile.subdir if profile.subdir else thumbnails_root
    cache_dir.mkdir(parents=True, exist_ok=True)
    stat = source.stat()
    digest = hashlib.sha256(
        f'{profile.key_prefix}{clean_rel}:{stat.st_mtime_ns}:{stat.st_size}'.encode()
    ).hexdigest()
    target = cache_dir / f'{digest}.jpg'
    if target.exists():
        _touch_lru(target)
        return cache_dir, target.name

    pool = lock_pool or DEFAULT_LOCK_POOL
    with pool.acquire(f'{profile.name}:{digest}'):
        if not target.exists():
            pending = cache_dir / f'{digest}.{uuid.uuid4().hex}.pending.jpg'
            try:
                _render_jpeg(source, clean_rel, pending, profile)
                try:
                    os.replace(pending, target)
                except PermissionError:
                    if not target.exists():
                        raise
                    pending.unlink(missing_ok=True)
                if profile.max_files is not None:
                    if async_prune:
                        schedule_cache_prune(cache_dir, max_files=profile.max_files, prune_slack=profile.prune_slack)
                    else:
                        prune_cache_dir(cache_dir, max_files=profile.max_files, prune_slack=profile.prune_slack)
            except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
                pending.unlink(missing_ok=True)
                logger.warning('Failed to render %s (%s): %s', clean_rel, profile.name, exc)
                raise MediaTranscodeError(str(exc)) from exc
        else:
            _touch_lru(target)
    return cache_dir, target.name


def save_uploaded_files(
    files,
    root_dir: Path,
    settings: dict[str, int],
    *,
    keep_original: bool,
    allowed_file_fn,
    heif_supported: bool,
    register_fn,
) -> tuple[list[str], list[dict[str, str]]]:
    """Validate, optionally resize, atomically persist, and register uploaded image files."""
    uploaded: list[str] = []
    errors: list[dict[str, str]] = []
    hint = 'JPG、PNG、GIF 或 HEIC' if heif_supported else 'JPG、PNG 或 GIF'

    for file in files:
        name = file.filename or ''
        if not allowed_file_fn(name):
            errors.append({'name': name, 'message': f'格式暂不支持，请选择 {hint} 照片'})
            continue
        safe = secure_filename(name)
        extension = name.rsplit('.', 1)[1].lower()
        stem = Path(safe).stem[:100] or 'photo'
        unique = f'{stem}_{time.time_ns()}.{extension}'
        temporary = root_dir / f'{unique}.{uuid.uuid4().hex}.pending'
        try:
            file.save(temporary)
            if temporary.stat().st_size > MAX_UPLOAD_BYTES:
                raise ValueError('单张照片请小于 50 MB')
            with Image.open(temporary) as check:
                check.verify()
            if not keep_original and extension not in ('heic', 'heif'):
                with Image.open(temporary) as source:
                    image = ImageOps.exif_transpose(source)
                    image.thumbnail(
                        (settings['imageWidth'], settings['imageHeight']),
                        Image.Resampling.LANCZOS,
                    )
                    if extension in ('jpg', 'jpeg'):
                        image = image.convert('RGB')
                    image.save(temporary, format=UPLOAD_FORMATS[extension])
            os.replace(temporary, root_dir / unique)
            register_fn(unique)
            uploaded.append(unique)
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as error:
            errors.append({
                'name': name,
                'message': str(error) if isinstance(error, ValueError) else '照片无法读取，请换一张或重新导出后上传',
            })
        finally:
            temporary.unlink(missing_ok=True)

    return uploaded, errors
