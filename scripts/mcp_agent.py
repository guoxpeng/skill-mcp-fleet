#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MCP 副端 Agent（零依赖 · 纯 Python 标准库）
============================================
在任意 Linux 设备（NAS / 飞牛 OS / 树莓派 / 云主机…）本机运行，
把「本机 shell + 文件读写 + Docker + systemd」暴露为 MCP 工具，
供 WorkBuddy（MCP 主端）通过 HTTP 远程调用。

特点：
  * 纯标准库，不需要 pip install 任何东西
  * 命令在设备本机直接执行，不经 SSH
  * 双传输：Streamable HTTP (POST /mcp) + SSE (GET /sse)
  * 工具名可加前缀（tool_prefix），多设备共用一套代码
  * 兼容旧名（nas_exec 等）作为别名

启动：
  python3 mcp_agent.py --host 0.0.0.0 --port 3100

工具（默认无前缀）：
  exec           执行 shell 命令（支持 sudo 提权）
  read           读文件（支持行范围）
  write          写 / 追加文件
  edit           替换文件中文本块
  list_dir       列目录
  docker_ps      列出容器
  docker_logs    查看容器日志
  docker_restart 重启容器
  systemctl      管理 systemd 服务
  service_logs   查看 systemd 服务日志（journalctl）
  sysinfo        系统概览
  http_get       本机发起 HTTP 请求
"""

import argparse
import base64
import hashlib
import json
import os
import re
import hmac
import ipaddress
import locale
import shlex
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import uuid
import io
import urllib.parse
import urllib.request
import urllib.error
try:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
except ImportError:
    # Python 3.6 没有 ThreadingHTTPServer（3.7+ 才有），手动构造
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from socketserver import ThreadingMixIn
    class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
        pass
try:
    from fleet_proto import (MailEngine, DiscoveryLayer, MessageDelivery,
                             SyncEngine, PeerHealth,
                             DEFAULT_DISCOVER_PORT, PROTO_VERSION)
    _HAS_PROTO = True
except ImportError:
    _HAS_PROTO = False

# v5.0: Web Dashboard 单文件页面（零 CDN 依赖）
try:
    from dashboard_html import DASHBOARD_HTML
    _HAS_DASHBOARD = True
except ImportError:
    _HAS_DASHBOARD = False

# v5.2: 安全核心与 Agent 智能层（可选依赖，缺失时优雅降级）
try:
    import fleet_core as _core
    _HAS_CORE = True
except Exception:                       # pragma: no cover - 文件缺失/导入失败
    _core = None
    _HAS_CORE = False
try:
    import fleet_agent as _agent_layer
    _HAS_AGENT = True
except Exception:                       # pragma: no cover
    _agent_layer = None
    _HAS_AGENT = False

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "mcp_agent_config.json")

# 日志行缓冲：副端是被 nohup/systemd 拉起的常驻进程，stdout 重定向到文件时
# 默认是块缓冲，启动横幅和诊断信息会一直卡在缓冲区里；进程被 kill 时直接丢失，
# 表现为 agent.log 一直是空的。这里强制行缓冲。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(line_buffering=True)
    except Exception:
        pass

DEFAULT_CONFIG = {
    "name": "node",             # 副端标识（显示在状态页与 serverInfo）
    "tool_prefix": "",          # 工具名前缀，如 "nas_"；留空则用裸名（exec/read/...）
    "version": "5.2.11",
    "sudo_password": "",        # 留空且非 root 时会尝试免密 sudo
    "work_dir": "/",            # 默认工作目录
    "command_timeout": 120,     # 秒
    "max_output_bytes": 200000, # 单次输出上限，防止刷爆上下文
    "allowed_roots": ["/"],     # 文件读写允许的路径前缀（安全边界）
    "enable_docker": True,      # 无 Docker 的设备可关掉
    "login_shell": False,       # False=shell -c；True=shell -lc（会 source /etc/profile）
                                # **默认必须是 False**（v5.2.7）：iStoreOS / OpenWrt 的
                                # /etc/profile 会打印开机横幅，于是每一条 exec 的输出
                                # 都被 9 行 ASCII 艺术污染，`| jq` / `$(...)` / cp 的
                                # stat 解析全部失败（真机实测）。需要 profile 里的 PATH
                                # 时才打开；交互式 shell 走 shell_open 的 -l，不受影响。
    # ---- 网关模式（v5.2.10）------------------------------------------------
    # True 时本节点的 /mcp 同时代理所有已配对节点：对端工具以 `节点__工具`
    # 出现，本机工具仍是裸名（不破坏已有配置）。默认关——它是一个入口，
    # 开了等于「这一个 token 能操作全网」，要用户自己决定。
    "gateway": False,
    "gateway_nodes": [],        # 空=全部 peer；也可写 ["nas","pi"] 只暴露部分
    "gateway_tools": "core",    # core=常用子集 / all=全量 / "exec,read" 自定义
    "gateway_cache_sec": 300,   # 工具清单缓存（拉一次要 N 个往返，别每次 list 都拉）
    # 单台对端拉 tools/list 的预算，三次往返（initialize/initialized/list）
    # **共用**这一份。对端自己也是网关时会连带等它的对端，所以不能给太长：
    # 这里给多长，客户端的 tools/list 就可能等多久。
    "gateway_list_timeout": 4,
    "gateway_list_wait": 6,     # 整轮聚合的总等待上限（超出就本轮跳过那台）
    "gateway_call_timeout": 130,
    # ---- 访问控制（v3.0）--------------------------------------------------
    # 非空则所有请求必须带 Authorization: Bearer <token>（或 X-Fleet-Token）。
    # 副端以 root 运行、exec 等于 root shell，走公网隧道时**必须**设置。
    "auth_token": "",
    # 可选来源 IP 白名单，支持单个 IP 或 CIDR。留空 = 不限制。
    # 例：["192.168.1.0/24", "10.8.0.2"]
    "allow_ips": [],
    # ---- 加固项（v3.1）----------------------------------------------------
    # True 时空 auth_token 直接拒绝启动（隧道/公网场景必开，内网建议开）。
    "require_auth": False,
    # CORS 白名单。留空 = 完全不发 CORS 响应头（默认，最安全）。
    # MCP 客户端是程序不是浏览器，本就不需要 CORS；
    # 只有确有浏览器端调用需求时，才填具体来源，如 ["http://localhost:3000"]。
    "cors_allow_origins": [],
    # v5.0.7: 只读模式（审计观察节点）。True 时 exec/write/edit 等变更类
    # 工具调用全部拒绝；tools/list 仍返回完整清单（工具数声明不变，拒绝
    # 发生在调用层并计入审计日志）。命令行 --read-only 可直接开启。
    "read_only": False,
    # 单请求体上限（字节），防止 Content-Length 撑爆内存/线程。
    "max_body_bytes": 1048576,       # 1 MB
    # SSE 并发连接上限，防止线程被常驻连接打满。
    "max_sse_conns": 16,
    # v5.0.7: 并发连接总数上限（信号量，连接级）——ThreadingHTTPServer 每连接
    # 一线程且无上限，网络扫描/并发洪水可打满线程。SSE 常驻连接也占槽位，
    # 默认 64 保证 SSE(16) 之外仍有 48 个普通请求额度。超限连接直接 503。
    "max_http_threads": 64,
    # ---- 对等消息（v5.0.3）------------------------------------------------
    # /fleet/mail 入站消息限流（每分钟令牌数）。与工具层限流独立——节点间
    # 消息（广播一条 = 每个 peer 一次 POST + 投递重试）天然比人工调用高频，
    # 默认 600/min 足够 10 节点规模，配对的失控节点也塞不爆磁盘。
    "mail_rate_per_min": 600,
    # inbox 容量硬上限（条数）。超出后拒收并返回 507，防止消息 flooding
    # 耗尽磁盘（正常使用远达不到；配合 maintenance compaction 长期稳定）。
    "max_inbox_msgs": 5000,
    # ---- 稳定性（v3.4）----------------------------------------------------
    # 单连接空闲多少秒后断开。原来没有超时：隧道/NAT 留下的半开连接会永久占住线程，
    # 日积月累把 agent 拖到无响应（进程还在，保活守护看不出来）。
    "socket_timeout": 300,
    # ---- 对等互控（v3.5）--------------------------------------------------
    # 不再区分主端/副端：每个节点既能被连，也能通过 peer_* 工具去连别的节点。
    "peer_tools": True,         # False = 不暴露 peers/peer_call/peer_add/peer_remove
    "peer_max_hops": 3,         # A→B→C… 最多转几跳，防止互相转发成环
    "self_url": "",             # 别的节点回连本机用的地址；留空=自动（隧道地址 > 内网 IP）
    # ---- Tailscale 自动组网（v4.0）-----------------------------------------
    "tailnet_auto_mesh": True,  # 启动时自动发现 tailnet 上的 fleet 节点并 peer_add
    "tailnet_name": "",         # tailscale up --login-server 或 tailnet 名（留空=用已登录的）
    "tailnet_scan_interval": 60,# 每 N 秒扫一次 tailnet 发现新节点
    "tailnet_auto_trust": True, # 同 tailnet 的节点自动互信（Tailscale 端到端加密），省去逐对配 token
    # ---- Agent 协作（v4.0）------------------------------------------------
    "collab_tools": True,       # 暴露 caps/mesh_caps/delegate/group_* 工具
    # ---- 安全加固 + 可观测性（v4.0）----------------------------------------
    "audit_log": True,          # 记录 peer_call/msg_send 到 audit.log
    "rate_limit_per_min": 120,  # 每节点入站 peer_call 每分钟上限（令牌桶）
    # ---- v4.2: 连接模式 + 控制模式 -----------------------------------------
    # connection_mode: permanent=长期(开机自启), temporary=临时(TTL 到自动退出)
    "connection_mode": "permanent",
    # ttl: 临时模式自动退出秒数（0=不自动退出，手动 Ctrl-C）
    "ttl": 0,
    # control_mode: direct=远程 agent 直接控制, assisted=本机 agent 辅助审查
    "control_mode": "direct",
    # assisted_allow: assisted 模式下远程 agent 可直接调的工具（安全白名单）
    "assisted_allow": ["sysinfo", "list_dir", "read", "msg_send", "msg_recv",
                       "msg_history", "peers", "peer_info", "caps", "mesh",
                       "node_mode", "request_assist"],
    # assisted_queue: 本机 agent 待处理的辅助请求队列文件
    "assisted_queue": "",
    # ---- v5.2: 身份 / 签名 / 策略 / 审计 / Agent 智能层 -------------------
    # 数据目录：身份、任务、审计、指标都放这里；留空 = 配置所在目录。
    "data_dir": "",
    # 要求所有跨节点请求必须携带 v5.2 签名（公网/多用户场景建议 True）。
    # 旧 token 鉴权在 compat_v5=True 时仍接受，便于与 v5 节点混跑。
    "require_signature": False,
    "compat_v5": True,
    # TLS 证书/私钥路径（installer --tls auto 写入）
    "tls_cert": "",
    "tls_key": "",
    # ---- v5.2.11: phone-home 反向连接（hub）--------------------------------
    # 本节点主动拨出到 hub（TLS 长连接），hub 把主端请求转发过来。
    # 留空 = 不启用（直连 HTTP 服务不受影响，仍是 fallback）。
    # hub_url 格式：host:port 或 tls://host:port（默认端口 8443）。
    # hub_cafile：校验 hub 证书的 CA（自签 CA 的公开证书）；hub_fingerprint：
    #  hub 服务端证书的 SHA256 指纹（冒号分隔或连续十六进制），cafile 为空时用它。
    # 两者都空 = 拒绝启动 hub 连接（不明文、不跳过校验）。
    "hub_url": "",
    "hub_cafile": "",
    "hub_fingerprint": "",
    # 运行模式：off=不启用自对话工具；local=启用提示词与任务记录；
    # assist=允许本机编排器执行只读任务（默认最保守）
    "agent_autonomy": "local",
    # 自对话任务记录上限（条），防磁盘膨胀
    "max_task_events": 2000,
    # 审计哈希链与旧日志的最大字节数
    "max_audit_bytes": 5242880,
    # 中继模式：本节点可为无公网入口的节点转发消息（需显式开启）
    "relay_enabled": False,
    # 低资源模式（手机/软路由）：关闭 Docker 工具、缩小限制
    "lite": False,
    # v5.2: 非 loopback 监听且无 token 时自动生成并写入（安全默认）
    "auto_secure": True,
}


_CONFIG_LOAD_ERROR = ""


def load_config():
    """读配置。解析失败时记下原因，由 die_if_config_corrupt 决定是否拒绝启动。

    损坏的配置**不能静默用默认值继续跑**：默认值里没有 auth_token，节点会
    以「无鉴权」姿态监听，而用户以为自己还开着鉴权——这比直接挂掉危险得多。
    """
    global _CONFIG_LOAD_ERROR
    _CONFIG_LOAD_ERROR = ""
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            _CONFIG_LOAD_ERROR = str(e)
            print("[warn] 读配置失败，用默认值: %s" % e, file=sys.stderr)
    # v5.2.7 迁移：`login_shell` 的默认值从 True 改成 False。
    # 这个键是**安装器写进配置**的，不是用户手填的；而它在 iStoreOS / OpenWrt 上
    # 会把 /etc/profile 的开机横幅塞进每一条 exec 输出（真机实测：`fleet exec X
    # "uname -s"` 返回 9 行 ASCII 艺术 + Linux，`fleet cp` 连 stat 都解析不出来）。
    # 只迁移一次：落盘一个标记，用户之后手动改回 true 不会被反复打回。
    if cfg.get("login_shell") is True and not cfg.get("_login_shell_migrated"):
        cfg["login_shell"] = False
        cfg["_login_shell_migrated"] = True
        try:
            if os.path.exists(CONFIG_PATH):
                save_config(cfg)
                print("[info] 已关闭 login_shell：登录 shell 会把 /etc/profile 的"
                      "横幅混进每条命令输出；要恢复请手动改 true 并删 _login_shell_migrated",
                      file=sys.stderr)
        except Exception:
            pass
    return cfg


def die_if_config_corrupt():
    """配置损坏则拒绝启动（退出码 2），并打印可操作的修复指引。"""
    if not _CONFIG_LOAD_ERROR:
        return
    print("", file=sys.stderr)
    print("[FATAL] 配置文件解析失败，拒绝启动：%s" % CONFIG_PATH, file=sys.stderr)
    print("        原因：%s" % _CONFIG_LOAD_ERROR, file=sys.stderr)
    print("", file=sys.stderr)
    print("        用默认值继续跑会让本节点以「无鉴权」姿态监听，", file=sys.stderr)
    print("        所以这里选择直接停下，而不是带病上岗。", file=sys.stderr)
    print("", file=sys.stderr)
    print("        修复：", file=sys.stderr)
    print("          1) 看文件哪里坏了：  python3 -c \"import json;json.load(open('%s'))\""
          % CONFIG_PATH, file=sys.stderr)
    print("          2) 备份后重装节点：  cp %s %s.broken && sh install.sh --name <名字>"
          % (CONFIG_PATH, CONFIG_PATH), file=sys.stderr)
    print("          3) 已装好的节点也可先手工补一个合法 JSON（至少保留 auth_token）",
          file=sys.stderr)
    sys.exit(2)


def save_config(cfg):
    """写回配置文件，并**无条件**收紧权限为 0600。

    配置里有 auth_token（可能还有 sudo_password）。0644 意味着同机任何用户
    都能读到它 —— 所以权限不能只在「首次安装」时设一次，必须每次写都收紧。
    """
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except Exception as e:
        print("[warn] 写配置失败: %s" % e, file=sys.stderr)
        return False
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass
    return True


def gen_token():
    """生成 32 字节 urlsafe 随机令牌（约 43 字符），不含引号/特殊字符。"""
    return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")


CFG = load_config()
SERVER_NAME = CFG.get("name", "node")
# 版本以代码为准：配置文件里的 version 是安装当时写的，重装时不覆盖，会显示成旧版本
AGENT_VERSION = DEFAULT_CONFIG["version"]
SERVER_VERSION = AGENT_VERSION
_STARTED_AT = time.time()       # 进程启动时刻：/health 报 uptime，看门可判「刚重启过」
PREFIX = CFG.get("tool_prefix", "") or ""
PROCESS_START = time.time()

# 无 fleet_agent 模块时的最小操作手册（保证任何客户端都能拿到指引）
FALLBACK_INSTRUCTIONS = """你是 MCP Fleet 节点「%s」上的操作 Agent。

工作方式：先观察（sysinfo/ps/docker_ps/service_logs/net_check/peers），再计划，
然后执行，最后自检。查询类工具优先；变更类操作要先说明影响并取得用户确认。

工具：exec/exec_async（命令）、read/write/edit/list_dir/search（文件）、
docker_*（容器）、systemctl/service_logs（服务）、ps/kill/net_check（诊断）、
peers/peer_call/mesh（跨节点）、msg_*（消息）、caps/delegate（委派）、
fleet_plan/fleet_reflect/fleet_review（自对话）。

安全红线：不执行 rm -rf /、mkfs、dd of=/dev/*、关机等危险命令；不泄露 token/
私钥/邀请码；跨设备操作前确认目标节点与验收标准。""" % (SERVER_NAME)


# 容器/自定义部署可用环境变量覆盖数据目录（Docker compose 传 /data）
DATA_DIR = os.environ.get("MCP_FLEET_DATA") or CFG.get("data_dir") or HERE
try:
    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
except Exception:
    pass

IDENTITY = None
REPLAY_GUARD = None
AUDIT_CHAIN = None
METRICS = None
EXEC_POLICY = None
TASK_STORE = None


def _looks_like_chain(path):
    """这个文件是哈希链（JSONL）还是人类可读的纯文本日志？"""
    try:
        with io.open(path, "rb") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    return False
                return isinstance(rec, dict) and "hash" in rec and "idx" in rec
    except (OSError, IOError):
        return False
    return False


def _audit_chain_path():
    """哈希链审计文件的路径。

    **历史坑（默认安装上 `fleet audit` 永远失败）**：链文件原来写死成
    `DATA_DIR/audit.log`，而人类可读的纯文本审计日志也叫 `audit.log`；
    没配 `data_dir` 时 `DATA_DIR == HERE`，两者**是同一个文件**。于是：

    - 纯文本行让链的 `_read_tail_state()` 解析失败 → 每次 `append()` 都抛
      「审计链末尾记录损坏」，链**一条都没写进去**（静默，因为外面套了 try）；
    - `verify()` 读到第一行不是 JSON → 永远返回 `(False, 0)`，
      `fleet audit` 报 `ok:false`、`fleet doctor` 报审计「损坏」——
      全是假警报，而且用户无从修。

    现在链单独一个文件名；只有老文件确实是合法链时才继续用（不丢历史）。
    """
    old = os.path.join(DATA_DIR, "audit.log")
    new = os.path.join(DATA_DIR, "audit.chain.jsonl")
    if os.path.exists(new):
        return new
    if os.path.exists(old) and _looks_like_chain(old):
        return old                      # 老节点：链就在 audit.log 里，别丢
    return new


if _HAS_CORE:
    try:
        IDENTITY = _core.Identity.load_or_create(os.path.join(DATA_DIR, "identity.json"))
    except Exception as _e:
        print("[warn] 节点身份初始化失败（降级为 token 模式）: %s" % _e, file=sys.stderr)
    REPLAY_GUARD = _core.ReplayGuard()
    METRICS = _core.Metrics()
    try:
        EXEC_POLICY = _core.ExecPolicy.with_defaults(CFG.get("exec_policy") or {})
    except Exception as _e:
        print("[warn] 执行策略初始化失败，使用默认策略: %s" % _e, file=sys.stderr)
        EXEC_POLICY = _core.ExecPolicy.default()
    try:
        AUDIT_CHAIN = _core.AuditChain(_audit_chain_path())
    except Exception as _e:
        print("[warn] 审计链初始化失败，降级为旧审计: %s" % _e, file=sys.stderr)

if _HAS_AGENT:
    try:
        TASK_STORE = _agent_layer.TaskStore(os.path.join(DATA_DIR, "agent"))
    except Exception as _e:
        print("[warn] 任务存储初始化失败，自对话降级: %s" % _e, file=sys.stderr)



def _is_root():
    try:
        return os.geteuid() == 0
    except AttributeError:      # Windows 下没有 geteuid
        return False


def _truncate(s):
    limit = int(CFG.get("max_output_bytes", 200000))
    b = s.encode("utf-8", "ignore")
    if len(b) <= limit:
        return s
    return b[:limit].decode("utf-8", "ignore") + "\n...[输出已截断，共 %d 字节]" % len(b)


# ---------------------------------------------------------------------------
# 访问控制（v3.0）
#   副端以 root 运行，exec 等于一个 root shell。内网裸奔尚可接受，
#   一旦通过 cloudflared 之类的公网隧道暴露，**必须**开 token 鉴权。
# ---------------------------------------------------------------------------
AUTH_FAILS = {}          # {ip: [失败次数, 首次失败时间戳]}
AUTH_FAIL_LIMIT = 10     # 60 秒内失败超过这个数就拖慢响应
AUTH_FAIL_WINDOW = 60


def _norm_net(item):
    """把 "192.168.1.0/24" / "10.0.0.5" 归一成 ipaddress 网络对象；非法返回 None。"""
    s = str(item or "").strip()
    if not s:
        return None
    try:
        if "/" in s:
            return ipaddress.ip_network(s, strict=False)
        return ipaddress.ip_network(s + ("/32" if ":" not in s else "/128"), strict=False)
    except ValueError:
        return None


def _ip_allowed(ip):
    """allow_ips 为空 → 放行；否则必须在白名单内。"""
    nets = CFG.get("allow_ips") or []
    if not nets:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for item in nets:
        net = _norm_net(item)
        if net is None:
            continue
        # 只比较同族，避免 IPv4 地址去匹配 IPv6 网段
        if net.version == addr.version and addr in net:
            return True
    return False


def _note_auth_fail(ip):
    now = time.time()
    cnt, first = AUTH_FAILS.get(ip, [0, now])
    if now - first > AUTH_FAIL_WINDOW:
        cnt, first = 0, now
    cnt += 1
    AUTH_FAILS[ip] = [cnt, first]
    if cnt > AUTH_FAIL_LIMIT:
        time.sleep(1.0)          # 简单拖慢暴力破解，不阻塞其他来源
    if cnt == AUTH_FAIL_LIMIT:
        print("[warn] 来自 %s 的鉴权失败已达 %d 次，可能存在探测/爆破" % (ip, cnt),
              file=sys.stderr)


def _token_of(headers):
    """从请求头取 token：优先 Authorization: Bearer，其次 X-Fleet-Token。"""
    raw = (headers.get("Authorization") or "").strip()
    if raw:
        parts = raw.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        if len(parts) == 1 and parts[0].lower() not in ("bearer",):
            return parts[0].strip()
    return (headers.get("X-Fleet-Token") or "").strip()


def check_access(ip, headers):
    """返回 None 表示放行；否则返回 (http_code, 给用户看的说明)。"""
    if not _ip_allowed(ip):
        _note_auth_fail(ip)
        return 403, "来源 IP %s 不在 allow_ips 白名单内" % ip
    tok = CFG.get("auth_token") or ""
    if not tok:
        return None
    got = _token_of(headers)
    # 常数时间比较，避免按字符猜测。
    # 必须比 bytes：HTTP 头按 latin-1 解码，请求头里塞非 ASCII 字节会让
    # compare_digest(str, str) 抛 TypeError —— 一条可被外部触发的未捕获异常路径。
    if got and hmac.compare_digest(got.encode("utf-8", "surrogateescape"),
                                   tok.encode("utf-8", "surrogateescape")):
        AUTH_FAILS.pop(ip, None)
        return None
    _note_auth_fail(ip)
    if not got:
        return 401, "缺少凭据。请在请求头带 Authorization: Bearer <token>"
    return 401, "token 不正确"


# ---------------------------------------------------------------------------
# v5.2: 公钥查表 + 请求签名校验
# ---------------------------------------------------------------------------
def _peer_public_key(node_id):
    """按 node_id / fingerprint 在 peers.json 中查已配对公钥；查不到返回 ""。"""
    if not node_id:
        return ""
    try:
        nodes = load_peers().get("nodes", {})
    except Exception:
        return ""
    for _name, info in nodes.items():
        if not isinstance(info, dict):
            continue
        if info.get("node_id") == node_id:
            return info.get("public_key") or info.get("pubkey") or ""
        if (info.get("fingerprint") or "") == node_id:
            return info.get("public_key") or info.get("pubkey") or ""
    return ""


def _request_path(raw_path):
    """签名基串里的路径规范：去掉 query、末尾斜杠；根路径为 "/"。"""
    return (raw_path or "/").split("?")[0].rstrip("/") or "/"


def _sign_outbound_headers(method, path, body):
    """给跨节点请求附加 v5.2 签名头；没有身份时返回空 dict（降级 token）。"""
    if not (_HAS_CORE and IDENTITY):
        return {}
    try:
        return _core.sign_request(IDENTITY, method, _request_path(path), body or b"")
    except Exception:
        return {}



def _check_path(p):
    """安全边界：只允许 allowed_roots 下的路径。

    用 realpath 而非 abspath —— abspath 不解析软链，在允许目录里放一个
    指向 /etc/shadow 的软链即可逃逸（cat/sed 会跟随软链），等于没拦。
    另请注意：本边界只作用于 read/write/edit/list_dir，**不约束 exec**，
    默认 allowed_roots=["/"] 时它提供零实际保护。
    """
    roots = CFG.get("allowed_roots") or ["/"]
    ap = os.path.realpath(p)
    for r in roots:
        rr = "/" if str(r) == "/" else os.path.realpath(r)
        # 用 os.sep 拼后缀：硬写 "/" 在 Windows 上拼不出 "\"，前缀判断会永远失败
        # （Linux 下 os.sep 就是 "/"，与原行为完全等价）
        if rr == "/" or ap == rr or ap.startswith(rr.rstrip("/\\") + os.sep):
            return ap
    raise ValueError("Path not in allowed roots / 路径不在允许范围内: %s" % ap)


def _which(cmd):
    for d in (os.environ.get("PATH") or "").split(os.pathsep):
        f = os.path.join(d, cmd)
        if os.path.isfile(f) and os.access(f, os.X_OK):
            return f
    return None


# ---------------------------------------------------------------------------
# 命令执行
# ---------------------------------------------------------------------------
def _is_windows():
    return os.name == "nt"


def _decode_output(b):
    """解码子进程字节输出：先试 UTF-8，失败再试系统编码。

    中文 Windows 上 cmd 默认输出 GBK，直接 decode("utf-8", "ignore")
    会把中文吞成乱码。这里按 utf-8 -> 系统编码 -> utf-8(ignore) 顺序试。
    """
    if isinstance(b, str):
        return b
    b = bytes(b or b"")
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        enc = locale.getpreferredencoding(False) or "gbk"
        return b.decode(enc)
    except Exception:
        return b.decode("utf-8", "ignore")


RUN_BUF_MAX = 1048576      # 单次同步 exec 输出上限 1MB（超出截断并提示）


_SHELL_BIN = []


def _shell_bin():
    """挑一个真能用的 shell。

    不能硬编码 bash：OpenWrt / iStoreOS / Alpine 默认只有 busybox 的 ash，
    写死 bash 的话这些设备上**每一个 exec 都会失败**，报「找不到 shell」——
    而它们恰恰是「软路由当节点」的主要目标。
    """
    if _SHELL_BIN:
        return _SHELL_BIN[0]
    import shutil
    for cand in ("/bin/bash", "/usr/bin/bash", "/bin/sh", "/usr/bin/sh",
                 "/bin/ash", "/usr/bin/ash"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            _SHELL_BIN.append(cand)
            return cand
    for name in ("bash", "sh", "ash"):
        found = shutil.which(name)
        if found:
            _SHELL_BIN.append(found)
            return found
    _SHELL_BIN.append("sh")           # 最后兜底：POSIX 保证有 sh
    return "sh"


def _wrap(cmd, sudo=False):
    """把命令包成最终交给 shell 执行的字符串。全部用字符串拼接，避免 % 吃掉花括号。

    SEC-05：密码**绝不**出现在命令行字符串里。命令行对同机所有用户可见
    （`ps aux` 一行就看完），把密码 echo 进去等于把 sudo 密码写在公告板上。
    这里只生成 `sudo -S <shell> -c <cmd>`，密码由调用方经 stdin 第一行喂进去
    （见 _sudo_stdin_prefix）——`sudo -S` 只读第一行当密码，剩下的 stdin
    仍然流向命令本身，所以带 stdin 的命令不受影响。
    """
    sh = _shell_bin()
    # **默认不登录**（v5.2.7）。`-lc` 会 source /etc/profile，而 iStoreOS / OpenWrt
    # 的 /etc/profile 会打印开机横幅：真机上 `fleet exec istoreos "uname -s"`
    # 返回的是 9 行 ASCII 艺术 + `Linux`，脚本里 `| jq` / `grep` 全废。
    # 交互式 shell 仍然走 `shell_open` 的 `-l`（那里横幅是**应该**看到的）。
    # 需要 profile 里的 PATH 时把 login_shell 打开即可。
    flag = "-lc" if CFG.get("login_shell", False) else "-c"
    if not sudo or _is_root():
        return sh + " " + flag + " " + shlex.quote(cmd)
    if CFG.get("sudo_password"):
        return "sudo -S " + sh + " " + flag + " " + shlex.quote(cmd)
    # 没配密码：尝试免密 sudo（-n），失败会明确报错，不会卡住
    return "sudo -n " + sh + " " + flag + " " + shlex.quote(cmd)


def _sudo_stdin_prefix():
    """SEC-05：`sudo -S` 用的 stdin 前缀（密码行）。

    调用方把它拼在原 stdin 之前。`sudo -S` 只消费第一行当密码，余下字节
    原样转给子命令，所以 `cat > f` 这类吃 stdin 的命令语义不变。
    """
    pw = CFG.get("sudo_password") or ""
    if not pw:
        return b""
    return (pw + "\n").encode("utf-8")


def _kill_tree(p):
    """杀掉子进程及其整个进程组（POSIX）；Windows 退化为 kill。"""
    if p is None:
        return
    try:
        if not _is_windows():
            os.killpg(p.pid, signal.SIGKILL)
        else:
            p.kill()
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def _run_capped(p, stdin_bytes, timeout, cap=None, err_cap=65536):
    """喂 stdin + 收输出，但**输出到上限就丢弃**，返回 (out, err, truncated)。

    为什么不能直接用 `p.communicate(timeout=t)`：它把 stdout/stderr 全收进内存，
    等返回之后才轮得到截断。也就是说 `yes` / `cat /dev/urandom` 在 timeout
    （默认 120s）到点之前，早就把设备的内存吃满了——软路由只有几百 MB，
    事后截断纯属自我安慰。必须在**读的时候**就限流：超了继续读（否则子进程
    写满管道会卡住，wait 永远不返回），但不再往内存里留。
    """
    if cap is None:
        cap = RUN_BUF_MAX
    out_chunks, err_chunks = [], []
    totals = {"out": 0, "err": 0}
    state = {"truncated": False}
    lock = threading.Lock()

    def reader(pipe, chunks, key, limit):
        try:
            while True:
                b = pipe.read(65536)
                if not b:
                    break
                with lock:
                    room = limit - totals[key]
                    if room > 0:
                        chunks.append(b[:room])
                    else:
                        state["truncated"] = True
                    totals[key] += len(b)
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def writer():
        try:
            if stdin_bytes:
                p.stdin.write(stdin_bytes)
                p.stdin.flush()
        except Exception:
            pass
        finally:
            try:
                p.stdin.close()
            except Exception:
                pass

    threads = []
    if p.stdout is not None:
        t = threading.Thread(target=reader, args=(p.stdout, out_chunks, "out", cap))
        t.daemon = True
        t.start()
        threads.append(t)
    if p.stderr is not None:
        t = threading.Thread(target=reader, args=(p.stderr, err_chunks, "err", err_cap))
        t.daemon = True
        t.start()
        threads.append(t)
    if p.stdin is not None:
        t = threading.Thread(target=writer)
        t.daemon = True
        t.start()
        threads.append(t)

    timed_out = False
    try:
        p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(p)
        try:
            p.wait(timeout=5)
        except Exception:
            pass
    # 子进程已退出/被杀，管道会 EOF，读线程自然收尾；给它们一点时间把残留读完
    for t in threads:
        t.join(timeout=5)
    return (b"".join(out_chunks), b"".join(err_chunks),
            state["truncated"], timed_out, totals)


def run_local(command, sudo=False, timeout=None, work_dir=None, stdin=None):
    """在设备本机执行命令，返回 (exit_code, stdout, stderr)。"""
    t = timeout or CFG.get("command_timeout", 120)
    wd = work_dir or CFG.get("work_dir") or "/"
    if _is_windows():
        # Windows 没有 bash（System32 下的 bash.exe 是 WSL 桩，调它只会吐 wsl 帮助），
        # 直接走 cmd /c；sudo 在 Windows 下无意义，忽略。
        argv = ["cmd", "/c", command]
    else:
        argv = [_shell_bin(), "-c", _wrap(command, sudo=sudo)]
    p = None
    try:
        # SEC-05：sudo 密码经 stdin 第一行喂给 `sudo -S`，不进命令行字符串。
        # 没有密码时 stdin 保持原样（None → DEVNULL，不阻塞读 stdin 的命令）。
        stdin_bytes = stdin.encode("utf-8") if stdin is not None else b""
        if sudo and not _is_windows():
            stdin_bytes = _sudo_stdin_prefix() + stdin_bytes
        # POSIX 下放进独立进程组：超时时整组杀掉。原来只杀 bash，
        # 它拉起的子孙进程（如 `ping`、`tail -f`、后台服务）会成孤儿继续跑，
        # 还可能攥着管道让 communicate 迟迟不返回，请求线程被拖住。
        p = subprocess.Popen(
            argv,
            cwd=wd if os.path.isdir(wd) else None,
            stdin=subprocess.PIPE if stdin_bytes else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=not _is_windows(),
        )
        out, err, truncated, timed_out, totals = _run_capped(p, stdin_bytes, t)
        if timed_out:
            return (-1, _decode_output(out),
                    (_decode_output(err) + "\n[超时 %ss 被终止]" % t).lstrip())
        code, so, se = p.returncode, _decode_output(out), _decode_output(err)
        # 输出上限在**读取时**就已经生效（见 _run_capped）：超出的部分被丢弃，
        # 这里只负责把「被截断了」这件事明确告诉调用方。
        if truncated:
            se += ("\n[输出超 1MB 已截断（实际 %d 字节 stdout / %d 字节 stderr）；"
                   "大输出请用 exec_async + exec_poll 分页取]"
                   % (totals.get("out", 0), totals.get("err", 0)))
        return (code, so, se)
    except FileNotFoundError:
        return -1, "", "[执行失败] 找不到 shell（Windows 需 cmd，POSIX 需 bash）"
    except Exception as e:
        return -1, "", "[执行异常] %r" % (e,)


def fmt_result(code, out, err):
    txt = "[exit %s]\n%s" % (code, out)
    if err.strip():
        txt += "\n--- stderr ---\n" + err
    if code != 0 and "sudo" in err and "password" in err.lower():
        txt += "\n[提示] sudo 需要密码，请在 mcp_agent_config.json 配置 sudo_password"
    return _truncate(txt)


# ---------------------------------------------------------------------------
# 异步命令（v3.2）：exec_async 启动后台任务，exec_poll 取增量输出，
# exec_result 等待完成，exec_kill 终止。主端不用吊死在长任务上。
# ---------------------------------------------------------------------------
JOBS = {}
JOBS_LOCK = threading.Lock()
JOB_BUF_MAX = 1048576      # 单任务输出上限 1MB，超了丢弃最老内容
JOB_TTL = 3600             # 已完成任务保留 1 小时


def _job_sweep():
    now = time.time()
    with JOBS_LOCK:
        for jid in [k for k, j in JOBS.items()
                    if j.get("end") and now - j["end"] > JOB_TTL]:
            JOBS.pop(jid, None)


def _job_reader(job):
    """后台线程：持续读子进程输出，结束时记录 exit code。

    直接 `os.read` 裸 fd，**不用** `BufferedReader.read(n)`：后者会凑满 n 字节
    才返回，配合非阻塞模式就变成「读一块 → BlockingIOError → sleep(50ms)」，
    吞吐被死死钉在 64KB/50ms ≈ 1.3MB/s（实测 20MB 要 13.8 秒）。
    裸 `os.read` 有数据就立刻返回，天然增量，又不丢吞吐。
    """
    fd = job["proc"].stdout.fileno()
    try:
        while True:
            try:
                chunk = os.read(fd, 65536)
            except InterruptedError:
                continue
            except OSError:
                break
            if not chunk:
                break                      # EOF
            with job["lock"]:
                job["buf"] += chunk
                # 到 2 倍上限才裁剪，而不是每来一块就切一次：
                # `buf[-1MB:]` 是整段拷贝，满仓之后每读 64KB 就 memcpy 1MB，
                # 等于 16 倍写放大，还全程持着锁——软路由上这是实打实的 CPU。
                # 攒到 2MB 再一次性裁回 1MB，摊薄成 O(1)。
                if len(job["buf"]) > JOB_BUF_MAX * 2:
                    job["buf"] = job["buf"][-JOB_BUF_MAX:]
                    job["dropped"] = True
    except Exception:
        pass
    finally:
        try:
            job["proc"].wait()
        except Exception:
            pass
        with job["lock"]:
            # 收尾再裁一次：循环里是攒到 2 倍才裁，最后可能停在 1~2MB 之间
            if len(job["buf"]) > JOB_BUF_MAX:
                job["buf"] = job["buf"][-JOB_BUF_MAX:]
                job["dropped"] = True
            job["exit"] = job["proc"].returncode
            job["end"] = time.time()


def t_exec_async(a):
    _job_sweep()
    cmd = a.get("command", "")
    wd = a.get("workDir") or CFG.get("work_dir") or "/"
    if _is_windows():
        argv = ["cmd", "/c", cmd]
    else:
        argv = [_shell_bin(), "-c", _wrap(cmd, sudo=bool(a.get("sudo")))]
    try:
        proc = subprocess.Popen(
            argv,
            cwd=wd if os.path.isdir(wd) else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=not _is_windows())
    except FileNotFoundError:
        return "错误: 找不到 shell（Windows 需 cmd，POSIX 需 bash）", True
    except Exception as e:
        return "错误: 启动失败 %r" % (e,), True
    jid = uuid.uuid4().hex[:12]
    job = {"id": jid, "proc": proc, "buf": bytearray(), "lock": threading.Lock(),
           "start": time.time(), "end": None, "exit": None, "dropped": False,
           "cmd": cmd[:120]}
    with JOBS_LOCK:
        JOBS[jid] = job
    th = threading.Thread(target=_job_reader, args=(job,), daemon=True)
    th.start()
    # 提示必须**能直接复制**：原来写的是工具名 `exec_poll <jid>`，CLI 用户
    # 照着敲会得到 argparse 的 usage（而且 target 还是必填位置参数）。
    return ("job_id=%s\n取输出：fleet exec-poll %s ｜ 等完成：fleet exec-result %s "
            "｜ 终止：fleet exec-kill %s\n"
            "（MCP 客户端对应工具名：exec_poll / exec_result / exec_kill）"
            % (jid, jid, jid, jid)), False


def _job_get(jid):
    with JOBS_LOCK:
        job = JOBS.get(jid)
    if not job:
        return None
    return job


def t_exec_poll(a):
    job = _job_get(a.get("job_id", ""))
    if not job:
        return "未知 job_id（可能已过期清理）", True
    try:
        offset = max(0, int(a.get("offset", 0)))
    except (TypeError, ValueError):
        offset = 0
    with job["lock"]:
        data = bytes(job["buf"])
        running = job["exit"] is None
        exit_code = job["exit"]
        dropped = job["dropped"]
    text = _decode_output(data[offset:])
    head = "[job %s] %s" % (job["id"], "运行中" if running else "已结束 exit=%s" % exit_code)
    if dropped and offset == 0:
        head += "（早期输出因超 1MB 被丢弃）"
    return "%s\n--- offset %d -> %d ---\n%s" % (head, offset, len(data), text), False


def t_exec_result(a):
    job = _job_get(a.get("job_id", ""))
    if not job:
        return "未知 job_id（可能已过期清理）", True
    try:
        timeout = float(a.get("timeoutMs", 120000)) / 1000.0
    except (TypeError, ValueError):
        timeout = 120.0
    try:
        job["proc"].wait(timeout=max(0.1, timeout))
    except subprocess.TimeoutExpired:
        pass
    # 复用 poll 逻辑返回全量输出
    return t_exec_poll({"job_id": job["id"], "offset": 0})


def t_exec_kill(a):
    job = _job_get(a.get("job_id", ""))
    if not job:
        return "未知 job_id（可能已过期清理）", True
    try:
        p = job["proc"]
        try:
            if not _is_windows():
                os.killpg(p.pid, signal.SIGTERM)   # 连同子孙进程一起
            else:
                p.terminate()
        except Exception:
            p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill_tree(p)
        return "[job %s] 已终止" % job["id"], False
    except Exception as e:
        return "终止失败: %r" % (e,), True


def t_exec_jobs(a):
    _job_sweep()
    with JOBS_LOCK:
        jobs = list(JOBS.values())
    if not jobs:
        return "当前无后台任务", False
    lines = []
    for j in sorted(jobs, key=lambda x: x["start"]):
        with j["lock"]:
            st = "运行中" if j["exit"] is None else "已结束 exit=%s" % j["exit"]
            sz = len(j["buf"])
        lines.append("%s  %s  %d字节  %s" % (j["id"], st, sz, j["cmd"]))
    return "\n".join(lines), False


# ---------------------------------------------------------------------------
# 交互式 shell（v5.3）：PTY 会话，主端 `fleet shell` 用它替代 ssh
# ---------------------------------------------------------------------------
# 为什么必须用 PTY 而不是管道：ssh 能跑 vim/top/less，是因为远端的 stdin
# 是一个真终端。用管道接 bash 的话，这些程序会直接报 "not a tty"，
# 于是「替代 ssh」就成了空话。
#
# 传输层仍然是请求/响应，所以做成「写一段 + 拉增量」：
#   shell_open  → session_id
#   shell_write → 键盘输入（base64，避免二进制/编码问题）
#   shell_read  → 从 offset 起的新增输出（服务端可短等，省掉忙轮询）
#   shell_close → 结束会话
# 输出用 base64 传输，因为 PTY 吐的是原始字节流，可能在多字节字符中间截断。
SHELLS = {}
SHELLS_LOCK = threading.Lock()
SHELL_BUF_MAX = 512 * 1024     # 单会话保留最近 512KB 输出
SHELL_TTL = 8 * 3600           # 已结束会话保留 8 小时
SHELL_MAX = 8                  # 同时最多 8 个会话，防内存被撑爆
# 客户端崩溃/断网时来不及 shell_close，会话会一直「活着」占槽位。客户端正常
# 使用时每 5s 一次长轮询，last_read 一直在刷新；只有它真的不在了才不动。
# v5.2.6: 会话要能**断开再回来**（tmux 手感），30 分钟太短——午饭回来就没了。
# 内存代价是每会话 512KB 上限 × 8，可接受；磁盘只有录制文件，另有上限。
SHELL_IDLE = int(CFG.get("shell_idle_sec") or 2 * 3600)
SHELL_IDLE_MIN = 120           # 槽位紧张时，空闲超过 2 分钟就挤掉（挤最久的）

# ---- 会话录制（v5.2.6）：asciinema v2 cast ----
# 为什么用 cast 而不是自己发明格式：`asciinema play` / `agg` / asciinema-player
# 都能直接放，不用我们写播放器，也不用把录像锁在 fleet 里。
# 只记**输出**（"o"），不记键盘输入——录制的目的是「屏幕上出现了什么」，
# 而键盘里可能有密码。这一点和 Teleport 的默认行为一致。
REC_DIR = os.path.join(DATA_DIR, "recordings")
REC_MAX = 64 * 1024 * 1024     # 单会话录制上限 64MB：不设限就是给磁盘留了个洞


def _kill_shell(sess):
    """关掉 PTY、杀掉子进程、回收僵尸。

    顺序有讲究：先杀进程再关 fd。反过来的话 fd 号可能被别的连接复用，
    读线程会读到别人的数据。
    """
    pid = sess.get("pid")
    if pid:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
    try:
        os.close(sess["fd"])
    except Exception:
        pass
    if pid:
        try:
            os.waitpid(pid, os.WNOHANG)
        except Exception:
            pass
    try:
        sess["end"] = sess.get("end") or time.time()
    except Exception:
        pass
    _rec_stop(sess)              # 被强杀时读线程来不及收尾，这里补一刀


def _shell_sweep():
    """回收过期会话：已结束的按 TTL，**活着但没人读的按空闲时间**。"""
    now = time.time()
    doomed = []
    with SHELLS_LOCK:
        for sid, s in SHELLS.items():
            if s.get("end"):
                if now - s["end"] > SHELL_TTL:
                    doomed.append(sid)
            elif now - s.get("last_read", s.get("start", now)) > SHELL_IDLE:
                doomed.append(sid)
        victims = [SHELLS.pop(sid, None) for sid in doomed]
    for sess in victims:
        if sess:
            _kill_shell(sess)


def _rec_start(sess, term):
    """给会话挂一个 asciinema v2 录制器；失败就静默不录（不能因为录制不了就不给用）。"""
    try:
        import codecs
        os.makedirs(REC_DIR, exist_ok=True)
        path = os.path.join(REC_DIR, sess["id"] + ".cast")
        # buffering=1：文本模式下是**行缓冲**，每条事件（一行）就落盘一次。
        # 默认 8KB 缓冲会让「刚敲完就崩」的录制丢掉最后几十秒——而那种时刻
        # 恰恰是最需要录像的时候。
        f = io.open(path, "w", encoding="utf-8", newline="\n", buffering=1)
        f.write(json.dumps({"version": 2, "width": sess["cols"], "height": sess["rows"],
                            "timestamp": int(sess["start"]),
                            "env": {"SHELL": sess.get("shell", ""), "TERM": term}},
                           ensure_ascii=False) + "\n")
        f.flush()
    except Exception:
        return ""
    sess["rec"] = {"f": f, "path": path, "t0": sess["start"], "bytes": 0,
                   "dropped": False,
                   # PTY 的输出可能在**多字节字符中间**被切开（os.read 65536 一读）。
                   # 直接 decode(errors="replace") 会把一个字拆成两个 �，回放里就是乱码。
                   # 增量解码器会把半截留在内部，等下一块拼齐再吐。
                   "dec": codecs.getincrementaldecoder("utf-8")("replace")}
    return path


def _rec_write(sess, chunk):
    """把一段 PTY 输出写进录制。任何异常都只影响录制，不影响会话本身。"""
    r = sess.get("rec")
    if not r or r.get("dropped"):
        return
    if r["bytes"] >= REC_MAX:
        r["dropped"] = True
        try:
            r["f"].close()
        except Exception:
            pass
        return
    try:
        text = r["dec"].decode(chunk)
        if not text:
            return                      # 这一块只到半个字符，等下一块
        r["f"].write(json.dumps([round(time.time() - r["t0"], 3), "o", text],
                                ensure_ascii=False) + "\n")
        r["bytes"] += len(text.encode("utf-8"))
    except Exception:
        r["dropped"] = True
        try:
            r["f"].close()
        except Exception:
            pass


def _rec_stop(sess):
    """收尾：冲掉解码器里剩下的半截，关文件。可重复调用。"""
    r = sess.get("rec")
    if not r:
        return
    sess["rec"] = None
    try:
        tail = r["dec"].decode(b"", True)
        if tail:
            r["f"].write(json.dumps([round(time.time() - r["t0"], 3), "o", tail],
                                    ensure_ascii=False) + "\n")
    except Exception:
        pass
    try:
        r["f"].close()
    except Exception:
        pass


def _shell_reader(sess):
    """后台线程：把 PTY 的输出搬进环形缓冲区。"""
    fd = sess["fd"]
    while True:
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            break
        except Exception:
            break
        if not chunk:
            break
        with sess["lock"]:
            sess["buf"] += chunk
            sess["total"] += len(chunk)
            if len(sess["buf"]) > SHELL_BUF_MAX:
                # 只留最近的一段；base 记录「缓冲区第一个字节的绝对偏移」
                sess["buf"] = sess["buf"][-SHELL_BUF_MAX:]
                sess["base"] = sess["total"] - len(sess["buf"])
        _rec_write(sess, chunk)          # 录制在锁外写盘，别让磁盘 IO 卡住读线程
    with sess["lock"]:
        sess["end"] = time.time()
        try:
            sess["exit"] = os.waitpid(sess["pid"], os.WNOHANG)[1]
        except Exception:
            sess["exit"] = None
    _rec_stop(sess)


def _b64d(s):
    import base64
    try:
        return base64.b64decode((s or "").encode("ascii"), validate=False)
    except Exception:
        return b""


def _b64e(b):
    import base64
    return base64.b64encode(b).decode("ascii")


def _pick_evictable(entries, now):
    """槽位满时挑一个「明显没人管」的会话挤掉；挑不出来返回 None。

    :param entries: ``[(last_read, sid), ...]``，只含仍活着的会话
    :return: 可以回收的 sid，或 None（都在活跃使用中）

    判据用 :data:`SHELL_IDLE_MIN`（2 分钟）而不是 :data:`SHELL_IDLE`（30 分钟）：
    客户端正常时每 5s 长轮询一次，2 分钟没动静基本可以断定它已经不在了。
    这样即使 8 个槽位都被断线会话占满，新连接也能立刻拿回一个。
    """
    if not entries:
        return None
    oldest_ts, oldest_sid = sorted(entries)[0]
    if now - oldest_ts > SHELL_IDLE_MIN:
        return oldest_sid
    return None


def t_shell_open(a):
    if _is_windows():
        return "Windows 端暂不支持交互式 shell（PTY），请用 exec / exec_async", True
    _shell_sweep()
    evicted = None
    with SHELLS_LOCK:
        alive = [(s.get("last_read", s.get("start", 0)), k)
                 for k, s in SHELLS.items() if not s.get("end")]
        if len(alive) >= SHELL_MAX:
            victim = _pick_evictable(alive, time.time())
            if victim:
                evicted = SHELLS.pop(victim, None)
            else:
                return ("会话数已达上限 %d，且都在活跃使用中；"
                        "先 shell_close 掉不用的：%s"
                        % (SHELL_MAX, ", ".join(sorted(k for _, k in alive)))), True
    if evicted:
        _kill_shell(evicted)
    import pty
    import fcntl
    import termios
    import struct

    shell = a.get("shell") or os.environ.get("SHELL") or _shell_bin()
    if not os.path.isfile(shell):
        shell = "/bin/sh"
    cols = max(20, min(500, int(a.get("cols") or 80)))
    rows = max(5, min(200, int(a.get("rows") or 24)))
    term = a.get("term") or "xterm-256color"
    wd = a.get("workDir") or CFG.get("work_dir") or os.path.expanduser("~")

    pid, fd = pty.fork()
    if pid == 0:                                    # 子进程：变成登录 shell
        try:
            if os.path.isdir(wd):
                os.chdir(wd)
            env = dict(os.environ)
            env["TERM"] = term
            env.pop("COLUMNS", None)
            env.pop("LINES", None)
            os.execvpe(shell, [shell, "-l"], env)
        finally:
            os._exit(127)
    # 父进程：设窗口大小，起读线程
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except Exception:
        pass
    sid = "sh-" + uuid.uuid4().hex[:8]
    now = time.time()
    sess = {"id": sid, "fd": fd, "pid": pid, "buf": b"", "base": 0, "total": 0,
            "lock": threading.Lock(), "start": now, "last_read": now, "end": None,
            "exit": None, "shell": shell, "cols": cols, "rows": rows,
            # 归属信息：多端同时连一台机器时，`fleet sessions` 要能看出
            # 哪条是自己的、哪条是别人留下的（否则只能靠猜时间）
            "owner": (a.get("owner") or "").strip()[:64],
            "label": (a.get("label") or "").strip()[:64],
            "bytes_in": 0}
    with SHELLS_LOCK:
        SHELLS[sid] = sess
    rec_on = a.get("record")
    if rec_on is None:
        rec_on = bool(CFG.get("record_shell", True))
    rec_path = _rec_start(sess, term) if rec_on else ""
    threading.Thread(target=_shell_reader, args=(sess,), daemon=True).start()
    return json.dumps({"session_id": sid, "shell": shell, "cols": cols,
                       "rows": rows, "pid": pid,
                       "recording": rec_path}, ensure_ascii=False), False


def _get_shell(a):
    sid = (a.get("session_id") or "").strip()
    with SHELLS_LOCK:
        sess = SHELLS.get(sid)
    if not sess:
        return None, ("未知 session_id：%s（可能已过期或已关闭）" % (sid or "(空)"))
    return sess, ""


def t_shell_write(a):
    sess, err = _get_shell(a)
    if not sess:
        return err, True
    data = _b64d(a.get("data_b64") or a.get("data") or "")
    if not data:
        return "没有数据", True
    if sess.get("end"):
        return "会话已结束，不能再写入", True
    sess["last_read"] = time.time()      # 有交互就算「客户端还在」
    try:
        os.write(sess["fd"], data)
    except OSError as e:
        return "写入失败：%r（会话可能已退出）" % (e,), True
    sess["bytes_in"] = sess.get("bytes_in", 0) + len(data)
    return "ok", False


def t_shell_read(a):
    """读增量输出。

    wait 秒内没有新数据也直接返回（长轮询），省掉客户端 50ms 一次的忙轮询。
    返回的 offset 是**绝对偏移**，客户端下次带回来即可，不用自己算。
    """
    sess, err = _get_shell(a)
    if not sess:
        return err, True
    sess["last_read"] = time.time()      # 空闲回收靠它区分「在用」和「没人管了」
    try:
        offset = int(a.get("offset") or 0)
    except Exception:
        offset = 0
    try:
        wait = float(a.get("wait") or 0)
    except Exception:
        wait = 0.0
    wait = max(0.0, min(5.0, wait))
    deadline = time.time() + wait
    while True:
        with sess["lock"]:
            total, base, buf = sess["total"], sess["base"], sess["buf"]
            ended = bool(sess.get("end"))
            exit_code = sess.get("exit")
        if offset < base:
            # 客户端落后太多，旧内容已被裁掉：从缓冲区开头续上，并明确告知
            offset = base
            truncated = True
        else:
            truncated = False
        if total > offset:
            start = offset - base
            chunk = buf[start:start + 262144]
            return json.dumps({
                "data_b64": _b64e(chunk),
                "offset": offset + len(chunk),
                "alive": not ended,
                "exit": exit_code,
                "truncated": truncated,
            }, ensure_ascii=False), False
        if ended:
            return json.dumps({"data_b64": "", "offset": offset, "alive": False,
                               "exit": exit_code, "truncated": truncated},
                              ensure_ascii=False), False
        if time.time() >= deadline:
            return json.dumps({"data_b64": "", "offset": offset, "alive": True,
                               "exit": None, "truncated": truncated},
                              ensure_ascii=False), False
        time.sleep(0.03)


def t_shell_resize(a):
    sess, err = _get_shell(a)
    if not sess:
        return err, True
    try:
        import fcntl
        import struct
        import termios
        cols = max(20, min(500, int(a.get("cols") or 80)))
        rows = max(5, min(200, int(a.get("rows") or 24)))
        fcntl.ioctl(sess["fd"], termios.TIOCSWINSZ,
                    struct.pack("HHHH", rows, cols, 0, 0))
        sess["cols"], sess["rows"] = cols, rows
    except Exception as e:
        return "调整窗口失败：%r" % (e,), True
    return "ok", False


def t_shell_close(a):
    sess, err = _get_shell(a)
    if not sess:
        return err, False          # 关闭不存在的会话不算错误（幂等）
    try:
        os.kill(sess["pid"], signal.SIGHUP)   # 先礼后兵：让 shell 有机会写历史
    except Exception:
        pass
    time.sleep(0.05)
    with SHELLS_LOCK:
        SHELLS.pop(sess["id"], None)
    _kill_shell(sess)
    return "已关闭 %s" % sess["id"], False


def t_shell_list(a):
    _shell_sweep()
    now = time.time()
    with SHELLS_LOCK:
        items = list(SHELLS.values())
    if not items:
        return "当前没有交互式会话", False
    lines = []
    for s in sorted(items, key=lambda x: x["start"]):
        with s["lock"]:
            total = s["total"]
        age = int(now - s["start"])
        idle = int(now - s.get("last_read", s["start"]))
        # 空闲时间比总时长更能说明问题：客户端断线后它只涨不停
        lines.append("%s  %-12s %dx%d  %ds  空闲%ds  %d字节  %s"
                     % (s["id"], os.path.basename(s["shell"]), s["cols"],
                        s["rows"], age, idle, total,
                        "已结束" if s.get("end") else "运行中"))
    return "\n".join(lines), False


# ---------------------------------------------------------------------------
# 连接管理（v5.2.6）：一张表看全这台机器上的所有外部连接
# ---------------------------------------------------------------------------
# 为什么要统一：shell 会话、`-R` 监听、隧道连接、后台任务，本质都是「有人从
# 外面挂在这台机器上」。以前它们各有各的 list 工具（shell_list / tunnel_list /
# exec_jobs），想知道「现在有几条连接」得敲三次、再自己拼。ssh 的对应物是
# `ss -tp` + `who` + `ps`，也都得拼。这里给一张表。

def _age_str(sec):
    sec = max(0, int(sec))
    if sec < 60:
        return "%ds" % sec
    if sec < 3600:
        return "%dm%02ds" % (sec // 60, sec % 60)
    if sec < 86400:
        return "%dh%02dm" % (sec // 3600, (sec % 3600) // 60)
    return "%dd%02dh" % (sec // 86400, (sec % 86400) // 3600)


def t_sessions(a):
    """列出本机所有连接：shell 会话 / 隧道（连接与监听）/ 后台任务。"""
    _shell_sweep()
    _tun_sweep()
    _job_sweep()
    now = time.time()
    out = []
    with SHELLS_LOCK:
        shells = list(SHELLS.values())
    for s in shells:
        with s["lock"]:
            total = s["total"]
        rec = s.get("rec") or {}
        out.append({
            "kind": "shell", "id": s["id"], "pid": s.get("pid"),
            "label": s.get("label") or os.path.basename(s.get("shell") or "sh"),
            "owner": s.get("owner", ""),
            "age": int(now - s["start"]), "age_h": _age_str(now - s["start"]),
            "idle": int(now - s.get("last_read", s["start"])),
            "idle_h": _age_str(now - s.get("last_read", s["start"])),
            "bytes_out": total, "bytes_in": s.get("bytes_in", 0),
            "alive": not s.get("end"),
            "geometry": "%dx%d" % (s.get("cols", 80), s.get("rows", 24)),
            "recording": rec.get("path", ""),
            "recorded": rec.get("bytes", 0),
        })
    with TUNNELS_LOCK:
        tuns = list(TUNNELS.values())
    for s in tuns:
        kind = s.get("kind", "conn")
        with s["lock"]:
            total = s.get("total", 0)
        out.append({
            "kind": "tunnel-listen" if kind == "listen" else "tunnel-conn",
            "id": s["id"], "pid": None,
            "label": s.get("bound") or s.get("peer") or "",
            "owner": "", "age": int(now - s.get("start", now)),
            "age_h": _age_str(now - s.get("start", now)),
            "idle": int(now - s.get("last_data", s.get("last", now))),
            "idle_h": _age_str(now - s.get("last_data", s.get("last", now))),
            "bytes_out": total, "bytes_in": 0,
            "alive": not s.get("end"), "geometry": "",
            "recording": "", "recorded": 0,
        })
    with JOBS_LOCK:
        jobs = list(JOBS.values())
    for j in jobs:
        out.append({
            "kind": "job", "id": j["id"], "pid": getattr(j.get("proc"), "pid", None),
            "label": (j.get("cmd") or "")[:60], "owner": "",
            "age": int(now - j["start"]), "age_h": _age_str(now - j["start"]),
            "idle": 0, "idle_h": "-",
            "bytes_out": len(j.get("buf") or b""), "bytes_in": 0,
            "alive": not j.get("end"), "geometry": "",
            "recording": "", "recorded": 0,
        })
    out.sort(key=lambda x: (x["kind"], -x["age"]))
    return json.dumps({"count": len(out), "sessions": out},
                      ensure_ascii=False), False


def _guess_kind(sid):
    if sid.startswith("sh-"):
        return "shell"
    if sid.startswith("tl-") or sid.startswith("tn-"):
        return "tunnel"
    return "job"


def t_session_kill(a):
    """按 id 关掉任意连接。id 前缀已经能区分类型，kind 可省。"""
    sid = (a.get("id") or "").strip()
    if not sid:
        return "要给 id（fleet sessions 第一列）", True
    kind = (a.get("kind") or "").strip() or _guess_kind(sid)
    if kind in ("shell", "sh"):
        return t_shell_close({"session_id": sid})
    if kind in ("tunnel", "tn", "tl"):
        return t_tunnel_close({"tunnel_id": sid})
    if kind in ("job", "exec"):
        return t_exec_kill({"job_id": sid})
    return "不认识的 kind：%s（可选 shell / tunnel / job）" % kind, True


def t_recording_list(a):
    """列出本机录制文件（asciinema cast）。"""
    try:
        names = sorted(os.listdir(REC_DIR))
    except OSError:
        names = []
    items = []
    for n in names:
        if not n.endswith(".cast"):
            continue
        p = os.path.join(REC_DIR, n)
        try:
            st = os.stat(p)
        except OSError:
            continue
        items.append({"id": n[:-5], "size": st.st_size,
                      "mtime": int(st.st_mtime),
                      "path": p})
    items.sort(key=lambda x: -x["mtime"])
    return json.dumps({"count": len(items), "recordings": items,
                       "dir": REC_DIR}, ensure_ascii=False), False


def t_recording_fetch(a):
    """分块取录制文件（base64）。offset 是**字节**偏移，不是事件条数。"""
    rid = (a.get("id") or "").strip()
    # 目录穿越：id 直接拼进路径，不校验就能读 /etc/shadow 之外的任意文件
    if not rid or "/" in rid or "\\" in rid or rid.startswith("."):
        return "非法 id：%r" % rid, True
    path = os.path.join(REC_DIR, rid + ".cast")
    try:
        size = os.path.getsize(path)
    except OSError:
        return "没有这个录制：%s（fleet recordings 看有哪些）" % rid, True
    try:
        offset = max(0, int(a.get("offset") or 0))
    except Exception:
        offset = 0
    try:
        limit = int(a.get("limit") or 512 * 1024)
    except Exception:
        limit = 512 * 1024
    limit = max(4096, min(4 * 1024 * 1024, limit))
    try:
        with io.open(path, "rb") as f:
            f.seek(offset)
            chunk = f.read(limit)
    except (OSError, IOError) as e:
        return "读取失败：%s" % e, True
    return json.dumps({
        "id": rid, "size": size, "offset": offset,
        "data_b64": _b64e(chunk),
        "next": offset + len(chunk),
        "done": offset + len(chunk) >= size,
    }, ensure_ascii=False), False


# ---------------------------------------------------------------------------
# 端口转发（v5.4）：请求/响应传输之上的 TCP 隧道
# ---------------------------------------------------------------------------
# 这是「替代 ssh」的第二块拼图。ssh 除了给终端，还给 -L / -R：
#   -L 8080:db.internal:3306   → 本地 8080 接到远端的 db.internal:3306
#   -R 9000:127.0.0.1:3000     → 远端 9000 接回本地的 3000
#
# 没有它，访问远端内网里只有那台机器能碰的数据库/面板/私有 API，还是得回去用
# ssh，于是「完全替代」就是空话。
#
# 传输仍然是请求/响应，所以模型是「远端持有 socket，主端按需拉取」：
#   tunnel_open   → 从本机连出去（-L 用）
#   tunnel_listen → 在本机监听，新连接自动变成 conn 会话（-R 用）
#   tunnel_read   → 从 offset 起取新增字节（长轮询）
#   tunnel_write  → 写入对端 socket
#   tunnel_close  → 关闭（幂等）
# 缓冲区/偏移量的设计跟交互式 shell 完全一致，包括 base64 传输：socket 吐的是
# 原始字节，HTTP 正文里直接塞二进制会坏掉。
TUNNELS = {}
TUNNELS_LOCK = threading.Lock()
TUN_BUF_MAX = 512 * 1024       # 单条连接保留最近 512KB 未读数据
TUN_TTL = 3600                 # 已结束的连接保留 1 小时（供主端收尾读取）
TUN_IDLE = 1800                # 30 分钟没读没写就回收：主端崩了不留孤儿 socket
TUN_MAX = 64                   # 同时最多 64 条，防止被撑爆
TUN_CHUNK = 262144             # 单次 read 最多返回 256KB


def _tun_sweep():
    """回收过期/空闲连接。

    **listener 也要回收**。原来这里对 `kind == "listen"` 直接 continue，理由是
    「监听器没有数据流」；结果主端崩溃/断网时来不及 `tunnel_close`，listener
    就永久留着——占一个 TUN_MAX 槽位，还一直占着那个端口。跑几次 `-R` 之后
    再监听同一个端口就是 "Address already in use"，而且现场看不出是上一轮
    残留的 socket 没放。
    """
    now = time.time()
    dead = []
    with TUNNELS_LOCK:
        for tid, s in list(TUNNELS.items()):
            if s.get("end"):
                if now - s["end"] > TUN_TTL:
                    dead.append(tid)
            elif now - s.get("last", now) > TUN_IDLE:
                dead.append(tid)
    for tid in dead:
        _tun_kill(tid)


def _tun_kill(tid):
    with TUNNELS_LOCK:
        s = TUNNELS.pop(tid, None)
    if not s:
        return
    cond = s.get("cond")
    if cond is not None:
        # 叫醒可能正卡在「缓冲区满、等主端来取」的读线程
        try:
            with cond:
                s["dead"] = True
                cond.notify_all()
        except Exception:
            pass
    for key in ("sock", "lsock"):
        so = s.get(key)
        if so is not None:
            try:
                so.close()
            except Exception:
                pass


def _tun_reader(sess):
    """后台线程：把 socket 收到的字节搬进缓冲区。

    和交互式 shell 不同，这里**不能丢数据**：终端丢的是滚屏历史，TCP 丢的
    是字节流，丢了就是文件损坏、协议解析失败。所以缓冲区满时读线程挂起等
    主端来取（背压），而不是把旧内容裁掉。
    """
    so = sess["sock"]
    cond = sess["cond"]
    while True:
        try:
            chunk = so.recv(65536)
        except (OSError, socket.timeout):
            break
        except Exception:
            break
        if not chunk:
            break
        with cond:
            while len(sess["buf"]) >= TUN_BUF_MAX and not sess["dead"]:
                cond.wait(0.5)
            if sess["dead"]:
                break
            sess["buf"] += chunk
            sess["total"] += len(chunk)
            # last_data 只在**真有字节流动**时更新。不能用 last：客户端即使
            # 没数据也在持续长轮询，last 一直是新的，列表里就会永远显示「空闲 0s」。
            sess["last_data"] = time.time()
    with sess["lock"]:
        sess["end"] = time.time()
    try:
        with cond:
            cond.notify_all()
    except Exception:
        pass


def _tun_accepter(sess):
    """后台线程：listener 上来的新连接，各建一个 conn 会话（-R 用）。"""
    ls = sess["lsock"]
    while True:
        try:
            conn, peer = ls.accept()
        except Exception:
            break
        if sess.get("end"):
            try:
                conn.close()
            except Exception:
                pass
            break
        try:
            conn.settimeout(None)
        except Exception:
            pass
        sub = _tun_new_conn(conn, "%s:%s" % (peer[0], peer[1]))
        with sess["lock"]:
            sess["pending"].append(sub["id"])
    with sess["lock"]:
        sess["end"] = time.time()


def _tun_new_conn(so, peer):
    tid = "tn-" + uuid.uuid4().hex[:8]
    sess = {"id": tid, "kind": "conn", "sock": so, "peer": peer,
            "buf": b"", "base": 0, "total": 0, "lock": threading.Lock(),
            "cond": threading.Condition(), "dead": False,
            "start": time.time(), "last": time.time(),
            "last_data": time.time(), "end": None}
    with TUNNELS_LOCK:
        TUNNELS[tid] = sess
    threading.Thread(target=_tun_reader, args=(sess,), daemon=True).start()
    return sess


def _tun_count():
    with TUNNELS_LOCK:
        return len([1 for s in TUNNELS.values() if s["kind"] == "conn"
                    and not s.get("end")])


def _get_tun(a, key="tunnel_id"):
    tid = (a.get(key) or "").strip()
    with TUNNELS_LOCK:
        sess = TUNNELS.get(tid)
    if not sess:
        return None, ("未知 %s：%s（可能已过期或已关闭）" % (key, tid or "(空)"))
    return sess, ""


def t_tunnel_open(a):
    """从**副端本机**连出去：-L 的远端半截。"""
    _tun_sweep()
    if _tun_count() >= TUN_MAX:
        return ("隧道数已达上限 %d，先关掉不用的（tunnel_list 看）" % TUN_MAX), True
    host = (a.get("host") or "127.0.0.1").strip()
    try:
        port = int(a.get("port") or 0)
    except Exception:
        return "port 不是数字", True
    if not (0 < port < 65536):
        return "port 超出范围（1-65535）", True
    try:
        timeout = float(a.get("timeoutMs") or 10000) / 1000.0
    except Exception:
        timeout = 10.0
    timeout = max(1.0, min(60.0, timeout))
    try:
        so = socket.create_connection((host, port), timeout=timeout)
        so.settimeout(None)
        so.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception as e:
        return ("副端连不上 %s:%d —— %s\n"
                "（注意 host 是从**副端**看出去的地址，不是主端的）"
                % (host, port, e)), True
    sess = _tun_new_conn(so, "%s:%d" % (host, port))
    return json.dumps({"tunnel_id": sess["id"], "target": sess["peer"],
                       "kind": "conn"}, ensure_ascii=False), False


def t_tunnel_listen(a):
    """在**副端本机**监听：-R 的远端半截。"""
    _tun_sweep()
    host = (a.get("host") or "127.0.0.1").strip()
    try:
        port = int(a.get("port") or 0)
    except Exception:
        return "port 不是数字", True
    if not (0 <= port < 65536):
        return "port 超出范围（0-65535）", True
    ls = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET,
                       socket.SOCK_STREAM)
    try:
        ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ls.bind((host, port))
        ls.listen(16)
    except Exception as e:
        try:
            ls.close()
        except Exception:
            pass
        return "监听 %s:%d 失败：%s" % (host, port, e), True
    tid = "tl-" + uuid.uuid4().hex[:8]
    sess = {"id": tid, "kind": "listen", "lsock": ls, "pending": [],
            "lock": threading.Lock(), "start": time.time(),
            "last": time.time(), "end": None,
            "bound": "%s:%d" % (host, ls.getsockname()[1])}
    with TUNNELS_LOCK:
        TUNNELS[tid] = sess
    threading.Thread(target=_tun_accepter, args=(sess,), daemon=True).start()
    return json.dumps({"tunnel_id": tid, "bound": sess["bound"],
                       "kind": "listen"}, ensure_ascii=False), False


def t_tunnel_accept(a):
    """取 listener 上的新连接（长轮询）。返回 tunnel_id 列表。"""
    sess, err = _get_tun(a)
    if not sess:
        return err, True
    if sess["kind"] != "listen":
        return "%s 不是 listener" % sess["id"], True
    # 刷新活跃时间：`_tun_sweep` 靠它区分「主端还在轮询」和「主端已经没了」。
    # 不刷新的话，正常跑着的 `-R` 转发会在 TUN_IDLE 之后被当成孤儿回收掉。
    sess["last"] = time.time()
    try:
        wait = float(a.get("wait") or 0)
    except Exception:
        wait = 0.0
    wait = max(0.0, min(5.0, wait))
    deadline = time.time() + wait
    while True:
        with sess["lock"]:
            got, sess["pending"] = sess["pending"], []
            ended = bool(sess.get("end"))
            sess["last"] = time.time()
        if got or ended or time.time() >= deadline:
            return json.dumps({"tunnels": got, "alive": not ended},
                              ensure_ascii=False), False
        time.sleep(0.03)


def t_tunnel_read(a):
    """读增量。语义与 shell_read 一致：绝对偏移 + 长轮询。"""
    sess, err = _get_tun(a)
    if not sess:
        return err, True
    if sess["kind"] != "conn":
        return "%s 是 listener，不能读；用 tunnel_accept" % sess["id"], True
    try:
        offset = int(a.get("offset") or 0)
    except Exception:
        offset = 0
    try:
        wait = float(a.get("wait") or 0)
    except Exception:
        wait = 0.0
    wait = max(0.0, min(5.0, wait))
    deadline = time.time() + wait
    while True:
        with sess["lock"]:
            total, base, buf = sess["total"], sess["base"], sess["buf"]
            # 已经取走的字节必须从缓冲区里丢掉。否则缓冲区只增不减：读线程
            # 一旦撞到 TUN_BUF_MAX 就永远卡在背压上，连接表现为「传到一半不动」。
            # 这里**每次取完就丢**，不设阈值——设阈值的话，缓冲区小于阈值时
            # 就永远达不到条件，等于没回收（8KB 缓冲 + 256KB 阈值就是这么卡死的）。
            if offset > base:
                drop = offset - base
                sess["buf"] = buf[drop:]
                sess["base"] = base + drop
                base = sess["base"]
                buf = sess["buf"]
            ended = bool(sess.get("end"))
            sess["last"] = time.time()
        if offset < base:
            offset = base
            truncated = True
        else:
            truncated = False
        if total > offset:
            start = offset - base
            chunk = buf[start:start + TUN_CHUNK]
            # 取走一段后叫醒可能正卡在背压上的读线程，让它继续收
            try:
                with sess["cond"]:
                    sess["cond"].notify_all()
            except Exception:
                pass
            return json.dumps({
                "data_b64": _b64e(chunk), "offset": offset + len(chunk),
                "alive": True, "truncated": truncated}, ensure_ascii=False), False
        if ended:
            return json.dumps({"data_b64": "", "offset": offset, "alive": False,
                               "truncated": truncated}, ensure_ascii=False), False
        if time.time() >= deadline:
            return json.dumps({"data_b64": "", "offset": offset, "alive": True,
                               "truncated": truncated}, ensure_ascii=False), False
        time.sleep(0.03)


def t_tunnel_write(a):
    sess, err = _get_tun(a)
    if not sess:
        return err, True
    if sess["kind"] != "conn":
        return "%s 是 listener，不能写" % sess["id"], True
    data = _b64d(a.get("data_b64") or "")
    if not data:
        return "没有数据", True
    if sess.get("end"):
        return "连接已断开，不能再写入", True
    try:
        sess["sock"].sendall(data)
    except Exception as e:
        return "写入失败：%r（连接可能已断开）" % (e,), True
    with sess["lock"]:
        sess["last"] = time.time()
        sess["last_data"] = time.time()
    return "ok", False


def t_tunnel_close(a):
    sess, err = _get_tun(a)
    if not sess:
        return err, False          # 幂等
    if sess["kind"] == "listen":
        with sess["lock"]:
            sess["end"] = time.time()
            pend = sess["pending"]
            sess["pending"] = []
    else:
        pend = []
    for tid in pend:
        _tun_kill(tid)
    _tun_kill(sess["id"])
    return "已关闭 %s" % sess["id"], False


def t_tunnel_list(a):
    _tun_sweep()
    with TUNNELS_LOCK:
        items = list(TUNNELS.values())
    if not items:
        return "当前没有隧道", False
    now = time.time()
    lines = []
    for s in sorted(items, key=lambda x: x["start"]):
        if s["kind"] == "listen":
            with s["lock"]:
                n = len(s["pending"])
            lines.append("%s  监听  %-22s 待接 %d  %ds  %s"
                         % (s["id"], s.get("bound", "?"), n,
                            int(now - s["start"]),
                            "已结束" if s.get("end") else "运行中"))
        else:
            with s["lock"]:
                total = s["total"]
                quiet = now - s.get("last_data", s.get("start", now))
            lines.append("%s  连接  %-22s %d字节  静默%ds  %s"
                         % (s["id"], s.get("peer", "?"), total, int(quiet),
                            "已断开" if s.get("end") else "运行中"))
    return "\n".join(lines), False


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------
def t_exec(a):
    to = a.get("timeoutMs")
    code, out, err = run_local(
        a.get("command", ""),
        sudo=bool(a.get("sudo")),
        timeout=(to / 1000.0) if to else None,
        work_dir=a.get("workDir"),
    )
    return fmt_result(code, out, err), code != 0


def t_read(a):
    p = _check_path(a["filePath"])
    start, end = a.get("startLine"), a.get("endLine")
    if _is_windows():
        # Windows 无 sed/cat，直接用 Python 读（行号与 sed 一致：1 起始）
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            if start and end:
                sel = lines[start - 1:end]
            elif start:
                sel = lines[start - 1:]
            else:
                sel = lines
            return "[exit 0]\n" + "".join(sel), False
        except Exception as e:
            return "[exit 1]\n[读取失败] %r" % (e,), True
    if start and end:
        cmd = "sed -n '%d,%dp' %s" % (start, end, shlex.quote(p))
    elif start:
        cmd = "sed -n '%d,$p' %s" % (start, shlex.quote(p))
    else:
        cmd = "cat " + shlex.quote(p)
    code, out, err = run_local(cmd)
    return fmt_result(code, out, err), code != 0


def t_write(a):
    p = _check_path(a["filePath"])
    if _is_windows():
        # Windows 无 cat 重定向，直接用 Python 写；sudo 忽略
        try:
            mode = "a" if a.get("mode", "overwrite") == "append" else "w"
            with open(p, mode, encoding="utf-8") as f:
                f.write(a.get("content", ""))
            return "[exit 0] Write OK / 写入成功: " + p, False
        except Exception as e:
            return "[exit 1]\n[写入失败] %r" % (e,), True
    op = ">>" if a.get("mode", "overwrite") == "append" else ">"
    cmd = "cat " + op + " " + shlex.quote(p)
    code, out, err = run_local(cmd, sudo=bool(a.get("sudo")), stdin=a.get("content", ""))
    if code == 0:
        return "[exit 0] Write OK / 写入成功: " + p, False
    return fmt_result(code, out, err), True


def t_edit(a):
    p = _check_path(a["filePath"])
    if _is_windows():
        # Windows 不支持 heredoc，直接用 Python 做替换
        try:
            s = open(p, encoding="utf-8").read()
        except Exception as e:
            return "[exit 2]\nREAD_FAIL %r" % (e,), True
        old, new = a.get("oldText", ""), a.get("newText", "")
        if old not in s:
            return "[exit 3]\nNOT_FOUND", True
        if a.get("dryRun"):
            preview = s.replace(old, new, 1)
            return "[exit 0] dryRun preview / 预览修改（未实际写入）:\n" + preview, False
        open(p, "w", encoding="utf-8").write(s.replace(old, new, 1))
        return "[exit 0]\nOK", False
    b_old = base64.b64encode(a.get("oldText", "").encode()).decode()
    b_new = base64.b64encode(a.get("newText", "").encode()).decode()
    _dry_run = bool(a.get("dryRun"))
    script = (
        "python3 - <<'__MCP_EDIT_EOF__'\n"
        "import base64, sys\n"
        "p = " + repr(p) + "\n"
        "old = base64.b64decode('" + b_old + "').decode('utf-8')\n"
        "new = base64.b64decode('" + b_new + "').decode('utf-8')\n"
        "try:\n"
        "    s = open(p, encoding='utf-8').read()\n"
        "except Exception as e:\n"
        "    print('READ_FAIL', e); sys.exit(2)\n"
        "if old not in s:\n"
        "    print('NOT_FOUND'); sys.exit(3)\n"
        "if " + repr(_dry_run) + ":\n"
        "    print('DRYRUN_PREVIEW:'); print(s.replace(old, new, 1)); sys.exit(0)\n"
        "open(p, 'w', encoding='utf-8').write(s.replace(old, new, 1))\n"
        "print('OK')\n"
        "__MCP_EDIT_EOF__"
    )
    code, out, err = run_local(script, sudo=bool(a.get("sudo")))
    return fmt_result(code, out, err), code != 0


def t_list_dir(a):
    p = _check_path(a.get("filePath") or a.get("path", "/"))
    if _is_windows():
        # Windows 无 ls，直接用 os.scandir
        try:
            rows = []
            for e in os.scandir(p):
                try:
                    sz = e.stat(follow_symlinks=False).st_size
                except OSError:
                    sz = -1
                rows.append("%s %12d %s" % ("d" if e.is_dir(follow_symlinks=False) else "-", sz, e.name))
            return "[exit 0]\n" + "\n".join(sorted(rows)), False
        except Exception as e:
            return "[exit 1]\n[列目录失败] %r" % (e,), True
    code, out, err = run_local("ls -la --color=never " + shlex.quote(p))
    return fmt_result(code, out, err), code != 0


def _need_docker():
    if not CFG.get("enable_docker", True):
        return "本设备配置中已禁用 Docker 工具"
    if not _which("docker"):
        return "本设备未安装 docker（或不在 PATH 中）"
    return None


def t_docker_ps(a):
    miss = _need_docker()
    if miss:
        return miss, True
    allflag = "-a" if a.get("all") else ""
    cmd = "docker ps " + allflag + " --format '{{.Names}}\\t{{.Image}}\\t{{.Status}}'"
    code, out, err = run_local(cmd, sudo=True)
    return fmt_result(code, out, err), code != 0


def t_docker_logs(a):
    miss = _need_docker()
    if miss:
        return miss, True
    n = int(a.get("lines", 100))
    code, out, err = run_local(
        "docker logs --tail " + str(n) + " " + shlex.quote(a["name"]) + " 2>&1", sudo=True)
    return fmt_result(code, out, err), code != 0


def t_docker_restart(a):
    miss = _need_docker()
    if miss:
        return miss, True
    code, out, err = run_local("docker restart " + shlex.quote(a["name"]), sudo=True)
    return fmt_result(code, out, err), code != 0


def t_systemctl(a):
    action = a.get("action", "status")
    unit = a.get("unit", "")
    if action not in ("status", "restart", "start", "stop", "is-active", "is-enabled", "enable", "disable"):
        return "不支持的 action: " + action, True
    if not re.match(r"^[\w.@-]+$", unit):
        return "非法 unit 名称", True
    if not _which("systemctl"):
        return "本设备无 systemd（找不到 systemctl）", True
    sudo = action not in ("status", "is-active", "is-enabled")
    code, out, err = run_local("systemctl " + action + " " + unit + " --no-pager", sudo=sudo)
    return fmt_result(code, out, err), code != 0


def t_service_logs(a):
    unit = a.get("unit", "")
    if not re.match(r"^[\w.@-]+$", unit):
        return "非法 unit 名称", True
    n = int(a.get("lines", 100))
    code, out, err = run_local(
        "journalctl -u " + unit + " -n " + str(n) + " --no-pager 2>&1", sudo=True)
    return fmt_result(code, out, err), code != 0


def t_sysinfo(a):
    """系统概况。**必须跨平台**——这是新用户/新 agent 调的第一个工具。

    原来整条命令只按 Linux 写：macOS 没有 `free -h`（内存段空白）、BSD 的
    `ps` 不认 `--sort`（CPU 段空白），而 stderr 被堆在最后，于是用户看到的
    是两个空标题，得滚到底才知道 `free: command not found`。
    现在每段都写成「首选 || 退回」，缺哪个就用另一个。
    """
    cmd = (
        "echo '=== 主机 ==='; hostname; uname -srm; uptime; "
        "echo; echo '=== 内存 ==='; "
        "(free -h 2>/dev/null || free 2>/dev/null || "
        "{ sysctl -n hw.memsize 2>/dev/null | "
        "awk '{printf \"总内存: %.1f GB\\n\", $1/1073741824}'; "
        "vm_stat 2>/dev/null | head -5; }); "
        "echo; echo '=== 磁盘 ==='; "
        "df -h 2>/dev/null | grep -vE 'tmpfs|overlay|udev|devfs|map auto_home'; "
        "echo; echo '=== CPU 前5 ==='; "
        "(ps -eo pcpu,pmem,comm --sort=-pcpu 2>/dev/null "
        "|| ps -Ao pcpu,pmem,comm -r 2>/dev/null) | head -6"
    )
    code, out, err = run_local(cmd)
    # 这里返回的是**报告**，不是命令结果：不带 `[exit 0]` 头。
    text = out.rstrip()
    if err.strip():
        text += "\n--- stderr ---\n" + err.strip()
    return _truncate(text), code != 0


def t_http_get(a):
    url = a["url"]
    if not (url.startswith("http://") or url.startswith("https://")):
        return "url 必须以 http(s):// 开头", True
    t = int(a.get("timeout", 10))
    cmd = "curl -sS -m %d -w '\\n[HTTP %%{http_code}]' " % t + shlex.quote(url)
    code, out, err = run_local(cmd)
    return fmt_result(code, out, err), code != 0




# ---------------------------------------------------------------------------
# P2 增强工具
# ---------------------------------------------------------------------------
def t_search(a):
    """P2-1: 文件内容/文件名搜索，结构化输出。"""
    path = _check_path(a.get("filePath") or a.get("path", "/"))
    pattern = a["pattern"]
    search_type = a.get("type", "content")  # content or filename
    max_results = int(a.get("maxResults", 50))
    if search_type == "filename":
        cmd = "find %s -name %s -type f 2>/dev/null | head -%d" % (
            shlex.quote(path), shlex.quote("*" + pattern + "*"), max_results)
    else:
        cmd = "grep -rn --include='*' %s %s 2>/dev/null | head -%d" % (
            shlex.quote(pattern), shlex.quote(path), max_results)
    code, out, err = run_local(cmd)
    return fmt_result(code, out, err), code != 0


def t_upload(a):
    """P2-2: base64 内容写入文件（用于二进制文件传输）。"""
    p = _check_path(a["filePath"])
    b64data = a["content"]  # base64 编码的内容
    try:
        raw = base64.b64decode(b64data)
    except Exception as e:
        return "[exit 1] base64 decode failed: %r" % (e,), True
    # 非 sudo 一律走 Python 直接写：**不依赖远端有没有 base64 命令**。
    # busybox 常常没编译 base64 applet，走 `base64 -d > f` 的话 OpenWrt /
    # iStoreOS 上 `fleet cp` 直接废掉。顺带省掉一次 fork。
    if _is_windows() or not a.get("sudo"):
        try:
            d = os.path.dirname(p)
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            with open(p, "wb") as f:
                f.write(raw)
            return "[exit 0] Upload OK / 上传成功: %s (%d bytes)" % (p, len(raw)), False
        except Exception as e:
            if not a.get("sudo"):
                return "[exit 1] Write failed: %r" % (e,), True
            # 落到 sudo 分支：进程本身没有写权限，只能借 root
    # sudo：Python 进程不是 root，只能借 `sudo base64 -d`
    cmd = "base64 -d > " + shlex.quote(p)
    code, out, err = run_local(cmd, sudo=True, stdin=b64data)
    if code == 0:
        return "[exit 0] Upload OK / 上传成功: %s (%d bytes)" % (p, len(raw)), False
    return fmt_result(code, out, err), True


def t_download(a):
    """P2-2: 读取文件返回 base64 内容（用于二进制文件传输）。

    可选 ``offset`` / ``length`` 支持分块读取：客户端就不必再用
    `dd if=... skip=N | base64` 这种依赖外部命令的方式拉大文件。
    """
    p = _check_path(a["filePath"])
    try:
        offset = max(0, int(a.get("offset") or 0))
    except Exception:
        offset = 0
    try:
        length = max(0, int(a.get("length") or 0))
    except Exception:
        length = 0
    # 同样优先纯 Python：不依赖远端 base64 命令，也不受 max_output_bytes 影响
    try:
        with open(p, "rb") as f:
            if offset:
                f.seek(offset)
            raw = f.read(length) if length else f.read()
        return base64.b64encode(raw).decode(), False
    except Exception as e:
        if _is_windows():
            return "[exit 1] Read failed: %r" % (e,), True
        # 权限不够（/etc/shadow 之类）：退回命令，走 sudo
        cmd = "base64 " + shlex.quote(p)
        code, out, err = run_local(cmd, sudo=bool(a.get("sudo")))
        return fmt_result(code, out, err), code != 0


def t_ps(a):
    """P2-5: 进程列表，结构化输出。"""
    all_procs = bool(a.get("all", False))
    cmd = "ps -eo pid,ppid,user,pcpu,pmem,comm,args --sort=-pcpu"
    if not all_procs:
        cmd += " | head -20"
    code, out, err = run_local(cmd)
    return fmt_result(code, out, err), code != 0


def t_kill(a):
    """P2-5: 终止进程。"""
    pid = str(a["pid"])
    signal_name = a.get("signal", "TERM")
    # 只允许数字 PID，防止注入
    if not pid.isdigit():
        return "[exit 1] Invalid PID / 无效的 PID: %s" % pid, True
    valid_signals = {"TERM", "KILL", "HUP", "INT", "STOP", "CONT", "USR1", "USR2"}
    if signal_name not in valid_signals:
        return "[exit 1] Invalid signal / 无效信号: %s" % signal_name, True
    cmd = "kill -%s %s" % (signal_name, pid)
    code, out, err = run_local(cmd, sudo=bool(a.get("sudo")))
    return fmt_result(code, out, err), code != 0


def t_net_check(a):
    """P2-5: 网络诊断工具 - 端口探测/DNS 解析。"""
    action = a.get("action", "port")
    if action == "port":
        host = a["host"]
        port = int(a["port"])
        timeout = float(a.get("timeout", 5))
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            result = sock.connect_ex((host, port))
            sock.close()
            if result == 0:
                return "[exit 0] Port %s:%d is OPEN / 端口开放" % (host, port), False
            else:
                return "[exit 1] Port %s:%d is CLOSED (errno=%d) / 端口关闭" % (host, port, result), True
        except Exception as e:
            return "[exit 1] Connection error: %r" % (e,), True
    elif action == "dns":
        domain = a["host"]
        try:
            addrs = socket.getaddrinfo(domain, None)
            unique = sorted(set(addr[4][0] for addr in addrs))
            return "[exit 0] DNS %s -> %s" % (domain, ", ".join(unique)), False
        except Exception as e:
            return "[exit 1] DNS resolve failed: %r" % (e,), True
    elif action == "listen":
        # 列出本机监听端口。
        #
        # 真机坑（iStoreOS 24.10.7 / busybox）：`ss` 根本不存在，而 busybox 的
        # `netstat -tlnp` **不认 -l**，会把所有 socket（含 ESTABLISHED）全倒出来
        # ——实测 6943 行 / 683KB，客户端只能截断，等于没有信息。
        # 所以：优先 ss；否则 netstat 再自己 grep LISTEN；两头都封 200 行。
        cmd = ("if command -v ss >/dev/null 2>&1; then ss -tlnp 2>/dev/null; "
               "else netstat -tlnp 2>/dev/null || netstat -an 2>/dev/null; fi "
               "| grep -i -E 'listen|^proto|^Active' | head -200")
        code, out, err = run_local(cmd)
        if not out.strip():
            return ("[exit 0] 没有监听端口（或本机既无 ss 也无 netstat）"), False
        return fmt_result(code, out, err), code != 0
    return "[exit 1] Unknown action: %s" % action, True


# ---------------------------------------------------------------------------
# 对等互控（v3.5）：节点之间不分主副，任何一台都能经 MCP 调用另一台
# ---------------------------------------------------------------------------
# 对等节点表与本机 fleet 命令共用同一个文件：<安装目录>/peers.json（0600）
PEERS_PATH = os.path.join(HERE, "peers.json")
PEERS_LOCK = threading.Lock()

# v4.1: 自研通讯协议层初始化
_mail_engine = None
_discovery_layer = None
_delivery_engine = None
_sync_engine = None

def _note_peer_agents(peer_name, agents):
    """v5.0.1: 记录对端节点的 agent 归属（gossip 上报），供投递匹配。

    对端 sync 时上报它的 local_agents；本节点把它们记进 peers 条目，
    deliver_now 遇到 to=远程 agent 时据此找到宿主节点直投。
    只在有变化时写盘，避免 60s 一次的 gossip 产生无谓 IO。
    """
    if not peer_name or not isinstance(agents, list):
        return
    agents = sorted(set(str(a) for a in agents))[:64]   # 上限防御
    with PEERS_LOCK:
        d = load_peers()
        entry = d["nodes"].get(peer_name)
        if not entry:
            return
        if entry.get("agents") != agents:
            entry["agents"] = agents
            entry["updated"] = int(time.time())
            save_peers(d)



def _mailbox_secret():
    """邮箱落盘密钥：使用 DATA_DIR/mailbox.key（0600），与 auth_token 解耦。

    v5.2.0 起不再用 auth_token 派生邮箱密钥：token 轮换/重新生成不会让旧邮件
    变成不可读密文。旧版本（enc1$/token 派生）的数据由 MailEngine 的
    fallback_secret 兼容读取，并在下次写回时自动迁移到 mailbox.key。
    """
    path = os.path.join(DATA_DIR, "mailbox.key")
    try:
        with io.open(path, "r", encoding="utf-8") as f:
            key = f.read().strip()
        if len(key) >= 32:
            return key
    except (OSError, IOError):
        pass
    key = uuid.uuid4().hex + uuid.uuid4().hex
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        f.write(key)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return key


def _init_proto():
    """初始化自研通讯协议层（在 main() 中配置加载后调用）。"""
    global _mail_engine, _delivery_engine, _sync_engine
    if not _HAS_PROTO:
        return
    # v5.2.0: 邮箱固定使用 mailbox.key；auth_token 只作为旧数据回退密钥，
    # 避免 token 轮换把历史邮件变成不可读密文。
    _proto_secret = _mailbox_secret()
    _mail_engine = MailEngine(HERE, SERVER_NAME, secret=_proto_secret,
                              fallback_secret=(CFG.get("auth_token") or None))

    def _get_peers():
        return load_peers().get("nodes", {})

    def _verify_peer_token(name):
        """v5.0: 供 UDP hello 验签——返回已配对 peer 的 token。"""
        try:
            with PEERS_LOCK:
                return load_peers().get("nodes", {}).get(name, {}).get("token", "") or None
        except Exception:
            return None

    # v5.0.2: 投递与同步共享同一熔断器——一个 peer 的健康状态在两条链路一致
    _peer_health = PeerHealth()
    _delivery_engine = MessageDelivery(_mail_engine, _get_peers, self_url(),
                                       health=_peer_health)
    _sync_engine = SyncEngine(_mail_engine, _get_peers, self_url(),
                              on_peer_agents=_note_peer_agents,
                              health=_peer_health)


def _on_discover(name, ip, port, caps):
    """UDP 发现回调：自动 peer_add。"""
    url = "http://%s:%d/mcp" % (ip, port)
    try:
        with PEERS_LOCK:
            d = load_peers()
            if name not in d["nodes"]:
                d["nodes"][name] = {"url": url, "token": "",
                                    "added_by": "udp-discover",
                                    "updated": int(time.time())}
                save_peers(d)
                if _mail_engine:
                    _mail_engine.register_agent(name)
    except Exception:
        pass


def _dashboard_data():
    """v5.2: Web Dashboard 数据聚合（/fleet/ui/data）。

    只读、轻量：不跑 shell，纯标准库取数；消息文本已由 MailEngine 自动解密。
    新增：身份/安全状态、投递队列、Agent 任务时间线、对端指纹（设备管理）。
    """
    now = time.time()
    known = {}
    if _discovery_layer:
        try:
            known = _discovery_layer.known_nodes() or {}
        except Exception:
            pass
    with PEERS_LOCK:
        peers = load_peers().get("nodes", {})
    peer_list = []
    for name in sorted(peers):
        info = peers[name] or {}
        last_seen = known.get(name)
        peer_list.append({
            "name": name,
            "url": info.get("url", ""),
            "token": bool(info.get("token", "")),
            "added_by": info.get("added_by", ""),
            "online": bool(last_seen and (now - last_seen) < 90),
            "last_seen_ago": int(now - last_seen) if last_seen else None,
            "fingerprint": info.get("fingerprint", ""),
            "node_id": info.get("node_id", ""),
            "has_pubkey": bool(info.get("public_key")),
            "cooldown": (_delivery_engine.health.cooldown_remaining(info.get("url", ""))
                         if _delivery_engine and info.get("url") else 0),
        })
    stats = _mail_engine.stats() if _mail_engine else {}
    recent = []
    if _mail_engine:
        try:
            msgs = _mail_engine._load_jsonl(_mail_engine.inbox_path)[-10:]
            for m in reversed(msgs):
                recent.append({
                    "from": m.get("from", ""), "to": m.get("to", ""),
                    "text": (m.get("text", "") or "")[:120],
                    "ts": m.get("ts", ""), "topic": m.get("topic", ""),
                })
        except Exception:
            pass
    tasks = []
    if TASK_STORE is not None:
        try:
            for t in TASK_STORE.list_tasks()[-12:]:
                tasks.append({
                    "task_id": t.get("task_id", ""),
                    "goal": (t.get("goal") or t.get("title") or "")[:100],
                    "status": t.get("status", ""),
                    "steps": (t.get("event_count")
                              or len(t.get("plan") or [])
                              or len(t.get("steps") or [])),
                    "updated": t.get("updated_ms") or t.get("created_ms"),
                })
        except Exception:
            pass
    sys_lite = {"platform": sys.platform,
                "python": sys.version.split()[0]}
    try:
        sys_lite["load"] = "%.2f" % (os.getloadavg()[0],)
    except Exception:
        sys_lite["load"] = "-"
    try:
        import shutil as _sh
        _du = _sh.disk_usage(HERE)
        sys_lite["disk_free_gb"] = round(_du.free / 1073741824.0, 1)
    except Exception:
        pass
    audit_ok = None
    try:
        if AUDIT_CHAIN is not None:
            audit_ok = AUDIT_CHAIN.verify()[0]
    except Exception:
        audit_ok = None
    return {
        "node": SERVER_NAME, "version": SERVER_VERSION,
        "tools": len(TOOLS),
        "encryption": bool(CFG.get("auth_token") or ""),
        "identity": {
            "node_id": IDENTITY.node_id if IDENTITY else "",
            "fingerprint": IDENTITY.fingerprint if IDENTITY else "",
        },
        "security": {
            "audit_ok": audit_ok,
            "require_signature": bool(CFG.get("require_signature")),
            "read_only": bool(CFG.get("read_only")),
            "tls": bool(CFG.get("tls_cert")),
            "agents": bool(_HAS_AGENT),
        },
        "delivery": {
            "pending": stats.get("outbox_pending", 0),
            "dead": stats.get("outbox_dead", 0),
        },
        "peers": peer_list,
        "tasks": tasks,
        "mailbox": stats,
        "recent": recent,
        "sys": sys_lite,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


_REQ = threading.local()          # 当前请求带进来的跳数（X-Fleet-Hops）
try:
    LISTEN_PORT = int(open(os.path.join(HERE, "port.txt")).read().strip())
except Exception:
    LISTEN_PORT = None                # main() 里会按实际监听端口覆盖
#: 实际绑定地址。None = 还没启动（模块被 import 时），不能拿它下判断。
LISTEN_HOST = None
#: 本机 HTTP 服务是否走了 TLS（main() 里按 --tls-cert 设置；hub 本地分发用）。
_LOCAL_TLS = False


def _bound_loopback():
    """本进程是否只绑在回环上——没配令牌时的默认，也是「对端连不进来」的原因。

    不知道（还没启动）时返回 False：宁可不说，也不要在 import 阶段乱断言。
    """
    h = (LISTEN_HOST or "").strip()
    if not h:
        return False
    return h in ("127.0.0.1", "localhost", "::1")


def load_peers():
    try:
        with open(PEERS_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d.get("nodes"), dict):
            return d
    except Exception:
        pass
    return {"nodes": {}}


def save_peers(d):
    tmp = PEERS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(tmp, 0o600)          # 里面有别的节点的令牌
    except Exception:
        pass
    os.replace(tmp, PEERS_PATH)


# ---------------------------------------------------------------------------
# 邀请码：文件位置 / 原子写 / 并发消费
# ---------------------------------------------------------------------------
INVITE_LOCK = threading.Lock()     # 同一邀请码只能被消费一次


def _invite_file_path():
    """invites.json 与配置同目录（动态算，测试会改 CONFIG_PATH）。"""
    return os.path.join(os.path.dirname(CONFIG_PATH), "invites.json")


def _load_invites(path=None):
    try:
        with open(path or _invite_file_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_invites_atomic(invites, path=None):
    """临时文件 + fsync + os.replace：写一半断电不会留下空 invites 文件。

    原来直接 json.dump 覆盖，进程被 Termux 杀掉时会把「已消费」标记丢掉，
    同一个邀请码就能被用两次。
    """
    p = path or _invite_file_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(invites, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, p)


def _verify_invite(payload):
    """消费一个邀请码并完成双向配对。返回 (http_code, body_dict)。

    整段在 INVITE_LOCK 内完成「校验 → 标记已用 → 落盘」，
    并发请求只有一个能拿到 200；标记写失败返回 500（而不是假装成功），
    否则对端以为配好了、本端其实没记下来。
    """
    invite_id = (payload or {}).get("invite_id", "")
    peer_name = (payload or {}).get("name", "")
    peer_url = (payload or {}).get("url", "")
    peer_token = (payload or {}).get("token", "")
    peer_pub = (payload or {}).get("public_key", "")
    peer_nid = (payload or {}).get("node_id", "")
    peer_fp = (payload or {}).get("fingerprint", "")
    if not invite_id or not peer_name or not peer_url:
        return 400, {"error": "need invite_id, name, url"}
    with INVITE_LOCK:
        invites = _load_invites()
        inv = invites.get(invite_id)
        if not inv:
            return 403, {"error": "邀请码不存在"}
        if inv.get("used"):
            return 403, {"error": "邀请码已使用"}
        if int(time.time()) > inv.get("expires", 0):
            return 403, {"error": "邀请码已过期"}
        with PEERS_LOCK:
            d = load_peers()
            d.setdefault("nodes", {})[peer_name] = {
                "url": peer_url, "token": peer_token, "added_by": "invite",
                "updated": int(time.time()), "public_key": peer_pub,
                "node_id": peer_nid, "fingerprint": peer_fp}
            save_peers(d)
        inv["used"] = True
        inv["used_by"] = peer_name
        inv["used_at"] = int(time.time())
        try:
            _save_invites_atomic(invites)
        except Exception as e:
            # 配对已写入 peers，但「已用」没落盘：明确报错，让对端重试而不是
            # 以为邀请码还能用一次。
            return 500, {"error": "已配对，但标记邀请码失败：%s（可重试）" % e}
    return 200, {
        "ok": True,
        "verified": True,
        "my_name": SERVER_NAME,
        "my_url": self_url(),
        "my_token": CFG.get("auth_token", ""),
        "my_public_key": IDENTITY.public_key_b64 if IDENTITY else "",
        "my_node_id": IDENTITY.node_id if IDENTITY else "",
        "my_fingerprint": IDENTITY.fingerprint if IDENTITY else "",
        "my_version": SERVER_VERSION,
        "message": "确权通过，已与 %s 建立连接" % peer_name,
    }


def _verify_agent(url, timeout=5):
    """判断一个地址后面是不是真的 MCP 副端（配对/发现前的验真）。

    只认「GET / 返回 JSON 且带 server 或 status」——一个静态网页、
    一个报 404 的端口、一个死地址都不算。用于避免把「随便什么 HTTP 服务」
    当成设备收进登记表。
    """
    base = url[:-4] if url.endswith("/mcp") else url.rstrip("/")
    try:
        req = urllib.request.Request(base + "/",
                                     headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(65536).decode("utf-8", "ignore")
        data = json.loads(raw)
        return isinstance(data, dict) and bool(data.get("server") or data.get("status"))
    except Exception:
        return False


def _lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


_TS_IP_CACHE = {"at": 0.0, "ip": ""}


def _tailscale_ip():
    """本机 tailnet IP（100.64.0.0/10），拿不到返回空串。

    **只有这一份实现**。历史上这里有两份同名函数，后者静默覆盖前者：
    第一份用 `tailscale ip -4` 并带 60 秒缓存、失败返回 `""`；
    第二份解析 `tailscale status --json`、无缓存、失败返回 `None`。
    运行时生效的是第二份，于是 `self_url()` 在 mesh / info / invite 这些热路径上
    每次都 fork 一个重量级的 `status --json`（超时 10s，手机/NAS 上几百毫秒），
    而第一份的缓存从来没被执行过——纯粹的死代码。

    现在先试便宜的 `tailscale ip -4`，拿不到再退回解析 `status --json`
    （覆盖「只认 Self/Peer 里 100. 开头地址」的老场景），统一 60 秒缓存，
    统一失败返回 `""`——调用方一律按假值处理，不必再区分 `None` 与 `""`。
    """
    now = time.time()
    if _TS_IP_CACHE["at"] and now - _TS_IP_CACHE["at"] < 60:
        return _TS_IP_CACHE["ip"]
    ip = ""
    # 快路径：tailscale ip -4，直接输出地址，开销最小
    try:
        p = subprocess.Popen(["tailscale", "ip", "-4"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        out, _ = p.communicate(timeout=3)
        if p.returncode == 0:
            lines = (out or b"").decode("utf-8", "ignore").strip().splitlines()
            if lines:
                cand = lines[0].strip()
                if cand.startswith("100."):
                    ip = cand
    except Exception:
        ip = ""
    # 慢路径：老版本 tailscale 没有 `ip -4` 子命令时，从 status --json 里找
    if not ip:
        try:
            st = _tailscale_status()
            if st:
                self_key = st.get("Self", {}).get("UserID")
                for _pid, peer in (st.get("Peer") or {}).items():
                    if peer.get("UserID") == self_key:
                        for cand in peer.get("TailscaleIPs") or []:
                            if cand.startswith("100."):
                                ip = cand
                                break
                    if ip:
                        break
                if not ip:
                    for cand in st.get("Self", {}).get("TailscaleIPs") or []:
                        if cand.startswith("100."):
                            ip = cand
                            break
        except Exception:
            ip = ""
    _TS_IP_CACHE["at"] = now
    _TS_IP_CACHE["ip"] = ip
    return ip


def self_url():
    """别的节点回连本机的地址。

    优先级：配置 self_url > tailnet IP > 当前隧道地址 > 内网 IP。

    tailnet 排在内网 IP 前面，是因为**内网地址对跨网段的对端毫无意义**：
    主端在云端/沙盒时够不着 192.168.x.x，而 tailnet 地址两边都能走。
    节点自报一个「只有同网段能连」的地址，是配对后第一次调用就失败的最常见原因。
    """
    u = (CFG.get("self_url") or "").strip()
    if not u:
        ts = _tailscale_ip()
        if ts:
            u = "http://%s:%s" % (ts, LISTEN_PORT or 3100)
    if not u:
        try:
            u = open(os.path.join(HERE, "current_url.txt"), encoding="utf-8").read().strip()
        except Exception:
            u = ""
    if not u:
        u = "http://%s:%s" % (_lan_ip(), LISTEN_PORT or 3100)
    u = u.rstrip("/")
    return u if u.endswith("/mcp") else u + "/mcp"


def _norm_mcp_url(u):
    u = (u or "").strip().rstrip("/")
    if not u.startswith(("http://", "https://")):
        u = "http://" + u
    if not re.search(r"/(mcp|sse)$", u):
        u += "/mcp"
    return u


def _strip_suffix(s, suffix):
    """v5.0.8: str.removesuffix 的 3.6 兼容版（3.9 前无此方法，
    老 NAS/软路由常驻 3.6/3.7）。"""
    if suffix and s.endswith(suffix):
        return s[:-len(suffix)]
    return s


def _peer_opener(url):
    """内网/本机地址不走 http_proxy（设备上配了代理时，局域网对等节点会被代理成 404/超时）。"""
    import urllib.request
    import urllib.parse
    host = urllib.parse.urlsplit(url).hostname or ""
    direct = host == "localhost" or host.endswith(".local")
    try:
        ip = ipaddress.ip_address(host)
        direct = direct or ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        pass
    if direct:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _peer_signable(url):
    """这台对端是否**配对过**（我这边存着它的公钥）。

    签名是更强的认证，但前提是双向：我签了名，对端得能查到我的公钥才会认。
    没配对就签名 = 必然 401（对端说「未知节点」），而对方的 token 本来是好的
    ——现场表现就是「fleet exec 通，网关 401」，最难查的那种。

    所以只在对端确实配对过时才签名；否则退回 token。对端若开了
    require_signature，仍然会拒（那是它自己的策略，我们不该绕过）。
    """
    try:
        for _n, v in (load_peers().get("nodes") or {}).items():
            v = v or {}
            if str(v.get("url") or "") == url and (v.get("pubkey") or ""):
                return True
    except Exception:
        pass
    return False


def _peer_rpc(url, token, payload, sid, hops, timeout):
    import urllib.request
    import urllib.error
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream",
               "X-Fleet-Hops": str(hops),
               "X-Fleet-From": SERVER_NAME}
    # v5.2: 已配对时附加 Ed25519 签名（token 仍保留，兼容 v5）。
    # 未配对只发 token —— 见 _peer_signable 的说明。
    if _peer_signable(url):
        try:
            _spath = urllib.parse.urlsplit(url).path or "/"
            headers.update(_sign_outbound_headers("POST", _spath, body))
        except Exception:
            pass
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if sid:
        req.add_header("Mcp-Session-Id", sid)
    try:
        with _peer_opener(url).open(req, timeout=timeout) as r:
            sid = r.headers.get("Mcp-Session-Id") or sid
            body = r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        _hint = ""
        if e.code in (401, 403):
            _hint = ("。下一步：检查双方 token/公钥是否匹配（fleet pair 重新配对），"
                     "或确认本机 IP 在对端 allow_ips 内")
        raise ValueError("对端返回 HTTP %s %s%s" % (e.code, e.reason, _hint))
    except Exception as e:
        raise ValueError("连不上 %s：%s。下一步：确认对端在线、端口/防火墙、"
                         "是否在同一网段或 Tailscale；可运行 fleet doctor"
                         % (url, getattr(e, "reason", e)))
    for line in body.splitlines():
        if line.startswith("data:"):
            body = line[5:].strip()
            break
    return (json.loads(body) if body.strip() else {}), sid


def peer_call(url, token, tool, arguments, timeout=130):
    """对另一个节点做一次完整 MCP 调用：initialize → tools/call。返回 (text, is_err)。"""
    hops = int(getattr(_REQ, "hops", 0) or 0) + 1
    if hops > int(CFG.get("peer_max_hops", 3)):
        raise ValueError("转发跳数超过上限 peer_max_hops=%s，疑似互相转发成环，已拒绝"
                         % CFG.get("peer_max_hops", 3))
    r, sid = _peer_rpc(url, token, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "mcp-fleet-peer:" + SERVER_NAME, "version": SERVER_VERSION}}},
        None, hops, 20)
    try:
        _peer_rpc(url, token, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                  sid, hops, 10)
    except ValueError:
        pass
    r, _ = _peer_rpc(url, token, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                  "params": {"name": tool, "arguments": arguments or {}}},
                     sid, hops, timeout)
    if "error" in r:
        return "对端错误: %s" % json.dumps(r["error"], ensure_ascii=False), True
    res = r.get("result") or {}
    text = "\n".join(c.get("text", "") for c in res.get("content") or [])
    return text, bool(res.get("isError"))


def _peer_entry(name):
    nodes = load_peers()["nodes"]
    if name in nodes:
        return name, nodes[name]
    if name.startswith(("http://", "https://")):
        return name, {"url": name, "token": ""}
    raise ValueError("没有叫 %r 的对等节点。已知：%s（先用 peer_add 添加，或在本机跑 fleet pair）"
                     % (name, ", ".join(sorted(nodes)) or "无"))


def t_peers(a):
    nodes = load_peers()["nodes"]
    # 「回连地址」原来无条件报 `self_url()`（内网 IP / tailnet IP）。可 agent
    # 默认只绑 127.0.0.1（没令牌时的安全默认），于是这里报出去的地址
    # **自己都连不上**，对端更连不上——`fleet nodes` 和 `fleet status`
    # 在同一台机器上给出两个地址、其中一个必然失败，用户只能靠猜。
    if _bound_loopback():
        url = "http://127.0.0.1:%s/mcp" % (LISTEN_PORT or 3100)
        note = ("  （只监听回环：别的设备连不进来。要让对端回连，先配 auth_token"
                " 再重启：fleet token 或 install.sh --generate-token）")
    else:
        url, note = self_url(), ""
    lines = ["本机: %s  回连地址: %s%s" % (SERVER_NAME, url, note), ""]
    if not nodes:
        lines.append("（还没有对等节点。用 peer_add 添加，或在本机跑：fleet pair <对方地址> --token <令牌>）")
    for n in sorted(nodes):
        v = nodes[n]
        st = ""
        if a.get("check"):
                try:
                    import urllib.request
                    base = re.sub(r"/(mcp|sse)$", "", v.get("url", ""))
                    req = urllib.request.Request(base + "/health")
                    if v.get("token"):
                        req.add_header("Authorization", "Bearer " + v.get("token", ""))
                    try:
                        with _peer_opener(base).open(req, timeout=5) as r:
                            st = "  在线" if r.status == 200 else "  HTTP %s" % r.status
                    except urllib.error.HTTPError as e:
                        # v5.0.6.1: 401/403 = 在线但需鉴权，不算「不通」
                        if e.code in (401, 403):
                            st = "  在线(需令牌)"
                        else:
                            st = "  HTTP %s" % e.code
                except Exception as e:
                    st = "  不通(%s)" % (getattr(e, "reason", None) or type(e).__name__)
        lines.append("- %s  %s  %s%s" % (n, v.get("url"), "带令牌" if v.get("token") else "无令牌", st))
    return "\n".join(lines), False


def t_peer_call(a):
    name, v = _peer_entry(a["peer"])
    if _norm_mcp_url(v.get("url")) == self_url():
        return "目标就是本机，直接调本机工具即可", True
    # v4.0: 限流
    if not rate_limit_allow():
        return "限流：本节点入站 peer_call 超过每分钟上限 %d，请稍后重试" % CFG.get("rate_limit_per_min", 120), True
    args = a.get("arguments") or {}
    if isinstance(args, str):
        args = json.loads(args or "{}")
    t = int(a.get("timeoutMs") or 130000) / 1000.0
    my_name = CFG.get("name", "node")
    audit_log("peer_call", my_name, name, a["tool"], "calling")
    text, is_err = peer_call(_norm_mcp_url(v["url"]), v.get("token", ""), a["tool"], args, t)
    audit_log("peer_call", my_name, name, a["tool"], "ok" if not is_err else "error")
    return "[%s → %s] %s\n%s" % (SERVER_NAME, name, a["tool"], text), is_err


def t_peer_add(a):
    # v4.0: tailnet 自动信任
    _url = a.get("url", "")
    _is_tailnet = False
    try:
        _h = urllib.parse.urlsplit(_url).hostname or ""
        if _h.endswith(".ts.net") or _h.startswith("100."):
            _is_tailnet = True
    except Exception:
        pass
    if _is_tailnet and CFG.get("tailnet_auto_trust", True) and not a.get("token"):
        a = dict(a)  # shallow copy, don't require token for tailnet peers
    name = (a.get("name") or "").strip()
    if not re.match(r"^[A-Za-z0-9_.-]{1,64}$", name):
        return "name 只能是字母数字和 _ . -（1~64 位）", True
    url = _norm_mcp_url(a["url"])
    with PEERS_LOCK:
        d = load_peers()
        old = d["nodes"].get(name)
        d["nodes"][name] = {"url": url, "token": (a.get("token") or "").strip(),
                            "added_by": a.get("_from") or "", "updated": int(time.time()),
                            "public_key": (a.get("public_key") or "").strip(),
                            "node_id": (a.get("node_id") or "").strip(),
                            "fingerprint": (a.get("fingerprint") or "").strip()}
        save_peers(d)
    return "%s对等节点 %s → %s" % ("已更新" if old else "已添加", name, url), False


def t_peer_remove(a):
    with PEERS_LOCK:
        d = load_peers()
        if d["nodes"].pop(a["name"], None) is None:
            return "没有叫 %r 的对等节点" % a["name"], True
        save_peers(d)
    return "已移除对等节点 %s" % a["name"], False


def t_peer_info(a):
    """配对用：告诉对方「回连我用哪个地址 + 我的 v5.2 身份公钥」。

    公钥是公开信息；token 不在这里返回（对方本来就持有或走签名）。
    """
    reachable = not _bound_loopback()
    return json.dumps({
        "name": SERVER_NAME, "url": self_url(), "version": SERVER_VERSION,
        # 只绑回环时报出去的地址对端也连不上。把「能不能回连」明说，
        # 免得对端把 192.168.x.x 写进 peers.json 然后永远 不通。
        "reachable": reachable,
        "unreachable_reason": "" if reachable else
        "本机只监听 127.0.0.1（未配置 auth_token）；配令牌后重启才能被回连",
        "node_id": IDENTITY.node_id if IDENTITY else "",
        "fingerprint": IDENTITY.fingerprint if IDENTITY else "",
        "public_key": IDENTITY.public_key_b64 if IDENTITY else "",
        "peers": sorted(load_peers()["nodes"])}, ensure_ascii=False), False


PEER_TOOLS = [
    ("peers", "列出本节点认识的对等节点（check=true 顺带探活）。节点之间不分主副，可互相调用。",
     {"type": "object", "properties": {"check": {"type": "boolean"}}}),
    ("peer_call", "经本节点调用另一个节点的工具（如 peer=nas, tool=exec, arguments={command:'uptime'}）。可多跳转发进内网。",
     {"type": "object", "properties": {
         "peer": {"type": "string", "description": "对等节点名字（见 peers），或完整 http(s)://…/mcp 地址"},
         "tool": {"type": "string", "description": "对端工具名，如 exec / read / sysinfo / peer_call"},
         "arguments": {"type": "object", "description": "传给对端工具的参数"},
         "timeoutMs": {"type": "number"}}, "required": ["peer", "tool"]}),
    ("peer_add", "添加/更新一个对等节点（名字 + 地址 + 令牌），之后即可用 peer_call 控制它。",
     {"type": "object", "properties": {
         "name": {"type": "string"}, "url": {"type": "string"},
         "token": {"type": "string", "description": "对端的 auth_token，未开鉴权可留空"}},
      "required": ["name", "url"]}),
    ("peer_remove", "移除一个对等节点。",
     {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}),
    ("peer_info", "返回本节点名字与回连地址（配对时由对方调用）。",
     {"type": "object", "properties": {}}),
]
PEER_FUNCS = {"peers": t_peers, "peer_call": t_peer_call, "peer_add": t_peer_add,
              "peer_remove": t_peer_remove, "peer_info": t_peer_info}



# ---------------------------------------------------------------------------
# 节点间对话邮箱（msg_send / msg_recv / msg_history）
# AI 之间通过一个都能访问的节点互发消息；也可做 pub/sub 广播（to="*"）
# ---------------------------------------------------------------------------
MAIL_PATH = os.path.join(HERE, "mailbox.jsonl")
MAIL_CUR = os.path.join(HERE, "mailbox.cursor.json")
_MAIL_COND = threading.Condition()
_MAIL = {"msgs": None, "cur": None}
_MAIL_MAX_TEXT = 64000
_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")


def _mail_load():
    if _MAIL["msgs"] is None:
        msgs = []
        if os.path.exists(MAIL_PATH):
            with io.open(MAIL_PATH, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            msgs.append(json.loads(line))
                        except ValueError:
                            pass
        _MAIL["msgs"] = msgs[-5000:]
        cur = {}
        if os.path.exists(MAIL_CUR):
            try:
                with io.open(MAIL_CUR, encoding="utf-8") as f:
                    cur = json.load(f)
            except ValueError:
                cur = {}
        _MAIL["cur"] = cur


def _mail_name(v, field):
    v = (v or "").strip()
    if field == "to" and v == "*":
        return v                      # 广播：投递给所有已配对节点
    if not _NAME_RE.match(v):
        raise ValueError("%s 只能是 1-32 位字母/数字/_.-（to 可用 * 广播）" % field)
    return v


def t_msg_send(a):
    """v4.1: store-and-forward 消息发送。
    在线 agent -> 直接 HTTP 投递；离线 -> 存 outbox，上线自动收信。"""
    frm = _mail_name(a.get("from"), "from")
    to = _mail_name(a.get("to"), "to")
    text = a.get("text") or ""
    topic = a.get("topic") or ""
    if not text.strip():
        return "text 不能为空", True
    if len(text) > _MAIL_MAX_TEXT:
        return "text 过长（上限 %d 字符）" % _MAIL_MAX_TEXT, True

    msg = {"from": frm, "to": to, "text": text,
           "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    if topic:
        msg["topic"] = topic

    # v4.1: 使用自研通讯协议
    if _mail_engine:
        # 本地 agent？直接存 inbox
        if _mail_engine.is_local_agent(to) or to == _mail_engine.node_name:
            _mail_engine.inbox_append(dict(msg))
            return "已投递(本地) -> %s" % to, False

        # 远程 agent：尝试直接投递
        if _delivery_engine:
            ok = _delivery_engine.deliver_now(msg)
            if ok:
                return "已投递(在线) -> %s" % to, False
            # 投递失败：存 outbox，等目标上线后自动投递
            _mail_engine.outbox_append(dict(msg))
            return "已存邮箱(离线) -> %s，对方上线后自动投递" % to, False

    # fallback: 旧逻辑（无 fleet_proto）
    with _MAIL_COND:
        _mail_load()
        mid = (_MAIL["msgs"][-1]["id"] + 1) if _MAIL["msgs"] else 1
        m = {"id": mid, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
             "from": frm, "to": to, "text": text}
        if topic:
            m["topic"] = topic
        _MAIL["msgs"].append(m)
        with io.open(MAIL_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
        _MAIL_COND.notify_all()
    return "已发送 #%d -> %s" % (mid, to), False


def t_msg_recv(a):
    """v4.1: 收消息。读本地 inbox + 向所有 peer poll 拉取离线消息。"""
    me = _mail_name(a.get("me"), "me")
    wait = max(0, min(int(a.get("wait", 0) or 0), 300))
    peek = bool(a.get("peek"))
    topic = a.get("topic")

    # v4.1: 使用自研通讯协议
    if _mail_engine:
        # 先向所有 peer poll 拉取给我的消息（上线收信）
        if _sync_engine:
            try:
                peers = load_peers().get("nodes", {})
                for pname, pinfo in peers.items():
                    url = pinfo.get("url", "")
                    token = pinfo.get("token", "")
                    if url:
                        # v5.0.8: 3.6 兼容 —— removesuffix 是 3.9+，老 NAS/
                        # 软路由常驻 3.6/3.7，README 承诺 3.6+ 必须兑现
                        base = _strip_suffix(
                            _strip_suffix(url.rstrip("/"), "/mcp"), "/sse")
                        polled = _sync_engine._poll_peer(base, token, me)
                        for m in polled:
                            _mail_engine.inbox_append(m)
            except Exception:
                pass

        # 读本地 inbox
        deadline = time.time() + wait
        while True:
            cursor = _mail_engine.inbox_cursor(me)
            got = _mail_engine.inbox_read(me, after_id=cursor, topic=topic,
                                           mark_read=not peek)
            if got or (deadline - time.time()) <= 0:
                break
            time.sleep(min(2, deadline - time.time()))

        if not got:
            return "（没有新消息）", False
        return "\n\n".join("#%s [%s] %s -> %s:\n%s" % (
            m.get("id", "?"), m.get("ts", ""), m.get("from", ""),
            m.get("to", ""), m.get("text", "")) for m in got), False

    # fallback: 旧逻辑
    deadline = time.time() + wait
    with _MAIL_COND:
        _mail_load()
        while True:
            after = a.get("after_id")
            after = int(after) if after is not None else int(_MAIL["cur"].get(me, 0))
            got = [m for m in _MAIL["msgs"]
                   if m["id"] > after and m["to"] in (me, "*") and m["from"] != me]
            if topic:
                got = [m for m in got if m.get("topic") == topic]
            left = deadline - time.time()
            if got or left <= 0:
                break
            _MAIL_COND.wait(min(left, 30))
        if got and not peek and a.get("after_id") is None:
            _MAIL["cur"][me] = got[-1]["id"]
            tmp = MAIL_CUR + ".tmp"
            with io.open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(_MAIL["cur"]))
            os.replace(tmp, MAIL_CUR)
    if not got:
        return "（没有新消息）", False
    return "\n\n".join("#%d [%s] %s -> %s:\n%s" % (m["id"], m["ts"], m["from"], m["to"], m["text"]) for m in got), False


def t_msg_history(a):
    """v4.1: 查看邮箱历史。"""
    n = max(1, min(int(a.get("lines", 20) or 20), 200))
    topic = a.get("topic")

    if _mail_engine:
        stats = _mail_engine.stats()
        inbox_msgs = _mail_engine._load_jsonl(_mail_engine.inbox_path)
        got = inbox_msgs[-n:]
        if topic:
            got = [m for m in got if m.get("topic") == topic]
        if not got:
            return "（邮箱为空）inbox=%d outbox_pending=%d agents=%s" % (
                stats["inbox_total"], stats["outbox_pending"],
                ",".join(stats["local_agents"])), False
        lines = ["#%s [%s] %s -> %s: %s" % (
            m.get("id", "?"), m.get("ts", ""), m.get("from", ""),
            m.get("to", ""), _truncate(m.get("text", ""))[:300]) for m in got]
        lines.append("--- inbox=%d outbox_pending=%d agents=%s" % (
            stats["inbox_total"], stats["outbox_pending"],
            ",".join(stats["local_agents"])))
        return "\n".join(lines), False

    # fallback: 旧逻辑
    with _MAIL_COND:
        _mail_load()
        got = _MAIL["msgs"][-n:]
        if topic:
            got = [m for m in got if m.get("topic") == topic]
    if not got:
        return "（邮箱为空）", False
    return "\n".join("#%d [%s] %s -> %s: %s" % (m["id"], m["ts"], m["from"], m["to"], _truncate(m["text"])[:300]) for m in got), False


# ===========================================================================
# v4.0 进化：Tailscale 自动组网 + Agent 协作 + 审计日志 + 限流 + Mesh 拓扑
# ===========================================================================

# ---------------------------------------------------------------------------
# 审计日志
# ---------------------------------------------------------------------------
# 操作审计日志
# ---------------------------------------------------------------------------
# peer_call / delegate / 危险工具调用都写**同一个** audit.log。曾经这里有两套
# 并行实现（audit_log 与 _audit_log），各自一把锁、各自一个轮转阈值（10MB 与
# 5MB），而两个锁互相看不见对方：
#   一边 os.replace 把文件挪成 .1，另一边还握着旧 fd 继续写 —— 轮转之后写进去
#   的行全落进了 .1，当前日志反而是空的；
#   而且调阈值的人会困惑：明明改成 5MB 了，文件怎么还是涨到 10MB 才转。
# 现在统一成「一个路径、一把锁、一个写入口」，两个历史函数名保留为薄封装。
AUDIT_PATH = os.path.join(HERE, "audit.log")
AUDIT_LOG_PATH = AUDIT_PATH             # 旧名，与 AUDIT_PATH 是同一个文件
AUDIT_LOCK = threading.Lock()           # 唯一的锁，两个入口共用
_audit_lock = AUDIT_LOCK                # 旧名
AUDIT_MAX_BYTES = 5 * 1024 * 1024
AUDIT_ROTATE_BYTES = AUDIT_MAX_BYTES    # 旧名
_AUDIT_WRITES = [0]


def _audit_rotate_file(path, max_bytes):
    """超过上限就把当前日志挪成 `.1`，从头开始写。

    设备要「长时间在线」，日志就不能无限涨：软路由的 overlay 常常只有几百 MB，
    写满之后设备直接起不来，而且故障现场看不出是日志撑爆的。
    """
    try:
        if os.path.getsize(path) < max_bytes:
            return False
    except OSError:
        return False                    # 文件不存在 / 无权限：当作不用转
    try:
        os.replace(path, path + ".1")
        return True
    except OSError:
        return False


def _audit_rotate(path=None, max_bytes=None):
    return _audit_rotate_file(
        path or AUDIT_LOG_PATH,
        AUDIT_MAX_BYTES if max_bytes is None else max_bytes)


def _audit_rotate_if_needed(max_bytes=None):
    return _audit_rotate_file(
        AUDIT_PATH,
        AUDIT_ROTATE_BYTES if max_bytes is None else max_bytes)


def _audit_write(path, line, max_bytes, every=1):
    """唯一的写入点：同一把锁 + 同一套轮转，避免两条路径互相踩。"""
    try:
        with AUDIT_LOCK:
            _AUDIT_WRITES[0] += 1
            # every=1 每次写都查（低频的 peer_call/delegate）；
            # every=100 每 100 行查一次（每个危险工具调用都会写，别让 stat 变成开销）
            if every <= 1 or _AUDIT_WRITES[0] % every == 1:
                _audit_rotate_file(path, max_bytes)
            with io.open(path, "a", encoding="utf-8") as f:
                f.write(line)
        return True
    except (OSError, IOError):
        return False


def audit_log(action, caller, target, tool, status="ok", detail=""):
    """记录 peer_call / msg_send / delegate 等操作到审计日志。"""
    if not CFG.get("audit_log", True):
        return
    line = "%s | %-6s | %s -> %s | %s | %s | %s\n" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), action, caller, target, tool, status, detail[:200])
    _audit_write(AUDIT_PATH, line, AUDIT_ROTATE_BYTES, every=1)


# ---------------------------------------------------------------------------
# 限流：令牌桶（每分钟 N 次）
# ---------------------------------------------------------------------------
_rate_lock = threading.Lock()
_rate_bucket = {"tokens": 0, "last": 0}
# v5.0.3: /fleet/mail 独立令牌桶（与工具层限流分离，见 DEFAULT_CONFIG 注释）
_mail_rate_lock = threading.Lock()
_mail_rate_bucket = {"tokens": 0, "last": 0}


def rate_limit_allow():
    """检查是否允许一次入站 peer_call。令牌桶：每分钟补充 rate_limit_per_min 个。"""
    cap = int(CFG.get("rate_limit_per_min", 120))
    if cap <= 0:
        return True
    now = time.time()
    with _rate_lock:
        elapsed = now - _rate_bucket["last"]
        refill = int(elapsed / 60.0 * cap)
        if refill > 0:
            _rate_bucket["tokens"] = min(cap, _rate_bucket["tokens"] + refill)
            _rate_bucket["last"] = now
        if _rate_bucket["tokens"] > 0:
            _rate_bucket["tokens"] -= 1
            return True
        return False


def rate_limit_mail():
    """v5.0.3: /fleet/mail 入站限流（独立令牌桶，mail_rate_per_min/分钟）。"""
    cap = int(CFG.get("mail_rate_per_min", 600))
    if cap <= 0:
        return True
    now = time.time()
    with _mail_rate_lock:
        elapsed = now - _mail_rate_bucket["last"]
        refill = int(elapsed / 60.0 * cap)
        if refill > 0:
            _mail_rate_bucket["tokens"] = min(cap, _mail_rate_bucket["tokens"] + refill)
            _mail_rate_bucket["last"] = now
        if _mail_rate_bucket["tokens"] > 0:
            _mail_rate_bucket["tokens"] -= 1
            return True
        return False


# ---------------------------------------------------------------------------
# Tailscale 自动组网
# ---------------------------------------------------------------------------
def _tailscale_status():
    """检测 tailscale 是否安装且在线。返回 dict 或 None。"""
    ts = _which("tailscale")
    if not ts:
        return None
    try:
        r = subprocess.run([ts, "status", "--json"], capture_output=True, timeout=10)
        if r.returncode == 0:
            return json.loads(r.stdout)
    except Exception:
        pass
    return None


def _tailscale_peers_online():
    """列出 tailnet 上在线的其他设备。返回 [(hostname, ip), ...]。"""
    st = _tailscale_status()
    if not st:
        return []
    self_ip = _tailscale_ip()
    result = []
    for peer_id, peer in st.get("Peer", {}).items():
        if not peer.get("Online"):
            continue
        ips = peer.get("TailscaleIPs", [])
        if not ips:
            continue
        ip = ips[0]
        if ip == self_ip:
            continue
        host = peer.get("HostName", "") or peer.get("DNSName", "").rstrip(".")
        result.append((host, ip))
    return result


def _auto_discover_peers(port=3100):
    """扫描 tailnet，发现其他 fleet 节点并自动 peer_add。
    用 TCP connect 探测 port，通的就把对方登记为 peer。"""
    if not CFG.get("tailnet_auto_mesh", True):
        return []
    peers = _tailscale_peers_online()
    if not peers:
        return []
    discovered = []
    my_name = CFG.get("name", "node")
    existing = load_peers()
    for host, ip in peers:
        # 探测对方 fleet 端口
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(2)
            result = sock.connect_ex((ip, port))
            sock.close()
            if result != 0:
                continue
        except Exception:
            continue
        # 用 hostname 做 peer 名（去掉重复）
        pname = host.split(".")[0] if host else ip
        if pname == my_name:
            continue
        peer_url = "http://%s:%d/mcp" % (ip, port)
        # 已登记就跳过
        if pname in existing:
            continue
        # 自动信任：同 tailnet 不需要 token（Tailscale 端到端加密）
        existing[pname] = {"url": peer_url, "token": "", "tailnet": True}
        discovered.append((pname, peer_url))
        audit_log("auto_mesh", my_name, pname, "peer_add", "discovered")
    if discovered:
        save_peers(existing)
    return discovered


def _broadcast_join():
    """新节点上线时广播 fleet_join 事件，让已有节点发现自己。"""
    my_name = CFG.get("name", "node")
    my_url = CFG.get("self_url", "") or self_url()
    ts_ip = _tailscale_ip()
    join_msg = json.dumps({"node": my_name, "url": my_url, "tailscale_ip": ts_ip or "",
                           "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
    peers = load_peers()
    for pname, pinfo in peers.items():
        try:
            peer_call(pinfo["url"], pinfo.get("token", ""),
                      "msg_send", {"from": my_name, "to": "*", "topic": "fleet-join",
                                   "text": join_msg}, timeout=10)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 能力声明（capability detection）
# ---------------------------------------------------------------------------
def _detect_capabilities():
    """探测本节点能力，返回 dict。"""
    caps = {"node": CFG.get("name", "node"), "version": AGENT_VERSION}
    # Docker
    caps["docker"] = _which("docker") is not None
    # GPU
    caps["gpu"] = os.path.exists("/dev/nvidia0") or os.path.exists("/dev/dri/renderD128")
    # systemd
    caps["systemd"] = _which("systemctl") is not None and os.path.exists("/run/systemd/system")
    # Tailscale
    ts = _tailscale_status()
    caps["tailscale"] = ts is not None
    caps["tailscale_ip"] = _tailscale_ip() or ""
    # 内网段
    try:
        r = subprocess.run(["ip", "-4", "addr"], capture_output=True, timeout=5)
        if r.returncode == 0:
            import re as _re
            nets = _re.findall(r"inet (\d+\.\d+\.\d+\.\d+/\d+)", r.stdout.decode("utf-8", "replace"))
            caps["networks"] = [n for n in nets if not n.startswith("127.")]
    except Exception:
        caps["networks"] = []
    # CPU 核数
    caps["cpu_count"] = os.cpu_count() or 1
    # 内存
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    caps["mem_mb"] = int(line.split()[1]) // 1024
                    break
    except Exception:
        caps["mem_mb"] = 0
    # 已有 peers 数
    caps["peer_count"] = len(load_peers())
    # 工具列表
    caps["tools"] = [t["name"] for t in TOOLS]
    return caps


_NODE_CAPS = None


def get_caps():
    global _NODE_CAPS
    if _NODE_CAPS is None:
        _NODE_CAPS = _detect_capabilities()
    return _NODE_CAPS


def t_caps(a):
    """返回本节点的能力清单。"""
    return json.dumps(get_caps(), ensure_ascii=False), False


def t_mesh_caps(a):
    """查询 mesh 内所有节点的能力清单（本机 + 所有 peers）。"""
    result = {"self": get_caps(), "peers": {}}
    peers = load_peers().get("nodes", {})
    for pname, pinfo in peers.items():
        try:
            text, is_err = peer_call(pinfo["url"], pinfo.get("token", ""),
                                     "caps", {}, timeout=15)
            if not is_err:
                result["peers"][pname] = json.loads(text)
            else:
                result["peers"][pname] = {"error": text}
        except Exception as e:
            result["peers"][pname] = {"error": str(e), "online": False}
    return json.dumps(result, ensure_ascii=False), False


# ---------------------------------------------------------------------------
# Agent 协作：任务委派
# ---------------------------------------------------------------------------
def t_delegate(a):
    """在 mesh 中广播 who_can <capability>，有能力匹配的节点应答，
    把任务委派给它执行。"""
    cap_query = a.get("capability", "")
    tool = a.get("tool", "exec")
    arguments = a.get("arguments", {})
    timeout = int(a.get("timeout", 120))
    my_name = CFG.get("name", "node")

    # 先查本地能力
    local_caps = get_caps()
    if local_caps.get(cap_query):
        # 本地就能干，直接执行
        fn = TOOL_FUNCS.get(tool)
        if fn:
            return fn(arguments)
        return "本地有 %s 但工具 %s 不存在" % (cap_query, tool), True

    # 查 peers 的能力，找匹配的
    peers = load_peers()
    candidates = []
    for pname, pinfo in peers.items():
        try:
            text, is_err = peer_call(pinfo["url"], pinfo.get("token", ""),
                                     "caps", {}, timeout=15)
            if not is_err:
                pcaps = json.loads(text)
                if pcaps.get(cap_query):
                    candidates.append((pname, pinfo, pcaps))
        except Exception:
            pass

    if not candidates:
        return "mesh 中没有节点具备 %s 能力" % cap_query, True

    # 委派给第一个匹配的节点
    pname, pinfo, pcaps = candidates[0]
    audit_log("delegate", my_name, pname, tool, "delegated")
    try:
        text, is_err = peer_call(pinfo["url"], pinfo.get("token", ""),
                                 tool, arguments, timeout=timeout)
        audit_log("delegate", my_name, pname, tool, "ok" if not is_err else "error")
        return "【委派给 %s】\n%s" % (pname, text), is_err
    except Exception as e:
        audit_log("delegate", my_name, pname, tool, "failed", str(e))
        return "委派给 %s 失败: %s" % (pname, e), True


# ---------------------------------------------------------------------------
# Agent 协作：多节点工作群组
# ---------------------------------------------------------------------------
GROUPS_PATH = os.path.join(HERE, "groups.json")
_groups_lock = threading.Lock()


def _load_groups():
    try:
        with open(GROUPS_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_groups(d):
    tmp = GROUPS_PATH + ".tmp"
    with _groups_lock:
        with open(tmp, "w") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, GROUPS_PATH)


def t_group_form(a):
    """创建一个多节点工作群组。"""
    gname = a.get("name", "")
    members = a.get("members", [])
    purpose = a.get("purpose", "")
    if not gname:
        return "name 不能为空", True
    my_name = CFG.get("name", "node")
    if my_name not in members:
        members.append(my_name)
    groups = _load_groups()
    groups[gname] = {"members": members, "purpose": purpose,
                     "created": time.strftime("%Y-%m-%d %H:%M:%S"), "leader": my_name}
    _save_groups(groups)
    # 通知其他成员
    peers = load_peers()
    for m in members:
        if m == my_name:
            continue
        if m in peers:
            try:
                peer_call(peers[m]["url"], peers[m].get("token", ""),
                          "msg_send", {"from": my_name, "to": m, "topic": "group-invite",
                                       "text": json.dumps({"group": gname, "purpose": purpose})},
                          timeout=10)
            except Exception:
                pass
    return "群组 %s 已创建，成员: %s" % (gname, ", ".join(members)), False


def t_group_list(a):
    """列出所有工作群组。"""
    groups = _load_groups()
    if not groups:
        return "（没有群组）", False
    lines = []
    for gname, info in groups.items():
        lines.append("%s [%s]: %s (成员: %s)" % (gname, info.get("leader", "?"),
                     info.get("purpose", ""), ", ".join(info.get("members", []))))
    return "\n".join(lines), False


def t_group_disband(a):
    """解散一个工作群组。"""
    gname = a.get("name", "")
    groups = _load_groups()
    if gname not in groups:
        return "群组 %s 不存在" % gname, True
    del groups[gname]
    _save_groups(groups)
    return "群组 %s 已解散" % gname, False


# ---------------------------------------------------------------------------
# Mesh 拓扑
# ---------------------------------------------------------------------------
def t_mesh(a):
    """返回 mesh 拓扑信息：本节点 + 所有 peers 的在线状态和能力摘要。"""
    my_name = CFG.get("name", "node")
    peers = load_peers().get("nodes", {})
    topology = {"self": {"name": my_name, "caps": get_caps(), "online": True}}
    topology["peers"] = {}
    for pname, pinfo in peers.items():
        entry = {"url": pinfo.get("url", ""), "tailnet": pinfo.get("tailnet", False)}
        # 探活
        try:
            text, is_err = peer_call(pinfo["url"], pinfo.get("token", ""),
                                     "peer_info", {}, timeout=8)
            entry["online"] = not is_err
            if not is_err:
                try:
                    entry["info"] = json.loads(text)
                except ValueError:
                    entry["info"] = text
        except Exception:
            entry["online"] = False
        topology["peers"][pname] = entry
    return json.dumps(topology, ensure_ascii=False), False


# ---------------------------------------------------------------------------
# v4.2: 连接模式 + 控制模式工具
# ---------------------------------------------------------------------------

def t_node_mode(a):
    """v4.2: 查询或切换节点的连接模式和控制模式。
    - connection_mode: permanent(长期) / temporary(临时)
    - control_mode: direct(远程直接控制) / assisted(本机agent辅助)
    - 临时模式显示 TTL 倒计时
    """
    action = a.get("action", "query")
    my_name = CFG.get("name", "node")

    if action == "query":
        info = {
            "node": my_name,
            "connection_mode": CFG.get("connection_mode", "permanent"),
            "control_mode": CFG.get("control_mode", "direct"),
            "ttl": CFG.get("ttl", 0),
            "version": AGENT_VERSION,
        }
        if _ttl_deadline:
            remaining = max(0, int(_ttl_deadline - time.time()))
            info["ttl_remaining"] = remaining
        return json.dumps(info, ensure_ascii=False), False

    if action == "set_control":
        new_mode = a.get("control_mode", "")
        if new_mode not in ("direct", "assisted"):
            return "control_mode 必须是 direct 或 assisted", True
        CFG["control_mode"] = new_mode
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(CFG, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return "控制模式已切换为: %s" % new_mode, False

    if action == "set_connection":
        new_mode = a.get("connection_mode", "")
        if new_mode not in ("permanent", "temporary"):
            return "connection_mode 必须是 permanent 或 temporary", True
        CFG["connection_mode"] = new_mode
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(CFG, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return "连接模式已切换为: %s" % new_mode, False

    if action == "shutdown":
        """临时节点主动退出：发 goodbye，然后关闭。"""
        _send_goodbye()
        return "节点 %s 正在退出..." % my_name, False

    return "未知 action: %s (可用: query/set_control/set_connection/shutdown)" % action, True


def t_request_assist(a):
    """v4.2: assisted 模式下，远程 agent 向本机 agent 发辅助请求。
    请求存入 assisted 队列，本机 agent（如 Claude/Cursor）可读取并处理。
    本机 agent 有本地知识，能审查危险操作、加上下文、决定是否执行。
    """
    request_text = a.get("request", "")
    tool = a.get("tool", "")
    args = a.get("args", {})
    priority = a.get("priority", "normal")

    if not request_text and not tool:
        return "需要提供 request(自然语言描述) 或 tool(要执行的工具名)", True

    req = {
        "id": uuid.uuid4().hex[:12],
        "from": a.get("from", "remote-agent"),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "status": "pending",
        "request": request_text,
        "tool": tool,
        "args": args,
        "priority": priority,
    }

    # 存入辅助请求队列
    queue_path = CFG.get("assisted_queue", "") or os.path.join(HERE, "assisted_queue.jsonl")
    with io.open(queue_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(req, ensure_ascii=False) + "\n")

    # 同时发一条消息到邮箱，让本机 agent 能 msg_recv 收到通知
    if _mail_engine:
        _mail_engine.inbox_append({
            "from": req["from"],
            "to": _mail_engine.node_name,
            "text": "[辅助请求] %s" % (request_text or ("执行 %s" % tool)),
            "topic": "assist-request",
            "request_id": req["id"],
            "ts": req["ts"],
        })

    return "辅助请求已提交 (id=%s)。本机 agent 将审查并处理。\n用 node_mode action=query 查看状态。" % req["id"], False


def t_assist_queue(a):
    """v4.2: 本机 agent 查看/处理辅助请求队列。
    - action=list: 列出待处理请求
    - action=approve: 批准并执行某个请求
    - action=deny: 拒绝某个请求
    - action=result: 查看已处理请求的结果
    """
    action = a.get("action", "list")
    queue_path = CFG.get("assisted_queue", "") or os.path.join(HERE, "assisted_queue.jsonl")

    # 加载队列
    queue = []
    if os.path.exists(queue_path):
        with io.open(queue_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        queue.append(json.loads(line))
                    except ValueError:
                        pass

    if action == "list":
        pending = [q for q in queue if q.get("status") == "pending"]
        if not pending:
            return "没有待处理的辅助请求", False
        lines = []
        for q in pending:
            lines.append("[%s] %s from=%s priority=%s\n  %s" % (
                q["id"], q["ts"], q.get("from", ""), q.get("priority", ""),
                q.get("request", "") or ("执行 %s(%s)" % (q.get("tool", ""), json.dumps(q.get("args", {}))))))
        return "\n".join(lines), False

    if action == "approve":
        req_id = a.get("id", "")
        reason = a.get("reason", "")
        for q in queue:
            if q["id"] == req_id and q.get("status") == "pending":
                q["status"] = "approved"
                q["approved_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
                q["approved_reason"] = reason
                # 执行请求的工具
                if q.get("tool"):
                    result = call_tool(q["tool"], q.get("args", {}), _bypass_assisted=True)
                    q["result"] = result.get("content", [{}])[0].get("text", "")
                    q["result_error"] = result.get("isError", False)
                else:
                    q["result"] = "已批准(无工具执行)"
                _save_assist_queue(queue_path, queue)
                return "请求 %s 已批准并执行。\n结果: %s" % (req_id, q.get("result", "")), False
        return "未找到待处理请求 %s" % req_id, True

    if action == "deny":
        req_id = a.get("id", "")
        reason = a.get("reason", "")
        for q in queue:
            if q["id"] == req_id and q.get("status") == "pending":
                q["status"] = "denied"
                q["denied_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
                q["denied_reason"] = reason
                _save_assist_queue(queue_path, queue)
                return "请求 %s 已拒绝: %s" % (req_id, reason), False
        return "未找到待处理请求 %s" % req_id, True

    if action == "result":
        req_id = a.get("id", "")
        for q in queue:
            if q["id"] == req_id:
                return json.dumps(q, ensure_ascii=False, indent=2), False
        return "未找到请求 %s" % req_id, True

    return "未知 action: %s" % action, True


def _save_assist_queue(path, queue):
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        for q in queue:
            f.write(json.dumps(q, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


# 全局 TTL 倒计时
_ttl_deadline = None

def _send_goodbye():
    """v4.2: 临时节点退出时发 goodbye 通知。"""
    try:
        peers = load_peers().get("nodes", {})
        for name, info in peers.items():
            url = info.get("url", "").rstrip("/")
            for suffix in ["/mcp", "/sse", "/rpc"]:
                if url.endswith(suffix):
                    url = url[:-len(suffix)]
                    break
            try:
                payload = json.dumps({
                    "proto": "fleet", "type": "goodbye",
                    "name": CFG.get("name", "node"), "ts": time.time(),
                }).encode("utf-8")
                req = urllib.request.Request(url + "/fleet/discover", data=payload, method="POST")
                req.add_header("Content-Type", "application/json")
                # v5.0.5: 走 _peer_opener（内网禁代理），与投递/gossip 同规则
                with _peer_opener(url).open(req, timeout=5):
                    pass
            except Exception:
                pass
    except Exception:
        pass


# ---------------------------------------------------------------------------
# v4.0 工具注册
# ---------------------------------------------------------------------------
COLLAB_TOOLS = [
    ("caps", "返回本节点的能力清单（Docker/GPU/Tailscale/网络/工具列表等）。",
     {"type": "object", "properties": {}}),
    ("mesh_caps", "查询 mesh 内所有节点的能力清单（本机 + 所有 peers），用于发现谁有某能力。",
     {"type": "object", "properties": {}}),
    ("delegate", "在 mesh 中委派任务：指定需要的能力（如 docker/gpu），自动找到匹配的节点执行。",
     {"type": "object", "properties": {
         "capability": {"type": "string", "description": "需要的能力，如 docker / gpu / tailscale"},
         "tool": {"type": "string", "description": "在对端调用的工具名，如 exec / docker_ps"},
         "arguments": {"type": "object", "description": "传给工具的参数"},
         "timeout": {"type": "number", "description": "超时秒数，默认 120"}},
      "required": ["capability", "tool"]}),
    ("group_form", "创建多节点工作群组，成员收到邀请消息。",
     {"type": "object", "properties": {
         "name": {"type": "string"}, "members": {"type": "array", "items": {"type": "string"}},
         "purpose": {"type": "string"}},
      "required": ["name"]}),
    ("group_list", "列出所有工作群组。",
     {"type": "object", "properties": {}}),
    ("group_disband", "解散一个工作群组。",
     {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}),
    ("mesh", "返回 mesh 拓扑：本节点 + 所有 peers 的在线状态和能力摘要。",
     {"type": "object", "properties": {}}),
]

COLLAB_FUNCS = {
    "caps": t_caps, "mesh_caps": t_mesh_caps, "delegate": t_delegate,
    "group_form": t_group_form, "group_list": t_group_list,
    "group_disband": t_group_disband, "mesh": t_mesh,
}

# ---------------------------------------------------------------------------
# 工具清单（base 名，暴露时按 tool_prefix 加前缀）
# ---------------------------------------------------------------------------
BASE_TOOLS = [
    ("exec", "在设备本机执行 shell 命令（支持多行脚本/管道/重定向）。sudo=true 可提权。",
     {"type": "object", "properties": {
         "command": {"type": "string", "description": "要执行的命令"},
         "sudo": {"type": "boolean", "description": "是否用 sudo 执行"},
         "timeoutMs": {"type": "number", "description": "超时毫秒"},
         "workDir": {"type": "string"}}, "required": ["command"]}),
    ("read", "读取设备上的文件，可按行号范围读取。",
     {"type": "object", "properties": {
         "filePath": {"type": "string"}, "startLine": {"type": "number"}, "endLine": {"type": "number"}},
         "required": ["filePath"]}),
    ("write", "写入设备文件（overwrite 覆盖 / append 追加）。",
     {"type": "object", "properties": {
         "filePath": {"type": "string"}, "content": {"type": "string"},
         "mode": {"type": "string", "enum": ["overwrite", "append"]},
         "sudo": {"type": "boolean"}}, "required": ["filePath", "content"]}),
    ("edit", "替换文件中指定的文本块（oldText -> newText），无需整文件重写。dryRun=true 只预览不实际修改。",
     {"type": "object", "properties": {
         "filePath": {"type": "string"}, "oldText": {"type": "string"},
         "newText": {"type": "string"}, "sudo": {"type": "boolean"},
         "dryRun": {"type": "boolean", "description": "预览修改效果但不实际写入"}},
         "required": ["filePath", "oldText", "newText"]}),
    ("list_dir", "列出目录内容（filePath 指定目录，兼容旧参数 path）。",
     {"type": "object", "properties": {"filePath": {"type": "string"}, "path": {"type": "string", "description": "deprecated, use filePath"}}, "required": ["filePath"]}),
    ("docker_ps", "列出 Docker 容器（all=true 含已停止）。",
     {"type": "object", "properties": {"all": {"type": "boolean"}}}),
    ("docker_logs", "查看指定容器日志尾部。",
     {"type": "object", "properties": {"name": {"type": "string"}, "lines": {"type": "number"}},
      "required": ["name"]}),
    ("docker_restart", "重启指定 Docker 容器。",
     {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}),
    ("systemctl", "管理 systemd 服务（status/start/stop/restart/is-active/is-enabled/enable/disable）。",
     {"type": "object", "properties": {
         "action": {"type": "string",
                    "enum": ["status", "start", "stop", "restart", "is-active", "is-enabled", "enable", "disable"]},
         "unit": {"type": "string"}}, "required": ["action", "unit"]}),
    ("service_logs", "查看 systemd 服务日志（journalctl -u）。",
     {"type": "object", "properties": {"unit": {"type": "string"}, "lines": {"type": "number"}},
      "required": ["unit"]}),
    ("sysinfo", "设备系统概览：主机/负载/内存/磁盘/CPU TOP5。",
     {"type": "object", "properties": {}}),
    ("http_get", "在设备本机发起 HTTP GET（用于测本机服务，如 http://127.0.0.1:8000/v1/models）。",
     {"type": "object", "properties": {"url": {"type": "string"}, "timeout": {"type": "number"}},
      "required": ["url"]}),
    ("exec_async", "后台启动一个 shell 命令，立即返回 job_id（长任务不阻塞）。",
     {"type": "object", "properties": {
         "command": {"type": "string", "description": "要执行的命令"},
         "sudo": {"type": "boolean", "description": "是否用 sudo 执行"},
         "workDir": {"type": "string"}}, "required": ["command"]}),
    ("exec_poll", "取后台任务的增量输出（offset=上次返回的字节数）。",
     {"type": "object", "properties": {
         "job_id": {"type": "string"},
         "offset": {"type": "number", "description": "从第几个字节开始取，默认 0"}},
      "required": ["job_id"]}),
    ("exec_result", "等待后台任务完成（最多 timeoutMs），返回全量输出。",
     {"type": "object", "properties": {
         "job_id": {"type": "string"},
         "timeoutMs": {"type": "number", "description": "最长等待毫秒，默认 120000"}},
      "required": ["job_id"]}),
    ("exec_kill", "终止一个后台任务。",
     {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]}),
    ("exec_jobs", "列出当前所有后台任务（job_id / 状态 / 输出大小）。",
     {"type": "object", "properties": {}}),
    # ---- 交互式 shell（v5.3）：替代 ssh 的核心 ----
    ("shell_open", "打开一个真正的 PTY 交互式 shell（可跑 vim/top/less）。返回 session_id。",
     {"type": "object", "properties": {
         "shell": {"type": "string", "description": "shell 路径，默认 $SHELL 或 /bin/bash"},
         "cols": {"type": "number", "description": "列数，默认 80"},
         "rows": {"type": "number", "description": "行数，默认 24"},
         "term": {"type": "string", "description": "TERM 环境变量，默认 xterm-256color"},
         "workDir": {"type": "string", "description": "起始目录"},
         "record": {"type": "boolean", "description": "是否录制（asciinema cast），默认跟随配置"},
         "label": {"type": "string", "description": "会话标签，便于 sessions 里辨认"},
         "owner": {"type": "string", "description": "谁开的（agent 名 / 主机名）"}}}),
    ("shell_write", "把键盘输入写进交互式会话（data_b64 为 base64 编码的原始字节）。",
     {"type": "object", "properties": {
         "session_id": {"type": "string"},
         "data_b64": {"type": "string", "description": "base64 编码的输入字节"}},
      "required": ["session_id", "data_b64"]}),
    ("shell_read", "从 offset 起取会话新增输出；wait 秒内无数据也返回（长轮询）。",
     {"type": "object", "properties": {
         "session_id": {"type": "string"},
         "offset": {"type": "number", "description": "上次返回的 offset，首次传 0"},
         "wait": {"type": "number", "description": "最长等待秒数，默认 0（上限 5）"}},
      "required": ["session_id"]}),
    ("shell_resize", "调整交互式会话的终端窗口大小。",
     {"type": "object", "properties": {
         "session_id": {"type": "string"},
         "cols": {"type": "number"}, "rows": {"type": "number"}},
      "required": ["session_id"]}),
    ("shell_close", "关闭交互式会话（幂等，会话不存在也返回成功）。",
     {"type": "object", "properties": {"session_id": {"type": "string"}},
      "required": ["session_id"]}),
    ("shell_list", "列出本机所有交互式会话。",
     {"type": "object", "properties": {}}),
    # ---- 连接管理（v5.2.6）：一张表 + 统一断开 + 录像回放 ----
    ("sessions", "列出本机所有连接：shell 会话 / 隧道（连接与监听）/ 后台任务，含时长、空闲、字节数、是否在录。",
     {"type": "object", "properties": {}}),
    ("session_kill", "按 id 断开任意连接（shell / 隧道 / 后台任务）。id 前缀已能区分类型。",
     {"type": "object", "properties": {
         "id": {"type": "string", "description": "会话 id，如 sh-1a2b3c4d / tn-... / job id"},
         "kind": {"type": "string", "enum": ["shell", "tunnel", "job"],
                  "description": "可省，按 id 前缀推断"}},
      "required": ["id"]}),
    ("recording_list", "列出本机录制文件（asciinema v2 cast），按时间倒序。",
     {"type": "object", "properties": {}}),
    ("recording_fetch", "分块取一个录制文件（base64），offset 是字节偏移。",
     {"type": "object", "properties": {
         "id": {"type": "string", "description": "录制 id（= 会话 id）"},
         "offset": {"type": "number", "description": "字节偏移，首次传 0"},
         "limit": {"type": "number", "description": "单次最多字节，默认 512KB"}},
      "required": ["id"]}),
    # ---- 端口转发（v5.4）：替代 ssh -L / -R ----
    ("tunnel_open", "从副端本机连出去，建立一条 TCP 隧道（主端 -L 的远端半截）。",
     {"type": "object", "properties": {
         "host": {"type": "string", "description": "目标主机（从副端视角），默认 127.0.0.1"},
         "port": {"type": "number", "description": "目标端口"},
         "timeoutMs": {"type": "number", "description": "连接超时毫秒，默认 10000"}},
      "required": ["port"]}),
    ("tunnel_listen", "在副端本机监听端口，新连接自动成为可读写的隧道（主端 -R 用）。",
     {"type": "object", "properties": {
         "host": {"type": "string", "description": "绑定地址，默认 127.0.0.1"},
         "port": {"type": "number", "description": "端口，0 表示随机"}}}),
    ("tunnel_accept", "取 listener 上刚到的连接（长轮询），返回 tunnel_id 列表。",
     {"type": "object", "properties": {
         "tunnel_id": {"type": "string"},
         "wait": {"type": "number", "description": "最长等待秒数，默认 0（上限 5）"}},
      "required": ["tunnel_id"]}),
    ("tunnel_read", "从 offset 起取隧道新增字节（base64）；wait 秒内无数据也返回。",
     {"type": "object", "properties": {
         "tunnel_id": {"type": "string"},
         "offset": {"type": "number", "description": "上次返回的 offset，首次传 0"},
         "wait": {"type": "number", "description": "最长等待秒数，默认 0（上限 5）"}},
      "required": ["tunnel_id"]}),
    ("tunnel_write", "往隧道对端写字节（data_b64 为 base64）。",
     {"type": "object", "properties": {
         "tunnel_id": {"type": "string"},
         "data_b64": {"type": "string", "description": "base64 编码的字节"}},
      "required": ["tunnel_id", "data_b64"]}),
    ("tunnel_close", "关闭隧道（幂等，不存在也返回成功）。",
     {"type": "object", "properties": {"tunnel_id": {"type": "string"}},
      "required": ["tunnel_id"]}),
    ("tunnel_list", "列出本机所有隧道（连接与监听）。",
     {"type": "object", "properties": {}}),
    ("search", "P2: 在指定目录下搜索文件内容(grep)或文件名(find)，结构化输出。",
     {"type": "object", "properties": {
         "filePath": {"type": "string", "description": "搜索目录"},
         "pattern": {"type": "string", "description": "搜索关键词"},
         "type": {"type": "string", "enum": ["content", "filename"], "description": "content=搜内容, filename=搜文件名"},
         "maxResults": {"type": "number", "description": "最大返回条数，默认50"}},
      "required": ["filePath", "pattern"]}),
    ("upload", "P2: 上传 base64 编码的文件内容到指定路径（用于二进制文件传输）。",
     {"type": "object", "properties": {
         "filePath": {"type": "string"}, "content": {"type": "string", "description": "base64 编码的内容"},
         "sudo": {"type": "boolean"}}, "required": ["filePath", "content"]}),
    ("download", "P2: 读取文件并返回 base64 编码内容（用于二进制文件传输）。",
     {"type": "object", "properties": {
         "filePath": {"type": "string"}}, "required": ["filePath"]}),
    ("ps", "P2: 列出进程（按 CPU 排序），all=true 列出全部。",
     {"type": "object", "properties": {"all": {"type": "boolean"}}}),
    ("kill", "P2: 终止指定进程。signal 默认 TERM，可选 KILL/HUP/INT 等。",
     {"type": "object", "properties": {
         "pid": {"type": "number"}, "signal": {"type": "string"}, "sudo": {"type": "boolean"}},
      "required": ["pid"]}),
    ("net_check", "P2: 网络诊断。action=port(端口探测) dns(DNS解析) listen(列出本机监听端口)。",
     {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["port", "dns", "listen"]},
         "host": {"type": "string", "description": "目标主机/域名"},
         "port": {"type": "number", "description": "目标端口(action=port时)"},
         "timeout": {"type": "number", "description": "超时秒数(action=port时)"}},
      "required": ["action"]}),
    ("msg_send", "节点间消息：给另一个 AI/节点发消息（存进本节点邮箱）。from=你的名字, to=对方名字或 *(广播), topic=可选主题。",
     {"type": "object", "properties": {
         "from": {"type": "string"}, "to": {"type": "string"}, "text": {"type": "string"},
         "topic": {"type": "string", "description": "可选主题/频道，如 fleet-join, task-request"}},
      "required": ["from", "to", "text"]}),
    ("msg_recv", "节点间消息：收发给我的新消息；wait=秒（最多300）没有新消息时阻塞等待。topic=只收该主题。",
     {"type": "object", "properties": {
         "me": {"type": "string"}, "wait": {"type": "number"},
         "after_id": {"type": "number", "description": "只取 id 大于它的消息（不改已读位置）"},
         "peek": {"type": "boolean", "description": "只看不标记已读"},
         "topic": {"type": "string", "description": "只收该主题的消息"}},
      "required": ["me"]}),
    ("msg_history", "节点间消息：查看邮箱最近 N 条（可按主题过滤）。",
     {"type": "object", "properties": {"lines": {"type": "number"}, "topic": {"type": "string"}}}),
    ("node_mode", "v4.2: 查询/切换节点模式。action=query(查状态) set_control(切换控制模式) set_connection(切换连接模式) shutdown(临时节点退出)。",
     {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["query", "set_control", "set_connection", "shutdown"]},
         "control_mode": {"type": "string", "enum": ["direct", "assisted"]},
         "connection_mode": {"type": "string", "enum": ["permanent", "temporary"]}},
      "description": "action=query 不需要其他参数"}),
    ("request_assist", "v4.2: assisted 模式下向本机 agent 发辅助请求（本机 agent 审查后执行）。",
     {"type": "object", "properties": {
         "request": {"type": "string", "description": "自然语言描述想做什么"},
         "tool": {"type": "string", "description": "想执行的工具名(可选)"},
         "args": {"type": "object", "description": "工具参数(可选)"},
         "from": {"type": "string", "description": "你的名字"},
         "priority": {"type": "string", "enum": ["low", "normal", "high"]}},
      "description": "request 和 tool 至少给一个"}),
    ("assist_queue", "v4.2: 本机 agent 查看/处理辅助请求队列。action=list/approve/deny/result。",
     {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["list", "approve", "deny", "result"]},
         "id": {"type": "string", "description": "请求ID(approve/deny/result时需要)"},
         "reason": {"type": "string", "description": "批准/拒绝理由"}},
      "description": "action=list 不需要 id"}),
]

BASE_FUNCS = {
    "exec": t_exec, "read": t_read, "write": t_write, "edit": t_edit,
    "list_dir": t_list_dir, "docker_ps": t_docker_ps, "docker_logs": t_docker_logs,
    "docker_restart": t_docker_restart, "systemctl": t_systemctl,
    "service_logs": t_service_logs, "sysinfo": t_sysinfo, "http_get": t_http_get,
    "exec_async": t_exec_async, "exec_poll": t_exec_poll,
    "exec_result": t_exec_result, "exec_kill": t_exec_kill,
    "exec_jobs": t_exec_jobs,
    "shell_open": t_shell_open, "shell_write": t_shell_write,
    "shell_read": t_shell_read, "shell_resize": t_shell_resize,
    "shell_close": t_shell_close, "shell_list": t_shell_list,
    "sessions": t_sessions, "session_kill": t_session_kill,
    "recording_list": t_recording_list, "recording_fetch": t_recording_fetch,
    "tunnel_open": t_tunnel_open, "tunnel_listen": t_tunnel_listen,
    "tunnel_accept": t_tunnel_accept, "tunnel_read": t_tunnel_read,
    "tunnel_write": t_tunnel_write, "tunnel_close": t_tunnel_close,
    "tunnel_list": t_tunnel_list,
    "search": t_search, "upload": t_upload, "download": t_download,
    "ps": t_ps, "kill": t_kill, "net_check": t_net_check,
    "msg_send": t_msg_send, "msg_recv": t_msg_recv, "msg_history": t_msg_history,
    "node_mode": t_node_mode, "request_assist": t_request_assist,
    "assist_queue": t_assist_queue,
}
if CFG.get("peer_tools", True):
    BASE_TOOLS += PEER_TOOLS
    BASE_FUNCS.update(PEER_FUNCS)
if CFG.get("collab_tools", True):
    BASE_TOOLS += COLLAB_TOOLS
    BASE_FUNCS.update(COLLAB_FUNCS)

# 对外暴露的工具（含前缀）
TOOLS = []
for _base, _desc, _schema in BASE_TOOLS:
    TOOLS.append({"name": PREFIX + _base, "description": _desc, "inputSchema": _schema})

# v5.0.7: read-only 模式禁用的工具（变更/对外副作用类）。只读节点纯观察：
# 本机命令执行/文件写入/服务与容器变更/消息发送/后台任务与外联控制全部拒绝；
# 查询类（read/list_dir/sysinfo/docker_ps/docker_logs/service_logs/http_get/
# exec_poll/exec_result/exec_jobs/search/download/ps/net_check/msg_recv/
# msg_history/node_mode/peers/peer_info/caps/mesh_caps/mesh/group_list）放行。
READ_ONLY_BLOCKED = {
    "exec", "write", "edit", "upload", "docker_restart", "systemctl",
    "exec_async", "exec_kill", "kill", "msg_send", "request_assist",
    "assist_queue",
    # 对端/协作控制类：不主动指使其他节点执行动作
    "peer_call", "peer_add", "peer_remove", "delegate", "group_form", "group_disband",
    # v5.2 运维/自对话中会改变外部状态的
    "fleet_token_rotate", "fleet_handoff",
    "fleet_repair", "fleet_repair_loop",
}

# 查找表：带前缀名、裸名、以及旧版 nas_ 前缀名都接受（向后兼容）
TOOL_FUNCS = {}
for _base, _fn in BASE_FUNCS.items():
    TOOL_FUNCS[PREFIX + _base] = _fn
    TOOL_FUNCS[_base] = _fn
    TOOL_FUNCS["nas_" + _base] = _fn


# ---------------------------------------------------------------------------
# v5.2 运维 / 自对话工具
# ---------------------------------------------------------------------------
_AGENT_CLIENT = None
_AGENT_CTX = None


def _agent_ctx():
    """延迟构造 Agent 工具上下文（依赖 call_tool 已在运行时可用）。"""
    global _AGENT_CLIENT, _AGENT_CTX
    if _AGENT_CTX is not None:
        return _AGENT_CTX
    client = None
    if _HAS_AGENT:
        try:
            client = _agent_layer.FleetClient(call_tool, name=SERVER_NAME,
                                              policy=EXEC_POLICY)
        except Exception:
            client = None
    _AGENT_CLIENT = client
    _AGENT_CTX = {"store": TASK_STORE, "client": client, "policy": EXEC_POLICY,
                  "agent": SERVER_NAME, "cfg": CFG, "identity": IDENTITY,
                  "call_tool": call_tool}
    return _AGENT_CTX


def _json_text(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2)


def t_fleet_identity(a):
    """返回本节点 v5.2 身份与信任状态。"""
    d = {"name": SERVER_NAME, "version": SERVER_VERSION,
         "node_id": IDENTITY.node_id if IDENTITY else "",
         "fingerprint": IDENTITY.fingerprint if IDENTITY else "",
         "public_key": IDENTITY.public_key_b64 if IDENTITY else "",
         "trust": "S2/S3" if IDENTITY else ("S1" if CFG.get("auth_token") else "S0"),
         "require_signature": bool(CFG.get("require_signature")),
         "compat_v5": bool(CFG.get("compat_v5", True)),
         "data_dir": DATA_DIR,
         "peers": len(load_peers().get("nodes", {}))}
    return _json_text(d), False


def t_fleet_metrics(a):
    """返回指标快照；format=prometheus 时返回 Prometheus 文本。"""
    if METRICS is None:
        return "fleet_core 未启用，指标不可用", True
    if (a or {}).get("format") == "prometheus":
        return METRICS.render_prometheus(), False
    return _json_text(METRICS.snapshot()), False


def t_fleet_audit_verify(a):
    """校验哈希链审计是否被篡改，返回最近记录。"""
    if AUDIT_CHAIN is None:
        return "fleet_core 未启用，审计链不可用", True
    ok, bad = AUDIT_CHAIN.verify()
    tail = []
    try:
        tail = AUDIT_CHAIN.tail(int((a or {}).get("tail", 10)))
    except Exception:
        pass
    return _json_text({"ok": ok, "bad_index": bad, "tail": tail}), not ok


def t_fleet_doctor(a):
    """12 项自检：环境、身份、端口、磁盘、审计、策略、对端、TLS 等。"""
    import shutil
    checks = []
    # 只有关键项失败才让自检整体失败；权限/鉴权/TLS/对端属于加固建议，
    # 仍逐项展示，避免「内网未配 TLS」被误判为不可用。
    CRITICAL = {"python", "identity", "policy", "audit", "disk", "port", "time"}

    def add(name, fn):
        try:
            ok, detail = fn()
        except Exception as e:
            ok, detail = False, "检查异常: %r" % (e,)
        checks.append({"name": name, "ok": bool(ok), "detail": detail,
                       "critical": name in CRITICAL})

    add("python", lambda: (sys.version_info >= (3, 6),
                           "%s.%s.%s" % sys.version_info[:3]))
    add("identity", lambda: (IDENTITY is not None,
                             IDENTITY.fingerprint if IDENTITY else "缺失（token 降级）"))
    add("config_perm", lambda: (
        not os.path.exists(CONFIG_PATH) or (os.stat(CONFIG_PATH).st_mode & 0o077) == 0,
        oct(os.stat(CONFIG_PATH).st_mode & 0o777) if os.path.exists(CONFIG_PATH) else "无配置"))
    add("auth", lambda: (bool(CFG.get("auth_token") or CFG.get("require_signature")),
                         "token=%s signature=%s" % (
                             "有" if CFG.get("auth_token") else "无",
                             "必须" if CFG.get("require_signature") else "可选")))
    add("policy", lambda: (EXEC_POLICY is not None, "enabled" if EXEC_POLICY else "disabled"))
    add("audit", lambda: (AUDIT_CHAIN is not None and AUDIT_CHAIN.verify()[0],
                          "chain-ok" if AUDIT_CHAIN and AUDIT_CHAIN.verify()[0] else "未启用/损坏"))
    add("disk", lambda: (
        shutil.disk_usage(DATA_DIR).free > 50 * 1024 * 1024,
        "%.1f GB free" % (shutil.disk_usage(DATA_DIR).free / 1024.0 / 1024.0 / 1024.0)))
    add("port", lambda: _doctor_port())
    add("peers", lambda: (True, "%d 个已配对节点" % len(load_peers().get("nodes", {}))))
    add("tls", lambda: (bool(CFG.get("tls_cert")),
                        "已配置" if CFG.get("tls_cert") else "未配置（局域网可接受）"))
    add("time", lambda: _doctor_time())
    add("read_only", lambda: (True, "只读" if CFG.get("read_only") else "可写"))
    ok = all(c["ok"] for c in checks if c["name"] in CRITICAL)
    # 「10/12 通过」会让人去追那 2 项——而它们多半是**故意的默认值**
    # （本机回环不配令牌、内网不配 TLS）。把「没过」拆成「真问题」与
    # 「加固建议」，用户才知道该不该动。
    passed = sum(1 for c in checks if c["ok"])
    advice = [c["name"] for c in checks if not c["ok"] and not c["critical"]]
    summary = "%d/%d 通过" % (passed, len(checks))
    if advice:
        summary += "（%d 项加固建议未启用：%s）" % (len(advice), "、".join(advice))
    return _json_text({"ok": ok, "checks": checks, "summary": summary}), not ok


def _doctor_port():
    """确认本机监听端口可连（不依赖外部网络）。"""
    port = int(CFG.get("port") or LISTEN_PORT or 3100)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.5)
    try:
        s.connect(("127.0.0.1", port))
        return True, "127.0.0.1:%d 可连" % port
    except Exception as e:
        return False, "127.0.0.1:%d 不可连: %s" % (port, e)
    finally:
        s.close()


def _doctor_time():
    """检查系统时间是否合理（防止签名时间窗全失败）。"""
    now = time.time()
    if now < 1600000000:
        return False, "系统时间异常（%s），签名校验会失败" % time.ctime(now)
    return True, time.strftime("%F %T")



# ---------------------------------------------------------------------------
# v5.2: 自检 / 自修复（连接上的 agent 可据此发现并修复常见故障）
# ---------------------------------------------------------------------------
_SELFCHECK_ACTIONS = {
    "restart_service": "重启本节点服务（ctl/systemd/launchd/Termux 统一入口）",
    "fix_permissions": "修正配置/数据/mailbox 权限（0600/0700）",
    "clear_stale_pid": "清理残留 pid 文件（进程已不存在时）",
    "rollback": "回滚到最近一次升级备份（高风险，需 allow_rollback）",
}


def _pid_alive_local(pid):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _listener_pid(port):
    """返回监听该端口的 PID（仅当命令行含 mcp_agent.py，避免误杀其它服务）。"""
    import subprocess as _sp
    pid = ""
    try:
        p = _sp.run(["lsof", "-nP", "-iTCP:%d" % int(port), "-sTCP:LISTEN", "-t"],
                    stdout=_sp.PIPE, stderr=_sp.DEVNULL, timeout=10)
        pid = (p.stdout.decode().strip().splitlines() or [""])[0]
    except Exception:
        pid = ""
    if not pid:
        try:
            p = _sp.run(["ss", "-ltnp"], stdout=_sp.PIPE,
                        stderr=_sp.DEVNULL, timeout=10)
            for line in p.stdout.decode("utf-8", "replace").splitlines():
                if (":%d " % int(port)) in line and "pid=" in line:
                    pid = line.split("pid=")[1].split(",")[0]
                    break
        except Exception:
            pid = ""
    if not pid.isdigit():
        return 0
    # 校验进程确实是我们自己的节点，避免误杀端口上的其它程序
    try:
        if os.path.exists("/proc/%s/cmdline" % pid):
            cmd = open("/proc/%s/cmdline" % pid, "rb").read().decode("utf-8", "replace")
        else:
            p = _sp.run(["ps", "-p", pid, "-o", "command="], stdout=_sp.PIPE,
                        stderr=_sp.DEVNULL, timeout=10)
            cmd = p.stdout.decode("utf-8", "replace")
        return int(pid) if "mcp_agent.py" in cmd else 0
    except Exception:
        return 0


def _selfcheck_findings():
    """返回结构化发现列表（只读，不修改任何状态）。"""
    import shutil
    findings = []

    def add(code, severity, title, detail="", action=None, repairable=False):
        findings.append({"code": code, "severity": severity, "title": title,
                         "detail": str(detail)[:300], "action": action,
                         "repairable": bool(repairable and action)})

    # 配置 / 身份
    if not os.path.exists(CONFIG_PATH):
        add("config_missing", "critical", "配置文件不存在", CONFIG_PATH,
            "restart_service", False)
    else:
        if os.stat(CONFIG_PATH).st_mode & 0o077:
            add("config_perm", "high", "配置权限过宽",
                oct(os.stat(CONFIG_PATH).st_mode & 0o777),
                "fix_permissions", True)
    if IDENTITY is None:
        add("identity_missing", "high", "节点身份缺失（token 降级）",
            "fleet_core 未启用或 identity.json 损坏", None, False)
    if not (CFG.get("auth_token") or CFG.get("require_signature")):
        # 只监听回环时无鉴权不是风险（能连上的本来就是本机用户），
        # 报 medium 只会让刚装好的人去找一个不存在的配置项。
        if _bound_loopback():
            add("auth_disabled", "info", "未启用鉴权（当前仅监听回环，可接受）",
                "要接受别的设备连接时必须配 auth_token", None, False)
        else:
            add("auth_disabled", "medium", "未启用鉴权",
                "token 与签名都未开启；对外监听时风险高", None, False)
    # 审计链
    try:
        if AUDIT_CHAIN is not None and not AUDIT_CHAIN.verify()[0]:
            add("audit_broken", "high", "审计哈希链校验失败",
                "日志可能被篡改/损坏，请保留现场", None, False)
    except Exception as e:
        add("audit_error", "high", "审计链无法校验", repr(e), None, False)
    # 磁盘
    try:
        free = shutil.disk_usage(DATA_DIR).free
        if free < 100 * 1024 * 1024:
            add("disk_low", "critical", "数据目录磁盘不足",
                "%.1f MB free" % (free / 1048576.0), None, False)
    except Exception as e:
        add("disk_error", "high", "磁盘检查失败", repr(e), None, False)
    # 端口
    ok_port, port_detail = _doctor_port()
    if not ok_port:
        add("port_unreachable", "critical", "本机监听端口不可连",
            port_detail, "restart_service", True)
    # 权限目录
    for label, path, mode in (("data_dir", DATA_DIR, 0o700),
                              ("mailbox", os.path.join(HERE, "mailbox"), 0o700)):
        if not os.path.exists(path):
            continue
        try:
            st = os.stat(path)
        except Exception:
            continue
        bits = oct(st.st_mode & 0o777)
        if st.st_mode & 0o002:
            # 别的用户能**写** = 能替换 identity.json / 审计链，这是真风险
            add("dir_perm", "high", "%s 对其他用户可写" % label, bits,
                "fix_permissions", True)
        elif (st.st_mode & 0o077) and \
                os.path.abspath(path) != os.path.abspath(HERE):
            # 只是「可读/可进」：独立数据目录该收紧到 700。
            # **代码目录（HERE）本身就是 0755，这不是数据目录配错**——
            # 敏感文件自己是 0600。原来一刀切报警，用户照做去 chmod 代码
            # 目录，问题依旧，还把仓库权限搞乱。
            add("dir_perm", "medium", "%s 权限过宽" % label, bits,
                "fix_permissions", True)
        if not os.access(path, os.W_OK):
            add("dir_unwritable", "high", "%s 不可写" % label, path,
                "fix_permissions", True)
    # 数据目录和代码目录重合：身份/审计/邮箱全写进代码目录，升级或重装
    # 时容易被一起清掉。正规安装（install.sh）会写独立的 data_dir，
    # 所以这条只出现在「直接跑脚本」的场景。
    if os.path.abspath(DATA_DIR) == os.path.abspath(HERE):
        add("data_dir_shared", "info", "数据目录与代码目录重合",
            "未配置 data_dir，身份/审计/邮箱都写在 %s；升级或重装时容易"
            "一起删掉。建议在 mcp_agent_config.json 里设 data_dir 到独立目录"
            "（安装器默认就是 <install>/data）" % DATA_DIR, None, False)
    # 残留 pid
    pid_path = os.path.join(DATA_DIR, "fleet.pid")
    try:
        if os.path.exists(pid_path):
            pid = open(pid_path, encoding="ascii").read().strip()
            if pid and not _pid_alive_local(pid):
                listener = _listener_pid(int(CFG.get("port") or LISTEN_PORT or 3100))
                if listener:
                    add("stale_pid", "high", "pid 文件与实际进程不一致",
                        "pidfile=%s, listener=%s" % (pid, listener),
                        "restart_service", True)
                else:
                    add("stale_pid", "medium", "残留 pid 文件（进程已退出）",
                        "pid=%s" % pid, "clear_stale_pid", True)
    except Exception:
        pass
    return findings


def t_fleet_selfcheck(a):
    """只读自检：返回可机读的故障发现与修复计划，不修改任何状态。"""
    findings = _selfcheck_findings()
    critical = [f for f in findings if f["severity"] == "critical"]
    plan = []
    for f in findings:
        if f["repairable"] and f["action"] not in plan:
            plan.append(f["action"])
    return _json_text({
        "ok": not critical,
        "summary": "%d 项发现（critical=%d，可自动修复=%d）"
                   % (len(findings), len(critical),
                      sum(1 for f in findings if f["repairable"])),
        "findings": findings,
        "repair_plan": plan,
        "actions": _SELFCHECK_ACTIONS,
        "next": ("先调用 fleet_repair_loop（最多 3 次）自动修复；"
                 "仍失败则把 findings 原样报告给用户，不要猜测。"),
    }), bool(critical)


def _sh_quote_local(text):
    return "'" + str(text).replace("'", "'\\''") + "'"


def _repair_do(action):
    """执行单个白名单修复动作；返回 (ok, detail)。"""
    if action == "restart_service":
        ctl = os.path.join(HERE, "fleet-ctl.sh")
        if not os.path.exists(ctl):
            return False, "找不到 fleet-ctl.sh（请手工 systemctl restart）"
        port = int(CFG.get("port") or LISTEN_PORT or 3100)
        pid_path = os.path.join(DATA_DIR, "fleet.pid")
        listener = _listener_pid(port)
        # 校准 pidfile：ctl restart 依赖它找到旧进程，避免双进程
        if listener:
            try:
                with open(pid_path + ".tmp", "w", encoding="ascii") as f:
                    f.write(str(listener))
                os.replace(pid_path + ".tmp", pid_path)
            except OSError:
                pass
        # 不能在本进程里同步 kill 自己：调度 1 秒后的外部重启，先返回响应
        helper = ("sleep 1; sh %s restart" % _sh_quote_local(ctl))
        try:
            subprocess.Popen(["sh", "-c", helper], cwd=HERE,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except Exception as e:
            return False, "调度重启失败: %r" % (e,)
        return True, "重启已调度（约 1 秒后执行；请等待 10 秒后重新自检）"
    if action == "fix_permissions":
        fixed = []
        targets = [(CONFIG_PATH, 0o600),
                   (os.path.join(HERE, "mailbox"), 0o700)]
        # 数据目录**不等于代码目录**时才收紧到 700。两者重合时（没配
        # data_dir 的开发/手工部署）chmod 代码目录只会把仓库或共享安装目录
        # 改坏——而真正的敏感文件自己已经是 0600。检查和修复必须同一套判断，
        # 否则就是「自检不报、修复照改」。
        if os.path.abspath(DATA_DIR) != os.path.abspath(HERE):
            targets.insert(1, (DATA_DIR, 0o700))
        for path, mode in targets:
            try:
                if os.path.exists(path):
                    os.chmod(path, mode)
                    fixed.append(path)
            except Exception as e:
                return False, "chmod %s 失败: %r" % (path, e)
        return True, "已修正: %s" % ", ".join(fixed)
    if action == "clear_stale_pid":
        pid_path = os.path.join(DATA_DIR, "fleet.pid")
        try:
            if os.path.exists(pid_path):
                pid = open(pid_path, encoding="ascii").read().strip()
                if pid and _pid_alive_local(pid):
                    return False, "进程 %s 仍存活，拒绝清理 pid" % pid
                os.remove(pid_path)
                return True, "已清理 %s" % pid_path
            return True, "无 pid 文件"
        except Exception as e:
            return False, "清理 pid 失败: %r" % (e,)
    if action == "rollback":
        installer = os.path.join(HERE, "fleet_install.py")
        if not os.path.exists(installer):
            return False, "找不到 fleet_install.py，无法回滚"
        name = str(CFG.get("name") or SERVER_NAME)
        argv = [sys.executable, installer, "--rollback",
                "--name", name, "--dir", HERE, "--data-dir", DATA_DIR]
        try:
            p = subprocess.run(argv, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=240)
            out = p.stdout.decode("utf-8", "replace").strip()[-1000:]
            return p.returncode == 0, "exit=%d %s" % (p.returncode, out)
        except Exception as e:
            return False, "回滚失败: %r" % (e,)
    return False, "未知修复动作: %s" % action


def t_fleet_repair(a):
    """执行单个白名单修复动作；必须 confirm=节点名，默认拒绝。"""
    a = a or {}
    action = str(a.get("action") or "")
    if CFG.get("read_only"):
        return "只读节点拒绝修复动作", True
    if action not in _SELFCHECK_ACTIONS:
        return "未知动作：%s（可选 %s）" % (action, ", ".join(_SELFCHECK_ACTIONS)), True
    if a.get("confirm") not in (SERVER_NAME, True):
        return ("需要确认：action=%s 且 confirm=%s（防误操作）"
                % (action, SERVER_NAME)), True
    ok, detail = _repair_do(action)
    _audit_call("fleet_repair", {"action": action}, "ok" if ok else "error", detail[:200])
    return _json_text({"ok": ok, "action": action, "detail": detail}), not ok


def t_fleet_repair_loop(a):
    """有界自愈：自检 → 修复可修项 → 复检，最多 max_attempts 次（默认 2，上限 3）。

    安全边界：只允许重启/权限/pid 三类动作；rollback 需 allow_rollback=true；
    绝不动数据、token、代码；只读节点直接拒绝。失败即停并报告。
    """
    a = a or {}
    if CFG.get("read_only"):
        return "只读节点拒绝自愈", True
    if a.get("confirm") not in (SERVER_NAME, True):
        return "需要确认：confirm=%s" % SERVER_NAME, True
    try:
        max_attempts = max(1, min(3, int(a.get("max_attempts") or 2)))
    except Exception:
        max_attempts = 2
    allow_rollback = bool(a.get("allow_rollback"))
    before = _selfcheck_findings()
    attempts = []
    findings = before
    for _ in range(max_attempts):
        todo = [f for f in findings if f["repairable"]]
        if allow_rollback:
            todo += [f for f in findings if f["code"] in ("version_broken", "rollback_needed")]
        if not todo:
            break
        action = todo[0]["action"]
        if action == "rollback" and not allow_rollback:
            break
        ok, detail = _repair_do(action)
        _audit_call("fleet_repair_loop", {"action": action}, "ok" if ok else "error",
                    detail[:200])
        attempts.append({"action": action, "ok": ok, "detail": detail,
                         "findings_left": len(findings)})
        if not ok:
            break
        if action == "restart_service":
            # 重启由外部进程在 1s 后执行；本进程不能立即复检（会先被杀）
            return _json_text({
                "ok": True, "before": before, "after": findings,
                "attempts": attempts, "repaired_actions": [action],
                "remaining": [], "restart_scheduled": True,
                "next": "等待约 10 秒后重新连接并调用 fleet_selfcheck 确认。",
            }), False
        findings = _selfcheck_findings()
    after = _selfcheck_findings()
    repaired = [action for action in _SELFCHECK_ACTIONS
                if not any(f["action"] == action for f in after)]
    return _json_text({
        "ok": not any(f["severity"] == "critical" for f in after),
        "before": before, "after": after, "attempts": attempts,
        "repaired_actions": repaired,
        "remaining": [f for f in after if f["severity"] in ("critical", "high")],
        "next": ("若仍有 critical/high：停止自愈，把 remaining 报告给用户；"
                 "禁止循环重试或执行未列出的命令。"),
    }), any(f["severity"] == "critical" for f in after)


def t_fleet_token_rotate(a):
    """轮换 auth_token（需要 confirm=节点名，防误触发）。"""
    if not (a or {}).get("confirm"):
        return "需要确认：带上 confirm=%s 才会轮换 token" % SERVER_NAME, True
    if (a or {}).get("confirm") != SERVER_NAME and (a or {}).get("confirm") is not True:
        return "确认值不匹配：confirm 必须是 %s" % SERVER_NAME, True
    old = CFG.get("auth_token") or ""
    new = gen_token()
    CFG["auth_token"] = new
    save_config(CFG)
    _audit_call("fleet_token_rotate", {"rotated": bool(old)}, "ok", "token rotated")
    return _json_text({"ok": True, "token": new,
                       "warning": "旧 token 立即失效；请把新 token 配置到对端后重启对端。",
                       "config": CONFIG_PATH}), False


def t_fleet_invite(a):
    """生成 v5.2 邀请 URI（Ed25519 签名 + 过期 + 一次性 nonce）。"""
    if IDENTITY is None:
        return "节点身份不可用（fleet_core 未启用）", True
    host = (a or {}).get("host") or _lan_ip()
    port = int((a or {}).get("port") or LISTEN_PORT or 3100)
    ttl = int((a or {}).get("ttl") or 3600)
    try:
        inv = _core.Invite.create(IDENTITY, SERVER_NAME, host, port, ttl=ttl,
                                  caps=get_caps())
        return _json_text({"ok": True, "uri": inv.to_uri(),
                           "fingerprint": IDENTITY.fingerprint,
                           "expires": time.strftime(
                               "%Y-%m-%d %H:%M:%S", time.localtime(time.time() + ttl)),
                           "next": "在目标设备执行 fleet join '<uri>'，并核对 SAS"}), False
    except Exception as e:
        return "生成邀请失败: %r" % (e,), True


OPERATIONAL_TOOLS = [
    ("fleet_identity", "查询本节点 v5.2 身份：节点 ID、指纹、公钥、信任等级、对端数量。",
     {"type": "object", "properties": {}}),
    ("fleet_metrics", "查看节点指标快照（工具调用/投递/安全事件）；format=prometheus 返回 Prometheus 文本。",
     {"type": "object", "properties": {"format": {"type": "string",
                                                  "enum": ["json", "prometheus"]}}}),
    ("fleet_audit_verify", "校验哈希链审计日志是否被篡改，并返回最近记录。",
     {"type": "object", "properties": {"tail": {"type": "number"}}}),
    ("fleet_doctor", "节点自检：Python/身份/配置权限/鉴权/策略/审计/磁盘/端口/对端/TLS/时间/只读。",
     {"type": "object", "properties": {}}),
    ("fleet_token_rotate", "轮换访问 token（confirm=节点名 才执行）；旧 token 立即失效。",
     {"type": "object", "properties": {"confirm": {"type": "string"}}}),
    ("fleet_invite", "生成 v5.2 邀请 URI（签名+过期），供另一台设备 fleet join 配对。",
     {"type": "object", "properties": {"host": {"type": "string"},
                                       "port": {"type": "number"},
                                       "ttl": {"type": "number"}}}),
    ("fleet_selfcheck", "只读自检：返回可机读故障发现、严重级别、建议动作与修复计划；不修改状态。",
     {"type": "object", "properties": {}}),
    ("fleet_repair", "执行单个白名单修复动作（restart_service/fix_permissions/clear_stale_pid/rollback）；必须 confirm=节点名。",
     {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["restart_service", "fix_permissions",
                                               "clear_stale_pid", "rollback"]},
         "confirm": {"type": "string"}}}),
    ("fleet_repair_loop", "有界自愈：自检→修复可修项→复检，最多 3 次；只允许安全动作，失败即停并报告。",
     {"type": "object", "properties": {
         "max_attempts": {"type": "number"}, "allow_rollback": {"type": "boolean"},
         "confirm": {"type": "string"}}}),
]

OPERATIONAL_FUNCS = {
    "fleet_identity": t_fleet_identity,
    "fleet_metrics": t_fleet_metrics,
    "fleet_audit_verify": t_fleet_audit_verify,
    "fleet_doctor": t_fleet_doctor,
    "fleet_token_rotate": t_fleet_token_rotate,
    "fleet_invite": t_fleet_invite,
    "fleet_selfcheck": t_fleet_selfcheck,
    "fleet_repair": t_fleet_repair,
    "fleet_repair_loop": t_fleet_repair_loop,
}

# 合并自对话工具（fleet_help/think/plan/reflect/review/handoff）
V51_TOOLS = []
V51_FUNCS = {}
for _name, _desc, _schema in OPERATIONAL_TOOLS:
    V51_TOOLS.append({"name": _name, "description": _desc, "inputSchema": _schema,
                     "annotations": {"readOnlyHint": _name in (
                         "fleet_identity", "fleet_metrics", "fleet_audit_verify",
                         "fleet_doctor", "fleet_invite",
                         "fleet_selfcheck")}})
    V51_FUNCS[_name] = OPERATIONAL_FUNCS[_name]
if _HAS_AGENT:
    try:
        for _t in _agent_layer.SELF_DIALOGUE_TOOLS:
            V51_TOOLS.append(_t)
            V51_FUNCS[_t["name"]] = None      # 走 dispatch_tool
    except Exception as _e:
        print("[warn] 自对话工具注册失败: %s" % _e, file=sys.stderr)

for _t in V51_TOOLS:
    TOOLS.append(_t)
    for _prefix in ("", PREFIX, "nas_"):
        TOOL_FUNCS[(_prefix + _t["name"])] = _t["name"]   # 名称映射，call_tool 再分发




# ---------------------------------------------------------------------------
# P1-2: 危险工具调用的审计
# ---------------------------------------------------------------------------
# 路径/锁/阈值统一在上面定义（AUDIT_PATH / AUDIT_LOCK / AUDIT_MAX_BYTES），
# 这里只负责把工具名与参数整理成一行，然后交给 _audit_write。


def _audit_log(tool_name, args_dict, client_ip=""):
    """记录每次危险工具调用到审计日志。"""
    if not CFG.get("audit_log", True):
        return
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        # 参数摘要：截断长值，避免日志爆炸
        summary = {}
        for k, v in (args_dict or {}).items():
            s = str(v)
            summary[k] = s[:200] + "..." if len(s) > 200 else s
        line = "%s | ip=%s | tool=%s | args=%s\n" % (
            ts, client_ip or "-", tool_name, json.dumps(summary, ensure_ascii=False))
        # 每 100 行才 stat 一次，别让轮转检查本身变成每行的开销
        _audit_write(AUDIT_LOG_PATH, line, AUDIT_MAX_BYTES, every=100)
    except Exception:
        pass  # 审计日志写入失败不应影响主流程

def call_tool(name, args, _bypass_assisted=False):
    _bare = name
    if PREFIX and _bare.startswith(PREFIX):
        _bare = _bare[len(PREFIX):]
    if _bare.startswith("nas_"):
        _bare = _bare[4:]
    # v5.2: 运维工具 + 自对话工具
    if _bare in V51_FUNCS:
        # read-only 优先于分发：fleet_handoff/fleet_token_rotate 等变更类必须被拦
        if CFG.get("read_only") and _bare in READ_ONLY_BLOCKED:
            return {"content": [{"type": "text",
                    "text": "节点处于只读模式（read_only），工具 %s 已禁用（变更类）" % name}],
                    "isError": True}
        if _HAS_AGENT and _bare in getattr(_agent_layer, "SELF_DIALOGUE_FUNCS", {}):
            return _agent_layer.dispatch_tool(_bare, args or {}, _agent_ctx())
        fn6 = OPERATIONAL_FUNCS.get(_bare)
        if fn6 is None:
            return {"content": [{"type": "text", "text": "v5.2 工具不可用: %s" % _bare}],
                    "isError": True}
        try:
            text6, err6 = fn6(args or {})
            return {"content": [{"type": "text", "text": text6}],
                    "isError": bool(err6)}
        except Exception as e:
            return {"content": [{"type": "text", "text": "错误: %r" % (e,)}],
                    "isError": True}
    fn = TOOL_FUNCS.get(name)
    if not fn or not callable(fn):
        return {"content": [{"type": "text", "text":
                "未知工具: %s。下一步：调用 tools/list 查看可用工具，"
                "或 fleet_help(topic=\"tools\") 获取工具选择指引" % name}], "isError": True}
    # v5.0.7: read-only 只读模式 —— 变更类工具直接拒绝（带前缀的调用容错）
    # v5.0.8: 前缀剥离与 assisted 模式对齐（PREFIX 和旧版 nas_ 都剥）——
    # v5.0.7 只剥 PREFIX，用旧版 nas_ 前缀调用（nas_write 等仍为有效
    # 工具名）可完全绕过只读拦截，实测 read_only 下真实写入了文件。
    if CFG.get("read_only"):
        _base_check = name
        if PREFIX and name.startswith(PREFIX):
            _base_check = name[len(PREFIX):]
        if _base_check.startswith("nas_"):
            _base_check = _base_check[4:]
        if _base_check in READ_ONLY_BLOCKED:
            return {"content": [{"type": "text",
                    "text": "节点处于只读模式（read_only），工具 %s 已禁用（变更类）" % name}],
                    "isError": True}
    # v4.2: assisted 模式下，远程 agent 只能用白名单工具
    # node_mode/request_assist/assist_queue 始终可用
    # _bypass_assisted=True 时跳过限制（本机 agent approve 时用）
    _safe_names = {"node_mode", "request_assist", "assist_queue",
                   "msg_send", "msg_recv", "msg_history", "peers", "peer_info",
                   "caps", "mesh", "sysinfo", "list_dir", "read"}
    if CFG.get("control_mode", "direct") == "assisted" and not _bypass_assisted:
        allowed = set(CFG.get("assisted_allow", [])) | _safe_names
        # 去掉前缀比较
        bare_name = name.replace(PREFIX, "").replace("nas_", "")
        if bare_name not in allowed and name not in allowed:
            return {"content": [{"type": "text", "text":
                "[assisted 模式] 工具 %s 需要本机 agent 批准。\n"
                "请用 request_assist 提交辅助请求，或用 node_mode action=set_control control_mode=direct 切换为直接控制。" % name}],
                "isError": True}
    # v5.2: 执行策略（危险命令默认拒绝/需确认）。策略不可用时跳过，保持 v5 行为。
    if EXEC_POLICY is not None:
        try:
            decision, reason, rule_id = EXEC_POLICY.check(_bare, args or {})
        except Exception:
            decision, reason, rule_id = "allow", "", ""
        if decision == "deny":
            _audit_call(name, args, "denied", "%s (%s)" % (reason, rule_id))
            return {"content": [{"type": "text", "text":
                "执行策略拒绝：%s（规则 %s）" % (reason, rule_id)}], "isError": True}
        if decision == "ask" and not (args or {}).get("confirm"):
            _audit_call(name, args, "needs_confirm", "%s (%s)" % (reason, rule_id))
            return {"content": [{"type": "text", "text":
                "该操作需要用户确认：%s（规则 %s）。\n"
                "请先向用户说明影响；获得明确同意后，带 confirm=true 重新调用。" % (reason, rule_id)}],
                "isError": True}
    # P1-2: 审计危险工具（v5.2 改为哈希链，失败自动降级旧日志）
    _dangerous = {"exec", "exec_async", "write", "edit", "docker_restart", "systemctl",
                  "shell_open", "shell_write", "shell_resize",
                  # 隧道能绕过防火墙把内网服务接出去，必须留审计痕迹
                  "tunnel_open", "tunnel_listen", "tunnel_write"}
    if _bare in _dangerous:
        _audit_log(name, args)
    _t0 = time.time()
    try:
        text, is_err = fn(args or {})
        if METRICS is not None:
            try:
                METRICS.inc("fleet_tool_calls_total", tool=_bare,
                            status="error" if is_err else "ok")
                METRICS.observe("fleet_tool_duration_ms", (time.time() - _t0) * 1000.0,
                                tool=_bare)
            except Exception:
                pass
        if AUDIT_CHAIN is not None:
            try:
                AUDIT_CHAIN.append({"tool": _bare, "status": "error" if is_err else "ok",
                                    "args": _redact_args(args),
                                    "peer": getattr(_REQ, "peer_node", "") or "",
                                    "ms": int((time.time() - _t0) * 1000)})
            except Exception:
                pass
        return {"content": [{"type": "text", "text": text}], "isError": bool(is_err)}
    except KeyError as e:
        return {"content": [{"type": "text", "text": "Missing parameter / 缺少参数: %s" % e}], "isError": True}
    except ValueError as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except Exception as e:
        return {"content": [{"type": "text", "text": "错误: %r" % (e,)}], "isError": True}


def _redact_args(args):
    """审计/日志用参数摘要：截断 + 脱敏，避免把 token/密码写进审计链。"""
    try:
        if _HAS_CORE:
            return json.loads(_core.redact(json.dumps(args or {}, ensure_ascii=False)))
    except Exception:
        pass
    summary = {}
    for k, v in (args or {}).items():
        s = str(v)
        summary[k] = s[:120] + "..." if len(s) > 120 else s
    return summary


def _audit_call(tool, args, status, detail=""):
    """策略拒绝/待确认等安全事件的统一审计入口。"""
    if AUDIT_CHAIN is not None:
        try:
            AUDIT_CHAIN.append({"tool": tool, "status": status, "detail": detail,
                                "args": _redact_args(args),
                                "peer": getattr(_REQ, "peer_node", "") or ""})
            return
        except Exception:
            pass
    _audit_log(tool, args or {})



# ---------------------------------------------------------------------------
# JSON-RPC
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# v5.2.10 网关模式：一个 endpoint 暴露整个集群
#
# 没有它，接 5 台设备就要在客户端配 5 个 MCP 条目、看到 5×73 个同名工具；
# 有了它，客户端只认本机一个 URL，对端工具叫 `节点__工具`。
#
# 三条设计约束，都是踩过的坑：
#   1. **本机工具保持裸名**（`exec` 还是 `exec`）。开网关不能把已有配置改坏，
#      否则「打开一个可选功能」变成了破坏性变更。
#   2. **只重建会话，不重发命令**。tools/call 永不重试——重试等于把
#      `rm -rf` 跑两遍。会话失效（对端重启）只在**调用发出之前**重建。
#   3. **一台离线不能毁掉整张表**。并行拉取 + 单台短超时 + 结果缓存，
#      离线的跳过并在 tools/list 里留一句提示，而不是让整次 list 失败。
# ---------------------------------------------------------------------------

#: 默认只暴露「借用设备环境」真正用得上的那些。73 个工具 × N 台会直接把
#: 客户端上下文塞满，而 90% 的场景只用得到下面这些。要全量：gateway_tools=all
GW_CORE_TOOLS = (
    "exec", "read", "write", "list_dir", "search",
    "sysinfo", "ps", "systemctl", "service_logs",
    "docker_ps", "docker_logs", "net_check", "http_get",
    "shell_open", "shell_write", "shell_read", "shell_close",
    "upload", "download",
)

GW_LOCK = threading.RLock()
GW_CACHE = {"ts": 0.0, "tools": [], "errors": [], "nodes": 0, "ttl": 0.0}
GW_SESS = {}          # node -> {"url", "token", "sid"}；只为了少两次往返


def gw_enabled():
    return bool(CFG.get("gateway"))


def _gw_node_list():
    """[(name, url, token)] —— 网关要聚合哪些节点（默认：全部已配对 peer）。"""
    nodes = load_peers().get("nodes") or {}
    want = CFG.get("gateway_nodes") or []
    if isinstance(want, str):
        want = [x for x in want.replace(",", " ").split() if x.strip()]
    want = set(str(x).strip() for x in want)
    out = []
    for name in sorted(nodes):
        if want and name not in want:
            continue
        v = nodes[name] or {}
        url = str(v.get("url") or "")
        if not url.startswith(("http://", "https://")):
            continue
        out.append((name, url, v.get("token", "")))
    return out


def _gw_safe(name):
    """节点名 → 工具名前缀。

    MCP 工具名只允许 `[A-Za-z0-9_-]`，而节点名可能是 `nas.lan` / `树莓派`。
    统一折成下划线；折完可能撞名，撞了由调用方跳过并报错——**不要**静默
    让两台机器共用一个前缀，那会变成「调 A 打到了 B」。
    """
    raw = (name or "").strip()
    s = re.sub(r"[^0-9A-Za-z_-]+", "_", raw).strip("_")
    if s:
        return s
    # 纯中文/纯符号的名字折完是空的。退回「node + 名字哈希前 6 位」，
    # 而不是统统叫 node —— 那样两台中文名机器会互相覆盖。
    return "node" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]


def _gw_pick(all_tools):
    """按 gateway_tools 过滤工具名。core / all / "exec,read" / [...]

    名字按**节点自己暴露的名字**匹配（`tool_prefix` 为空时就是 `exec`）。
    给节点设了前缀（`nas_exec`）又想精确挑选时，写全名或用 all。
    """
    sel = CFG.get("gateway_tools")
    if isinstance(sel, str):
        low = sel.strip().lower()
        if low == "all":
            return list(all_tools)
        if not low or low == "core":
            return [t for t in all_tools if (t.get("name") or "") in GW_CORE_TOOLS]
        names = set(x for x in sel.replace(",", " ").split() if x.strip())
    elif isinstance(sel, (list, tuple)):
        names = set(str(x).strip() for x in sel if str(x).strip())
    else:
        names = set()
    if not names:
        return [t for t in all_tools if (t.get("name") or "") in GW_CORE_TOOLS]
    return [t for t in all_tools if (t.get("name") or "") in names]


def _gw_fetch(name, url, token, timeout=4, hops=1):
    """拉一个节点的 tools/list。返回 (tools | None, 错误)。

    hops 必须由调用方从**请求线程**传进来：这里跑在线程池里，
    `_REQ.hops` 在 worker 线程上是空的（threading.local）。如果就地读，
    每一跳都从 0 重新数，A→B→A 的环就永远拦不住。

    三次往返（initialize / initialized / tools-list）共享**一个** deadline。
    各算各的话，一台挂住的机器能拖 3×timeout，网关自己的 tools/list 就从
    「工具清单」变成「客户端超时」——现场表现是「节点明明是好的，客户端
    却说连不上」。这个坑在真机上抓到过：副端自己也开着网关、且它的对端离线。
    """
    deadline = time.time() + max(0.5, float(timeout or 4))

    def _left():
        # 剩多少给多少；已经过期就给一个很短的窗口，让它快速失败而不是
        # 直接抛——抛出去的错误信息里没有「这台机器慢」这个事实。
        return max(0.2, deadline - time.time())

    try:
        r, sid = _peer_rpc(url, token, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "mcp-fleet-gateway",
                                      "version": SERVER_VERSION}}}, None, hops, _left())
        try:
            _peer_rpc(url, token,
                      {"jsonrpc": "2.0", "method": "notifications/initialized"},
                      sid, hops, _left())
        except ValueError:
            pass
        r, _ = _peer_rpc(url, token, {"jsonrpc": "2.0", "id": 2,
                                      "method": "tools/list", "params": {}},
                         sid, hops, _left())
        with GW_LOCK:
            GW_SESS[name] = {"url": url, "token": token, "sid": sid}
        if "error" in r:
            return None, str(r["error"])
        return (r.get("result") or {}).get("tools") or [], ""
    except Exception as e:
        return None, str(e)


def gw_tools(force=False, hops=0):
    """聚合后的工具清单。返回 (tools, errors)。结果带 TTL 缓存。

    并行拉取是必须的：串行时 5 台里 3 台离线，一次 tools/list 要等三个
    超时——客户端的握手窗口早就关了。总等待还得再压一道上限：对端可能
    自己也是网关（A 聚合 B、B 聚合 C），它那一跳同样在等别人。
    """
    ttl = float(CFG.get("gateway_cache_sec", 300) or 300)
    with GW_LOCK:
        # 用 ts（"拉过没有"）判断命中，**不能**用 tools 非空判断：
        # 所有对端都离线时 tools 恰好是空的，于是每一次 tools/list 都会
        # 重新去等一轮超时——最该被缓存的场景反而完全没缓存。
        fresh = (time.time() - GW_CACHE["ts"]) < float(GW_CACHE.get("ttl") or ttl)
        if not force and GW_CACHE["ts"] and fresh:
            return list(GW_CACHE["tools"]), list(GW_CACHE["errors"])

    nodes = _gw_node_list()
    per = float(CFG.get("gateway_list_timeout", 4) or 4)
    wait = float(CFG.get("gateway_list_wait", 6) or 6)
    got, errors = {}, []
    if nodes:
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FTimeout
        out_hops = int(hops or 0) + 1
        ex = ThreadPoolExecutor(max_workers=min(8, len(nodes)))
        try:
            futs = [(ex.submit(_gw_fetch, n, u, t, per, out_hops), n)
                    for n, u, t in nodes]
            deadline = time.time() + wait
            for f, n in futs:
                left = deadline - time.time()
                if left <= 0:
                    errors.append("%s：整轮聚合超过 %.0fs，本轮跳过" % (n, wait))
                    continue
                try:
                    tools, why = f.result(timeout=left)
                except _FTimeout:
                    errors.append("%s：整轮聚合超过 %.0fs，本轮跳过" % (n, wait))
                    continue
                except Exception as e:      # 线程里再兜一层，别让 future 炸穿
                    tools, why = None, str(e)
                if tools is None:
                    errors.append("%s：%s" % (n, why))
                else:
                    got[n] = tools
        finally:
            # 不等剩下的 future。它们各自有 per 秒的 deadline，超时的那些
            # 已经记成错误了；再等一遍等于把总等待放大成 per×ceil(n/8)。
            ex.shutdown(wait=False)

    out, used = [], {}
    for name in sorted(got):
        pref = _gw_safe(name)
        if pref in used:
            errors.append("%s 的前缀 %s 与 %s 冲突，已跳过"
                          % (name, pref, used[pref]))
            continue
        used[pref] = name
        for t in _gw_pick(got[name]):
            base = (t.get("name") or "").strip()
            if not base:
                continue
            desc = t.get("description") or ""
            out.append({
                "name": "%s__%s" % (pref, base),
                # 描述前面挂节点名：AI 在 300 个工具里挑的时候，第一眼要看到
                # 「这是哪台机器」，而不是去数前缀。
                "description": "[%s] %s" % (name, desc),
                "inputSchema": t.get("inputSchema")
                               or {"type": "object", "properties": {}},
            })
    ttl_eff = ttl
    if errors and len(got) < len(nodes):
        # 没拿全就别按完整 TTL 缓存：一台设备重启后要等五分钟才重新出现在
        # 工具列表里，现场看起来就是「网关不认新节点」。
        ttl_eff = min(ttl, 30)
    with GW_LOCK:
        GW_CACHE.update({"ts": time.time(), "tools": out,
                         "errors": errors, "nodes": len(got), "ttl": ttl_eff})
    for e in errors:
        print("[warn] 网关：%s" % e, file=sys.stderr)
    return out, errors


def _gw_result(text, is_err=False):
    return {"content": [{"type": "text", "text": text}],
            "isError": bool(is_err)}


def _gw_route(full):
    """`nas__exec` → ("nas", "exec")；前缀对不上任何节点返回 None。"""
    pref, sep, tool = (full or "").partition("__")
    if not sep or not pref or not tool:
        return None
    for name, url, token in _gw_node_list():
        if _gw_safe(name) == pref:
            return (name, url, token, tool)
    return None


def gw_call(full, arguments):
    """把 `节点__工具` 转发到对应节点。前缀不认识时返回 None（交回本机）。"""
    hit = _gw_route(full)
    if not hit:
        return None
    name, url, token, tool = hit
    hops = int(getattr(_REQ, "hops", 0) or 0) + 1
    limit = int(CFG.get("peer_max_hops", 3) or 3)
    if hops > limit:
        return _gw_result("[%s] 转发跳数超过上限 %d，疑似成环，已拒绝"
                          % (name, limit), True)
    timeout = float(CFG.get("gateway_call_timeout", 130) or 130)

    with GW_LOCK:
        sess = dict(GW_SESS.get(name) or {})
    sid = sess.get("sid") if sess.get("url") == url else None

    # 会话只在**调用发出之前**建立。这一步失败可以放心返回错误：
    # 命令一个字节都没发出去。
    if not sid:
        try:
            r, sid = _peer_rpc(url, token, {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                           "clientInfo": {"name": "mcp-fleet-gateway",
                                          "version": SERVER_VERSION}}},
                None, hops, min(timeout, 20))
            try:
                _peer_rpc(url, token,
                          {"jsonrpc": "2.0", "method": "notifications/initialized"},
                          sid, hops, min(timeout, 10))
            except ValueError:
                pass
            with GW_LOCK:
                GW_SESS[name] = {"url": url, "token": token, "sid": sid}
        except Exception as e:
            return _gw_result("[%s] 连不上：%s" % (name, e), True)

    try:
        r, sid2 = _peer_rpc(url, token, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}}},
            sid, hops, timeout)
        with GW_LOCK:
            GW_SESS[name] = {"url": url, "token": token, "sid": sid2 or sid}
    except Exception as e:
        # **不重试**。请求可能已经到了对端并开始执行，重发就是跑两遍。
        # 只把会话标记作废，让下一次调用重新握手。
        with GW_LOCK:
            GW_SESS.pop(name, None)
        return _gw_result("[%s] 调用失败：%s" % (name, e), True)
    if "error" in r:
        return _gw_result("[%s] 对端错误：%s"
                          % (name, json.dumps(r["error"], ensure_ascii=False)), True)
    res = r.get("result")
    return res if isinstance(res, dict) else _gw_result(
        "[%s] 对端返回异常：%s" % (name, str(r)[:200]), True)


def gw_warm():
    """启动时后台预热一次缓存：否则第一次 tools/list 要等所有节点往返。"""
    def _run():
        try:
            gw_tools(force=True)
        except Exception as e:
            print("[warn] 网关预热失败：%s" % e, file=sys.stderr)
    threading.Thread(target=_run, daemon=True).start()


def handle_rpc(msg):
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return None
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}

    if method == "initialize":
        caps = {"tools": {}, "resources": {}}
        instructions = FALLBACK_INSTRUCTIONS
        if _HAS_AGENT:
            try:
                caps["prompts"] = {}
                instructions = _agent_layer.build_instructions(CFG)
            except Exception as _e:
                print("[warn] Agent 提示词生成失败，使用内置简版: %s" % _e, file=sys.stderr)
        if gw_enabled():
            # 网关必须自己说清楚命名规则，否则 AI 看到 `nas__exec` 会当成
            # 一个陌生工具去猜参数。
            _nodes = [n for n, _u, _t in _gw_node_list()]
            instructions = (
                "本节点是集群网关：工具名形如 `<节点>__<工具>` 的，会在对应节点上执行；"
                "不带前缀的是本机（%s）。当前可路由节点：%s。"
                "例：`nas__exec` = 在 nas 上执行命令，`exec` = 在本机执行。\n\n%s"
                % (SERVER_NAME, "、".join(_nodes) or "（暂无，先 fleet pair / peer_add）",
                   instructions or ""))
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": caps,
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": instructions,
        }}
    if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        if gw_enabled():
            hops = int(getattr(_REQ, "hops", 0) or 0)
            # 成环保护：A 聚合 B、B 又聚合 A 时，tools/list 会互相递归。
            # 这个方向没有副作用，所以只能靠跳数拦，不能靠「不重试」拦。
            if hops >= int(CFG.get("peer_max_hops", 3) or 3):
                return {"jsonrpc": "2.0", "id": mid, "result": {"tools": list(TOOLS)}}
            extra, _errs = gw_tools(hops=hops)
            return {"jsonrpc": "2.0", "id": mid,
                    "result": {"tools": list(TOOLS) + extra}}
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        if gw_enabled() and "__" in (name or ""):
            got = gw_call(name, params.get("arguments") or {})
            if got is not None:
                # 网关这一跳也要留痕：审计里出现 `nas__exec` 才追得到
                # 「是谁经本机把命令发到 nas 上的」。
                _audit_call(name, params.get("arguments") or {},
                            "error" if got.get("isError") else "ok",
                            detail="gateway")
                return {"jsonrpc": "2.0", "id": mid, "result": got}
        return {"jsonrpc": "2.0", "id": mid,
                "result": call_tool(name, params.get("arguments"))}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"resources": []}}
    if method == "prompts/list":
        prompts = []
        if _HAS_AGENT:
            try:
                prompts = _agent_layer.list_prompts()
            except Exception as _e:
                print("[warn] prompts/list 失败: %s" % _e, file=sys.stderr)
        return {"jsonrpc": "2.0", "id": mid, "result": {"prompts": prompts}}
    if method == "prompts/get":
        if not _HAS_AGENT:
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32601, "message": "prompts unavailable"}}
        try:
            return {"jsonrpc": "2.0", "id": mid,
                    "result": _agent_layer.get_prompt(
                        params.get("name"), params.get("arguments") or {})}
        except Exception as _e:
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32602, "message": "invalid prompt: %s" % _e}}
    if mid is not None:
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": "Method not found: %s" % method}}
    return None


SESSIONS = {}

def _enable_tcp_keepalive(sock):
    """TCP 保活：对端（主端/隧道）悄悄消失时，内核能在几分钟内发现并断开。"""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for opt, val in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
            if hasattr(socket, opt):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
    except Exception:
        pass


def _enable_tcp_nodelay(sock):
    """关掉 Nagle：MCP 是「一问一答」，攒包只会等延迟 ACK。

    HTTP 响应头是分几次小 write 发出去的，开着 Nagle 时后一段要等前一段的 ACK；
    对端若走延迟 ACK（40ms 一拍），一个 174KB 的响应能被拖到 250ms——实测
    `fleet cp` 拉 3MB 比推同样大小慢 4 倍就是这么来的。
    """
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass


class FleetHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def get_request(self):
        sock, addr = ThreadingHTTPServer.get_request(self)
        # 每个连接一接进来就关 Nagle：响应体越大越吃亏（见 _enable_tcp_nodelay）
        _enable_tcp_nodelay(sock)
        return sock, addr

    def handle_error(self, request, client_address):
        # 单个连接出错不影响整体服务；只记一行，不打整段 traceback
        e = sys.exc_info()[1]
        if isinstance(e, (ConnectionError, socket.timeout, TimeoutError)):
            return
        print("[%s] 连接 %s 处理异常: %r" % (time.strftime("%F %T"), client_address, e),
              file=sys.stderr)


# SSE 并发计数：每个 /sse 连接会常驻一个 while True 线程，无上限时可被打满。
SSE_LOCK = threading.Lock()
SSE_ACTIVE = 0

# v5.0.7: 并发连接总数信号量（连接级）。ThreadingHTTPServer 为每个连接创建
# 独立线程且无上限，恶意洪水/网络扫描可瞬间打满线程导致内存激增。在
# Handler.handle() 入口非阻塞抢槽，超限连接直接回 503；SSE 常驻连接
# 同样占用槽位（max_sse_conns=16 < max_http_threads=64，余量充足）。
HTTP_SLOT = threading.Semaphore(int(CFG.get("max_http_threads", 64)))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        # 空闲超时：读不到下一个请求就关连接，防半开连接永久占线程
        self.timeout = float(CFG.get("socket_timeout", 300) or 300)
        super().setup()
        _enable_tcp_keepalive(self.connection)
        _enable_tcp_nodelay(self.connection)

    def handle(self):
        # v5.0.7: 连接级并发限流 —— 抢不到槽直接回 503，不进入业务处理。
        # v5.0.8: 503 改为直接写原始响应字节。原实现调 send_response()，
        # 但它依赖 parse_request() 初始化的 requestline/request_version
        # （handle() 阶段尚未解析请求，属性不存在）必然 AttributeError，
        # 被 except 吞掉后客户端只收到空响应/连接重置，503 从未真正发出。
        if not HTTP_SLOT.acquire(blocking=False):
            try:
                body = (b'{"error":"server busy - too many concurrent connections, '
                        b'retry later"}')
                self.wfile.write(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
                    b"Connection: close\r\n"
                    b"\r\n" + body)
                self.wfile.flush()
            except Exception:
                pass
            self.close_connection = True
            return
        try:
            super().handle()
        except (ConnectionError, socket.timeout, TimeoutError, OSError):
            # 客户端断开/超时属正常现象，静默收尾，别把 traceback 刷进日志
            self.close_connection = True
        finally:
            HTTP_SLOT.release()

    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        """默认**不发**任何 CORS 响应头。

        原实现对每个响应都回 Access-Control-Allow-Origin: * —— 在无鉴权时，
        你只要访问过任意一个被挂马的网页，该网页就能 fetch 本机 :3100 执行
        命令**并读到返回值**。MCP 客户端是程序不是浏览器，本就不需要 CORS；
        确需跨域时在配置里填 cors_allow_origins，按 Origin 精确回显。
        """
        allow = CFG.get("cors_allow_origins") or []
        if not allow:
            return
        origin = (self.headers.get("Origin") or "").strip()
        if origin and origin in allow:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers",
                             "Authorization, Content-Type, Mcp-Session-Id, X-Fleet-Token")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS,DELETE")

    def _guard(self, body=b""):
        """鉴权闸门。返回 True 表示已拦截（响应也发完了）。

        v5.2 顺序：IP 白名单 → Dashboard 静态页放行 → Ed25519 签名 →
        require_signature → 旧 token 兼容。签名请求通过后 `_trusted=True`。
        """
        # Dashboard 静态页必须免鉴权：token 走 URL fragment（不会发送到服务器），
        # 否则浏览器首次 GET /fleet/ui 会被 401，页面根本加载不出来。
        # 数据接口 /fleet/ui/data 仍然要求 token/签名。
        if (self.command == "GET"
                and _request_path(self.path) == "/fleet/ui"):
            self._trusted = False
            self._peer_node = ""
            return False
        ip = self.client_address[0] if self.client_address else "?"
        self._trusted = False
        self._peer_node = ""
        if not _ip_allowed(ip):
            _note_auth_fail(ip)
            return self._deny(403, "来源 IP %s 不在 allow_ips 白名单内" % ip)

        sig = (self.headers.get("X-Fleet-Sig") or "").strip()
        if sig:
            if not (_HAS_CORE and REPLAY_GUARD):
                return self._deny(401, "服务端未启用 v5.2 签名校验")
            node_id = (self.headers.get("X-Fleet-Node") or "").strip()
            pub = _peer_public_key(node_id)
            if not pub:
                _note_auth_fail(ip)
                return self._deny(401, "未知节点 %s：未配对或公钥缺失" % (node_id or "?"))
            ok, why = _core.verify_request(
                pub, self.command, _request_path(self.path), body or b"",
                dict(self.headers), REPLAY_GUARD,
                max_skew_s=int(CFG.get("signature_max_skew_s", 300)))
            if ok:
                AUTH_FAILS.pop(ip, None)
                self._trusted = True
                self._peer_node = node_id
                return False
            _note_auth_fail(ip)
            return self._deny(401, "请求签名校验失败: %s" % why)

        if CFG.get("require_signature"):
            return self._deny(401, "已开启 require_signature：所有请求必须带 v5.2 签名")

        denied = check_access(ip, self.headers)
        if denied is None:
            # 只有「配了 token 且校验通过」才算可信；裸奔模式下不算，
            # 状态页据此收敛输出，避免向未认证者暴露指纹。
            self._trusted = bool(CFG.get("auth_token") or "")
            return False
        code, why = denied
        return self._deny(code, why)

    def _deny(self, code, why):
        """统一的鉴权失败响应（不泄露内部细节）。"""
        body = json.dumps({"error": why,
                           "hint": "v5.2 签名见 references/security-model.md；"
                                   "token 配置见 mcp_agent_config.json"},
                          ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if code == 401:
            self.send_header("WWW-Authenticate", 'Bearer realm="mcp-fleet"')
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        return True

    def _json(self, code, obj, sid=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if sid:
            self.send_header("Mcp-Session-Id", sid)
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _empty(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def do_OPTIONS(self):
        self._empty(204)

    def do_POST(self):
        try:
            _REQ.hops = max(0, int(self.headers.get("X-Fleet-Hops") or 0))
        except ValueError:
            _REQ.hops = 0
        path = self.path.split("?")[0].rstrip("/")
        # 边界校验：length 原来直接取自请求头且无上限 —— -1 会一直读到 EOF，
        # 超大值会一次性吃满内存，单连接即可长时间占住一个线程。
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = -1
        limit = int(CFG.get("max_body_bytes", 1048576))
        if length < 0 or length > limit:
            self._json(413, {"error": "Content-Length 非法或超过上限 %d 字节" % limit})
            return
        raw = self.rfile.read(length) if length else b""

        # v5.2: 签名校验需要 body，因此放在读取之后（body 已受上限保护）
        if self._guard(raw):
            return

        if path == "/fleet/peer_remove":
            # v5.2: Dashboard 设备管理（需 token/签名；裸奔时仅允许本机回环）
            ip = self.client_address[0] if self.client_address else ""
            _loop = ip in ("127.0.0.1", "::1", "")
            if not (getattr(self, "_trusted", False) or _loop):
                self._json(403, {"error": "需要鉴权后才能移除节点"})
                return
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                self._json(400, {"error": "bad json"})
                return
            pname = str(payload.get("name") or "").strip()
            if not pname:
                self._json(400, {"error": "missing name"})
                return
            with PEERS_LOCK:
                d = load_peers()
                removed = d["nodes"].pop(pname, None)
                if removed:
                    save_peers(d)
            _audit_call("peer_remove", {"name": pname}, "ok" if removed else "not_found")
            self._json(200, {"ok": bool(removed), "name": pname})
            return

        if path == "/messages":
            sid = self.path.split("sessionId=")[-1] if "sessionId=" in self.path else None
            try:
                msg = json.loads(raw.decode("utf-8"))
            except Exception:
                msg = None
            resp = handle_rpc(msg) if msg else None
            if sid and sid in SESSIONS and resp:
                try:
                    SESSIONS[sid].append(resp)
                except Exception:
                    pass
            self._empty(202)
            return

        # ---- v4.1: 自研通讯协议端点 ----
        if path == "/fleet/mail":
            """接收来自其他节点的消息，存入本地 inbox。"""
            # v5.0.3: 入站限流（独立令牌桶）+ inbox 容量硬上限——
            # 配对的失控节点/token 泄露也无法用消息 flooding 耗尽磁盘
            if not rate_limit_mail():
                self._json(429, {"error": "mail rate limited"})
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                self._json(400, {"error": "bad json"})
                return
            if _mail_engine:
                max_inbox = int(CFG.get("max_inbox_msgs", 5000))
                if _mail_engine.stats()["inbox_total"] >= max_inbox:
                    self._json(507, {"error": "inbox full (%d)" % max_inbox})
                    return
                msg = {
                    "from": payload.get("from", ""),
                    "to": payload.get("to", ""),
                    "text": payload.get("text", ""),
                    "ts": payload.get("ts", time.strftime("%Y-%m-%d %H:%M:%S")),
                }
                if payload.get("topic"):
                    msg["topic"] = payload["topic"]
                if payload.get("msg_id"):
                    msg["msg_id"] = payload["msg_id"]
                if payload.get("source_node"):
                    msg["source_node"] = payload["source_node"]
                _mail_engine.inbox_append(msg)
                self._json(200, {"ok": True, "id": msg.get("id")})
            else:
                self._json(503, {"error": "proto not initialized"})
            return

        if path == "/fleet/discover":
            """节点握手：交换信息，自动互加 peer。"""
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                self._json(400, {"error": "bad json"})
                return
            peer_name = payload.get("name", "")
            peer_url = payload.get("url", "")
            if peer_name and peer_url:
                try:
                    with PEERS_LOCK:
                        d = load_peers()
                        d["nodes"][peer_name] = {"url": peer_url, "token": "",
                                                "added_by": "discover", "updated": int(time.time())}
                        save_peers(d)
                except Exception:
                    pass
            self._json(200, {"name": SERVER_NAME, "url": self_url(),
                            "version": SERVER_VERSION, "ok": True})
            return

        if path == "/fleet/sync":
            """邮箱同步 gossip：对方告诉我它的 agent，我返回我的摘要。"""
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                payload = {}
            if _mail_engine:
                summary = _mail_engine.sync_summary()
                self._json(200, summary)
            else:
                self._json(503, {"error": "proto not initialized"})
            return

        if path == "/fleet/register_agent":
            """agent 注册到本节点。"""
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                self._json(400, {"error": "bad json"})
                return
            agent_name = payload.get("name", "")
            if agent_name and _mail_engine:
                _mail_engine.register_agent(agent_name)
                self._json(200, {"ok": True, "agent": agent_name})
            else:
                self._json(400, {"error": "missing name"})
            return

        if path == "/fleet/pair":
            # v4.3: 双向配对端点
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                self._json(400, {"error": "bad json"})
                return
            peer_name = payload.get("name", "")
            peer_url = payload.get("url", "")
            peer_token = payload.get("token", "")
            peer_pub = payload.get("public_key", "")
            peer_nid = payload.get("node_id", "")
            peer_fp = payload.get("fingerprint", "")
            if not peer_name or not peer_url:
                self._json(400, {"error": "need name and url"})
                return
            # 本机 peer_add 对方（v5.2: 一并保存公钥，后续请求走签名）
            with PEERS_LOCK:
                d = load_peers()
                d["nodes"][peer_name] = {"url": peer_url, "token": peer_token,
                                         "added_by": "pair", "updated": int(time.time()),
                                         "public_key": peer_pub, "node_id": peer_nid,
                                         "fingerprint": peer_fp}
                save_peers(d)
            # 回传本机信息（公钥是公开信息；token 仅兼容 v5）
            self._json(200, {
                "ok": True,
                "my_name": SERVER_NAME,
                "my_url": self_url(),
                "my_token": CFG.get("auth_token", ""),
                "my_public_key": IDENTITY.public_key_b64 if IDENTITY else "",
                "my_node_id": IDENTITY.node_id if IDENTITY else "",
                "my_fingerprint": IDENTITY.fingerprint if IDENTITY else "",
                "my_version": SERVER_VERSION,
                "message": "已登记 %s" % peer_name
            })
            return

        if path == "/fleet/invite":
            # v4.4: 创建邀请码
            # 邀请码 = base64(json{code, url, token, invite_id, expires})
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                payload = {}
            ttl = int(payload.get("ttl", 3600))  # 默认 1 小时过期
            invite_id = uuid.uuid4().hex[:12]
            expires = int(time.time()) + ttl
            # 存储邀请记录（用于验证）——原子写，手机被杀进程也不会留半截文件
            with INVITE_LOCK:
                invites = _load_invites()
                invites[invite_id] = {"expires": expires, "used": False,
                                      "created": int(time.time())}
                try:
                    _save_invites_atomic(invites)
                except Exception as e:
                    self._json(500, {"error": "邀请码落盘失败：%s" % e})
                    return
            # 生成邀请码
            invite_data = {
                "code": SERVER_NAME,
                "url": self_url(),
                "token": CFG.get("auth_token", ""),
                "invite_id": invite_id,
                "expires": expires
            }
            import base64 as _b64
            invite_code = _b64.b64encode(
                json.dumps(invite_data).encode()).decode()
            self._json(200, {
                "ok": True,
                "invite_code": invite_code,
                "device_code": SERVER_NAME,
                "url": self_url(),
                "expires_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                           time.localtime(expires)),
                "ttl": ttl,
                "install_cmd": "bash install.sh --invite %s" % invite_code
            })
            return

        if path == "/fleet/invite/verify":
            # v4.4: 验证邀请码 + 自动双向配对（并发安全，见 _verify_invite）
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                self._json(400, {"error": "bad json"})
                return
            code, body = _verify_invite(payload)
            self._json(code, body)
            return

        if path not in ("/mcp", "/rpc", ""):
            self._json(404, {"error": "not found"})
            return

        try:
            msg = json.loads(raw.decode("utf-8")) if raw else None
        except Exception as e:
            self._json(400, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "Parse error: %s" % e}})
            return

        if isinstance(msg, dict) and msg.get("id") is None:
            handle_rpc(msg)
            self._empty(202)
            return

        resp = handle_rpc(msg)
        if resp is None:
            self._empty(202)
            return
        sid = self.headers.get("Mcp-Session-Id") or uuid.uuid4().hex
        self._json(200, resp, sid=sid)

    def do_GET(self):
        global SSE_ACTIVE
        if self._guard(b""):
            return
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path in ("/", "/health", "/status"):
            # 探活本身要留（负载均衡/监控要用），但**不向未认证者** dump
            # 工具清单 / 运行身份 / 是否开鉴权 —— 原输出等于告诉扫描器
            # 「这里有个不带锁的 root shell」。
            body = {"status": "ok", "server": SERVER_NAME, "version": SERVER_VERSION}
            if getattr(self, "_trusted", False):
                body.update({
                    "tools": len(TOOLS), "tool_names": [t["name"] for t in TOOLS],
                    "tool_prefix": PREFIX, "root": _is_root(),
                    "auth": bool(CFG.get("auth_token") or ""),
                    "allow_ips": CFG.get("allow_ips") or [],
                    "transports": ["POST /mcp (streamable-http)", "GET /sse (sse)"],
                    # 让主端能直接看出「登记地址 vs 实际地址」是否漂移：
                    # 手机/NAS 换网络后 tailnet IP 会变，没有这个字段就只能靠猜。
                    "tailscale_ip": _tailscale_ip(),
                    "self_url": self_url(),
                    "uptime_secs": int(time.time() - _STARTED_AT),
                })
            self._json(200, body)
            return
        if path == "/sse":
            with SSE_LOCK:
                if SSE_ACTIVE >= int(CFG.get("max_sse_conns", 16)):
                    self._json(429, {"error": "SSE 并发连接数已达上限，请稍后重试"})
                    return
                SSE_ACTIVE += 1
            sid = uuid.uuid4().hex
            SESSIONS[sid] = []
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self._cors()
            self.end_headers()
            self.wfile.write(("event: endpoint\ndata: /messages?sessionId=%s\n\n" % sid).encode("utf-8"))
            self.wfile.flush()
            try:
                idle = 0
                while True:
                    q = SESSIONS.get(sid, [])
                    # 发一条删一条：原来按下标读、从不清理，长连接内存只增不减
                    while q:
                        payload = json.dumps(q.pop(0), ensure_ascii=False)
                        self.wfile.write(("event: message\ndata: %s\n\n" % payload).encode("utf-8"))
                        self.wfile.flush()
                    time.sleep(0.2)
                    idle += 1
                    # v5.0.8: keepalive 周期 20s -> 5s。客户端断开后 SSE
                    # 线程要等下一次 keepalive 写失败才能退出、归还
                    # HTTP_SLOT；20s 周期意味着断开的连接最长占槽 20s
                    # （v5.0.7 动态验证实测），缩到 5s 释放更及时。
                    if idle % 25 == 0:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except Exception:
                pass
            finally:
                SESSIONS.pop(sid, None)
                with SSE_LOCK:
                    SSE_ACTIVE -= 1
            return
        # v4.1: poll 端点 -- 上线收信
        if path == "/fleet/poll":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            name = (qs.get("name", [""])[0]).strip()
            if not name:
                self._json(400, {"error": "missing name param"})
                return
            if _mail_engine:
                msgs = _mail_engine.poll_for_agent(name)
                self._json(200, {"messages": msgs, "count": len(msgs)})
            else:
                self._json(503, {"error": "proto not initialized"})
            return

        # ---- v5.0: Web Dashboard ----
        if path == "/fleet/ui":
            if _HAS_DASHBOARD:
                body = DASHBOARD_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self._cors()
                self.end_headers()
                self.wfile.write(body)
            else:
                self._json(503, {"error": "dashboard_html.py missing"})
            return

        if path == "/fleet/ui/data":
            self._json(200, _dashboard_data())
            return

        if path == "/fleet/health":
            mb = _mail_engine.stats() if _mail_engine else {}
            self._json(200, {
                "status": "ok", "name": SERVER_NAME, "version": SERVER_VERSION,
                "node_id": IDENTITY.node_id if IDENTITY else "",
                "fingerprint": IDENTITY.fingerprint if IDENTITY else "",
                "uptime_s": int(time.time() - PROCESS_START),
                "peers": len(load_peers().get("nodes", {})),
                "inbox": mb.get("inbox_total"), "outbox": mb.get("outbox_pending"),
                "read_only": bool(CFG.get("read_only")),
                "require_signature": bool(CFG.get("require_signature")),
            })
            return

        if path == "/fleet/identity":
            self._json(200, {
                "name": SERVER_NAME, "version": SERVER_VERSION,
                "node_id": IDENTITY.node_id if IDENTITY else "",
                "fingerprint": IDENTITY.fingerprint if IDENTITY else "",
                "public_key": IDENTITY.public_key_b64 if IDENTITY else "",
                "trust": "S2" if IDENTITY else ("S1" if CFG.get("auth_token") else "S0"),
                "relay_enabled": bool(CFG.get("relay_enabled")),
            })
            return

        if path == "/fleet/metrics":
            if METRICS is None:
                self._json(503, {"error": "metrics unavailable"})
                return
            text = METRICS.render_prometheus()
            body = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/fleet/tasks":
            tasks = []
            if TASK_STORE is not None:
                try:
                    tasks = TASK_STORE.list_tasks()[-50:]
                except Exception:
                    tasks = []
            self._json(200, {"tasks": tasks, "count": len(tasks)})
            return

        if path == "/fleet/status":
            if _mail_engine:
                self._json(200, _mail_engine.stats())
            else:
                self._json(200, {"proto": False})
            return

        if path in ("/mcp", "/rpc"):
            # MCP 规范：服务端不提供 GET 流时必须回 405。原来回 404，而 404 在规范里
            # 表示「会话已失效」——部分客户端（含带 Mcp-Session-Id 的重连）据此
            # 判定掉线、反复重新 initialize，表现为副端时好时坏。
            self.send_response(405)
            self.send_header("Allow", "POST, DELETE, OPTIONS")
            self.send_header("Content-Length", "0")
            self._cors()
            self.end_headers()
            return
        self._json(404, {"error": "not found"})

    def do_DELETE(self):
        if self._guard(b""):
            return
        self._empty(204)


# ---------------------------------------------------------------- phone-home hub
# v5.2.11：本节点主动拨出到 hub（TLS 长连接），hub 把主端请求转发过来。
# 直连 HTTP 服务不受影响（仍是 fallback）；hub 断了本线程指数退避重连。
HUB_HEARTBEAT_INTERVAL = 20     # hub 每 20s 发 ping
HUB_READ_TIMEOUT = 65           # 65s 收不到任何帧 = 连接已死，重连
HUB_MAX_FRAME = 4 * 1024 * 1024
HUB_BACKOFF_START = 1.0
HUB_BACKOFF_MAX = 30.0
HUB_DEFAULT_PORT = 8443


def _hub_frame_encode(obj):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if len(data) > HUB_MAX_FRAME:
        raise ValueError("hub 帧过大：%d 字节" % len(data))
    return struct.pack(">I", len(data)) + data


def _hub_recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def _hub_frame_decode(sock):
    raw = _hub_recv_exact(sock, 4)
    if raw is None:
        return None
    (length,) = struct.unpack(">I", raw)
    if length > HUB_MAX_FRAME:
        raise ValueError("hub 帧长度 %d 超过上限" % length)
    data = _hub_recv_exact(sock, length)
    if data is None:
        return None
    return json.loads(data.decode("utf-8"))


def _hub_parse_url(hub_url):
    """hub_url 解析成 (host, port)：接受 host:port 或 tls://host:port。"""
    s = (hub_url or "").strip()
    if s.startswith("tls://"):
        s = s[6:]
    if s.startswith("https://"):
        s = s[8:]
    if ":" in s:
        host, _, port = s.rpartition(":")
        try:
            return host.strip("[]"), int(port)
        except ValueError:
            return s, HUB_DEFAULT_PORT
    return s, HUB_DEFAULT_PORT


class HubClient(object):
    """反向连接客户端：拨出到 hub，收转发请求，在本机 HTTP 服务上执行后回传。

    - 连接：TLS（cafile 校验 hub 证书；cafile 为空时用 hub_fingerprint 指纹
      pinning；两者都空则拒绝启动——不明文、不跳过校验）。
    - 保活：hub 每 20s 发 ping，本端立刻回 pong；65s 收不到任何帧即判死重连。
    - 重连：指数退避 1s → 2s → 4s → 8s → 16s → 30s（上限），连上后重置。
    - 分发：每个转发请求单独起线程，在 127.0.0.1 的本机服务上执行
      （带本机 token；Mcp-Session-Id 等头原样转发），响应经同一连接发回。
    """

    def __init__(self, hub_url, cafile=None, fingerprint=None):
        self.hub_url = hub_url
        self.cafile = (cafile or "").strip()
        self.fingerprint = (fingerprint or "").strip().lower().replace(":", "")
        self._stop = threading.Event()
        self._thread = None
        self._conn = None
        self._send_lock = threading.Lock()
        self._backoff = HUB_BACKOFF_START

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        print("[hub] 反向连接已启动：%s" % self.hub_url, flush=True)

    def stop(self):
        self._stop.set()
        self._close_conn()

    def _close_conn(self):
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def _send(self, obj):
        data = _hub_frame_encode(obj)
        with self._send_lock:
            conn = self._conn
            if conn is None:
                raise NodeOfflineError("hub 连接已断")
            conn.sendall(data)

    def _run(self):
        # 启动前校验：cafile 与指纹至少要有一个，否则拒绝（不明文、不跳过校验）。
        if self.cafile and not os.path.isfile(os.path.expanduser(self.cafile)):
            print("[hub] hub_cafile 不存在：%s，hub 连接不启动（直连仍可用）"
                  % self.cafile, flush=True)
            return
        if not self.cafile and not self.fingerprint:
            print("[hub] 未配 hub_cafile 或 hub_fingerprint，hub 连接不启动"
                  "（直连仍可用）", flush=True)
            return
        while not self._stop.is_set():
            try:
                self._connect_and_serve()
            except _HubAuthError as e:
                # hub 明确拒了鉴权：token 与白名单不一致，重试也没用，等人工修配置。
                print("[hub] 鉴权被拒：%s，停止重连（检查 hub 白名单与本机 token）"
                      % e, flush=True)
                return
            except Exception as e:
                print("[hub] 连接断开/失败：%r，%.0fs 后重连" % (e, self._backoff),
                      flush=True)
            self._stop.wait(self._backoff)
            if self._backoff < HUB_BACKOFF_MAX:
                self._backoff = min(HUB_BACKOFF_MAX, self._backoff * 2)

    def _connect_and_serve(self):
        host, port = _hub_parse_url(self.hub_url)
        if not host:
            raise ValueError("hub_url 为空")
        # TLS 上下文：cafile 校验；否则指纹 pinning（握手后核对服务端证书）。
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        if self.cafile:
            ctx.load_verify_locations(cafile=os.path.expanduser(self.cafile))
        else:
            # 指纹模式：先用系统 CA 走握手（证书自签会失败），所以改成不校验、
            # 握手后人工核对指纹——等价于 pinning，证书换了就连不上。
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((host, port), timeout=10)
        try:
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        try:
            sock = ctx.wrap_socket(raw, server_hostname=host)
        except Exception:
            raw.close()
            raise
        if not self.cafile and self.fingerprint:
            try:
                der = sock.getpeercert(binary_form=True)
            except Exception:
                der = None
            got = hashlib.sha256(der).hexdigest() if der else ""
            if got != self.fingerprint:
                sock.close()
                raise _HubAuthError("hub 证书指纹不符（可能换了证书或连错了服务器）")
        sock.settimeout(HUB_READ_TIMEOUT)
        self._conn = sock
        self._backoff = HUB_BACKOFF_START
        # hello：节点名 + token（hub 按白名单验）
        self._send({"type": "hello", "node": SERVER_NAME,
                    "token": CFG.get("auth_token") or ""})
        first = _hub_frame_decode(sock)
        if not isinstance(first, dict):
            raise ValueError("hub 首帧异常（连接被关闭）")
        if first.get("type") == "error":
            raise _HubAuthError(first.get("message") or "hub 拒绝连接")
        if first.get("type") != "hello-ok":
            raise ValueError("hub 首帧不是 hello-ok：%r" % (first.get("type"),))
        print("[hub] 已连上 hub（%s），节点 %s" % (self.hub_url, SERVER_NAME),
              flush=True)
        # 读帧循环：ping 立刻回 pong；request 起线程分发；pong 仅记活
        while not self._stop.is_set():
            try:
                frame = _hub_frame_decode(sock)
            except socket.timeout:
                raise ValueError("65s 未收到 hub 任何帧，连接已死")
            if frame is None:
                raise ValueError("hub 关闭了连接")
            if not isinstance(frame, dict):
                continue
            ftype = frame.get("type")
            if ftype == "ping":
                try:
                    self._send({"type": "pong", "ts": frame.get("ts")})
                except Exception:
                    raise ValueError("发 pong 失败，连接已断")
            elif ftype == "pong":
                pass
            elif ftype == "request":
                t = threading.Thread(target=self._dispatch, args=(frame,),
                                     daemon=True)
                t.start()
            elif ftype == "error":
                raise _HubAuthError(frame.get("message") or "hub 报错")
            # 其他类型忽略

    def _dispatch(self, frame):
        """一个转发请求：在本机 HTTP 服务上执行，响应发回 hub。"""
        rid = frame.get("id") or ""
        method = (frame.get("method") or "POST").upper()
        path = frame.get("path") or "/mcp"
        headers = frame.get("headers") or {}
        try:
            body = base64.b64decode(frame.get("body") or "")
        except Exception:
            body = b""
        try:
            status, rheaders, rbody = self._dispatch_local(method, path, headers, body)
        except Exception as e:
            status, rheaders, rbody = 502, {}, ("hub 本地分发失败：%r" % (e,)).encode("utf-8")
        try:
            self._send({"type": "response", "id": rid, "status": status,
                        "headers": rheaders,
                        "body": base64.b64encode(rbody).decode("ascii")})
        except Exception:
            pass    # 连接已断就不用管了，重连后 hub 会重试/报超时

    def _dispatch_local(self, method, path, headers, body):
        """在 127.0.0.1 的本机服务上执行一次 HTTP 请求。返回 (状态, 头, 体)。"""
        if not LISTEN_PORT:
            raise ValueError("本机服务端口未知")
        scheme = "https" if _LOCAL_TLS else "http"
        url = "%s://127.0.0.1:%d%s" % (scheme, LISTEN_PORT, path)
        # 回环不走代理；TLS 时是回环自签，跳过校验（只信本机回环）。
        handlers = [urllib.request.ProxyHandler({})]
        if _LOCAL_TLS:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        opener = urllib.request.build_opener(*handlers)
        data = body if method in ("POST", "PUT", "PATCH", "DELETE") else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Bearer " + (CFG.get("auth_token") or ""))
        for k in ("Content-Type", "Accept", "Mcp-Session-Id"):
            v = headers.get(k) or headers.get(k.lower())
            if v:
                req.add_header(k, v)
        try:
            with opener.open(req, timeout=120) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()
        except Exception:
            raise


class _HubAuthError(Exception):
    """hub 明确拒绝鉴权/证书（配置问题，重试无用）。"""


class NodeOfflineError(Exception):
    """hub 连接已断（内部用）。"""


def main():
    ap = argparse.ArgumentParser(description="MCP 副端 Agent（零依赖）")
    # 默认只绑本机：要对外服务必须显式写 --host 0.0.0.0。
    # 原默认即 0.0.0.0，一次手滑启动就等于全网卡裸奔。
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=3100)
    ap.add_argument("--require-auth", action="store_true",
                    help="未配置 auth_token 时拒绝启动（公网/隧道场景建议开启）")
    ap.add_argument("--generate-token", action="store_true",
                    help="未配置 auth_token 时自动生成一个并写回配置文件（权限 0600）")
    ap.add_argument("--allow-insecure", action="store_true",
                    help="非 loopback 监听且无 token 时也允许启动（不推荐）")
    ap.add_argument("--no-auto-secure", action="store_true",
                    help="关闭“非 loopback 自动生成 token”的安全默认")
    ap.add_argument("--tls-cert", default=None,
                    help="TLS 证书文件路径（PEM 格式），启用 HTTPS")
    ap.add_argument("--tls-key", default=None,
                    help="TLS 私钥文件路径（PEM 格式），启用 HTTPS")
    ap.add_argument("--read-only", action="store_true",
                    help="只读模式：exec/write/edit/systemctl/docker_restart 等"
                         "变更类工具全部禁用（审计观察节点）")
    ap.add_argument("--gateway", action="store_true",
                    help="网关模式：本节点的 /mcp 同时代理所有已配对节点，"
                         "对端工具以 `节点__工具` 出现（不写回配置文件）")
    ap.add_argument("--no-gateway", action="store_true",
                    help="临时关掉配置里的 gateway（排查「是不是网关拖慢了握手」）")
    args = ap.parse_args()

    # 配置损坏就直接停：带病上岗（无 token 监听）比不启动危险得多。
    die_if_config_corrupt()

    # ---- 鉴权前置校验（v3.1 / v5.2 安全默认）------------------------------
    _loopback = args.host in ("127.0.0.1", "localhost", "::1", "")
    _auto_created = False
    if (not _loopback and not (CFG.get("auth_token") or "")
            and not args.allow_insecure and not args.no_auto_secure
            and CFG.get("auto_secure", True)):
        # 安全默认：对外监听必须鉴权，否则任何邻居都能拿到本机 shell。
        CFG["auth_token"] = gen_token()
        if save_config(CFG):
            _auto_created = True
            print("  [ok] 检测到对外监听且未配置 token：已自动生成并写入 %s（0600）"
                  % CONFIG_PATH)
            print("  [ok] token 不在此处回显；安装器会打印一次，或查看配置文件。")
        else:
            print("  [!] 自动生成 token 后写配置失败，仍以无鉴权启动（不推荐）",
                  file=sys.stderr)
    if (not _loopback and not (CFG.get("auth_token") or "")
            and (args.allow_insecure or args.no_auto_secure)):
        print("  [!] 警告：对外监听且未启用鉴权（--allow-insecure/--no-auto-secure）。",
              file=sys.stderr)

    if args.generate_token and not (CFG.get("auth_token") or ""):
        CFG["auth_token"] = gen_token()
        if save_config(CFG):
            print("  [ok] 已生成随机 auth_token 并写入 %s（权限 0600）" % CONFIG_PATH)
            print("  [ok] 令牌: %s" % CFG["auth_token"])
            print("  [ok] 请填入主端 mcp.json 的 headers：Authorization: Bearer <令牌>")
        else:
            print("  [!] 生成令牌后写配置失败，本次仍以无鉴权启动", file=sys.stderr)
    if (args.require_auth or CFG.get("require_auth")) and not (CFG.get("auth_token") or ""):
        print("[FATAL] 已要求鉴权但 auth_token 为空，拒绝启动。", file=sys.stderr)
        print("        先执行：python3 mcp_agent.py --generate-token --require-auth",
              file=sys.stderr)
        sys.exit(2)

    # v5.0.9 修复：原来缺 _discovery_layer 的 global 声明，此处赋值只创建了
    # 局部变量，模块级引用（_dashboard_data 读取）永远是 None，导致
    # Dashboard 各节点的 last_seen 自 v4.0 起一直为空。
    global LISTEN_PORT, LISTEN_HOST, _discovery_layer
    LISTEN_PORT = args.port
    # 记下真实绑定地址：`peers` / `peer_info` 要靠它判断「对端到底能不能回连」
    LISTEN_HOST = args.host or "127.0.0.1"
    # v5.0.7: --read-only 运行时开启只读模式（不写回配置文件）
    if args.read_only:
        CFG["read_only"] = True
    # v5.2.10: --gateway / --no-gateway 只影响本次进程，不改配置文件——
    # 「试一下」不该顺手把集群入口永久打开。
    if args.gateway:
        CFG["gateway"] = True
    if args.no_gateway:
        CFG["gateway"] = False
    httpd = FleetHTTPServer((args.host, args.port), Handler)
    # P1-1: TLS 支持
    global _LOCAL_TLS
    if args.tls_cert and args.tls_key:
        import ssl as _ssl
        ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(args.tls_cert, args.tls_key)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        _LOCAL_TLS = True
        print("  TLS             : 已启用（证书: %s）" % args.tls_cert)
        _mcp_url = "https://%s:%d/mcp" % (args.host, args.port)
    else:
        _mcp_url = "http://%s:%d/mcp" % (args.host, args.port)
        if not _loopback:
            print("  [!] 当前为明文 HTTP 对外监听：公网/跨网段建议 --tls 或 Tailscale；"
                  "应用层签名与邮箱加密仍生效。")
    # v4.3: 醒目的设备码 + API + 配对命令
    _bar = "═" * 60
    print("╔%s╗" % _bar)
    print("║  MCP Fleet 节点已启动 v%-47s║" % (SERVER_VERSION,))
    print("║%-60s║" % "")
    print("║  设备码 : %-50s║" % SERVER_NAME)
    print("║  API    : %-50s║" % _mcp_url)
    print("║%-60s║" % "")
    print("║  在其他设备上运行以下命令配对：                       ║")
    print("║  fleet.py pair %s@%s" % (SERVER_NAME, _mcp_url) + " " * max(1, 60 - 18 - len(SERVER_NAME) - len(_mcp_url)) + "║")
    print("╚%s╝" % _bar)
    print("  工具数          : %d (%s)" % (len(TOOLS), ", ".join(t["name"] for t in TOOLS[:4]) + " ..."))
    if gw_enabled():
        _gn = _gw_node_list()
        print("  网关模式        : 已开启（聚合 %d 个对端：%s；工具集 %s）"
              % (len(_gn), "、".join(n for n, _u, _t in _gn) or "无",
                 CFG.get("gateway_tools") or "core"))
        print("                    对端工具名形如 nas__exec；本机工具仍是裸名")
        gw_warm()
    print("  工作目录        : %s" % CFG.get("work_dir"))
    print("  运行身份        : %s" % ("root" if _is_root() else "非 root"))

    tok = CFG.get("auth_token") or ""
    nets = CFG.get("allow_ips") or []
    if tok:
        print("  鉴权            : 已开启（Bearer token，%d 字符%s）"
              % (len(tok), "，自动生成" if _auto_created else ""))
    else:
        print("  鉴权            : [!] 未开启")
        print("  " + "!" * 68)
        print("  [!] 未设置 auth_token：任何能访问本端口的人都等于拿到本机 shell。")
        print("  [!] 仅限内网使用；一旦开公网隧道（mcp-tunnel.sh），请务必先设置：")
        print("  [!]   python3 -c \"import json;p='%s';d=json.load(open(p));"
              "d['auth_token']='<强随机串>';json.dump(d,open(p,'w'),ensure_ascii=False)\"" % CONFIG_PATH)
        print("  [!] 或直接跑 mcp-tunnel.sh，它会自动生成并写入。")
        print("  " + "!" * 68)
    if nets:
        print("  来源白名单      : %s" % ", ".join(str(n) for n in nets))
    # ---- v4.1: 自研通讯协议启动 ----
    _init_proto()
    if _HAS_PROTO and _mail_engine:
        print("  通讯协议        : fleet-proto v%d (store-and-forward)" % PROTO_VERSION)
        # UDP 发现层
        caps_summary = {"docker": CFG.get("enable_docker", True),
                        "tools": len(TOOLS),
                        "connection_mode": CFG.get("connection_mode", "permanent"),
                        "control_mode": CFG.get("control_mode", "direct"),
                        "ttl": int(CFG.get("ttl", 0))}
        _discovery_layer = DiscoveryLayer(
            SERVER_NAME, args.port, caps=caps_summary,
            discover_port=int(CFG.get("discover_port", 3199)),
            on_discover=_on_discover,
            sign_secret=CFG.get("auth_token", "") or None,
            verify_token_func=lambda n: load_peers().get("nodes", {}).get(n, {}).get("token", "") or None)
        _discovery_layer.start()
        print("  UDP 发现        : 端口 %d (每 %ds 广播)" % (
            int(CFG.get("discover_port", 3199)), 30))
        if CFG.get("auth_token", ""):
            print("  hello 签名      : 开启 (HMAC-SHA256, 已配对节点验签防伪造)")
            print("  邮箱加密        : 开启 (PBKDF2+HMAC-SHA256 流加密, 密文落盘)")
        # 消息投递 daemon
        if _delivery_engine:
            _delivery_engine.start_delivery()
            print("  消息投递        : 后台 daemon (每 %ds 重试 outbox)" % 15)
        # 邮箱同步 daemon
        if _sync_engine:
            _sync_engine.start_sync()
            print("  邮箱同步        : 后台 daemon (每 %ds gossip)" % 60)
    else:
        print("  通讯协议        : 旧版邮箱（fleet_proto 不可用）")

    # ---- v4.0: Tailscale 自动组网（可选增强）----
    if CFG.get("tailnet_auto_mesh", True):
        ts_ip = _tailscale_ip()
        if ts_ip:
            print("  Tailscale       : 在线 (%s)" % ts_ip)
            discovered = _auto_discover_peers(args.port)
            if discovered:
                print("  自动发现        : %d 个 fleet 节点 -> %s" %
                      (len(discovered), ", ".join(n for n, _ in discovered)))
            else:
                print("  自动发现        : tailnet 上暂无其他 fleet 节点")
            # 启动后台线程：定期扫描 + 上线广播
            def _mesh_daemon():
                _broadcast_join()
                while True:
                    time.sleep(int(CFG.get("tailnet_scan_interval", 60)))
                    try:
                        _auto_discover_peers(args.port)
                    except Exception:
                        pass
            t = threading.Thread(target=_mesh_daemon, daemon=True)
            t.start()
        else:
            print("  Tailscale       : 未安装或未登录（--tailnet 安装时自动配置）")

    # ---- v4.2: 连接模式 + 控制模式 ----
    conn_mode = CFG.get("connection_mode", "permanent")
    ctrl_mode = CFG.get("control_mode", "direct")
    ttl = int(CFG.get("ttl", 0))
    print("  连接模式        : %s%s" % (
        conn_mode, " (TTL=%ds)" % ttl if conn_mode == "temporary" and ttl else ""))
    print("  控制模式        : %s%s" % (
        ctrl_mode, " [远程 agent 只能用安全工具+request_assist]" if ctrl_mode == "assisted" else ""))

    # 临时模式 TTL 倒计时
    global _ttl_deadline
    if conn_mode == "temporary" and ttl > 0:
        _ttl_deadline = time.time() + ttl
        def _ttl_timer():
            while True:
                remaining = _ttl_deadline - time.time()
                if remaining <= 0:
                    print("\n[TTL] 临时连接已到期 (%ds)，正在退出..." % ttl)
                    _send_goodbye()
                    os._exit(0)
                time.sleep(min(30, remaining))
        threading.Thread(target=_ttl_timer, daemon=True).start()
        print("  TTL 倒计时      : %ds 后自动退出" % ttl)

    # ---- v5.2.11: phone-home 反向连接（hub，可选）-------------------------
    # hub_url 配了就启动拨出线程；直连 HTTP 服务不受影响（仍是 fallback）。
    _hub_client = None
    if (CFG.get("hub_url") or "").strip():
        try:
            _hub_client = HubClient(
                CFG.get("hub_url") or "",
                cafile=CFG.get("hub_cafile") or "",
                fingerprint=CFG.get("hub_fingerprint") or "")
            _hub_client.start()
            print("  反向连接（hub） : %s" % CFG.get("hub_url"))
        except Exception as e:
            print("  [hub] 启动失败：%r（直连仍可用）" % (e,), file=sys.stderr)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        if conn_mode == "temporary":
            print("[临时模式] 发送 goodbye 通知...")
            _send_goodbye()
    except Exception as e:
        # 主循环意外退出：以非零码退出，交给 systemd Restart=always / 守护壳重启
        print("[FATAL] 服务主循环异常退出: %r" % (e,), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
