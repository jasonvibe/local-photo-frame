"""Flask Blueprint for display control, schedule, management QR, settings, and gallery page."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Callable

from flask import Blueprint, jsonify, render_template, request


@dataclass(frozen=True)
class DisplayRuntime:
    """Dynamic runtime accessors bound by app.py so monkeypatches remain live."""

    get_display_control: Callable[[], object]
    get_display_scheduler: Callable[[], object]
    get_library: Callable[[], object]
    get_board_store: Callable[[], object]
    get_frame_prefs: Callable[[], dict]
    read_settings: Callable[[], dict[str, int]]
    management_url: Callable[[], str | None]
    qr_image: Callable[[str], str]
    get_asset_version: Callable[[], str] = lambda: '1'


def create_display_blueprint(runtime: DisplayRuntime) -> Blueprint:
    """Create the display/settings/QR Blueprint."""
    bp = Blueprint('display', __name__)

    @bp.route('/api/display', methods=['GET', 'POST'])
    def display_power():
        display_control = runtime.get_display_control()
        display_scheduler = runtime.get_display_scheduler()
        if request.method == 'GET':
            status = dict(display_control.status())
            status['schedule'] = display_scheduler.status()
            response = jsonify(status)
            response.headers['Cache-Control'] = 'no-store'
            return response
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or type(data.get('off')) is not bool:
            return jsonify(message='请指定息屏开关状态'), 400
        try:
            status = dict(display_control.set_off(data['off']))
        except OSError:
            return jsonify(message='屏幕控制失败，请稍后重试或触碰 相框设备 唤醒屏幕'), 503
        status['confirmed'] = status['off'] is data['off']
        if status['confirmed']:
            schedule = display_scheduler.record_manual_state(data['off'])
        else:
            schedule = display_scheduler.status()
        status['schedule'] = schedule
        if not status['confirmed']:
            status['message'] = '指令已发送，等待系统确认屏幕状态'
        elif schedule.get('override') == 'manual_on':
            status['message'] = '已手动亮屏，本次息屏时段内保持显示'
        elif schedule.get('override') == 'manual_off':
            status['message'] = '已手动进入兼容息屏，本次亮屏时段内保持息屏'
        else:
            status['message'] = (
                '已进入兼容息屏（黑屏、最低背光，保持联网）' if data['off'] else '已恢复照片和自动亮度'
            )
        response = jsonify(status)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @bp.route('/api/display/schedule', methods=['GET', 'POST'])
    def display_schedule_api():
        display_scheduler = runtime.get_display_scheduler()
        if request.method == 'GET':
            response = jsonify(display_scheduler.status())
            response.headers['Cache-Control'] = 'no-store'
            return response
        data = request.get_json(silent=True)
        try:
            schedule, disp_status, applied = display_scheduler.update_schedule(data)
        except ValueError as err:
            return jsonify(message=str(err)), 400
        if not schedule['enabled']:
            message = '已关闭定时显示，屏幕状态保持不变'
        else:
            end_label = f"次日 {schedule['end']}" if schedule['cross_midnight'] else schedule['end']
            window_text = f"{schedule['start']}–{end_label}"
            if not disp_status or not disp_status.get('available'):
                message = f'已保存显示时间（{window_text}），当前设备暂不支持屏幕控制'
            elif applied:
                action_text = '已保持亮屏显示' if schedule['in_window'] else '已进入兼容息屏'
                message = f'已保存显示时间（{window_text}），当前{action_text}'
            else:
                message = f'已保存显示时间（{window_text}），将在后台重试应用'
        response = jsonify(schedule=schedule, display=disp_status, applied=applied, message=message)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @bp.get('/api/display-state')
    def display_state():
        settings = runtime.read_settings()
        lib_info = runtime.get_library().display_state_info()
        frame_cfg = runtime.get_frame_prefs()
        board_info = runtime.get_board_store().summary()
        disp_status = runtime.get_display_control().status()
        qr_url = runtime.management_url() if settings.get('qrEnabled') == 1 else None
        qr_hash = hashlib.sha256(qr_url.encode('utf-8')).hexdigest()[:12] if qr_url else None
        payload = {
            'library': lib_info,
            'frame': {'version': int(frame_cfg.get('version', 0))},
            'messages': board_info,
            'settings': {
                'nextImage': int(settings.get('nextImage', 15)),
                'qrEnabled': int(settings.get('qrEnabled', 1)),
            },
            'display': {
                'off': bool(disp_status.get('off', False)),
                'available': bool(disp_status.get('available', False)),
            },
            'qr_hash': qr_hash,
        }
        response = jsonify(payload)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @bp.get('/api/management-qr')
    def management_qr():
        url = runtime.management_url() if runtime.read_settings()['qrEnabled'] == 1 else None
        response = jsonify(image=runtime.qr_image(url) if url else None)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @bp.route('/settings')
    def get_settings():
        response = jsonify(runtime.read_settings())
        response.headers['Cache-Control'] = 'no-store'
        return response

    @bp.route('/')
    def index():
        return render_template(
            'gallery.html',
            images=[],
            settings=runtime.read_settings(),
            asset_version=runtime.get_asset_version(),
        )

    return bp
