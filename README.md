# Mesh Telemetry

Mesh Telemetry keeps an eye on your MeshCore repeaters, so you can spot a flat battery, a failing
solar panel or a weak link without visiting the site.

A MeshCore companion radio plugged into your server by USB polls each repeater you choose, every
30 minutes by default. The results appear on a website you host yourself:

- Graphs of battery voltage, signal, uptime and any sensors the repeater reports
- Missed polls and reboots, and a clear reason when a silent repeater is paused
- The route each poll took, with an option to set a fixed path and a backup
- An admin-only map of the links your radio has heard
- Guest codes, so other repeater owners can see (or manage, if you allow it) only their own nodes

## Set it up with an AI assistant

This repo includes [AGENTS.md](AGENTS.md), a setup guide written for AI assistants. Give yours this:

> Read AGENTS.md in https://github.com/Primigenian/mesh-telemetry-public and help me set it up.
> Give me one step at a time and wait for my reply before the next.

Never paste your `.env` file, passwords, or the authenticator QR code or key into a chat.

## What you need

- An always-on **Linux** machine (a Raspberry Pi with a 64-bit OS is fine) with Docker Engine and Docker
  Compose 2.20 or later. Docker Desktop on Mac and Windows can't pass the USB radio through.
- A spare LoRa board flashed with MeshCore **USB companion** firmware (from the
  [MeshCore flasher](https://flasher.meshcore.io)), using the same radio settings as your local mesh.
  Bluetooth companion and repeater firmware won't work here.
- For each repeater: its guest or admin password, and its owner's OK. Polls use shared airtime.
- To reach it from outside your home: a domain name, or a private network such as Tailscale.

## Quick start

This runs it on one machine at `http://localhost:8080`.

1. `git clone https://github.com/Primigenian/mesh-telemetry-public.git mesh-telemetry`
2. `cd mesh-telemetry`
3. `cp .env.example .env`
4. `openssl rand -hex 32`, then put the result after `SECRET_KEY=` in `.env` and set `TZ`
5. `mkdir -p data`
6. `sudo chown 10001:10001 data` (the containers run as this user)
7. `docker compose build` (about 250 MB)
8. `docker compose run --rm web python -m app.manage set-admin` (username, password, authenticator QR code)
9. `docker compose up -d`

Sign in, check **Admin → Radio** says Connected, then add a repeater under **Add a node**. Nodes appear
in the list once your radio hears their advert, or you can add one by public key.

## Putting it online

Pick one in `.env`, set `COOKIE_SECURE=true`, then run `docker compose up -d`.

| You have | Use |
|---|---|
| A domain, and ports 80 and 443 free on this machine | `docker-compose.caddy.yml` and `SITE_DOMAIN` |
| A reverse proxy already running in Docker | `docker-compose.proxy.yml` and `PROXY_NETWORK` |
| A proxy or tunnel on the machine itself | `docker-compose.local.yml` and `FORWARDED_ALLOW_IPS=*` |

Don't put the plain `http` version on the internet: passwords would travel unencrypted.

If you use nginx, set `proxy_set_header X-Forwarded-For $remote_addr;` so visitors can't fake their
address to dodge the sign-in limit.

## Everyday commands

| What | Command |
|---|---|
| Logs | `docker compose logs -f collector` |
| Reset the admin login | `docker compose run --rm web python -m app.manage set-admin` |
| Sign out every device | `docker compose run --rm web python -m app.manage revoke-sessions` |
| Restart | `docker compose restart` |
| Update | `git pull`, then `docker compose up -d --build` |

A copy of the database is saved to `data/backups/` each night after 3 am, and the last 14 are kept. To restore
one you also need the `SECRET_KEY` from the same `.env`.

## How polling behaves

- Every 30 minutes by default, set per node. No reply means 2 retries, 20 seconds apart, then wait for the next cycle.
- No successful poll **and** no advert for 72 hours pauses the node, with the reason on its tile.
- Everything else is passive: the radio logs adverts and paths it hears and sends nothing for the map.

## Security and privacy

- Admin sign-in is username and password, then an authenticator code on its own page. Codes work once.
- Five failed sign-ins from one address in 15 minutes blocks it for 15 minutes.
- Guest codes are random 12-character codes, limited to the nodes you tick and valid until you revoke them.
- Repeater passwords and guest codes are encrypted in the database using `SECRET_KEY`.
- The collector container has no network access, and the web container has no USB access.
- Your location is optional and off by default. If you set it, only the admin map gets it as entered. Node
  pages, which guests can open, get it rounded to a whole degree for sunset times.
- The database stores locations that nodes advertise. They appear only on the admin map, which loads its
  background from OpenStreetMap, so OpenStreetMap sees which area you're viewing.

## Licence

[MIT](LICENSE). Includes [Leaflet](app/web/static/vendor/leaflet.LICENSE) and
[uPlot](app/web/static/vendor/uPlot.LICENSE) under their own licences.
