# Getting started

A step-by-step guide for server owners. You do not need to be a programmer, but you should be comfortable opening a terminal and editing a text file.

## What does mc-edge do for me?

Players connect to **mc-edge** instead of connecting straight to your game server. mc-edge looks at who is connecting and which address they typed, then sends them to the right server. It also answers the server list ("MOTD" and player count) itself, notices when one of your servers is down, and keeps logs and numbers you can watch.

You probably want it if you have **more than one server** (a lobby plus survival, say), or you want to **know when a server is down before your players tell you**.

You do not need it for a single server that works fine, and it does not replace Velocity or BungeeCord (see the README).

## What you need

- A computer that stays on, with **Python 3.10 or newer** (check with `python3 --version`). I have only tested on Linux.
- Your Minecraft **Java** servers already running, each on its **own port** (for example lobby on `25566` and survival on `25567`). Players will use `25565`, so give that to mc-edge, not to a game server.
- If players join with a name like `play.myserver.com`, a DNS record pointing that name at this computer.

## Step 1: Get the files

```bash
git clone https://github.com/kdevarasetty7/proxy-healthcare-tracker
cd proxy-healthcare-tracker
```

No git? On the GitHub page choose **Code, then Download ZIP**, unzip it, and open a terminal in that folder.

## Step 2: Write your config

Copy the example and open it in any text editor:

```bash
cp config.example.json config.json
```

For one lobby and one survival server on the same computer, this is all you need. Replace the addresses and the text:

```json
{
  "listen": "0.0.0.0:25565",
  "status": { "motd": "My Server", "max_players": 100, "version_name": "1.8 - 26.3" },
  "default_pool": "lobby",
  "routes": { "survival.myserver.com": "survival" },
  "pools": {
    "lobby":    { "backends": ["127.0.0.1:25566"] },
    "survival": { "backends": ["127.0.0.1:25567"] }
  }
}
```

What it means: players who join `play.myserver.com` (or any other name) land in `lobby`. Players who join `survival.myserver.com` land in `survival`. A **pool** is a group of servers doing the same job. Put two lobbies in `backends` and mc-edge shares players between them and skips one that is down.

## Step 3: Check it

```bash
python3 mc_edge.py --check
```

You should see `Config OK`. If not, the message says which setting is wrong. Typos in setting names are caught on purpose.

## Step 4: Run it and try it

```bash
python3 mc_edge.py
```

Add `play.myserver.com:25565` (or your computer's address) in Minecraft. You should see your MOTD, and joining should put you on your server. In another terminal on the same computer:

```bash
curl http://127.0.0.1:9100/status
```

This shows every server, whether mc-edge thinks it is up, its delay and how many players it reports.

## Step 5: Keep it running

On Linux, use the included `mc-edge.service` file. Its first lines explain how to install it. Or use Docker (see the README).

## Changing settings later

Edit `config.json`, then tell mc-edge to reload. **Nobody gets disconnected.**

```bash
sudo systemctl reload mc-edge        # if you installed the service
kill -HUP <process id>               # if you started it by hand
```

If you made a typo, mc-edge keeps using the old settings and writes a `reload_failed` line in its log. The `listen` and `metrics_listen` addresses and the log destination need a full restart.

## Blocking someone

Add their address (or a whole range) to `config.json` and reload:

```json
"blocked_ips": ["203.0.113.7", "198.51.100.0/24"]
```

## Something is wrong

| What you see | Try this |
|--------------|----------|
| `Config error` when starting | Read the message. It names the setting. Run `python3 mc_edge.py --check` after each fix. |
| "Could not start: address already in use" | Another program already uses port 25565. Move your game server to a different port, or change `listen`. |
| Players see "Server is offline" | The server in that pool is down or the address is wrong. Run `curl http://127.0.0.1:9100/status` and look at `up`. |
| MOTD works but joining fails | mc-edge cannot reach the server. Check the address and port, and that nothing blocks the connection. |
| Everyone shows as the same IP on your game server | That is normal behind a proxy. See "Real player IPs" in the README. |
| It works from this computer but not from outside | Open port 25565 in your firewall and router, and check your DNS record. |
| Nothing in the log when someone joins | They are not reaching mc-edge. Check the address they typed and your DNS. |

Still stuck? Open an issue and paste your `config.json` (remove secrets) and the log lines. The issue form asks for the rest.

## Words explained

- **Proxy**: a middleman. Players talk to it, and it talks to your servers.
- **Backend**: one of your real game servers.
- **Pool**: a group of backends that do the same job, like two lobbies.
- **MOTD**: the text under your server's name in the server list.
- **Health check**: mc-edge asking each server "are you alive?" every few seconds.
