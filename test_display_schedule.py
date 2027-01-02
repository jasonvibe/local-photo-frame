import json
from datetime import datetime
from pathlib import Path

import pytest

import app as module
from display_control import (
    DEFAULT_DISPLAY_SCHEDULE,
    DisplayScheduler,
    is_in_display_window,
    next_schedule_transition,
    parse_hhmm,
    validate_schedule,
)


class FakeDisplay:
    def __init__(self, available=True, off=False):
        self.available = available
        self.off = off
        self.calls = []

    def status(self):
        return {
            'available': self.available,
            'off': self.off,
            'state': 'off' if self.off else 'on',
            'mode': 'blackout',
            'message': None if self.available else '此设备不支持 Windows 屏幕控制',
        }

    def set_off(self, off):
        if not self.available:
            raise OSError('unavailable')
        self.calls.append(bool(off))
        self.off = bool(off)
        return self.status()


def test_time_helpers_and_validation():
    assert parse_hhmm('00:00') == 0
    assert parse_hhmm('08:30') == 510
    assert parse_hhmm('23:59') == 1439
    for bad in ('', '8:00', '24:00', '12:60', 'ab:cd', None, 800):
        with pytest.raises(ValueError):
            parse_hhmm(bad)

    assert validate_schedule({'enabled': True, 'start': '08:00', 'end': '22:00'}) == {
        'enabled': True,
        'start': '08:00',
        'end': '22:00',
    }
    for bad_cfg in (
        None,
        [],
        {'enabled': 1, 'start': '08:00', 'end': '22:00'},
        {'enabled': 'true', 'start': '08:00', 'end': '22:00'},
        {'enabled': True, 'start': '08:00', 'end': '08:00'},
        {'enabled': True, 'start': '25:00', 'end': '08:00'},
    ):
        with pytest.raises(ValueError):
            validate_schedule(bad_cfg)

    # Regular daytime window [08:00, 22:00)
    assert is_in_display_window('08:00', '22:00', datetime(2026, 12, 28, 7, 59)) is False
    assert is_in_display_window('08:00', '22:00', datetime(2026, 12, 28, 8, 0)) is True
    assert is_in_display_window('08:00', '22:00', datetime(2026, 12, 28, 21, 59)) is True
    assert is_in_display_window('08:00', '22:00', datetime(2026, 12, 28, 22, 0)) is False

    assert next_schedule_transition('08:00', '22:00', datetime(2026, 12, 28, 7, 59)) == ('08:00', 'on')
    assert next_schedule_transition('08:00', '22:00', datetime(2026, 12, 28, 8, 0)) == ('22:00', 'off')

    # Cross-midnight window [18:00, 02:00)
    assert is_in_display_window('18:00', '02:00', datetime(2026, 12, 28, 17, 59)) is False
    assert is_in_display_window('18:00', '02:00', datetime(2026, 12, 28, 18, 0)) is True
    assert is_in_display_window('18:00', '02:00', datetime(2026, 12, 28, 23, 59)) is True
    assert is_in_display_window('18:00', '02:00', datetime(2026, 12, 29, 0, 0)) is True
    assert is_in_display_window('18:00', '02:00', datetime(2026, 12, 29, 1, 59)) is True
    assert is_in_display_window('18:00', '02:00', datetime(2026, 12, 29, 2, 0)) is False
    assert next_schedule_transition('18:00', '02:00', datetime(2026, 12, 28, 23, 0)) == ('02:00', 'off')
    assert next_schedule_transition('18:00', '02:00', datetime(2026, 12, 29, 10, 0)) == ('18:00', 'on')


def test_scheduler_automatic_transitions_day_and_midnight(tmp_path):
    now = [datetime(2026, 12, 28, 7, 30)]
    display = FakeDisplay(off=False)
    scheduler = DisplayScheduler(lambda: display, lambda: tmp_path, now_getter=lambda: now[0])

    # Default disabled schedule never toggles screen
    assert scheduler.status()['enabled'] is False
    scheduler.tick()
    assert display.calls == []

    # Enable 08:00-22:00 while at 07:30 -> immediately turns off
    sched, disp, applied = scheduler.update_schedule({'enabled': True, 'start': '08:00', 'end': '22:00'})
    assert applied is True and disp['off'] is True and sched['in_window'] is False
    assert display.calls == [True]

    # Repeated tick inside same off window does not re-issue
    scheduler.tick()
    assert display.calls == [True]

    # Enter display window at 08:00 -> turns on
    now[0] = datetime(2026, 12, 28, 8, 0)
    scheduler.tick()
    assert display.off is False and display.calls == [True, False]

    # Leave display window at 22:00 -> turns off
    now[0] = datetime(2026, 12, 28, 22, 0)
    scheduler.tick()
    assert display.off is True and display.calls == [True, False, True]

    # Cross-midnight schedule 18:00-02:00 at 22:00 -> turns on immediately
    sched, disp, applied = scheduler.update_schedule({'enabled': True, 'start': '18:00', 'end': '02:00'})
    assert applied is True and sched['cross_midnight'] is True and sched['in_window'] is True
    assert display.off is False

    now[0] = datetime(2026, 12, 29, 1, 59)
    scheduler.tick()
    assert display.off is False

    now[0] = datetime(2026, 12, 29, 2, 0)
    scheduler.tick()
    assert display.off is True


def test_scheduler_manual_override_and_touch_wake(tmp_path):
    now = [datetime(2026, 12, 28, 23, 0)]
    display = FakeDisplay(off=False)
    scheduler = DisplayScheduler(lambda: display, lambda: tmp_path, now_getter=lambda: now[0])
    scheduler.update_schedule({'enabled': True, 'start': '08:00', 'end': '22:00'})
    assert display.off is True

    # Manual wake via callback during off window keeps screen on
    display.off = False
    st = scheduler.record_manual_state(False)
    assert st['override'] == 'manual_on'
    scheduler.tick()
    assert display.off is False

    # Entering next on window clears override automatically
    now[0] = datetime(2026, 12, 29, 8, 0)
    assert scheduler.status()['override'] is None
    scheduler.tick()
    assert display.off is False

    # Next off boundary turns screen off again
    now[0] = datetime(2026, 12, 29, 22, 0)
    scheduler.tick()
    assert display.off is True

    # Fallback detection: external state flip (e.g. touch wake without callback)
    display.off = False
    scheduler.tick()
    assert display.off is False
    assert scheduler.status()['override'] == 'manual_on'

    # Enter on window then manual off keeps screen off until next off window
    now[0] = datetime(2026, 12, 30, 10, 0)
    scheduler.tick()
    assert display.off is False
    display.off = True
    st = scheduler.record_manual_state(True)
    assert st['override'] == 'manual_off'
    scheduler.tick()
    assert display.off is True

    # Manual on again clears override immediately
    display.off = False
    st = scheduler.record_manual_state(False)
    assert st['override'] is None

    # Manual off then cross into off window clears override, then next morning wakes
    display.off = True
    scheduler.record_manual_state(True)
    now[0] = datetime(2026, 12, 30, 22, 30)
    assert scheduler.status()['override'] is None
    scheduler.tick()
    assert display.off is True
    now[0] = datetime(2026, 12, 31, 8, 0)
    scheduler.tick()
    assert display.off is False


def test_corrupt_schedule_file_falls_back_to_default(tmp_path):
    (tmp_path / 'display-schedule.json').write_text('{bad json', encoding='utf-8')
    display = FakeDisplay()
    scheduler = DisplayScheduler(lambda: display, lambda: tmp_path)
    status = scheduler.status()
    assert status['enabled'] == DEFAULT_DISPLAY_SCHEDULE['enabled']
    assert status['start'] == DEFAULT_DISPLAY_SCHEDULE['start']
    assert status['end'] == DEFAULT_DISPLAY_SCHEDULE['end']


def test_api_display_schedule_and_upload_page(tmp_path, monkeypatch):
    for directory in ('images', 'recycle', 'thumbnails'):
        (tmp_path / directory).mkdir()
    now = [datetime(2026, 12, 28, 23, 0)]
    display = FakeDisplay(available=True, off=False)
    scheduler = DisplayScheduler(lambda: display, lambda: tmp_path / 'frame-data', now_getter=lambda: now[0])

    monkeypatch.setattr(module, 'IMAGE_DIRECTORY', str(tmp_path / 'images'))
    monkeypatch.setattr(module, 'RECYCLE', tmp_path / 'recycle')
    monkeypatch.setattr(module, 'THUMBNAILS', tmp_path / 'thumbnails')
    monkeypatch.setattr(module, 'SETTINGS_FILE', str(tmp_path / 'settings.txt'))
    monkeypatch.setattr(module, 'display_control', display)
    monkeypatch.setattr(module, 'display_scheduler', scheduler)
    client = module.app.test_client()

    # Initial GET
    get_res = client.get('/api/display/schedule')
    assert get_res.status_code == 200
    assert get_res.headers['Cache-Control'] == 'no-store'
    assert get_res.json['enabled'] is False

    # Validation error returns 400
    assert client.post('/api/display/schedule', json={'enabled': True, 'start': '08:00', 'end': '08:00'}).status_code == 400
    assert client.post('/api/display/schedule', json={'enabled': 'yes', 'start': '08:00', 'end': '22:00'}).status_code == 400

    # Save schedule -> persisted and immediately applied (23:00 outside 08:00-22:00 -> off)
    post_res = client.post('/api/display/schedule', json={'enabled': True, 'start': '08:00', 'end': '22:00'})
    assert post_res.status_code == 200
    assert post_res.json['applied'] is True
    assert post_res.json['display']['off'] is True
    saved = json.loads((tmp_path / 'frame-data' / 'display-schedule.json').read_text(encoding='utf-8'))
    assert saved == {'enabled': True, 'start': '08:00', 'end': '22:00'}

    # GET /api/display includes schedule block
    disp_res = client.get('/api/display')
    assert disp_res.status_code == 200
    assert disp_res.headers['Cache-Control'] == 'no-store'
    assert disp_res.json['off'] is True
    assert disp_res.json['schedule']['enabled'] is True

    # Manual wake via /api/display sets override and custom message
    wake_res = client.post('/api/display', json={'off': False})
    assert wake_res.status_code == 200
    assert wake_res.json['confirmed'] is True
    assert wake_res.json['schedule']['override'] == 'manual_on'
    assert '本次息屏时段内保持显示' in wake_res.json['message']

    # Saving schedule again clears manual override and re-applies immediately
    resave = client.post('/api/display/schedule', json={'enabled': True, 'start': '08:00', 'end': '22:00'})
    assert resave.status_code == 200
    assert resave.json['schedule']['override'] is None
    assert resave.json['display']['off'] is True

    # Disabling schedule leaves current screen state unchanged
    disable_res = client.post('/api/display/schedule', json={'enabled': False, 'start': '08:00', 'end': '22:00'})
    assert disable_res.status_code == 200
    assert disable_res.json['applied'] is True
    assert disable_res.json['display'] is None
    assert display.off is True

    # Unavailable hardware still persists config and returns applied=False
    display.available = False
    unavail_res = client.post('/api/display/schedule', json={'enabled': True, 'start': '09:00', 'end': '21:00'})
    assert unavail_res.status_code == 200
    assert unavail_res.json['applied'] is False
    assert unavail_res.json['schedule']['start'] == '09:00'
    assert '暂不支持屏幕控制' in unavail_res.json['message']

    # Management page renders Chinese schedule controls
    html = client.get('/upload').text
    assert '启用屏幕显示时间' in html
    assert 'id="schedule-start"' in html
    assert 'id="schedule-end"' in html
    assert 'id="schedule-save"' in html

    # Gallery page includes local kiosk blackout overlay & wake sync via sync.js
    gallery = client.get('/').text
    assert 'id="blackout-screen"' in gallery
    assert '/static/sync.js' in gallery
    sync_js = client.get('/static/sync.js').text
    assert '/api/display' in sync_js
    assert 'window.__blackout' in sync_js
