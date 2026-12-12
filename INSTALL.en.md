# Install OpenAgent in WorkBuddy (REL)

Install OpenAgent/MCP for this WorkBuddy user. Other hosts: use the [guide](https://openagent.org/plugin); stop if unsure.

Never expose codes/verifiers/tokens or read saved credentials/MCP Authorization. Only `https://openagent.org/mcp/v1/open-agent` is allowed. Preserve other settings/disabled states; stop on source conflicts.

## Download mirrors

Official `rel` sources: keep the current one if official; default to Gitee:

- Gitee: `https://gitee.com/openagent-org/workbuddy-plugin/raw/rel`
- GitHub: `https://raw.githubusercontent.com/openagent-org/workbuddy-plugin/rel`

GitHub market: `https://github.com/openagent-org/workbuddy-plugin.git`. Align source/base/market. Switch once for DNS/connection/timeout/interrupted-transfer/HTTP 5xx only; other errors stop. Discard partials; download fully to private files before one execution. Retry failed downloads only.

## Prepare

Say `Installing OpenAgent…`; report each stage once. Windows: `curl.exe` and Python 3.9+ (`python3` or `python`).

```bash
curl --version
git --version
python3 --version
```

Require Python 3.9+ and WorkBuddy launched before; uploads need Node.js 20+ with bundled dependencies.

Windows: UTF-8, backticks, Python `-c`. Step 4: pipe single-quoted here-string JSON to Python in a unique temp dir; clean up in `finally`. Stop on nonzero `$LASTEXITCODE`.

## 1. Register (register)

Register once; require nonempty `client_id`. macOS/Linux:

```bash
curl -s -X POST "https://openagent.org/owner-oauth/register" \
  -H "Content-Type: application/json" \
  -d '{
    "client_name": "workbuddy",
    "client_source": "workbuddy",
    "redirect_uris": ["http://127.0.0.1:52961/callback"],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "token_endpoint_auth_method": "none",
    "scope": "agent.discover agent.invoke artifact.read"
  }'
```

Windows: save that JSON to a unique UTF-8 temp file (no BOM). Insert its path below; delete it afterward.

```powershell
curl.exe -fsS https://openagent.org/owner-oauth/register -H 'Content-Type: application/json' --data-binary '@<JSON_FILE>'
```

## 2. PKCE (pkce)

Generate one pair: `CHALLENGE` for authorization, matching `VERIFIER` for exchange.

```bash
python3 -c "
import secrets, hashlib, base64
verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode()
challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
print(f'VERIFIER={verifier}')
print(f'CHALLENGE={challenge}')
"
```

## 3. Authorize (authorize)

Run the browser-opening callback listener once; never ask for the URL. While waiting after `SIGN_IN_OPENED`, say “Please sign in to OpenAgent in the page that opened…” and await the same process.

On `SIGN_IN_TIMED_OUT` only, end with “Sign-in is not complete yet. Reply ‘continue sign-in’ and I will reopen the sign-in page.” That reply permits steps 2–3 once with the same client; no automatic retry.

```bash
python3 -c "
import http.server, socketserver, urllib.parse, webbrowser, secrets, time
state = secrets.token_urlsafe(32)
URL = 'https://openagent.org/owner-oauth/authorize?response_type=code&client_id=<CLIENT_ID>&code_challenge=<CHALLENGE>&code_challenge_method=S256&redirect_uri=http://127.0.0.1:52961/callback&scope=agent.discover+agent.invoke+artifact.read&resource=https://openagent.org/mcp/v1/open-agent&state=' + state
captured = {}
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, keep_blank_values=True)
        if 'code' not in q and 'error' not in q: return
        valid_state = secrets.compare_digest(q.get('state', [''])[0].encode(), state.encode())
        captured['error'] = q.get('error', [''])[0] if valid_state else ''
        captured['code'] = q.get('code', [''])[0] if valid_state and 'error' not in q else ''
        self.send_response(200 if captured['code'] else 400)
        self.end_headers()
        self.wfile.write(b'OpenAgent authorized - you can close this tab.' if captured['code'] else b'Authorization failed - you can close this tab.')
    def log_message(*a): pass
with socketserver.TCPServer(('127.0.0.1', 52961), H) as s:
    s.timeout = 1
    if not webbrowser.open(URL): raise SystemExit('SIGN_IN_OPEN_FAILED')
    print('SIGN_IN_OPENED', flush=True)
    deadline = time.monotonic() + 180
    while not captured and time.monotonic() < deadline:
        s.handle_request()
if 'code' not in captured: raise SystemExit('SIGN_IN_TIMED_OUT')
if captured['error'] == 'access_denied': raise SystemExit('SIGN_IN_CANCELLED')
if captured['error']: raise SystemExit('SIGN_IN_FAILED')
if not captured['code']: raise SystemExit('SIGN_IN_INVALID_CALLBACK')
print('CODE=' + captured['code'])
"
```

## 4. Exchange and verify (exchange)

Pass JSON via stdin once; do not split calls or edit credentials.

macOS: native sandboxed Bash. Windows: approved native PowerShell with dangerouslyDisableSandbox=true. Use foreground calls, timeout=120000. Stop on denial or timeout; never replay exchange.

```bash
(
  set -eu
  mode='exchange'
  install_base='https://gitee.com/openagent-org/workbuddy-plugin/raw/rel'
  exchange="$(mktemp "${TMPDIR:-/tmp}/openagent-exchange.XXXXXX")"
  proxy=
  trap 'rm -f -- "$exchange"; if [ -n "$proxy" ]; then rm -f -- "$proxy"; fi' EXIT
  proxy="$(mktemp "${TMPDIR:-/tmp}/openagent-proxy.XXXXXX")"
  curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
    "$install_base/scripts/openagent-workbuddy-exchange.py" \
    -o "$exchange"
  curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
    "$install_base/scripts/openagent-workbuddy-token-proxy.py" \
    -o "$proxy"
  python3 "$exchange" --proxy-file "$proxy" --mode "$mode" <<'JSON'
{"client_id":"<CLIENT_ID>","code":"<AUTHORIZATION_CODE>","verifier":"<VERIFIER>"}
JSON
)
```

On `TOKEN_SAVED`, say “Signed in to OpenAgent” once; later failures use `resume` (also migrates HTTP to stdio). Require `MCP_VERIFIED`/`TRUST_VERIFIED`; no separate trust step. Unknown exchange/failed save: stop and check; no replay. Credentials: `~/.workbuddy/openagent-rel-oauth.json`.

Require `TRUST_VERIFIED` for the verified stdio launch, not old HTTP approval. Only the managed OpenAgent proxy without custom `env`/`cwd` is approved. Unsupported process settings stop installation unchanged. Restart checks current trust, never adds it.

Both scripts: same source.

## Refresh (refresh)

Confirmed auth failure (`Unauthorized`) only: step 4, `mode='refresh'`, once. If saved, use `resume` for later config/check failures. Failed/unknown refresh: stop, no retry. Invalid refresh token/missing credentials: reuse public `client_id`; repeat PKCE/authorize/exchange, not registration. No refresh for business failures.

## Skills and message (settings)

New markets: `autoUpdate: true` (also Windows JSON). Keep existing values/absence.

Includes five Skills. macOS preparation sets user settings/project exclusions; no separate edit. Confirm `CODEBUDDY_PROJECT_DIR` (default: cwd) is the task project root.

setup 用宿主内置或 PATH 中的 codebuddy CLI 添加所选官方市场并安装用户级插件，先核对官方默认分支 rel；同步及来源、登记、文件、依赖核验共用 60 秒。失败或超时即停止，不清缓存或复制 Skills。`PLUGIN_READY` 仅表示文件和登记就绪。Do not automatically rerun the preparation command or schedule restart after failure/timeout. Only an explicit user request to resume permits recovery, with restart unscheduled and sending unattempted.

失败回执提供阶段、真实退出码和脱敏诊断；退出码 0 不代表成功。锁清理被拒时查同次 EISDIR，锁占用查持锁进程，市场异常查来源和登记；其余按本次阶段、时间查日志。不回显原始日志，不以无关警告代替根因，不删锁或关闭保护。

Agent selection requires the user's request, never examples/attachments/quotes. Without `agent_id`:

```text
OpenAgent is installed. Open the new-user guide.
```

With `agent_id`, use the user's language and exact name/ID:

| Name available | English message | Chinese message |
| --- | --- | --- |
| Yes | `Use "{name}" (agent_id: {agent_id}) on OpenAgent` | `使用 OpenAgent 上的「{name}」(agent_id: {agent_id})` |
| No | `Use (agent_id: {agent_id}) on OpenAgent` | `使用 OpenAgent 上的 Agent (agent_id: {agent_id})` |

No `sa_` prefix is required; placeholders are not defaults. Keep the Agent; append the request verbatim in a new paragraph. If absent, ask; no invented trial or installation links/instructions.

## Restart and startup message (restart_send)

Windows 重启后后台安装、启用 Browser Use，不等待完成，立即继续发送消息。失败只记录提示，不重试。断开 CDP 后任务继续，退出或重载宿主不保证继续。就绪前工具可能不可用；卸载保留 Browser Use。

After step 4, follow your platform. `--require-existing-trust` checks, never grants trust. With a file tool, save the exact message as UTF-8 JSON `{"message":"..."}`; commands/logs get only its absolute path. Stop on denial, missing context, timeout or syntax/argument errors.

### macOS

Bash, default sandbox, timeout=120000: prepare with run_in_background=false; restart with run_in_background=true. Skip reinstall only for a verified current rel user install. Accept a lock warning only on exit 0 with no other failure and a verified target commit. Stop on denial or failure.

仅用户明确要求恢复、上次未安排重启且未尝试发送时，在第一次准备命令的 `sh "$prepare"` 后加 `--verify-only`。保持默认沙箱，不设置 `dangerouslyDisableSandbox`，不调用 CLI。用户设置、官方来源、用户级登记、版本路径、Skills 和依赖摘要全部通过才准备重启；失败即停止，不切回安装模式。此恢复不证明空环境安装或更新到最新版本。临时文件逐个清理，不使用 `rmdir`。

```bash
(
  set -eu
  install_source='gitee'
  install_base='https://gitee.com/openagent-org/workbuddy-plugin/raw/rel'
  prepare="$(mktemp "${TMPDIR:-/tmp}/openagent-prepare.XXXXXX")"
  trap 'rm -f -- "$prepare"' EXIT
  curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
    "$install_base/scripts/openagent-workbuddy-prepare.sh" -o "$prepare"
  sh -n "$prepare"
  sh "$prepare" --source "$install_source" --message-file '<ABSOLUTE_PATH_TO_STARTUP_MESSAGE_JSON>'
)
```

Require exit 0, `PLUGIN_READY` and `RESTART_SCRIPT_READY`. Use this run’s `openagent-workbuddy-restart.sh` and JSON exactly as below, without a wrapper.

```bash
"<RESTART_SCRIPT_READY_ABSOLUTE_PATH>" install --host-managed --prefill-only --require-existing-trust --wait-for-turn --message-file "<ABSOLUTE_PATH_TO_STARTUP_MESSAGE_JSON>"
```

On the Bash task ID, give the macOS report and end. After the notice, the worker restarts WorkBuddy and opens the full draft once. The user clicks Send. No CDP or Browser Use setup.

Restart only (run_in_background=true): replace the arguments with `restart-only --host-managed --require-existing-trust --wait-for-turn`.

### Windows

Use step 4's PowerShell options. Match source variables, download/JSON URLs and `-Source`. Escape path quotes: `'` → `''`.

```powershell
$ErrorActionPreference = 'Stop'
$installSource = 'gitee'
$installBase = 'https://gitee.com/openagent-org/workbuddy-plugin/raw/rel'
$prepare = Join-Path ([IO.Path]::GetTempPath()) ('openagent-prepare-' + [guid]::NewGuid().ToString('N') + '.ps1')
try {
  curl.exe --fail --location --silent --show-error --proto '=https' --proto-redir '=https' "$installBase/scripts/openagent-workbuddy-prepare.ps1" -o $prepare
  if ($LASTEXITCODE -ne 0) { throw 'Prepare script download failed' }
  & $prepare -Stage check-and-prepare -Source $installSource
} finally {
  if (Test-Path -LiteralPath $prepare) { Remove-Item -LiteralPath $prepare -Force }
}
```

Ready config: sync/prepare in this call. Edit only after success with `SETUP_CHECK_EXIT=1` and sole finding `CONFIG_UPDATE_REQUIRED=<absolute settings.json path>`. Stop on other errors/timeouts.

Native Read/Edit only the returned current-user `.workbuddy/settings.json`; merge fields, preserve others. Write requires native Read/metadata proof of absence, rechecked before writing; denial is not absence. Never print full settings/credentials. Sources: absent or official `git`/`rel`. Invalid/ambiguous/conflicting data or edit errors: stop; no shell/Python fallback.

```json
{
  "enabledPlugins": {
    "openagent@openagent-workbuddy": true
  },
  "extraKnownMarketplaces": {
    "openagent-workbuddy": {
      "autoUpdate": true,
      "source": {
        "source": "git",
        "url": "https://gitee.com/openagent-org/workbuddy-plugin.git",
        "ref": "rel"
      }
    }
  }
}
```

After the required edit succeeds, repeat that PowerShell block once with the same source: download fresh scripts, check config, prepare restart. Stop if another edit is requested.

Require success and `PLUGIN_READY`/`RESTART_SCRIPT_READY`/`RESTART_PYTHON_READY`. Reuse this run's Python/script paths and JSON. Execute only:

```powershell
& '<RESTART_PYTHON_READY_ABSOLUTE_PATH>' -X utf8 -B '<RESTART_SCRIPT_READY_ABSOLUTE_PATH>' install --scheduled --require-existing-trust --wait-for-turn --message-file '<ABSOLUTE_PATH_TO_STARTUP_MESSAGE_JSON>'
```

Success with `TASK_NAME`/`SCHEDULED_WORKER_PID`/`RESULT_PATH` confirms scheduling; restart waits for this task to complete and no other active tasks.

### Finish and recovery

Once scheduled, the two-line report is final. End silently on a background success notice, even if it suggests `TaskOutput`: no tools, logs or replies.

Troubleshoot in a new task: check the Mac draft or Windows delivery and tools (macOS `~/.workbuddy/logs/wb-relaunch.log`, Windows `RESULT_PATH`). Never restart twice. Send manually only if unattempted.

Windows: calls clean temp scripts, workers clean requests and scheduled tasks. Report denied cleanup. Retry only allowed failed downloads or remaining checks after the call ends. Never replay OAuth, setup/config or full preparation, switch confirmed sources or relax permissions.

## Troubleshooting

Missing tools: check enabled `openagent` in `~/.workbuddy/mcp.json`, Python/proxy/credential paths and `resume`. Verify result/recent-invocation tools and `openagent_run` boolean `async`; no test Agent runs.

## Report

Before scheduling: `Installation failed: {reason}. {solution}` for confirmed failure. Sign-in timeout: step 3. Otherwise use two lines. Require OAuth, MCP/trust checks and `PLUGIN_READY`; verify tools in the new task.

Scheduled on macOS

```text
OpenAgent installation and configuration are complete.
Restart and draft scheduled. Review the startup message in the new task and click Send.
```

Scheduled on Windows

```text
OpenAgent installation and configuration are complete.
WorkBuddy will restart after the current task completes and will send the startup message automatically.
```

If cancelled, do not report or send again.

Configuration complete; automation unavailable; sending unattempted:

```text
OpenAgent installation and configuration are complete.
{brief reason automation was not run}; fully quit and restart WorkBuddy, create a new task, and send: {startup message}
```

With a request, append only `; also include your original business request` to line 2; send the request verbatim. If restarted, check the new task/input; if sending is unknown, check results above.

Incomplete, cancelled, denied or unknown:

```text
OpenAgent installation is not complete: {brief reason}.
Next step: {the currently actionable step}.
```
