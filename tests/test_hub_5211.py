# -*- coding: utf-8 -*-
"""fleet_hub 帧编解码 + 注册表基础测试（v5.2.11 phone-home）。

只测纯逻辑（帧编解码、URL 解析、白名单加载、节点注册/掉线），
不碰真实网络与证书。
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import fleet_hub
import mcp_agent


class _FakeSock(object):
    """只有 recv() 的假 socket：按字节流喂给 frame_decode。"""

    def __init__(self, data):
        self._buf = data

    def recv(self, n):
        if not self._buf:
            return b""
        chunk, self._buf = self._buf[:n], self._buf[n:]
        return chunk


class FrameCodecTest(unittest.TestCase):
    def test_roundtrip(self):
        for obj in ({"type": "hello", "node": "phone-v7", "token": "abc"},
                    {"type": "request", "id": 7, "method": "tools/list",
                     "params": {"a": [1, 2, 3]}},
                    {"type": "response", "id": 7, "result": {"ok": True}},
                    {"type": "ping"}, {"type": "pong"}):
            data = fleet_hub.frame_encode(obj)
            # 4 字节大端长度 + JSON
            self.assertEqual(len(data), 4 + len(json.dumps(obj, ensure_ascii=False).encode("utf-8")))
            got = fleet_hub.frame_decode(_FakeSock(data))
            self.assertEqual(got, obj)

    def test_decode_partial_then_complete(self):
        # 半帧：先只给一半，应返回 None（对端关闭）；给全后解出对象
        data = fleet_hub.frame_encode({"type": "ping"})
        half = len(data) // 2
        self.assertIsNone(fleet_hub.frame_decode(_FakeSock(data[:half])))
        self.assertEqual(fleet_hub.frame_decode(_FakeSock(data)), {"type": "ping"})

    def test_decode_eof(self):
        self.assertIsNone(fleet_hub.frame_decode(_FakeSock(b"")))

    def test_frame_too_large_rejected(self):
        big = (fleet_hub.MAX_FRAME + 1).to_bytes(4, "big") + b"{}"
        with self.assertRaises(ValueError):
            fleet_hub.frame_decode(_FakeSock(big))

    def test_encode_too_large_rejected(self):
        with self.assertRaises(ValueError):
            fleet_hub.frame_encode({"type": "x", "pad": "y" * (fleet_hub.MAX_FRAME + 1)})

    def test_unicode_roundtrip(self):
        obj = {"type": "request", "id": 1, "method": "exec",
               "params": {"command": "echo 中文测试"}}
        self.assertEqual(fleet_hub.frame_decode(_FakeSock(fleet_hub.frame_encode(obj))), obj)


class HubUrlParseTest(unittest.TestCase):
    def test_parse(self):
        host, port = mcp_agent._hub_parse_url("relay.laoguo.eu.org:8443")
        self.assertEqual((host, port), ("relay.laoguo.eu.org", 8443))
        host, port = mcp_agent._hub_parse_url("tls://relay.laoguo.eu.org:8443")
        self.assertEqual((host, port), ("relay.laoguo.eu.org", 8443))
        host, port = mcp_agent._hub_parse_url("127.0.0.1:8443")
        self.assertEqual((host, port), ("127.0.0.1", 8443))
        # 没端口：用默认端口；端口不是数字：也回默认端口
        host, port = mcp_agent._hub_parse_url("relay.laoguo.eu.org")
        self.assertEqual((host, port), ("relay.laoguo.eu.org", mcp_agent.HUB_DEFAULT_PORT))
        host, port = mcp_agent._hub_parse_url("relay.laoguo.eu.org:notaport")
        self.assertEqual(port, mcp_agent.HUB_DEFAULT_PORT)


class HubRegistryTest(unittest.TestCase):
    """Hub 节点注册表：同名新连接顶掉旧连接，断开即注销。"""

    def _hub(self):
        return fleet_hub.Hub(cert="x", key="y", nodes_file="z")

    def test_register_replace_and_unregister(self):
        hub = self._hub()

        class _Conn(object):
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        first = _Conn()
        second = _Conn()
        hub._register("phone-v7", first)
        self.assertIs(hub._agents["phone-v7"], first)
        self.assertEqual(hub.connected_nodes(), ["phone-v7"])
        hub._register("phone-v7", second)
        self.assertIs(hub._agents["phone-v7"], second, "同名新连接应顶掉旧连接")
        hub._unregister("phone-v7", second)
        self.assertNotIn("phone-v7", hub._agents)
        self.assertEqual(hub.connected_nodes(), [])
        # 旧连接的注销不应误删新连接
        hub._register("phone-v7", first)
        hub._unregister("phone-v7", second)
        self.assertIs(hub._agents["phone-v7"], first)

    def test_load_whitelist(self):
        hub = self._hub()
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"nodes": {"phone-v7": {"token": "tok123"},
                                 "bad": {"token": ""}}}, f)
            path = f.name
        try:
            hub.nodes_file = path
            names = hub.load_whitelist()
            self.assertEqual(names, ["phone-v7"])
            self.assertEqual(hub._whitelist, {"phone-v7": "tok123"})
        finally:
            os.unlink(path)

    def test_load_whitelist_bad_format(self):
        hub = self._hub()
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"nope": {}}, f)
            path = f.name
        try:
            hub.nodes_file = path
            with self.assertRaises(ValueError):
                hub.load_whitelist()
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
