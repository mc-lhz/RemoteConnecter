# -*- coding: utf-8 -*-
"""屏幕模块 — 截图、MJPEG 推流、远程控制 (Windows / Linux X11)"""

import io
import os
import sys
import time

from flask import Blueprint, Response, jsonify, render_template, request
from PIL import Image, ImageChops, ImageGrab

import Logcat

Log = Logcat.Logcat()

# 创建蓝图，页面路由为 /screenshot
screen_bp = Blueprint('screen', __name__,
    template_folder='templates',
    static_folder='static',
    static_url_path='/screen/static')

# ---- 控制器实例 (惰性初始化) ----
# pynput 在 Linux 顶层导入即会连接 X11, 无 DISPLAY 时直接抛 ImportError,
# 因此把 pynput 导入与 Controller 创建都推迟到首次控制请求, 保证无头环境可启动。
IS_WIN = sys.platform == 'win32'
mouseController = None
keyboardController = None
Button = None
Key = None
specialKeys = {}
modifierKeys = {}

SPECIAL_KEY_NAMES = {
    # ---- 导航键 ----
    'enter': 'enter', 'space': 'space', 'tab': 'tab',
    'backspace': 'backspace', 'delete': 'delete', 'esc': 'esc',
    'up': 'up', 'down': 'down', 'left': 'left', 'right': 'right',
    'home': 'home', 'end': 'end', 'page_up': 'page_up', 'page_down': 'page_down',
    'insert': 'insert', 'menu': 'menu', 'pause': 'pause', 'print_screen': 'print_screen',
    # ---- 修饰键 ----
    'ctrl': 'ctrl', 'ctrl_l': 'ctrl_l', 'ctrl_r': 'ctrl_r',
    'alt': 'alt', 'alt_l': 'alt_l', 'alt_r': 'alt_r',
    'shift': 'shift', 'shift_l': 'shift_l', 'shift_r': 'shift_r',
    'cmd': 'cmd', 'cmd_l': 'cmd_l', 'cmd_r': 'cmd_r',
    'alt_gr': 'alt_gr',
    # ---- 锁定键 ----
    'caps_lock': 'caps_lock', 'num_lock': 'num_lock', 'scroll_lock': 'scroll_lock',
    # ---- F1-F20 ----
    'f1': 'f1', 'f2': 'f2', 'f3': 'f3', 'f4': 'f4',
    'f5': 'f5', 'f6': 'f6', 'f7': 'f7', 'f8': 'f8',
    'f9': 'f9', 'f10': 'f10', 'f11': 'f11', 'f12': 'f12',
    'f13': 'f13', 'f14': 'f14', 'f15': 'f15', 'f16': 'f16',
    'f17': 'f17', 'f18': 'f18', 'f19': 'f19', 'f20': 'f20',
    # ---- 媒体键 ----
    'media_volume_up': 'media_volume_up', 'media_volume_down': 'media_volume_down',
    'media_volume_mute': 'media_volume_mute', 'media_play_pause': 'media_play_pause',
    'media_next': 'media_next', 'media_previous': 'media_previous',
}
MODIFIER_KEY_NAMES = (
    'ctrl', 'ctrl_l', 'ctrl_r', 'alt', 'alt_l', 'alt_r',
    'shift', 'shift_l', 'shift_r', 'cmd', 'cmd_l', 'cmd_r', 'alt_gr',
)


def hasDisplay():
    """是否存在可用的图形显示环境 (Windows 恒 True; Linux 需 X11/Wayland)"""
    return IS_WIN or bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))


def initControllers():
    """惰性初始化 pynput 控制器与键位表, 返回是否可用"""
    global mouseController, keyboardController, Button, Key
    if mouseController is not None and keyboardController is not None:
        return True
    if not hasDisplay():
        return False
    try:
        from pynput.keyboard import Controller as KeyboardController, Key as KeyClass
        from pynput.mouse import Button as ButtonClass, Controller as MouseController
        mouseController = MouseController()
        keyboardController = KeyboardController()
        Button = ButtonClass
        Key = KeyClass
    except Exception as exc:
        Log.w('screen', f'pynput 控制器初始化失败 (需要 X11): {exc}')
        return False
    # Linux pynput 缺少 num_lock/scroll_lock/alt_gr/部分媒体键, 用 getattr 容错跳过
    specialKeys.clear()
    for alias, attrName in SPECIAL_KEY_NAMES.items():
        keyValue = getattr(Key, attrName, None)
        if keyValue is not None:
            specialKeys[alias] = keyValue
    modifierKeys.clear()
    for alias in MODIFIER_KEY_NAMES:
        keyValue = getattr(Key, alias, None)
        if keyValue is not None:
            modifierKeys[alias] = keyValue
    return True


def grabScreen():
    """截取当前屏幕: Windows 用 ImageGrab; Linux X11 优先 mss, 失败回退 ImageGrab"""
    if not hasDisplay():
        raise RuntimeError('无图形显示环境 (DISPLAY/WAYLAND_DISPLAY 未设置), 无法截图')
    if IS_WIN:
        return ImageGrab.grab()
    try:
        import mss
        with mss.mss() as sct:
            shot = sct.grab(sct.monitors[0])
            return Image.frombytes('RGB', shot.size, shot.bgra, 'raw', 'BGRX')
    except Exception as exc:
        Log.w('screen', f'mss 截图失败, 回退 Pillow ImageGrab: {exc}')
        return ImageGrab.grab()


@screen_bp.route('/screenshot')
def screenshotPage():
    """实时屏幕页面"""
    return render_template('screenshot.html')


@screen_bp.route('/screenshot/api/size')
def screenshotSize():
    """真实屏幕分辨率 (点击映射使用; 流可能按 scale 缩放, naturalWidth 不可靠)"""
    try:
        shot = grabScreen()
        return jsonify({'width': shot.width, 'height': shot.height})
    except Exception as exc:
        return jsonify({'error': str(exc)}), 503


def _streamParam(name, default, low, high, cast=float):
    try:
        value = cast(request.args.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


@screen_bp.route('/screenshot/api/stream')
def screenshotStream():
    """MJPEG 实时屏幕流。

    参数: fps(1-20, 默认10) / quality(30-95, 默认80) / scale(0.25-1, 默认1)。
    静止帧跳过: 画面无变化时不编码不发送 (最长 2s 补发一帧保连接), 大幅省带宽与 CPU。
    """
    if not hasDisplay():
        return jsonify({'error': '无图形显示环境, 无法开启屏幕流 (需要 X11 DISPLAY)'}), 503
    fps = _streamParam('fps', 10, 1, 20)
    quality = _streamParam('quality', 80, 30, 95, int)
    scale = _streamParam('scale', 1.0, 0.25, 1.0)
    interval = 1.0 / fps
    keepAliveSeconds = 2.0

    def generateFrames():
        prevThumb = None
        lastSent = 0.0
        while True:
            started = time.time()
            try:
                screenshot = grabScreen()
            except Exception as exc:
                Log.w('screen', f'截图失败, 停止推流: {exc}')
                break
            if scale < 1.0:
                screenshot = screenshot.resize(
                    (max(1, int(screenshot.width * scale)), max(1, int(screenshot.height * scale))))
            thumb = screenshot.convert('L').resize((160, 90))
            changed = prevThumb is None or ImageChops.difference(prevThumb, thumb).getbbox() is not None
            now = time.time()
            if changed or (now - lastSent) > keepAliveSeconds:
                imgIo = io.BytesIO()
                screenshot.save(imgIo, 'JPEG', quality=quality)
                frameData = imgIo.getvalue()
                yield (b'--frame\r\n'
                       b'Content-Type: image/jpeg\r\n'
                       b'Content-Length: %d\r\n\r\n' % len(frameData))
                yield frameData
                yield b'\r\n'
                prevThumb = thumb
                lastSent = now
            elapsed = time.time() - started
            if elapsed < interval:
                time.sleep(interval - elapsed)

    return Response(generateFrames(), mimetype='multipart/x-mixed-replace; boundary=frame')


def _buttonOf(name):
    return Button.right if name == 'right' else Button.left


def _intArg(name, default=0):
    try:
        return int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default


@screen_bp.route('/screenshot/api/control')
def screenshotControl():
    """远程控制 API — 鼠标点击/移动/滚轮/拖拽 & 键盘输入（支持组合键如 ctrl+c）"""
    if not initControllers():
        return '远程控制不可用: 需要 X11 图形环境 (pynput/python-xlib)', 501
    controlType = request.args.get('controlType', None)

    if controlType == 'mouse':
        # 鼠标点击：坐标 + 按钮 + 次数（2=双击）
        x = request.args.get('x', None)
        y = request.args.get('y', None)
        button = _buttonOf(request.args.get('button', 'left'))
        count = max(1, min(_intArg('count', 1), 3))
        if x is not None and y is not None:
            mouseController.position = (_intArg('x'), _intArg('y'))
            mouseController.click(button, count)
            return '鼠标点击成功'

    elif controlType == 'move':
        # 仅移动（拖拽过程中的位置更新）
        if request.args.get('x') is not None and request.args.get('y') is not None:
            mouseController.position = (_intArg('x'), _intArg('y'))
            return '鼠标移动成功'

    elif controlType == 'wheel':
        # 滚轮：dx 水平 dy 垂直（正值为向上/右）
        dx = max(-10, min(_intArg('dx'), 10))
        dy = max(-10, min(_intArg('dy'), 10))
        if dx or dy:
            mouseController.scroll(dx, dy)
        return '滚轮成功'

    elif controlType == 'press':
        # 按下鼠标（配合 move + release 实现拖拽）
        mouseController.press(_buttonOf(request.args.get('button', 'left')))
        return '鼠标按下成功'

    elif controlType == 'release':
        # 释放鼠标
        mouseController.release(_buttonOf(request.args.get('button', 'left')))
        return '鼠标释放成功'

    elif controlType == 'keyboard':
        # 支持两种传参：keys 多参数逐键传输（keys=shift&keys=%2B，可表达
        # 任意字符包括 '+'）；旧版单 key 参数按 '+' 分隔组合键字符串
        keyList = [k.lower() for k in request.args.getlist('keys') if k]
        if not keyList:
            keyString = request.args.get('key', None)
            if keyString:
                Log.i('Keyboard', f'收到按键: {keyString}')
                # 解析组合键：ctrl+c → ['ctrl','c']；shift+enter → ['shift','enter']
                keyList = keyString.lower().split('+')
        if keyList:
            modifiers = []   # 记录已按下的修饰键，最后逆序释放

            try:
                for key in keyList:
                    # 移除首尾空格
                    key = key.strip()
                    if not key:
                        continue
                    if key in modifierKeys:
                        # 修饰键：先按下
                        Log.d('Keyboard', f'按下修饰键: {key}')
                        keyboardController.press(modifierKeys[key])
                        modifiers.append(modifierKeys[key])
                    elif key in specialKeys:
                        # 特殊键：按下 + 释放
                        Log.d('Keyboard', f'按下特殊键: {key}')
                        keyboardController.press(specialKeys[key])
                        keyboardController.release(specialKeys[key])
                    else:
                        # 普通字符
                        Log.d('Keyboard', f'按下普通键: {key}')
                        keyboardController.press(key)
                        keyboardController.release(key)

                # 释放所有修饰键（逆序）
                for modifier in reversed(modifiers):
                    Log.d('Keyboard', '释放修饰键')
                    keyboardController.release(modifier)

                Log.i('Keyboard', '执行完成')
                return '键盘输入成功'
            except Exception as e:
                Log.e('Keyboard', f'错误: {e}')
                return f'键盘输入失败: {str(e)}', 500

    return '无效操作', 400
