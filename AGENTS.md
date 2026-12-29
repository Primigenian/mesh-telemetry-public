# Guide for AI assistants

You are probably here because someone wants help setting up Mesh Telemetry. This file has what you need.
`README.md` is the short version for people.

## How to help

- Ask the questions below first, then give **one command at a time** and wait for the output.
- Say what each step does in a few words. Many users are radio people, not Linux people.
- **Never ask for secrets**: `.env` contents, `SECRET_KEY`, passwords, guest codes, or the authenticator QR code
  or key. The user runs `set-admin` themselves in their own terminal. Tell them not to paste its output.
- To check `.env` safely: `grep -vE '^(SECRET_KEY|#|$)' .env`
- Get a clear yes before anything that opens a router port, changes a firewall or deletes data.
- Don't publish the site over plain http, and don't work around the sign-in.
- Only poll repeaters the user owns or has permission to poll. Suggest 30 minutes, and at least 15 for
  someone else's repeater.

## Ask first

1. What machine will run it? It must be Linux with the radio plugged in. Docker Desktop on Mac or Windows
   can't pass USB serial through; suggest a Raspberry Pi or a small Linux PC.
2. Is Docker installed? (`docker compose version`, needs 2.20 or later)
3. Which board is the radio, and does it have MeshCore **USB companion** firmware?
4. Where will it be viewed: this machine, home network, private network such as Tailscale, or the internet?
5. For the internet: do they have a domain, and is anything already using ports 80 and 443
   (`sudo ss -ltnp`)? If so, is it a reverse proxy in Docker or on the host?
6. Their time zone name.

## Setup steps

1. **Radio.** Flash USB companion firmware from https://flasher.meshcore.io (Chrome or Edge on a computer). Set
   the same frequency, bandwidth, spreading factor and coding rate as the local mesh, and give it a name. Close
   any app or browser tab using the radio, because only one program can hold the serial port.
2. **Plug it in and check:** `ls -l /dev/serial/by-id/`. Nothing listed usually means a charge-only cable.
3. **Serial group:** `stat -Lc %g /dev/serial/by-id/*`. If it isn't 20, put the number in `SERIAL_GID`.
4. **Get the code:** `git clone https://github.com/Primigenian/mesh-telemetry-public.git mesh-telemetry`, then
   `cd mesh-telemetry`. Every later command runs from this folder.
5. **Settings:** `cp .env.example .env`, then `chmod 600 .env`. The user generates `SECRET_KEY` with
   `openssl rand -hex 32` and pastes it into `.env`. Set `TZ`, and pick the access option below.
6. **Data folder:** `mkdir -p data`, then `sudo chown 10001:10001 data`.
7. **Build:** `docker compose build` (about 250 MB; a few minutes on a Pi).
8. **Admin login:** `docker compose run --rm web python -m app.manage set-admin`. It asks for a username, a
   password of 12 or more characters, and a code from their authenticator app.
9. **Start:** `docker compose up -d`, then `docker compose ps`. Expect `web` and `collector` running.
10. **Check the radio:** `docker compose logs --tail 30 collector` should show `connected to /dev/serial/by-id/...`.
    The same status is under Admin → Radio.
11. **Add a repeater:** Admin → Add a node. "Repeater access key" is that repeater's guest or admin password; blank
    works if it allows open guest access. The first poll runs within seconds.

## Access options

`COMPOSE_FILE` in `.env` picks one add-on file. Keep only one `COMPOSE_FILE` line.

| Where | `.env` settings |
|---|---|
| This machine only | `docker-compose.yml:docker-compose.local.yml`, `COOKIE_SECURE=false` |
| Trusted home network, http | as above plus `WEB_BIND=0.0.0.0`. Warn that anyone on the network could read the password. Never forward this port on the router. |
| Internet, nothing on 80/443 | `docker-compose.yml:docker-compose.caddy.yml`, `SITE_DOMAIN`, `COOKIE_SECURE=true`. DNS must point at the user's public address, and 80 and 443 must reach this machine. |
| Existing proxy in Docker | `docker-compose.yml:docker-compose.proxy.yml`, `PROXY_NETWORK` (from `docker network ls`), `COOKIE_SECURE=true`. The proxy forwards to `http://mesh-telemetry-web:8080`. |
| Proxy or tunnel on the host (nginx, Tailscale Serve, Cloudflare Tunnel) | `docker-compose.yml:docker-compose.local.yml`, `FORWARDED_ALLOW_IPS=*`, `COOKIE_SECURE=true`, leave `WEB_BIND` alone. It forwards to `http://127.0.0.1:8080`. |

With `FORWARDED_ALLOW_IPS=*` the app believes the first address in `X-Forwarded-For`, which drives the sign-in limit.
The proxy must **replace** that header, not add to it (nginx: `proxy_set_header X-Forwarded-For $remote_addr;`),
and the port must not be reachable except through the proxy.

If the user can't open ports (common on mobile, satellite and shared-address internet), suggest a private network
or tunnel instead.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `required variable ... is missing` | That setting is blank in `.env` |
| `SECRET_KEY missing or too short` | Not set, or under 32 characters |
| `unable to open database file` or `readonly database` | `data/` isn't owned by 10001 (step 6) |
| Sign-in accepted, then back at the sign-in page | `COOKIE_SECURE` doesn't match: `true` for https, `false` for http |
| Authenticator code always wrong | Server or phone clock is off (`timedatectl`), or `SECRET_KEY` changed since `set-admin` |
| "Too many attempts" for everyone at once | Proxy isn't passing the visitor's address; see access options |
| `No MeshCore radio found` | Wrong firmware (must be USB companion), wrong `SERIAL_GID`, or another program has the port |
| `Several radios found` | Choose one under Admin → Radio |
| Radio connected but no nodes heard | Radio settings don't match the mesh, poor antenna or position, or no adverts yet. Send an advert from the repeater. |
| `Login refused` | Wrong repeater password |
| `Login: no reply` | Out of range, wrong path, or repeater down. Try routing "Always flood" once to find a path. |
| Node is paused | Nothing heard for 72 hours. Fix it, then press Resume. |

To run a second copy on one machine, use a separate folder with its own `COMPOSE_PROJECT_NAME` and `WEB_PORT` in `.env`.
Only one collector can use a radio at a time, so start just the website with `docker compose up -d web`.

Rootless Docker and Podman may block the serial port. Standard Docker Engine is the supported setup.

## How it's built

```
companion radio --USB--> collector --> SQLite (./data) <-- web <-- your proxy <-- browser
                        (no network)                    (no USB)
```

- `app/collector/main.py`: owns the radio. Logs adverts, polls nodes, runs queued admin commands, nightly backup.
- `app/web/main.py`: FastAPI pages and JSON API. `app/web/auth.py`: sessions, sign-in steps, rate limiting.
- `app/db.py`: schema and migrations. Add new columns to `MIGRATIONS`, never by editing a released table.
- `app/manage.py`: `set-admin`, `revoke-sessions`. `app/crypto.py`: encryption and hashing.
- `scripts/import_csv.py`: optional import of older voltage logs.
- The web app never touches the radio. It writes to the `commands` and `nodes` tables and the collector acts on them.

When changing the code: keep every `/api/node` and `/node` route behind `can_view`, changes behind `can_manage` or
`_admin`, and CSRF checks on every form. Node names come off the air, so treat them as untrusted (`el()` in
`common.js`, never `innerHTML`). The page policy blocks inline scripts and styles. Never commit `.env`, `data/` or
real node keys, names or locations.
