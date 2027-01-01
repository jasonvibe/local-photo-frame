"""Low-level SQLite connection lifecycle and atomic file/JSON persistence utilities."""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterator
import uuid

_logger = logging.getLogger(__name__)


@contextmanager
def sqlite_connection(
    db_path: str | Path,
    *,
    timeout: float = 15.0,
    init_fn: Callable[[sqlite3.Connection], None] | None = None,
) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection, commit/rollback transaction, and always close on exit."""
    busy_ms = max(1, int(timeout * 1000))
    conn = sqlite3.connect(str(db_path), timeout=timeout)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f'PRAGMA busy_timeout = {busy_ms}')
        if init_fn is not None:
            init_fn(conn)
        yield conn
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def atomic_write_text(path: str | Path, content: str, encoding: str = 'utf-8') -> None:
    """Write text atomically via a unique sibling temporary file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f'.{target.name}.{uuid.uuid4().hex}.pending'
    try:
        temporary.write_text(content, encoding=encoding)
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def atomic_write_json(
    path: str | Path,
    payload: Any,
    *,
    indent: int | None = None,
) -> None:
    """Serialize payload as UTF-8 JSON and persist atomically."""
    text = json.dumps(payload, ensure_ascii=False, indent=indent)
    if indent is not None:
        text += '\n'
    atomic_write_text(path, text, encoding='utf-8')


def read_json_dict(
    path: str | Path,
    *,
    default: Any = None,
    logger: logging.Logger | None = None,
) -> Any:
    """Read a JSON object (UTF-8 / UTF-8 BOM) with warning logs on corruption.

    Missing files return a fresh copy of `default` quietly.
    Corrupt JSON, I/O failures, or non-dict JSON values log a warning and return `default`.
    """
    fallback = dict(default) if isinstance(default, dict) else default
    target = Path(path)
    try:
        raw_text = target.read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return fallback
    except OSError as exc:
        (logger or _logger).warning('Failed to read JSON file %s: %s', target, exc)
        return fallback

    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        (logger or _logger).warning('Corrupt JSON in %s, using fallback: %s', target, exc)
        return fallback

    if not isinstance(parsed, dict):
        (logger or _logger).warning(
            'Expected JSON object in %s, got %s; using fallback',
            target,
            type(parsed).__name__,
        )
        return fallback
    return parsed
