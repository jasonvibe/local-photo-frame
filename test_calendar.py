from datetime import date
from unittest.mock import patch

import pytest

import app
import calendar_service as service


@pytest.fixture
def client(tmp_path,monkeypatch):
    monkeypatch.setattr(service,'DATA',tmp_path)
    monkeypatch.setattr(service,'attempts',{})
    return app.app.test_client()


def test_settings_sync_and_migration(client):
    response = client.get('/api/frame').json
    config = response['config']
    assert config['city']=='中山南头' and config['theme']=='V'
    assert config['board'] is True and config['caption'] is True and config['motion'] is True and config['qr_mode']=='subtle'
    assert client.post('/api/frame',json={**config,'theme':'invalid'}).status_code==400
    assert client.post('/api/frame',json={**config,'qr_mode':'invalid'}).status_code==400
    # Legacy client omitting optional keys still succeeds and preserves defaults
    legacy_payload = {k: v for k, v in config.items() if k not in ('board', 'caption', 'motion', 'qr_mode')}
    new = client.post('/api/frame',json={**legacy_payload,'mode':'calendar','theme':'A'}).json
    assert new['config']['version']==1 and new['config']['board'] is True
    assert client.post('/api/frame',json=config).status_code==409
    assert client.post('/api/frame/seen',json={'version':1},environ_overrides={'REMOTE_ADDR':'192.168.1.2'}).status_code==403
    client.post('/api/frame/seen',json={'version':1})
    check=client.get('/api/frame').json
    assert check['config']==new['config'] and check['screen']['version']==1


def test_days_and_recurrence(client):
    assert service.calendar_for(date(2026,12,11))['lunar']=='冬月初三'
    assert service.calendar_for(date(2026,12,11))['festival'][0]==['冬至',11]
    leap=dict(yearly=True,day='2000-02-29',lunar=False)
    assert service.next_day(leap,date(2026,12,14))==date(2027,2,28)
    lunar=dict(yearly=True,day='2025-01-29',lunar=True)
    assert service.next_day(lunar,date(2026,1,1))==date(2026,2,17)
    config=client.get('/api/frame').json['config']
    config['entries']=[dict(type='event',day='2010-01-01',title='已过期'),
                       dict(type='birthday',day=date.today().isoformat(),title='今天生日')]
    assert client.post('/api/frame',json=config).status_code==200
    info=client.get('/api/day').json
    assert info['event']==[] and info['birthday']==[['今天生日',0]]


def test_weather_fallback(client):
    with patch.object(service,'urlopen',side_effect=TimeoutError):
        assert client.get('/api/weather').json=={}
        service.save('weather-22.722-113.293.json',{'at':1,'city':'中山南头'})
        assert client.get('/api/weather').json['at']==1


def test_qr_for_separate_management(client,monkeypatch):
    monkeypatch.setitem(app.app.config,'FRAME_BIND',('127.0.0.1',4444))
    monkeypatch.setitem(app.app.config,'LAN_PORT',4567)
    with patch.object(app.socket,'socket') as sock:
        sock.return_value.__enter__.return_value.getsockname.return_value=('192.168.1.6',9876)
        with app.app.test_request_context('/'):
            assert app.management_url()=='http://192.168.1.6:4567/upload'


@pytest.mark.parametrize("theme", list("ABCDEFGIJKLMVWX"))
def test_mobile_theme_roundtrip(client, theme):
    assert f'value="{theme}"' in client.get('/upload').text
    config = client.get('/api/frame').json['config']
    assert client.post('/api/frame', json={**config, 'theme':theme}).status_code == 200
    assert client.get('/api/frame').json['config'] == {**config, 'theme':theme, 'version':1}
