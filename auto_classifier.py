"""Lightweight two-stage sequential face auto-classifier for Local Photo Frame.

Watches the configured photo library root (e.g. /path/to/photos) for newly uploaded/synced
photos, and keeps ZERO ONNX models loaded while idle (~20 MB RSS). When pending new
photos exist, it runs sequentially so low-RAM devices (e.g. 4 GB Windows tablets) never
hold both SCRFD and ArcFace in memory at the same time:
  - Stage A: load det_10g.onnx only, detect & align 112x112 face crops, unload.
  - Fast exit: if 0 faces were found, mark batch as 'other' and skip Stage B.
  - Stage B: check free RAM, load w600k_r50.onnx only, score crops, unload.

High-confidence matches are moved to <target_folder>/AI归档/<subdir_or_根目录>/<name>.
Borderline matches are moved to <review_folder>/<subdir_or_根目录>/<name>.
All moves are logged to .archive_manifest_auto.jsonl and trigger a PhotoFrame rescan.
"""
from __future__ import annotations

import argparse
import ctypes
import gc
import json
import os
import sqlite3
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

from PIL import Image, ImageOps

import library_index
from library_index import is_ignored_name

ARCFACE_DST = (
    (38.2946, 51.6963),
    (73.5318, 51.5014),
    (56.0252, 71.7366),
    (41.5493, 92.3655),
    (70.7299, 92.2041),
)

BASE = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = BASE / 'frame-data'
DEFAULT_MODELS_DIR = DEFAULT_DATA_DIR / 'ai-models'
DEFAULT_TARGET_FOLDER = '精选相册'
DEFAULT_REVIEW_FOLDER = '待复核'
DEFAULT_PROTOTYPES_FILE = 'prototypes.npz'
MIN_FILE_AGE_SECONDS = 45.0
DEFAULT_POLL_SECONDS = 180.0
MAX_BATCH_PER_PASS = 25
MIN_FREE_RAM_MB_FOR_REC = 180


def load_classifier_config(data_dir: Path = DEFAULT_DATA_DIR) -> dict[str, str]:
    """Load target/review folder and prototypes filename from JSON or env vars."""
    cfg: dict = {}
    cfg_file = Path(data_dir) / 'classifier-config.json'
    if cfg_file.is_file():
        try:
            loaded = json.loads(cfg_file.read_text(encoding='utf-8-sig'))
            if isinstance(loaded, dict):
                cfg = loaded
        except (OSError, ValueError):
            cfg = {}
    return {
        'target_folder': str(os.environ.get('PHOTO_FRAME_TARGET_FOLDER') or cfg.get('target_folder') or DEFAULT_TARGET_FOLDER).strip() or DEFAULT_TARGET_FOLDER,
        'review_folder': str(os.environ.get('PHOTO_FRAME_REVIEW_FOLDER') or cfg.get('review_folder') or DEFAULT_REVIEW_FOLDER).strip() or DEFAULT_REVIEW_FOLDER,
        'prototypes_file': str(os.environ.get('PHOTO_FRAME_PROTOTYPES_FILE') or cfg.get('prototypes_file') or DEFAULT_PROTOTYPES_FILE).strip() or DEFAULT_PROTOTYPES_FILE,
    }


def lower_process_priority() -> None:
    if os.name == 'nt':
        try:
            ctypes.windll.kernel32.SetPriorityClass(
                ctypes.windll.kernel32.GetCurrentProcess(),
                0x00004000,  # BELOW_NORMAL_PRIORITY_CLASS
            )
        except Exception:
            pass


def release_working_set() -> None:
    gc.collect()
    if os.name == 'nt':
        try:
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.psapi.EmptyWorkingSet(handle)
        except Exception:
            pass


def get_free_ram_mb() -> int | None:
    if os.name != 'nt':
        return None
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ('dwLength', ctypes.c_ulong),
                ('dwMemoryLoad', ctypes.c_ulong),
                ('ullTotalPhys', ctypes.c_ulonglong),
                ('ullAvailPhys', ctypes.c_ulonglong),
                ('ullTotalPageFile', ctypes.c_ulonglong),
                ('ullAvailPageFile', ctypes.c_ulonglong),
                ('ullTotalVirtual', ctypes.c_ulonglong),
                ('ullAvailVirtual', ctypes.c_ulonglong),
                ('ullAvailExtendedVirtual', ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return int(stat.ullAvailPhys // (1024 * 1024))
    except Exception:
        return None
    return None


def estimate_similarity_transform(src, dst):
    import numpy as np

    src = np.asarray(src, dtype=np.float64)
    dst = np.asarray(dst, dtype=np.float64)
    src_mean = src.mean(axis=0)
    dst_mean = dst.mean(axis=0)
    src_demean = src - src_mean
    dst_demean = dst - dst_mean
    cov = (dst_demean.T @ src_demean) / src.shape[0]
    u, s, vt = np.linalg.svd(cov)
    d = np.ones(2, dtype=np.float64)
    if np.linalg.det(cov) < 0:
        d[1] = -1.0
    r = u @ np.diag(d) @ vt
    var = np.sum(src_demean ** 2) / src.shape[0]
    scale = (np.sum(s * d) / var) if var > 1e-12 else 1.0
    t = dst_mean - scale * (r @ src_mean)
    m = np.zeros((2, 3), dtype=np.float64)
    m[:, :2] = scale * r
    m[:, 2] = t
    return m


def align_face_112(im: Image.Image, kps) -> Image.Image:
    import numpy as np

    m = estimate_similarity_transform(kps, ARCFACE_DST)
    m3 = np.vstack([m, [0.0, 0.0, 1.0]])
    inv = np.linalg.inv(m3)
    coeffs = (inv[0, 0], inv[0, 1], inv[0, 2], inv[1, 0], inv[1, 1], inv[1, 2])
    return im.transform((112, 112), Image.Transform.AFFINE, coeffs, resample=Image.Resampling.BILINEAR)


def nms(boxes, scores, iou_thresh: float = 0.4) -> list[int]:
    import numpy as np
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1 + 1) * np.maximum(0.0, y2 - y1 + 1)
    order = scores.argsort()[::-1]
    keep = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1 + 1)
        h = np.maximum(0.0, yy2 - yy1 + 1)
        inter = w * h
        ovr = inter / (areas[i] + areas[order[1:]] - inter + 1e-6)
        order = order[np.where(ovr <= iou_thresh)[0] + 1]
    return keep


def load_rgb_image(path: Path, max_side: int = 800) -> Image.Image | None:
    try:
        with Image.open(path) as im:
            if path.suffix.lower() in ('.jpg', '.jpeg'):
                im.draft('RGB', (max_side, max_side))
            im = ImageOps.exif_transpose(im)
            if max(im.size) > max_side:
                im.thumbnail((max_side, max_side), Image.Resampling.BILINEAR)
            return im.convert('RGB')
    except Exception:
        return None


def classify_scores(ms: float, cs: float, fsc: float, fdim: float) -> str:
    if (
        (ms >= 0.50 and cs >= 0.40 and fsc >= 0.62 and fdim >= 34)
        or (ms >= 0.56 and fsc >= 0.58 and fdim >= 30)
        or (ms >= 0.52 and cs >= 0.45 and fsc >= 0.55 and fdim >= 26)
    ):
        return 'high'
    if ms >= 0.37 and cs >= 0.30 and fsc >= 0.55 and fdim >= 26:
        return 'review'
    return 'other'


def _make_ort_options(threads: int = 1):
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = 1
    opts.enable_mem_pattern = False
    opts.enable_cpu_mem_arena = False
    opts.log_severity_level = 3
    return ort, opts


class FaceDetectorStage:
    """Stage A: loads only det_10g.onnx (~45 MB RSS) to detect and align face crops."""

    def __init__(self, models_dir: Path, threads: int = 1, det_size: int = 640):
        import numpy as np

        ort, opts = _make_ort_options(threads=threads)
        self.sess = ort.InferenceSession(
            str(models_dir / 'det_10g.onnx'),
            sess_options=opts,
            providers=['CPUExecutionProvider'],
        )
        self.input_name = self.sess.get_inputs()[0].name
        self.det_size = det_size
        self.fmc = 3
        self.strides = [8, 16, 32]
        self._anchors = {}
        for stride in self.strides:
            h = det_size // stride
            w = det_size // stride
            centers = np.stack(np.mgrid[:h, :w][::-1], axis=-1).astype(np.float32) * stride
            self._anchors[stride] = np.stack([centers, centers], axis=2).reshape((-1, 2))

    def detect_crops(self, path: Path, score_thresh: float = 0.52) -> list[tuple[object, float, float]] | None:
        """Returns None on unreadable image, else list of (112x112 uint8 RGB array, score, min_dim)."""
        import numpy as np

        im = load_rgb_image(path, max_side=800)
        if im is None:
            return None
        w, h = im.size
        scale = min(self.det_size / w, self.det_size / h)
        nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        resized = im.resize((nw, nh), Image.Resampling.BILINEAR)
        canvas = np.zeros((self.det_size, self.det_size, 3), dtype=np.float32)
        canvas[:nh, :nw, :] = np.asarray(resized, dtype=np.float32)
        blob = ((canvas - 127.5) / 128.0).transpose(2, 0, 1)[None, ...]

        outs = self.sess.run(None, {self.input_name: blob})
        scores_list, bboxes_list, kps_list = [], [], []
        for idx, stride in enumerate(self.strides):
            scores = outs[idx].reshape(-1)
            bbox_preds = outs[idx + self.fmc].reshape(-1, 4) * stride
            kps_preds = outs[idx + self.fmc * 2].reshape(-1, 10) * stride
            pos = np.where(scores >= score_thresh)[0]
            if pos.size == 0:
                continue
            anchors = self._anchors[stride][pos]
            bp = bbox_preds[pos]
            boxes = np.stack(
                [anchors[:, 0] - bp[:, 0], anchors[:, 1] - bp[:, 1], anchors[:, 0] + bp[:, 2], anchors[:, 1] + bp[:, 3]],
                axis=-1,
            ) / scale
            kp = kps_preds[pos].reshape(-1, 5, 2)
            kp[:, :, 0] = (anchors[:, 0:1] + kp[:, :, 0]) / scale
            kp[:, :, 1] = (anchors[:, 1:2] + kp[:, :, 1]) / scale
            scores_list.append(scores[pos])
            bboxes_list.append(boxes)
            kps_list.append(kp)

        if not scores_list:
            return []
        all_scores = np.concatenate(scores_list)
        all_boxes = np.concatenate(bboxes_list)
        all_kps = np.concatenate(kps_list)
        keep = nms(all_boxes, all_scores, 0.4)
        crops: list[tuple[object, float, float]] = []
        for i in keep:
            box = all_boxes[i]
            min_dim = float(min(box[2] - box[0], box[3] - box[1]))
            if min_dim < 22:
                continue
            crop_img = align_face_112(im, all_kps[i])
            crops.append((np.asarray(crop_img, dtype=np.uint8), float(all_scores[i]), min_dim))
        return crops

    def close(self) -> None:
        self.sess = None
        release_working_set()


class FaceRecognizerStage:
    """Stage B: loads only w600k_r50.onnx to score aligned 112x112 face crops."""

    def __init__(self, models_dir: Path, threads: int = 1, prototypes_file: str = DEFAULT_PROTOTYPES_FILE):
        import numpy as np

        ort, opts = _make_ort_options(threads=threads)
        self.sess = ort.InferenceSession(
            str(models_dir / 'w600k_r50.onnx'),
            sess_options=opts,
            providers=['CPUExecutionProvider'],
        )
        self.input_name = self.sess.get_inputs()[0].name
        npz = np.load(models_dir / prototypes_file)
        self.centroid = npz['centroid']
        self.prototypes = npz['prototypes']

    def score_crop(self, crop_u8) -> tuple[float, float]:
        import numpy as np

        blob = ((crop_u8.astype(np.float32) - 127.5) / 127.5).transpose(2, 0, 1)[None, ...]
        feat = self.sess.run(None, {self.input_name: blob})[0][0]
        emb = feat / (np.linalg.norm(feat) + 1e-8)
        ms = float((self.prototypes @ emb).max())
        cs = float(self.centroid @ emb)
        return ms, cs

    def close(self) -> None:
        self.sess = None
        release_working_set()


class AutoClassifierService:
    def __init__(
        self,
        photo_root: Path,
        data_dir: Path = DEFAULT_DATA_DIR,
        models_dir: Path = DEFAULT_MODELS_DIR,
        rescan_url: str = 'http://127.0.0.1:4567/api/rescan',
        min_age_seconds: float = MIN_FILE_AGE_SECONDS,
        min_free_ram_mb: int = MIN_FREE_RAM_MB_FOR_REC,
        detector_factory: Callable | None = None,
        recognizer_factory: Callable | None = None,
        free_ram_fn: Callable[[], int | None] | None = None,
        target_folder: str | None = None,
        review_folder: str | None = None,
        prototypes_file: str | None = None,
    ):
        self.photo_root = Path(photo_root)
        self.data_dir = Path(data_dir)
        self.models_dir = Path(models_dir)
        cfg = load_classifier_config(self.data_dir)
        self.target_folder = (target_folder or cfg['target_folder']).strip() or DEFAULT_TARGET_FOLDER
        self.review_folder = (review_folder or cfg['review_folder']).strip() or DEFAULT_REVIEW_FOLDER
        self.prototypes_file = (prototypes_file or cfg['prototypes_file']).strip() or DEFAULT_PROTOTYPES_FILE
        self.skip_top_folders = {self.target_folder, self.review_folder}
        self.rescan_url = rescan_url
        self.min_age_seconds = min_age_seconds
        self.min_free_ram_mb = min_free_ram_mb
        self._detector_factory = detector_factory or (lambda: FaceDetectorStage(self.models_dir))
        self._recognizer_factory = recognizer_factory or (
            lambda: FaceRecognizerStage(self.models_dir, prototypes_file=self.prototypes_file)
        )
        self._free_ram_fn = free_ram_fn or get_free_ram_mb
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / 'classifier.db'
        self.status_path = self.data_dir / 'classifier-status.json'
        self.trigger_path = self.data_dir / 'classifier.trigger'
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout = 15000')
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute('PRAGMA journal_mode = WAL')
            conn.execute('PRAGMA synchronous = NORMAL')
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_files (
                    rel_path TEXT PRIMARY KEY,
                    mtime_ns INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    max_sim REAL NOT NULL,
                    cent_sim REAL NOT NULL,
                    face_score REAL NOT NULL,
                    face_min_dim REAL NOT NULL,
                    dst_rel TEXT,
                    processed_at INTEGER NOT NULL
                )
                """
            )
            conn.commit()

    def _write_status(self, **fields) -> dict:
        cur = {}
        try:
            loaded = json.loads(self.status_path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                cur = loaded
        except (OSError, ValueError):
            cur = {}
        with self._connect() as conn:
            counts = dict(conn.execute('SELECT status, COUNT(*) FROM seen_files GROUP BY status').fetchall())
            recent = [
                {
                    'src': r['rel_path'],
                    'dst': r['dst_rel'],
                    'status': r['status'],
                    'max_sim': round(r['max_sim'], 2),
                    'at': r['processed_at'],
                }
                for r in conn.execute(
                    'SELECT rel_path, dst_rel, status, max_sim, processed_at '
                    'FROM seen_files WHERE dst_rel IS NOT NULL ORDER BY processed_at DESC LIMIT 10'
                )
            ]
        cur.update(fields)
        cur.update(
            {
                'enabled': True,
                'pid': os.getpid(),
                'photo_root': str(self.photo_root),
                'counts': {
                    'high': int(counts.get('high', 0)),
                    'review': int(counts.get('review', 0)),
                    'other': int(counts.get('other', 0)),
                    'error': int(counts.get('error', 0)),
                },
                'recent_moves': recent,
            }
        )
        tmp = self.data_dir / f'.classifier-status-{uuid.uuid4().hex}.tmp'
        try:
            tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(tmp, self.status_path)
        finally:
            tmp.unlink(missing_ok=True)
        return cur

    def _iter_library_files(self):
        exts = library_index.allowed_extensions()
        root_resolved = self.photo_root.resolve()
        stack: list[tuple[Path, str]] = [(root_resolved, '')]
        while stack:
            cur_dir, prefix = stack.pop()
            try:
                entries = list(os.scandir(cur_dir))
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
                    if not prefix and name in self.skip_top_folders:
                        continue
                    sub = f'{prefix}/{name}' if prefix else name
                    stack.append((Path(entry.path), sub))
                    continue
                if name.startswith('nascab.tmp.') or name.endswith('.pending') or '.' not in name:
                    continue
                ext = name.rsplit('.', 1)[1].lower()
                if ext not in exts:
                    continue
                rel = f'{prefix}/{name}' if prefix else name
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                yield rel, Path(entry.path), st

    def seed_before(self, cutoff_epoch: float) -> int:
        """Mark existing files with mtime <= cutoff_epoch as already-seen 'other'."""
        if not self.photo_root.is_dir():
            return 0
        now_i = int(time.time())
        rows = []
        for rel, _, st in self._iter_library_files():
            if st.st_mtime <= cutoff_epoch:
                rows.append((rel, st.st_mtime_ns, st.st_size, 'other', -1.0, -1.0, 0.0, 0.0, None, now_i))
        with self._connect() as conn:
            conn.executemany(
                'INSERT OR IGNORE INTO seen_files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                rows,
            )
            conn.commit()
        self._write_status(state='idle', last_check_at=now_i, error=None)
        return len(rows)

    def _find_pending(self, limit: int = MAX_BATCH_PER_PASS) -> list[tuple[str, Path, int, int]]:
        if not self.photo_root.is_dir():
            return []
        now = time.time()
        with self._connect() as conn:
            seen = {r['rel_path']: r['size'] for r in conn.execute('SELECT rel_path, size FROM seen_files')}

        pending: list[tuple[str, Path, int, int]] = []
        for rel, full, st in self._iter_library_files():
            prev_size = seen.get(rel)
            if prev_size is not None and prev_size == st.st_size:
                continue
            if (now - st.st_mtime) < self.min_age_seconds:
                continue
            pending.append((rel, full, st.st_mtime_ns, st.st_size))

        # Newest files first so freshly uploaded photos appear on the frame promptly
        pending.sort(key=lambda x: x[2], reverse=True)
        return pending[:limit]

    def _move_classified(self, rel: str, src: Path, status: str) -> str | None:
        if status == 'high':
            base_dst = self.photo_root / self.target_folder / 'AI归档'
        elif status == 'review':
            base_dst = self.photo_root / self.review_folder
        else:
            return None
        sub = Path(*rel.split('/')) if '/' in rel else (Path('根目录') / rel)
        dst = base_dst / sub
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            n = 1
            while True:
                cand = dst.with_name(f'{dst.stem}_ai{n}{dst.suffix}')
                if not cand.exists():
                    dst = cand
                    break
                n += 1
        os.replace(src, dst)
        return str(dst.relative_to(self.photo_root)).replace('\\', '/')

    def _append_manifest(self, record: dict) -> None:
        try:
            manifest = self.photo_root / '.archive_manifest_auto.jsonl'
            with open(manifest, 'a', encoding='utf-8') as f:
                f.write(json.dumps(record, ensure_ascii=False) + '\n')
        except OSError:
            pass

    def _notify_rescan(self) -> None:
        if not self.rescan_url:
            return
        try:
            req = urllib.request.Request(self.rescan_url, method='POST')
            with urllib.request.urlopen(req, timeout=10):
                pass
        except Exception:
            pass

    def _record_result(
        self,
        rel: str,
        mtime_ns: int,
        size: int,
        status: str,
        ms: float,
        cs: float,
        fsc: float,
        fdim: float,
        dst_rel: str | None,
    ) -> None:
        now_ts = int(time.time())
        with self._connect() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO seen_files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (rel, mtime_ns, size, status, ms, cs, fsc, fdim, dst_rel, now_ts),
            )
            conn.commit()
        if dst_rel:
            self._append_manifest(
                {
                    'at': now_ts,
                    'src': rel,
                    'dst': dst_rel,
                    'tag': status,
                    'max_sim': round(ms, 3),
                    'cent_sim': round(cs, 3),
                }
            )

    def run_once(self, limit: int = MAX_BATCH_PER_PASS) -> dict:
        now_i = int(time.time())
        if not self.photo_root.is_dir():
            return self._write_status(state='offline', last_check_at=now_i, error=f'目录不可访问：{self.photo_root}')

        pending = self._find_pending(limit=limit)
        if not pending:
            return self._write_status(state='idle', last_check_at=now_i, pending=0, error=None)

        self._write_status(state='running', last_check_at=now_i, pending=len(pending), error=None)
        t0 = time.time()
        batch = {'scanned': 0, 'high': 0, 'review': 0, 'other': 0, 'error': 0}

        # Stage A: load detector ONLY, extract aligned 112x112 face crops, unload immediately
        with_faces: list[tuple[str, Path, int, int, list[tuple[object, float, float]]]] = []
        no_faces_or_err: list[tuple[str, int, int, str]] = []
        detector = None
        try:
            detector = self._detector_factory()
            for rel, full, mtime_ns, size in pending:
                if not full.is_file():
                    continue
                crops = detector.detect_crops(full, score_thresh=0.52)
                if crops is None:
                    no_faces_or_err.append((rel, mtime_ns, size, 'error'))
                elif not crops:
                    no_faces_or_err.append((rel, mtime_ns, size, 'other'))
                else:
                    with_faces.append((rel, full, mtime_ns, size, crops))
                time.sleep(0.02)
        except Exception as exc:
            return self._write_status(state='error', last_check_at=int(time.time()), error=f'检测阶段失败：{exc}')
        finally:
            if detector is not None:
                if hasattr(detector, 'close'):
                    detector.close()
                del detector
                release_working_set()

        # Commit non-face & unreadable files immediately
        for rel, mtime_ns, size, status in no_faces_or_err:
            self._record_result(rel, mtime_ns, size, status, -1.0, -1.0, 0.0, 0.0, None)
            batch['scanned'] += 1
            batch[status] += 1

        # Fast exit if zero faces across the whole batch — never touch recognizer model!
        if not with_faces:
            batch['duration_s'] = round(time.time() - t0, 1)
            return self._write_status(
                state='idle',
                last_check_at=int(time.time()),
                last_run_at=int(time.time()),
                pending=0,
                last_batch=batch,
                error=None,
            )

        # Stage B: verify RAM headroom, then load recognizer ONLY, score crops, unload immediately
        free_mb = self._free_ram_fn()
        if free_mb is not None and free_mb < self.min_free_ram_mb:
            return self._write_status(
                state='deferred_low_ram',
                last_check_at=int(time.time()),
                pending=len(with_faces),
                free_ram_mb=free_mb,
                error=f'可用内存偏低（{free_mb} MB < {self.min_free_ram_mb} MB），已暂缓识别',
            )

        recognizer = None
        try:
            recognizer = self._recognizer_factory()
            for rel, full, mtime_ns, size, crops in with_faces:
                if not full.is_file():
                    continue
                best = (-1.0, -1.0, 0.0, 0.0)
                for crop_u8, fsc, fdim in crops:
                    ms, cs = recognizer.score_crop(crop_u8)
                    if ms > best[0]:
                        best = (ms, cs, fsc, fdim)
                ms, cs, fsc, fdim = best
                status = classify_scores(ms, cs, fsc, fdim)
                dst_rel = None
                if status in ('high', 'review'):
                    try:
                        dst_rel = self._move_classified(rel, full, status)
                    except OSError:
                        status = 'error'
                self._record_result(rel, mtime_ns, size, status, ms, cs, fsc, fdim, dst_rel)
                batch['scanned'] += 1
                batch[status] += 1
                time.sleep(0.02)
        except Exception as exc:
            return self._write_status(state='error', last_check_at=int(time.time()), error=f'识别阶段失败：{exc}')
        finally:
            if recognizer is not None:
                if hasattr(recognizer, 'close'):
                    recognizer.close()
                del recognizer
            with_faces.clear()
            release_working_set()

        batch['duration_s'] = round(time.time() - t0, 1)
        if batch['high'] > 0 or batch['review'] > 0:
            self._notify_rescan()
        return self._write_status(
            state='idle',
            last_check_at=int(time.time()),
            last_run_at=int(time.time()),
            pending=0,
            last_batch=batch,
            error=None,
        )

    def serve_forever(self, poll_seconds: float = DEFAULT_POLL_SECONDS) -> None:
        lower_process_priority()
        self._write_status(state='idle', last_check_at=int(time.time()), error=None)
        last_poll = 0.0
        while True:
            triggered = self.trigger_path.exists()
            if triggered:
                self.trigger_path.unlink(missing_ok=True)
            now = time.monotonic()
            if triggered or (now - last_poll) >= poll_seconds:
                last_poll = now
                try:
                    res = self.run_once(limit=MAX_BATCH_PER_PASS)
                    if res.get('state') == 'idle' and res.get('last_batch', {}).get('scanned', 0) >= MAX_BATCH_PER_PASS:
                        last_poll = now - poll_seconds + 5.0
                except Exception as exc:
                    self._write_status(state='error', last_check_at=int(time.time()), error=str(exc))
            time.sleep(3.0)


def load_photo_root() -> Path:
    storage_file = DEFAULT_DATA_DIR / 'storage.json'
    if os.environ.get('PHOTO_FRAME_IMAGE_DIR'):
        return Path(os.environ['PHOTO_FRAME_IMAGE_DIR'])
    if storage_file.is_file():
        try:
            cfg = json.loads(storage_file.read_text(encoding='utf-8-sig'))
            if cfg.get('image_dir'):
                return Path(cfg['image_dir'])
        except (OSError, ValueError):
            pass
    return BASE / 'images'


def main() -> None:
    ap = argparse.ArgumentParser(description='Local Photo Frame Auto-Classifier Service')
    ap.add_argument('--photo-root', help='Photo root directory (defaults to frame-data/storage.json)')
    ap.add_argument('--data-dir', default=str(DEFAULT_DATA_DIR))
    ap.add_argument('--models-dir', default=str(DEFAULT_MODELS_DIR))
    ap.add_argument('--poll', type=float, default=DEFAULT_POLL_SECONDS)
    ap.add_argument('--once', action='store_true', help='Run one pass and exit')
    ap.add_argument('--seed-before-ts', type=float, help='Mark files with mtime <= epoch as already seen')
    ap.add_argument('--rescan-url', default='http://127.0.0.1:4567/api/rescan')
    ap.add_argument('--target-folder', help='Destination top-level folder for high-confidence matches')
    ap.add_argument('--review-folder', help='Destination top-level folder for borderline matches')
    ap.add_argument('--prototypes-file', help='Face prototypes NPZ filename inside --models-dir')
    args = ap.parse_args()

    svc = AutoClassifierService(
        photo_root=Path(args.photo_root) if args.photo_root else load_photo_root(),
        data_dir=Path(args.data_dir),
        models_dir=Path(args.models_dir),
        rescan_url=args.rescan_url,
        target_folder=args.target_folder,
        review_folder=args.review_folder,
        prototypes_file=args.prototypes_file,
    )
    if args.seed_before_ts is not None:
        seeded = svc.seed_before(args.seed_before_ts)
        print(json.dumps({'seeded': seeded, 'cutoff': args.seed_before_ts}, ensure_ascii=False), flush=True)
    elif args.once:
        print(json.dumps(svc.run_once(), ensure_ascii=False, indent=2), flush=True)
    else:
        svc.serve_forever(poll_seconds=args.poll)


if __name__ == '__main__':
    main()
