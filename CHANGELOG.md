# Changelog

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
