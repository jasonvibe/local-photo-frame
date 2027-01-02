"""Regression tests verifying deploy/surface-deploy.ps1 stays aligned with the live Flask app."""
from __future__ import annotations

from pathlib import Path
import re

import app as frame_app
import calendar_service

DEPLOY_SCRIPT = Path(__file__).resolve().parent / 'deploy' / 'surface-deploy.ps1'


def test_deploy_script_avoids_stale_video_checks_and_readonly_ps_vars():
    script = DEPLOY_SCRIPT.read_text(encoding='utf-8')

    # Reverted video playback markers must never gate deployment health checks
    for stale in ('canplay', 'wakeVideos', '视频播放'):
        assert stale not in script, f'stale video marker found in deploy script: {stale}'

    # PowerShell variables are case-insensitive; assigning $home/$pid/$true/$false/$null fails on PS 5.1/7
    for readonly_var in ('home', 'pid', 'true', 'false', 'null'):
        assert not re.search(rf'(?i)\${readonly_var}\s*=', script), (
            f'deploy script assigns to read-only PowerShell automatic variable ${readonly_var}'
        )

    # No silent empty catch blocks
    assert not re.search(r'catch\s*\{\s*\}', script), 'deploy script contains empty catch block'

    # All user/runtime data paths must remain in $preserve
    for item in ('images', 'thumbnails', 'recycle', 'frame-data', 'settings.txt', 'display-backlight-state.json'):
        assert f"'{item}'" in script, f'missing preserved runtime path: {item}'


def test_deploy_script_self_check_endpoints_and_markers_match_live_app(tmp_path, monkeypatch):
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

    script = DEPLOY_SCRIPT.read_text(encoding='utf-8')

    # Extract every self-check endpoint invoked against http://127.0.0.1:$Port<path>
    checked_paths = re.findall(r'Invoke-WebRequest\s+"http://127\.0\.0\.1:\$Port(/[^"]*)"', script)
    assert set(checked_paths) >= {'/', '/upload', '/api/playlist', '/api/display', '/api/frame'}

    client = frame_app.app.test_client()
    responses: dict[str, str] = {}
    for path in checked_paths:
        resp = client.get(path)
        assert resp.status_code == 200, f'deploy self-check endpoint {path} returned {resp.status_code}'
        responses[path] = resp.text
        if path == '/api/playlist':
            assert isinstance(resp.json, list)

    # Verify every HTML -match marker asserted for $homePage and $uploadPage actually matches live HTML
    home_markers = re.findall(r"\$homePage\.Content\s+-match\s+'([^']+)'", script)
    upload_markers = re.findall(r"\$uploadPage\.Content\s+-match\s+'([^']+)'", script)
    assert home_markers, 'expected at least one gallery HTML self-check marker'
    assert upload_markers, 'expected at least one upload HTML self-check marker'

    for pattern in home_markers:
        assert re.search(pattern, responses['/']), f'gallery HTML missing self-check marker {pattern!r}'
    for pattern in upload_markers:
        assert re.search(pattern, responses['/upload']), f'upload HTML missing self-check marker {pattern!r}'
