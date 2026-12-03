#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fleet hub：phone-home 反向中继（v5.2.11）。

解决手机这类「在 CGNAT / 移动数据后面、入站不可达」节点的连接问题：
主端直接探活手机要经过 Tailscale DERP 中继（200-300ms 且丢包），
探活超时、同步失败。改成手机主动拨出一条 TLS 长连接到 hub，
主端把请求发给 hub，hub 经这条已建立的连接转发给手机，响应原路返回。

架构：
  手机 agent --TLS 长连接（8443，长度前缀 JSON 帧）--> hub --HTTPS--> 主端
  主端 --HTTPS POST/GET（8444）--> hub

- agent 端口（默认 8443）：原始 TLS socket，4 字节大端长度 + JSON 帧。
  agent 先发 hello（节点名 + token），hub 按白名单验签后登记；
  hub 每 20s 发 ping，agent 回 pong；连续 65s 无 pong 即判死、断开。
- 主端 HTTPS 端口（默认 8444）：标准 Streamable-HTTP JSON-RPC，
  与 agent 的 /mcp 完全一致，主端现有 MCPClient 不用改协议，只换 URL。
  路由：POST /mcp/<节点>、GET /mcp/<节点>/（探活）、GET /fleet/health。
  节点未连上 hub 时返回 502（主端据此回退直连）；令牌错返回 401。

认证：复用各节点已有的 Bearer token。hub 只认白名单文件里的
{节点名: token}，主端和 agent 各出一份 token（同一份），
hub 两边都验。白名单文件只放 VPS 上，绝不入库。

TLS：自签 CA + 服务端证书（SAN 含 relay.laoguo.eu.org 与 VPS 公网 IP），
见 docs/ 参考与部署说明。agent 与主端都用 CA 证书校验 hub（cafile），
或用证书指纹 pinning；不校验、不明文——公网端口必须验明 hub 身份，
否则 token 会被中间人收走。

零第三方依赖，只用 Python 标准库（3.6+ 兼容）。
"""

import argparse
import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "5.2.11"

MAX_FRAME = 4 * 1024 * 1024      # 单帧上限 4MB（agent 请求体 1MB、主端响应 2MB，留余量）
HEARTBEAT_INTERVAL = 20          # hub 每 20s 发一次 ping
HEARTBEAT_TIMEOUT = 65           # 65s 无 pong 即判死（3 次 ping + 余量）
REQUEST_TIMEOUT = 120            # hub 等 agent 回复的最长时间（与 exec 的 120s 对齐）
DEFAULT_AGENT_PORT = 8443
DEFAULT_HTTPS_PORT = 8444


class NodeOffline(Exception):
    """节点没连上 hub（请求尚未发给 agent，可以安全回退直连）。"""


class AgentTimeout(Exception):
    """agent 在时限内没回响应（请求可能已执行，不要重发）。"""


def frame_encode(obj):
    """dict -> 4 字节大端长度 + JSON（utf-8）。"""
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if len(data) > MAX_FRAME:
        raise ValueError("帧过大：%d 字节" % len(data))
    return struct.pack(">I", len(data)) + data


def _recv_exact(sock, n):
    """读满 n 字节；对端关闭返回 None；超时抛 socket.timeout。"""
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def frame_decode(sock):
    """从 socket 读一帧。返回 dict；对端关闭返回 None；帧过大抛 ValueError。"""
    raw = _recv_exact(sock, 4)
    if raw is None:
        return None
    (length,) = struct.unpack(">I", raw)
    if length > MAX_FRAME:
        raise ValueError("帧长度 %d 超过上限 %d" % (length, MAX_FRAME))
    data = _recv_exact(sock, length)
    if data is None:
        return None
    return json.loads(data.decode("utf-8"))


def _mask_token(tok):
    t = tok or ""
    if len(t) <= 8:
        return "***"
    return t[:4] + "..." + t[-4:]


class AgentConn(object):
    """一条已登记的 agent 长连接。"""

    def __init__(self, node, sock, addr):
        self.node = node
        self.sock = sock
        self.addr = addr
        self.last_pong = time.time()
        self.last_seen = time.time()
        self._send_lock = threading.Lock()
        self._closed = False

    def send(self, obj):
        data = frame_encode(obj)
        with self._send_lock:
            if self._closed:
                raise NodeOffline(self.node)
            self.sock.sendall(data)

    def close(self):
        with self._send_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class Hub(object):
    """中继本体：agent 长连接注册表 + 主端 HTTPS 转发。"""

    def __init__(self, cert, key, nodes_file, host="0.0.0.0",
                 agent_port=DEFAULT_AGENT_PORT, https_port=DEFAULT_HTTPS_PORT):
        self.cert = cert
        self.key = key
        self.nodes_file = nodes_file
        self.host = host
        self.agent_port = agent_port
        self.https_port = https_port
        self._whitelist = {}          # node -> token
        self._agents = {}             # node -> AgentConn
        self._agents_lock = threading.Lock()
        self._pending = {}            # request id -> (event, box)
        self._pending_lock = threading.Lock()
        self._stop = threading.Event()
        self._ssl_ctx = None

    # -- 白名单 ------------------------------------------------------
    def load_whitelist(self):
        with open(self.nodes_file, encoding="utf-8") as f:
            raw = json.load(f)
        nodes = raw.get("nodes") if isinstance(raw, dict) else None
        if not isinstance(nodes, dict):
            raise ValueError("白名单文件格式错误：顶层需要 {\"nodes\": {\"<名>\": {\"token\": ...}}}")
        wl = {}
        for name, info in nodes.items():
            if not isinstance(info, dict):
                continue
            tok = (info.get("token") or "").strip()
            if name and tok:
                wl[name] = tok
        if not wl:
            raise ValueError("白名单文件里没有可用节点")
        self._whitelist = wl
        return sorted(wl)

    # -- TLS ---------------------------------------------------------
    def _make_ssl_context(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.cert, self.key)
        # 只接受 TLS1.2+；客户端证书不需要（agent 用 hello 帧里的 token 鉴权）。
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        except Exception:
            pass
        return ctx

    # -- agent 长连接 -------------------------------------------------
    def start(self):
        names = self.load_whitelist()
        self._ssl_ctx = self._make_ssl_context()
        print("[hub] 白名单节点：%s" % ", ".join(names), flush=True)
        t = threading.Thread(target=self._agent_listener, daemon=True)
        t.start()
        t = threading.Thread(target=self._heartbeat_loop, daemon=True)
        t.start()
        t = threading.Thread(target=self._reaper_loop, daemon=True)
        t.start()
        # 主端 HTTPS 服务（与 agent 端口分开，避免首字节嗅探的脆弱性）
        handler = self._make_https_handler()
        httpd = ThreadingHTTPServer((self.host, self.https_port), handler)
        httpd.daemon_threads = True
        httpd.socket = self._ssl_ctx.wrap_socket(httpd.socket, server_side=True)
        print("[hub] agent 端口 %s:%d（TLS 帧），主端 HTTPS %s:%d"
              % (self.host, self.agent_port, self.host, self.https_port), flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        self._stop.set()

    def _agent_listener(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.host, self.agent_port))
        srv.listen(64)
        srv.settimeout(1.0)
        print("[hub] agent 监听已启动", flush=True)
        while not self._stop.is_set():
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except Exception as e:
                print("[hub] accept 失败：%r" % (e,), flush=True)
                continue
            t = threading.Thread(target=self._handle_agent, args=(conn, addr),
                                 daemon=True)
            t.start()

    def _register(self, node, conn):
        """新连接顶掉同名旧连接（旧会话未断、新会话已到时必须顶替）。"""
        with self._agents_lock:
            old = self._agents.get(node)
            self._agents[node] = conn
        if old is not None and old is not conn:
            print("[hub] %s 新连接顶掉旧连接" % node, flush=True)
            old.close()

    def _unregister(self, node, conn):
        with self._agents_lock:
            if self._agents.get(node) is conn:
                del self._agents[node]

    def _handle_agent(self, raw_sock, addr):
        node = None
        conn = None
        try:
            raw_sock.settimeout(30)
            sock = self._ssl_ctx.wrap_socket(raw_sock, server_side=True)
            sock.settimeout(HEARTBEAT_TIMEOUT)
            # 首帧必须是 hello（30s 内不到即断开）
            first = frame_decode(sock)
            if not isinstance(first, dict) or first.get("type") != "hello":
                raise ValueError("首帧不是 hello")
            node = (first.get("node") or "").strip()
            token = (first.get("token") or "").strip()
            want = self._whitelist.get(node)
            if not node or not want or token != want:
                try:
                    sock.sendall(frame_encode(
                        {"type": "error", "code": "auth",
                         "message": "节点未在白名单或 token 不对"}))
                except Exception:
                    pass
                print("[hub] %s 鉴权失败（来自 %s），已断开" % (node or "?", addr[0]),
                      flush=True)
                return
            conn = AgentConn(node, sock, addr)
            self._register(node, conn)
            print("[hub] %s 已连上（%s），token %s"
                  % (node, addr[0], _mask_token(token)), flush=True)
            conn.send({"type": "hello-ok", "node": node})
            # 读帧循环：ping 立刻回 pong；request 交给分发；response 对上挂起的请求
            while not self._stop.is_set():
                try:
                    frame = frame_decode(sock)
                except socket.timeout:
                    print("[hub] %s 读超时（%ds 无帧），断开" % (node, HEARTBEAT_TIMEOUT),
                          flush=True)
                    break
                if frame is None:
                    break
                conn.last_seen = time.time()
                ftype = frame.get("type")
                if ftype == "ping":
                    conn.last_pong = time.time()
                    conn.send({"type": "pong", "ts": frame.get("ts")})
                elif ftype == "pong":
                    conn.last_pong = time.time()
                elif ftype == "response":
                    rid = frame.get("id")
                    with self._pending_lock:
                        item = self._pending.get(rid)
                    if item is not None:
                        ev, box = item
                        box["response"] = frame
                        ev.set()
                elif ftype == "hello":
                    pass    # 重复 hello 直接忽略
                else:
                    print("[hub] %s 未知帧类型 %r，忽略" % (node, ftype), flush=True)
        except Exception as e:
            print("[hub] %s 连接异常：%r" % (node or "?", e), flush=True)
        finally:
            if conn is not None:
                self._unregister(node, conn)
                conn.close()
                print("[hub] %s 已断开" % node, flush=True)
            else:
                try:
                    raw_sock.close()
                except Exception:
                    pass

    def _heartbeat_loop(self):
        while not self._stop.is_set():
            time.sleep(HEARTBEAT_INTERVAL)
            with self._agents_lock:
                conns = list(self._agents.values())
            for conn in conns:
                try:
                    conn.send({"type": "ping", "ts": time.time()})
                except Exception:
                    pass    # 发不出去的由 reaper 收走

    def _reaper_loop(self):
        while not self._stop.is_set():
            time.sleep(10)
            now = time.time()
            dead = []
            with self._agents_lock:
                for node, conn in self._agents.items():
                    if now - conn.last_pong > HEARTBEAT_TIMEOUT:
                        dead.append((node, conn))
            for node, conn in dead:
                print("[hub] %s 超过 %ds 无 pong，判死断开" % (node, HEARTBEAT_TIMEOUT),
                      flush=True)
                self._unregister(node, conn)
                conn.close()

    # -- 转发 ----------------------------------------------------------
    def forward(self, node, method, path, headers, body, timeout=REQUEST_TIMEOUT):
        """把一个 HTTP 请求转发给指定节点。返回 (status, headers, body_bytes)。"""
        with self._agents_lock:
            agent = self._agents.get(node)
        if agent is None:
            raise NodeOffline(node)
        rid = uuid.uuid4().hex[:16]
        ev = threading.Event()
        box = {}
        with self._pending_lock:
            self._pending[rid] = (ev, box)
        frame = {"type": "request", "id": rid, "method": method, "path": path,
                 "headers": dict(headers or {}),
                 "body": base64.b64encode(body or b"").decode("ascii")}
        try:
            agent.send(frame)
        except Exception:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise NodeOffline(node)
        ok = ev.wait(timeout)
        with self._pending_lock:
            self._pending.pop(rid, None)
        if not ok:
            raise AgentTimeout(node)
        resp = box.get("response") or {}
        try:
            rbody = base64.b64decode(resp.get("body", ""))
        except Exception:
            rbody = b""
        return int(resp.get("status", 502)), dict(resp.get("headers") or {}), rbody

    def connected_nodes(self):
        with self._agents_lock:
            return sorted(self._agents)

    # -- 主端 HTTPS ----------------------------------------------------
    def _make_https_handler(self):
        hub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                # 访问日志只记方法/路径/状态，不记 token 与请求体
                sys.stderr.write("[hub https] %s %s\n" % (self.command, self.path))

            def _send_json(self, status, obj):
                data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except Exception:
                    pass

            def _read_body(self):
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = 0
                if n <= 0:
                    return b""
                if n > MAX_FRAME:
                    raise ValueError("请求体 %d 超过上限" % n)
                return self.rfile.read(n)

            def _auth_node(self, node):
                """验主端 token：必须是白名单里该节点的 token。"""
                want = hub._whitelist.get(node)
                if want is None:
                    return "unknown"
                auth = (self.headers.get("Authorization") or "").strip()
                if auth.startswith("Bearer "):
                    auth = auth[7:].strip()
                elif self.headers.get("X-Fleet-Token"):
                    auth = self.headers.get("X-Fleet-Token").strip()
                if not auth or auth != want:
                    return "denied"
                return "ok"

            def _fwd_headers(self):
                out = {}
                for k in ("Content-Type", "Accept", "Mcp-Session-Id"):
                    v = self.headers.get(k)
                    if v:
                        out[k] = v
                return out

            def _serve_node(self, node, method, path):
                auth = self._auth_node(node)
                if auth == "unknown":
                    self._send_json(404, {"error": "unknown node: %s" % node})
                    return
                if auth == "denied":
                    self._send_json(401, {"error": "bad token"})
                    return
                try:
                    body = self._read_body() if method == "POST" else b""
                except ValueError as e:
                    self._send_json(413, {"error": str(e)})
                    return
                try:
                    status, hdrs, rbody = hub.forward(
                        node, method, path, self._fwd_headers(), body)
                except NodeOffline:
                    self._send_json(502, {"error": "node offline",
                                          "code": "node_offline"})
                    return
                except AgentTimeout:
                    self._send_json(504, {"error": "agent timeout",
                                          "code": "agent_timeout"})
                    return
                except Exception as e:
                    self._send_json(500, {"error": "hub error: %r" % (e,)})
                    return
                # 原样回 agent 的响应（状态码、Content-Type、Mcp-Session-Id）
                self.send_response(status)
                ctype = hdrs.get("Content-Type") or hdrs.get("content-type") \
                    or "application/json"
                self.send_header("Content-Type", ctype)
                sid = hdrs.get("Mcp-Session-Id") or hdrs.get("mcp-session-id")
                if sid:
                    self.send_header("Mcp-Session-Id", sid)
                self.send_header("Content-Length", str(len(rbody)))
                self.end_headers()
                try:
                    self.wfile.write(rbody)
                except Exception:
                    pass

            def do_POST(self):
                parts = self.path.strip("/").split("/")
                if len(parts) == 2 and parts[0] == "mcp":
                    self._serve_node(parts[1], "POST", "/mcp")
                    return
                self._send_json(404, {"error": "unknown route"})

            def do_GET(self):
                if self.path == "/fleet/health":
                    self._send_json(200, {"status": "ok",
                                          "nodes": hub.connected_nodes()})
                    return
                if self.path == "/":
                    self._send_json(200, {"server": "fleet-hub",
                                          "version": VERSION})
                    return
                parts = self.path.strip("/").split("/")
                if len(parts) == 2 and parts[0] == "mcp":
                    self._serve_node(parts[1], "GET", "/")
                    return
                self._send_json(404, {"error": "unknown route"})

        return Handler


def main():
    ap = argparse.ArgumentParser(description="fleet hub：phone-home 反向中继")
    ap.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    ap.add_argument("--agent-port", type=int, default=DEFAULT_AGENT_PORT,
                    help="agent 长连接端口（默认 8443）")
    ap.add_argument("--https-port", type=int, default=DEFAULT_HTTPS_PORT,
                    help="主端 HTTPS 端口（默认 8444）")
    ap.add_argument("--cert", required=True, help="服务端证书 PEM")
    ap.add_argument("--key", required=True, help="服务端私钥 PEM")
    ap.add_argument("--nodes", required=True,
                    help="白名单 JSON：{\"nodes\": {\"<名>\": {\"token\": ...}}}")
    args = ap.parse_args()
    for p in (args.cert, args.key, args.nodes):
        if not os.path.isfile(p):
            print("[hub] 找不到文件：%s" % p, file=sys.stderr)
            return 2
    hub = Hub(args.cert, args.key, args.nodes, host=args.host,
              agent_port=args.agent_port, https_port=args.https_port)
    print("[hub] fleet-hub v%s 启动" % VERSION, flush=True)
    try:
        hub.start()
    except Exception as e:
        print("[hub] 启动失败：%r" % (e,), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
