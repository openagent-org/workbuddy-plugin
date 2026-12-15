# Install OpenAgent in WorkBuddy (REL)

Install OpenAgent/MCP for this WorkBuddy user. Other hosts: use the [guide](https://openagent.org/plugin); stop if unsure.

Never expose codes/verifiers/tokens or read saved credentials/MCP Authorization. Only `https://openagent.org/mcp/v1/open-agent` is allowed. Preserve other settings/disabled states; stop on source conflicts.

## Download mirrors

Official `rel` sources: keep the current one if official; default to Gitee:

- Gitee: `https://gitee.com/openagent-org/workbuddy-plugin/raw/rel`
- GitHub: `https://raw.githubusercontent.com/openagent-org/workbuddy-plugin/rel`

GitHub market: `https://github.com/openagent-org/workbuddy-plugin.git`. Align source/base/market. Switch once for DNS/connection/timeout/interrupted-transfer/HTTP 5xx only; other errors stop. Discard partials; download fully to private files before one execution. Retry failed downloads only.

## Prepare

Say `Installing OpenAgent…`. Check versions and register silently. Windows: `curl.exe`, `python3` or `python`.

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

Require current stdio trust for the managed proxy. Ignore old HTTP approval. Stop unchanged for custom `env`/`cwd`. Restart never adds trust.

Both scripts: same source.

## Refresh (refresh)

Only for confirmed auth failure (`Unauthorized`), use step 4 `mode='refresh'` once. After save, recover with `resume`. Stop on unknown/failure. Invalid refresh token or missing credentials require PKCE/authorize/exchange with the same public `client_id`.

## Skills and message (settings)

Set `autoUpdate: true` for new markets only, including Windows.

Five Skills. macOS sets user settings/project exclusions. Verify `CODEBUDDY_PROJECT_DIR` (default cwd) is the project root. No manual edits.

setup 核对默认分支 rel，按需用宿主 codebuddy CLI 同步官方市场及用户插件。同步与来源、登记、文件、依赖核验共限 60 秒。不清缓存或复制 Skills。`PLUGIN_READY` 仅表示文件和登记就绪。Do not automatically rerun the preparation command or schedule restart on failure/timeout. Only an explicit user request to resume permits recovery before scheduling or sending.

仅报告阶段、实际退出码和脱敏诊断。退出 0 仍可能失败。查同次日志、锁清理 EISDIR、持锁进程和市场登记，不回显日志、不采信无关警告、不删锁或关闭保护。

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

Windows waits up to 45s for live search/selection when MCP listing is supported. Browser Use runs separately and survives CDP disconnect. Exit/reload may stop it. Log errors only. Keep on uninstall.

After step 4 use existing trust. Save UTF-8 `{"message":"..."}` via file tool. Pass/log only absolute path. Stop on error, denial, missing context or timeout.

### macOS

两次前台 Bash，默认沙箱，run_in_background=false，timeout=120000。已核验当前 rel 用户安装则跳过重装。仅退出 0、唯一异常为锁占用且目标提交完整可继续，否则主流程失败即停。

重启并投递草稿后才在后台准备腾讯 Browser Use（最多 30 秒）。用户或策略拒绝、只读恢复时去掉第二次命令的 `--browser-use`。失败只记 `BROWSER_USE_WARNING`，不重试，不追加重启。

仅用户要求恢复且未安排重启、未尝试发送时在 `sh "$prepare"` 后加 `--verify-only`。默认沙箱，只核验设置、来源、用户登记、版本路径、Skills 和依赖摘要，不调用 CLI 或准备 Browser Use。失败即停，不切换模式。此恢复不证明新装或更新成功。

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
"<RESTART_SCRIPT_READY_ABSOLUTE_PATH>" install --host-managed --send-guide --foreground-handoff --require-existing-trust --wait-for-turn --message-file "<ABSOLUTE_PATH_TO_STARTUP_MESSAGE_JSON>" --browser-use
```

After `DRAFT_RESTART_SCHEDULED`, give the macOS report and stop. After restart, `--send-guide` uses existing Accessibility access to click Send once for exact onboarding text only. For manual mode, policy restrictions or read-only recovery, substitute `--prefill-only`. Never grant access or retry.

Restart only (run_in_background=true): replace the arguments with `restart-only --host-managed --require-existing-trust --wait-for-turn`.

### Windows

Use step 4's PowerShell options. Match source, URLs and `-Source`. Escape `'` as `''`.

Explicit recovery only after OAuth/MCP/trust pass and before any scheduling or send attempt. Use `-Stage verify-and-prepare` with the same source. Verify only. No login, CLI sync, updates or edits. Stop on failure.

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

During normal installation, if preflight reports `CONFIG_BOM_DETECTED`, the same command removes only the leading UTF-8 BOM from the user’s `settings.json` before plugin sync. Leave all other bytes intact. Read-only recovery stops without changing the file.

Edit only in normal mode on success with `SETUP_CHECK_EXIT=1` and only `CONFIG_UPDATE_REQUIRED=<settings.json path>`.

Native Read/Edit only on user `.workbuddy/settings.json`. Preserve other fields. Write only after proving absence twice. Stop on denial, error, ambiguity or source outside missing/official `git`/`rel`. No shell edits or disclosure.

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

After edits repeat once, same source. Stop on further differences.

Stop on `sandboxDenied=true` or policy denial even at exit 0. Report stage, never assume user refusal. Success with `PLUGIN_READY`, `RESTART_SCRIPT_READY` and `RESTART_PYTHON_READY` requires a separate call with these paths and the same JSON.

```powershell
& '<RESTART_PYTHON_READY_ABSOLUTE_PATH>' -X utf8 -B '<RESTART_SCRIPT_READY_ABSOLUTE_PATH>' install --scheduled --require-existing-trust --wait-for-turn --message-file '<ABSOLUTE_PATH_TO_STARTUP_MESSAGE_JSON>'
```

Require success and `TASK_NAME`/`SCHEDULED_WORKER_PID`/`RESULT_PATH`. Waits for task completion and idle host.

### Finish and recovery

End with the two-line report. Ignore later success/`TaskOutput`. No more calls or replies.

Check new tasks and `~/.workbuddy/logs/wb-relaunch.log` (Windows `RESULT_PATH`). No second restart. Manual send only if unattempted (`AX_SKIP_*`, `AX_NOT_TRUSTED`, resolved `MCP_TOOLS_BLOCKED` or `MCP_TOOLS_NOT_READY`).

Windows cleans scripts, requests and tasks. Report denial. Retry permitted downloads/checks only. No OAuth/setup replay, source or permission changes.

## Troubleshooting

Use exact `mcp__openagent__` names in `ToolSearch.tool_names`. For pending/unrelated results recheck missing names once after 30s. Check `~/.workbuddy/mcp.json`, enablement, Python/proxy/credential paths and `resume`. Verify recent calls, results and `openagent_run` boolean `async` without running Agents.

## Report

Before scheduling, report confirmed failure as `Installation failed: {reason}. {solution}` (timeout per step 3). Require OAuth, MCP/trust and `PLUGIN_READY`. Verify tools in a new task.

Use the verified `PLUGIN_VERSION` for `{version}` or report incomplete.

Scheduled on Windows, or macOS onboarding with `--send-guide`

```text
OpenAgent {version} setup is complete.
WorkBuddy will restart after the current task completes and will send the startup message automatically.
```

macOS Agent requests or `--prefill-only`

```text
OpenAgent {version} setup is complete.
Restart scheduled. Review the draft in the new task and click Send.
```

If cancelled, do not report or send again.

Configuration complete; automation unavailable; sending unattempted:

```text
OpenAgent {version} setup is complete.
{brief reason automation was not run}; fully quit and restart WorkBuddy, create a new task, and send: {startup message}
```

With a request, append only `; also include your original business request` to line 2; send the request verbatim. If restarted, check the new task/input; if sending is unknown, check results above.

Incomplete, cancelled, denied or unknown:

```text
OpenAgent installation is not complete: {brief reason}.
Next step: {the currently actionable step}.
```
