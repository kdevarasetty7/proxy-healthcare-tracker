# proxy-healthcare-tracker (not beta-tested yet)

[![tests](https://github.com/kdevarasetty7/proxy-healthcare-tracker/actions/workflows/tests.yml/badge.svg)](https://github.com/kdevarasetty7/proxy-healthcare-tracker/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.10%2B-blue)
![dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)
![license](https://img.shields.io/badge/license-GPL--3.0-blue)

A small Minecraft Java **edge proxy** in one Python file. It sits in front of your servers, reads the first packets of every connection, and uses them to route players, answer server-list pings, log who connects, and expose metrics, before any real traffic is forwarded.

The program itself is named **mc-edge**: that is the name you will see in its logs and metrics (`mcedge_...`).

- **Zero dependencies.** Python 3.10 or newer, standard library only. One file: `mc_edge.py`. (CI runs 3.10 to 3.13.)
- **Handshake-aware routing.** Send `play.example.com` to your lobbies and `bedwars.example.com` to another pool, with `*.wildcards` and a default pool.
- **Lobby pools.** `least_connections`, `round_robin` or `first` (failover order). A backend that refuses connections is skipped for a cooldown, and players are told "server is offline" instead of a timeout.
- **Server-list pings answered locally.** Your MOTD, a live player count, a favicon. The backend never sees ping traffic. Or forward pings to the backend instead.
- **Logs who connects.** JSON lines with IP, claimed player name, hostname, client protocol, pool and backend.
- **Active health checks.** Every backend is pinged on a timer, so a crashed or hung server is noticed and skipped *before* a player hits it, and you can alert on it.
- **Change settings without restarting.** Edit the config and send a reload signal: nobody is disconnected, and a typo keeps the old settings.
- **IP block list** for known bad addresses or whole networks.
- **Monitoring endpoints.** Prometheus `/metrics`, `/healthz` (liveness), `/readyz` (readiness) and a JSON `/status` summary. An example alert rules file is included.
- **Basic protection.** Per-IP connection cap, per-IP rate limit, handshake and idle timeouts, packet size limits, name sanity check, and a global connection cap.
- **Real client IPs for backends** via PROXY protocol v2 (optional, per pool).

**New here?** Read [`GETTING-STARTED.md`](GETTING-STARTED.md), a step-by-step guide for server owners.

## When to use it

| You want to... | Use |
|----------------|-----|
| Send `play.example.com` and `bedwars.example.com` to different server pools on one port | **mc-edge** |
| Show a MOTD and live player count without waking your game server for every ping | **mc-edge** (local status) |
| Know a backend is down *before* players hit it, with metrics and alerts | **mc-edge** (health checks) |
| Keep a log of who connects to which hostname | **mc-edge** |
| Move players between servers while they are playing, share chat, run plugins | **Velocity** or BungeeCord. mc-edge works well in front of them. |
| Spread raw TCP load with no Minecraft knowledge | HAProxy or nginx `stream`. They cannot route by the hostname a player typed or answer pings with a live player count unless you add scripting. |
| Survive a flood that fills your network link | Your host's DDoS protection. See below. |

## What it is not

- **Not authentication.** Minecraft logins are verified later, between the client and the backend, and are encrypted. mc-edge only sees the name the client *claims*. Treat logged names as claims, never as proof.
- **Not DDoS protection.** It drops bad and abusive connections cheaply, but a flood that fills your network link has to be stopped upstream (your host, a scrubbing provider, a firewall).
- **Not a Velocity or BungeeCord replacement.** It does not move players between servers after they connect. It decides where a connection goes once, at login.
- **Not benchmarked.** It relays bytes with asyncio, which is plenty for a small or medium network. For thousands of players per proxy use something built for it (Velocity, HAProxy).
- **Java Edition only.** Pre-1.7 "legacy" pings are not supported. Bedrock is not supported.

## Install

Pick one. All three run the same single file.

```bash
# 1. Just run the file (nothing to install)
python3 mc_edge.py -c config.json

# 2. Install the command
pip install .
mc-edge -c config.json

# 3. Docker (see the Docker section)
docker compose up -d --build
```

## Quick start

```bash
git clone https://github.com/kdevarasetty7/proxy-healthcare-tracker
cd proxy-healthcare-tracker
cp config.example.json config.json     # edit pools, routes and the MOTD
python3 mc_edge.py --check               # validates the config
python3 mc_edge.py                       # runs it (Ctrl+C or SIGTERM to stop)
```

Players connect to the `listen` address. Point your DNS records (`play.example.com`, `bedwars.example.com`) at the machine, and open only the `listen` port to the internet. Keep `metrics_listen` on `127.0.0.1`.

## How a connection flows

```
client ──► mc-edge ──► backend
            │
            ├─ rate limit / per-IP cap           (rejects early, costs almost nothing)
            ├─ read Handshake: protocol, hostname, intent
            ├─ intent = status ─► answer locally (or forward) ─► done
            └─ intent = login  ─► read Login Start, check name
                                  pick pool by hostname, pick backend
                                  send the exact bytes it read, then pipe both ways
```

Everything the client sent is forwarded unchanged, so the backend sees a normal connection and does its own encryption and authentication. mc-edge never modifies or decrypts the stream.

## Configuration

`config.json` is plain JSON. Keys starting with `_` are ignored, so you can leave notes. Unknown keys are an error, so typos are caught by `--check`.

| Setting | Default | Meaning |
|---------|---------|---------|
| `listen` | `0.0.0.0:25565` | Public address |
| `metrics_listen` | `127.0.0.1:9100` | Metrics address, or `null` to disable |
| `handshake_timeout` | `5` | Seconds a client gets to send its handshake and login packet |
| `connect_timeout` | `3` | Seconds to wait for a backend to accept |
| `idle_timeout` | `120` | Seconds of silence before a connection is closed |
| `backend_cooldown` | `10` | Seconds a failed backend is tried last |
| `max_connections` | `5000` | Global cap on open connections |
| `max_connections_per_ip` | `5` | Open connections allowed per client |
| `blocked_ips` | `[]` | Addresses or networks to refuse, like `["203.0.113.7", "198.51.100.0/24"]`. Checked before anything else. Fine for a few hundred entries; for thousands use your firewall |
| `ipv6_limit_prefix` | `64` | IPv6 clients are counted by network of this size (a /64 is one home or one machine), so rotating addresses inside a block does not dodge the limits |
| `rate_limit` | `10` per `10` s | New connections allowed per IP per window |
| `proxy_protocol` | `false` | Send a PROXY protocol v2 header to backends (a pool can override it) |
| `reject_unknown_hosts` | `false` | Refuse hostnames that match no route instead of using the default pool |
| `offline_message` | text | Shown to players when no backend in the pool is reachable |
| `status.mode` | `local` | `local` answers pings itself, `passthrough` forwards them |
| `status.motd`, `max_players`, `version_name`, `favicon_file` | | What the server list shows (`favicon_file` is a 64x64 PNG) |
| `default_pool` | `lobby` | Pool used when no route matches |
| `routes` | `{}` | `"hostname": "pool"`. Supports `*.example.com` |
| `pools` | required | `"name": {"backends": ["host:port", ...], "strategy": "...", "proxy_protocol": bool}` |
| `http_pool` | `null` | See Eaglercraft below |
| `log` | stdout | `stdout`, `file`, and `status` (log every ping, off by default) |
| `health_check` | on, `10` s, `2` s | `enabled`, `interval` (seconds between rounds), `timeout` (seconds per backend) |
| `pools.<name>.check` | `status` | `status` = real server-list ping, `tcp` = just connect, `off` = never check. Defaults to `tcp` for the `http_pool` |

The online count in the server list is the number of players currently connected through this proxy.

## Logs

One JSON object per line:

```json
{"ts":1797814631.346,"event":"login","ip":"203.0.113.9","name":"Steve","host":"play.example.com","protocol":767,"pool":"lobby","backend":"10.0.0.5:25566"}
{"ts":1797814691.1,"event":"disconnect","ip":"203.0.113.9","name":"Steve","pool":"lobby","backend":"10.0.0.5:25566","seconds":59.8,"bytes_in":18211,"bytes_out":402113}
{"ts":1797814700.2,"event":"reject","ip":"198.51.100.4","reason":"rate_limited"}
```

Events: `start`, `stop`, `login`, `disconnect`, `reject`, `backend_down`, `backend_up`, `status` (if enabled), `error`. Health checks log one line when a backend goes down and one when it comes back, not one per check. Reject logging is throttled during floods (the counters still count everything). Logs contain IP addresses, which may be personal data in your country, so keep them only as long as you need them.

## Metrics

`curl http://127.0.0.1:9100/metrics`

| Metric | Type | Meaning |
|--------|------|---------|
| `mcedge_connections_total` | counter | Accepted connections |
| `mcedge_logins_total{pool}` | counter | Logins forwarded |
| `mcedge_status_total{mode,pool}` | counter | Server-list pings |
| `mcedge_rejected_total{reason}` | counter | `rate_limited`, `too_many_connections`, `server_full`, `invalid_name`, `unknown_host`, `bad_packet`, `no_backend` |
| `mcedge_dropped_total{reason}` | counter | `timeout`, `disconnected`, `internal_error` |
| `mcedge_backend_failures_total{backend}` | counter | Failed backend connects |
| `mcedge_bytes_total{direction,pool}` | counter | Bytes relayed |
| `mcedge_http_total{pool}` | counter | HTTP/WebSocket connections passed through |
| `mcedge_active_connections`, `mcedge_players_online` | gauge | Current load |
| `mcedge_backend_up{pool,backend}` | gauge | `1` healthy, `0` down (from health checks and failed connects) |
| `mcedge_backend_active{pool,backend}` | gauge | Connections currently relayed to that backend |
| `mcedge_backend_latency_seconds{pool,backend}` | gauge | Round trip of the last health check |
| `mcedge_backend_players{pool,backend}` | gauge | Online players the backend itself reported |
| `mcedge_health_checks_total{pool,result}` | counter | Health checks run, `ok` or `fail` |

Metric labels only ever come from your config, never from client data, so a hostile client cannot bloat memory by inventing hostnames.

## Health checks and monitoring

By default every backend is checked every 10 seconds. In `status` mode the check sends a real server-list ping, so it catches a server that accepts connections but is frozen or still starting, and it records the backend's own player count and version. A failed backend is skipped when routing players, and comes back automatically as soon as a check passes. Checks look like ordinary server-list pings in the backend's own logs.

| Endpoint (on `metrics_listen`) | Use it for |
|--------------------------------|------------|
| `/healthz` | **Liveness.** `200` while the proxy process is running. Use it to decide whether to restart mc-edge. |
| `/readyz` | **Readiness.** `200` only if every pool has at least one healthy backend, otherwise `503` with a JSON body saying which pool is empty. Point uptime monitors (Uptime Kuma, UptimeRobot, a load balancer) here. |
| `/status` | A JSON summary: uptime, players, and per backend `up`, latency, player count and version. Handy for dashboards and panels. |
| `/metrics` | Prometheus metrics. |

```bash
curl -s http://127.0.0.1:9100/readyz
{"ready": false, "healthy_backends": {"lobby": 2, "bedwars": 0}}
```

`/readyz` fails if *any* pool is empty. If you only want to know whether the proxy should be restarted, use `/healthz`.

`alerts.example.yml` has ready-made Prometheus alert rules (proxy down, backend down, pool empty, slow backend, many rejected connections). They are checked for valid YAML only. I have not run them through `promtool`, so run `promtool check rules alerts.example.yml` before using them.

## Reloading the config

```bash
sudo systemctl reload mc-edge      # with the included service file
kill -HUP <process id>             # or by hand
```

Pools, backends, routes, the MOTD and favicon, limits, the block list, PROXY protocol, health checks and log verbosity all apply immediately to **new** connections. Players who are already connected are not touched, and backends that did not change keep their health state and connection counts. If the new file has an error, mc-edge logs `reload_failed` and keeps running on the old settings. Changing `listen`, `metrics_listen` or the log destination needs a restart, and a reload tells you so in the log (`needs_restart`).

Reload uses a Unix signal, so it is not available on Windows.

## Docker

```bash
cp config.docker.example.json config.json    # edit your pools and routes
docker compose up -d --build
docker compose logs -f
```

The compose file publishes the player port `25565` and keeps metrics on `127.0.0.1:9100` of the host. The container runs as an unprivileged user with a read-only filesystem and no extra capabilities, and Docker's own health check calls `/healthz`. Backends must be reachable from inside the container (a LAN address, a Docker network name or `host.docker.internal`, not `127.0.0.1`, which means the container itself).

The Docker files are validated (`docker compose config`) but I have not built the image or run the container, because there was no Docker daemon available when I wrote them. If something fails, please open an issue with the output.

If your logs only show the Docker gateway address instead of real player IPs, use `network_mode: host` instead of published ports (Linux only).

## Real player IPs (PROXY protocol)

Behind a proxy, backends see mc-edge's address. Set `"proxy_protocol": true` (or per pool) and enable the matching option on the backend:

- **Velocity:** `haproxy-protocol = true` in `velocity.toml`
- **Paper:** `proxies.proxy-protocol: true` in `paper-global.yml`

Once the backend expects the PROXY header, direct connections without it fail, so bind the backend to `127.0.0.1` or firewall it so only mc-edge can reach it. Do not turn this on for a backend that does not understand it.

## Eaglercraft and web clients

Eaglercraft connects over WebSocket on the same port, so the first bytes are an HTTP `GET`, not a Minecraft handshake. By default mc-edge rejects those. To pass them through untouched, set `http_pool` to a pool that points at the server that handles Eaglercraft (for example the Velocity proxy running EaglerXServer):

```json
"http_pool": "eagler",
"pools": { "eagler": { "backends": ["127.0.0.1:25577"], "proxy_protocol": false } }
```

Passthrough is tested with a fake web backend only. I have not tested it against a real EaglerXServer, and I don't know whether EaglerXServer accepts a PROXY header, so leave `proxy_protocol` off for that pool unless you test it.

## Run it as a service (systemd)

`mc-edge.service` is a ready-made unit with the install steps in its first lines. It adds `ExecReload`, so `systemctl reload mc-edge` applies config changes without disconnecting anyone, and it runs with basic hardening (no new privileges, read-only filesystem except its own folder). The file passes `systemd-analyze verify`, but I have not run it on a real server.

## Log files

Logs go to stdout by default, which suits systemd (`journalctl -u mc-edge`) and Docker. If you set `log.file`, rotate it with logrotate using `copytruncate`, because mc-edge keeps the file open:

```
/var/log/mc-edge.log {
    weekly
    rotate 4
    compress
    missingok
    copytruncate
}
```

## Tests

```bash
python3 -m unittest -v test_mc_edge
```

64 tests start the real proxy against fake backends and fake clients: handshake parsing, routing, wildcards, failover and cooldown, active health checks (dead, hung and recovering backends), readiness endpoints, load balancing, status answers, PROXY protocol, HTTP passthrough, rate limits, timeouts, malformed packets, IPv6 grouping, the block list, live reload (including an end-to-end test that edits the config file and sends a real SIGHUP), the command line, the guide's example configs, metrics and logs. They use the documented Java Edition packet layout. They do not use a real Minecraft client, so please try one before relying on it, and open an issue if something differs.

## Using it with minecraft-network-template

It works well in front of the network template's Velocity proxy: move Velocity to a private port (for example `127.0.0.1:25577`), point a pool at it, and let mc-edge own port 25565. You get hostname routing, status answers, limits and metrics in front of Velocity. `config.velocity.example.json` is a ready-made starting point for this setup (Velocity moved to `127.0.0.1:25577`). If you turn on `proxy_protocol`, also set `haproxy-protocol = true` in `velocity.toml`, and remember that Eaglercraft needs the `http_pool` setup above.

## License

GPL-3.0, see [`LICENSE`](LICENSE).
