# Hub 部署说明（phone-home 反向连接，fleet v5.2.11）

手机经常带出门，Tailscale 数据面走 DERP 中继会卡住，探活超时。
新路子：手机上的 agent 主动拨出，连 VPS 上的中继（hub），主端经 hub
调手机。Tailscale 一点没动，不多装程序。

## 架构

- `scripts/fleet_hub.py`（VPS 上跑）：中继服务。
  - agent 侧：8443，原始 TLS 长连接，4 字节大端长度 + JSON 帧。
  - 主端侧：8444，HTTPS，`/mcp/<节点>`，与 agent 的 `/mcp` 协议一致。
  - 心跳 20 秒，65 秒无 pong 判死；agent 断线指数退避重连（1→30 秒）。
  - 节点离线主端拿 502，agent 超时主端拿 504。
  - 健康检查：`GET /fleet/health`。
- `scripts/mcp_agent.py`（HubClient）：配了 `hub_url` 就起拨出线程；
  直连 HTTP 服务不动，仍是 fallback。
- `scripts/fleet.py`（HubAwareClient）：节点配了 `hub_url` 就优先走 hub；
  只有“请求没发给 agent”的失败才回退直连，超时/504 不重发（防一条
  exec 跑两遍）。`fleet add` 支持 `--hub-url` / `--hub-cafile`。
- `scripts/fleet_proto.py`：`sync_with_peer` 支持 `fallback_url`
  （内网地址不通时试 tailnet 地址）。
- `scripts/fleet_watch.py`：探活重试一次，子进程超时 8→30 秒，
  exec 试调超时 20→60 秒。

## VPS 侧

- 服务 `fleet-hub`（systemd，已 enable 自启），监听 8443 + 8444。
- 证书与白名单在 `/etc/fleet-hub/`（server.crt / server.key / san.cnf），
  只放 VPS 上，绝不入库。自签 CA，SAN 含 hub 域名与 VPS 公网 IP。
- 白名单格式：`{"nodes": {"phone-v7": {"token": "<与手机 agent 相同的 token>"}}}`，
  token 用手机 agent 现行的那份，别新建。

注意：8444 默认绑 0.0.0.0，等于把主端入口放公网、靠 Bearer token
守门（与 agent 3100 同级风险）。更稳的做法是只绑 Tailscale 地址，
主端经 Tailscale 连 8444。

## 手机侧（phone-v7）

- agent v5.2.11 跑在 `/data/adb/fleet/phone-v7`（已迁出 Termux），端口 3101。
- 配置：`hub_url=<VPS 公网 IP>:8443`（IP 直连——agent 的 Python 不读
  KVT hosts，域名解析会失败；证书 SAN 含 IP 所以 TLS 照常过），
  `hub_cafile=/data/adb/fleet/hub-ca.pem`。
- KVT hosts 里已加 `<VPS 公网 IP> <hub 域名>`，留着备用。
- peers.json 里 istoreos 已补 `fallback_url=http://<istoreos 的 Tailscale 地址>:3100/mcp`。
- 开机自启：acc-gate 模块的 service.sh 调看门脚本
  `/data/adb/modules/acc-gate/fleet-autostart.sh`，从 /data/adb/fleet 拉起。

## 主端侧

- `~/.mcp-fleet/nodes.json` 里 phone-v7 配了
  `hub_url=https://<VPS 公网 IP>:8444` + `hub_cafile=~/.mcp-fleet/hub-ca.pem`，
  直连 URL 保留作回退。

## 验证（2026-12-03）

- `fleet.py ping phone-v7`：可达 765ms，「经 hub」。
- `probe`：73 工具，「经 hub」，exec 试调 exit=0。
- 停 hub 35 秒：agent 自动重连；hub 停时主端自动回退直连。
- 测试：`tests/test_hub_5211.py`（10 项）；全量 1168 通过 / 6 失败，
  6 个失败与干净 main 对照一致，全是 main 已有的环境失败，零新增。
