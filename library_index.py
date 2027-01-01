"""SQLite-backed incremental photo library index for local and external drives."""
from __future__ import annotations

from collections import deque
import logging
import os
import random
import shutil
import sqlite3
import threading
import time
from datetime import date
from pathlib import Path
from typing import Iterable

from PIL import Image

from storage_utils import atomic_write_json, read_json_dict, sqlite_connection

logger = logging.getLogger(__name__)

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_SUPPORTED = True
except ImportError:
    HEIF_SUPPORTED = False

BASE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif'}
HEIC_EXTENSIONS = {'heic', 'heif'}
IGNORED_ENTRY_NAMES = {
    'system volume information',
    '$recycle.bin',
    'found.000',
    'thumbs.db',
    'desktop.ini',
    '@eadir',
    '#recycle',
}

SMALL_LIBRARY_THRESHOLD = 500
RESCAN_INTERVAL_SECONDS = 60.0
DEFAULT_SAMPLE_SIZE = 120


def allowed_extensions() -> set[str]:
    return BASE_EXTENSIONS | HEIC_EXTENSIONS if HEIF_SUPPORTED else set(BASE_EXTENSIONS)


def is_ignored_name(name: str) -> bool:
    if not name or name.startswith('.') or name.startswith('$'):
        return True
    return name.lower() in IGNORED_ENTRY_NAMES


def is_heic_filename(filename: str) -> bool:
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in HEIC_EXTENSIONS


def allowed_file(filename: str) -> bool:
    if not isinstance(filename, str) or not filename or '.' not in filename:
        return False
    base = filename.rsplit('/', 1)[-1].rsplit('\\', 1)[-1]
    if is_ignored_name(base):
        return False
    ext = base.rsplit('.', 1)[1].lower()
    return ext in allowed_extensions()


def normalize_rel_path(rel_path: str) -> str | None:
    if not isinstance(rel_path, str):
        return None
    raw = rel_path.strip()
    if not raw or '\x00' in raw or '\\' in raw or raw.startswith('/'):
        return None
    parts = raw.split('/')
    for part in parts:
        if not part or part in ('.', '..') or is_ignored_name(part) or ':' in part:
            return None
    if not allowed_file(parts[-1]):
        return None
    return '/'.join(parts)


def top_folder(rel_path: str) -> str:
    return rel_path.split('/', 1)[0] if '/' in rel_path else ''


def resolve_safe_path(root: Path, rel_path: str) -> Path | None:
    clean = normalize_rel_path(rel_path)
    if clean is None:
        return None
    try:
        root_resolved = root.resolve()
        candidate = (root_resolved / Path(*clean.split('/'))).resolve()
        if not candidate.is_relative_to(root_resolved):
            return None
        return candidate if candidate.is_file() else None
    except OSError:
        return None


def _parse_exif_date(raw) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip().replace('\x00', '')
    if len(text) < 10:
        return None
    candidate = text[:10].replace(':', '-').replace('/', '-')
    try:
        parsed = date.fromisoformat(candidate)
    except ValueError:
        return None
    if not (1970 <= parsed.year <= 2099):
        return None
    return parsed.isoformat()


def _clean_camera_name(make, model) -> str | None:
    model_str = str(model).strip().replace('\x00', '') if model else ''
    make_str = str(make).strip().replace('\x00', '') if make else ''
    if not model_str:
        return None
    if make_str and make_str.lower() not in model_str.lower() and not model_str.lower().startswith(('iphone', 'ipad', 'pixel')):
        combined = f'{make_str} {model_str}'
    else:
        combined = model_str
    return combined[:40].strip() or None


def read_image_metadata(path: Path) -> tuple[float | None, str | None, str | None]:
    """Read aspect ratio, EXIF capture date, and camera model from header without pixel decode."""
    try:
        with Image.open(path) as source:
            width, height = source.size
            if width <= 0 or height <= 0:
                return None, None, None
            exif = source.getexif()
            if exif and exif.get(274, 1) in (5, 6, 7, 8):
                width, height = height, width
            ratio = width / height
            taken_at = None
            camera = None
            if exif:
                try:
                    exif_ifd = exif.get_ifd(0x8769)
                except Exception:
                    exif_ifd = None
                raw_date = (
                    (exif_ifd.get(36867) if isinstance(exif_ifd, dict) else None)
                    or (exif_ifd.get(36868) if isinstance(exif_ifd, dict) else None)
                    or exif.get(36867)
                    or exif.get(306)
                )
                taken_at = _parse_exif_date(raw_date)
                camera = _clean_camera_name(exif.get(271), exif.get(272))
            return ratio, taken_at, camera
    except (OSError, ValueError, Image.DecompressionBombError):
        return None, None, None


def read_image_ratio(path: Path) -> float | None:
    """Read image aspect ratio from header metadata without full pixel decode."""
    ratio, _, _ = read_image_metadata(path)
    return ratio


def move_to_recycle(source: Path, recycle_dir: Path, rel_path: str) -> Path:
    """Move a photo into recycle_dir safely across same or different drives."""
    recycle_dir.mkdir(parents=True, exist_ok=True)
    flat_name = rel_path.replace('/', '__')
    dest = recycle_dir / f'{time.time_ns()}_{flat_name}'
    try:
        os.replace(source, dest)
    except OSError:
        shutil.move(str(source), str(dest))
    return dest


class PhotoLibrary:
    """Incremental SQLite index supporting large recursive photo libraries."""

    def __init__(self, root_getter, data_dir_getter, recycle_getter=None):
        self._root_getter = root_getter
        self._data_dir_getter = data_dir_getter
        self._recycle_getter = recycle_getter
        self._scan_lock = threading.Lock()
        self._filter_lock = threading.Lock()
        self._init_lock = threading.Lock()
        self._scanning = False
        self._bg_started = False
        self._last_scan_mono = 0.0
        self._last_root_key = ''
        self._db_initialized_path: Path | None = None
        self._recent_sampled: deque[str] = deque(maxlen=1000)

    def root(self) -> Path:
        return Path(self._root_getter())

    def data_dir(self) -> Path:
        d = Path(self._data_dir_getter())
        d.mkdir(parents=True, exist_ok=True)
        return d

    def recycle_dir(self) -> Path | None:
        if self._recycle_getter is None:
            return None
        return Path(self._recycle_getter())

    def db_path(self) -> Path:
        return self.data_dir() / 'library.db'

    def filter_path(self) -> Path:
        return self.data_dir() / 'library-filter.json'

    def is_online(self) -> bool:
        try:
            return self.root().is_dir()
        except OSError:
            return False

    def _ensure_schema(self, path: Path, conn: sqlite3.Connection) -> None:
        if self._db_initialized_path == path:
            return
        with self._init_lock:
            if self._db_initialized_path == path:
                return
            conn.execute('PRAGMA journal_mode = WAL')
            conn.execute('PRAGMA synchronous = NORMAL')
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS photos (
                    rel_path TEXT PRIMARY KEY,
                    folder TEXT NOT NULL,
                    name_lower TEXT NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    ratio REAL,
                    scan_gen INTEGER NOT NULL,
                    taken_at TEXT,
                    camera TEXT,
                    meta_checked INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_photos_folder_mtime
                    ON photos(folder, mtime_ns DESC, rel_path DESC);
                CREATE INDEX IF NOT EXISTS idx_photos_mtime
                    ON photos(mtime_ns DESC, rel_path DESC);
                CREATE INDEX IF NOT EXISTS idx_photos_name
                    ON photos(name_lower, rel_path);
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            existing_cols = {row['name'] for row in conn.execute('PRAGMA table_info(photos)')}
            if 'taken_at' not in existing_cols:
                conn.execute('ALTER TABLE photos ADD COLUMN taken_at TEXT')
            if 'camera' not in existing_cols:
                conn.execute('ALTER TABLE photos ADD COLUMN camera TEXT')
            if 'meta_checked' not in existing_cols:
                conn.execute('ALTER TABLE photos ADD COLUMN meta_checked INTEGER NOT NULL DEFAULT 0')
            conn.commit()
            self._db_initialized_path = path

    def _connect(self):
        path = self.db_path()
        return sqlite_connection(
            path,
            timeout=15.0,
            init_fn=lambda conn: self._ensure_schema(path, conn),
        )

    def read_filter(self) -> dict:
        default = {'mode': 'exclude', 'excluded_folders': [], 'included_folders': [], 'version': 0}
        path = self.filter_path()
        data = read_json_dict(path, default=None, logger=logger)
        if data is None:
            return default
        try:
            mode = data.get('mode')
            if mode not in ('exclude', 'include'):
                mode = 'include' if 'included_folders' in data else 'exclude'
            raw_excluded = data.get('excluded_folders', [])
            raw_included = data.get('included_folders', [])
            if not isinstance(raw_excluded, list) or not isinstance(raw_included, list):
                raise TypeError('folder filter lists must be arrays')
            excluded = [str(x) for x in raw_excluded if isinstance(x, str)]
            included = [str(x) for x in raw_included if isinstance(x, str)]
            version = int(data.get('version', 0))
            return {
                'mode': mode,
                'excluded_folders': sorted(set(excluded)),
                'included_folders': sorted(set(included)),
                'version': version,
            }
        except (ValueError, TypeError) as exc:
            logger.warning('Invalid filter fields in %s, using defaults: %s', path, exc)
            return default

    def save_filter(
        self,
        excluded_folders: Iterable[str] | None = None,
        *,
        included_folders: Iterable[str] | None = None,
    ) -> dict:
        with self._filter_lock:
            current = self.read_filter()
            if included_folders is not None:
                cleaned = sorted({str(x) for x in included_folders if isinstance(x, str)})
                payload = {
                    'mode': 'include',
                    'included_folders': cleaned,
                    'excluded_folders': [],
                    'version': current['version'] + 1,
                }
            else:
                cleaned = sorted({str(x) for x in (excluded_folders or []) if isinstance(x, str)})
                payload = {
                    'mode': 'exclude',
                    'excluded_folders': cleaned,
                    'included_folders': [],
                    'version': current['version'] + 1,
                }
            atomic_write_json(self.filter_path(), payload)
            return payload

    def _get_meta(self, conn: sqlite3.Connection) -> dict[str, str]:
        return {row['key']: row['value'] for row in conn.execute('SELECT key, value FROM meta')}

    def _set_meta(self, conn: sqlite3.Connection, **pairs) -> None:
        conn.executemany(
            'INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            [(k, str(v)) for k, v in pairs.items()],
        )

    def _iter_disk_files(self, root: Path):
        recycle_resolved = None
        rdir = self.recycle_dir()
        if rdir is not None:
            try:
                recycle_resolved = rdir.resolve()
            except OSError:
                recycle_resolved = None

        root_resolved = root.resolve()
        stack: list[tuple[Path, str]] = [(root_resolved, '')]
        exts = allowed_extensions()

        while stack:
            current_dir, rel_prefix = stack.pop()
            try:
                entries = list(os.scandir(current_dir))
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                if is_ignored_name(name):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if recycle_resolved is not None:
                        try:
                            if Path(entry.path).resolve() == recycle_resolved:
                                continue
                        except OSError:
                            continue
                    sub_rel = f'{rel_prefix}/{name}' if rel_prefix else name
                    stack.append((Path(entry.path), sub_rel))
                else:
                    if '.' not in name:
                        continue
                    ext = name.rsplit('.', 1)[1].lower()
                    if ext not in exts:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    rel = f'{rel_prefix}/{name}' if rel_prefix else name
                    folder = rel.split('/', 1)[0] if '/' in rel else ''
                    yield (rel, folder, rel.lower(), st.st_mtime_ns, st.st_size)

    def sync(self, force: bool = False) -> bool:
        """Run incremental disk -> SQLite synchronization with zero-write idle fast path."""
        root = self.root()
        if not self.is_online():
            return False

        root_str = str(root.resolve())
        with self._scan_lock:
            now = time.time()
            with self._connect() as conn:
                meta = self._get_meta(conn)
                stored_root = meta.get('root_path', '')
                last_scan = float(meta.get('last_scan_at', '0') or 0)
                total = int(meta.get('total_count', '0') or 0)
                if not force and stored_root == root_str and total > SMALL_LIBRARY_THRESHOLD and (now - last_scan) < RESCAN_INTERVAL_SECONDS:
                    self._last_scan_mono = time.monotonic()
                    self._last_root_key = root_str
                    return True

            self._scanning = True
            try:
                disk_files: dict[str, tuple[str, str, int, int]] = {}
                for rel, folder, name_lower, mtime_ns, size in self._iter_disk_files(root):
                    disk_files[rel] = (folder, name_lower, mtime_ns, size)

                with self._connect() as conn:
                    meta = self._get_meta(conn)
                    root_changed = meta.get('root_path', '') != root_str
                    initialized = bool(meta.get('last_scan_at')) and not root_changed

                    if root_changed:
                        existing: dict[str, tuple[int, int]] = {}
                    else:
                        existing = {
                            row['rel_path']: (row['mtime_ns'], row['size'])
                            for row in conn.execute('SELECT rel_path, mtime_ns, size FROM photos')
                        }

                    changed_rows: list[tuple] = []
                    for rel, (folder, name_lower, mtime_ns, size) in disk_files.items():
                        prev = existing.get(rel)
                        if prev is None or prev[0] != mtime_ns or prev[1] != size:
                            changed_rows.append((rel, folder, name_lower, mtime_ns, size))

                    removed_paths = [rel for rel in existing if rel not in disk_files]
                    has_content_change = root_changed or bool(changed_rows) or bool(removed_paths)

                    if initialized and not has_content_change:
                        # Zero disk changes -> zero SQLite writes, content_version stays stable.
                        self._last_scan_mono = time.monotonic()
                        self._last_root_key = root_str
                        return True

                    if root_changed:
                        conn.execute('DELETE FROM photos')
                        scan_gen = 1
                        content_version = int(meta.get('content_version', '0') or 0) + 1
                    else:
                        scan_gen = int(meta.get('scan_gen', '0') or 0) + 1
                        prev_cv = int(meta.get('content_version', meta.get('scan_gen', '0')) or 0)
                        content_version = prev_cv + 1 if has_content_change else prev_cv

                    if changed_rows:
                        upsert_sql = (
                            'INSERT INTO photos(rel_path, folder, name_lower, mtime_ns, size, ratio, scan_gen, taken_at, camera, meta_checked) '
                            'VALUES (?, ?, ?, ?, ?, NULL, ?, NULL, NULL, 0) '
                            'ON CONFLICT(rel_path) DO UPDATE SET '
                            'folder=excluded.folder, name_lower=excluded.name_lower, '
                            'mtime_ns=excluded.mtime_ns, size=excluded.size, '
                            'ratio=CASE WHEN photos.mtime_ns=excluded.mtime_ns AND photos.size=excluded.size '
                            'THEN photos.ratio ELSE NULL END, '
                            'taken_at=CASE WHEN photos.mtime_ns=excluded.mtime_ns AND photos.size=excluded.size '
                            'THEN photos.taken_at ELSE NULL END, '
                            'camera=CASE WHEN photos.mtime_ns=excluded.mtime_ns AND photos.size=excluded.size '
                            'THEN photos.camera ELSE NULL END, '
                            'meta_checked=CASE WHEN photos.mtime_ns=excluded.mtime_ns AND photos.size=excluded.size '
                            'THEN photos.meta_checked ELSE 0 END, '
                            'scan_gen=excluded.scan_gen'
                        )
                        for idx in range(0, len(changed_rows), 1000):
                            chunk = [
                                (rel, folder, name_lower, mtime_ns, size, scan_gen)
                                for rel, folder, name_lower, mtime_ns, size in changed_rows[idx : idx + 1000]
                            ]
                            conn.executemany(upsert_sql, chunk)

                    if removed_paths:
                        for idx in range(0, len(removed_paths), 1000):
                            conn.executemany(
                                'DELETE FROM photos WHERE rel_path = ?',
                                [(p,) for p in removed_paths[idx : idx + 1000]],
                            )

                    self._set_meta(
                        conn,
                        root_path=root_str,
                        scan_gen=scan_gen,
                        content_version=content_version,
                        last_scan_at=f'{time.time():.3f}',
                        total_count=len(disk_files),
                    )
                    conn.commit()
                self._last_scan_mono = time.monotonic()
                self._last_root_key = root_str
                return True
            finally:
                self._scanning = False

    def trigger_background_scan(self, force: bool = False) -> None:
        if self._scanning:
            return
        t = threading.Thread(target=self.sync, kwargs={'force': force}, daemon=True, name='photo-library-scan')
        t.start()

    def start_periodic_scanner(self) -> None:
        if self._bg_started:
            return
        self._bg_started = True

        def _loop():
            while True:
                try:
                    self.sync(force=False)
                except Exception as exc:
                    logger.warning('Periodic library sync failed: %s', exc)
                time.sleep(RESCAN_INTERVAL_SECONDS)

        threading.Thread(target=_loop, daemon=True, name='photo-library-loop').start()

    def ensure_ready(self, *, force_small_check: bool = False) -> bool:
        """Ensure index is populated; avoid synchronous disk scans on high-frequency display polls."""
        if not self.is_online():
            return False
        root_str = str(self.root().resolve())
        with self._connect() as conn:
            meta = self._get_meta(conn)
            stored_root = meta.get('root_path', '')
            total = int(meta.get('total_count', '0') or 0)
            last_scan = float(meta.get('last_scan_at', '0') or 0)

        # Root changed or never scanned: run initial sync (fast scandir even for 37k files)
        if stored_root != root_str or last_scan == 0:
            self.sync(force=True)
            return True

        # Small library: explicit management queries check disk inline (zero-write when unchanged);
        # display polling uses periodic background refresh instead of hammering disk/SQLite every 2s.
        if total <= SMALL_LIBRARY_THRESHOLD:
            if force_small_check:
                self.sync(force=True)
            elif (
                self._last_root_key != root_str
                or (time.monotonic() - self._last_scan_mono) >= RESCAN_INTERVAL_SECONDS
            ):
                self.trigger_background_scan(force=False)
            return True

        # Large library: refresh asynchronously when stale
        if (time.time() - last_scan) >= RESCAN_INTERVAL_SECONDS:
            self.trigger_background_scan(force=False)
        return True

    def register_file(self, rel_path: str) -> None:
        clean = normalize_rel_path(rel_path)
        if clean is None or not self.is_online():
            return
        full = resolve_safe_path(self.root(), clean)
        if full is None:
            return
        try:
            st = full.stat()
        except OSError:
            return
        with self._connect() as conn:
            meta = self._get_meta(conn)
            scan_gen = int(meta.get('scan_gen', '1') or 1)
            content_version = int(meta.get('content_version', meta.get('scan_gen', '0')) or 0) + 1
            conn.execute(
                'INSERT INTO photos(rel_path, folder, name_lower, mtime_ns, size, ratio, scan_gen, taken_at, camera, meta_checked) '
                'VALUES (?, ?, ?, ?, ?, NULL, ?, NULL, NULL, 0) '
                'ON CONFLICT(rel_path) DO UPDATE SET '
                'folder=excluded.folder, name_lower=excluded.name_lower, '
                'mtime_ns=excluded.mtime_ns, size=excluded.size, ratio=NULL, '
                'taken_at=NULL, camera=NULL, meta_checked=0, scan_gen=excluded.scan_gen',
                (clean, top_folder(clean), clean.lower(), st.st_mtime_ns, st.st_size, scan_gen),
            )
            total = conn.execute('SELECT COUNT(*) FROM photos').fetchone()[0]
            self._set_meta(
                conn,
                root_path=str(self.root().resolve()),
                total_count=total,
                content_version=content_version,
            )
            conn.commit()

    def unregister_files(self, rel_paths: Iterable[str]) -> None:
        cleaned = [p for p in (normalize_rel_path(x) for x in rel_paths) if p]
        if not cleaned:
            return
        with self._connect() as conn:
            meta = self._get_meta(conn)
            content_version = int(meta.get('content_version', meta.get('scan_gen', '0')) or 0) + 1
            conn.executemany('DELETE FROM photos WHERE rel_path = ?', [(p,) for p in cleaned])
            total = conn.execute('SELECT COUNT(*) FROM photos').fetchone()[0]
            self._set_meta(conn, total_count=total, content_version=content_version)
            conn.commit()

    def _filter_clause(self, flt: dict) -> tuple[str, list]:
        if flt.get('mode') == 'include':
            included = flt.get('included_folders', [])
            if not included:
                return '1=0', []
            placeholders = ','.join('?' for _ in included)
            return f'folder IN ({placeholders})', list(included)
        excluded = flt.get('excluded_folders', [])
        if not excluded:
            return '1=1', []
        placeholders = ','.join('?' for _ in excluded)
        return f'folder NOT IN ({placeholders})', list(excluded)

    def _resolve_missing_ratios(self, rows: list[sqlite3.Row], *, include_meta: bool = False) -> list[dict]:
        root = self.root()
        updates: list[tuple] = []
        missing_paths: list[str] = []
        items: list[dict] = []

        for row in rows:
            rel = row['rel_path']
            ratio = row['ratio']
            taken_at = row['taken_at']
            camera = row['camera']
            meta_checked = int(row['meta_checked'] or 0)
            need_probe = ratio is None or (include_meta and meta_checked == 0)
            if need_probe:
                full = resolve_safe_path(root, rel)
                if full is None:
                    missing_paths.append(rel)
                    continue
                probed_ratio, probed_taken, probed_camera = read_image_metadata(full)
                if probed_ratio is None:
                    updates.append((-1.0, None, None, 1, rel))
                    continue
                ratio = probed_ratio
                taken_at = probed_taken
                camera = probed_camera
                updates.append((ratio, taken_at, camera, 1, rel))
            if ratio and ratio > 0:
                if include_meta:
                    entry = {
                        'name': rel,
                        'r': ratio,
                        'v': row['mtime_ns'],
                        'folder': row['folder'] or '',
                    }
                    if taken_at:
                        entry['taken_at'] = taken_at
                    if camera:
                        entry['camera'] = camera
                    items.append(entry)
                else:
                    items.append({'name': rel, 'r': ratio})

        if updates or missing_paths:
            with self._connect() as conn:
                if updates:
                    conn.executemany(
                        'UPDATE photos SET ratio = ?, taken_at = ?, camera = ?, meta_checked = ? WHERE rel_path = ?',
                        updates,
                    )
                if missing_paths:
                    conn.executemany('DELETE FROM photos WHERE rel_path = ?', [(p,) for p in missing_paths])
                conn.commit()
        return items

    def _sample_large_rows(
        self,
        conn: sqlite3.Connection,
        where_excl: str,
        params: list,
        target_count: int,
    ) -> list[sqlite3.Row]:
        """Fast rowid-based random sampling without full-table ORDER BY RANDOM()."""
        select_cols = 'rel_path, folder, mtime_ns, ratio, taken_at, camera, meta_checked'
        bounds = conn.execute('SELECT MIN(rowid) AS lo, MAX(rowid) AS hi FROM photos').fetchone()
        lo = bounds['lo'] if bounds else None
        hi = bounds['hi'] if bounds else None
        if lo is None or hi is None:
            return []

        want = target_count + 24
        seen_paths: set[str] = set()
        recent_set = set(self._recent_sampled)
        fresh: list[sqlite3.Row] = []
        fallback: list[sqlite3.Row] = []

        # Probe up to 6 random rowid windows (O(window) using primary rowid B-tree)
        span = max(1, hi - lo + 1)
        chunk_size = max(16, (want // 4) + 8)
        for _ in range(8):
            if len(fresh) >= want:
                break
            pivot = random.randint(lo, hi)
            batch = conn.execute(
                f'SELECT {select_cols} FROM photos WHERE rowid >= ? AND {where_excl} AND (ratio IS NULL OR ratio > 0) '
                'ORDER BY rowid ASC LIMIT ?',
                [pivot, *params, chunk_size],
            ).fetchall()
            for row in batch:
                rel = row['rel_path']
                if rel in seen_paths:
                    continue
                seen_paths.add(rel)
                if rel in recent_set:
                    fallback.append(row)
                else:
                    fresh.append(row)
            if span <= chunk_size:
                break

        # If filter is very selective and window probes came up short, sample matching rowids directly
        if len(fresh) + len(fallback) < target_count:
            all_ids = [
                r[0]
                for r in conn.execute(
                    f'SELECT rowid FROM photos WHERE {where_excl} AND (ratio IS NULL OR ratio > 0)',
                    params,
                ).fetchall()
            ]
            if all_ids:
                k = min(len(all_ids), want)
                chosen_ids = random.sample(all_ids, k)
                placeholders = ','.join('?' for _ in chosen_ids)
                rows = conn.execute(
                    f'SELECT {select_cols} FROM photos WHERE rowid IN ({placeholders})',
                    chosen_ids,
                ).fetchall()
                for row in rows:
                    rel = row['rel_path']
                    if rel in seen_paths:
                        continue
                    seen_paths.add(rel)
                    if rel in recent_set:
                        fallback.append(row)
                    else:
                        fresh.append(row)

        random.shuffle(fresh)
        random.shuffle(fallback)
        combined = (fresh + fallback)[:want]
        return combined

    def _content_version_str(self, meta: dict[str, str], flt: dict, total_enabled: int) -> str:
        cv = meta.get('content_version', meta.get('scan_gen', '0'))
        return f'{cv}:{flt["version"]}:{total_enabled}'

    def display_state_info(self) -> dict:
        """Lightweight read-only version probe for /api/display-state."""
        if not self.ensure_ready(force_small_check=False):
            return {'online': False, 'content_version': 'offline', 'sampled': False, 'total': 0}
        flt = self.read_filter()
        where_excl, params = self._filter_clause(flt)
        with self._connect() as conn:
            meta = self._get_meta(conn)
            total_enabled = conn.execute(
                f'SELECT COUNT(*) FROM photos WHERE {where_excl} AND (ratio IS NULL OR ratio > 0)',
                params,
            ).fetchone()[0]
        return {
            'online': True,
            'content_version': self._content_version_str(meta, flt, total_enabled),
            'sampled': total_enabled > SMALL_LIBRARY_THRESHOLD,
            'total': total_enabled,
        }

    def playlist_batch(self, sample_size: int = DEFAULT_SAMPLE_SIZE, *, include_meta: bool = False) -> dict:
        if not self.ensure_ready(force_small_check=False):
            return {'items': [], 'total': 0, 'version': 'offline', 'online': False, 'sampled': False}

        flt = self.read_filter()
        where_excl, params = self._filter_clause(flt)
        select_cols = 'rel_path, folder, mtime_ns, ratio, taken_at, camera, meta_checked'

        with self._connect() as conn:
            meta = self._get_meta(conn)
            total_enabled = conn.execute(
                f'SELECT COUNT(*) FROM photos WHERE {where_excl} AND (ratio IS NULL OR ratio > 0)',
                params,
            ).fetchone()[0]

            if total_enabled == 0:
                rows = []
                sampled = False
            elif total_enabled <= SMALL_LIBRARY_THRESHOLD:
                rows = conn.execute(
                    f'SELECT {select_cols} FROM photos WHERE {where_excl} AND (ratio IS NULL OR ratio > 0) ORDER BY rel_path',
                    params,
                ).fetchall()
                sampled = False
            else:
                limit = max(20, min(int(sample_size or DEFAULT_SAMPLE_SIZE), 300))
                rows = self._sample_large_rows(conn, where_excl, params, limit)
                sampled = True

        items = self._resolve_missing_ratios(rows, include_meta=include_meta)
        if sampled:
            requested = max(1, min(int(sample_size or DEFAULT_SAMPLE_SIZE), 300))
            if len(items) > requested:
                items = items[:requested]
            for item in items:
                self._recent_sampled.append(item['name'])
        version = self._content_version_str(meta, flt, total_enabled)
        return {
            'items': items,
            'total': total_enabled,
            'version': version,
            'online': True,
            'sampled': sampled,
        }

    def folders_summary(self) -> dict:
        online = self.ensure_ready(force_small_check=True)
        flt = self.read_filter()
        mode = flt['mode']
        excluded_set = set(flt['excluded_folders'])
        included_set = set(flt['included_folders'])
        folders = []
        total = 0
        enabled_total = 0
        last_scan_at = 0.0
        content_version = '0'

        if online:
            with self._connect() as conn:
                meta = self._get_meta(conn)
                last_scan_at = float(meta.get('last_scan_at', '0') or 0)
                content_version = meta.get('content_version', meta.get('scan_gen', '0'))
                rows = conn.execute(
                    'SELECT folder, COUNT(*) AS cnt FROM photos WHERE ratio IS NULL OR ratio > 0 GROUP BY folder'
                ).fetchall()
            counts = {row['folder']: int(row['cnt']) for row in rows}
            all_keys = set(counts.keys()) | (included_set if mode == 'include' else excluded_set)
            for key in all_keys:
                cnt = counts.get(key, 0)
                if cnt == 0 and key not in (included_set if mode == 'include' else excluded_set):
                    continue
                enabled = (key in included_set) if mode == 'include' else (key not in excluded_set)
                total += cnt
                if enabled:
                    enabled_total += cnt
                folders.append({
                    'key': key,
                    'label': '根目录（未分类）' if key == '' else key,
                    'count': cnt,
                    'enabled': enabled,
                })
            folders.sort(key=lambda item: (not item['enabled'], item['key'] != '', -item['count'], item['label']))

        return {
            'online': online,
            'root': str(self.root()),
            'recycle': str(self.recycle_dir()) if self.recycle_dir() else '',
            'total': total,
            'enabled_total': enabled_total,
            'scanning': self._scanning,
            'last_scan_at': int(last_scan_at),
            'version': f'{content_version}:{flt["version"]}:{enabled_total}',
            'filter_version': flt['version'],
            'filter_mode': mode,
            'included_folders': flt['included_folders'],
            'excluded_folders': flt['excluded_folders'],
            'folders': folders,
        }

    def query_photos(
        self,
        q: str = '',
        folder: str | None = None,
        sort: str = 'new',
        page: int | None = None,
        size: int = 24,
    ) -> dict | list[dict]:
        online = self.ensure_ready()
        if not online:
            if page is None:
                return []
            return {
                'items': [],
                'total': 0,
                'filtered_total': 0,
                'page': 1,
                'size': size,
                'pages': 1,
                'online': False,
                'scanning': self._scanning,
                'root': str(self.root()),
            }

        clauses = ['(ratio IS NULL OR ratio > 0)']
        params: list = []

        if folder is not None and folder != '__all__':
            if folder == '__enabled__':
                flt = self.read_filter()
                c, p = self._filter_clause(flt)
                clauses.append(c)
                params.extend(p)
            elif folder == '__root__':
                clauses.append('folder = ?')
                params.append('')
            else:
                clauses.append('folder = ?')
                params.append(folder)

        query = (q or '').strip().lower()
        if query:
            escaped = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            clauses.append("name_lower LIKE ? ESCAPE '\\'")
            params.append(f'%{escaped}%')

        where_sql = ' AND '.join(clauses)
        order_sql = {
            'old': 'mtime_ns ASC, rel_path ASC',
            'name': 'name_lower ASC, rel_path ASC',
        }.get(sort, 'mtime_ns DESC, rel_path DESC')

        with self._connect() as conn:
            total = conn.execute('SELECT COUNT(*) FROM photos WHERE ratio IS NULL OR ratio > 0').fetchone()[0]
            if page is None:
                rows = conn.execute(
                    f'SELECT rel_path, folder, mtime_ns, size FROM photos WHERE {where_sql} ORDER BY {order_sql} LIMIT 2000',
                    params,
                ).fetchall()
                return [
                    {
                        'name': row['rel_path'],
                        'folder': row['folder'],
                        'modified': row['mtime_ns'] // 1_000_000,
                        'size': row['size'],
                    }
                    for row in rows
                ]

            filtered_total = conn.execute(f'SELECT COUNT(*) FROM photos WHERE {where_sql}', params).fetchone()[0]
            page_size = max(1, min(int(size or 24), 100))
            pages = max(1, (filtered_total + page_size - 1) // page_size)
            cur_page = max(1, min(int(page), pages))
            offset = (cur_page - 1) * page_size
            rows = conn.execute(
                f'SELECT rel_path, folder, mtime_ns, size FROM photos WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?',
                [*params, page_size, offset],
            ).fetchall()

        return {
            'items': [
                {
                    'name': row['rel_path'],
                    'folder': row['folder'],
                    'modified': row['mtime_ns'] // 1_000_000,
                    'size': row['size'],
                }
                for row in rows
            ],
            'total': total,
            'filtered_total': filtered_total,
            'page': cur_page,
            'size': page_size,
            'pages': pages,
            'online': True,
            'scanning': self._scanning,
            'root': str(self.root()),
        }

    def all_names(self, enabled_only: bool = False) -> list[str]:
        if not self.ensure_ready():
            return []
        where_sql = '(ratio IS NULL OR ratio > 0)'
        params: list = []
        if enabled_only:
            flt = self.read_filter()
            c, p = self._filter_clause(flt)
            where_sql = f'{where_sql} AND {c}'
            params.extend(p)
        with self._connect() as conn:
            rows = conn.execute(f'SELECT rel_path FROM photos WHERE {where_sql} ORDER BY rel_path LIMIT 2000', params).fetchall()
        return [row['rel_path'] for row in rows]
