"""Tests for family message board (board_service.py) and /api/display-state aggregation."""
from concurrent.futures import ThreadPoolExecutor
import time

import pytest

import app as frame_app
import board_service
import calendar_service


@pytest.fixture
def board_env(tmp_path, monkeypatch):
    photos = tmp_path / 'images'
    recycle = tmp_path / 'recycle'
    thumbs = tmp_path / 'thumbnails'
    photos.mkdir()
    recycle.mkdir()
    thumbs.mkdir()
    monkeypatch.setattr(frame_app, 'IMAGE_DIRECTORY', str(photos))
    monkeypatch.setattr(frame_app, 'RECYCLE', recycle)
    monkeypatch.setattr(frame_app, 'THUMBNAILS', thumbs)
    monkeypatch.setattr(frame_app, 'SETTINGS_FILE', str(tmp_path / 'settings.txt'))
    monkeypatch.setattr(calendar_service, 'DATA', tmp_path / 'frame-data')
    return frame_app.app.test_client(), tmp_path


def test_board_crud_sorting_and_validation(board_env):
    client, _ = board_env

    # Empty initially
    r0 = client.get('/api/messages')
    assert r0.status_code == 200
    assert r0.headers['Cache-Control'] == 'no-store'
    assert r0.json == {'version': 0, 'items': [], 'active_count': 0}

    # Validation failures
    for bad in (
        None,
        [],
        {},
        {'content': '   '},
        {'content': 'x' * 141},
        {'content': 'hi', 'author': 'a' * 17},
        {'content': 'hi', 'tone': 'neon'},
        {'content': 'hi', 'pinned': 'yes'},
        {'content': 'hi', 'expires_in_days': -1},
        {'content': 'hi', 'expires_in_days': 999},
        {'content': 'hi', 'expires_at': 'not-a-date'},
    ):
        assert client.post('/api/messages', json=bad).status_code == 400

    # Create normal + pinned messages -> pinned sorts first
    r1 = client.post('/api/messages', json={'content': '桌上有切好的橙子', 'author': '妈妈', 'tone': 'sage'})
    assert r1.status_code == 201
    m1 = r1.json['item']
    assert m1['author'] == '妈妈' and m1['tone'] == 'sage' and m1['pinned'] is False

    r2 = client.post(
        '/api/messages',
        json={'content': '今晚七点吃火锅', 'author': '爸爸', 'tone': 'amber', 'pinned': True, 'expires_in_days': 3},
    )
    assert r2.status_code == 201
    m2 = r2.json['item']
    assert m2['pinned'] is True and m2['expires_at'] is not None

    listed = client.get('/api/messages').json
    assert listed['version'] == 2
    assert [x['id'] for x in listed['items']] == [m2['id'], m1['id']]

    # Patch message content and toggle pin
    p = client.patch(f'/api/messages/{m1["id"]}', json={'content': '橙子在冰箱上层', 'pinned': True, 'tone': 'sky'})
    assert p.status_code == 200
    assert p.json['item']['content'] == '橙子在冰箱上层'
    assert p.json['item']['pinned'] is True and p.json['item']['tone'] == 'sky'

    # Delete message
    d = client.delete(f'/api/messages/{m2["id"]}')
    assert d.status_code == 200
    assert [x['id'] for x in d.json['items']] == [m1['id']]

    # Missing IDs return 404
    assert client.patch('/api/messages/missing', json={'pinned': False}).status_code == 404
    assert client.delete('/api/messages/missing').status_code == 404


def test_board_expiration_and_active_limit(tmp_path):
    now = [1_750_000_000.0]
    store = board_service.BoardStore(lambda: tmp_path, now_getter=lambda: now[0])

    # Create a message expiring in 10 seconds and a permanent one
    short = store.create_message({'content': '限时提醒', 'expires_at': int(now[0] + 10)})['item']
    perm = store.create_message({'content': '欢迎回家', 'expires_in_days': None})['item']
    assert len(store.list_messages()['items']) == 2
    assert store.summary()['active_count'] == 2

    # Advance time past expiration
    now[0] += 20
    active = store.list_messages()
    assert [x['id'] for x in active['items']] == [perm['id']]
    assert store.summary()['active_count'] == 1

    # ?all=1 still exposes expired entries flagged expired=True
    all_view = store.list_messages(include_expired=True)
    by_id = {x['id']: x for x in all_view['items']}
    assert by_id[short['id']]['expired'] is True
    assert by_id[perm['id']]['expired'] is False

    # Enforce 50 active messages cap
    for i in range(49):
        store.create_message({'content': f'留言 {i}'})
    with pytest.raises(ValueError, match='最多 50 条'):
        store.create_message({'content': '超过上限'})


def test_board_dual_process_atomic_persistence(tmp_path):
    """Two independent BoardStore instances sharing frame-data/ stay atomic and readable."""
    writer_a = board_service.BoardStore(lambda: tmp_path)
    reader_b = board_service.BoardStore(lambda: tmp_path)

    def write_one(idx: int):
        writer_a.create_message({'content': f'并发留言 {idx}', 'author': f'成员{idx}'})
        snap = reader_b.list_messages()
        assert isinstance(snap['items'], list)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write_one, range(10)))

    assert len(reader_b.list_messages()['items']) == 10
    assert [p for p in tmp_path.iterdir() if 'pending' in p.name] == []


def test_display_state_aggregates_all_subsystems(board_env):
    client, _ = board_env
    s0 = client.get('/api/display-state')
    assert s0.status_code == 200
    assert s0.headers['Cache-Control'] == 'no-store'
    body = s0.json
    assert set(body.keys()) >= {'library', 'frame', 'messages', 'settings', 'display', 'qr_hash'}
    assert body['messages']['version'] == 0 and body['messages']['active_count'] == 0

    # Adding a message updates messages.effective_version in /api/display-state
    client.post('/api/messages', json={'content': '周末去海边'})
    s1 = client.get('/api/display-state').json
    assert s1['messages']['version'] == 1
    assert s1['messages']['active_count'] == 1
    assert s1['messages']['effective_version'] != body['messages']['effective_version']

    # Gallery page renders unified stage-host and asset version
    page = client.get('/')
    assert page.status_code == 200
    assert 'id="stage-host"' in page.text
    assert '/static/stage.js?v=' in page.text
    assert '/static/cover.css?v=' in page.text
