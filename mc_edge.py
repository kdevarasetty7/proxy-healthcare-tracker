#!/usr/bin/env python3
"""
mc-edge: a minimal, dependency-free Minecraft Java edge proxy.

It sits in front of one or more Minecraft servers and, before forwarding any
traffic, it:

  * reads the handshake packet (protocol version, hostname, intent)
  * answers server-list pings itself ("local" status) or forwards them
  * reads the Login Start packet and logs the *claimed* player name
  * routes the connection to a pool of backends (lobbies) by hostname
  * rate-limits per IP, times out slow clients, and fails over between backends
  * writes JSON-lines logs and exposes Prometheus metrics

It does NOT decrypt traffic, verify accounts, or replace Velocity/BungeeCord.
Player names are logged as claimed by the client: Minecraft authentication
happens later, between the client and the backend, and is encrypted.

Python 3.10+, standard library only.
"""
import argparse
import asyncio
import base64
import collections
import copy
import ipaddress
import itertools
import json
import os
import re
import signal
import struct
import sys
import time

VERSION = "1.2.0"

MAX_HANDSHAKE_PACKET = 2048
MAX_LOGIN_PACKET = 16384
NAME_RE = re.compile(r"[A-Za-z0-9_]{1,16}")
PP2_SIGNATURE = b"\r\n\r\n\x00\r\nQUIT\n"
MAX_FAVICON_B64 = 24000  # the status JSON string is limited to 32767 characters

DEFAULTS = {
    "listen": "0.0.0.0:25565",
    "metrics_listen": "127.0.0.1:9100",
    "handshake_timeout": 5.0,
    "connect_timeout": 3.0,
    "idle_timeout": 120.0,
    "backend_cooldown": 10.0,
    "max_connections": 5000,
    "max_connections_per_ip": 5,
    "ipv6_limit_prefix": 64,
    "blocked_ips": [],
    "rate_limit": {"connections": 10, "per_seconds": 10.0},
    "proxy_protocol": False,
    "reject_unknown_hosts": False,
    "offline_message": "Server is offline. Please try again in a moment.",
    "default_pool": "lobby",
    "http_pool": None,
    "routes": {},
    "pools": {},
    "status": {
        "mode": "local",
        "motd": "A Minecraft Server",
        "max_players": 100,
        "version_name": "mc-edge",
        "favicon_file": None,
    },
    "log": {"stdout": True, "file": None, "status": False},
    "health_check": {"enabled": True, "interval": 10.0, "timeout": 2.0},
}
MERGED_SECTIONS = ("rate_limit", "status", "log", "health_check")


class ConfigError(Exception):
    pass


class ProtocolError(Exception):
    pass


class NoBackend(Exception):
    pass


# --------------------------------------------------------------------------
# Protocol helpers
# --------------------------------------------------------------------------

def mc_varint(n):
    out = bytearray()
    n &= 0xFFFFFFFF
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def mc_string(s):
    b = s.encode("utf-8")
    return mc_varint(len(b)) + b


def mc_packet(body):
    return mc_varint(len(body)) + body


def parse_varint(buf, pos):
    result = 0
    for i in range(5):
        if pos >= len(buf):
            raise ProtocolError("truncated varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << (7 * i)
        if not b & 0x80:
            if result >= 1 << 31:
                result -= 1 << 32
            return result, pos
    raise ProtocolError("varint too long")


def parse_string(buf, pos, max_bytes):
    n, pos = parse_varint(buf, pos)
    if n < 0 or n > max_bytes or pos + n > len(buf):
        raise ProtocolError("bad string length")
    try:
        return buf[pos:pos + n].decode("utf-8"), pos + n
    except UnicodeDecodeError:
        raise ProtocolError("string is not utf-8") from None


def mc_string_value(buf, pos):
    return parse_string(buf, pos, 40000)[0]


class Handshake:
    __slots__ = ("protocol", "host", "port", "next_state")

    def __init__(self, protocol, host, port, next_state):
        self.protocol = protocol
        self.host = host
        self.port = port
        self.next_state = next_state


def parse_handshake(body):
    pid, pos = parse_varint(body, 0)
    if pid != 0:
        raise ProtocolError("first packet is not a handshake")
    protocol, pos = parse_varint(body, pos)
    host, pos = parse_string(body, pos, 1024)
    if pos + 2 > len(body):
        raise ProtocolError("truncated handshake")
    port = struct.unpack_from(">H", body, pos)[0]
    pos += 2
    next_state, pos = parse_varint(body, pos)
    return Handshake(protocol, host, port, next_state)


def normalize_host(host):
    # Forge appends "\0FML\0" etc. to the hostname; some clients add a trailing dot.
    return host.split("\x00")[0].rstrip(".").lower()


def norm_ip(s):
    try:
        a = ipaddress.ip_address(s.split("%")[0])
    except ValueError:
        return s
    if a.version == 6 and a.ipv4_mapped:
        return str(a.ipv4_mapped)
    return str(a)


def client_key(ip, ipv6_prefix=64):
    """The key used for per-client limits. IPv6 clients are grouped by network (a /64 by
    default), so one person with a whole block of addresses cannot dodge the limits."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if a.version == 6:
        return str(ipaddress.ip_network((a, ipv6_prefix), strict=False))
    return ip


def proxy_protocol_v2(src, sport, dst, dport):
    """PROXY protocol v2 header so backends can see the real client address."""
    try:
        a, b = ipaddress.ip_address(src), ipaddress.ip_address(dst)
    except ValueError:
        a = b = None
    if a is not None and a.version == 4 and b.version == 4:
        return (PP2_SIGNATURE + bytes([0x21, 0x11]) + struct.pack(">H", 12)
                + a.packed + b.packed + struct.pack(">HH", sport, dport))
    if a is not None and a.version == 6 and b.version == 6:
        return (PP2_SIGNATURE + bytes([0x21, 0x21]) + struct.pack(">H", 36)
                + a.packed + b.packed + struct.pack(">HH", sport, dport))
    return PP2_SIGNATURE + bytes([0x21, 0x00]) + struct.pack(">H", 0)


class Prefixed:
    """A reader that first returns bytes we already consumed, then the real stream."""

    def __init__(self, reader, prefix=b""):
        self._r = reader
        self._buf = bytearray(prefix)

    async def readexactly(self, n):
        if not self._buf:
            return await self._r.readexactly(n)
        take = bytes(self._buf[:n])
        del self._buf[:n]
        if len(take) < n:
            take += await self._r.readexactly(n - len(take))
        return take

    async def read(self, n=-1):
        if self._buf:
            take = bytes(self._buf) if n < 0 else bytes(self._buf[:n])
            del self._buf[:len(take)]
            return take
        return await self._r.read(n)


async def read_packet(reader, max_len):
    """Read one length-prefixed packet. Returns (raw_bytes, body)."""
    raw = bytearray()
    length = 0
    for i in range(3):
        b = (await reader.readexactly(1))[0]
        raw.append(b)
        length |= (b & 0x7F) << (7 * i)
        if not b & 0x80:
            break
    else:
        raise ProtocolError("packet length varint too long")
    if length < 1 or length > max_len:
        raise ProtocolError("bad packet length %d" % length)
    body = await reader.readexactly(length)
    return bytes(raw) + body, body


async def close_writer(w):
    try:
        w.close()
        await asyncio.wait_for(w.wait_closed(), 2)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def parse_addr(value, what):
    if not isinstance(value, str) or ":" not in value:
        raise ConfigError("%s: expected host:port, got %r" % (what, value))
    host, _, port = value.rpartition(":")
    host = host.strip("[]")
    try:
        port = int(port)
    except ValueError:
        raise ConfigError("%s: bad port in %r" % (what, value)) from None
    if not 0 <= port <= 65535:
        raise ConfigError("%s: port out of range in %r" % (what, value)) from None
    return host, port


def build_config(user):
    if not isinstance(user, dict):
        raise ConfigError("config must be a JSON object")
    cfg = copy.deepcopy(DEFAULTS)
    for key, value in user.items():
        if key.startswith("_"):
            continue  # "_comment" and friends
        if key not in DEFAULTS:
            raise ConfigError("unknown setting: %s" % key)
        if key in MERGED_SECTIONS:
            if not isinstance(value, dict):
                raise ConfigError("%s must be an object" % key)
            for sub in value:
                if sub.startswith("_"):
                    continue
                if sub not in DEFAULTS[key]:
                    raise ConfigError("unknown setting: %s.%s" % (key, sub))
                cfg[key][sub] = value[sub]
        else:
            cfg[key] = value

    def num(name, value, minimum, allow_zero=False):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError("%s must be a number" % name)
        if value < minimum or (value == 0 and not allow_zero):
            raise ConfigError("%s must be greater than %s" % (name, minimum))

    for name in ("handshake_timeout", "connect_timeout", "idle_timeout"):
        num(name, cfg[name], 0)
    num("backend_cooldown", cfg["backend_cooldown"], 0, allow_zero=True)
    num("max_connections", cfg["max_connections"], 0)
    num("max_connections_per_ip", cfg["max_connections_per_ip"], 0)
    pref = cfg["ipv6_limit_prefix"]
    if isinstance(pref, bool) or not isinstance(pref, int) or not 1 <= pref <= 128:
        raise ConfigError("ipv6_limit_prefix must be a whole number from 1 to 128")
    num("rate_limit.connections", cfg["rate_limit"]["connections"], 0)
    num("rate_limit.per_seconds", cfg["rate_limit"]["per_seconds"], 0)
    num("status.max_players", cfg["status"]["max_players"], 0, allow_zero=True)

    hc = cfg["health_check"]
    if not isinstance(hc["enabled"], bool):
        raise ConfigError("health_check.enabled must be true or false")
    num("health_check.interval", hc["interval"], 0)
    num("health_check.timeout", hc["timeout"], 0)

    if not isinstance(cfg["blocked_ips"], list):
        raise ConfigError("blocked_ips must be a list of IP addresses or networks")
    for entry in cfg["blocked_ips"]:
        try:
            ipaddress.ip_network(entry, strict=False)
        except (ValueError, TypeError):
            raise ConfigError("blocked_ips: %r is not an IP address or network (like 203.0.113.0/24)" % (entry,)) from None

    parse_addr(cfg["listen"], "listen")
    if cfg["metrics_listen"]:
        parse_addr(cfg["metrics_listen"], "metrics_listen")
    if cfg["status"]["mode"] not in ("local", "passthrough"):
        raise ConfigError('status.mode must be "local" or "passthrough"')

    pools = cfg["pools"]
    if not isinstance(pools, dict) or not pools:
        raise ConfigError("pools must contain at least one pool")
    for name, pool in pools.items():
        if not isinstance(pool, dict):
            raise ConfigError("pool %s must be an object" % name)
        for sub in pool:
            if sub not in ("backends", "strategy", "proxy_protocol", "check") and not sub.startswith("_"):
                raise ConfigError("unknown setting: pools.%s.%s" % (name, sub))
        backends = pool.get("backends")
        if not isinstance(backends, list) or not backends:
            raise ConfigError("pool %s needs a non-empty backends list" % name)
        for b in backends:
            host, port = parse_addr(b, "pool %s backend" % name)
            if port == 0:
                raise ConfigError("pool %s: backend port cannot be 0" % name)
        if pool.get("check", "status") not in ("status", "tcp", "off"):
            raise ConfigError("pool %s: check must be status, tcp or off" % name)
        if pool.get("strategy", "least_connections") not in ("least_connections", "round_robin", "first"):
            raise ConfigError("pool %s: strategy must be least_connections, round_robin or first" % name)
    if cfg["default_pool"] not in pools:
        raise ConfigError("default_pool %r is not defined in pools" % cfg["default_pool"])
    if cfg["http_pool"] is not None and cfg["http_pool"] not in pools:
        raise ConfigError("http_pool %r is not defined in pools" % cfg["http_pool"])
    if not isinstance(cfg["routes"], dict):
        raise ConfigError("routes must be an object")
    for host, pool in cfg["routes"].items():
        if host.startswith("_"):
            continue
        if pool not in pools:
            raise ConfigError("route %r points to unknown pool %r" % (host, pool))
    fav = cfg["status"]["favicon_file"]
    if fav:
        if not os.path.isfile(fav):
            raise ConfigError("status.favicon_file not found: %s" % fav)
        with open(fav, "rb") as f:
            favicon_b64 = base64.b64encode(f.read())
        if len(favicon_b64) > MAX_FAVICON_B64:
            raise ConfigError("status.favicon_file is too large (use a 64x64 PNG)")
    return cfg


def load_config(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            user = json.load(f)
    except FileNotFoundError:
        raise ConfigError("config file %s not found. Copy config.example.json to config.json first." % path) from None
    except json.JSONDecodeError as e:
        raise ConfigError("%s is not valid JSON: %s" % (path, e)) from None
    return build_config(user)


# --------------------------------------------------------------------------
# Metrics and logging
# --------------------------------------------------------------------------

def _esc(v):
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(items):
    if not items:
        return ""
    return "{" + ",".join('%s="%s"' % (k, _esc(v)) for k, v in items) + "}"


class Metrics:
    """Counters only carry labels that come from the config (never from clients),
    so a hostile client cannot make the label set grow without bound."""

    def __init__(self):
        self.counters = collections.defaultdict(int)

    def inc(self, name, value=1, **labels):
        self.counters[(name, tuple(sorted(labels.items())))] += int(value)

    def render(self, gauges):
        lines = ["# TYPE mcedge_info gauge", 'mcedge_info{version="%s"} 1' % VERSION]
        seen = set()
        for (name, labels), value in sorted(self.counters.items()):
            if name not in seen:
                lines.append("# TYPE %s counter" % name)
                seen.add(name)
            lines.append("%s%s %d" % (name, _labels(labels), value))
        seen = set()
        for name, labels, value in gauges:
            if name not in seen:
                lines.append("# TYPE %s gauge" % name)
                seen.add(name)
            lines.append("%s%s %s" % (name, _labels(sorted(labels.items())), value))
        return "\n".join(lines) + "\n"


class Log:
    def __init__(self, cfg):
        self.stdout = cfg["stdout"]
        self.file = open(cfg["file"], "a", buffering=1, encoding="utf-8") if cfg["file"] else None
        self.status = cfg["status"]

    def event(self, event, **fields):
        rec = {"ts": round(time.time(), 3), "event": event}
        rec.update(fields)
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        try:
            if self.stdout:
                print(line, flush=True)
            if self.file:
                self.file.write(line + "\n")
        except (OSError, ValueError):
            pass

    def close(self):
        if self.file:
            self.file.close()


# --------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------

class Backend:
    def __init__(self, addr):
        self.host, self.port = parse_addr(addr, "backend")
        self.label = "%s:%d" % (self.host, self.port)
        self.down_until = 0.0
        self.active = 0
        self.healthy = None      # None until the first health check has run
        self.latency = None      # seconds, from the last health check
        self.players = None      # online players the backend reported
        self.version = None      # version name the backend reported
        self.last_check = None


class Pool:
    def __init__(self, name, cfg, default_pp, default_check):
        self.name = name
        self.check = cfg.get("check", default_check)
        self.strategy = cfg.get("strategy", "least_connections")
        self.proxy_protocol = bool(cfg.get("proxy_protocol", default_pp))
        self.backends = [Backend(a) for a in cfg["backends"]]
        self._rr = itertools.count()

    def order(self, now):
        up = [b for b in self.backends if b.down_until <= now]
        down = [b for b in self.backends if b.down_until > now]
        if self.strategy == "least_connections":
            up.sort(key=lambda b: b.active)
        elif self.strategy == "round_robin" and up:
            n = next(self._rr) % len(up)
            up = up[n:] + up[:n]
        return up + down  # backends marked down are tried last, never skipped


# --------------------------------------------------------------------------
# The proxy
# --------------------------------------------------------------------------

class Proxy:
    def __init__(self, cfg):
        self.cfg = cfg
        self.metrics = Metrics()
        self.log = Log(cfg["log"])
        self.pools, self.routes, self.wildcards, self.favicon, self.blocked = {}, {}, [], None, []
        self._load_dynamic()
        self.connections = 0
        self.players = 0
        self.per_ip = collections.Counter()
        self.recent = collections.defaultdict(collections.deque)
        self._rej_t0 = 0.0
        self._rej_n = 0
        self.server = None
        self.metrics_server = None
        self._sweeper = None
        self._health = None
        self.started = time.time()

    def _load_dynamic(self, old=None):
        """Build everything a reload can change: pools, routes, favicon and the block list.
        `old` maps (pool, backend) to existing Backend objects so a reload keeps their
        health state and connection counts instead of resetting them."""
        cfg, old = self.cfg, old or {}
        pools = {}
        for n, p in cfg["pools"].items():
            pool = Pool(n, p, cfg["proxy_protocol"], "tcp" if n == cfg["http_pool"] else "status")
            for i, b in enumerate(pool.backends):
                if (n, b.label) in old:
                    pool.backends[i] = old[(n, b.label)]
            pools[n] = pool
        routes, wildcards = {}, []
        for host, pool in cfg["routes"].items():
            if host.startswith("_"):
                continue
            host = host.lower().rstrip(".")
            if host.startswith("*."):
                wildcards.append((host[1:], pool))
            else:
                routes[host] = pool
        favicon = None
        if cfg["status"]["favicon_file"]:
            with open(cfg["status"]["favicon_file"], "rb") as f:
                favicon = "data:image/png;base64," + base64.b64encode(f.read()).decode()
        self.pools, self.routes, self.wildcards, self.favicon = pools, routes, wildcards, favicon
        self.blocked = [ipaddress.ip_network(x, strict=False) for x in cfg["blocked_ips"]]

    def reload(self, new_cfg):
        """Apply a new config without dropping anyone. Returns the settings that could not be
        applied live (they need a restart). Players already connected are not affected."""
        old = {(n, b.label): b for n, p in self.pools.items() for b in p.backends}
        ignored = [k for k in ("listen", "metrics_listen") if new_cfg[k] != self.cfg[k]]
        if (new_cfg["log"]["file"], new_cfg["log"]["stdout"]) != (self.cfg["log"]["file"], self.cfg["log"]["stdout"]):
            ignored.append("log.file/log.stdout")
        new_cfg["listen"], new_cfg["metrics_listen"] = self.cfg["listen"], self.cfg["metrics_listen"]
        new_cfg["log"]["file"], new_cfg["log"]["stdout"] = self.cfg["log"]["file"], self.cfg["log"]["stdout"]
        self.cfg = new_cfg
        self.log.status = new_cfg["log"]["status"]
        self._load_dynamic(old)
        if new_cfg["health_check"]["enabled"]:
            if self._health is None:
                self._health = asyncio.ensure_future(self._health_loop())
            asyncio.ensure_future(self._check_all())   # check new backends straight away
        elif self._health is not None:
            self._health.cancel()
            self._health = None
        return ignored

    def is_blocked(self, ip):
        if not self.blocked:
            return False
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(addr in net for net in self.blocked)

    # -- lifecycle ---------------------------------------------------------

    async def start(self):
        host, port = parse_addr(self.cfg["listen"], "listen")
        self.server = await asyncio.start_server(self.handle, host or None, port, backlog=512)
        if self.cfg["metrics_listen"]:
            mh, mp = parse_addr(self.cfg["metrics_listen"], "metrics_listen")
            self.metrics_server = await asyncio.start_server(self.handle_metrics, mh or None, mp)
        self._sweeper = asyncio.ensure_future(self._sweep())
        hc = self.cfg["health_check"]
        if hc["enabled"]:
            try:  # know the real state of every backend before taking players
                await asyncio.wait_for(self._check_all(), hc["timeout"] + 1)
            except Exception:
                pass
            self._health = asyncio.ensure_future(self._health_loop())

    @property
    def port(self):
        return self.server.sockets[0].getsockname()[1]

    @property
    def metrics_port(self):
        return self.metrics_server.sockets[0].getsockname()[1] if self.metrics_server else None

    async def close(self):
        for task in (self._sweeper, self._health):
            if task:
                task.cancel()
        for s in (self.server, self.metrics_server):
            if s:
                s.close()
        for s in (self.server, self.metrics_server):
            if s:
                try:
                    await asyncio.wait_for(s.wait_closed(), 2)
                except Exception:
                    pass
        self.log.close()

    async def _sweep(self):
        while True:
            await asyncio.sleep(30)
            cutoff = time.monotonic() - self.cfg["rate_limit"]["per_seconds"]
            for ip in list(self.recent):
                dq = self.recent[ip]
                while dq and dq[0] < cutoff:
                    dq.popleft()
                if not dq:
                    del self.recent[ip]

    # -- active health checks ----------------------------------------------

    async def _health_loop(self):
        while True:
            await asyncio.sleep(self.cfg["health_check"]["interval"])
            try:
                await self._check_all()
            except Exception as e:
                self.log.event("error", where="health_check", error=repr(e))

    async def _check_all(self):
        jobs = [self._check(p, b) for p in self.pools.values() if p.check != "off" for b in p.backends]
        await asyncio.gather(*jobs, return_exceptions=True)

    async def _check(self, pool, b):
        """Connect to one backend. In "status" mode also ask it for its server-list status."""
        timeout = self.cfg["health_check"]["timeout"]
        t0 = time.monotonic()
        ok, players, version, error = False, None, None, None
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(b.host, b.port), timeout)
            try:
                if pool.proxy_protocol:
                    w.write(proxy_protocol_v2("127.0.0.1", 0, "127.0.0.1", 0))
                if pool.check == "status":
                    w.write(mc_packet(mc_varint(0) + mc_varint(-1) + mc_string("mc-edge-healthcheck")
                                      + struct.pack(">H", b.port) + mc_varint(1))
                            + mc_packet(mc_varint(0)))
                    await w.drain()
                    _, body = await asyncio.wait_for(read_packet(r, 40000), timeout)
                    pid, pos = parse_varint(body, 0)
                    if pid != 0:
                        raise ProtocolError("unexpected reply")
                    data = json.loads(mc_string_value(body, pos))
                    if not isinstance(data, dict):
                        raise ProtocolError("status is not an object")
                    players = (data.get("players") or {}).get("online")
                    version = (data.get("version") or {}).get("name")
                ok = True
            finally:
                await close_writer(w)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ProtocolError, ValueError) as e:
            error = type(e).__name__
        now = time.monotonic()
        previous = b.healthy
        b.healthy, b.last_check, b.latency = ok, now, now - t0
        self.metrics.inc("mcedge_health_checks_total", result="ok" if ok else "fail", pool=pool.name)
        if ok:
            b.down_until = 0.0
            b.players = players if isinstance(players, int) else None
            b.version = version if isinstance(version, str) else None
            if previous is False:
                self.log.event("backend_up", backend=b.label, pool=pool.name, source="health_check")
        else:
            b.down_until = now + self.cfg["backend_cooldown"]
            b.players = b.version = None
            if previous is not False:
                self.log.event("backend_down", backend=b.label, pool=pool.name, source="health_check", error=error)

    def readiness(self):
        now = time.monotonic()
        healthy = {n: sum(1 for b in p.backends if b.down_until <= now) for n, p in self.pools.items()}
        ready = all(v > 0 for v in healthy.values())
        return ready, {"ready": ready, "healthy_backends": healthy}

    def status_report(self):
        now = time.monotonic()
        pools = {}
        for n, p in self.pools.items():
            pools[n] = {"strategy": p.strategy, "check": p.check, "backends": [{
                "address": b.label,
                "up": b.down_until <= now,
                "active": b.active,
                "latency_ms": None if b.latency is None else round(b.latency * 1000, 1),
                "players": b.players,
                "version": b.version,
                "checked_seconds_ago": None if b.last_check is None else round(now - b.last_check, 1),
            } for b in p.backends]}
        return {"version": VERSION, "uptime_seconds": int(time.time() - self.started),
                "connections": self.connections, "players_online": self.players, "pools": pools}

    # -- admission ---------------------------------------------------------

    def admit(self, ip):
        if self.connections >= self.cfg["max_connections"]:
            return "server_full"
        if self.per_ip[ip] >= self.cfg["max_connections_per_ip"]:
            return "too_many_connections"
        now = time.monotonic()
        rl = self.cfg["rate_limit"]
        dq = self.recent[ip]
        while dq and dq[0] < now - rl["per_seconds"]:
            dq.popleft()
        if len(dq) >= rl["connections"]:
            return "rate_limited"
        dq.append(now)
        return None

    def reject(self, ip, reason, **extra):
        self.metrics.inc("mcedge_rejected_total", reason=reason)
        now = time.monotonic()
        if now - self._rej_t0 >= 1.0:
            self._rej_t0, self._rej_n = now, 0
        self._rej_n += 1
        if self._rej_n <= 20:
            self.log.event("reject", ip=ip, reason=reason, **extra)
        elif self._rej_n == 21:
            self.log.event("reject_log_throttled")

    # -- routing -----------------------------------------------------------

    def resolve(self, host):
        name = self.routes.get(host)
        if name is None:
            for suffix, pool in self.wildcards:
                if host.endswith(suffix):
                    name = pool
                    break
        if name is None:
            if self.cfg["reject_unknown_hosts"]:
                return None
            name = self.cfg["default_pool"]
        return self.pools[name]

    async def connect(self, pool):
        for b in pool.order(time.monotonic()):
            try:
                r, w = await asyncio.wait_for(asyncio.open_connection(b.host, b.port),
                                              self.cfg["connect_timeout"])
            except (OSError, asyncio.TimeoutError) as e:
                b.down_until = time.monotonic() + self.cfg["backend_cooldown"]
                self.metrics.inc("mcedge_backend_failures_total", backend=b.label)
                self.log.event("backend_down", backend=b.label, pool=pool.name, error=type(e).__name__)
                continue
            b.down_until = 0.0
            return b, r, w
        raise NoBackend()

    # -- connection handling -----------------------------------------------

    async def handle(self, reader, writer):
        peer = writer.get_extra_info("peername") or ("?", 0)
        ip = norm_ip(peer[0])
        if self.is_blocked(ip):
            self.reject(ip, "blocked")
            await close_writer(writer)
            return
        key = client_key(ip, self.cfg["ipv6_limit_prefix"])  # what the limits count, not the log
        reason = self.admit(key)
        if reason:
            self.reject(ip, reason)
            await close_writer(writer)
            return
        self.connections += 1
        self.per_ip[key] += 1
        self.metrics.inc("mcedge_connections_total")
        try:
            await self.session(reader, writer, ip, peer)
        except asyncio.TimeoutError:
            self.metrics.inc("mcedge_dropped_total", reason="timeout")
        except ProtocolError as e:
            self.reject(ip, "bad_packet", detail=str(e))
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            self.metrics.inc("mcedge_dropped_total", reason="disconnected")
        except Exception as e:  # never let one connection take the proxy down
            self.metrics.inc("mcedge_dropped_total", reason="internal_error")
            self.log.event("error", ip=ip, error=repr(e))
        finally:
            self.connections -= 1
            self.per_ip[key] -= 1
            if self.per_ip[key] <= 0:
                del self.per_ip[key]
            await close_writer(writer)

    async def session(self, reader, writer, ip, peer):
        t = self.cfg["handshake_timeout"]
        b0 = await asyncio.wait_for(reader.readexactly(1), t)
        prefix = b0
        if b0 == b"G":
            # A real handshake can start with length 71 ("G"), but its next byte is the
            # packet id 0x00, never "E". "GE" therefore means an HTTP "GET" (Eaglercraft/web).
            b1 = await asyncio.wait_for(reader.readexactly(1), t)
            if b1 == b"E":
                await self.http(reader, writer, ip, peer)
                return
            prefix = b0 + b1
        reader = Prefixed(reader, prefix)
        hs_raw, hs_body = await asyncio.wait_for(read_packet(reader, MAX_HANDSHAKE_PACKET), t)
        hs = parse_handshake(hs_body)
        host = normalize_host(hs.host)
        if hs.next_state == 1:
            await self.status(reader, writer, hs_raw, hs, host, ip, peer)
        elif hs.next_state in (2, 3):  # 2 = login, 3 = transfer (1.20.5+)
            await self.login(reader, writer, hs_raw, hs, host, ip, peer)
        else:
            raise ProtocolError("bad next_state %d" % hs.next_state)

    async def http(self, reader, writer, ip, peer):
        name = self.cfg["http_pool"]
        if name is None:
            raise ProtocolError("HTTP request but http_pool is not set")
        pool = self.pools[name]
        self.metrics.inc("mcedge_http_total", pool=pool.name)
        try:
            await self.forward(reader, writer, pool, b"GE", peer)
        except NoBackend:
            self.metrics.inc("mcedge_rejected_total", reason="no_backend")

    async def status(self, reader, writer, hs_raw, hs, host, ip, peer):
        if self.cfg["status"]["mode"] == "passthrough":
            pool = self.resolve(host)
            if pool is None:
                self.reject(ip, "unknown_host")
                return
            self.metrics.inc("mcedge_status_total", mode="passthrough", pool=pool.name)
            try:
                await self.forward(reader, writer, pool, hs_raw, peer)
            except NoBackend:
                self.metrics.inc("mcedge_rejected_total", reason="no_backend")
            return
        self.metrics.inc("mcedge_status_total", mode="local", pool="-")
        if self.log.status:
            self.log.event("status", ip=ip, host=host, protocol=hs.protocol)
        t = self.cfg["handshake_timeout"]
        for _ in range(3):
            _, body = await asyncio.wait_for(read_packet(reader, 64), t)
            pid, pos = parse_varint(body, 0)
            if pid == 0:  # Status Request
                writer.write(mc_packet(mc_varint(0) + mc_string(self.status_json(hs.protocol))))
                await writer.drain()
            elif pid == 1:  # Ping: echo the payload and finish
                writer.write(mc_packet(mc_varint(1) + body[pos:pos + 8]))
                await writer.drain()
                return
            else:
                raise ProtocolError("unexpected status packet %d" % pid)

    def status_json(self, protocol):
        s = self.cfg["status"]
        d = {
            "version": {"name": s["version_name"], "protocol": protocol},
            "players": {"max": s["max_players"], "online": self.players, "sample": []},
            "description": {"text": s["motd"]},
        }
        if self.favicon:
            d["favicon"] = self.favicon
        return json.dumps(d, separators=(",", ":"))

    async def login(self, reader, writer, hs_raw, hs, host, ip, peer):
        raw, body = await asyncio.wait_for(read_packet(reader, MAX_LOGIN_PACKET),
                                           self.cfg["handshake_timeout"])
        pid, pos = parse_varint(body, 0)
        if pid != 0:
            raise ProtocolError("expected Login Start")
        name, _ = parse_string(body, pos, 64)
        if not NAME_RE.fullmatch(name):
            self.reject(ip, "invalid_name")
            return
        pool = self.resolve(host)
        if pool is None:
            self.reject(ip, "unknown_host", host=host)
            return
        started = time.monotonic()

        def connected(backend):
            self.metrics.inc("mcedge_logins_total", pool=pool.name)
            self.log.event("login", ip=ip, name=name, host=host, protocol=hs.protocol,
                           pool=pool.name, backend=backend.label)

        try:
            backend, counts = await self.forward(reader, writer, pool, hs_raw + raw, peer,
                                                 on_connect=connected, player=True)
        except NoBackend:
            self.reject(ip, "no_backend", pool=pool.name, name=name)
            msg = json.dumps({"text": self.cfg["offline_message"]})
            try:
                writer.write(mc_packet(mc_varint(0) + mc_string(msg)))  # Login Disconnect
                await writer.drain()
            except (ConnectionError, OSError):
                pass
            return
        self.log.event("disconnect", ip=ip, name=name, pool=pool.name, backend=backend.label,
                       seconds=round(time.monotonic() - started, 1),
                       bytes_in=counts[0], bytes_out=counts[1])

    async def forward(self, reader, writer, pool, prelude, peer, on_connect=None, player=False):
        """Connect to a backend, send the already-read bytes, then pipe both ways."""
        backend, br, bw = await self.connect(pool)
        counts = [0, 0]
        backend.active += 1
        if player:
            self.players += 1
        try:
            if pool.proxy_protocol:
                sock = writer.get_extra_info("sockname") or ("0.0.0.0", 0)
                bw.write(proxy_protocol_v2(norm_ip(peer[0]), peer[1], norm_ip(sock[0]), sock[1]))
            bw.write(prelude)
            await bw.drain()
            if on_connect:
                on_connect(backend)
            await self.pipe(reader, writer, br, bw, counts)
        finally:
            backend.active -= 1
            if player:
                self.players -= 1
            self.metrics.inc("mcedge_bytes_total", counts[0], direction="client_to_backend", pool=pool.name)
            self.metrics.inc("mcedge_bytes_total", counts[1], direction="backend_to_client", pool=pool.name)
            await close_writer(bw)
        return backend, counts

    async def pipe(self, cr, cw, br, bw, counts):
        idle = self.cfg["idle_timeout"]

        async def pump(src, dst, idx):
            try:
                while True:
                    data = await asyncio.wait_for(src.read(65536), idle)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
                    counts[idx] += len(data)
            except (asyncio.TimeoutError, ConnectionError, OSError):
                pass

        tasks = [asyncio.ensure_future(pump(cr, bw, 0)), asyncio.ensure_future(pump(br, cw, 1))]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    # -- metrics endpoint --------------------------------------------------

    async def handle_metrics(self, reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), 5)
            for _ in range(100):  # skip headers
                h = await asyncio.wait_for(reader.readline(), 5)
                if h in (b"\r\n", b"\n", b""):
                    break
            parts = line.split()
            path = parts[1] if len(parts) > 1 else b"/"
            ctype = b"text/plain; version=0.0.4"
            if path == b"/metrics":
                body, status = self.render_metrics().encode(), b"200 OK"
            elif path == b"/healthz":      # liveness: the proxy process is running
                body, status = b"ok\n", b"200 OK"
            elif path == b"/readyz":       # readiness: every pool has at least one healthy backend
                ready, report = self.readiness()
                body = (json.dumps(report) + "\n").encode()
                status = b"200 OK" if ready else b"503 Service Unavailable"
                ctype = b"application/json"
            elif path == b"/status":
                body = (json.dumps(self.status_report(), indent=2) + "\n").encode()
                status, ctype = b"200 OK", b"application/json"
            else:
                body, status = b"not found\n", b"404 Not Found"
            writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Type: " + ctype + b"\r\n"
                         b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError, OSError):
            pass
        finally:
            await close_writer(writer)

    def render_metrics(self):
        gauges = [("mcedge_active_connections", {}, self.connections),
                  ("mcedge_players_online", {}, self.players)]
        now = time.monotonic()
        for pool in self.pools.values():
            for b in pool.backends:
                gauges.append(("mcedge_backend_active", {"pool": pool.name, "backend": b.label}, b.active))
                gauges.append(("mcedge_backend_up", {"pool": pool.name, "backend": b.label},
                               0 if b.down_until > now else 1))
                if b.latency is not None:
                    gauges.append(("mcedge_backend_latency_seconds", {"pool": pool.name, "backend": b.label},
                                   round(b.latency, 4)))
                if b.players is not None:
                    gauges.append(("mcedge_backend_players", {"pool": pool.name, "backend": b.label}, b.players))
        gauges.sort(key=lambda g: g[0])  # the text format wants each metric's lines together
        return self.metrics.render(gauges)


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

async def run(cfg, config_path=None):
    proxy = Proxy(cfg)
    await proxy.start()
    proxy.log.event("start", version=VERSION, listen=cfg["listen"], metrics=cfg["metrics_listen"],
                    pools=list(cfg["pools"]))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass  # Windows

    def reload_from_file():
        try:
            new_cfg = load_config(config_path)
        except ConfigError as e:      # a typo must never take the proxy down: keep the old config
            proxy.log.event("reload_failed", error=str(e))
            return
        try:
            ignored = proxy.reload(new_cfg)
        except Exception as e:
            proxy.log.event("reload_failed", error=repr(e))
            return
        proxy.log.event("reload", pools=list(new_cfg["pools"]), needs_restart=ignored)

    if config_path and hasattr(signal, "SIGHUP"):
        try:
            loop.add_signal_handler(signal.SIGHUP, reload_from_file)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await stop.wait()
    finally:
        proxy.log.event("stop")
        await proxy.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="mc-edge: minimal Minecraft handshake-aware proxy")
    ap.add_argument("-c", "--config", default="config.json", help="path to config (default: config.json)")
    ap.add_argument("--check", action="store_true", help="validate the config and exit")
    ap.add_argument("--version", action="version", version="mc-edge " + VERSION)
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print("Config error: %s" % e, file=sys.stderr)
        return 2
    if args.check:
        print("Config OK")
        return 0
    try:
        asyncio.run(run(cfg, args.config))
    except OSError as e:
        print("Could not start: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
