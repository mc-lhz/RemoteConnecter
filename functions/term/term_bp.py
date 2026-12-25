# -*- coding: utf-8 -*-
"""终端模块 — WebSocket 终端 (Windows ConPTY / Linux 真 PTY)

路由:
    GET  /terminal          终端页面 (纯前端, 后续可替换为首页)
    GET  /terminal/api/ws   WebSocket 终端 API (全双工, 支持多会话 + 断线重连)

Windows 用 pywinpty / ConPTY; Linux 用 ptyprocess 真 PTY (vim/htop/TUI 完整可用);
ptyprocess 不可用时才回退为 subprocess 管道 (仅联调)。

前端默认连接: ws://<host>/terminal/api/ws?cmd=<cmd.exe 或 $SHELL>
cmd 可为任意支持终端的程序, 例如: cmd / powershell / bash / sh / python 等。
可选参数 session=<id>: 命中存活会话则 attach 复用进程 (断线重连), 否则新开会话。

整合到主项目只需:
    from functions.term.term_bp import term_bp, sock
    app.register_blueprint(term_bp)
    sock.init_app(app)
"""

import json
import os
import shlex
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import uuid

from flask import Blueprint, jsonify, render_template, request
from flask_sock import Sock

import Logcat
Log = Logcat.Logcat()

# Windows 生产依赖: pywinpty (ConPTY); Linux 生产依赖: ptyprocess (真 PTY)
if sys.platform == 'win32':
    from winpty import PtyProcess
    PosixPtyProcess = None
else:
    PtyProcess = None
    try:
        from ptyprocess import PtyProcess as PosixPtyProcess
    except ImportError:
        PosixPtyProcess = None


term_bp = Blueprint('term', __name__,
    template_folder='templates',
    static_folder='static',
    static_url_path='/term/static')
sock = Sock()

# 会话保活参数
DETACH_TIMEOUT = 7200   # 会话无人附着宽限期(秒), 超时杀进程回收
REAPER_INTERVAL = 10   # 回收线程扫描周期(秒)
MAX_BACKLOG = 20000    # 会话无人附着时输出队列上限(条), 超出丢最旧

REPLAY_MAX = 512 * 1024  # 回放缓冲上限(字符/字节近似), 供重连回放重建画面, 超出丢最旧

# DEC 私有模式追踪: 回放缓冲是滚动的, TUI 应用 (opencode/vim/htop...) 启动初期发出的
# 模式开启序列 (?1000h 鼠标上报 / ?1006h SGR 编码 / ?1049h 备用屏 / ?2004h 括号粘贴)
# 会被后续重绘输出淘汰出缓冲 -> 切换设备/刷新的 fresh 客户端回放重建了画面却丢了模式,
# 典型表现: 滚轮无法透传给 opencode (xterm.js 未进入鼠标上报模式, 滚轮被当本地滚动)。
# 因此在 _reader 线程持续扫描输出流维护模式状态, fresh 客户端回放前先重放开启中的模式。
RESTORE_MODES = (1000, 1002, 1003, 1004, 1005, 1006, 1015, 1047, 1048, 1049, 2004)
MAX_TRACKED_MODES = 64    # modeState 防御性上限 (正常应用仅用十几种)
SEQ_TAIL_MAX = 32         # 跨块截断序列的携带长度上限
DEC_MODE_RE = re.compile(r'\x1b\[\?([\d;]+)([hl])')     # CSI ? n;n h / l (可一条多模式)
SEQ_TAIL_RE = re.compile(r'\x1b(?:\[[\d;?]*)?$')         # 末尾未完成的 CSI 私有序列前缀

# 全局会话注册表: {sessionID: TermSession}
sessionMap = {}
sessionMapLock = threading.Lock()
reaperStarted = False   # 回收线程惰性启动标记
reaperLock = threading.Lock()


@term_bp.route('/terminal')
def terminal():
    """终端页面 — 纯静态前端, 后续可直接替换为首页"""
    return render_template('term.html')


@term_bp.route('/terminal/api/sessions')
def listSessions():
    """列出当前存活会话 (供前端刷新后恢复终端列表)。

    返回: {"sessions":[{"id":..,"cmd":..,"attached":bool,"mode":..}, ...]}
    默认只返回 multi 会话; mode=all 返回全部, mode=single 只返回单次会话。
    """
    modeFilter = request.args.get('mode') or 'multi'
    with sessionMapLock:
        snapshot = list(sessionMap.values())
    items = []
    for session in snapshot:
        with session.sessionLock:
            alive = session.alive
            attached = (session.attached is not None)
        if not alive:
            continue
        if modeFilter != 'all' and session.mode != modeFilter:
            continue
        items.append({'id': session.sessionID, 'cmd': session.cmd,
                      'attached': attached, 'mode': session.mode})
    return jsonify({'sessions': items})


# ---------------------------------------------------------------------------
# 进程启动
# ---------------------------------------------------------------------------

def spawnShell(cmd, cwd):
    """启动终端程序。Windows 用 ConPTY; Linux 用 ptyprocess 真 PTY; 否则管道回退。"""
    if sys.platform == 'win32' and PtyProcess is not None:
        return _spawnWindows(cmd, cwd)
    if sys.platform != 'win32' and PosixPtyProcess is not None:
        return _PosixPtyProcess(cmd, cwd, {**os.environ, 'TERM': 'xterm-256color'})
    return _PipeProcess(cmd, cwd, {**os.environ, 'TERM': 'xterm-256color'})


def _spawnWindows(cmd, cwd):
    """Windows: 通过 ConPTY(pywinpty) 启动任意终端程序, 还原完整控制台语义"""
    return PtyProcess.spawn(
        cmd,
        cwd=cwd,
        env={**os.environ, 'TERM': 'xterm-256color'},
        dimensions=(24, 80),
    )


class _PosixPtyProcess:
    """Linux/macOS 真 PTY 后端: ptyprocess 包装, 统一 read/write 类型语义。

    read() 约定与 _reader 一致: None=暂无输出; b''=EOF; bytes=输出块。
    ptyprocess.setwinsize 内部发送 TIOCSWINSZ, 子进程会收到 SIGWINCH。
    """

    def __init__(self, cmd, cwd, env):
        argv = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        if not argv:
            raise ValueError('终端命令为空')
        self._proc = PosixPtyProcess.spawn(
            argv, cwd=cwd, env=env, dimensions=(24, 80),
        )

    def read(self):
        import select
        fd = self._proc.fileno()
        try:
            readable, _, _ = select.select([fd], [], [], 0.2)
        except (OSError, ValueError):
            return b''
        if not readable:
            return None
        try:
            data = self._proc.read(4096)
        except (EOFError, OSError):
            return b''
        if not data:
            return b'' if not self._proc.isalive() else None
        return data

    def write(self, data):
        if isinstance(data, str):
            data = data.encode('utf-8')
        if data:
            self._proc.write(data)

    def setwinsize(self, rows, cols):
        self._proc.setwinsize(int(rows), int(cols))

    def terminate(self, force=True):
        try:
            self._proc.terminate(force=force)
        except Exception:
            pass

    def close(self):
        try:
            self._proc.close()
        except Exception:
            pass

    @property
    def exitcode(self):
        return self._proc.exitstatus


class _PipeProcess:
    """非 Windows 联调回退: subprocess 管道, 无 TTY 语义 (仅供开发测试)。

    read() 约定: None=暂无输出; b''=进程已退出/EOF; bytes=输出块。
    """

    def __init__(self, cmd, cwd, env):
        argv = cmd.split() if isinstance(cmd, str) else cmd
        self._proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, cwd=cwd, env=env, bufsize=0,
        )

    def read(self):
        import select
        r, _, _ = select.select([self._proc.stdout], [], [], 0.2)
        if not r:
            return None
        try:
            data = self._proc.stdout.read1(4096)
        except Exception:
            try:
                data = os.read(self._proc.stdout.fileno(), 4096)
            except Exception:
                return b''
        return data

    def write(self, data):
        if self._proc.poll() is None:
            self._proc.stdin.write(data)
            self._proc.stdin.flush()

    def setwinsize(self, rows, cols):
        pass

    def terminate(self, force=True):
        if self._proc.poll() is None:
            self._proc.kill()

    def close(self):
        if self._proc.poll() is None:
            self._proc.kill()

    @property
    def exitcode(self):
        return self._proc.poll()


# ---------------------------------------------------------------------------
# 会话对象 (与 WS 连接解耦, 支撑保活/重连)
# ---------------------------------------------------------------------------

class TermSession:
    """终端会话: 与 WS 连接解耦, 进程在 WS 断开后继续存活 (保活)。

    一个会话同一时刻只有一个 WS 附着 (单附着, 抢占式接管)。
    进程句柄由 reader 线程创建 (pywinpty 线程亲和性), 经 self.proc 共享。
    """

    def __init__(self, sessionID, cmd, cwd, mode='multi'):
        self.sessionID = sessionID
        self.cmd = cmd
        self.cwd = cwd
        self.mode = mode            # multi=保活/可重连; single=WS 断开即终止
        self.proc = None            # reader 线程内创建 (spawn 与 read 必须同线程)
        self.alive = False          # spawn 成功置 True; 进程退出/启动失败置 False
        self.attached = None        # 当前附着 ws (单附着)
        self.sessionLock = threading.Lock()
        self.outQueue = queue.Queue()
        self.stop = threading.Event()
        self.spawned = threading.Event()
        self.lastDetachAt = time.time()  # 最近一次进入无人附着状态的时间戳
        self.replayBuf = []         # 输出滚动缓冲 (str/bytes 块), 供重连回放重建画面
        self.replaySize = 0         # replayBuf 近似大小 (str 计字符数, bytes 计字节数)
        self.modeState = {}         # DEC 私有模式当前状态 {mode:int -> enabled:bool} (仅 _reader 写)
        self.seqTail = ''           # 跨输出块截断的 CSI 序列前缀 (仅 _reader 写)

    def enqueueOut(self, item):
        """输出入队 + 队列封顶 + 回放缓冲维护 + DEC 模式追踪。

        仅 _reader 线程调用: replayBuf/modeState/seqTail 的写与主线程的快照读
        在 CPython GIL 下均为安全读取, 无需加锁。
        先入回放缓冲再入队, 保证"快照 ⊇ 队列积压", 回放时清积压不重不丢。
        """
        kind, payload = item
        if kind == 'data':
            self._trackDecModes(payload)
            self.replayBuf.append(payload)
            self.replaySize += len(payload)
            while self.replaySize > REPLAY_MAX and self.replayBuf:
                removed = self.replayBuf.pop(0)
                self.replaySize -= len(removed)
        self.outQueue.put(item)
        while self.outQueue.qsize() > MAX_BACKLOG:
            try:
                self.outQueue.get_nowait()
            except queue.Empty:
                break

    def _trackDecModes(self, payload):
        """扫描输出块中的 DEC 私有模式序列 (CSI ? n h/l), 维护 modeState。

        仅 _reader 线程调用。输出块边界可能截断转义序列 (如 '\\x1b[?10' + '00h'),
        用 seqTail 携带未完成前缀与下一块拼接补全, 保证跨块模式序列不漏。
        """
        try:
            text = payload if isinstance(payload, str) else payload.decode('utf-8', errors='replace')
        except Exception:
            self.seqTail = ''
            return
        combined = self.seqTail + text
        lastEnd = 0
        for m in DEC_MODE_RE.finditer(combined):
            enabled = (m.group(2) == 'h')
            for part in m.group(1).split(';'):
                if not part.isdigit():
                    continue
                mode = int(part)
                if mode <= 0 or mode > 20000:
                    continue
                if len(self.modeState) >= MAX_TRACKED_MODES and mode not in self.modeState:
                    continue
                self.modeState[mode] = enabled
            lastEnd = m.end()
        tailMatch = SEQ_TAIL_RE.search(combined, lastEnd)
        tail = tailMatch.group(0) if tailMatch else ''
        self.seqTail = tail if len(tail) <= SEQ_TAIL_MAX else ''


def decModeRestoreSeq(session):
    """依据 modeState 生成模式恢复序列 (仅白名单内且当前开启的模式)。

    主线程调用 (attach 时): 对 modeState 做快照拷贝后生成, 与 _reader 的写
    并发安全 (GIL), 最坏情况取到微秒级旧值, 下次恢复自愈。
    """
    states = dict(session.modeState)
    return ''.join('\x1b[?%dh' % m for m in RESTORE_MODES if states.get(m))


def newSession(cmd, cwd, mode='multi'):
    """创建新会话: 建 TermSession -> 入注册表 -> 启动 reader 线程 -> 惰性启动回收线程。"""
    session = TermSession(uuid.uuid4().hex, cmd, cwd, mode=mode)
    with sessionMapLock:
        sessionMap[session.sessionID] = session
    _startReaper()
    threading.Thread(target=_reader, args=(session,), daemon=True).start()
    return session


def _removeSession(session):
    """从注册表移除会话 (幂等)。"""
    with sessionMapLock:
        sessionMap.pop(session.sessionID, None)


def _startReaper():
    """惰性启动回收线程 (全应用单例)。"""
    global reaperStarted
    with reaperLock:
        if reaperStarted:
            return
        reaperStarted = True
    threading.Thread(target=_sessionReaper, daemon=True).start()


def terminateSession(session):
    """终结会话: 停止 reader, 杀进程, 移出注册表。幂等。"""
    session.stop.set()
    with session.sessionLock:
        proc = session.proc
        session.proc = None
    if proc is not None:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.close()
        except Exception:
            pass
    session.alive = False
    _removeSession(session)
    Log.i('term', f'terminate session={session.sessionID} cmd={session.cmd}')


def _reader(session):
    """后台线程: 同线程内创建终端进程并持续读取输出 -> 入队; 不直接调用 ws.send。

    进程退出/启动失败时置 alive=False 并移出注册表, 此后重连自动降级为新开会话。
    """
    try:
        proc = spawnShell(session.cmd, session.cwd)
    except Exception as e:
        session.alive = False
        _removeSession(session)
        session.enqueueOut(('error', f'{e}'))
        Log.w('term', f'spawn failed session={session.sessionID} cmd={session.cmd} err={e}')
        return
    with session.sessionLock:
        session.proc = proc
    session.alive = True
    session.spawned.set()
    Log.i('term', f'spawn ok session={session.sessionID} cmd={session.cmd}')

    exited = False
    exitCode = None
    while not session.stop.is_set():
        try:
            data = proc.read()
        except Exception:
            # pywinpty 在 pty 关闭时抛 EOFError -> 进程已退出; 其它读异常同样视为结束
            break
        if data is None:
            # 非 Windows 回退(_PipeProcess): 当前暂无输出, 继续轮询
            continue
        if isinstance(data, str) and data == '':
            # pywinpty 内部的 b'0011Ignore 哨兵帧会被转换为空串返回,
            # 这是"忽略帧"而非 EOF, 必须丢弃, 否则会被误判为进程退出。
            continue
        if isinstance(data, bytes) and not data:
            # 非 Windows 回退(_PipeProcess): 空 bytes 才是真正的 EOF
            exitCode = getattr(proc, 'exitcode', None)
            exited = True
            break
        session.enqueueOut(('data', data))

    # 进程退出 (自退或被终结): 补发 exit 帧让附着前端感知, 并注销会话
    if not exited:
        exitCode = getattr(proc, 'exitcode', None)
    session.alive = False
    session.enqueueOut(('exit', exitCode))
    _removeSession(session)
    Log.i('term', f'process exited session={session.sessionID} code={exitCode}')


def _sessionReaper():
    """回收线程: 周期性扫描, 无人附着且超过宽限期的存活会话杀进程回收。"""
    while True:
        time.sleep(REAPER_INTERVAL)
        now = time.time()
        with sessionMapLock:
            snapshot = list(sessionMap.values())
        for session in snapshot:
            with session.sessionLock:
                idle = (session.mode == 'multi'
                        and session.alive
                        and session.attached is None
                        and (now - session.lastDetachAt) > DETACH_TIMEOUT)
            if idle:
                Log.i('term', f'reap session={session.sessionID} idle_timeout')
                terminateSession(session)


def _detach(session, ws):
    """WS 断开: 摘除附着关系, 进程保活 (不 terminate)。仅当前附着者本人可摘除。"""
    with session.sessionLock:
        if session.attached is ws:
            session.attached = None
            session.lastDetachAt = time.time()
            Log.i('term', f'detach session={session.sessionID}')


def _releaseSession(session, ws):
    """WS 结束时的释放策略: multi 保活, single 立即杀进程。"""
    if session.mode == 'single':
        terminateSession(session)
    else:
        _detach(session, ws)


def _sealSocketAfterClose(ws, timeout=2.0):
    """发送 close 帧并封锁 socket 写方向, 彻底阻断 werkzeug teardown 补写 HTTP 响应。

    根因 (运行时证据见 debug-ws-invalid-frame-header.md):
    flask_sock werkzeug 模式下 handler 返回普通 200 Response, werkzeug execute()
    会在返回后向已升级 socket 补写 "HTTP/1.1 200 OK" 头。浏览器完成 close 握手后
    仍处于 CLOSING 状态继续读帧 (典型于同页抢占/多客户端接管场景), 该字节被解析
    为非法帧 -> "Invalid frame header" / 1006。

    修复: 主动发 close 帧后立即 shutdown(SHUT_WR) —
      1. 浏览器依次收到 CLOSE 帧 + FIN, 干净关闭 (onclose code=1000 wasClean=true);
      2. werkzeug 的 teardown 写入必然触发 BrokenPipeError, 命中其
         connection_dropped_errors 分支被静默吞掉, 补写字节永不出网。
    """
    try:
        if getattr(ws, 'connected', False):
            try:
                ws.close()  # 发送 CLOSE 帧 (触发浏览器干净关闭)
            except Exception:
                pass  # 连接已死/状态机异常不阻塞业务
        sock = getattr(ws, 'sock', None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass  # 内部线程可能已关闭 socket
    except Exception:
        pass


# ---------------------------------------------------------------------------
# WebSocket 终端
# ---------------------------------------------------------------------------

@sock.route('/terminal/api/ws', bp=term_bp)
def wsTerminal(ws):
    """WebSocket 终端: 前端输入 -> 进程 stdin; 进程 stdout -> 前端。

    帧协议:
        前端 -> 后端  文本帧: 原始按键/粘贴输入 (UTF-8)
                      JSON 帧: 控制帧 {"type":"resize","cols":..,"rows":..}
                               {"type":"ping"}
                               {"type":"close"}  显式终止会话 (杀进程 + 移出注册表)
        后端 -> 前端  文本帧: 终端输出 (VT 序列)
                      JSON 帧: {"type":"hello","session":..,"resumed":bool,"cmd":..}
                               (attach 成功后的第一帧, 前端据此决定 reset 与否)
                               {"type":"displaced"}  会话被其他客户端抢占, 本连接即将关闭
                               {"type":"replayDone"} 回放结束, 前端可恢复输入
                               {"type":"exit","code":..} / {"type":"error","msg":..}
                               {"type":"pong"}
    """
    defaultCmd = 'cmd.exe' if sys.platform == 'win32' else (os.environ.get('SHELL') or '/bin/bash')
    cmd = request.args.get('cmd') or defaultCmd
    cwd = request.args.get('cwd') or os.path.expanduser('~')
    sessionID = request.args.get('session') or None
    mode = request.args.get('mode') or 'multi'
    if mode not in ('single', 'multi'):
        mode = 'multi'

    # 只有 multi 模式才允许按 session 重连; single 每次连接都是新会话。
    session = None
    resumed = False
    if mode == 'multi' and sessionID:
        with sessionMapLock:
            candidate = sessionMap.get(sessionID)
        if candidate is not None and candidate.alive and candidate.mode == 'multi':
            session = candidate
            resumed = True
    if session is None:
        session = newSession(cmd, cwd, mode=mode)

    # 抢占式接管: 直接覆盖 attached。旧附着者不跨线程 close (规避 wsproto 线程安全),
    # 其主循环靠下面的"失权检测"自行退出。
    with session.sessionLock:
        session.attached = ws
    Log.i('term', f'attach session={session.sessionID} resumed={resumed} cmd={cmd}')

    # 等待终端进程就绪 (仅新会话需要等待; 复用会话 spawned 已 set)。
    # 未就绪前不处理输入, 避免输入在 proc 尚未创建时被丢弃。若 spawn 失败, reader 会入队 error 帧。
    if not session.spawned.wait(timeout=15):
        try:
            ws.send(json.dumps({'type': 'error', 'msg': '终端启动超时'}, ensure_ascii=False))
            ws.close()
        except Exception:
            pass
        _releaseSession(session, ws)
        _sealSocketAfterClose(ws)
        return

    # 画面回放: 前端 fresh 恢复时带 replay=1, 先回放历史输出再接实时流, 重建
    # 画面与转义序列状态 (备用屏/鼠标模式等)。single 模式从不回放。
    # 顺序保证不重不丢:
    #   ① enqueueOut 先 append replayBuf 再 put outQueue -> 积压 ⊆ 快照
    #   ② 快照后清空 outQueue 丢弃重复积压; 此后新输出只走队列, 主循环时序在回放后
    wantReplay = mode == 'multi' and resumed and request.args.get('replay') == '1'
    replaySnapshot = []
    if wantReplay:
        replaySnapshot = list(session.replayBuf)
        while True:
            try:
                session.outQueue.get_nowait()
            except queue.Empty:
                break

    # hello 帧必须在主循环前发出, 保证前端 reset 决策先于任何输出。
    try:
        ws.send(json.dumps({'type': 'hello', 'session': session.sessionID,
                            'resumed': resumed, 'cmd': cmd, 'mode': mode},
                           ensure_ascii=False))
    except Exception:
        pass

    # fresh 客户端恢复 (replay=1): 回放前先重放当前开启中的 DEC 模式。
    # 回放缓冲滚动淘汰会丢掉 TUI 应用启动初期的模式开启序列 (鼠标上报/备用屏等),
    # 不补发则 fresh xterm 不进入鼠标上报模式 -> 滚轮被本地消费, opencode 等
    # 全屏 TUI 收不到滚轮输入 (切换设备后"TTY 语义丢失")。
    # 仅 wantReplay 时发: 同页重连的客户端模式状态仍在, 重发 ?1049h 反而会清空其备用屏。
    if wantReplay:
        modeSeq = decModeRestoreSeq(session)
        if modeSeq:
            try:
                ws.send(modeSeq)
            except Exception:
                pass

    # 回放历史输出 (winpty 为 str, _PipeProcess 为 bytes, 需兼容解码)
    if replaySnapshot:
        for chunk in replaySnapshot:
            try:
                ws.send(chunk if isinstance(chunk, str)
                        else chunk.decode('utf-8', errors='replace'))
            except Exception:
                break

    # 回放结束标记: 前端在回放期间抑制 xterm 的自动应答 (DA/DSR)。
    # 回放内容里的设备属性查询会让 xterm 生成应答 (?1;2c), 若放行 onData,
    # 该应答会被当成用户输入写进 pty, 污染 shell 的输入缓冲 —— 表现为
    # 用户下一条命令前面多了不可见字节, 被执行成一条乱码命令。
    if wantReplay:
        try:
            ws.send(json.dumps({'type': 'replayDone'}, ensure_ascii=False))
        except Exception:
            pass

    try:
        while True:
            # 失权检测: 被抢占或会话被终结 -> 退出主循环 (保活: 不杀进程)
            with session.sessionLock:
                mine = (session.attached is ws)
            if not mine:
                # 凋亡: 会话被其他客户端抢占。必须显式告知旧附着者, 否则前端只能
                # 从 onclose 得知断开, 无法区分「被接管」与「网络波动」,
                # 会立即自动重连把对方踢掉, 形成两端每秒互踢的死循环。
                try:
                    ws.send(json.dumps({'type': 'displaced'}, ensure_ascii=False))
                except Exception:
                    pass
                Log.i('term', f'displaced session={session.sessionID}')
                break

            # 优先排空输出队列, 所有 ws.send 收敛到主线程
            while True:
                try:
                    item = session.outQueue.get_nowait()
                except queue.Empty:
                    break
                kind, payload = item
                if kind == 'error':
                    try:
                        ws.send(json.dumps(
                            {'type': 'error', 'msg': f'启动失败: {payload}'}, ensure_ascii=False))
                        ws.close()
                    except Exception:
                        pass
                    return
                if kind == 'exit':
                    try:
                        ws.send(json.dumps(
                            {'type': 'exit', 'code': payload}, ensure_ascii=False))
                        ws.close()
                    except Exception:
                        pass
                    return
                # proc.read() 在 Windows(pywinpty) 返回 str, 在非 Windows(_PipeProcess) 返回 bytes,
                # 需兼容两者: str 直接发送, bytes 先解码。
                text = payload if isinstance(payload, str) else payload.decode('utf-8', errors='replace')
                try:
                    ws.send(text)
                except Exception:
                    return

            # 带超时接收客户端帧, 实现输出转发与输入处理的轮询
            try:
                msg = ws.receive(timeout=0.05)
            except Exception:
                break
            if msg is None:
                continue
            payload, isCtrl = _decodeFrame(msg)
            if isCtrl:
                _handleControl(ws, session, payload)
                continue
            # 进程尚未就绪或已被终结则忽略本次输入
            proc = session.proc
            if proc is None:
                continue
            # pywinpty(Windows) 的 write 接受 str; 非 Windows 回退(_PipeProcess) 接受 bytes
            if sys.platform == 'win32':
                # Windows 控制台约定: 回车用 CR; 粘贴里的 LF 统一转为 CR
                data = payload.replace('\r\n', '\r').replace('\n', '\r')
            else:
                data = payload.encode('utf-8')
            try:
                proc.write(data)
            except Exception:
                break
    except Exception:
        pass
    finally:
        _releaseSession(session, ws)
        # 修复 Invalid frame header: 发 close 帧并封锁写方向, 阻断 werkzeug teardown
        # 补写的 HTTP 200 被浏览器当 WebSocket 帧解析 (证据见 debug-ws-invalid-frame-header.md)
        _sealSocketAfterClose(ws)


def _decodeFrame(msg):
    """区分控制帧(带 type 键的 JSON)与原始输入。返回 (payload, isControl)"""
    text = msg if isinstance(msg, str) else msg.decode('utf-8', errors='replace')
    try:
        obj = json.loads(text)
        if isinstance(obj, dict) and 'type' in obj:
            return obj, True
    except (ValueError, TypeError):
        pass
    return text, False


def _handleControl(ws, session, payload):
    ctype = payload.get('type')
    if ctype == 'resize':
        proc = session.proc
        if proc is not None:
            try:
                proc.setwinsize(int(payload.get('rows', 24)), int(payload.get('cols', 80)))
            except Exception:
                pass
    elif ctype == 'ping':
        try:
            ws.send(json.dumps({'type': 'pong'}))
        except Exception:
            pass
    elif ctype == 'close':
        terminateSession(session)
