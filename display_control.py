"""Network-preserving blackout for a Surface whose monitor-off enters S0 sleep.

The overlay and minimum backlight are intentional: this mode does not claim
that the physical LCD is powered off. No SC_MONITORPOWER command is issued.
"""
import ctypes
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from storage_utils import atomic_write_json, read_json_dict

logger = logging.getLogger(__name__)

BASE = Path(__file__).resolve().parent
DEFAULT_DISPLAY_SCHEDULE = {'enabled': False, 'start': '08:00', 'end': '22:00'}
_HHMM_RE = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')


def parse_hhmm(value: str) -> int:
    if not isinstance(value, str):
        raise ValueError('时间格式应为 HH:MM')
    match = _HHMM_RE.match(value.strip())
    if not match:
        raise ValueError('时间格式应为 HH:MM（00:00–23:59）')
    return int(match.group(1)) * 60 + int(match.group(2))


def validate_schedule(data) -> dict:
    if not isinstance(data, dict):
        raise ValueError('请提供有效的屏幕显示时间设置')
    enabled = data.get('enabled')
    if type(enabled) is not bool:
        raise ValueError('请指定是否启用屏幕显示时间')
    start_raw = data.get('start')
    end_raw = data.get('end')
    start_min = parse_hhmm(start_raw)
    end_min = parse_hhmm(end_raw)
    if start_min == end_min:
        raise ValueError('开始时间与结束时间不能相同')
    return {
        'enabled': enabled,
        'start': start_raw.strip(),
        'end': end_raw.strip(),
    }


def is_in_display_window(start: str, end: str, now: datetime) -> bool:
    start_min = parse_hhmm(start)
    end_min = parse_hhmm(end)
    now_min = now.hour * 60 + now.minute
    if start_min < end_min:
        return start_min <= now_min < end_min
    return now_min >= start_min or now_min < end_min


def next_schedule_transition(start: str, end: str, now: datetime) -> tuple[str, str]:
    if is_in_display_window(start, end, now):
        return end, 'off'
    return start, 'on'


class DisplayControl:
    def __init__(self):
        self._off = False
        self._error = None
        self._ready = threading.Event()
        self._done = threading.Event()
        self._command_lock = threading.Lock()
        self._hwnd = None
        self._command_error = None
        self._brightness = None
        self._on_local_wake = None
        if os.name == 'nt':
            threading.Thread(target=self._listen, name='display-blackout', daemon=True).start()
        else:
            self._error = '此设备不支持 Windows 屏幕控制'
            self._ready.set()

    def set_on_local_wake(self, callback):
        self._on_local_wake = callback

    def status(self):
        self._ready.wait(2)
        return {'available': bool(self._hwnd) and self._error is None,
                'off': self._off, 'state': 'off' if self._off else 'on',
                'mode': 'blackout', 'brightness': self._brightness,
                'message': self._error}

    def set_off(self, off):
        if not self.status()['available']:
            raise OSError(self._error or '屏幕控制尚未就绪')
        with self._command_lock:
            if self._off == off:
                return self.status()
            self._done.clear()
            self._command_error = None
            if not self._user.PostMessageW(self._hwnd, 0x8001, int(off), 0):
                raise ctypes.WinError(ctypes.get_last_error())
            if not self._done.wait(20):
                raise OSError('屏幕控制超时')
            if self._command_error:
                raise OSError(self._command_error)
            return self.status()

    def _backlight(self, off):
        executable = str(Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe')
        result = subprocess.run([executable, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File',
                                 str(BASE / 'display-backlight.ps1'), '-Action', 'off' if off else 'on'],
                                cwd=BASE, capture_output=True, timeout=16,
                                creationflags=0x08000000)
        if result.returncode:
            raise OSError('背光调整失败')
        try:
            self._brightness = json.loads(result.stdout.decode('utf-8-sig').strip())['brightness']
        except (ValueError, KeyError):
            self._brightness = None

    def _listen(self):
        try:
            self._listen_windows()
        except Exception:
            self._error = '屏幕控制初始化失败，请重启相册服务后重试'
            self._hwnd = None
            self._ready.set()

    def _listen_windows(self):
        from ctypes import wintypes as wt
        user = ctypes.WinDLL('user32', use_last_error=True)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        gdi = ctypes.WinDLL('gdi32', use_last_error=True)
        self._user = user
        result_type = ctypes.c_ssize_t
        proc_type = ctypes.WINFUNCTYPE(result_type, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        class WindowClass(ctypes.Structure):
            _fields_ = [('style', wt.UINT), ('proc', proc_type), ('class_extra', ctypes.c_int),
                        ('window_extra', ctypes.c_int), ('instance', wt.HINSTANCE),
                        ('icon', wt.HICON), ('cursor', wt.HANDLE), ('background', wt.HBRUSH),
                        ('menu_name', wt.LPCWSTR), ('class_name', wt.LPCWSTR)]
        user.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user.DefWindowProcW.restype = result_type
        user.RegisterClassW.argtypes = [ctypes.POINTER(WindowClass)]
        user.RegisterClassW.restype = wt.ATOM
        user.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
        user.CreateWindowExW.restype = wt.HWND
        user.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user.PostMessageW.restype = wt.BOOL
        user.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
        user.GetMessageW.restype = wt.BOOL
        user.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
        user.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
        user.DispatchMessageW.restype = result_type
        user.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, wt.UINT]
        user.SetWindowPos.restype = wt.BOOL
        user.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        user.SetForegroundWindow.argtypes = [wt.HWND]
        user.SetCursor.argtypes = [wt.HANDLE]
        user.SetCursor.restype = wt.HANDLE
        user.SetThreadDpiAwarenessContext.argtypes = [wt.HANDLE]
        user.SetThreadDpiAwarenessContext.restype = wt.HANDLE
        user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        kernel.GetModuleHandleW.argtypes = [wt.LPCWSTR]
        kernel.GetModuleHandleW.restype = wt.HMODULE
        kernel.CloseHandle.argtypes = [wt.HANDLE]
        gdi.GetStockObject.argtypes = [ctypes.c_int]
        gdi.GetStockObject.restype = wt.HANDLE

        class DetailedReason(ctypes.Structure):
            _fields_ = [('module', wt.HMODULE), ('id', wt.ULONG), ('count', wt.ULONG),
                        ('strings', ctypes.POINTER(wt.LPWSTR))]
        class Reason(ctypes.Union):
            _fields_ = [('simple', wt.LPWSTR), ('detailed', DetailedReason)]
        class ReasonContext(ctypes.Structure):
            _fields_ = [('version', wt.ULONG), ('flags', wt.DWORD), ('reason', Reason)]
        kernel.PowerCreateRequest.argtypes = [ctypes.POINTER(ReasonContext)]
        kernel.PowerCreateRequest.restype = wt.HANDLE
        kernel.PowerSetRequest.argtypes = [wt.HANDLE, ctypes.c_int]
        kernel.PowerSetRequest.restype = wt.BOOL
        kernel.PowerClearRequest.argtypes = [wt.HANDLE, ctypes.c_int]
        kernel.PowerClearRequest.restype = wt.BOOL
        context = ReasonContext()
        context.version, context.flags = 0, 1
        context.reason.simple = 'PhotoFrame network-preserving blackout'
        power_handle = kernel.PowerCreateRequest(ctypes.byref(context))
        if not power_handle or power_handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        active = set()

        def release():
            for request in list(active):
                kernel.PowerClearRequest(power_handle, request)
                active.remove(request)

        def apply(off):
            try:
                if off:
                    # DisplayRequired prevents S0 entry; the LCD remains powered,
                    # but the black overlay and backlight at minimum hide content.
                    for request in (0, 1, 3):
                        if request not in active:
                            if not kernel.PowerSetRequest(power_handle, request):
                                err = ctypes.get_last_error()
                                # Session 0 (S4U) does not support PowerRequestDisplayRequired (0).
                                if request == 0 and err == 50:
                                    continue
                                raise ctypes.WinError(err)
                            active.add(request)
                    if not user.SetWindowPos(self._hwnd, ctypes.c_void_p(-1),
                                             user.GetSystemMetrics(76), user.GetSystemMetrics(77),
                                             user.GetSystemMetrics(78), user.GetSystemMetrics(79), 0x40):
                        raise ctypes.WinError(ctypes.get_last_error())
                    user.SetForegroundWindow(self._hwnd)
                    self._backlight(True)
                    self._off = True
                else:
                    self._backlight(False)
                    user.ShowWindow(self._hwnd, 0)
                    self._off = False
                    release()
            except Exception:
                self._command_error = '屏幕调整失败，请稍后重试'
                if off:
                    user.ShowWindow(self._hwnd, 0)
                    self._off = False
                    release()
                    try:
                        self._backlight(False)
                    except Exception:
                        pass
            finally:
                self._done.set()

        @proc_type
        def window_proc(hwnd, message, wparam, lparam):
            if message == 0x8001:
                apply(bool(wparam))
                return 0
            if message in (0x201, 0x204, 0x100, 0x10, 0x246):  # click, key, close, or touch wakes
                if self._off:
                    apply(False)
                    if not self._off and self._on_local_wake:
                        try:
                            self._on_local_wake()
                        except Exception:
                            pass
                return 0
            if message == 0x20 and self._off:
                user.SetCursor(None)
                return 1
            return user.DefWindowProcW(hwnd, message, wparam, lparam)

        try:
            # Recover the previous brightness if the service was stopped in blackout.
            if (BASE / 'display-backlight-state.json').exists():
                self._backlight(False)
            instance = kernel.GetModuleHandleW(None)
            class_name = 'PhotoFrameBlackout_' + uuid.uuid4().hex
            window_class = WindowClass()
            window_class.proc, window_class.instance = window_proc, instance
            window_class.class_name, window_class.background = class_name, gdi.GetStockObject(4)
            if not user.RegisterClassW(ctypes.byref(window_class)):
                raise ctypes.WinError(ctypes.get_last_error())
            hwnd = user.CreateWindowExW(0x88, class_name, 'PhotoFrame blackout', 0x80000000,
                                        0, 0, 0, 0, None, None, instance, None)
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            self._hwnd = hwnd
            self._ready.set()
            message = wt.MSG()
            while user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                user.TranslateMessage(ctypes.byref(message))
                user.DispatchMessageW(ctypes.byref(message))
        finally:
            release()
            kernel.CloseHandle(power_handle)
            self._hwnd = None
            self._ready.set()


class DisplayScheduler:
    """Automatic screen-on/off schedule with single-window manual override."""

    def __init__(self, display_getter, data_dir_getter, now_getter=datetime.now, poll_interval=15.0):
        self._display_getter = display_getter
        self._data_dir_getter = data_dir_getter
        self._now_getter = now_getter
        self._poll_interval = float(poll_interval)
        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop_event = threading.Event()
        self._thread = None
        self._override_window = None
        self._override_mode = None
        self._last_window = None
        self._last_enforced_off = None
        self._action_seq = 0

    def _schedule_path(self) -> Path:
        return Path(self._data_dir_getter()) / 'display-schedule.json'

    def _read_config_unlocked(self) -> dict:
        path = self._schedule_path()
        raw = read_json_dict(path, default=None, logger=logger)
        if raw is None:
            return dict(DEFAULT_DISPLAY_SCHEDULE)
        try:
            return validate_schedule(raw)
        except (ValueError, TypeError) as exc:
            logger.warning('Invalid display schedule in %s, using defaults: %s', path, exc)
            return dict(DEFAULT_DISPLAY_SCHEDULE)

    def _write_config_unlocked(self, cfg: dict):
        atomic_write_json(self._schedule_path(), cfg, indent=2)

    def _clear_override_unlocked(self):
        self._override_window = None
        self._override_mode = None

    def _status_unlocked(self, cfg: dict, now: datetime) -> dict:
        in_window = is_in_display_window(cfg['start'], cfg['end'], now)
        next_change, next_action = next_schedule_transition(cfg['start'], cfg['end'], now)
        cross_midnight = parse_hhmm(cfg['start']) > parse_hhmm(cfg['end'])
        override = (
            self._override_mode
            if cfg['enabled'] and self._override_window == in_window
            else None
        )
        return {
            'enabled': cfg['enabled'],
            'start': cfg['start'],
            'end': cfg['end'],
            'in_window': in_window,
            'override': override,
            'next_change': next_change,
            'next_action': next_action,
            'cross_midnight': cross_midnight,
        }

    def status(self) -> dict:
        with self._lock:
            cfg = self._read_config_unlocked()
            now = self._now_getter()
            return self._status_unlocked(cfg, now)

    def record_manual_state(self, off: bool) -> dict:
        off_bool = bool(off)
        with self._lock:
            cfg = self._read_config_unlocked()
            now = self._now_getter()
            in_window = is_in_display_window(cfg['start'], cfg['end'], now)
            desired_off = not in_window
            self._action_seq += 1
            self._last_enforced_off = off_bool
            self._last_window = in_window
            if cfg['enabled'] and off_bool != desired_off:
                self._override_window = in_window
                self._override_mode = 'manual_off' if off_bool else 'manual_on'
            else:
                self._clear_override_unlocked()
            return self._status_unlocked(cfg, now)

    def update_schedule(self, data) -> tuple[dict, dict | None, bool]:
        cfg = validate_schedule(data)
        with self._lock:
            self._write_config_unlocked(cfg)
            self._clear_override_unlocked()
            self._last_window = None
            self._last_enforced_off = None
            self._action_seq += 1
            now = self._now_getter()
            sched_status = self._status_unlocked(cfg, now)
        self._wakeup.set()
        if not cfg['enabled']:
            return sched_status, None, True
        display_status = self.tick(force=True)
        desired_off = not sched_status['in_window']
        applied = bool(
            display_status
            and display_status.get('available')
            and bool(display_status.get('off')) == desired_off
        )
        return self.status(), display_status, applied

    def tick(self, force: bool = False) -> dict | None:
        display = self._display_getter()
        if display is None:
            return None
        try:
            current_status = display.status()
        except Exception:
            return None
        if not current_status or not current_status.get('available'):
            return current_status

        with self._lock:
            cfg = self._read_config_unlocked()
            now = self._now_getter()
            in_window = is_in_display_window(cfg['start'], cfg['end'], now)
            desired_off = not in_window
            current_off = bool(current_status.get('off'))

            if not cfg['enabled']:
                self._clear_override_unlocked()
                self._last_window = in_window
                self._last_enforced_off = current_off
                return current_status

            if force:
                self._clear_override_unlocked()
            elif self._override_window is not None and self._override_window != in_window:
                self._clear_override_unlocked()
            elif (
                self._override_window is None
                and self._last_window == in_window
                and self._last_enforced_off is not None
                and current_off != self._last_enforced_off
                and current_off != desired_off
            ):
                self._override_window = in_window
                self._override_mode = 'manual_off' if current_off else 'manual_on'

            self._last_window = in_window

            if self._override_window == in_window or current_off == desired_off:
                self._last_enforced_off = current_off
                return current_status

            seq = self._action_seq

        try:
            new_status = display.set_off(desired_off)
        except OSError:
            return current_status

        with self._lock:
            if self._action_seq == seq:
                self._last_enforced_off = bool((new_status or {}).get('off', desired_off))
        return new_status

    def _run_loop(self):
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:
                logger.warning('Display scheduler tick failed: %s', exc)
            self._wakeup.wait(self._poll_interval)
            self._wakeup.clear()

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wakeup.clear()
            self._thread = threading.Thread(target=self._run_loop, name='display-schedule', daemon=True)
            self._thread.start()

    def stop(self, timeout=2.0):
        self._stop_event.set()
        self._wakeup.set()
        with self._lock:
            thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=timeout)
