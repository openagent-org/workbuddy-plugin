#!/usr/bin/env python3
"""为 WorkBuddy 转发 OpenAgent MCP，并在会话失效时恢复卡片查询与连接请求。"""

from __future__ import annotations

import argparse
import copy
import http.client
import json
import os
import select
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

OPENAGENT_RUNTIME_ID = "openagent-workbuddy-token-proxy-v1"
RESOURCE_URL = "https://openagent.org/mcp/v1/open-agent"
OPENAGENT_ENDPOINT = RESOURCE_URL
REQUEST_TIMEOUT = 86400
# 启动的三步共用时间和重试次数。预留安装器 40 秒、Windows 目录 45 秒内的收尾时间。
STARTUP_SECONDS = 30
STARTUP_TIMEOUTS = (6, 9, 12)
STARTUP_BACKOFF = (0.25, 0.75)
READ_METHODS = {"resources/read", "resources/list", "tools/list", "ping"}
READ_TOOLS = {"openagent_invocation_status", "openagent_invocation_channel"}


class ProxyError(Exception):
    pass


class StartupConnectionError(ProxyError):
    """仅表示可重新连接的启动传输故障。"""


class StartupBudget:
    def __init__(self):
        self.deadline = time.monotonic() + STARTUP_SECONDS
        self.retries = 0

    def timeout(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise StartupConnectionError()
        return min(STARTUP_TIMEOUTS[self.retries], remaining)

    def backoff(self):
        if self.retries == len(STARTUP_BACKOFF):
            raise StartupConnectionError()
        delay = STARTUP_BACKOFF[self.retries]
        if time.monotonic() + delay >= self.deadline:
            raise StartupConnectionError()
        self.retries += 1
        time.sleep(delay)


class InitializationError(Exception):
    def __init__(self, error):
        self.error = error


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class StartupConnection(urllib.request.BaseHandler):
    """仅在启动的三个连续 POST 间交接一条连接。urllib 默认每次都发送 Connection: close。"""

    handler_order = 400  # 在系统 ProxyHandler 解析路由后、默认 HTTP(S)Handler 发送前。
    next_method = {"initialize": "notifications/initialized", "notifications/initialized": "tools/list"}

    def __init__(self):
        self.lock = threading.Lock()
        self.idle = None

    def discard(self, expired_timer=None):
        with self.lock:
            # 同一条连接可能已交给下一步并换了计时器。
            if self.idle and (expired_timer is None or self.idle[3] is expired_timer):
                current, _, _, timer = self.idle
                self.idle = None
                timer.cancel()
                current.close()

    @staticmethod
    def interrupt(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # 对端可能已经关闭。

    def http_open(self, req):
        method = req.mcp_method
        if req.startup_deadline is None:
            return None
        # 带认证的代理仍交给 urllib，避免把代理凭据带到目标站。
        if req.has_header("Proxy-authorization") or req.has_proxy():
            return None
        route = (req.type, req.host, req.full_url)
        with self.lock:
            idle, self.idle = self.idle, None
        connection = None
        if idle:
            candidate, expected, previous_route, timer = idle
            timer.cancel()
            if expected == method and route == previous_route and candidate.sock is not None:
                # 对端已关闭或有未消费数据时，在发出请求前丢弃连接。
                try:
                    if not select.select([candidate.sock], [], [], 0)[0]:
                        connection = candidate
                except (OSError, ValueError):
                    pass  # 尚未发送，走新连接。
            if connection is None:
                candidate.close()
        if connection is None:
            cls = http.client.HTTPSConnection if req.type == "https" else http.client.HTTPConnection
            connection = cls(req.host, timeout=req.timeout)
            origin = urllib.parse.urlsplit(req.full_url).netloc
            if req.type == "https" and req.host != origin:
                connection.set_tunnel(origin)
        req.startup_connection = connection
        if connection.sock is None:
            connection.connect()
        remaining = req.startup_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        # 复用连接时不能沿用前一步的 socket 超时。
        connection.sock.settimeout(min(req.timeout, remaining))
        # socket 超时只约束一次阻塞，持续收到少量数据也不能无限延长启动时间。
        req.startup_timer = threading.Timer(remaining, self.interrupt, args=(connection.sock,))
        req.startup_timer.daemon = True
        req.startup_timer.start()
        headers = {key.title(): value for key, value in req.header_items()}
        connection.request("POST", req.selector, body=req.data, headers=headers)
        response = connection.getresponse()
        response.url, response.msg = req.full_url, response.reason
        return response

    https_open = http_open

    def retain(self, req, response):
        connection = getattr(req, "startup_connection", None)
        if (connection is None or req.mcp_method not in self.next_method
                or not 200 <= response.status < 300 or response.will_close):
            return
        if response.length == 0 and not response.isclosed():
            response.read()  # 恢复时的空通知响应也要读完，才能复用连接。
        if not response.isclosed():
            return
        timer = threading.Timer(5, lambda: self.discard(threading.current_thread()))
        timer.daemon = True
        with self.lock:
            if self.idle is not None:
                return
            self.idle = (connection, self.next_method[req.mcp_method], (req.type, req.host, req.full_url), timer)
            req.startup_connection = None
        timer.start()


def messages(response):
    """按消息边界转发 JSON 和 SSE，保留原 JSON-RPC 成功与错误对象。"""
    if "text/event-stream" not in response.headers.get("Content-Type", "").lower():
        body = response.read()
        if body:
            yield json.loads(body)
        return
    data = []
    for raw in response:
        line = raw.decode("utf-8").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line and data:
            yield json.loads("\n".join(data))
            data = []
    if data:
        yield json.loads("\n".join(data))


def protocol_messages(response, message):
    sent = False
    for reply in messages(response):
        sent = True
        yield reply
    if sent or ("id" not in message and message.get("method") != "notifications/initialized"):
        return
    # 固定官方上游的 HTTP Bearer challenge 需要转换为 stdio 能传达的鉴权错误。
    scheme, _, parameters = response.headers.get("WWW-Authenticate", "").partition(" ")
    if scheme.lower() != "bearer":
        return
    challenge = urllib.request.parse_keqv_list(urllib.request.parse_http_list(parameters))
    errors = {
        (401, "invalid_token"): ("MCP_TOKEN_INVALID", "OpenAgent 登录已失效，请执行插件登录或显式刷新"),
        (403, "insufficient_scope"): ("MCP_INSUFFICIENT_SCOPE", "OpenAgent 凭据缺少当前操作所需权限"),
    }
    error = errors.get((response.status, challenge.get("error")))
    if error:
        yield {"jsonrpc": "2.0", "id": message.get("id"), "error": {
            "code": -32000, "message": error[1], "data": {"code": error[0]}}}


def repeatable(message):
    return message.get("method") in READ_METHODS or (
        message.get("method") == "tools/call"
        and message.get("params", {}).get("name") in READ_TOOLS
    )


class Transport:
    def __init__(self, credential):
        self.credential = credential
        self.session_id = None
        self.protocol_version = None
        self.initialize_message = None
        self.initialized = False
        self.recovery_error = None
        self.generation = 0
        self.state_lock = threading.Lock()
        self.recovery_lock = threading.Lock()
        self.startup = StartupConnection()
        self.startup_budget = None
        self.notification_failure = None
        self.opener = urllib.request.build_opener(NoRedirect(), self.startup)

    def access_token(self):
        try:
            if self.credential.is_symlink():
                raise ValueError()
            value = json.loads(self.credential.read_bytes())
            token = value.get("access_token")
            if value.get("resource") != RESOURCE_URL or not isinstance(token, str) or not token.strip():
                raise ValueError()
            if "\r" in token or "\n" in token:
                raise ValueError()
            return token
        except (OSError, ValueError, AttributeError):
            raise ProxyError("OpenAgent 凭据不可用，请执行插件登录或显式刷新") from None

    def snapshot(self):
        with self.state_lock:
            return self.generation, self.session_id, self.protocol_version

    @contextmanager
    def request(self, message, state, budget=None):
        _, session_id, version = state
        headers = {
            "Authorization": "Bearer " + self.access_token(),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "X-OASN-Client-Source": "workbuddy",
            "X-OASN-MCP-Content-Mode": "text-compatible",
            "X-OASN-MCP-Legacy-SSE": "enabled",
        }
        if message.get("method") != "initialize":
            if session_id:
                headers["MCP-Session-Id"] = session_id
            if version:
                headers["MCP-Protocol-Version"] = version
        request = urllib.request.Request(OPENAGENT_ENDPOINT, data=json.dumps(message).encode(), headers=headers)
        request.mcp_method = message.get("method")
        request.startup_connection = None
        request.startup_timer = None
        request.startup_deadline = budget.deadline if budget else None
        response = None
        try:
            try:
                response = self.opener.open(request, timeout=budget.timeout() if budget else REQUEST_TIMEOUT)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                yield response
                if request.startup_timer:
                    request.startup_timer.cancel()
                self.startup.retain(request, response)
        except (OSError, http.client.HTTPException) as exc:
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            transient = (isinstance(cause, (TimeoutError, socket.timeout, ConnectionError, ssl.SSLEOFError,
                                            http.client.IncompleteRead))
                         or isinstance(cause, socket.gaierror) and cause.errno == socket.EAI_AGAIN)
            if budget and transient and (response is None or 200 <= response.status < 300):
                raise StartupConnectionError() from None
            raise ProxyError("OpenAgent MCP 连接失败或超时") from None
        finally:
            if request.startup_timer:
                request.startup_timer.cancel()
            if request.startup_connection is not None:
                request.startup_connection.close()

    def startup_exchange(self, message, state, budget):
        # 仅在启动时完整收取响应再交给宿主，避免重试时重复输出部分 SSE。
        while True:
            try:
                with self.request(message, state, budget) as response:
                    if response.status not in (502, 503, 504) or response.headers.get("Retry-After"):
                        replies = list(protocol_messages(response, message))
                        if time.monotonic() >= budget.deadline:
                            raise StartupConnectionError()
                        return response.status, response.headers.get("MCP-Session-Id"), replies
            except StartupConnectionError:
                pass
            self.startup.discard()
            budget.backoff()

    def initialize(self, *, expect_catalog=True):
        self.startup.discard()
        budget = StartupBudget()
        status, session_id, replies = self.startup_exchange(self.initialize_message, self.snapshot(), budget)
        result = next((value.get("result") for value in replies
                       if isinstance(value, dict) and value.get("id") == self.initialize_message.get("id")), None)
        if not 200 <= status < 300 or not isinstance(result, dict):
            if not any(isinstance(reply, dict) and reply.get("id") == self.initialize_message.get("id")
                       and "error" in reply for reply in replies):
                raise ProxyError("OpenAgent MCP 初始化响应无效")
            return replies, False
        version = result.get("protocolVersion")
        if not session_id or not isinstance(version, str) or not version:
            raise ProxyError("OpenAgent MCP 初始化响应缺少会话或协议版本")
        if self.initialized:
            # 会话恢复时，确认完成前不向并发请求公布新会话。
            self.confirm({"jsonrpc": "2.0", "method": "notifications/initialized"},
                         (self.generation, session_id, version), budget)
        with self.state_lock:
            self.session_id = session_id
            self.protocol_version = version
            self.startup_budget = budget if expect_catalog else None
        return replies, True

    def confirm(self, message, state, budget):
        status, _, replies = self.startup_exchange(message, state, budget)
        for reply in replies:
            if isinstance(reply, dict) and isinstance(reply.get("error"), dict):
                raise InitializationError(reply["error"])
        if not 200 <= status < 300:
            raise ProxyError("OpenAgent MCP 初始化确认失败")

    def recover(self, failed_generation, method, missing=False):
        with self.recovery_lock:
            if missing and self.snapshot()[1] is not None:
                return True
            if self.snapshot()[0] != failed_generation:
                if self.recovery_error is not None:
                    raise InitializationError(self.recovery_error)
                return self.snapshot()[1] is not None
            with self.state_lock:
                self.generation += 1
                self.session_id = None
            self.recovery_error = None
            if self.initialize_message is None:
                return False
            replies, success = self.initialize(expect_catalog=method in ("notifications/initialized", "tools/list"))
            if not success:
                self.recovery_error = next((value["error"] for value in replies
                                            if isinstance(value, dict)
                                            and value.get("id") == self.initialize_message.get("id")
                                            and isinstance(value.get("error"), dict)), None)
                if self.recovery_error is not None:
                    raise InitializationError(self.recovery_error)
            return success

    def relay(self, message, emit):
        method = message.get("method")
        if method == "initialize":
            with self.recovery_lock:
                self.initialize_message = copy.deepcopy(message)
                self.initialized = False
                self.recovery_error = None
                with self.state_lock:
                    self.generation += 1
                    self.session_id = None
                    self.notification_failure = None
                    self.startup_budget = None
                replies, _ = self.initialize()
            for reply in replies:
                emit(reply)
            return
        if "id" in message:
            with self.state_lock:
                failure, self.notification_failure = self.notification_failure, None
            if failure:
                raise failure
        state = self.snapshot()
        if state[1] is None:
            if not self.recover(state[0], method, missing=True):
                raise ProxyError("OpenAgent MCP 会话初始化失败")
            state = self.snapshot()
        if method == "notifications/initialized":
            self.initialized = True
            try:
                self.confirm(message, state, self.startup_budget or StartupBudget())
            except (InitializationError, ProxyError, ValueError) as exc:
                # 通知没有请求 ID。把失败交给下一条请求，不让未确认的会话继续执行。
                with self.state_lock:
                    self.session_id = None
                    self.notification_failure = exc
            return
        replies = self.send_request(message, state, emit)
        if replies is None:
            return
        expired = any(isinstance(reply, dict) and isinstance(reply.get("error"), dict)
                      and isinstance(reply["error"].get("data"), dict)
                      and reply["error"]["data"].get("code") in {"session_not_found", "MCP_SESSION_NOT_FOUND"}
                      for reply in replies)
        if expired:
            try:
                recovered = self.recover(state[0], method)
            except ProxyError:
                recovered = False
            if recovered and repeatable(message):
                replies = self.send_request(message, self.snapshot(), emit, recovered=True)
                if replies is None:
                    return
        if replies:
            for reply in replies:
                emit(reply)
        elif "id" in message:
            raise ProxyError("OpenAgent MCP 请求失败（HTTP 404）")

    def send_request(self, message, state, emit, recovered=False):
        """转发响应，只将 404 留给会话恢复逻辑。"""
        budget = None
        if message.get("method") == "tools/list":
            with self.state_lock:
                if state[0] == self.generation:
                    budget, self.startup_budget = self.startup_budget, None
        if budget and not recovered:
            try:
                status, _, replies = self.startup_exchange(message, state, budget)
            except StartupConnectionError:
                # 宿主若仍保留 stdio，下次请求可以重新握手，不能继续使用失败的启动状态。
                with self.state_lock:
                    if self.generation == state[0]:
                        self.session_id = None
                raise
            if status == 404:
                return replies
            if not any(isinstance(reply, dict) and reply.get("id") == message.get("id") for reply in replies):
                raise ProxyError("OpenAgent MCP 工具目录响应无效")
            for reply in replies:
                emit(reply)
        else:
            with self.request(message, state, budget) as response:
                if response.status == 404:
                    return list(messages(response))
                self.forward(response, message, emit)
        return None

    @staticmethod
    def forward(response, message, emit):
        sent = False
        for reply in protocol_messages(response, message):
            emit(reply)
            sent = True
        if not sent and response.status >= 400 and "id" in message:
            raise ProxyError("OpenAgent MCP 请求失败（HTTP %d）" % response.status)


def serve(transport):
    output_lock = threading.Lock()

    def emit(message):
        with output_lock:
            print(json.dumps(message, ensure_ascii=False, separators=(",", ":")), flush=True)

    def relay(message):
        try:
            transport.relay(message, emit)
        except InitializationError as error:
            if "id" in message:
                emit({"jsonrpc": "2.0", "id": message["id"], "error": error.error})
        except StartupConnectionError:
            if "id" in message:
                emit({"jsonrpc": "2.0", "id": message["id"], "error": {
                    "code": -32001, "message": "OpenAgent MCP 启动超时或连接暂不可用，请在 WorkBuddy 中重新连接 OpenAgent"}})
        except (ProxyError, OSError, ValueError, TypeError, AttributeError):
            if "id" in message:
                emit({"jsonrpc": "2.0", "id": message["id"], "error": {
                    "code": -32001, "message": "OpenAgent MCP 请求失败，请检查连接或显式刷新登录"}})

    executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="openagent-mcp")
    try:
        for line in sys.stdin:
            try:
                message = json.loads(line)
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise ValueError()
            except ValueError:
                emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "无效的 JSON-RPC 消息"}})
                continue
            if message.get("method") in {"initialize", "notifications/initialized", "notifications/cancelled"}:
                relay(message)
            else:
                executor.submit(relay, message)
    finally:
        transport.startup.discard()
        executor.shutdown(wait=False, cancel_futures=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential", required=True, type=Path)
    args = parser.parse_args()
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    serve(Transport(args.credential))
    # stdin EOF 表示宿主已关闭传输，不能再等待长请求或线程池的退出钩子。
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    raise SystemExit(main())
