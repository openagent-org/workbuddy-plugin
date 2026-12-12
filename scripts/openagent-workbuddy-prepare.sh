#!/bin/sh
# 准备插件和重启脚本；重启仍由下一次独立工具调用执行。
set -eu

install_source=''
message_file=''
verify_only=''
skip_browser=''
while [ "$#" -gt 0 ]; do
  case "$1" in
    --source)
      [ "$#" -ge 2 ] || exit 2
      install_source=$2
      shift 2 ;;
    --message-file)
      [ "$#" -ge 2 ] || exit 2
      message_file=$2
      shift 2 ;;
    --verify-only)
      verify_only='--verify-only'
      shift ;;
    --skip-browser-use)
      skip_browser=1
      shift ;;
    *) printf '未知参数\n' >&2; exit 2 ;;
  esac
done
case "$install_source" in
  gitee) install_base='https://gitee.com/openagent-org/workbuddy-plugin/raw/rel' ;;
  github) install_base='https://raw.githubusercontent.com/openagent-org/workbuddy-plugin/rel' ;;
  *) printf '必须通过 --source 指定 gitee 或 github 来源\n' >&2; exit 2 ;;
esac
case "$message_file" in
  /*) ;;
  *) printf '需要启动消息 JSON 的绝对路径\n' >&2; exit 2 ;;
esac

chmod 600 "$message_file"
setup="$(mktemp "$HOME/.workbuddy/.openagent-setup.XXXXXX")"
restart_download=''
trap 'rm -f -- "$setup"; if [ -n "$restart_download" ]; then rm -f -- "$restart_download"; fi' EXIT
curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
  "$install_base/scripts/openagent-workbuddy-setup.py" \
  -o "$setup"
python3 "$setup" --source "$install_source" ${verify_only:+"$verify_only"}
restart_download="$(mktemp "$HOME/.workbuddy/.openagent-restart.XXXXXX")"
curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
  "$install_base/scripts/openagent-workbuddy-restart.sh" \
  -o "$restart_download"
sh -n "$restart_download"
chmod 700 "$restart_download"
restart_script="$HOME/.workbuddy/openagent-workbuddy-restart.sh"
test ! -L "$restart_script" && test ! -d "$restart_script"
mv -f "$restart_download" "$restart_script"
printf 'RESTART_SCRIPT_READY=%s\n' "$restart_script"

# 只读恢复不运行可选安装。下载与执行共用 30 秒，失败不改变主流程退出码。
if [ -z "$verify_only$skip_browser" ]; then
  BROWSER_USE_BASE="$install_base" python3 2>/dev/null <<'PY' || printf 'BROWSER_USE_WARNING\n'
import os, signal, subprocess, sys, tempfile, time
from pathlib import Path

deadline = time.monotonic() + 30
url = os.environ['BROWSER_USE_BASE'] + '/scripts/openagent-workbuddy-browser-use.py'
with tempfile.NamedTemporaryFile(dir=Path.home()/'.workbuddy', prefix='.openagent-browser-') as script:
    subprocess.run(['curl', '--fail', '--location', '--silent', '--proto', '=https', '--proto-redir', '=https',
                    url, '-o', script.name], timeout=8, check=True, stdout=subprocess.DEVNULL)
    with subprocess.Popen([sys.executable, '-I', script.name], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, start_new_session=True) as worker:
        try:
            output, _ = worker.communicate(timeout=deadline - time.monotonic())
        except subprocess.TimeoutExpired:
            # 同时终止本次下载或 CLI 子进程，防止重启后继续改配置。
            try: os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            raise
        if worker.returncode or output.strip() != b'BROWSER_USE_READY':
            sys.exit(1)
print('BROWSER_USE_READY')
PY
fi
