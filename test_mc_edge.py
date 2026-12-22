"""Tests for mc-edge. Run with:  python3 -m unittest -v test_mc_edge"""
import asyncio
import json
import struct
import unittest

import mc_edge as mc

SIGNATURE = b"\r\n\r\n\x00\r\nQUIT\n"


def handshake(host="play.example.com", protocol=47, state=2, port=25565):
    body = mc.mc_varint(0) + mc.mc_varint(protocol) + mc.mc_string(host) + struct.pack(">H", port) + mc.mc_varint(state)
    return mc.mc_packet(body)


def login_start(name="Steve"):
    return mc.mc_packet(mc.mc_varint(0) + mc.mc_string(name))


class FakeBackend:
    """Records what the proxy sends, answers WELCOME, then echoes."""

    def __init__(self, tag=b"WELCOME"):
        self.tag = tag
        self.received = []
        self.connections = 0
        self.server = None
        self.port = None

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    @property
    def addr(self):
        return "127.0.0.1:%d" % self.port

    async def _handle(self, r, w):
        self.connections += 1
        data = await r.read(65536)
        while True:
            try:
                more = await asyncio.wait_for(r.read(65536), 0.15)
            except asyncio.TimeoutError:
                break
            if not more:
                break
            data += more
        self.received.append(data)
        w.write(self.tag)
        await w.drain()
        try:
            while True:
                chunk = await r.read(65536)
                if not chunk:
                    break
                w.write(chunk)
                await w.drain()
        except ConnectionError:
            pass
        w.close()

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()


def make_cfg(**over):
    cfg = {
        "listen": "127.0.0.1:0",
        "metrics_listen": "127.0.0.1:0",
        "log": {"stdout": False},
        "health_check": {"enabled": False},
        "handshake_timeout": 1.0,
        "connect_timeout": 1.0,
        "idle_timeout": 5.0,
        "pools": {"lobby": {"backends": ["127.0.0.1:1"]}},
        "default_pool": "lobby",
    }
    cfg.update(over)
    return mc.build_config(cfg)


async def closed_by_proxy(r):
    """True if the proxy hung up on us: either a clean close or a connection reset."""
    try:
        return await asyncio.wait_for(r.read(10), 3) == b""
    except ConnectionResetError:
        return True


async def read_status_response(r):
    _, body = await mc.read_packet(r, 40000)
    pid, pos = mc.parse_varint(body, 0)
    assert pid == 0
    s, _ = mc.parse_string(body, pos, 40000)
    return json.loads(s)


class ProxyTestCase(unittest.IsolatedAsyncioTestCase):
    async def start_proxy(self, **over):
        self.proxy = mc.Proxy(make_cfg(**over))
        await self.proxy.start()
        return self.proxy

    async def asyncTearDown(self):
        if getattr(self, "proxy", None):
            await self.proxy.close()

    async def connect(self):
        return await asyncio.open_connection("127.0.0.1", self.proxy.port)

    async def http_get(self, path):
        r, w = await asyncio.open_connection("127.0.0.1", self.proxy.metrics_port)
        w.write(("GET %s HTTP/1.1\r\nHost: x\r\n\r\n" % path).encode())
        await w.drain()
        data = await r.read(1 << 20)
        w.close()
        return data.decode()


class ParsingTests(unittest.TestCase):
    def test_varint_roundtrip(self):
        for n in (0, 1, 127, 128, 255, 25565, 2097151, 2147483647):
            self.assertEqual(mc.parse_varint(mc.mc_varint(n), 0)[0], n)
        self.assertEqual(mc.parse_varint(mc.mc_varint(-1), 0)[0], -1)

    def test_varint_too_long_and_truncated(self):
        with self.assertRaises(mc.ProtocolError):
            mc.parse_varint(b"\xff\xff\xff\xff\xff\xff", 0)
        with self.assertRaises(mc.ProtocolError):
            mc.parse_varint(b"\x80", 0)

    def test_parse_handshake(self):
        raw = handshake("Play.Example.COM.", 767, 2, 25570)
        _, body = raw[1:], raw[1:]
        hs = mc.parse_handshake(body)
        self.assertEqual((hs.protocol, hs.host, hs.port, hs.next_state), (767, "Play.Example.COM.", 25570, 2))
        self.assertEqual(mc.normalize_host(hs.host), "play.example.com")

    def test_forge_suffix_stripped(self):
        self.assertEqual(mc.normalize_host("mc.example.com\x00FML2\x00"), "mc.example.com")

    def test_bad_handshakes(self):
        with self.assertRaises(mc.ProtocolError):
            mc.parse_handshake(mc.mc_varint(5))                      # wrong packet id
        with self.assertRaises(mc.ProtocolError):
            mc.parse_handshake(mc.mc_varint(0) + mc.mc_varint(47) + mc.mc_varint(900) + b"abc")  # string overruns
        with self.assertRaises(mc.ProtocolError):
            mc.parse_handshake(mc.mc_varint(0) + mc.mc_varint(47) + mc.mc_string("a"))  # no port

    def test_proxy_protocol_header(self):
        h = mc.proxy_protocol_v2("1.2.3.4", 5555, "10.0.0.1", 25565)
        self.assertEqual(h[:12], SIGNATURE)
        self.assertEqual(h[12:14], bytes([0x21, 0x11]))
        self.assertEqual(struct.unpack(">H", h[14:16])[0], 12)
        self.assertEqual(h[16:20], bytes([1, 2, 3, 4]))
        self.assertEqual(len(h), 28)
        self.assertEqual(h[20:24], bytes([10, 0, 0, 1]))
        self.assertEqual(struct.unpack(">HH", h[24:28]), (5555, 25565))
        v6 = mc.proxy_protocol_v2("::1", 1, "::1", 2)
        self.assertEqual(struct.unpack(">H", v6[14:16])[0], 36)

    def test_client_key_groups_ipv6_by_network(self):
        self.assertEqual(mc.client_key("203.0.113.9"), "203.0.113.9")
        a, b = mc.client_key("2001:db8:1:2::1"), mc.client_key("2001:db8:1:2:ffff:ffff:ffff:ffff")
        self.assertEqual(a, b)
        self.assertEqual(a, "2001:db8:1:2::/64")
        self.assertNotEqual(a, mc.client_key("2001:db8:1:3::1"))
        self.assertEqual(mc.client_key("2001:db8:1:2::1", 48), "2001:db8:1::/48")
        self.assertEqual(mc.client_key("not-an-ip"), "not-an-ip")

    def test_ipv6_neighbours_share_one_rate_limit(self):
        p = mc.Proxy(make_cfg(rate_limit={"connections": 2, "per_seconds": 60}, max_connections_per_ip=50))
        key = lambda ip: mc.client_key(ip, p.cfg["ipv6_limit_prefix"])
        self.assertIsNone(p.admit(key("2001:db8::1")))
        self.assertIsNone(p.admit(key("2001:db8::2")))
        self.assertEqual(p.admit(key("2001:db8::3")), "rate_limited")   # same /64, third attempt
        self.assertIsNone(p.admit(key("2001:db8:0:1::1")))               # a different /64 is unaffected

    def test_ipv6_prefix_setting_is_validated(self):
        for bad in (0, 129, "64", True, 6.5):
            with self.assertRaises(mc.ConfigError, msg=repr(bad)):
                mc.build_config({"pools": {"lobby": {"backends": ["a:1"]}}, "ipv6_limit_prefix": bad})

    def test_ipv4_mapped_normalised(self):
        self.assertEqual(mc.norm_ip("::ffff:1.2.3.4"), "1.2.3.4")

    def test_config_validation(self):
        bad = [
            {"pools": {}},
            {"pools": {"lobby": {"backends": []}}},
            {"pools": {"lobby": {"backends": ["nonsense"]}}},
            {"pools": {"lobby": {"backends": ["a:1"]}}, "default_pool": "missing"},
            {"pools": {"lobby": {"backends": ["a:1"]}}, "routes": {"x.com": "missing"}},
            {"pools": {"lobby": {"backends": ["a:1"]}}, "typo_setting": 1},
            {"pools": {"lobby": {"backends": ["a:1"]}}, "status": {"mode": "weird"}},
            {"pools": {"lobby": {"backends": ["a:1"], "strategy": "random"}}},
            {"pools": {"lobby": {"backends": ["a:1"]}}, "handshake_timeout": -1},
            {"pools": {"lobby": {"backends": ["a:1"], "check": "ping"}}},
            {"pools": {"lobby": {"backends": ["a:1"]}}, "health_check": {"interval": 0}},
            {"pools": {"lobby": {"backends": ["a:1"]}}, "health_check": {"enabled": "yes"}},
            {"pools": {"lobby": {"backends": ["a:1"]}}, "blocked_ips": ["300.1.1.1"]},
            {"pools": {"lobby": {"backends": ["a:1"]}}, "blocked_ips": "1.2.3.4"},
        ]
        for case in bad:
            with self.assertRaises(mc.ConfigError, msg=str(case)):
                mc.build_config(case)
        mc.build_config({"pools": {"lobby": {"backends": ["a:1"]}}, "_comment": "ok"})


class CliTests(unittest.TestCase):
    def run_main(self, args):
        import contextlib, io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mc.main(args)
        return code, out.getvalue(), err.getvalue()

    def write(self, text):
        import os, tempfile
        path = os.path.join(tempfile.mkdtemp(), "config.json")
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_check_accepts_the_shipped_example_config(self):
        import os
        example = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.example.json")
        code, out, _ = self.run_main(["--check", "-c", example])
        self.assertEqual((code, out.strip()), (0, "Config OK"))

    def test_check_reports_bad_json_missing_file_and_bad_values(self):
        code, _, err = self.run_main(["--check", "-c", self.write("{ nope")])
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", err)
        code, _, err = self.run_main(["--check", "-c", "/definitely/not/here.json"])
        self.assertEqual(code, 2)
        self.assertIn("config.example.json", err)
        code, _, err = self.run_main(["--check", "-c", self.write('{"pools":{"lobby":{"backends":["x"]}}}')])
        self.assertEqual(code, 2)
        self.assertIn("host:port", err)

    def test_unknown_and_misspelled_settings_are_errors(self):
        code, _, err = self.run_main(["--check", "-c", self.write(
            '{"pools":{"lobby":{"backends":["a:1"]}},"max_connection_per_ip":3}')])
        self.assertEqual(code, 2)
        self.assertIn("unknown setting: max_connection_per_ip", err)

    def test_comment_keys_are_ignored(self):
        code, out, _ = self.run_main(["--check", "-c", self.write(
            '{"_note":"hi","pools":{"lobby":{"_why":"x","backends":["a:1"]}}}')])
        self.assertEqual(code, 0)


class StatusTests(ProxyTestCase):
    async def test_local_status_and_ping(self):
        await self.start_proxy(status={"motd": "Hello §aWorld", "max_players": 77, "version_name": "Edge"})
        r, w = await self.connect()
        w.write(handshake(state=1, protocol=767) + mc.mc_packet(mc.mc_varint(0)))
        await w.drain()
        data = await read_status_response(r)
        self.assertEqual(data["description"]["text"], "Hello §aWorld")
        self.assertEqual(data["players"]["max"], 77)
        self.assertEqual(data["version"], {"name": "Edge", "protocol": 767})
        payload = struct.pack(">q", 123456789)
        w.write(mc.mc_packet(mc.mc_varint(1) + payload))
        await w.drain()
        _, body = await mc.read_packet(r, 64)
        self.assertEqual(body, mc.mc_varint(1) + payload)
        w.close()

    async def test_status_does_not_touch_backend(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}})
        r, w = await self.connect()
        w.write(handshake(state=1) + mc.mc_packet(mc.mc_varint(0)))
        await w.drain()
        await read_status_response(r)
        w.close()
        await asyncio.sleep(0.2)
        self.assertEqual(b.connections, 0)
        await b.stop()

    async def test_status_passthrough_forwards(self):
        b = await FakeBackend(tag=b"STATUS-FROM-BACKEND").start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}}, status={"mode": "passthrough"})
        r, w = await self.connect()
        hs = handshake(state=1)
        w.write(hs + mc.mc_packet(mc.mc_varint(0)))
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.readexactly(19), 3), b"STATUS-FROM-BACKEND")
        self.assertTrue(b.received[0].startswith(hs))
        w.close()
        await b.stop()

    async def test_players_online_counts_logins(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}})
        r, w = await self.connect()
        w.write(handshake() + login_start())
        await w.drain()
        await r.readexactly(7)
        r2, w2 = await self.connect()
        w2.write(handshake(state=1) + mc.mc_packet(mc.mc_varint(0)))
        await w2.drain()
        self.assertEqual((await read_status_response(r2))["players"]["online"], 1)
        w.close(); w2.close()
        await b.stop()

    async def test_handshake_of_length_71_is_not_mistaken_for_http(self):
        # Body length 71 makes the first byte "G". Host of 65 chars + 1-byte protocol gives 71.
        await self.start_proxy()
        hs = handshake(host="a" * 65, protocol=47, state=1)
        self.assertEqual(hs[0:1], b"G")
        r, w = await self.connect()
        w.write(hs + mc.mc_packet(mc.mc_varint(0)))
        await w.drain()
        self.assertEqual((await read_status_response(r))["version"]["protocol"], 47)
        w.close()


class RoutingTests(ProxyTestCase):
    async def test_login_is_forwarded_untouched_and_relayed(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}})
        r, w = await self.connect()
        hs, ls = handshake(), login_start("Alex_99")
        w.write(hs + ls)
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.readexactly(7), 3), b"WELCOME")
        self.assertEqual(b.received[0], hs + ls)       # byte-for-byte what the client sent
        w.write(b"after-login-bytes")
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.readexactly(17), 3), b"after-login-bytes")
        w.close()
        await b.stop()

    async def test_routes_by_hostname_with_wildcard_and_default(self):
        a, bk, d = await FakeBackend(b"A").start(), await FakeBackend(b"B").start(), await FakeBackend(b"D").start()
        await self.start_proxy(
            pools={"lobby": {"backends": [d.addr]}, "a": {"backends": [a.addr]}, "b": {"backends": [bk.addr]}},
            routes={"a.example.com": "a", "*.b.example.com": "b"})
        async def tag_for(host):
            r, w = await self.connect()
            w.write(handshake(host=host) + login_start())
            await w.drain()
            tag = await asyncio.wait_for(r.readexactly(1), 3)
            w.close()
            return tag
        self.assertEqual(await tag_for("a.example.com"), b"A")
        self.assertEqual(await tag_for("A.Example.Com."), b"A")
        self.assertEqual(await tag_for("eu.b.example.com"), b"B")
        self.assertEqual(await tag_for("something.else"), b"D")
        for x in (a, bk, d):
            await x.stop()

    async def test_reject_unknown_hosts(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}}, reject_unknown_hosts=True,
                               routes={"ok.example.com": "lobby"})
        r, w = await self.connect()
        w.write(handshake(host="nope.example.com") + login_start())
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.read(10), 3), b"")
        w.close()
        self.assertEqual(b.connections, 0)
        await b.stop()

    async def test_invalid_names_never_reach_backend(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}})
        for name in ("has space", "", "x" * 17, "bad;name", "ünï"):
            r, w = await self.connect()
            w.write(handshake() + login_start(name))
            await w.drain()
            self.assertEqual(await asyncio.wait_for(r.read(10), 3), b"", msg=repr(name))
            w.close()
        self.assertEqual(b.connections, 0)
        await b.stop()

    async def test_failover_to_second_backend_and_cooldown(self):
        good = await FakeBackend(b"GOOD").start()
        dead = "127.0.0.1:9"   # discard port, nothing listening
        await self.start_proxy(pools={"lobby": {"strategy": "first", "backends": [dead, good.addr]}})
        for _ in range(2):
            r, w = await self.connect()
            w.write(handshake() + login_start())
            await w.drain()
            self.assertEqual(await asyncio.wait_for(r.readexactly(4), 3), b"GOOD")
            w.close()
        pool = self.proxy.pools["lobby"]
        self.assertGreater(pool.backends[0].down_until, 0)
        metrics = await self.http_get("/metrics")
        self.assertIn('mcedge_backend_up{backend="127.0.0.1:9",pool="lobby"} 0', metrics)
        await good.stop()

    async def test_no_backend_sends_login_disconnect(self):
        await self.start_proxy(pools={"lobby": {"backends": ["127.0.0.1:9"]}}, offline_message="Down for now")
        r, w = await self.connect()
        w.write(handshake() + login_start())
        await w.drain()
        _, body = await mc.read_packet(r, 4096)
        pid, pos = mc.parse_varint(body, 0)
        self.assertEqual(pid, 0)
        self.assertEqual(json.loads(mc.parse_string(body, pos, 4096)[0]), {"text": "Down for now"})
        w.close()

    async def test_least_connections_balances(self):
        a, b = await FakeBackend(b"A").start(), await FakeBackend(b"B").start()
        await self.start_proxy(pools={"lobby": {"backends": [a.addr, b.addr]}}, max_connections_per_ip=10)
        tags, writers = [], []
        for _ in range(4):
            r, w = await self.connect()
            w.write(handshake() + login_start())
            await w.drain()
            tags.append(await asyncio.wait_for(r.readexactly(1), 3))
            writers.append(w)
        self.assertEqual(sorted(tags), [b"A", b"A", b"B", b"B"])
        for w in writers:
            w.close()
        await a.stop(); await b.stop()

    async def test_round_robin(self):
        a, b = await FakeBackend(b"A").start(), await FakeBackend(b"B").start()
        await self.start_proxy(pools={"lobby": {"strategy": "round_robin", "backends": [a.addr, b.addr]}})
        tags = []
        for _ in range(4):
            r, w = await self.connect()
            w.write(handshake() + login_start())
            await w.drain()
            tags.append(await asyncio.wait_for(r.readexactly(1), 3))
            w.close()
            await asyncio.sleep(0.05)
        self.assertEqual(tags, [b"A", b"B", b"A", b"B"])
        await a.stop(); await b.stop()

    async def test_proxy_protocol_sent_to_backend(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}}, proxy_protocol=True)
        r, w = await self.connect()
        hs, ls = handshake(), login_start()
        w.write(hs + ls)
        await w.drain()
        await asyncio.wait_for(r.readexactly(7), 3)
        got = b.received[0]
        self.assertEqual(got[:12], SIGNATURE)
        self.assertEqual(got[16:20], bytes([127, 0, 0, 1]))
        self.assertEqual(struct.unpack(">H", got[24:26])[0] > 0, True)   # client source port
        self.assertEqual(got[28:], hs + ls)
        w.close()
        await b.stop()

    async def test_proxy_protocol_per_pool_override(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr], "proxy_protocol": False}}, proxy_protocol=True)
        r, w = await self.connect()
        hs, ls = handshake(), login_start()
        w.write(hs + ls)
        await w.drain()
        await asyncio.wait_for(r.readexactly(7), 3)
        self.assertEqual(b.received[0], hs + ls)
        w.close()
        await b.stop()

    async def test_http_passthrough_for_websockets(self):
        web = await FakeBackend(b"HTTP-OK").start()
        mcb = await FakeBackend(b"MC").start()
        await self.start_proxy(pools={"lobby": {"backends": [mcb.addr]}, "web": {"backends": [web.addr]}},
                               http_pool="web")
        r, w = await self.connect()
        req = b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n\r\n"
        w.write(req)
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.readexactly(7), 3), b"HTTP-OK")
        self.assertEqual(web.received[0], req)
        self.assertEqual(mcb.connections, 0)
        w.close()
        await web.stop(); await mcb.stop()

    async def test_http_rejected_when_not_enabled(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}})
        r, w = await self.connect()
        w.write(b"GET / HTTP/1.1\r\n\r\n")
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.read(10), 3), b"")
        self.assertEqual(b.connections, 0)
        await b.stop()


class AbuseTests(ProxyTestCase):
    async def test_rate_limit_per_ip(self):
        await self.start_proxy(rate_limit={"connections": 3, "per_seconds": 60}, max_connections_per_ip=50)
        results = []
        for _ in range(5):
            r, w = await self.connect()
            w.write(handshake(state=1) + mc.mc_packet(mc.mc_varint(0)))
            await w.drain()
            try:
                await asyncio.wait_for(read_status_response(r), 1)
                results.append("ok")
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
                results.append("blocked")
            w.close()
        self.assertEqual(results, ["ok", "ok", "ok", "blocked", "blocked"])
        self.assertIn('reason="rate_limited"', await self.http_get("/metrics"))

    async def test_max_connections_per_ip(self):
        await self.start_proxy(max_connections_per_ip=2, rate_limit={"connections": 100, "per_seconds": 1})
        held = []
        for _ in range(2):
            held.append(await self.connect())      # silent connections occupy slots
        await asyncio.sleep(0.1)
        r, w = await self.connect()
        self.assertEqual(await asyncio.wait_for(r.read(10), 2), b"")
        for _, hw in held:
            hw.close()

    async def test_slow_client_times_out(self):
        await self.start_proxy(handshake_timeout=0.3)
        r, w = await self.connect()
        w.write(b"\x10")                           # promises 16 bytes, never sends them
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.read(10), 2), b"")
        self.assertIn('reason="timeout"', await self.http_get("/metrics"))

    async def test_garbage_and_oversize_are_dropped(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}}, rate_limit={"connections": 100, "per_seconds": 1})
        for junk in (b"\xff\xff\xff\xff\xff\xff\xff", mc.mc_varint(999999) + b"x", b"\x00", b"\x02\x00\x05",
                     mc.mc_packet(mc.mc_varint(0) + mc.mc_varint(47) + mc.mc_string("h") + struct.pack(">H", 1) + mc.mc_varint(9))):
            r, w = await self.connect()
            w.write(junk)
            await w.drain()
            self.assertEqual(await asyncio.wait_for(r.read(10), 3), b"", msg=repr(junk))
            w.close()
        self.assertEqual(b.connections, 0)
        await b.stop()

    async def test_login_must_follow_handshake(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}})
        r, w = await self.connect()
        w.write(handshake() + mc.mc_packet(mc.mc_varint(7)))   # not Login Start
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.read(10), 3), b"")
        self.assertEqual(b.connections, 0)
        await b.stop()

    async def test_idle_connection_is_closed(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}}, idle_timeout=0.4)
        r, w = await self.connect()
        w.write(handshake() + login_start())
        await w.drain()
        await asyncio.wait_for(r.readexactly(7), 3)
        self.assertEqual(await asyncio.wait_for(r.read(10), 3), b"")
        await b.stop()


class ObservabilityTests(ProxyTestCase):
    async def test_metrics_and_health(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}})
        r, w = await self.connect()
        w.write(handshake() + login_start())
        await w.drain()
        await asyncio.wait_for(r.readexactly(7), 3)
        w.write(b"12345")
        await w.drain()
        await asyncio.wait_for(r.readexactly(5), 3)
        text = await self.http_get("/metrics")
        self.assertIn("200 OK", text)
        self.assertIn('mcedge_logins_total{pool="lobby"} 1', text)
        self.assertIn("mcedge_players_online 1", text)
        self.assertIn("mcedge_connections_total 1", text)
        w.close()
        await asyncio.sleep(0.3)
        text = await self.http_get("/metrics")
        self.assertIn("mcedge_players_online 0", text)
        self.assertIn('mcedge_bytes_total{direction="client_to_backend",pool="lobby"}', text)
        self.assertIn("ok", await self.http_get("/healthz"))
        self.assertIn("404", await self.http_get("/nope"))
        await b.stop()

    async def test_metric_labels_never_contain_client_data(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}}, rate_limit={"connections": 100, "per_seconds": 1})
        for host in ("evil1.example", "evil2.example"):
            r, w = await self.connect()
            w.write(handshake(host=host) + login_start("Bob"))
            await w.drain()
            await asyncio.wait_for(r.readexactly(7), 3)
            w.close()
        text = await self.http_get("/metrics")
        self.assertNotIn("evil", text)
        await b.stop()

    async def test_log_file_records_login_and_disconnect(self):
        import os, tempfile
        path = os.path.join(tempfile.mkdtemp(), "edge.log")
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}}, log={"stdout": False, "file": path})
        r, w = await self.connect()
        w.write(handshake(host="play.example.com", protocol=767) + login_start("Notch"))
        await w.drain()
        await asyncio.wait_for(r.readexactly(7), 3)
        w.close()
        await asyncio.sleep(0.4)
        events = [json.loads(l) for l in open(path)]
        login = next(e for e in events if e["event"] == "login")
        self.assertEqual((login["name"], login["host"], login["protocol"], login["pool"]),
                         ("Notch", "play.example.com", 767, "lobby"))
        self.assertTrue(any(e["event"] == "disconnect" for e in events))
        await b.stop()


class StatusBackend:
    """A backend that answers server-list pings like a real server, and can require PROXY protocol."""

    def __init__(self, online=7, version="Paper 26.3", garbage=False):
        self.online, self.version, self.garbage = online, version, garbage
        self.connections, self.saw_proxy_header = 0, False

    async def start(self, port=0):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", port)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    @property
    def addr(self):
        return "127.0.0.1:%d" % self.port

    async def _handle(self, r, w):
        self.connections += 1
        data = b""
        try:
            while True:
                data += await asyncio.wait_for(r.read(65536), 0.3)
                if data.startswith(SIGNATURE):
                    self.saw_proxy_header = True
                    data = data[16 + struct.unpack(">H", data[14:16])[0]:]
                if data.endswith(b"\x01\x00") or not data:
                    break
        except (asyncio.TimeoutError, ConnectionError):
            pass
        if self.garbage:
            w.write(b"not a minecraft server")
        elif data:
            body = {"version": {"name": self.version, "protocol": 767},
                    "players": {"max": 100, "online": self.online}, "description": {"text": "x"}}
            w.write(mc.mc_packet(mc.mc_varint(0) + mc.mc_string(json.dumps(body))))
        await w.drain()
        w.close()

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()


class HealthTests(ProxyTestCase):
    HC = {"enabled": True, "interval": 0.2, "timeout": 1.0}

    async def test_checks_see_live_and_dead_backends_with_no_players(self):
        live = await StatusBackend(online=7).start()
        await self.start_proxy(pools={"lobby": {"strategy": "first", "backends": ["127.0.0.1:9", live.addr]}},
                               health_check=self.HC)
        pool = self.proxy.pools["lobby"]
        self.assertFalse(pool.backends[0].healthy)
        self.assertTrue(pool.backends[1].healthy)
        self.assertEqual((pool.backends[1].players, pool.backends[1].version), (7, "Paper 26.3"))
        text = await self.http_get("/metrics")
        self.assertIn('mcedge_backend_up{backend="127.0.0.1:9",pool="lobby"} 0', text)
        self.assertIn('mcedge_backend_players{backend="%s",pool="lobby"} 7' % live.addr, text)
        self.assertIn("mcedge_backend_latency_seconds", text)
        self.assertIn('mcedge_health_checks_total{pool="lobby",result="fail"}', text)
        await live.stop()

    async def test_dead_backend_is_skipped_before_any_player_tries_it(self):
        good = await FakeBackend(b"GOOD").start()
        bad = await FakeBackend(b"BAD!").start()
        dead_port = bad.port
        await bad.stop()
        await self.start_proxy(pools={"lobby": {"strategy": "first", "check": "tcp",
                                                "backends": ["127.0.0.1:%d" % dead_port, good.addr]}},
                               health_check=self.HC)
        self.assertEqual(self.proxy.metrics.counters.get(("mcedge_backend_failures_total", ()), 0), 0)
        r, w = await self.connect()
        w.write(handshake() + login_start())
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.readexactly(4), 3), b"GOOD")
        # the player's connect never had to try (and fail on) the dead backend
        self.assertFalse(any(k[0] == "mcedge_backend_failures_total" for k in self.proxy.metrics.counters))
        w.close()
        await good.stop()

    async def test_recovery_is_noticed_and_transitions_are_logged(self):
        import os, tempfile
        path = os.path.join(tempfile.mkdtemp(), "edge.log")
        sb = await StatusBackend().start()
        port = sb.port
        await sb.stop()                                   # start with the backend down
        await self.start_proxy(pools={"lobby": {"backends": ["127.0.0.1:%d" % port]}},
                               health_check=self.HC, backend_cooldown=0.1, log={"stdout": False, "file": path})
        self.assertFalse(self.proxy.pools["lobby"].backends[0].healthy)
        sb = await StatusBackend().start(port)            # bring it back
        for _ in range(30):
            await asyncio.sleep(0.1)
            if self.proxy.pools["lobby"].backends[0].healthy:
                break
        self.assertTrue(self.proxy.pools["lobby"].backends[0].healthy)
        events = [json.loads(l) for l in open(path)]
        down = [e for e in events if e["event"] == "backend_down" and e.get("source") == "health_check"]
        up = [e for e in events if e["event"] == "backend_up"]
        self.assertEqual((len(down), len(up)), (1, 1))     # one line per change, not one per check
        await sb.stop()

    async def test_hung_server_that_accepts_but_never_answers_is_down(self):
        async def silent(r, w):
            await asyncio.sleep(5)
        srv = await asyncio.start_server(silent, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        await self.start_proxy(pools={"lobby": {"backends": ["127.0.0.1:%d" % port]}},
                               health_check={"enabled": True, "interval": 5, "timeout": 0.3})
        self.assertFalse(self.proxy.pools["lobby"].backends[0].healthy)
        srv.close()

    async def test_garbage_reply_is_down(self):
        sb = await StatusBackend(garbage=True).start()
        await self.start_proxy(pools={"lobby": {"backends": [sb.addr]}}, health_check=self.HC)
        self.assertFalse(self.proxy.pools["lobby"].backends[0].healthy)
        await sb.stop()

    async def test_tcp_mode_and_off_mode(self):
        fb = await FakeBackend().start()
        await self.start_proxy(pools={"a": {"backends": [fb.addr], "check": "tcp"},
                                      "b": {"backends": ["127.0.0.1:9"], "check": "off"}},
                               default_pool="a", health_check=self.HC)
        self.assertTrue(self.proxy.pools["a"].backends[0].healthy)
        self.assertIsNone(self.proxy.pools["b"].backends[0].healthy)   # never checked
        await fb.stop()

    async def test_http_pool_defaults_to_tcp_check(self):
        fb = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [fb.addr], "check": "tcp"},
                                      "web": {"backends": [fb.addr]}}, http_pool="web")
        self.assertEqual(self.proxy.pools["web"].check, "tcp")
        self.assertEqual(self.proxy.pools["lobby"].check, "tcp")
        await fb.stop()

    async def test_health_check_sends_proxy_protocol_when_pool_needs_it(self):
        sb = await StatusBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [sb.addr], "proxy_protocol": True}}, health_check=self.HC)
        self.assertTrue(sb.saw_proxy_header)
        self.assertTrue(self.proxy.pools["lobby"].backends[0].healthy)
        await sb.stop()

    async def test_readyz_healthz_and_status_endpoints(self):
        live = await StatusBackend(online=3).start()
        await self.start_proxy(pools={"lobby": {"backends": [live.addr]}, "bedwars": {"backends": ["127.0.0.1:9"]}},
                               health_check=self.HC)
        ready = await self.http_get("/readyz")
        self.assertIn("503", ready)                                   # bedwars has nothing healthy
        self.assertEqual(json.loads(ready.split("\r\n\r\n", 1)[1])["healthy_backends"], {"lobby": 1, "bedwars": 0})
        self.assertIn("200", await self.http_get("/healthz"))          # the process itself is fine
        report = json.loads((await self.http_get("/status")).split("\r\n\r\n", 1)[1])
        lobby = report["pools"]["lobby"]["backends"][0]
        self.assertTrue(lobby["up"])
        self.assertEqual((lobby["players"], lobby["version"]), (3, "Paper 26.3"))
        self.assertFalse(report["pools"]["bedwars"]["backends"][0]["up"])
        self.assertEqual(report["players_online"], 0)
        await live.stop()

    async def test_readyz_is_ok_when_every_pool_has_a_backend(self):
        live = await StatusBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [live.addr]}}, health_check=self.HC)
        text = await self.http_get("/readyz")
        self.assertIn("200", text)
        self.assertIn('"ready": true', text)
        await live.stop()

    async def test_metrics_text_groups_each_metric_together(self):
        a, b = await StatusBackend().start(), await StatusBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [a.addr, b.addr]}}, health_check=self.HC)
        names = [l.split("{")[0].split(" ")[0] for l in (await self.http_get("/metrics")).splitlines()
                 if l and not l.startswith("#") and "mcedge_backend_" in l]
        seen = []
        for n in names:
            if not seen or seen[-1] != n:
                self.assertNotIn(n, seen, msg="metric lines are split apart: %s" % n)
                seen.append(n)
        await a.stop(); await b.stop()


class BlockListTests(ProxyTestCase):
    def test_is_blocked_matches_addresses_and_networks(self):
        p = mc.Proxy(make_cfg(blocked_ips=["203.0.113.0/24", "198.51.100.7", "2001:db8::/32"]))
        for blocked in ("203.0.113.1", "203.0.113.254", "198.51.100.7", "2001:db8:1::5"):
            self.assertTrue(p.is_blocked(blocked), blocked)
        for fine in ("203.0.114.1", "198.51.100.8", "2001:db9::1", "10.0.0.1", "not-an-ip"):
            self.assertFalse(p.is_blocked(fine), fine)

    async def test_blocked_client_is_dropped_before_anything_else(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}}, blocked_ips=["127.0.0.0/8"])
        r, w = await self.connect()
        w.write(handshake() + login_start())
        await w.drain()
        self.assertTrue(await closed_by_proxy(r))
        self.assertEqual(b.connections, 0)
        self.assertIn('mcedge_rejected_total{reason="blocked"} 1', await self.http_get("/metrics"))
        w.close()
        await b.stop()

    async def test_other_networks_are_not_affected(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}}, blocked_ips=["203.0.113.0/24"])
        r, w = await self.connect()
        w.write(handshake() + login_start())
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.readexactly(7), 3), b"WELCOME")
        w.close()
        await b.stop()


class ReloadTests(ProxyTestCase):
    async def login_tag(self, size=1):
        r, w = await self.connect()
        w.write(handshake() + login_start())
        await w.drain()
        tag = await asyncio.wait_for(r.readexactly(size), 3)
        return tag, r, w

    async def test_reload_changes_routing_and_keeps_players_connected(self):
        a, b = await FakeBackend(b"A").start(), await FakeBackend(b"B").start()
        await self.start_proxy(pools={"lobby": {"backends": [a.addr]}})
        tag, r, w = await self.login_tag()
        self.assertEqual(tag, b"A")
        self.proxy.reload(make_cfg(pools={"lobby": {"backends": [b.addr]}}))
        tag2, r2, w2 = await self.login_tag()
        self.assertEqual(tag2, b"B")                                  # new players follow the new config
        w.write(b"still-here")                                        # the old player is untouched
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.readexactly(10), 3), b"still-here")
        w.close(); w2.close()
        await a.stop(); await b.stop()

    async def test_reload_keeps_backend_state_for_unchanged_backends(self):
        a, b = await FakeBackend().start(), await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [a.addr]}})
        before = self.proxy.pools["lobby"].backends[0]
        before.active = 3
        self.proxy.reload(make_cfg(pools={"lobby": {"backends": [a.addr, b.addr]}}))
        after = self.proxy.pools["lobby"].backends
        self.assertIs(after[0], before)
        self.assertEqual(after[0].active, 3)
        self.assertEqual(after[1].active, 0)
        await a.stop(); await b.stop()

    async def test_reload_updates_routes_status_and_limits(self):
        a, b = await FakeBackend(b"A").start(), await FakeBackend(b"B").start()
        await self.start_proxy(pools={"lobby": {"backends": [a.addr]}, "other": {"backends": [b.addr]}})
        self.proxy.reload(make_cfg(pools={"lobby": {"backends": [a.addr]}, "other": {"backends": [b.addr]}},
                                   routes={"other.example.com": "other"}, status={"motd": "after reload"},
                                   max_connections_per_ip=1))
        r, w = await self.connect()
        w.write(handshake(host="other.example.com") + login_start())
        await w.drain()
        self.assertEqual(await asyncio.wait_for(r.readexactly(1), 3), b"B")
        r2, w2 = await self.connect()                                 # a second connection from this IP: over the new limit
        self.assertEqual(await asyncio.wait_for(r2.read(10), 3), b"")
        self.assertEqual(json.loads(self.proxy.status_json(47))["description"]["text"], "after reload")
        w.close(); w2.close()
        await a.stop(); await b.stop()

    async def test_reload_reports_settings_that_need_a_restart(self):
        await self.start_proxy()
        port_before = self.proxy.port
        ignored = self.proxy.reload(make_cfg(listen="127.0.0.1:45999", metrics_listen="127.0.0.1:45998",
                                             log={"stdout": False, "file": "/tmp/other.log"}))
        self.assertEqual(sorted(ignored), ["listen", "log.file/log.stdout", "metrics_listen"])
        self.assertEqual(self.proxy.port, port_before)
        self.assertEqual(self.proxy.cfg["listen"], "127.0.0.1:0")
        self.assertIsNone(self.proxy.cfg["log"]["file"])

    async def test_reload_can_start_and_stop_health_checks(self):
        sb = await StatusBackend(online=4).start()
        await self.start_proxy(pools={"lobby": {"backends": [sb.addr]}})
        self.assertIsNone(self.proxy._health)
        self.proxy.reload(make_cfg(pools={"lobby": {"backends": [sb.addr]}},
                                   health_check={"enabled": True, "interval": 0.2, "timeout": 1}))
        for _ in range(20):
            await asyncio.sleep(0.1)
            if self.proxy.pools["lobby"].backends[0].healthy:
                break
        self.assertTrue(self.proxy.pools["lobby"].backends[0].healthy)
        self.assertIsNotNone(self.proxy._health)
        self.proxy.reload(make_cfg(pools={"lobby": {"backends": [sb.addr]}}))
        self.assertIsNone(self.proxy._health)
        await sb.stop()

    async def test_reload_new_block_list_applies_to_new_connections(self):
        b = await FakeBackend().start()
        await self.start_proxy(pools={"lobby": {"backends": [b.addr]}})
        self.proxy.reload(make_cfg(pools={"lobby": {"backends": [b.addr]}}, blocked_ips=["127.0.0.1"]))
        r, w = await self.connect()
        w.write(handshake() + login_start())
        await w.drain()
        self.assertTrue(await closed_by_proxy(r))
        self.assertEqual(b.connections, 0)
        w.close()
        await b.stop()


import os as _os
import signal as _signal


@unittest.skipUnless(hasattr(_signal, "SIGHUP"), "needs SIGHUP (not available on Windows)")
class SighupEndToEndTest(unittest.TestCase):
    """Starts the real program, edits its config file and sends SIGHUP, like an admin would."""

    @staticmethod
    def free_port():
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    @staticmethod
    def motd(port):
        import socket
        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
            sock.sendall(handshake(state=1) + mc.mc_packet(mc.mc_varint(0)))
            buf = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    raise ConnectionError("closed")
                buf += chunk
                try:
                    length, pos = mc.parse_varint(buf, 0)
                except mc.ProtocolError:
                    continue
                if len(buf) >= pos + length:
                    break
            body = buf[pos:pos + length]
            pid, p = mc.parse_varint(body, 0)
            return json.loads(mc.parse_string(body, p, 40000)[0])["description"]["text"]

    def wait_for_motd(self, port, expected, seconds=5):
        import time
        deadline, last = time.time() + seconds, None
        while time.time() < deadline:
            try:
                last = self.motd(port)
                if last == expected:
                    return
            except OSError:
                pass
            time.sleep(0.1)
        self.fail("expected MOTD %r, last saw %r" % (expected, last))

    def test_sighup_reloads_and_a_typo_keeps_the_old_config(self):
        import subprocess, sys, tempfile
        port = self.free_port()
        path = _os.path.join(tempfile.mkdtemp(), "config.json")

        def write(text):
            with open(path, "w") as f:
                f.write(text)

        def config(motd):
            return json.dumps({"listen": "127.0.0.1:%d" % port, "metrics_listen": None,
                               "health_check": {"enabled": False}, "status": {"motd": motd},
                               "pools": {"lobby": {"backends": ["127.0.0.1:1"]}}})

        write(config("before"))
        here = _os.path.dirname(_os.path.abspath(__file__))
        proc = subprocess.Popen([sys.executable, _os.path.join(here, "mc_edge.py"), "-c", path],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            self.wait_for_motd(port, "before")
            write(config("after"))
            proc.send_signal(_signal.SIGHUP)
            self.wait_for_motd(port, "after")
            write("{ this is a typo")
            proc.send_signal(_signal.SIGHUP)
            import time
            time.sleep(0.5)
            self.assertIsNone(proc.poll(), "the proxy must survive a bad config")
            self.assertEqual(self.motd(port), "after")                # still the last good config
        finally:
            proc.terminate()
            out = proc.communicate(timeout=10)[0]
        events = [json.loads(l)["event"] for l in out.splitlines() if l.startswith("{")]
        self.assertEqual(events.count("reload"), 1)
        self.assertEqual(events.count("reload_failed"), 1)


class DocsTests(unittest.TestCase):
    def test_every_full_config_in_the_getting_started_guide_is_valid(self):
        import re
        here = _os.path.dirname(_os.path.abspath(__file__))
        text = open(_os.path.join(here, "GETTING-STARTED.md"), encoding="utf-8").read()
        blocks = re.findall(r"```json\n(.*?)```", text, re.S)
        full = [b for b in blocks if '"pools"' in b]
        self.assertGreaterEqual(len(full), 1)
        for block in full:
            mc.build_config(json.loads(block))

    def test_all_shipped_example_configs_are_valid(self):
        here = _os.path.dirname(_os.path.abspath(__file__))
        names = [n for n in _os.listdir(here) if n.startswith("config.") and n.endswith(".example.json")]
        self.assertGreaterEqual(len(names), 3)
        for n in names:
            mc.load_config(_os.path.join(here, n))


if __name__ == "__main__":
    unittest.main()
