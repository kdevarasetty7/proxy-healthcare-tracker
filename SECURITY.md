# Security

mc-edge sits on the public edge of a Minecraft network, so security reports are taken seriously.

## Reporting a vulnerability

Please **do not** open a public issue for a security problem. Use GitHub's private reporting: on the repository page choose **Security**, then **Report a vulnerability**. If that button is not there, open an issue titled "Security contact request" with no details and I will reply with a private way to send them.

Please include the version (`mc-edge --version`), what you did, and what happened. Do not include real player data or secrets.

## What is in scope

Crashes, memory growth or hangs caused by a remote client, ways to bypass the per-IP limits or the size and timeout limits, ways to make the proxy send traffic somewhere other than the configured backends, and leaks of private information in logs or endpoints.

## What is not

mc-edge does not authenticate players, encrypt traffic or stop floods that fill your network link. See "What it is not" in the README.

## Good practice when running it

- Keep `metrics_listen` on `127.0.0.1` (or a private network). `/status` and `/metrics` show backend addresses.
- Only expose the `listen` port to the internet. Firewall your backends so only mc-edge can reach them.
- Logs contain player IP addresses. Keep them only as long as you need them.
