# Contributing

Thanks for helping. The project is one Python file with no dependencies, and it should stay that way.

## Before you open a pull request

```bash
python3 -m unittest -v test_mc_edge                 # all tests must pass
python3 mc_edge.py --check -c config.example.json   # example configs must stay valid
ruff check --isolated --select F,E9,B --ignore B023,B905 mc_edge.py test_mc_edge.py
```

- Add a test for every behaviour you add or fix. The tests start the real proxy against fake backends, so they are quick to write: copy one that is close to yours.
- Keep it standard library only, and keep it working on Python 3.10.
- Anything that comes from a client (hostnames, names, versions) must never become a metric label. That would let a hostile client grow memory without limit.
- If you change a setting, update `config.example.json`, the configuration table in the README, and `CHANGELOG.md`.

## Bugs and ideas

Open an issue. For bugs, include your `config.json` (remove secrets and real IPs), the log lines around the problem, and the output of `curl http://127.0.0.1:9100/status`.

## Real client reports are very welcome

The tests use the documented Java Edition packet layout, not a real Minecraft client. If a particular client, version or mod behaves differently, an issue with the client version and the log lines is the most useful thing you can send.
