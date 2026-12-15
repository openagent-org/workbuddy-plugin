#!/usr/bin/env python3
"""WorkBuddy Python 重启核心（Windows）：等待完成、退出、调试启动及单次 CDP 发送。

对应 macOS 的 openagent-workbuddy-restart.sh，语义保持一致：
  核验信任 → 等待当前任务 completed → 强制退出 → 带调试端口重启 → CDP 发送一次消息。

Windows 使用 Toolhelp 快照和 taskkill。普通入口要求 Windows 允许后台分离；
显式 --scheduled 入口准备请求，由本文件的 scheduled worker 接管并等待 arming。
CDP 启用与导航按宿主实际能力检查，结果未知时不补发。
普通入口若被拒绝 CREATE_BREAKAWAY_FROM_JOB，可使用显式授权的计划任务入口或独立 PowerShell；
普通 detached 不保证活过 WorkBuddy CLI 的退出，因此不自动降级。

用法：
  python3 -X utf8 openagent-workbuddy-restart.py install --scheduled --require-existing-trust \
      --wait-for-turn --message-file <请求JSON>  # 显式授权的计划任务入口
  python3 openagent-workbuddy-restart.py install --require-existing-trust \
      --wait-for-turn --message-file <请求JSON>
  python3 openagent-workbuddy-restart.py --self-check     # 只读体检
  python3 openagent-workbuddy-restart.py --dry-run ...    # 演练，不杀进程不重启
  python3 openagent-workbuddy-restart.py --worker         # 原后台角色（由 install 拉起）
  python3 openagent-workbuddy-restart.py --scheduled-worker <TASKNAME>  # 内部任务角色
"""

import argparse
import base64
import hashlib
import json
import os
import re
import socket
import sqlite3
import struct
import subprocess
import sys
import time
import urllib.request
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import uuid
from pathlib import Path

IS_WINDOWS = os.name == 'nt'

CONFIG = Path.home() / '.workbuddy'
PORT = 9222
TURN_SETTLE_SECONDS = 5
BUSY_STATES = ('working', 'planning', 'pending')
SETTLING_STATES = ('completed', 'active', 'idle')
KNOWN_STATES = BUSY_STATES + SETTLING_STATES + (
    'failed', 'cancelled', 'canceled', 'terminated', 'interrupted', 'archived', 'error')
HOST_INIT_SECONDS = 90
MCP_READY_SECONDS = 45
DEFAULT_MESSAGE = 'OpenAgent 已安装，打开新用户引导'
REQUEST = CONFIG / 'wb-relaunch-message.json'
LOG = CONFIG / 'logs' / 'wb-relaunch.log'
# 5.13.1 的 WorkBuddy.exe 是启动器，运行中的 Electron 位于 versions/<版本>/。
APP_NAMES = {'workbuddy.exe', 'workbuddy-app.exe'}


class RestartError(Exception):
    turn_status = None


def log(message):
    line = time.strftime('%Y-%m-%d %H:%M:%S') + ' [install] ' + message
    print(line, flush=True)


def operation_error(stage, error, flags=None):
    """记录失败阶段和系统错误码，不记录请求消息或凭据。"""
    detail = 'stage=%s error=%s errno=%s winerror=%s' % (
        stage, type(error).__name__, getattr(error, 'errno', None),
        getattr(error, 'winerror', None))
    filename = getattr(error, 'filename', None)
    if filename is not None:
        detail += ' file=%s' % filename
    if flags is not None:
        detail += ' flags=0x%08x' % flags
    return detail


# ---------------------------------------------------------------- 进程管理（Windows）


def _toolhelp_entries():
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ('dwSize', wintypes.DWORD),
            ('cntUsage', wintypes.DWORD),
            ('th32ProcessID', wintypes.DWORD),
            ('th32DefaultHeapID', ctypes.POINTER(ctypes.c_ulong)),
            ('th32ModuleID', wintypes.DWORD),
            ('cntThreads', wintypes.DWORD),
            ('th32ParentProcessID', wintypes.DWORD),
            ('pcPriClassBase', ctypes.c_long),
            ('dwFlags', wintypes.DWORD),
            ('szExeFile', wintypes.WCHAR * 260),
        ]

    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    snapshot = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == wintypes.HANDLE(-1).value:
        raise RestartError('PROCESS_SNAPSHOT_FAILED')
    entries = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not k32.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise RestartError('PROCESS_SNAPSHOT_FAILED')
        while True:
            # 忽略仍留在快照中的零线程记录，避免误判多个实例或退出失败。
            if entry.cntThreads > 0:
                entries.append((int(entry.th32ProcessID), entry.szExeFile,
                                int(entry.th32ParentProcessID)))
            if not k32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        k32.CloseHandle(snapshot)
    return entries


def app_processes():
    return [(pid, parent) for pid, exe, parent in _toolhelp_entries() if exe.lower() in APP_NAMES]


def app_pids():
    return [pid for pid, _ in app_processes()]


def app_main_pid(processes=None):
    """Electron 子进程与主进程同名；仅认唯一的进程树根。"""
    if processes is None:
        processes = app_processes()
    pids = {pid for pid, _ in processes}
    roots = [pid for pid, parent in processes if parent not in pids]
    if len(roots) != 1:
        raise RestartError('APP_IDENTITY_NOT_UNIQUE')
    return roots[0]


def in_job():
    """只读检测当前进程所属 Job；不修改宿主安全设置。"""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    assigned = wintypes.BOOL()
    if not k32.IsProcessInJob(k32.GetCurrentProcess(), None, ctypes.byref(assigned)):
        raise RestartError('JOB_STATUS_UNAVAILABLE')
    return bool(assigned.value)


def process_image_path(pid):
    """取进程可执行文件全路径；失败返回 None。"""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(1024)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not k32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        return buffer.value
    finally:
        k32.CloseHandle(handle)


def app_executable(pid=None):
    """使用当前主实例真实路径，支持 D 盘等自定义安装位置。"""
    path = process_image_path(pid if pid is not None else app_main_pid())
    if path and Path(path).name.lower() in APP_NAMES and Path(path).is_file():
        return Path(path)
    raise RestartError('APP_EXECUTABLE_UNAVAILABLE')


def quit_app(old_pid, executable, dry_run=False):
    """只退出核验过的旧实例，重试时不把新出现的同名进程纳入目标。"""
    processes = app_processes()
    if app_main_pid(processes) != old_pid:
        raise RestartError('TURN_APP_CHANGED')
    pids = [pid for pid, _ in processes]
    if any(app_executable(pid) != executable for pid in pids):
        raise RestartError('TURN_APP_CHANGED')
    log('强制退出 WorkBuddy 相关进程：' + ','.join(str(p) for p in sorted(pids)))
    if dry_run:
        return pids
    for _ in range(2):
        for pid in app_pids():
            if pid not in pids:
                raise RestartError('TURN_APP_CHANGED')
            path = process_image_path(pid)
            if not path:
                continue  # 子进程可能已随主进程退出，稍后回读确认。
            if Path(path) != executable:
                raise RestartError('TURN_APP_CHANGED')
            try:
                subprocess.run(['taskkill', '/F', '/PID', str(pid)],
                               capture_output=True, timeout=15,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            except (OSError, subprocess.SubprocessError):
                pass
        for _ in range(16):
            if not app_pids():
                return pids
            time.sleep(0.5)
    raise RestartError('OLD_PROCESS_STILL_ALIVE')


def start_app(executable, dry_run=False):
    """直接启动二进制并显式传调试变量。"""
    env = {**os.environ, 'WORKBUDDY_REMOTE_DEBUGGING_PORT': str(PORT)}
    for key in ('ELECTRON_RUN_AS_NODE', 'NODE_OPTIONS', 'NODE_REPL_EXTERNAL_MODULE'):
        env.pop(key, None)
    log('GUI 启动环境已清理 Node 模式变量')
    cmd = [str(executable), '--remote-debugging-port=%d' % PORT]
    if dry_run:
        log('演练：将执行 ' + ' '.join(cmd))
        return None
    child = subprocess.Popen(cmd, env=env, cwd=str(Path.home()),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True,
                             creationflags=0x00000008 | 0x00000200)
    log('直接启动 WorkBuddy PID=%d，调试端口=%d' % (child.pid, PORT))
    return child


# ---------------------------------------------------------------- 状态与信任


def turn_status(session_id):
    """只读当前任务状态，不查询消息正文或凭据。"""
    path = CONFIG / 'workbuddy.db'
    if path.is_symlink() or not path.is_file():
        raise RestartError('TURN_STORE_UNAVAILABLE')
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            row = db.execute('SELECT status FROM sessions WHERE id = ? AND deleted_at IS NULL',
                             (session_id,)).fetchone()
    except sqlite3.Error:
        raise RestartError('TURN_STORE_UNAVAILABLE') from None
    if not row:
        raise RestartError('TURN_NOT_FOUND')
    return row[0]


def wait_for_turn(request):
    """等待安装轮结束，给宿主短时间同步状态，只有连续两次完成才放行。"""
    session_id = request['session_id']
    if not session_id:
        return
    log('等待当前任务 completed')
    deadline = None
    previous = None
    while True:
        if request['old_pid'] != app_main_pid():
            raise RestartError('TURN_APP_CHANGED')
        state = turn_status(session_id)
        if deadline is None and state in BUSY_STATES:
            time.sleep(1)
            continue

        # 收尾时可能短暂回到空闲状态。不能将空闲当作成功，也不能跟着新任务继续等。
        now = time.monotonic()
        if deadline is None:
            deadline = now + TURN_SETTLE_SECONDS
        if state not in SETTLING_STATES or now >= deadline:
            error = RestartError('TURN_NOT_COMPLETED')
            error.turn_status = state if state in KNOWN_STATES else 'unknown'
            log('安装任务未稳定完成，保留窗口 status=' + error.turn_status)
            raise error
        if state == previous == 'completed':
            return
        if state != previous:
            log('复核安装任务 status=' + state)
        previous = state
        time.sleep(min(.5, deadline - now))


def stdio_trust_key(entry):
    """与宿主 stdio 算法一致；独立分发入口由跨入口用例校验一致性。"""
    command, args = entry.get('command'), entry.get('args', [])
    env, cwd = entry.get('env', {}), entry.get('cwd')
    if (not isinstance(command, str) or not command.strip()
            or not isinstance(args, list) or any(not isinstance(arg, str) for arg in args)
            or not isinstance(env, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in env.items())
            or (cwd is not None and not isinstance(cwd, str))):
        raise ValueError('MCP_STDIO_CONFIG_INVALID')
    order = lambda value: value.encode('utf-16-be')  # JavaScript 默认按 UTF-16 排序。
    parts = [command, ','.join(sorted(args, key=order)), ','.join(sorted(env, key=order))]
    if cwd and cwd.strip():
        parts.append(cwd)
    return hashlib.sha256('|'.join(parts).encode('utf-8')).hexdigest() + '::openagent'


def verify_trust():
    """只读核验当前 OpenAgent 配置对应的信任，不补授信任或读取凭据。"""
    path, mcp = CONFIG / 'mcp-approvals.json', CONFIG / 'mcp.json'
    if CONFIG.is_symlink() or path.is_symlink() or mcp.is_symlink():
        raise RestartError('TRUST_FILE_SYMLINK')
    try:
        before = mcp.read_bytes()
        entry = json.loads(before.decode('utf-8-sig'))['mcpServers']['openagent']
        if entry.get('command'):
            expected = [str(CONFIG / 'openagent-rel/openagent-workbuddy-token-proxy.py'),
                        '--credential', str(CONFIG / 'openagent-rel-oauth.json')]
            if entry.get('type', 'stdio') != 'stdio' or 'url' in entry or entry.get('args') != expected:
                raise ValueError()
            key = stdio_trust_key(entry)
        elif ('command' not in entry and 'args' not in entry and entry.get('type', 'http') == 'http'
              and entry.get('url') == 'https://openagent.org/mcp/v1/open-agent'):
            key = hashlib.sha256(b'https://openagent.org').hexdigest() + '::openagent'
        else:
            raise ValueError()
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        stamp = data.get(key) if isinstance(data, dict) else None
        if type(stamp) is not int or stamp <= 0 or mcp.is_symlink() or mcp.read_bytes() != before:
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise RestartError('TRUST_NOT_VERIFIED') from None


def verify_enabled_config():
    """核对目标开关，保留用户禁用状态。配置本身不能证明连接成功。"""
    try:
        data = json.loads((CONFIG / 'mcp.json').read_text(encoding='utf-8-sig'))
        server = data['mcpServers']['openagent']
        if not isinstance(server, dict) or not server:
            raise ValueError()
        if ('disabled' in server and server['disabled'] is not False or
                'enabled' in server and server['enabled'] is not True):
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError):
        raise RestartError('MCP_ENABLED_CONFIG_NOT_VERIFIED') from None


def write_private(path, text):
    """独占创建请求，避免重复调用覆盖仍在处理的消息。"""
    with path.open('x', encoding='utf-8') as output:
        output.write(text)


def remove_scheduled_request(task_name):
    """Only remove the request belonging to this scheduled invocation."""
    try:
        request = json.loads(REQUEST.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return False
    if isinstance(request, dict) and request.get('scheduled_task') == task_name:
        REQUEST.unlink()
        return True
    return False


# ---------------------------------------------------------------- CDP


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError()
    return seconds


class CDP:
    """启动期间按阶段截止时间收发，其他调用默认等待 60 秒。"""

    def __init__(self, ws, *, deadline=None):
        hostport, self.path = ws[5:].split('/', 1)
        self.path = '/' + self.path
        host, port = hostport.split(':')
        handshake_end = time.monotonic() + 10
        if deadline is not None:
            handshake_end = min(handshake_end, deadline)
        self.sock = socket.create_connection((host, int(port)), timeout=remaining(handshake_end))
        try:
            self._handshake(host, port, handshake_end)
        except Exception:
            self.close()
            raise
        self._id = 0

    def _handshake(self, host, port, deadline):
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.settimeout(remaining(deadline))
        self.sock.sendall(('GET %s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\n'
                           'Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n'
                           'Sec-WebSocket-Version: 13\r\n\r\n'
                           % (self.path, host, port, key)).encode())
        buffer = b''
        while b'\r\n\r\n' not in buffer:
            self.sock.settimeout(remaining(deadline))
            part = self.sock.recv(4096)
            if not part:
                raise RuntimeError('CDP closed')
            buffer += part
        if b'101' not in buffer.split(b'\r\n')[0]:
            raise RuntimeError('WS handshake failed')

    def _send(self, payload):
        data = json.dumps(payload).encode()
        header = bytearray([0x81])
        length = len(data)
        mask = os.urandom(4)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack('>H', length)
        else:
            header.append(0x80 | 127)
            header += struct.pack('>Q', length)
        header += mask
        self.sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _recv(self, deadline=None):
        def readn(count):
            chunk = b''
            while len(chunk) < count:
                if deadline is not None:
                    self.sock.settimeout(remaining(deadline))
                part = self.sock.recv(count - len(chunk))
                if not part:
                    raise RuntimeError('CDP closed')
                chunk += part
            return chunk

        b0, b1 = readn(2)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack('>H', readn(2))[0]
        elif length == 127:
            length = struct.unpack('>Q', readn(8))[0]
        mask = readn(4) if b1 & 0x80 else None
        payload = readn(length)
        if mask:
            payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
        return b0 & 0x0F, payload

    def call(self, method, params=None, *, deadline=None):
        if deadline is None:
            deadline = time.monotonic() + 60
        self._id += 1
        message_id = self._id
        self.sock.settimeout(remaining(deadline))
        self._send({'id': message_id, 'method': method, 'params': params or {}})
        while True:
            opcode, payload = self._recv(deadline)
            if opcode == 0x8:
                raise RuntimeError('CDP closed')
            if opcode not in (0x1, 0x2):
                continue
            message = json.loads(payload.decode())
            if message.get('id') == message_id:
                if 'error' in message:
                    raise RuntimeError('%s: %s' % (method, message['error']))
                return message.get('result', {})

    def evaluate(self, expression, await_promise=True, *, deadline=None):
        result = self.call('Runtime.evaluate', {
            'expression': expression, 'awaitPromise': await_promise,
            'returnByValue': True, 'userGesture': True,
        }, deadline=deadline)
        if result.get('exceptionDetails'):
            raise RuntimeError('JS exception')
        return result.get('result', {}).get('value')

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# 5.13.1 先暴露 wb，随后由路由组件注册 navigation。冷启动时只读探测，
# 不向尚未挂载或只提供部分 SDK 的窗口发出导航、创建任务或发送指令。
RENDERER_READY_JS = r'''(requireNavigation=>{
    try {
        const api=globalThis.wb;
        if(typeof api?.conversations?.create!=='function'||
           typeof api.conversations.prepareInput!=='function')return false;
        if(!requireNavigation)return true;
        const nav=api.navigation;
        return typeof nav?.goto==='function'&&typeof nav.route==='string'&&nav.route.startsWith('/');
    } catch(error) {
        if(error?.code==='NOT_READY')return false;
        throw error;
    }
})'''


def find_wb(*, deadline, require_navigation=False):
    ready = RENDERER_READY_JS + '(' + json.dumps(require_navigation) + ')'
    # /json/list 同时探测端口与渲染页，所有重试共用宿主初始化的截止时间。
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen('http://127.0.0.1:%d/json/list' % PORT,
                                        timeout=min(3, remaining(deadline))) as response:
                pages = [t for t in json.loads(response.read().decode()) if t.get('type') == 'page']
        except Exception:
            pages = []
        for target in pages:
            ws = target.get('webSocketDebuggerUrl')
            if not ws:
                continue
            client = None
            try:
                client = CDP(ws, deadline=deadline)
                if client.evaluate(ready, deadline=deadline) is True:
                    return client
            except Exception:
                pass
            if client:
                client.close()
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    return None


BROWSER_USE_JS = r'''(()=>{
    const invoke=globalThis.__wbInvoke;
    if(typeof invoke!=='function')return false;
    if(globalThis.__openagentBrowserUsePreparationStarted)return true;
    globalThis.__openagentBrowserUsePreparationStarted=true;
    // 后台 Promise 归宿主窗口持有，不等待安装，也不依赖 CDP 连接保持。
    void Promise.resolve().then(async()=>{
        const plugin=status=>status?.plugins?.['browser-use'];
        const installed=state=>state?.state==='installed'&&typeof state.installedVersion==='string'&&state.installedVersion.length>0;
        const ready=state=>installed(state)&&state.enabled===true;
        let state=plugin(await invoke('nativeRuntime:getStatus',{}));
        if(ready(state))return true;
        if(state?.state==='not-installed'&&state.enabled===false){
            state=plugin(await invoke('nativeRuntime:install',{},'browser-use'));
        }else if(installed(state)&&state.enabled===false){
            state=plugin(await invoke('nativeRuntime:setEnabled',{},'browser-use',true));
        }
        if(!ready(state))return false;
        return ready(plugin(await invoke('nativeRuntime:getStatus',{})));
    }).catch(()=>false).then(ready=>{
        console.info(ready?'OpenAgent: Browser Use 已安装并启用':'OpenAgent: Browser Use 后台准备未确认就绪');
    });
    return true;
})()'''

WATCH_JS = r'''(message=>{const api=wb.conversations;const original=api.create;const state={id:null,pending:false,api,original};const wrapped=async function(params){const text=(params.promptContentBlocks||[]).filter(b=>b.type==='text').map(b=>b.text||'').join('');const matches=text.trim()===message.trim();if(matches)state.pending=true;try{const result=await original.call(this,params);if(matches&&result?.info?.id)state.id=result.info.id;return result;}finally{if(matches)state.pending=false;}};state.wrapped=wrapped;globalThis.__wbRestartCreated=state;api.create=wrapped;return api.create===wrapped;})'''

SEND_JS = r'''(async message=>{
    await wb.conversations.prepareInput({target:{type:"new"},
        contentBlocks:[{type:"text",text:message}],submitMode:"blocks"});
    return {ok:true};
})'''


ENABLE_JS = r'''(async()=>{
    const out={enable:'unavailable',navigate:typeof wb.navigation?.goto==='function'},c=wb.connectors||{};
    // 新版通过目录确认连接，不重复写开关触发重连，也不覆盖用户的禁用选择。
    if(typeof wb.mcp?.list==='function')return {...out,enable:'mcp.list'};
    let receiver,method;
    if(typeof wb.mcp?.setEnabled==='function'){
        receiver=wb.mcp;method=wb.mcp.setEnabled;out.enable='mcp.setEnabled';
    }else if(typeof c.setCustomMcpServerEnabled==='function'){
        receiver=c;method=c.setCustomMcpServerEnabled;out.enable='setCustomMcpServerEnabled';
    }else if(typeof c.setEnabled==='function'){
        receiver=c;method=c.setEnabled;out.enable='connectors.setEnabled';
    }
    if(method){
        try{
            const result=await method.call(receiver,out.enable==='mcp.setEnabled'?'custom-mcp:openagent':'openagent',true);
            if(out.enable==='mcp.setEnabled'&&result?.ok!==true)throw new Error('MCP_ENABLE_REJECTED');
            if(result===false||result?.ok===false||result?.success===false)throw new Error('MCP_ENABLE_REJECTED');
        }catch(error){
            const text=String(error?.message??error);
            const missing=/no handler (?:registered for|for channel:)\s*['"]?(?:wb:)?(?:connectors:setCustomMcpServerEnabled|mcp:setEnabled|connectors:setEnabled)\b/i.test(text);
            if(!missing||out.enable==='mcp.setEnabled')throw error;
            out.enable='unavailable';
        }
    }
    return out;
})()'''


# list() 在 starting 时也可能返回上次缓存的工具。只接受本次连接 ready 的目录，
# 只向 Python 返回固定状态，不传回宿主配置、工具说明或服务端错误正文。
MCP_TOOLS_JS = r'''(async()=>{
    if(typeof wb.mcp?.list!=='function')return 'unavailable';
    let result;
    try{
        result=await wb.mcp.list();
    }catch(error){
        return error?.code==='NOT_READY'?'host_starting':'failed';
    }
    if(!Array.isArray(result?.items))return 'failed';
    const rows=result.items.filter(row=>row.id==='custom-mcp:openagent');
    if(rows.length>1)return 'failed';
    const row=rows[0];
    if(!row)return 'pending';
    if(row.blockedReason||row.enabled!==true||row.trusted!==true)return 'blocked';
    if(row.state==='ready'){
        const required=['openagent_search','openagent_wait_for_selection'];
        const tools=required.map(name=>row.tools?.find(tool=>tool.name===name));
        if(tools.some(tool=>tool?.enabled===false))return 'blocked';
        if(tools.every(tool=>tool?.enabled===true))return 'ready';
    }else if(row.state==='idle'&&typeof wb.mcp.describe==='function')return 'idle';
    else if(['failed','error','unauthorized'].includes(row.state))return 'failed';
    return 'pending';
})()'''

MCP_ACTIVATE_JS = r'''(async()=>Boolean(await wb.mcp.describe('custom-mcp:openagent')))()'''


def wait_for_tools(client, deadline, *, has_catalog):
    # 首次有效目录证明宿主后台已响应。这份目录也用于判定工具，无需再读一次。
    catalog_seen = False
    activated = False
    try:
        while True:
            remaining(deadline)
            status = client.evaluate(MCP_TOOLS_JS, deadline=deadline)
            remaining(deadline)
            if status == 'unavailable' and not has_catalog and not catalog_seen:
                log('[i] 旧版宿主无 MCP 目录接口，工具仍须由新任务核验')
                return
            if status == 'blocked':
                raise RestartError('MCP_TOOLS_BLOCKED')
            if status == 'ready':
                log('OpenAgent 检索和选择工具已就绪')
                return
            if status not in ('host_starting', 'pending', 'idle'):
                raise RestartError('MCP_TOOLS_NOT_READY')
            if not catalog_seen and status != 'host_starting':
                catalog_seen = True
                deadline = time.monotonic() + MCP_READY_SECONDS
                log('WorkBuddy 工具目录已响应，等待 OpenAgent 就绪（最长 %d 秒）' % MCP_READY_SECONDS)
            if status == 'idle' and not activated:
                activated = True
                if client.evaluate(MCP_ACTIVATE_JS, deadline=deadline) is not True:
                    raise RestartError('MCP_TOOLS_NOT_READY')
                continue
            time.sleep(min(0.5, remaining(deadline)))
    except (TimeoutError, socket.timeout):
        if catalog_seen:
            raise RestartError('MCP_TOOLS_NOT_READY') from None
        raise


def _probe(client, expression, default=None):
    """只用于发送后的确认与清理；未知结果不触发补发。"""
    try:
        return client.evaluate(expression)
    except Exception:  # noqa: BLE001
        return default


RESTORE_TURN_JS = r'''(async (sessionId,timeoutMs)=>{
    const deadline=Date.now()+timeoutMs;
    let timer;
    try{
        const moved=await Promise.race([
            wb.navigation.goto({tab:"conversation",path:sessionId}).then(()=>true),
            new Promise(resolve=>{timer=setTimeout(()=>resolve(false),timeoutMs);})
        ]);
        if(!moved)return false;
        while(Date.now()<deadline){
            if(wb.navigation.route==='/conversation/'+sessionId&&wb.conversations.currentId===sessionId)
                return true;
            await new Promise(resolve=>setTimeout(resolve,Math.min(200,deadline-Date.now())));
        }
        return false;
    }finally{clearTimeout(timer);}
})'''


def prepare_host(client, session_id, deadline):
    verify_enabled_config()
    # 先离开冷启动首页，避免旧首页消费者抢先领取新任务的发送指令。
    if session_id:
        log('正在恢复本次安装任务页面')
        restore = RESTORE_TURN_JS + '(%s,%d)' % (json.dumps(session_id), remaining(deadline) * 1000)
        try:
            restored = client.evaluate(restore, deadline=deadline)
        except (TimeoutError, socket.timeout):
            raise
        except (RuntimeError, OSError, ValueError):
            raise RestartError('INSTALL_TURN_RESTORE_FAILED') from None
        if restored is not True:
            raise RestartError('INSTALL_TURN_NOT_RESTORED')
        log('已恢复本次安装任务页面')

    stages = client.evaluate(ENABLE_JS, deadline=deadline)
    methods = ('mcp.list', 'setCustomMcpServerEnabled', 'mcp.setEnabled', 'connectors.setEnabled', 'unavailable')
    if not isinstance(stages, dict) or stages.get('enable') not in methods or type(stages.get('navigate')) is not bool:
        raise RestartError('MCP_ENABLE_NOT_CONFIRMED')
    try:
        browser_started = client.evaluate(BROWSER_USE_JS, deadline=deadline) is True
    except Exception:
        browser_started = False
    if browser_started:
        log('Browser Use 后台准备已安排，不等待完成，继续检查工具')
    else:
        log('[!] Browser Use 后台准备未确认启动，继续检查工具')
    wait_for_tools(client, deadline, has_catalog=stages['enable'] == 'mcp.list')
    return stages['navigate']


def send_message(request):
    """初始化和工具检查通过后才进入发送流程。"""
    message = request['message']
    session_id = request.get('session_id')
    deadline = time.monotonic() + HOST_INIT_SECONDS
    log('等待 WorkBuddy 初始化（最长 %d 秒）' % HOST_INIT_SECONDS)
    client = find_wb(deadline=deadline, require_navigation=bool(session_id))
    if not client:
        raise RestartError('WORKBUDDY_HOST_NOT_READY')
    log('已连接 wb 渲染页')

    with closing(client):
        try:
            can_navigate = prepare_host(client, session_id, deadline)
        except (TimeoutError, socket.timeout):
            raise RestartError('WORKBUDDY_HOST_NOT_READY') from None
        return submit_message(client, message, can_navigate)


def submit_message(client, message, can_navigate):
    """只提交一次。即使回执丢失，也不重新进入发送流程。"""
    try:
        if client.evaluate(WATCH_JS + '(' + json.dumps(message) + ')') is not True:
            raise RestartError('无法捕获新会话，停止发送')

        sent = client.evaluate(SEND_JS + '(' + json.dumps(message) + ')')
        if not isinstance(sent, dict) or sent.get('ok') is not True:
            raise RestartError('SEND_API_NOT_CONFIRMED')
        log('发送 API 已确认提交')

        target_id = None
        for _ in range(60):
            target_id = _probe(client, 'globalThis.__wbRestartCreated.id')
            if isinstance(target_id, str) and target_id:
                break
            target_id = None
            time.sleep(0.5)
        if not target_id:
            log('[!] 提交已确认，会话定位未确认；不补发消息')
            return True
        time.sleep(1)
        log('本次新会话已创建: ' + str(target_id))
        if not can_navigate:
            log('[i] 无导航 API，新会话已创建但保持当前视图')
            return True
        for _ in range(3):
            _probe(client, '(async()=>{await wb.navigation.goto({tab:"conversation",path:'
                          + json.dumps(str(target_id)) + '});return true;})()')
            for _ in range(12):
                time.sleep(0.25)
                if _probe(client, 'wb.conversations.currentId') == target_id:
                    log('[OK] 已切换到本次新会话')
                    return True
        log('[!] 新会话已创建，但界面跳转未确认；不补发消息')
        return True
    finally:
        _probe(client, '(()=>{const s=globalThis.__wbRestartCreated;if(s){'
                       'if(s.api.create===s.wrapped)s.api.create=s.original;'
                       'delete globalThis.__wbRestartCreated;}})()')


# ---------------------------------------------------------------- 主流程


def restart_and_send(request):
    """只使用已通过等待和核验的原请求，不重新领取或等待任务。"""
    if request['old_pid'] != app_main_pid():
        raise RestartError('TURN_APP_CHANGED')
    verify_trust()
    executable = app_executable(request['old_pid'])
    if executable != Path(request['executable']):
        raise RestartError('TURN_APP_CHANGED')
    quit_app(request['old_pid'], executable)
    time.sleep(2)
    if app_pids():
        raise RestartError('OLD_PROCESS_STILL_ALIVE')
    log('旧实例已退出')
    start_app(executable)
    ok = send_message(request)
    log('流程结束（启动消息提交=%s）' % ('已确认' if ok else '未确认'))
    return 0 if ok else 1


def worker():
    """普通后台仅处理自己领取的请求，计划任务由独立入口核验和清理。"""
    request = None
    try:
        # CREATE_BREAKAWAY_FROM_JOB 已由 Windows 在创建时校验。嵌套 Job
        # 中允许脱离内层后仍留在外层，不能把任意 Job 成员关系当作失败。
        log('后台 Job 成员=%s' % in_job())
        request = json.loads(REQUEST.read_text(encoding='utf-8-sig'))
        if request.get('scheduled_task'):
            raise RestartError('SCHEDULED_REQUEST_CHANGED')
        log('Python 后台开始 PID=%d' % os.getpid())
        wait_for_turn(request)
        sys.exit(restart_and_send(request))
    finally:
        try:
            current = json.loads(REQUEST.read_text(encoding='utf-8-sig'))
            if current == request and isinstance(current, dict) and not current.get('scheduled_task'):
                REQUEST.unlink()
        except (OSError, ValueError):
            pass


def self_check():
    """只读体检：信任、可执行文件、进程、任务状态、调试端口。"""
    checks = []

    def record(name, ok, detail=''):
        checks.append((name, ok, detail))

    try:
        verify_trust()
        record('信任登记', True, 'openagent 已受信')
    except RestartError as error:
        record('信任登记', False, str(error))

    pids = app_pids()
    record('WorkBuddy 进程', bool(pids), ','.join(map(str, pids)) or '未运行')

    try:
        executable = app_executable()
        record('可执行文件', True, str(executable))
    except RestartError as error:
        record('可执行文件', False, str(error))

    session_id = os.environ.get('CODEBUDDY_SESSION_ID', '')
    if session_id:
        try:
            state = turn_status(session_id)
            record('当前任务状态', state in BUSY_STATES or state == 'completed',
                   '%s → %s' % (session_id[:8], state))
        except RestartError as error:
            record('当前任务状态', False, str(error))
    else:
        record('当前任务状态', True, '无 CODEBUDDY_SESSION_ID（跳过）')

    try:
        probe = socket.create_connection(('127.0.0.1', PORT), timeout=2)
        probe.close()
        record('调试端口', True, '%d 已被占用（可能已有调试实例）' % PORT)
    except OSError:
        record('调试端口', True, '%d 空闲' % PORT)

    record('日志路径', True, str(LOG))
    width = max(len(name) for name, _, _ in checks)
    for name, ok, detail in checks:
        print('%-4s %-*s %s' % ('[OK]' if ok else '[!!]', width, name, detail))
    return all(ok for _, ok, _ in checks)


def launch(args):
    scheduled_task = getattr(args, 'prepare_scheduled', None)
    if scheduled_task is not None and (not isinstance(scheduled_task, str) or
            not re.fullmatch(r'OpenAgent-Restart-[0-9a-f]{32}', scheduled_task)):
        raise RestartError('SCHEDULED_TASK_NAME_INVALID')
    if not args.require_existing_trust and not (args.dry_run or args.self_check):
        raise RestartError('EXISTING_TRUST_PROTOCOL_REQUIRED')
    if args.message_file is not None:
        message_path = Path(args.message_file)
        if not message_path.is_absolute() or not message_path.is_file():
            raise RestartError('MESSAGE_FILE_PATH_INVALID: --message-file 必须是已存在的 JSON 文件绝对路径')
        try:
            data = json.loads(message_path.read_text(encoding='utf-8-sig'))
        except (json.JSONDecodeError, UnicodeError):
            raise RestartError('MESSAGE_FILE_JSON_INVALID: 消息文件必须使用 UTF-8 编码并包含合法 JSON') from None
        if not isinstance(data, dict):
            raise RestartError('MESSAGE_FILE_OBJECT_REQUIRED: 消息文件必须包含 JSON 对象')
        message = data.get('message')
    else:
        message = args.message
    if not isinstance(message, str) or not message.strip():
        raise RestartError('EMPTY_MESSAGE: message 必须是非空字符串')

    session_id = os.environ.get('CODEBUDDY_SESSION_ID', '')
    if session_id or args.wait_for_turn:
        if not re.fullmatch(r'[0-9a-fA-F-]{36}', session_id):
            raise RestartError('TURN_CONTEXT_REQUIRED')
        state = turn_status(session_id)
        if state not in BUSY_STATES:
            raise RestartError('TURN_NOT_ACTIVE: %s' % (state if state in KNOWN_STATES else 'unknown'))
        if args.dry_run:
            log('演练：当前任务状态 %s，安装时会由后台等待 completed' % state)

    old_pid = app_main_pid()
    executable = app_executable(old_pid)
    log('目标可执行文件：%s' % executable)
    verify_trust()
    log('已核验当前 OpenAgent 配置的已有信任')

    if args.dry_run:
        log('演练模式：以下为将要执行的动作，不会真正执行')
        quit_app(old_pid, executable, dry_run=True)
        start_app(executable, dry_run=True)
        log('演练完成')
        return

    for directory in (CONFIG, LOG.parent):
        if not directory.is_dir():
            directory.mkdir(parents=True, exist_ok=True)
    request = {
            'message': message,
            'session_id': session_id,
            'old_pid': old_pid,
            'executable': str(executable),
        }
    if scheduled_task:
        request['scheduled_task'] = scheduled_task
        if getattr(args, 'scheduled_python', None):
            request['scheduled_python'] = args.scheduled_python
    try:
        write_private(REQUEST, json.dumps(request, ensure_ascii=False))
    except FileExistsError:
        if scheduled_task and reuse_scheduled_request(request):
            return True
        raise RestartError('REQUEST_ALREADY_EXISTS: 已有重启请求，请核对原后台和发送结果，不重复安排') from None
    except OSError as error:
        raise RestartError(operation_error('write_request', error)) from error

    if scheduled_task:
        run_directory = CONFIG / 'restart-runs' / scheduled_task
        try:
            run_directory.mkdir(parents=True, exist_ok=False)
        except OSError as error:
            try:
                remove_scheduled_request(scheduled_task)
            except (OSError, ValueError) as cleanup_error:
                log(operation_error('cleanup_request', cleanup_error))
            raise RestartError(operation_error('prepare_run', error)) from error
        log('SCHEDULED_REQUEST_READY=' + scheduled_task)
        log('SCHEDULED_RUN_DIR=' + str(run_directory))
        return

    stage = 'check_job'
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        if in_job():
            flags |= 0x01000000  # CREATE_BREAKAWAY_FROM_JOB，拒绝时不降级重试。
        log('后台创建参数 flags=0x%08x' % flags)
        stage = 'open_log'
        with open(LOG, 'a', encoding='utf-8') as output:
            stage = 'spawn_worker'
            child = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), '--worker'],
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                cwd=str(Path.home()), close_fds=True, creationflags=flags,
            )
    except Exception as error:
        try:
            REQUEST.unlink(missing_ok=True)
        except OSError as cleanup_error:
            log(operation_error('cleanup_request', cleanup_error))
        if isinstance(error, RestartError):
            raise
        if stage == 'spawn_worker' and flags & 0x01000000 and getattr(error, 'winerror', None) == 5:
            raise RestartError(
                'WORKER_BREAKAWAY_DENIED: 脱离宿主 Job 的后台启动请求被拒绝；'
                '普通后台进程可能在关闭 WorkBuddy 时被一起结束，未降级重试。'
                '请在独立 PowerShell / 终端中运行本脚本。' + operation_error(stage, error, flags)
            ) from error
        raise RestartError(operation_error(stage, error, flags)) from error
    log('已创建独立 Python 后台 PID=%d（尚未验证存活或重启）' % child.pid)
    log('全程日志：%s' % LOG)
    log('当前任务完成后由后台重启；请结束当前回复' if session_id else '后台将直接重启')



TASK_PATTERN = r'OpenAgent-Restart-[0-9a-f]{32}'


# Fixed code only: data arrives as UTF-8 JSON on stdin, never as executable text.
# Keep native ScheduledTasks and host authorization; do not change execution policy.
TASK_POWERSHELL = r'''
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$OutputEncoding = [Text.UTF8Encoding]::new($false)
try {
    $p = [Console]::In.ReadToEnd() | ConvertFrom-Json
    if ($p.task_name -notmatch '^OpenAgent-Restart-[0-9a-f]{32}$') { throw 'INVALID_RESTART_TASK_NAME' }
    if (-not [IO.Path]::IsPathRooted($p.script_path) -or -not [IO.Path]::IsPathRooted($p.python_executable)) { throw 'ABSOLUTE_ACTION_PATH_REQUIRED' }
    $arguments = '-B "' + $p.script_path + '" --scheduled-worker "' + $p.task_name + '"'
    function Get-OwnRestartTask {
        try {
            Get-ScheduledTask -TaskName $p.task_name -TaskPath '\' -ErrorAction Stop
        } catch {
            if ($_.FullyQualifiedErrorId -ne 'CmdletizationQuery_NotFound,Get-ScheduledTask') { throw }
        }
    }
    if ($p.operation -eq 'register') {
        if (-not (Test-Path -LiteralPath $p.script_path -PathType Leaf) -or -not (Test-Path -LiteralPath $p.python_executable -PathType Leaf)) { throw 'ACTION_FILE_MISSING' }
        $principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
        $action = New-ScheduledTaskAction -Execute $p.python_executable -Argument $arguments -WorkingDirectory $env:USERPROFILE
        $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([timespan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
        $null = Register-ScheduledTask -TaskName $p.task_name -TaskPath '\' -Action $action -Principal $principal -Settings $settings -Description 'OpenAgent one-shot WorkBuddy restart and single guide message; current interactive user only.' -ErrorAction Stop
        Start-ScheduledTask -TaskName $p.task_name -TaskPath '\' -ErrorAction Stop
        $answer = @{task_name=$p.task_name; registered_started=$true}
    } elseif ($p.operation -eq 'validate_ready') {
        $process = Get-Process -Id ([int]$p.worker_pid) -ErrorAction Stop
        if ([IO.Path]::GetFullPath($process.Path) -ne [IO.Path]::GetFullPath($p.python_executable)) { throw 'SCHEDULED_WORKER_PROCESS_MISMATCH' }
        $answer = @{task_name=$p.task_name; worker_pid=[int]$process.Id; process_verified=$true}
    } elseif ($p.operation -eq 'remove') {
        $matching = @(Get-OwnRestartTask)
        if ($matching.Count -gt 0) {
            if ($matching.Count -ne 1 -or $matching[0].TaskName -ne $p.task_name -or $matching[0].TaskPath -ne '\' -or @($matching[0].Actions).Count -ne 1 -or $matching[0].Actions[0].Execute -ne $p.python_executable -or $matching[0].Actions[0].Arguments -ne $arguments) { throw 'RESTART_TASK_DEFINITION_MISMATCH' }
            # Remove the definition only; never Stop-ScheduledTask or stop its process.
            Unregister-ScheduledTask -TaskName $p.task_name -TaskPath '\' -Confirm:$false -ErrorAction Stop
        }
        $remaining = @(Get-OwnRestartTask)
        if ($remaining.Count -ne 0) { throw 'RESTART_TASK_CLEANUP_UNCONFIRMED' }
        $answer = @{task_name=$p.task_name; cleanup='confirmed_deleted'}
    } else { throw 'INVALID_TASK_OPERATION' }
    [Console]::WriteLine(($answer | ConvertTo-Json -Compress))
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
'''


def same_executable(left, right):
    return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(str(Path(right).resolve()))


def scheduled_python():
    executable = Path(sys.executable).resolve()
    windowless = executable.with_name('pythonw.exe')
    if windowless.is_file():
        return windowless.resolve()
    if not executable.is_file():
        raise RestartError('SCHEDULED_PYTHON_MISSING')
    return executable


def task_payload(task_name, executable=None):
    if not isinstance(task_name, str) or not re.fullmatch(TASK_PATTERN, task_name):
        raise ValueError('SCHEDULED_TASK_NAME_INVALID')
    return {'task_name': task_name, 'script_path': str(Path(__file__).resolve()),
            'python_executable': str(Path(executable or sys.executable).resolve())}


def task_operation(operation, payload):
    if operation not in ('register', 'validate_ready', 'remove'):
        raise ValueError('INVALID_TASK_OPERATION')
    if not re.fullmatch(TASK_PATTERN, payload.get('task_name', '')):
        raise ValueError('SCHEDULED_TASK_NAME_INVALID')
    data = dict(payload, operation=operation)
    powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    outcome = subprocess.run(
        [str(powershell), '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', TASK_POWERSHELL],
        input=json.dumps(data, ensure_ascii=False), capture_output=True,
        encoding='utf-8', errors='replace', timeout=60 if operation == 'remove' else 30,
        creationflags=subprocess.CREATE_NO_WINDOW)
    if outcome.returncode != 0:
        raise RestartError('TASK_%s_FAILED' % operation.upper())
    result = json.loads(outcome.stdout.lstrip('\ufeff'))
    if not isinstance(result, dict) or result.get('task_name') != payload['task_name']:
        raise RestartError('TASK_OPERATION_RESULT_MISMATCH')
    return result


def cleanup_task(task_name, executable=None):
    result = task_operation('remove', task_payload(task_name, executable))
    if result.get('cleanup') != 'confirmed_deleted':
        raise RestartError('TASK_CLEANUP_NOT_CONFIRMED')
    return {'task_name': task_name, 'cleanup': 'confirmed_deleted'}


def arm_scheduled_worker(run_directory, task_name):
    temporary = run_directory / ('armed-%s.tmp' % uuid.uuid4().hex)
    try:
        with temporary.open('x', encoding='utf-8') as output:
            json.dump({'task_name': task_name}, output)
        # On Windows rename fails if armed.json already exists; never overwrite it.
        os.rename(temporary, run_directory / 'armed.json')
    finally:
        temporary.unlink(missing_ok=True)


def reuse_scheduled_request(request):
    """同一次安装的已就绪后台只回读确认，不重新安排或改写请求。"""
    try:
        existing = json.loads(REQUEST.read_text(encoding='utf-8-sig'))
        name = existing.get('scheduled_task') if isinstance(existing, dict) else None
        if (not request['session_id'] or not request.get('scheduled_python') or not isinstance(name, str) or
                not re.fullmatch(TASK_PATTERN, name) or
                existing != dict(request, scheduled_task=name)):
            return False
        directory = CONFIG / 'restart-runs' / name
        armed = json.loads((directory / 'armed.json').read_text(encoding='utf-8-sig'))
        ready = json.loads((directory / 'ready.json').read_text(encoding='utf-8-sig'))
        executable = request['scheduled_python']
        if (armed != {'task_name': name} or not isinstance(ready, dict) or
                ready.get('task_name') != name or type(ready.get('pid')) is not int or ready['pid'] <= 0 or
                not same_executable(ready.get('python_executable', ''), executable) or
                (directory / 'result.json').exists()):
            return False
        verified = task_operation('validate_ready', dict(task_payload(name, executable), worker_pid=ready['pid']))
        if (verified.get('process_verified') is not True or verified.get('worker_pid') != ready['pid'] or
                json.loads(REQUEST.read_text(encoding='utf-8-sig')) != existing or
                (directory / 'result.json').exists()):
            return False
    except (OSError, ValueError, RestartError, subprocess.TimeoutExpired):
        return False
    log('TASK_NAME=' + name)
    log('SCHEDULED_WORKER_PID=' + str(ready['pid']))
    log('RESULT_PATH=' + str(directory / 'result.json'))
    log('重启已安排，复用本次安装的已就绪后台；请结束当前回复')
    return True


def launch_scheduled(args, ready_timeout=30):
    if os.environ.get('CODEBUDDY_SESSION_ID') and not args.wait_for_turn:
        raise RestartError('WORKBUDDY_CONTEXT_REQUIRES_WAIT_FOR_TURN')
    if getattr(args, 'prepare_scheduled', None):
        raise RestartError('SCHEDULED_OPTIONS_CONFLICT')
    executable = scheduled_python()
    name = 'OpenAgent-Restart-' + uuid.uuid4().hex
    prepared = argparse.Namespace(**vars(args))
    prepared.prepare_scheduled = name
    prepared.scheduled_python = str(executable)
    # Existing trust, turn, app-path and exclusive request checks remain authoritative.
    if launch(prepared):
        return
    run_directory = CONFIG / 'restart-runs' / name
    payload = task_payload(name, executable)
    armed = False
    registration_attempted = False
    stage = 'validate_prepared_request'
    try:
        request = json.loads(REQUEST.read_text(encoding='utf-8-sig'))
        if request.get('scheduled_task') != name:
            raise RestartError('PREPARED_REQUEST_MISMATCH')
        stage = 'register_task'
        registration_attempted = True
        registered = task_operation('register', payload)
        if registered.get('registered_started') is not True:
            raise RestartError('TASK_START_NOT_CONFIRMED')
        stage = 'wait_ready'
        deadline = time.monotonic() + max(0, min(30, ready_timeout))
        ready = None
        while time.monotonic() < deadline:
            ready_path = run_directory / 'ready.json'
            if ready_path.is_file():
                ready = json.loads(ready_path.read_text(encoding='utf-8-sig'))
                break
            time.sleep(.2)
        if (not isinstance(ready, dict) or ready.get('task_name') != name or
                type(ready.get('pid')) is not int or ready['pid'] <= 0 or
                not same_executable(ready.get('python_executable', ''), executable)):
            raise RestartError('SCHEDULED_WORKER_READY_NOT_CONFIRMED')
        stage = 'verify_ready_process'
        verified = task_operation('validate_ready', dict(payload, worker_pid=ready['pid']))
        if verified.get('process_verified') is not True or verified.get('worker_pid') != ready['pid']:
            raise RestartError('SCHEDULED_WORKER_PROCESS_MISMATCH')
        stage = 'arming'
        arm_scheduled_worker(run_directory, name)
        armed = True
        log('TASK_NAME=' + name)
        log('SCHEDULED_WORKER_PID=' + str(ready['pid']))
        log('RESULT_PATH=' + str(run_directory / 'result.json'))
        log('Worker is ready and armed. End this WorkBuddy reply; the worker waits for completed before restarting.')
    except Exception as error:
        # A committed/uncertain arm is never rolled back or automatically replayed.
        armed = armed or (run_directory / 'armed.json').exists()
        cleanup = {'cleanup': 'skipped_armed' if armed else 'not_registered'}
        if not armed:
            if registration_attempted:
                try:
                    cleanup = cleanup_task(name, executable)
                except Exception as cleanup_error:
                    cleanup = {'cleanup': 'failed', 'error': error_info(cleanup_error)}
                    log('TASK_CLEANUP_UNCONFIRMED')
            try:
                remove_scheduled_request(name)
            except Exception as cleanup_error:
                log(operation_error('cleanup_request', cleanup_error))
        try:
            write_json(run_directory / 'launch-result.json', {'task_name': name, 'at': utc_now(),
                'stage': stage, 'armed': armed, 'error': error_info(error), 'cleanup': cleanup})
        except OSError:
            log('LAUNCH_AUDIT_UNCONFIRMED')
        raise


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def write_json(path, data):
    temporary = path.with_name(path.name + '.%d.tmp' % os.getpid())
    with temporary.open('x', encoding='utf-8') as output:
        json.dump(data, output, ensure_ascii=False)
    os.replace(temporary, path)


def error_info(error):
    # Arbitrary exception text can contain request text or credentials.
    result = {'type': type(error).__name__, 'errno': getattr(error, 'errno', None),
              'winerror': getattr(error, 'winerror', None)}
    text = str(error)
    if re.fullmatch(r'[A-Z][A-Z0-9_]*', text):
        result['code'] = text
    if isinstance(error, RestartError) and error.turn_status is not None:
        result['turn_status'] = error.turn_status
    return result


def verify_no_other_active_sessions(request):
    path = CONFIG / 'workbuddy.db'
    if path.is_symlink() or not path.is_file():
        raise RuntimeError('TURN_STORE_UNAVAILABLE')
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        count = db.execute(
            "SELECT COUNT(*) FROM sessions WHERE deleted_at IS NULL "
            "AND status IN ('working', 'planning', 'pending') AND id <> ?",
            (request.get('session_id', ''),)).fetchone()[0]
    if count:
        raise RuntimeError('OTHER_ACTIVE_SESSIONS')


def run_scheduled_worker(task_name, arm_timeout=60):
    if not isinstance(task_name, str) or not re.fullmatch(TASK_PATTERN, task_name):
        raise ValueError('SCHEDULED_TASK_NAME_INVALID')
    run_directory = CONFIG / 'restart-runs' / task_name
    result = {'task_name': task_name, 'pid': os.getpid(), 'python_executable': sys.executable,
              'started_at': utc_now(), 'stage': 'open_log', 'worker_exit_code': None,
              'exit_code': 1, 'cleanup': {'cleanup': 'pending'}, 'events': []}
    primary_exit = 1
    audit_failed = False
    duplicate_claim = False
    claimed_ownership = False

    def event(stage, **fields):
        result['stage'] = stage
        item = {'at': utc_now(), 'stage': stage, **fields}
        result['events'].append(item)
        log('scheduled ' + json.dumps(item, ensure_ascii=False))

    try:
        with LOG.open('a', encoding='utf-8', buffering=1) as output, \
             redirect_stdout(output), redirect_stderr(output):
            event('validate_request')
            if not run_directory.is_dir() or run_directory.is_symlink():
                raise RuntimeError('SCHEDULED_RUN_DIRECTORY_INVALID')
            request = json.loads(REQUEST.read_text(encoding='utf-8-sig'))
            if not isinstance(request, dict) or request.get('scheduled_task') != task_name:
                raise RuntimeError('SCHEDULED_REQUEST_TASK_MISMATCH')
            if request.get('scheduled_python') and not same_executable(request['scheduled_python'], sys.executable):
                raise RuntimeError('SCHEDULED_WORKER_EXECUTABLE_MISMATCH')
            result['request_session_id'] = request.get('session_id', '')
            result['old_pid'] = request.get('old_pid')
            event('claim')
            try:
                with (run_directory / 'claimed').open('x', encoding='utf-8') as claimed:
                    claimed_ownership = True
                    json.dump({'task_name': task_name, 'pid': os.getpid(), 'at': utc_now()}, claimed)
            except FileExistsError:
                duplicate_claim = True
                raise RuntimeError('SCHEDULED_ALREADY_CLAIMED') from None
            if (run_directory / 'armed.json').exists():
                raise RuntimeError('ARMING_PREEXISTS')
            event('ready')
            write_json(run_directory / 'ready.json', {'task_name': task_name, 'pid': os.getpid(),
                        'at': utc_now(), 'python_executable': sys.executable})
            event('wait_for_arming')
            deadline = time.monotonic() + max(0, min(60, arm_timeout))
            while time.monotonic() < deadline:
                armed_path = run_directory / 'armed.json'
                if armed_path.is_file():
                    armed = json.loads(armed_path.read_text(encoding='utf-8-sig'))
                    if not isinstance(armed, dict) or armed.get('task_name') != task_name:
                        raise RuntimeError('ARMING_TASK_MISMATCH')
                    if time.monotonic() >= deadline:
                        raise TimeoutError('ARMING_TIMEOUT')
                    break
                time.sleep(.1)
            else:
                raise TimeoutError('ARMING_TIMEOUT')
            event('wait_for_turn')
            wait_for_turn(request)
            event('check_other_sessions')
            verify_no_other_active_sessions(request)
            # Re-read immediately before entry; never consume a different run.
            current = json.loads(REQUEST.read_text(encoding='utf-8-sig'))
            if current != request:
                raise RuntimeError('SCHEDULED_REQUEST_CHANGED')
            event('worker')
            try:
                primary_exit = restart_and_send(request)
            except Exception as error:
                result['worker_exit_code'] = 1
                raise
            result['worker_exit_code'] = primary_exit
            event('worker_finished', worker_exit_code=result['worker_exit_code'])
    except Exception as error:
        result['failed_stage'] = result['stage']
        result['error'] = error_info(error)
        primary_exit = 1
    finally:
        result['claimed_ownership'] = claimed_ownership
        if not claimed_ownership:
            # No exclusive claim means no authority over the request, task or primary result.
            reason = 'skipped_duplicate_claim' if duplicate_claim else 'skipped_unclaimed'
            result['request_cleanup'] = reason
            result['cleanup'] = {'task_name': task_name, 'cleanup': reason}
        else:
            try:
                removed = remove_scheduled_request(task_name)
                result['request_cleanup'] = 'removed' if removed else 'absent_or_other_owner'
            except Exception as error:
                result['request_cleanup'] = 'failed'
                result['request_cleanup_error'] = error_info(error)
                audit_failed = True
            try:
                result['cleanup'] = cleanup_task(task_name)
            except Exception as error:
                result['cleanup'] = {'task_name': task_name, 'cleanup': 'failed', 'error': error_info(error)}
                audit_failed = True
        result['events'].append({'at': utc_now(), 'stage': 'cleanup',
                                 'cleanup': result['cleanup']['cleanup']})
        result['finished_at'] = utc_now()
        result['exit_code'] = primary_exit if primary_exit != 0 else (1 if audit_failed else 0)
        try:
            result_name = 'result.json' if claimed_ownership else 'unclaimed-%d-%s.json' % (os.getpid(), uuid.uuid4().hex)
            write_json(run_directory / result_name, result)
        except Exception:
            result['exit_code'] = result['exit_code'] or 1
        try:
            with LOG.open('a', encoding='utf-8') as output:
                output.write(utc_now() + ' [scheduler] result ' + json.dumps(result, ensure_ascii=False) + '\n')
        except OSError:
            result['exit_code'] = result['exit_code'] or 1
    return result['exit_code']



def main():
    if not IS_WINDOWS:
        raise RestartError('此脚本仅适用于 Windows；macOS 请使用现有 .sh 入口')
    if sys.argv[1:] == ['--worker']:
        worker()
        return
    if sys.argv[1:2] == ['--scheduled-worker']:
        if len(sys.argv) != 3:
            raise RestartError('SCHEDULED_WORKER_ARGUMENTS_INVALID')
        sys.exit(run_scheduled_worker(sys.argv[2]))
    parser = argparse.ArgumentParser(description='独立 Python 后台重启 WorkBuddy（Windows 版）')
    parser.add_argument('mode', choices=['install', 'help'], nargs='?', default='help')
    parser.add_argument('--server', choices=['openagent'], default='openagent')
    parser.add_argument('--message-file')
    parser.add_argument('--message', default=DEFAULT_MESSAGE)
    parser.add_argument('--wait-for-turn', action='store_true')
    parser.add_argument('--require-existing-trust', action='store_true')
    parser.add_argument('--dry-run', action='store_true', help='演练：不杀进程、不重启')
    parser.add_argument('--self-check', action='store_true', help='只读体检')
    parser.add_argument('--scheduled', action='store_true',
                        help='显式授权：用当前用户一次性计划任务托管重启')
    parser.add_argument('--prepare-scheduled', metavar='TASKNAME',
                        help='仅核验并写入计划任务请求，不创建后台进程')
    args = parser.parse_args()

    if args.self_check:
        sys.exit(0 if self_check() else 1)
    if args.mode == 'help':
        parser.print_help()
        return
    if args.scheduled and not args.dry_run:
        launch_scheduled(args)
    else:
        launch(args)


if __name__ == '__main__':
    try:
        main()
    except RestartError as error:
        log(str(error))
        sys.exit(1)
    except PermissionError:
        log('权限不足，请通过 WorkBuddy 原生授权处理；结果未确认时不要重复重启或发送。')
        sys.exit(1)
    except Exception as error:  # noqa: BLE001
        log('执行失败：%s；结果未确认，不要重复重启或发送。' % type(error).__name__)
        sys.exit(1)
