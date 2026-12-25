# -*- coding: utf-8 -*-
"""系统面板 — 硬件状态 / 快动作 / 电源 / 进程窗口应用管理 (Windows / Linux)"""

import csv
import ctypes
import getpass
import io
import os
import re
import shlex
import shutil
import socket
import sys
import subprocess
import threading
import time

from flask import Blueprint, jsonify, render_template, request

import Logcat

Log = Logcat.Logcat()
from utils import resourcePath

pluginID = 'monitor'
monitor_bp = Blueprint(
    f'{pluginID}_bp',
    __name__,
    template_folder='templates',
    static_folder='static',
    static_url_path=f'/{pluginID}/static',
)

IS_WIN = sys.platform == 'win32'

if IS_WIN:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
else:
    user32 = None
    kernel32 = None

KILL_BLACKLIST = {
    'system', 'idle', 'registry', 'memory compression', 'memcompression',
    'smss.exe', 'csrss.exe', 'wininit.exe', 'winlogon.exe',
    'services.exe', 'lsass.exe', 'fontdrvhost.exe',
}
# Linux 关键系统进程黑名单 (不沿用 Windows exe 黑名单)
LINUX_KILL_BLACKLIST = {
    'systemd', 'init', 'kthreadd', 'ksoftirqd', 'kworker', 'kcompactd',
    'kswapd', 'rcu_gp', 'rcu_par_gp', 'migration', 'watchdogd',
}

_cpuLock = threading.Lock()
_lastCpuSample = None


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [('cbSize', ctypes.c_uint), ('dwTime', ctypes.c_uint)]


# ---------------------------------------------------------------------------
# 硬件状态采样 (Windows 原逻辑保留; Linux 用 psutil + CLI)
# ---------------------------------------------------------------------------

def _cpuPercent():
    global _lastCpuSample
    if not IS_WIN:
        import psutil
        with _cpuLock:
            # psutil.cpu_percent(interval=None) 首次调用返回 0, 首次用短采样
            if _lastCpuSample is None:
                value = psutil.cpu_percent(interval=0.1)
            else:
                value = psutil.cpu_percent(interval=None)
            _lastCpuSample = time.time()
        return round(max(0.0, min(100.0, float(value))), 1)
    with _cpuLock:
        idle = ctypes.c_ulonglong()
        kernel = ctypes.c_ulonglong()
        user = ctypes.c_ulonglong()
        kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
        sample = (idle.value, kernel.value, user.value, time.time())
        if _lastCpuSample is None:
            time.sleep(0.25)
            idle2 = ctypes.c_ulonglong()
            kernel2 = ctypes.c_ulonglong()
            user2 = ctypes.c_ulonglong()
            kernel32.GetSystemTimes(ctypes.byref(idle2), ctypes.byref(kernel2), ctypes.byref(user2))
            sample2 = (idle2.value, kernel2.value, user2.value, time.time())
        else:
            sample2 = sample
            sample = _lastCpuSample
        _lastCpuSample = sample2
        dTotal = (sample2[1] - sample[1]) + (sample2[2] - sample[2])
        dIdle = sample2[0] - sample[0]
        if dTotal <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (1.0 - dIdle / dTotal) * 100.0)), 1)


def _memoryInfo():
    if not IS_WIN:
        import psutil
        vm = psutil.virtual_memory()
        return {'percent': int(vm.percent), 'total': vm.total, 'free': vm.available}
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
            ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
            ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
            ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
            ('ullAvailExtendedVirtual', ctypes.c_ulonglong),
        ]
    stat = MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
    return {
        'percent': stat.dwMemoryLoad,
        'total': stat.ullTotalPhys,
        'free': stat.ullAvailPhys,
    }


def _disks():
    if not IS_WIN:
        import psutil
        drives = []
        seen = set()
        try:
            for part in psutil.disk_partitions(all=False):
                mount = part.mountpoint
                if mount in seen or not mount:
                    continue
                if mount.startswith('/snap/') or part.fstype in ('squashfs', 'overlay'):
                    continue
                try:
                    usage = psutil.disk_usage(mount)
                except (OSError, PermissionError):
                    continue
                if usage.total <= 0:
                    continue
                seen.add(mount)
                drives.append({'drive': mount, 'free': usage.free, 'total': usage.total})
        except Exception as exc:
            Log.w('monitor', f'disk_partitions failed: {exc}')
        if '/' not in seen:
            try:
                usage = psutil.disk_usage('/')
                drives.insert(0, {'drive': '/', 'free': usage.free, 'total': usage.total})
            except OSError:
                pass
        return drives
    buf = ctypes.create_unicode_buffer(512)
    copied = kernel32.GetLogicalDriveStringsW(511, buf)
    drives = []
    for drive in ctypes.wstring_at(buf, copied).split('\x00'):
        if not drive:
            continue
        free = ctypes.c_ulonglong()
        total = ctypes.c_ulonglong()
        ok = kernel32.GetDiskFreeSpaceExW(
            ctypes.c_wchar_p(drive), ctypes.byref(free), ctypes.byref(total), None)
        if ok and total.value > 0:
            drives.append({'drive': drive, 'free': free.value, 'total': total.value})
    return drives


def _uptimeSeconds():
    if not IS_WIN:
        import psutil
        return max(0, int(time.time() - psutil.boot_time()))
    return int(kernel32.GetTickCount64() / 1000)


def _idleSeconds():
    if not IS_WIN:
        if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
            return None
        if shutil.which('xprintidle'):
            try:
                proc = subprocess.run(['xprintidle'], capture_output=True, timeout=3)
                if proc.returncode == 0:
                    return int(int(proc.stdout.decode().strip()) / 1000)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        return None
    try:
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if user32.GetLastInputInfo(ctypes.byref(info)):
            return int((kernel32.GetTickCount() - info.dwTime) / 1000)
    except Exception:
        pass
    return None


def _hostString():
    if IS_WIN:
        return f"{os.environ.get('COMPUTERNAME', '')}\\{os.environ.get('USERNAME', '')}"
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get('USER', '')
    return f'{user}@{socket.gethostname()}'


def formatBytes(num):
    value = float(num)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if value < 1024 or unit == 'TB':
            return f'{value:.1f} {unit}' if unit != 'B' else f'{int(value)} B'
        value /= 1024
    return f'{value:.1f} TB'


@monitor_bp.route(f'/{pluginID}')
def monitorPage():
    return render_template('monitor.html', pluginID=pluginID)


@monitor_bp.route(f'/{pluginID}/api/stats')
def apiStats():
    try:
        import utils as utilsModule
        version = getattr(utilsModule, 'VERSION', '')
    except Exception:
        version = ''
    return jsonify({
        'host': _hostString(),
        'uptimeSeconds': _uptimeSeconds(),
        'cpuPercent': _cpuPercent(),
        'memory': _memoryInfo(),
        'disks': _disks(),
        'idleSeconds': _idleSeconds(),
        'version': version,
    })


@monitor_bp.route(f'/{pluginID}/api/overview')
def apiOverview():
    pills = [{'name': '屏幕', 'state': '正常', 'detail': ''}]
    sessionCount = None
    try:
        from functions.term import term_bp
        with term_bp.sessionMapLock:
            sessionCount = sum(1 for s in term_bp.sessionMap.values() if s.alive)
    except Exception as exc:
        Log.w('monitor', f'term session probe failed: {exc}')
    if sessionCount is None:
        pills.append({'name': '终端', 'state': '未知', 'detail': ''})
    else:
        pills.append({'name': '终端', 'state': '正常', 'detail': str(sessionCount)})
    try:
        import utils as utilsModule
        version = getattr(utilsModule, 'VERSION', '')
    except Exception:
        version = ''
    return jsonify({'pills': pills, 'version': version})


# ---------------------------------------------------------------------------
# 快动作 / 电源
# ---------------------------------------------------------------------------

def _keyTap(vk):
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, 2, 0)


if IS_WIN:
    ACTIONS = {
        'volume_up': lambda: _keyTap(0xAF),
        'volume_down': lambda: _keyTap(0xAE),
        'volume_mute': lambda: _keyTap(0xAD),
        'media_play': lambda: _keyTap(0xB3),
        'lock': lambda: user32.LockWorkStation(),
        'monitor_off': lambda: user32.SendMessageTimeoutW(
            0xFFFF, 0x0112, 0xF170, 2, 0x0002, 1000, None),
    }
else:
    ACTIONS = {}


def _runCli(commandSets):
    """依次尝试候选命令, 返回 (ok, 失败原因)"""
    errors = []
    for argv in commandSets:
        if not shutil.which(argv[0]):
            errors.append(f'{argv[0]} 不存在')
            continue
        try:
            proc = subprocess.run(argv, capture_output=True, timeout=8)
            if proc.returncode == 0:
                return True, ''
            detail = (proc.stderr or proc.stdout).decode('utf-8', 'replace').strip()
            errors.append(f"{' '.join(argv)}: {detail[:200] or '返回 ' + str(proc.returncode)}")
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{' '.join(argv)}: {exc}")
    return False, '; '.join(errors) or '无可用的系统命令'


def _linuxAction(action):
    volume = {
        'volume_up': [
            ['pactl', 'set-sink-volume', '@DEFAULT_SINK@', '+5%'],
            ['wpctl', 'set-volume', '@DEFAULT_AUDIO_SINK@', '5%+'],
            ['amixer', 'set', 'Master', '5%+'],
        ],
        'volume_down': [
            ['pactl', 'set-sink-volume', '@DEFAULT_SINK@', '-5%'],
            ['wpctl', 'set-volume', '@DEFAULT_AUDIO_SINK@', '5%-'],
            ['amixer', 'set', 'Master', '5%-'],
        ],
        'volume_mute': [
            ['pactl', 'set-sink-mute', '@DEFAULT_SINK@', 'toggle'],
            ['wpctl', 'set-mute', '@DEFAULT_AUDIO_SINK@', 'toggle'],
            ['amixer', 'set', 'Master', 'toggle'],
        ],
    }
    if action in volume:
        ok, reason = _runCli(volume[action])
        return (True, '') if ok else (False, f'{action} 失败: {reason}')
    simple = {
        'media_play': [['playerctl', 'play-pause']],
        'lock': [['loginctl', 'lock-session']],
        'monitor_off': [['xset', 'dpms', 'force', 'off']],
        'sleep': [['systemctl', 'suspend']],
        'restart': [['systemctl', 'reboot']],
        'shutdown': [['systemctl', 'poweroff']],
    }
    if action in simple:
        ok, reason = _runCli(simple[action])
        return (True, '') if ok else (False, f'{action} 失败: {reason}')
    return False, f'未知操作: {action}'


@monitor_bp.route(f'/{pluginID}/api/action', methods=['POST'])
def apiAction():
    body = request.get_json(silent=True) or {}
    action = str(body.get('type', '')).strip()
    if not IS_WIN:
        ok, message = _linuxAction(action)
        if ok:
            hint = ('5 秒后重启，远程连接将中断' if action == 'restart'
                    else '5 秒后关机，远程连接将中断' if action == 'shutdown'
                    else f'已执行 .{action}')
            return jsonify({'ok': True, 'message': hint})
        return jsonify({'ok': False, 'message': message}), (400 if message.startswith('未知操作') else 200)
    if action in ACTIONS:
        try:
            ACTIONS[action]()
            return jsonify({'ok': True, 'message': f'已执行 .{action}'})
        except Exception as exc:
            return jsonify({'ok': False, 'message': f'{action} 失败: {exc}'}), 500
    if action == 'sleep':
        subprocess.Popen(['rundll32.exe', 'powrprof.dll,SetSuspendState', '0,1,0'])
        return jsonify({'ok': True, 'message': '已执行 .sleep'})
    if action in ('restart', 'shutdown'):
        flag = '/r' if action == 'restart' else '/s'
        subprocess.Popen(['shutdown', flag, '/t', '5'])
        hint = '5 秒后重启，远程连接将中断' if action == 'restart' else '5 秒后关机，远程连接将中断'
        return jsonify({'ok': True, 'message': hint})
    return jsonify({'ok': False, 'message': f'未知操作: {action}'}), 400


# ---------------------------------------------------------------------------
# 进程管理
# ---------------------------------------------------------------------------

def _processRows():
    if not IS_WIN:
        import psutil
        rows = []
        for proc in psutil.process_iter(['pid', 'name', 'memory_info']):
            try:
                info = proc.info
                mem = info['memory_info'].rss if info['memory_info'] else 0
                rows.append({'name': info['name'] or '', 'pid': int(info['pid']), 'mem': mem})
            except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError):
                continue
        return rows
    proc = subprocess.run(
        ['tasklist', '/fo', 'csv', '/nh'],
        capture_output=True, timeout=30)
    text = proc.stdout.decode('gbk', 'replace')
    rows = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 5:
            continue
        name = row[0].strip()
        try:
            pid = int(row[1])
            memK = int(row[4].replace(',', '').replace(' K', '').replace('K', '').strip() or 0)
        except ValueError:
            continue
        rows.append({'name': name, 'pid': pid, 'mem': memK * 1024})
    return rows


@monitor_bp.route(f'/{pluginID}/api/processes')
def apiProcesses():
    query = (request.args.get('q') or '').strip().lower()
    groups = {}
    for row in _processRows():
        item = groups.setdefault(row['name'], {'name': row['name'], 'count': 0, 'mem': 0, 'pids': []})
        item['count'] += 1
        item['mem'] += row['mem']
        item['pids'].append({'pid': row['pid'], 'mem': row['mem']})
    items = [groups[k] for k in groups if not query or query in k.lower()]
    items.sort(key=lambda x: x['mem'], reverse=True)
    total = sum(i['mem'] for i in items)
    return jsonify({'items': items[:200], 'total': len(items), 'totalMem': total})


def _isProtectedLinuxName(name):
    low = name.lower()
    return low in LINUX_KILL_BLACKLIST or any(low.startswith(p) for p in ('kthreadd', 'kworker', 'ksoftirqd', 'kswapd', 'rcu_'))


def _terminatePid(pid, force=False):
    import psutil
    proc = psutil.Process(pid)
    name = proc.name()
    if _isProtectedLinuxName(name) or pid in (os.getpid(), os.getppid()):
        return False, f'{name} (PID {pid}) 是系统关键进程，已拒绝'
    if force:
        proc.kill()
    else:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except psutil.TimeoutExpired:
            proc.kill()
    return True, f'已结束 PID {pid}'


def _linuxKill(pid, name):
    import psutil
    if pid is not None:
        try:
            ok, message = _terminatePid(pid)
            return jsonify({'ok': ok, 'message': message}), (403 if not ok else 200)
        except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
            return jsonify({'ok': False, 'message': str(exc)})
    if not name:
        return jsonify({'ok': False, 'message': '缺少 pid 或 name'}), 400
    if _isProtectedLinuxName(name):
        return jsonify({'ok': False, 'message': f'{name} 是系统关键进程，已拒绝'}), 403
    killed, failed = [], []
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            if proc.info['name'] == name:
                ok, _ = _terminatePid(proc.info['pid'])
                (killed if ok else failed).append(proc.info['pid'])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    ok = bool(killed) and not failed
    message = f'已结束 {name} ({len(killed)} 个进程)' if killed else (f'结束失败: {failed}' if failed else f'未找到进程 {name}')
    return jsonify({'ok': ok, 'message': message})


@monitor_bp.route(f'/{pluginID}/api/kill', methods=['POST'])
def apiKill():
    body = request.get_json(silent=True) or {}
    pid = body.get('pid')
    name = str(body.get('name') or '').strip()
    if not IS_WIN:
        if pid is not None:
            try:
                pid = int(pid)
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'message': 'pid 无效'}), 400
            if pid <= 1:
                return jsonify({'ok': False, 'message': '拒绝结束系统进程'}), 400
        return _linuxKill(pid, name)
    if pid is not None:
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'message': 'pid 无效'}), 400
        if pid <= 4:
            return jsonify({'ok': False, 'message': '拒绝结束系统进程'}), 400
        proc = subprocess.run(['taskkill', '/PID', str(pid), '/F'], capture_output=True)
        ok = proc.returncode == 0
        detail = proc.stdout.decode('gbk', 'replace').strip() or proc.stderr.decode('gbk', 'replace').strip()
        return jsonify({'ok': ok, 'message': (f'已结束 PID {pid}' if ok else detail or '结束失败')})
    if not name:
        return jsonify({'ok': False, 'message': '缺少 pid 或 name'}), 400
    if name.lower() in KILL_BLACKLIST:
        return jsonify({'ok': False, 'message': f'{name} 是系统关键进程，已拒绝'}), 403
    proc = subprocess.run(['taskkill', '/IM', name, '/F'], capture_output=True)
    ok = proc.returncode == 0
    detail = proc.stdout.decode('gbk', 'replace').strip() or proc.stderr.decode('gbk', 'replace').strip()
    return jsonify({'ok': ok, 'message': (f'已结束 {name}' if ok else detail or '结束失败')})


# ---------------------------------------------------------------------------
# 窗口管理
# ---------------------------------------------------------------------------

def _exeNameOf(pid):
    if not IS_WIN:
        try:
            import psutil
            return os.path.basename(psutil.Process(pid).exe())
        except Exception:
            try:
                return os.path.basename(os.readlink(f'/proc/{pid}/exe'))
            except OSError:
                return ''
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ''
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = ctypes.c_ulong(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ''
    finally:
        kernel32.CloseHandle(handle)


def _linuxWindows():
    if not shutil.which('wmctrl'):
        return []
    try:
        proc = subprocess.run(['wmctrl', '-lp'], capture_output=True, timeout=8)
        if proc.returncode != 0:
            return []
    except (OSError, subprocess.SubprocessError):
        return []
    result = []
    for line in proc.stdout.decode('utf-8', 'replace').splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        windowId, _desktop, pidText, title = parts
        try:
            pid = int(pidText)
        except ValueError:
            pid = 0
        result.append({
            'hwnd': windowId,
            'title': title.strip(),
            'pid': pid,
            'exe': _exeNameOf(pid) if pid > 0 else '',
        })
    return result[:300]


@monitor_bp.route(f'/{pluginID}/api/windows')
def apiWindows():
    if not IS_WIN:
        return jsonify({'items': _linuxWindows()})
    result = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                pid = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                result.append({
                    'hwnd': int(hwnd) if hwnd else 0,
                    'title': buf.value,
                    'pid': pid.value,
                    'exe': _exeNameOf(pid.value),
                })
        return True

    user32.EnumWindows(callback, None)
    return jsonify({'items': result[:300]})


@monitor_bp.route(f'/{pluginID}/api/window', methods=['POST'])
def apiWindow():
    body = request.get_json(silent=True) or {}
    try:
        hwnd = int(body.get('hwnd'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'message': 'hwnd 无效'}), 400
    op = str(body.get('op') or '')
    if not IS_WIN:
        if op == 'close':
            argv = ['wmctrl', '-ic', str(hwnd)]
        elif op == 'min':
            argv = ['wmctrl', '-ir', str(hwnd), '-b', 'add,hidden']
        elif op == 'max':
            argv = ['wmctrl', '-ir', str(hwnd), '-b', 'add,maximized_vert,maximized_horz']
        elif op == 'focus':
            argv = ['wmctrl', '-ia', str(hwnd)]
        else:
            return jsonify({'ok': False, 'message': f'未知操作: {op}'}), 400
        if not shutil.which('wmctrl'):
            return jsonify({'ok': False, 'message': '窗口管理需要 X11 与 wmctrl'})
        try:
            proc = subprocess.run(argv, capture_output=True, timeout=8)
            if proc.returncode == 0:
                return jsonify({'ok': True, 'message': f'已执行 .window_{op}'})
            detail = proc.stderr.decode('utf-8', 'replace').strip() or 'wmctrl 执行失败'
            return jsonify({'ok': False, 'message': detail})
        except (OSError, subprocess.SubprocessError) as exc:
            return jsonify({'ok': False, 'message': str(exc)})
    SW_MINIMIZE, SW_MAXIMIZE = 6, 3
    try:
        if op == 'close':
            user32.PostMessageW(hwnd, 0x0010, 0, 0)
        elif op == 'min':
            user32.ShowWindowAsync(hwnd, SW_MINIMIZE)
        elif op == 'max':
            user32.ShowWindowAsync(hwnd, SW_MAXIMIZE)
        elif op == 'focus':
            user32.SetForegroundWindow(hwnd)
        else:
            return jsonify({'ok': False, 'message': f'未知操作: {op}'}), 400
        return jsonify({'ok': True, 'message': f'已执行 .window_{op}'})
    except Exception as exc:
        return jsonify({'ok': False, 'message': str(exc)}), 500


# ---------------------------------------------------------------------------
# 应用列表 / 启动
# ---------------------------------------------------------------------------

def _startMenuDirs():
    dirs = []
    programData = os.environ.get('PROGRAMDATA', r'C:\ProgramData')
    appData = os.environ.get('APPDATA', '')
    dirs.append(os.path.join(programData, r'Microsoft\Windows\Start Menu\Programs'))
    if appData:
        dirs.append(os.path.join(appData, r'Microsoft\Windows\Start Menu\Programs'))
    return [d for d in dirs if os.path.isdir(d)]


def _desktopDirs():
    home = os.path.expanduser('~')
    dirs = [
        '/usr/share/applications',
        '/usr/local/share/applications',
        os.path.join(home, '.local/share/applications'),
    ]
    return [d for d in dirs if os.path.isdir(d)]


def _parseDesktopFile(path):
    """解析 .desktop 的 [Desktop Entry] 中 Name/Exec/NoDisplay/Hidden"""
    name, execLine = '', ''
    hidden = False
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            inEntry = False
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if line.startswith('['):
                    inEntry = (line == '[Desktop Entry]')
                    continue
                if not inEntry or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                key = key.strip()
                if key == 'Name':
                    name = value.strip()
                elif key == 'Exec':
                    execLine = value.strip()
                elif key in ('NoDisplay', 'Hidden'):
                    hidden = value.strip().lower() == 'true'
    except OSError:
        return None
    if hidden or not name or not execLine:
        return None
    return {'name': name, 'path': path, 'exec': execLine}


@monitor_bp.route(f'/{pluginID}/api/apps')
def apiApps():
    if not IS_WIN:
        items = {}
        for base in _desktopDirs():
            for file in sorted(os.listdir(base)):
                if not file.endswith('.desktop'):
                    continue
                entry = _parseDesktopFile(os.path.join(base, file))
                if entry and entry['name'] not in items:
                    items[entry['name']] = {'name': entry['name'], 'path': entry['path']}
        ordered = sorted(items.values(), key=lambda x: x['name'].lower())
        return jsonify({'items': ordered[:400]})
    items = {}
    for base in _startMenuDirs():
        for root, dirs, files in os.walk(base):
            depth = os.path.relpath(root, base).count(os.sep)
            if depth >= 2:
                dirs[:] = []
                continue
            for file in files:
                if not file.lower().endswith('.lnk'):
                    continue
                name = os.path.splitext(file)[0]
                path = os.path.join(root, file)
                if name not in items:
                    items[name] = {'name': name, 'path': path}
    ordered = sorted(items.values(), key=lambda x: x['name'].lower())
    return jsonify({'items': ordered[:400]})


@monitor_bp.route(f'/{pluginID}/api/open-app', methods=['POST'])
def apiOpenApp():
    body = request.get_json(silent=True) or {}
    path = str(body.get('path') or '')
    if not IS_WIN:
        if not os.path.isabs(path) or not path.lower().endswith('.desktop') or not os.path.isfile(path):
            return jsonify({'ok': False, 'message': '应用不存在'}), 404
        realPath = os.path.realpath(path)
        if not any(realPath.startswith(os.path.realpath(base) + os.sep) for base in _desktopDirs()):
            return jsonify({'ok': False, 'message': '路径不在桌面应用目录内'}), 403
        entry = _parseDesktopFile(path)
        if not entry:
            return jsonify({'ok': False, 'message': '无效的 .desktop 文件'}), 400
        # 去掉 %U/%F/%u/%f/%i/%c/%k 等 Exec 占位符
        execText = re.sub(r'%[UuFfIiCcKkDdNnvm]', '', entry['exec']).strip()
        argvList = []
        try:
            argvList = shlex.split(execText)
        except ValueError:
            argvList = []
        if not argvList:
            return jsonify({'ok': False, 'message': 'Exec 指令为空'}), 400
        try:
            subprocess.Popen(argvList, start_new_session=True, env=os.environ.copy(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return jsonify({'ok': True, 'message': '已启动应用'})
        except OSError as exc:
            if shutil.which('gio'):
                try:
                    subprocess.Popen(['gio', 'launch', path], start_new_session=True,
                                     env=os.environ.copy(), stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
                    return jsonify({'ok': True, 'message': '已启动应用'})
                except OSError as gioExc:
                    exc = gioExc
            return jsonify({'ok': False, 'message': f'启动失败: {exc}'})
    if not path.lower().endswith('.lnk') or not os.path.isfile(path):
        return jsonify({'ok': False, 'message': '应用不存在'}), 404
    allowed = False
    for base in _startMenuDirs():
        if os.path.normcase(path).startswith(os.path.normcase(base)):
            allowed = True
            break
    if not allowed:
        return jsonify({'ok': False, 'message': '路径不在开始菜单内'}), 403
    os.startfile(path)
    return jsonify({'ok': True, 'message': '已启动应用'})
