#!/bin/sh
# 保留安装入口；后台为独立 Python 进程，不注册 LaunchAgent。
set -eu
export WB_RESTART_SOURCE="$0"
# Python 从 here-doc 读取源码；单次安装后台另用 fd 3 接收父进程的交接。
if [ "${1-}" = "--install-worker" ]; then exec 3<&0; fi
exec python3 - "$@" <<'WB_RESTART_PY'
"""WorkBuddy 独立 Python 后台：等待完成、退出、重启并投递草稿或执行原 CDP 流程。"""
import argparse,base64,hashlib,json,os,plistlib,re,signal,socket,sqlite3,struct,subprocess,sys,time,urllib.request
from contextlib import closing,redirect_stdout
from pathlib import Path

CONFIG=Path.home()/'.workbuddy'
APP=Path('/Applications/WorkBuddy.app')
BUNDLE='com.tencent.workbuddy.mac'
WORKER=CONFIG/'wb-relaunch.py'
REQUEST=CONFIG/'wb-relaunch-message.json'
LOG=CONFIG/'logs/wb-relaunch.log'
PORT=9222
DEFAULT_MESSAGE='OpenAgent 已安装，打开新用户引导'

GUIDE_MESSAGES=(DEFAULT_MESSAGE,'OpenAgent is installed. Open the new-user guide.')

class RestartError(Exception):pass

def log(message):
    print(time.strftime('%H:%M:%S')+' [install] '+message,flush=True)

def write_private(path,text):
    """请求与后台源文件私有保存，消息正文仅在请求 JSON 中。"""
    with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600),'w',encoding='utf-8') as f:f.write(text)
    path.chmod(0o600)

def app_pids():
    result=subprocess.run(['/usr/bin/lsappinfo','list'],capture_output=True,text=True,check=True)
    blocks=re.split(r'(?m)^\s*\d+\)\s+"',result.stdout)
    return [int(pid) for block in blocks if 'bundleID="'+BUNDLE+'"' in block for pid in re.findall(r'pid = (\d+)',block)]

def alive(pid):
    try:os.kill(pid,0);return True
    except ProcessLookupError:return False

def related_pids():
    result=subprocess.run(['/bin/ps','-eo','pid,command'],capture_output=True,text=True,check=True)
    pids=set(app_pids())
    for line in result.stdout.splitlines():
        match=re.match(r'\s*(\d+)\s+(.*)',line)
        if match and re.search(r'WorkBuddy\.app|WorkBuddy Helper|codebuddy-headless',match[2]):pids.add(int(match[1]))
    return pids-{os.getpid()}

def quit_app():
    """沿用参考脚本匹配范围及 SIGKILL；后台自身不在应用进程匹配中。"""
    pids=related_pids()
    log('SIGKILL WorkBuddy 相关进程：'+','.join(str(p) for p in sorted(pids)))
    for pid in pids:
        try:os.kill(pid,signal.SIGKILL)
        except ProcessLookupError:pass
    for _ in range(16):
        if not any(alive(p) for p in related_pids()):return
        time.sleep(.5)
    for pid in related_pids():
        try:os.kill(pid,signal.SIGKILL)
        except ProcessLookupError:pass

def verify_session(sid,*,require_idle=False):
    """保留已删除、已归档会话的退出保护；轮次终态另从宿主记录读取。"""
    path=CONFIG/'workbuddy.db'
    if path.is_symlink() or not path.is_file():raise RestartError('TURN_STORE_UNAVAILABLE')
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
            row=db.execute("SELECT status FROM sessions WHERE id=? AND deleted_at IS NULL AND status!='archived'",(sid,)).fetchone()
    except sqlite3.Error:raise RestartError('TURN_STORE_UNAVAILABLE') from None
    if not row:raise RestartError('TURN_NOT_FOUND')
    if require_idle and row[0] not in ('active','completed'):raise RestartError('TURN_CHANGED')

def turn_file(sid):
    if not re.fullmatch(r'[0-9a-f-]{36}',sid):raise RestartError('TURN_CONTEXT_REQUIRED')
    verify_session(sid)
    projects=CONFIG/'projects'
    files=list(projects.glob('*/'+sid+'.jsonl'))
    if len(files)!=1:raise RestartError('TURN_STORE_UNAVAILABLE')
    path=files[0]
    if path.is_symlink() or path.parent.is_symlink() or projects.is_symlink() or not path.is_file():
        raise RestartError('TURN_STORE_UNAVAILABLE')
    return path

def read_turn(stream,sid,request_id='',reason=None,*,install=None):
    """核对用户轮次；前台安装还跟踪登录完成通知。半行留给下次读取。"""
    while True:
        offset=stream.tell()
        line=stream.readline()
        if not line:return request_id,reason,True
        if not line.endswith(b'\n'):
            stream.seek(offset)
            return request_id,reason,False
        try:
            row=json.loads(line)
        except ValueError:
            raise RestartError('TURN_STORE_UNAVAILABLE') from None
        if not isinstance(row,dict):raise RestartError('TURN_STORE_UNAVAILABLE')
        kind=row.get('type')
        meta=row.get('providerData') or {}
        rid=meta.get('conversationRequestId')
        if kind=='message' and row.get('role')=='user' and row.get('sessionId')==sid:
            if meta.get('startsNewUserRequest') is True:
                if install is not None:install.clear()
                request_id=rid
                if not isinstance(request_id,str) or not request_id:raise RestartError('TURN_CONTEXT_REQUIRED')
                reason=None
            elif install is not None and meta.get('backgroundTaskNotification') is True and meta.get('isMeta') is True:
                # 登录在后台完成时，宿主把后续安装放在独立通知轮次。
                body=''.join(b.get('text','') for b in row.get('content',[]) if b.get('type') in ('input_text','text'))
                match=re.search(r'<tool-use-id>\s*([^<\s]+)\s*</tool-use-id>',body)
                if (reason=='end_turn' and match and match[1]==install.get('login') and
                        '<status>completed</status>' in body and isinstance(rid,str) and rid and rid!=request_id):
                    install.clear()
                    install['notice']=rid
                    request_id,reason=rid,None
                else:
                    # 后续用户轮次可重新开始；不允许无关通知接管当前安装。
                    install.clear()
                    reason='unrelated_notification'
        elif kind=='acp-terminal-state' and request_id and row.get('requestId')==request_id:
            reason='error' if row.get('error') is not None else row.get('stopReason') or 'unknown'
        elif install is not None and request_id and reason is None:
            if (kind=='function_call' and row.get('name')=='Bash' and row.get('sessionId')==sid
                    and rid==request_id and not install.get('notice') and 'SIGN_IN_OPENED' in row.get('arguments','')):
                args=json.loads(row['arguments'])
                if args.get('run_in_background') is True and 'https://openagent.org/owner-oauth/authorize?' in args.get('command',''):
                    install['login']=row.get('callId')
            elif install.get('notice')==request_id:
                if (kind=='message' and row.get('sessionId')==sid and row.get('role')=='assistant'
                        and rid==request_id and row.get('status')=='completed'):
                    install['answer']=row.get('id')
                elif kind=='context-usage' and row.get('parentId') and row['parentId']==install.get('answer'):
                    reason='end_turn'

def wait_for_turn(request,*,deadline=None):
    sid=request['session_id']
    if not sid:return
    expected=os.environ.get('WB_RESTART_TURN_ID')
    if not expected:raise RestartError('TURN_CONTEXT_REQUIRED')
    log('等待当前任务 completed')
    path=turn_file(sid)
    install={} if request.get('foreground_handoff') else None
    with path.open('rb') as stream:
        request_id,reason='',None
        while deadline is None or time.monotonic()<deadline:
            if request['old_pid'] not in app_pids():raise RestartError('TURN_APP_CHANGED')
            verify_session(sid)
            info=path.stat()
            if not os.path.samestat(info,os.fstat(stream.fileno())) or info.st_size<stream.tell():
                raise RestartError('TURN_STORE_UNAVAILABLE')
            request_id,reason,complete_line=read_turn(stream,sid,request_id,reason,install=install)
            if request_id!=expected:raise RestartError('TURN_CHANGED')
            if reason is not None and complete_line:
                if reason=='end_turn':return path,info
                raise RestartError('TURN_NOT_COMPLETED')
            time.sleep(1)
    raise RestartError('TURN_NOT_COMPLETED')

def app_executable():
    with (APP/'Contents/Info.plist').open('rb') as f:name=plistlib.load(f)['CFBundleExecutable']
    exe=APP/'Contents/MacOS'/name
    if not exe.is_file() or not os.access(exe,os.X_OK):raise RestartError('APP_EXECUTABLE_UNAVAILABLE')
    return exe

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


def read_trust_file(path, stage):
    try:
        if CONFIG.is_symlink() or path.is_symlink():
            raise RestartError('TRUST_FILE_SYMLINK：'+stage+' '+path.name)
        return path.read_bytes()
    except OSError as error:
        raise RestartError(f'TRUST_NOT_VERIFIED / TRUST_READ_FAILED：{stage} {path.name}（{type(error).__name__}）') from None


def verify_trust():
    """只读核验当前 OpenAgent 配置对应的信任，不补授信任或读取凭据。"""
    path, mcp = CONFIG / 'mcp-approvals.json', CONFIG / 'mcp.json'
    before = read_trust_file(mcp, '首次读取')
    try:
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
    except (ValueError, KeyError, TypeError, AttributeError):
        raise RestartError('TRUST_NOT_VERIFIED / TRUST_CONFIG_INVALID：mcp.json 中的 OpenAgent 配置无效') from None
    raw = read_trust_file(path, '读取信任记录')
    try:
        data = json.loads(raw.decode('utf-8-sig'))
        if not isinstance(data, dict):raise ValueError()
    except ValueError:
        raise RestartError('TRUST_NOT_VERIFIED / TRUST_RECORD_INVALID：mcp-approvals.json 格式无效') from None
    if read_trust_file(mcp, '再次读取') != before:
        raise RestartError('TRUST_NOT_VERIFIED / TRUST_CONFIG_CHANGED：核验期间 mcp.json 内容发生变化')
    stamp = data.get(key)
    if type(stamp) is not int or stamp <= 0:
        raise RestartError('TRUST_NOT_VERIFIED / TRUST_RECORD_MISMATCH：mcp-approvals.json 缺少当前配置的有效信任记录')


def start_app(executable):
    """直接启动二进制并显式传调试变量，不经 open 或用户 LaunchAgent。"""
    env={**os.environ,'WORKBUDDY_REMOTE_DEBUGGING_PORT':str(PORT)}
    # 任务进程可将 Electron 当 Node 运行；GUI 启动不能继承该模式或脚本注入参数。
    for key in ('ELECTRON_RUN_AS_NODE','NODE_OPTIONS','NODE_REPL_EXTERNAL_MODULE'):
        env.pop(key,None)
    log('GUI 启动环境已清理 Node 模式变量')
    child=subprocess.Popen([str(executable)],env=env,cwd=str(Path.home()),stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                           start_new_session=True,close_fds=True)
    log('直接启动 WorkBuddy PID='+str(child.pid)+'，调试端口='+str(PORT))
    return child

class CDP:
    """标准库实现本机 CDP 通信；保留 60 秒等待及原有错误语义。"""
    def __init__(self,ws):
        hostport,self.path=ws[5:].split('/',1);self.path='/'+self.path
        h,p=hostport.split(':');self.sock=socket.create_connection((h,int(p)),timeout=10)
        key=base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(('GET %s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n'%(self.path,h,p,key)).encode())
        buf=b''
        while b'\r\n\r\n' not in buf: buf+=self.sock.recv(4096)
        if b'101' not in buf.split(b'\r\n')[0]: raise RuntimeError('WS handshake failed')
        self._id=0
    def _send(self,o):
        d=json.dumps(o).encode();h=bytearray([0x81]);n=len(d);m=os.urandom(4)
        if n<126:h.append(0x80|n)
        elif n<65536:h.append(0x80|126);h+=struct.pack('>H',n)
        else:h.append(0x80|127);h+=struct.pack('>Q',n)
        h+=m;self.sock.sendall(bytes(h)+bytes(b^m[i%4] for i,b in enumerate(d)))
    def _recv(self):
        def rn(n):
            b=b''
            while len(b)<n:
                c=self.sock.recv(n-len(b))
                if not c:raise RuntimeError('CDP closed')
                b+=c
            return b
        b0,b1=rn(2);ln=b1&0x7F
        if ln==126:ln=struct.unpack('>H',rn(2))[0]
        elif ln==127:ln=struct.unpack('>Q',rn(8))[0]
        pl=rn(ln)
        if b1&0x80:mm=pl[:4];pl=bytes(c^mm[i%4] for i,c in enumerate(pl[4:]))
        return b0&0x0F,pl
    def call(self,method,params=None,timeout=60):
        self._id+=1;mid=self._id;self._send({'id':mid,'method':method,'params':params or {}})
        self.sock.settimeout(timeout)
        while True:
            op,pl=self._recv()
            if op==0x8:raise RuntimeError('CDP closed')
            if op not in (0x1,0x2):continue
            m=json.loads(pl.decode())
            if m.get('id')==mid:
                if 'error' in m:raise RuntimeError('%s: %s'%(method,m['error']))
                return m.get('result',{})
    def evaluate(self,expr,await_promise=True):
        r=self.call('Runtime.evaluate',{'expression':expr,'awaitPromise':await_promise,'returnByValue':True,'userGesture':True})
        if r.get('exceptionDetails'):raise RuntimeError('JS exception')
        return r.get('result',{}).get('value')
    def close(self):
        try:self.sock.close()
        except:pass

def find_wb():
    for _ in range(80):
        try:
            with urllib.request.urlopen('http://127.0.0.1:%d/json/list'%PORT,timeout=3) as r:
                pages=[t for t in json.loads(r.read().decode()) if t.get('type')=='page']
        except:pages=[]
        for t in pages:
            ws=t.get('webSocketDebuggerUrl')
            if not ws:continue
            try:
                c=CDP(ws)
                if c.evaluate('typeof globalThis.wb')=='object':return c
                c.close()
            except:pass
        time.sleep(0.5)
    return None

RESTORE_TURN_JS = r'''(async sessionId=>{
    const deadline=Date.now()+45000;
    let timer;
    try{
        const moved=await Promise.race([
            wb.navigation.goto({tab:"conversation",path:sessionId}).then(()=>true),
            new Promise(resolve=>{timer=setTimeout(()=>resolve(false),45000);})
        ]);
        if(!moved)return false;
        while(Date.now()<deadline){
            if(wb.navigation.route==='/conversation/'+sessionId&&wb.conversations.currentId===sessionId)
                return true;
            await new Promise(resolve=>setTimeout(resolve,200));
        }
        return false;
    }finally{clearTimeout(timer);}
})'''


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

def send_message(request):
    """通过输入状态和发送 API 提交一次消息，确认创建后导航；未知结果不补发。"""
    message=request['message']
    log('等待 CDP 端口 %d …'%PORT)
    for i in range(80):
        try:
            s=socket.create_connection(('127.0.0.1',PORT),timeout=2);s.close()
            log('TCP 端口已连通');break
        except:time.sleep(0.5)
    else:
        log('[!] CDP 端口 40 秒超时');sys.exit(1)
    log('查找 wb 渲染页 …')
    c=find_wb()
    if not c:
        log('[!] 未找到 wb 渲染页');sys.exit(1)
    log('已连接 wb 渲染页')

    try:
        try:
            browser_started=c.evaluate(BROWSER_USE_JS) is True
        except Exception:
            browser_started=False
        if browser_started:log('Browser Use 后台准备已安排，不等待完成，继续发送启动消息')
        else:log('[!] Browser Use 后台准备未确认启动，继续发送启动消息')
        # 先离开冷启动首页，避免旧首页消费者抢先领取新任务的发送指令。
        if request.get('session_id'):
            if c.evaluate(RESTORE_TURN_JS+'('+json.dumps(request['session_id'])+')') is not True:
                raise RestartError('INSTALL_TURN_NOT_RESTORED')
            log('已恢复本次安装任务页面')

        # 临时捕获本次输入对应的创建结果，不依赖列表顺序或历史标题。
        WATCH_JS=r'''(message=>{const api=wb.conversations;const original=api.create;const state={id:null,pending:false,api,original};const wrapped=async function(params){const text=(params.promptContentBlocks||[]).filter(b=>b.type==='text').map(b=>b.text||'').join('');const matches=text.trim()===message.trim();if(matches)state.pending=true;try{const result=await original.call(this,params);if(matches&&result?.info?.id)state.id=result.info.id;return result;}finally{if(matches)state.pending=false;}};state.wrapped=wrapped;globalThis.__wbRestartCreated=state;api.create=wrapped;return api.create===wrapped;})'''
        if not c.evaluate(WATCH_JS+'('+json.dumps(message)+')'):
            raise RestartError('无法捕获新会话，停止发送')
        # 公开提交入口等待当前首页应用输入并完成一次发送；由宿主校验模型、权限和草稿。
        SEND_JS = r'''(async message=>{
    let server;
    try{
        const {items}=await wb.mcp.list();
        server=items.find(item=>item.id==='custom-mcp:openagent'&&item.origin?.kind==='user');
    }catch{return {authorized:false};}
    if(server?.trusted!==true||server.enabled!==true)return {authorized:false};
    await wb.conversations.prepareInput({target:{type:"new"},
        contentBlocks:[{type:"text",text:message}],submitMode:"blocks"});
    return {ok:true};
})'''
        sent=c.evaluate(SEND_JS+'('+json.dumps(message)+')')
        if sent and sent.get('authorized') is False:
            raise RestartError('MCP_AUTH_NOT_CONFIRMED：WorkBuddy 未确认 OpenAgent 已获授权并启用，引导消息未发送。')
        if not sent or not sent.get('ok'):
            raise RestartError('SEND_API_NOT_CONFIRMED')
        log('发送 API 已确认提交')

        # 创建确认与导航独立于编辑器占位文本；发送结果不明时不补发。
        target_id=None
        for _ in range(60):
            target_id=c.evaluate('globalThis.__wbRestartCreated.id')
            if target_id:break
            time.sleep(0.5)
        if not target_id:
            log('[!] 提交已确认，会话定位未确认；不补发消息')
            return
        time.sleep(1)  # 让首页完成启动消息交接，再切换视图。
        log('本次新会话已创建: '+target_id)
        for _ in range(3):
            c.evaluate('(async()=>{await wb.navigation.goto({tab:"conversation",path:'+json.dumps(target_id)+'});return true;})()')
            for _ in range(12):
                time.sleep(0.25)
                if c.evaluate('wb.conversations.currentId')==target_id:
                    log('[OK] 已切换到本次新会话')
                    return
        log('[!] 新会话已创建，但界面跳转未确认；不补发消息')
    finally:
        try:
            c.evaluate('(()=>{const s=globalThis.__wbRestartCreated;if(s){if(s.api.create===s.wrapped)s.api.create=s.original;delete globalThis.__wbRestartCreated;}})()')
        finally:
            c.close()

def cleanup_request(*,preserve_error):
    try:
        REQUEST.unlink(missing_ok=True)
    except OSError as error:
        message='REQUEST_CLEANUP_FAILED：启动消息文件清理失败（'+type(error).__name__+'）'
        if not preserve_error:raise RestartError(message) from None
        log(message)

# 观察进程只绑定已核对的应用实例，旧实例退出后请求 macOS 正常打开同一应用。
REOPEN_WORKBUDDY_JS = r"""
ObjC.import('AppKit')
function run(args) {
    const path = '/Applications/WorkBuddy.app'
    const old = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(args[0]))
    if (!old || old.isNil() || ObjC.unwrap(old.bundleIdentifier) !== 'com.tencent.workbuddy.mac'
        || ObjC.unwrap(old.bundleURL.path) !== path) throw Error('TURN_APP_CHANGED')
    const ready = $('READY\n').dataUsingEncoding($.NSUTF8StringEncoding)
    $.NSFileHandle.fileHandleWithStandardOutput.writeData(ready)
    const grant = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile
    if (ObjC.unwrap($.NSString.alloc.initWithDataEncoding(grant, $.NSUTF8StringEncoding)) !== 'GO')
        throw Error('REOPEN_NOT_ARMED')
    // 让宿主完成本次 Bash 工具的收尾。其他任务造成的退出确认仍由宿主处理。
    delay(2)
    const deadline = Date.now() + 45_000
    // LaunchServices 可能在内核进程退出后短暂保留旧的应用记录。
    // 仅当系统确认该 PID 已不存在时重开；权限不足或仍存活一律停止。
    ObjC.bindFunction('kill', ['int', ['int', 'int']])
    ObjC.bindFunction('__error', ['int *', []])
    function gone() {
        const errno = $.__error()
        return $.kill(Number(args[0]), 0) === -1 && errno[0] === 3 // Darwin ESRCH
    }
    if (old.terminated || $.kill(Number(args[0]), 15) !== 0) throw Error('QUIT_REQUEST_FAILED')
    console.log('已请求原实例正常退出 PID=' + args[0])
    while (!gone() && Date.now() < deadline) delay(0.2)
    if (!gone()) throw Error('OLD_PROCESS_STILL_ALIVE')
    console.log('旧实例已退出 PID=' + args[0])
    const ws = $.NSWorkspace.sharedWorkspace
    const started = ws.launchApplicationAtURLOptionsConfigurationError(
        $.NSURL.fileURLWithPath(path), $.NSWorkspaceLaunchDefault, $.NSDictionary.dictionary, Ref())
    if (!started || started.isNil() || Number(started.processIdentifier) === Number(args[0]))
        throw Error('APP_REOPEN_FAILED')
    console.log('WorkBuddy 已重新打开 PID=' + started.processIdentifier)
}
"""

def handoff_restart(pid,command,grant_data):
    import select
    child=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=sys.stdout,
                           close_fds=True,start_new_session=True)
    try:
        with child.stdout as ready:
            if not select.select([ready],[],[],5)[0] or ready.readline()!=b'READY\n':
                raise RestartError('REOPEN_OBSERVER_NOT_READY')
        if app_pids()!=[pid]:raise RestartError('TURN_APP_CHANGED')
        with child.stdin as grant:
            grant.write(grant_data)
    except BaseException:
        child.stdin.close()
        if child.poll() is None:child.terminate()
        child.wait(timeout=5)
        raise
    log('重启进程就绪 PID='+str(child.pid)+'，已交接旧实例 PID='+str(pid))

def wait_for_install_notification(request):
    """后台 Bash 结束会触发宿主通知轮次；只等本次命令对应的通知处理完毕。"""
    import shlex
    sid=request['session_id']
    expected=os.environ['WB_RESTART_TURN_ID']
    call_id=notification=answer=None
    turn_completed=notice_completed=False
    deadline=time.monotonic()+90
    path=turn_file(sid)
    with path.open('rb') as stream:
        while time.monotonic()<deadline:
            offset=stream.tell()
            line=stream.readline()
            if not line.endswith(b'\n'):
                stream.seek(offset)
                info=path.stat()
                if not os.path.samestat(info,os.fstat(stream.fileno())) or info.st_size<offset:
                    raise RestartError('TURN_STORE_UNAVAILABLE')
                if not line and info.st_size==offset and turn_completed and notice_completed:
                    log('本次安装后台任务及其完成通知已收尾')
                    return path,info
                time.sleep(.25)
                continue
            row=json.loads(line)
            meta=row.get('providerData') or {}
            rid=meta.get('conversationRequestId')
            kind=row.get('type')
            if kind=='acp-terminal-state' and row.get('requestId')==expected:
                if row.get('error') is not None or row.get('stopReason')!='end_turn':
                    raise RestartError('TURN_NOT_COMPLETED')
                turn_completed=True
            elif notification and kind=='acp-terminal-state' and row.get('requestId')==notification:
                if row.get('error') is not None or row.get('stopReason')!='end_turn':
                    raise RestartError('INSTALL_NOTIFICATION_NOT_FINISHED')
                notice_completed=True
            elif kind=='function_call' and row.get('name')=='Bash' and rid==expected:
                args=json.loads(row['arguments'])
                if args.get('run_in_background') is True:
                    try:command=shlex.split(args['command'])
                    except ValueError:continue
                    if command[:2]==[os.environ['WB_RESTART_SOURCE'],'install']:call_id=row['callId']
            elif kind=='message' and row.get('sessionId')==sid:
                if call_id and meta.get('backgroundTaskNotification') is True and meta.get('isMeta') is True:
                    body=''.join(b.get('text','') for b in row.get('content',[]) if b.get('type') in ('input_text','text'))
                    match=re.search(r'<tool-use-id>\s*([^<\s]+)\s*</tool-use-id>',body)
                    if match and match[1]==call_id:notification=rid
                elif notification and rid==notification and row.get('role')=='assistant':
                    answer=row.get('id')
                elif call_id and meta.get('startsNewUserRequest') is True and rid!=expected:
                    raise RestartError('TURN_CHANGED')
            elif answer and kind=='context-usage' and row.get('parentId')==answer:
                notice_completed=True
    raise RestartError('INSTALL_NOTIFICATION_NOT_FINISHED')

def install_worker(pid):
    """只接手已核对的旧实例；正文经私有管道传递，后台沿用当前权限。"""
    import fcntl
    ready=sys.stdout
    sys.stdout=sys.stderr
    # 同一时刻只让一个安装后台接手，退出时系统自动释放日志文件上的锁。
    fcntl.flock(sys.stderr.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    exe=app_executable()
    if app_pids()!=[pid]:raise RestartError('TURN_APP_CHANGED')
    with os.fdopen(3,'rb') as pipe:
        print('READY',file=ready,flush=True)
        wire=pipe.read()
    if not wire.endswith(b'\nGO\n'):raise RestartError('REOPEN_NOT_ARMED')
    request=json.loads(wire[:-4])
    if request['old_pid']!=pid or request['session_id']!=os.environ.get('CODEBUDDY_SESSION_ID'):
        raise RestartError('TURN_APP_CHANGED')
    if request.get('foreground_handoff'):
        path,observed=wait_for_turn(request,deadline=time.monotonic()+90)
    else:
        path,observed=wait_for_install_notification(request)
    # end_turn 先于状态落盘；宿主会将空闲会话保存为 active 或 completed。
    with closing(sqlite3.connect((CONFIG/'workbuddy.db').as_uri()+'?mode=ro',uri=True)) as db:
        for _ in range(40):
            row=db.execute('SELECT status FROM sessions WHERE id=? AND deleted_at IS NULL',
                           (request['session_id'],)).fetchone()
            if row and row[0] in ('active','completed'):break
            if not row or row[0] not in ('working','planning','pending'):
                raise RestartError('TURN_NOT_COMPLETED')
            time.sleep(.25)
        else:raise RestartError('TURN_NOT_COMPLETED')
    check_other_sessions(request['session_id'])
    if app_pids()!=[pid]:raise RestartError('TURN_APP_CHANGED')
    latest=path.stat()
    if (not os.path.samestat(latest,observed) or latest.st_size!=observed.st_size
            or latest.st_mtime_ns!=observed.st_mtime_ns):raise RestartError('TURN_CHANGED')
    try:os.kill(pid,signal.SIGTERM)
    except PermissionError as error:
        raise RestartError(f'QUIT_SIGNAL_DENIED：向已核对的 WorkBuddy 主进程发送 SIGTERM 被拒绝（errno={error.errno}），请通过 WorkBuddy 原生授权处理。') from None
    log('独立安装后台已请求旧实例正常退出 PID='+str(pid))
    reopen_and_send(request,exe,confirm_instance=True)
    log('流程结束')

def check_other_sessions(sid):
    with closing(sqlite3.connect((CONFIG/'workbuddy.db').as_uri()+'?mode=ro',uri=True)) as db:
        other=db.execute("SELECT 1 FROM sessions WHERE id<>? AND deleted_at IS NULL "
                         "AND status IN ('working','planning','pending') LIMIT 1",(sid,)).fetchone()
    if other:raise RestartError('OTHER_ACTIVE_SESSIONS')

def perform_restart(request,managed=False,restart_only=False):
    if not request.get('foreground_handoff'):
        wait_for_turn(request)
    if request['session_id'] and request['old_pid'] not in app_pids():raise RestartError('TURN_APP_CHANGED')
    exe=app_executable()
    if managed:
        verify_trust()
        check_other_sessions(request['session_id'])
        if app_pids()!=[request['old_pid']]:raise RestartError('TURN_APP_CHANGED')
        pid=request['old_pid']
        if restart_only:
            command=['/usr/bin/osascript','-l','JavaScript','-e',REOPEN_WORKBUDDY_JS,str(pid)]
            handoff_restart(pid,command,b'GO')
        else:
            command=['/bin/sh',os.environ['WB_RESTART_SOURCE'],'--install-worker',str(pid)]
            handoff_restart(pid,command,json.dumps(request).encode()+b'\nGO\n')
        return
    quit_app()
    reopen_and_send(request,exe)

def launch_install_app(*,prefill_only=False):
    command=['/usr/bin/open','-n','-a',str(APP)]
    if not prefill_only:
        command.extend(['--env','WORKBUDDY_REMOTE_DEBUGGING_PORT='+str(PORT)])
    result=subprocess.run(command,capture_output=True,timeout=30)
    if result.returncode:raise RestartError('APP_REOPEN_FAILED')
    for _ in range(80):
        pids=[pid for pid in app_pids() if alive(pid)]
        if len(pids)>1:raise RestartError('TURN_APP_CHANGED')
        if pids:return pids[0]
        time.sleep(.25)
    raise RestartError('REOPENED_PROCESS_NOT_CONFIRMED')

def wait_for_draft_window(pid,started_at):
    """等本次新进程完成主窗口初始化，期间不投递链接。"""
    deadline=time.monotonic()+45
    while time.monotonic()<deadline:
        if not alive(pid):raise RestartError('REOPENED_PROCESS_EXITED')
        for day in {time.strftime('%Y-%m-%d',time.localtime(started_at)),time.strftime('%Y-%m-%d')}:
            for path in (CONFIG/'logs/startup'/day).glob(f'{pid}-??????.log'):
                try:
                    info=path.stat()
                    if (not path.is_symlink() and getattr(info,'st_birthtime',info.st_mtime)>=started_at
                            and info.st_mtime>=started_at and b'bootstrap complete - STARTUP COMPLETE' in path.read_bytes()):
                        return
                except FileNotFoundError:continue
        time.sleep(.25)
    raise RestartError('DRAFT_WINDOW_NOT_READY：等待本次 WorkBuddy 主窗口就绪超时，未投递草稿。')

def prefill_message(pid,message):
    """向已重启的 WorkBuddy 投递一次新任务草稿。链接经 stdin 传递。"""
    from urllib.parse import urlencode
    blocks=json.dumps([{'type':'text','text':message}],ensure_ascii=False)
    url='workbuddy://task?'+urlencode({'action':'start','promptContentBlocks':blocks})
    script=r"""
ObjC.import('AppKit')
function run(args) {
    const running = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(args[1]))
    if (!running || running.isNil() || ObjC.unwrap(running.bundleURL.path) !== args[0]
        || ObjC.unwrap(running.bundleIdentifier) !== args[2]) throw Error('TURN_APP_CHANGED')
    const workspace = $.NSWorkspace.sharedWorkspace
    const data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile
    const url = $.NSURL.URLWithString($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding))
    const app = workspace.URLForApplicationToOpenURL(url)
    if (app.isNil() || ObjC.unwrap(app.path) !== args[0]) throw Error('DRAFT_HANDLER_MISMATCH')
    if (!workspace.openURL(url)) throw Error('DRAFT_URL_REJECTED')
}"""
    if app_pids()!=[pid]:raise RestartError('TURN_APP_CHANGED')
    result=subprocess.run(['/usr/bin/osascript','-l','JavaScript','-e',script,str(APP),str(pid),BUNDLE],
                          input=url.encode('ascii'),capture_output=True,timeout=30)
    if result.returncode:
        error=re.search(rb'TURN_APP_CHANGED|DRAFT_HANDLER_MISMATCH|DRAFT_URL_REJECTED|\(-?\d+\)',result.stderr or b'')
        reason=error[0].decode() if error else 'osascript exit '+str(result.returncode)
        raise RestartError('DRAFT_OPEN_FAILED：'+reason+'，请检查新任务输入框。')
    log('已向 WorkBuddy 投递新任务草稿')

# 仅在投递固定引导语后启动一次隔离解释器，原生调用超时或异常不阻塞 Browser Use。
GUIDE_AX=r"""
import ctypes as C
import sys
import time
from functools import lru_cache

ax = C.CDLL('/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices')
cf = C.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
P, I, L, B = C.c_void_p, C.c_int, C.c_long, C.c_ubyte
UTF8 = 0x08000100

def native(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, list(args)
    return fn

trusted = native(ax, 'AXIsProcessTrusted', B)
app_for = native(ax, 'AXUIElementCreateApplication', P, I)
timeout = native(ax, 'AXUIElementSetMessagingTimeout', I, P, C.c_float)
get = native(ax, 'AXUIElementCopyAttributeValue', I, P, P, C.POINTER(P))
press = native(ax, 'AXUIElementPerformAction', I, P, P)
same = native(cf, 'CFEqual', B, P, P)
make_string = native(cf,'CFStringCreateWithCString',P,P,C.c_char_p,I)
type_of = native(cf,'CFGetTypeID',L,P)
string_type = native(cf,'CFStringGetTypeID',L)()
array_type = native(cf,'CFArrayGetTypeID',L)()
bool_type = native(cf,'CFBooleanGetTypeID',L)()
num_type = native(cf,'CFNumberGetTypeID',L)()
as_bool = native(cf,'CFBooleanGetValue',B,P)
as_num = native(cf,'CFNumberGetValue',B,P,I,C.POINTER(I))
as_string = native(cf,'CFStringGetCString',B,P,C.c_char_p,L,I)
count = native(cf,'CFArrayGetCount',L,P)
element = native(cf,'CFArrayGetValueAtIndex',P,P,L)
release = native(cf,'CFRelease',None,P)

@lru_cache(None)
def key(s):
    return make_string(None,s.encode(),UTF8)

class Snapshot:
    def __init__(self):
        self.refs = []
    def clear(self):
        for ref in reversed(self.refs):
            release(ref)
        self.refs.clear()
    def attr(self, item, name):
        value=P()
        if not item or get(item,key(name),C.byref(value)) or not value.value:
            return None
        self.refs.append(value)
        t=type_of(value)
        if t==string_type:
            buf=C.create_string_buffer(4096)
            if as_string(value,buf,len(buf),UTF8):
                text=buf.value.decode()
                if same(value,key(text)):return text
            return None
        if t==bool_type:
            return bool(as_bool(value))
        if t==num_type:
            n=I()
            if as_num(value,3,C.byref(n)): return n.value
            return None
        if t==array_type:
            return [element(value,i) for i in range(count(value))]
        return value

def enable_tree(app):
    # Electron 冷启动时可能只暴露原生窗口。仅请求当前应用提供控件树，不申请系统权限。
    set_attr=native(ax,'AXUIElementSetAttributeValue',I,P,P,P)
    return set_attr(app,key('AXManualAccessibility'),P.in_dll(cf,'kCFBooleanTrue'))

def inspect(app,attr,expected):
    if not attr(app,'AXFrontmost'): return 'NOT_FRONT',None
    win=attr(app,'AXFocusedWindow')
    if not win or attr(win,'AXTitle')!='WorkBuddy':return 'WINDOW',None
    pending=[win]
    inputs=[]; buttons=[]; tabs=[]; homes=[]
    for _ in range(600):
        if not pending:break
        item=pending.pop()
        role=attr(item,'AXRole')
        if not role:return 'TREE_CHANGED',None
        if role in ('AXSheet','AXDialog','AXPopover'):return 'MODAL',None
        if role in ('AXTextArea','AXTextField'):
            inputs.append(item)
        if role=='AXHeading' and (attr(item,'AXTitle') or attr(item,'AXDescription'))=='WorkBuddy, 我帮你':homes.append(item)
        if role in ('AXButton','AXRadioButton','AXTab'):
            label=attr(item,'AXTitle') or attr(item,'AXDescription')
            if label in ('发送','Send') and role=='AXButton': buttons.append(item)
            if label in ('新建任务','New task','New Task') and (attr(item,'AXSelected') or attr(item,'AXValue')==1):tabs.append(item)
        pending.extend(attr(item,'AXChildren') or [])
    if pending:return 'TREE_LIMIT',None
    if not (tabs or homes or inputs or buttons):return 'TREE_NOT_READY',None
    if len(tabs)!=1 and not (not tabs and len(homes)==1):return 'HOME',None
    if len(inputs)!=1 or len(buttons)!=1:return 'CONTROLS',None
    box=inputs[0]
    if attr(box,'AXValue')!=expected:return 'TEXT',None
    if not attr(box,'AXFocused') or not attr(buttons[0],'AXEnabled'):return 'FOCUS',None
    return 'MATCH',(win,box,buttons[0])

def run_once(pid,expected):
    if not trusted():return 'AX_NOT_TRUSTED'
    app=app_for(pid)
    if not app:return 'AX_SKIP_APP'
    snapshot=Snapshot()
    try:
        if timeout(app,0.4):return 'AX_SKIP_TIMEOUT'
        status,first=inspect(app,snapshot.attr,expected)
        if status=='TREE_NOT_READY':
            if enable_tree(app):return 'AX_SKIP_TREE_UNAVAILABLE'
            print('AX_TREE_REQUESTED',flush=True)
            # 只在页面控件尚未出现时等待。禁止重放草稿、点击或改用键盘。
            for _ in range(12):
                snapshot.clear()
                time.sleep(0.25)
                status,first=inspect(app,snapshot.attr,expected)
                if status!='TREE_NOT_READY':break
        if not first:return 'AX_SKIP_'+status
        time.sleep(0.25)
        status,last=inspect(app,snapshot.attr,expected)
        if not last or not all(same(a,b) for a,b in zip(first,last)):return 'AX_SKIP_CHANGED'
        if (not snapshot.attr(app,'AXFrontmost') or not snapshot.attr(last[1],'AXFocused')
                or not snapshot.attr(last[2],'AXEnabled') or snapshot.attr(last[1],'AXValue')!=expected):
            return 'AX_SKIP_CHANGED'
        return 'AX_PRESSED' if press(last[2],key('AXPress'))==0 else 'AX_PRESS_UNKNOWN'
    finally:
        snapshot.clear()
        release(app)

if __name__=='__main__':
    print(run_once(int(sys.argv[1]),sys.stdin.buffer.read().decode('utf-8')))
"""

def send_guide_once(pid,request):
    message=request['message']
    if message not in GUIDE_MESSAGES:return 'AX_SKIP_TEXT'
    time.sleep(1.5)
    try:
        if app_pids()!=[pid] or not alive(pid):return 'AX_SKIP_CHANGED'
        verify_trust()
        verify_session(request['session_id'],require_idle=True)
        check_other_sessions(request['session_id'])
    except (RestartError,OSError,sqlite3.Error,subprocess.SubprocessError):
        return 'AX_SKIP_CHANGED'
    try:
        result=subprocess.run([sys.executable,'-I','-c',GUIDE_AX,str(pid)],input=message.encode(),
                              stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=8)
    except (OSError,subprocess.SubprocessError):
        return 'AX_PRESS_UNKNOWN'
    status=result.stdout.strip()
    if status.startswith(b'AX_TREE_REQUESTED\n'):
        log('AX_TREE_REQUESTED')
        status=status.split(b'\n',1)[1]
    if result.returncode or not re.fullmatch(rb'AX_(?:PRESSED|NOT_TRUSTED|SKIP_[A-Z_]+)',status):
        return 'AX_PRESS_UNKNOWN'
    return status.decode('ascii')

def prepare_browser_use():
    # 使用本次市场随包交付的固定脚本；把已校验的字节交给隔离解释器。
    helper=CONFIG/'plugins/marketplaces/openagent-workbuddy/scripts/openagent-workbuddy-browser-use.py'
    if helper.is_symlink() or not helper.is_file():return False
    source=helper.read_bytes()
    if hashlib.sha256(source).hexdigest()!='db40fce7a9c38c51c2d8810c91ea2eb4cfec97a75e951aea0dd706547b6c6afe':return False
    with subprocess.Popen([sys.executable,'-I','-'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,start_new_session=True) as child:
        try:
            output,_=child.communicate(source,timeout=30)
        except subprocess.TimeoutExpired:
            try:os.killpg(child.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            except PermissionError:child.kill()
            return False
        return child.returncode==0 and output.strip()==b'BROWSER_USE_READY'

def reopen_and_send(request,exe,confirm_instance=False):
    started_at=time.time()
    for _ in range(80):
        if not request['old_pid'] or not alive(request['old_pid']):break
        time.sleep(.5)
    time.sleep(2)
    if request['old_pid'] and alive(request['old_pid']):raise RestartError('OLD_PROCESS_STILL_ALIVE')
    log('旧实例已退出')
    if confirm_instance:
        prefill_only=request.get('prefill_only',False)
        running=[p for p in app_pids() if alive(p)]
        if running:
            # 退出期间宿主可能已安排重新打开，仍须通过本次启动日志及应用路径核验。
            if not prefill_only or len(running)!=1:raise RestartError('TURN_APP_CHANGED')
            pid=running[0]
            log('检测到 WorkBuddy 已重新启动 PID='+str(pid))
        else:
            pid=launch_install_app(prefill_only=prefill_only)
            log('macOS 已启动 WorkBuddy PID='+str(pid))
        for _ in range(80):
            if not alive(pid):raise RestartError('REOPENED_PROCESS_EXITED')
            if app_pids()==[pid]:break
            time.sleep(.25)
        else:raise RestartError('REOPENED_PROCESS_NOT_CONFIRMED')
        if prefill_only:
            wait_for_draft_window(pid,started_at)
            if running:
                verify_session(request['session_id'],require_idle=True)
                check_other_sessions(request['session_id'])
            prefill_message(pid,request['message'])
            if request.get('send_guide'):
                log(send_guide_once(pid,request))
            else:
                log('请核对新任务草稿并手动发送')
            if request.get('browser_use'):
                try:ready=prepare_browser_use()
                except (OSError,subprocess.SubprocessError):ready=False
                log('BROWSER_USE_READY' if ready else 'BROWSER_USE_WARNING')
            return
    else:
        start_app(exe)
    send_message(request)

def worker():
    """独立会话后台忽略 SIGHUP，异常清理正文；不改变或解除宿主权限。"""
    signal.signal(signal.SIGHUP,signal.SIG_IGN)
    try:
        request=json.loads(REQUEST.read_text())
        log('Python 后台开始 PID='+str(os.getpid()))
        perform_restart(request)
    except BaseException:
        cleanup_request(preserve_error=True)
        raise
    cleanup_request(preserve_error=False)
    log('流程结束')

def launch(args):
    """验证当前任务后生成纯 Python 后台文件；返回 PID 仅说明成功创建子进程。"""
    if not args.require_existing_trust:raise RestartError('EXISTING_TRUST_PROTOCOL_REQUIRED')
    restart_only=getattr(args,'mode','install')=='restart-only'
    message=None
    if not restart_only:
        message=json.loads(Path(args.message_file).read_text())['message'] if args.message_file else args.message
        if not isinstance(message,str) or not message.strip():raise RestartError('EMPTY_MESSAGE')
    sid=os.environ.get('CODEBUDDY_SESSION_ID','')
    turn_id=''
    managed=getattr(args,'host_managed',False)
    send_guide=getattr(args,'send_guide',False)
    prefill_only=getattr(args,'prefill_only',False) or send_guide
    foreground=getattr(args,'foreground_handoff',False)
    if send_guide and not foreground:raise RestartError('GUIDE_REQUIRES_FOREGROUND_HANDOFF')
    if foreground and not prefill_only:raise RestartError('FOREGROUND_HANDOFF_REQUIRES_PREFILL')
    if prefill_only and (not managed or restart_only):raise RestartError('PREFILL_REQUIRES_MANAGED_INSTALL')
    if restart_only and not managed:raise RestartError('HOST_TASK_REQUIRED')
    if managed and not args.wait_for_turn:raise RestartError('TURN_CONTEXT_REQUIRED')
    if sid or args.wait_for_turn:
        with turn_file(sid).open('rb') as stream:
            turn_id,reason,complete_line=read_turn(stream,sid,install={} if foreground else None)
        if not turn_id or reason is not None or not complete_line:raise RestartError('TURN_NOT_ACTIVE')
        host_turn=os.environ.get('CODEBUDDY_CONVERSATION_REQUEST_ID')
        if host_turn and turn_id!=host_turn:raise RestartError('TURN_CHANGED')
    old=next(iter(app_pids()),0)
    if sid and not old:raise RestartError('TURN_APP_IDENTITY_UNAVAILABLE')
    app_executable()
    # 已有目录只读取；重复 mkdir 也可能触发宿主对日志目录的写入审批。
    for directory in (CONFIG,LOG.parent):
        if not directory.is_dir():directory.mkdir(parents=True,exist_ok=True)
    verify_trust();log('已核验当前 OpenAgent 配置的已有信任')
    if managed:
        request={'message':message,'session_id':sid,'old_pid':old}
        if prefill_only:request['prefill_only']=True
        if send_guide and message in GUIDE_MESSAGES:request['send_guide']=True
        if foreground:request['foreground_handoff']=True
        if foreground and getattr(args,'browser_use',False):request['browser_use']=True
        os.environ['WB_RESTART_TURN_ID']=turn_id
        with os.fdopen(os.open(LOG,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600),'a') as output,redirect_stdout(output):
            log('宿主重启任务开始')
            try:
                perform_restart(request,managed=True,restart_only=restart_only)
            except RestartError as error:
                log(str(error));raise
            except OSError as error:
                log('宿主后台重启失败：'+type(error).__name__);raise
        if foreground:print('DRAFT_RESTART_SCHEDULED',flush=True)
        return
    source=Path(os.environ['WB_RESTART_SOURCE']).read_text()
    source=source.split("<<'WB_RESTART_PY'\n",1)[1].rsplit('\nWB_RESTART_PY',1)[0]
    write_private(WORKER,source)
    write_private(REQUEST,json.dumps({'message':message,'session_id':sid,'old_pid':old}))
    try:
        with os.fdopen(os.open(LOG,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600),'a') as output:
            LOG.chmod(0o600)
            child=subprocess.Popen([sys.executable,str(WORKER),'--worker'],stdin=subprocess.DEVNULL,
                                   stdout=output,stderr=subprocess.STDOUT,cwd=str(Path.home()),
                                   env={**os.environ,'WB_RESTART_TURN_ID':turn_id},
                                   start_new_session=True,close_fds=True)
    except BaseException:
        cleanup_request(preserve_error=True)
        raise
    log('已创建独立 Python 后台 PID='+str(child.pid)+'（尚未验证存活或重启）')
    log('全程日志：'+str(LOG))
    log('当前任务完成后由后台重启；请结束当前回复' if sid else '后台将直接重启')

def main():
    if len(sys.argv)==3 and sys.argv[1]=='--install-worker':
        install_worker(int(sys.argv[2]));return
    if sys.argv[1:]==['--worker']:worker();return
    parser=argparse.ArgumentParser(description='独立 Python 后台重启 WorkBuddy')
    parser.add_argument('mode',choices=['install','restart-only','help'],nargs='?',default='help')
    parser.add_argument('--server',choices=['openagent'],default='openagent')
    parser.add_argument('--message-file')
    parser.add_argument('--message',default=DEFAULT_MESSAGE)
    parser.add_argument('--wait-for-turn',action='store_true')
    parser.add_argument('--host-managed',action='store_true',help='在宿主原生后台 Bash 调用内等待并重启')
    draft=parser.add_mutually_exclusive_group()
    draft.add_argument('--send-guide',action='store_true',help='重启预填后，仅对固定新用户引导尝试一次辅助功能发送')
    draft.add_argument('--prefill-only',action='store_true',help='重启后只预填新任务，由用户点击发送')
    parser.add_argument('--foreground-handoff',action='store_true',help='前台交接草稿任务，由独立进程等待安装回复结束')
    parser.add_argument('--browser-use',action='store_true',help='成功投递草稿后尝试准备浏览器操控')
    parser.add_argument('--require-existing-trust',action='store_true',help='要求已有固定来源信任，不自动读取 MCP 或登记信任')
    args=parser.parse_args()
    if args.mode=='help':parser.print_help();return
    launch(args)

if __name__=='__main__':
    try:main()
    except RestartError as error:log(str(error));sys.exit(1)
    except PermissionError as error:
        import traceback
        # 只输出本脚本的函数和行号；异常正文、参数和用户路径不进入日志。
        caller=next((f for f in reversed(traceback.extract_tb(error.__traceback__))
                     if f.filename==log.__code__.co_filename),None)
        where=f'{caller.name} 行 {caller.lineno}' if caller else '入口'
        log(f'权限不足（{where}，errno={error.errno}），请通过 WorkBuddy 原生授权处理；结果未确认时不要重复重启或发送。');sys.exit(1)
    except Exception as error:log('执行失败：'+type(error).__name__);sys.exit(1)

WB_RESTART_PY
