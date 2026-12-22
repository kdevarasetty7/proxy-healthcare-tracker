# Changelog

## 1.2.0
- Live config reload with SIGHUP (`systemctl reload mc-edge`): no one is disconnected, bad configs are rejected and the old one keeps running
- `blocked_ips` list for addresses and networks
- `GETTING-STARTED.md`, a step-by-step guide for server owners, with a test that keeps its example configs valid
- `config.velocity.example.json` for running in front of Velocity
- `mc-edge.service`, a hardened systemd unit with reload support
- 64 tests, including an end-to-end SIGHUP test

## 1.1.0
- Module renamed to `mc_edge.py` and packaged: `pip install .` gives an `mc-edge` command
- IPv6 clients are limited per network (`ipv6_limit_prefix`, default /64) so rotating addresses cannot dodge limits
- Dockerfile, `docker-compose.yml` and `config.docker.example.json`
- GitHub Actions: tests on Python 3.10 to 3.13, lint, config validation
- CLI and config tests (52 tests in total)
- Cleaner config error messages

## 1.0.0
- Handshake-aware routing to lobby pools by hostname, with wildcards and a default pool
- Local server-list status answers, or passthrough to a backend
- Active backend health checks, plus `/healthz`, `/readyz`, `/status` and Prometheus `/metrics`
- Per-IP connection caps and rate limits, handshake and idle timeouts, packet size limits
- PROXY protocol v2 to backends, HTTP/WebSocket passthrough for web clients
- JSON-lines logs, example Prometheus alert rules
