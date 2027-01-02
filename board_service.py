"""Shared on-disk family message board for dual-process display and mobile management."""
from __future__ import annotations

from datetime import date, datetime, time as dt_time, timedelta
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable
import uuid

from flask import Blueprint, jsonify, request

from storage_utils import atomic_write_json, read_json_dict

logger = logging.getLogger(__name__)

VALID_TONES = ('amber', 'sage', 'sky', 'rose')
DEFAULT_AUTHOR = '家人'
MAX_CONTENT_LEN = 140
MAX_AUTHOR_LEN = 16
MAX_ACTIVE_MESSAGES = 50
MAX_STORED_MESSAGES = 200


def _end_of_local_day(day: date) -> int:
    return int(datetime.combine(day, dt_time(23, 59, 59)).timestamp())


def _parse_expiration(payload: dict[str, Any], *, now_ts: float, keep_existing: bool = False, current: int | None = None) -> int | None:
    has_days = 'expires_in_days' in payload
    has_at = 'expires_at' in payload
    if not has_days and not has_at:
        return current if keep_existing else None

    if has_days:
        raw_days = payload['expires_in_days']
        if raw_days is None or raw_days == '':
            return None
        if isinstance(raw_days, bool):
            raise ValueError('有效期格式不正确')
        try:
            days = int(raw_days)
        except (TypeError, ValueError) as exc:
            raise ValueError('有效期格式不正确') from exc
        if days < 0 or days > 365:
            raise ValueError('有效期必须在 0 到 365 天之间')
        target_day = datetime.fromtimestamp(now_ts).date() + timedelta(days=days)
        return _end_of_local_day(target_day)

    raw_at = payload['expires_at']
    if raw_at is None or raw_at == '':
        return None
    if isinstance(raw_at, bool):
        raise ValueError('过期时间格式不正确')
    if isinstance(raw_at, (int, float)):
        ts = int(raw_at)
        if ts < 0:
            raise ValueError('过期时间格式不正确')
        return ts
    if isinstance(raw_at, str):
        text = raw_at.strip()
        if not text:
            return None
        try:
            parsed_day = date.fromisoformat(text[:10])
        except ValueError as exc:
            raise ValueError('过期日期格式应为 YYYY-MM-DD') from exc
        if not (2000 <= parsed_day.year <= 2099):
            raise ValueError('过期日期超出有效范围')
        return _end_of_local_day(parsed_day)
    raise ValueError('过期时间格式不正确')


def _normalize_item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    msg_id = raw.get('id')
    content = raw.get('content')
    if not isinstance(msg_id, str) or not msg_id.strip():
        return None
    if not isinstance(content, str) or not content.strip():
        return None
    author = raw.get('author')
    author_str = author.strip()[:MAX_AUTHOR_LEN] if isinstance(author, str) and author.strip() else DEFAULT_AUTHOR
    tone = raw.get('tone') if raw.get('tone') in VALID_TONES else 'amber'
    pinned = bool(raw.get('pinned', False))
    created_at = raw.get('created_at')
    updated_at = raw.get('updated_at', created_at)
    if not isinstance(created_at, (int, float)) or isinstance(created_at, bool):
        created_at = 0
    if not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool):
        updated_at = created_at
    expires_at = raw.get('expires_at')
    if isinstance(expires_at, bool) or (expires_at is not None and not isinstance(expires_at, (int, float))):
        expires_at = None
    return {
        'id': msg_id.strip(),
        'content': content.strip()[:MAX_CONTENT_LEN],
        'author': author_str,
        'tone': tone,
        'pinned': pinned,
        'created_at': int(created_at),
        'updated_at': int(updated_at),
        'expires_at': int(expires_at) if expires_at is not None else None,
    }


def _is_active(item: dict[str, Any], now_ts: float) -> bool:
    exp = item.get('expires_at')
    return exp is None or exp > now_ts


def _sort_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda x: (not x['pinned'], -x['created_at'], x['id']))


class BoardStore:
    """Atomic JSON-backed family message store safe across dual Waitress processes."""

    def __init__(
        self,
        data_dir_getter: Callable[[], Path],
        *,
        now_getter: Callable[[], float] = time.time,
    ) -> None:
        self._data_dir_getter = data_dir_getter
        self._now_getter = now_getter
        self._lock = threading.Lock()

    def file_path(self) -> Path:
        d = Path(self._data_dir_getter())
        d.mkdir(parents=True, exist_ok=True)
        return d / 'messages.json'

    def _read_state(self) -> dict[str, Any]:
        raw = read_json_dict(self.file_path(), default={'version': 0, 'items': []}, logger=logger)
        version = raw.get('version', 0)
        if not isinstance(version, int) or isinstance(version, bool) or version < 0:
            version = 0
        raw_items = raw.get('items', [])
        items: list[dict[str, Any]] = []
        if isinstance(raw_items, list):
            for entry in raw_items:
                norm = _normalize_item(entry)
                if norm is not None:
                    items.append(norm)
        return {'version': version, 'items': items}

    def _write_state(self, state: dict[str, Any]) -> None:
        atomic_write_json(self.file_path(), state)

    def list_messages(self, *, include_expired: bool = False) -> dict[str, Any]:
        now_ts = self._now_getter()
        state = self._read_state()
        active = _sort_items([item for item in state['items'] if _is_active(item, now_ts)])
        if include_expired:
            expired = _sort_items([item for item in state['items'] if not _is_active(item, now_ts)])
            all_items = [
                {**item, 'expired': False} for item in active
            ] + [
                {**item, 'expired': True} for item in expired
            ]
            return {
                'version': state['version'],
                'items': all_items,
                'active_count': len(active),
            }
        return {
            'version': state['version'],
            'items': active,
            'active_count': len(active),
        }

    def summary(self) -> dict[str, Any]:
        now_ts = self._now_getter()
        state = self._read_state()
        active_ids = [item['id'] for item in _sort_items(state['items']) if _is_active(item, now_ts)]
        count = len(active_ids)
        return {
            'version': state['version'],
            'active_count': count,
            'effective_version': f'{state["version"]}:{count}',
        }

    def create_message(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError('请提供有效的留言内容')
        raw_content = payload.get('content')
        if not isinstance(raw_content, str):
            raise ValueError('请输入留言内容')
        content = raw_content.strip()
        if not (1 <= len(content) <= MAX_CONTENT_LEN):
            raise ValueError(f'留言内容请控制在 1 到 {MAX_CONTENT_LEN} 个字之间')

        raw_author = payload.get('author', DEFAULT_AUTHOR)
        if raw_author is None:
            raw_author = DEFAULT_AUTHOR
        if not isinstance(raw_author, str):
            raise ValueError('署名格式不正确')
        author = raw_author.strip() or DEFAULT_AUTHOR
        if len(author) > MAX_AUTHOR_LEN:
            raise ValueError(f'署名请控制在 {MAX_AUTHOR_LEN} 个字以内')

        tone = payload.get('tone', 'amber')
        if tone not in VALID_TONES:
            raise ValueError('请选择有效的便签颜色')

        pinned = payload.get('pinned', False)
        if type(pinned) is not bool:
            raise ValueError('置顶参数格式不正确')

        now_ts = self._now_getter()
        expires_at = _parse_expiration(payload, now_ts=now_ts)

        with self._lock:
            state = self._read_state()
            active_items = [item for item in state['items'] if _is_active(item, now_ts)]
            if len(active_items) >= MAX_ACTIVE_MESSAGES:
                raise ValueError(f'有效留言最多 {MAX_ACTIVE_MESSAGES} 条，请先清理旧留言')

            now_int = int(now_ts)
            new_item = {
                'id': uuid.uuid4().hex[:12],
                'content': content,
                'author': author,
                'tone': tone,
                'pinned': pinned,
                'created_at': now_int,
                'updated_at': now_int,
                'expires_at': expires_at,
            }
            stored = [new_item, *state['items']][:MAX_STORED_MESSAGES]
            next_version = state['version'] + 1
            self._write_state({'version': next_version, 'items': stored})
            active_after = _sort_items([item for item in stored if _is_active(item, now_ts)])
            return {
                'version': next_version,
                'item': new_item,
                'items': active_after,
                'active_count': len(active_after),
            }

    def update_message(self, msg_id: str, payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            raise ValueError('请提供有效的更新内容')
        now_ts = self._now_getter()

        with self._lock:
            state = self._read_state()
            target_idx = next((i for i, item in enumerate(state['items']) if item['id'] == msg_id), None)
            if target_idx is None:
                return None

            item = dict(state['items'][target_idx])
            if 'content' in payload:
                raw_content = payload['content']
                if not isinstance(raw_content, str):
                    raise ValueError('留言内容格式不正确')
                content = raw_content.strip()
                if not (1 <= len(content) <= MAX_CONTENT_LEN):
                    raise ValueError(f'留言内容请控制在 1 到 {MAX_CONTENT_LEN} 个字之间')
                item['content'] = content

            if 'author' in payload:
                raw_author = payload['author']
                if raw_author is None:
                    raw_author = DEFAULT_AUTHOR
                if not isinstance(raw_author, str):
                    raise ValueError('署名格式不正确')
                author = raw_author.strip() or DEFAULT_AUTHOR
                if len(author) > MAX_AUTHOR_LEN:
                    raise ValueError(f'署名请控制在 {MAX_AUTHOR_LEN} 个字以内')
                item['author'] = author

            if 'tone' in payload:
                if payload['tone'] not in VALID_TONES:
                    raise ValueError('请选择有效的便签颜色')
                item['tone'] = payload['tone']

            if 'pinned' in payload:
                if type(payload['pinned']) is not bool:
                    raise ValueError('置顶参数格式不正确')
                item['pinned'] = payload['pinned']

            if 'expires_in_days' in payload or 'expires_at' in payload:
                item['expires_at'] = _parse_expiration(
                    payload,
                    now_ts=now_ts,
                    keep_existing=True,
                    current=item.get('expires_at'),
                )

            item['updated_at'] = int(now_ts)
            items = list(state['items'])
            items[target_idx] = item
            next_version = state['version'] + 1
            self._write_state({'version': next_version, 'items': items})
            active_after = _sort_items([x for x in items if _is_active(x, now_ts)])
            return {
                'version': next_version,
                'item': item,
                'items': active_after,
                'active_count': len(active_after),
            }

    def delete_message(self, msg_id: str) -> dict[str, Any] | None:
        now_ts = self._now_getter()
        with self._lock:
            state = self._read_state()
            remaining = [item for item in state['items'] if item['id'] != msg_id]
            if len(remaining) == len(state['items']):
                return None
            next_version = state['version'] + 1
            self._write_state({'version': next_version, 'items': remaining})
            active_after = _sort_items([x for x in remaining if _is_active(x, now_ts)])
            return {
                'version': next_version,
                'deleted': msg_id,
                'items': active_after,
                'active_count': len(active_after),
            }


def create_board_blueprint(get_store: Callable[[], BoardStore]) -> Blueprint:
    """Create the /api/messages REST Blueprint."""
    bp = Blueprint('board', __name__)

    @bp.route('/api/messages', methods=['GET', 'POST'])
    def messages_collection():
        store = get_store()
        if request.method == 'GET':
            include_all = request.args.get('all') == '1'
            response = jsonify(store.list_messages(include_expired=include_all))
            response.headers['Cache-Control'] = 'no-store'
            return response
        data = request.get_json(silent=True)
        try:
            result = store.create_message(data)
        except ValueError as err:
            return jsonify(message=str(err)), 400
        response = jsonify(result)
        response.headers['Cache-Control'] = 'no-store'
        return response, 201

    @bp.route('/api/messages/<msg_id>', methods=['PATCH', 'DELETE'])
    def message_item(msg_id: str):
        store = get_store()
        if request.method == 'DELETE':
            result = store.delete_message(msg_id)
            if result is None:
                return jsonify(message='未找到该留言'), 404
            response = jsonify(result)
            response.headers['Cache-Control'] = 'no-store'
            return response
        data = request.get_json(silent=True)
        try:
            result = store.update_message(msg_id, data)
        except ValueError as err:
            return jsonify(message=str(err)), 400
        if result is None:
            return jsonify(message='未找到该留言'), 404
        response = jsonify(result)
        response.headers['Cache-Control'] = 'no-store'
        return response

    return bp
