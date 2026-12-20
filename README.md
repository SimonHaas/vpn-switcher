# vpn-switcher

A small web UI for a **gluetun + tailscale exit node** setup. You can:

* pick which VPN provider (gluetun container) is active, and
* pick the country (and optionally the city) each provider connects to.

![screenshot](docs/screenshot-desktop.png)

## How it works

| Thing | Mechanism |
|---|---|
| Change country/city | gluetun's control server: `PUT /v1/vpn/settings` with `{"provider":{"server_selection":{"countries":[…],"cities":[…]}}}`. gluetun reconnects and the container keeps running, so the tailscale sidecar keeps its network namespace. |
| Switch provider | Docker API: stops the other providers' tailscale and gluetun containers, then starts the chosen gluetun, applies its saved location and starts its tailscale sidecar. |
| Same exit node for every provider | All tailscale sidecars mount the **same** state dir and use the same hostname, so the tailnet sees one node (`vpn-exit`) whichever provider is behind it. Your devices never need to change exit node. |
| Country lists | Read from the gluetun container (`/gluetun/servers/<provider>.json` or the older `/gluetun/servers.json`). If neither exists, it falls back to `github.com/qdm12/gluetun-servers`. Lists are filtered by VPN type (OpenVPN or WireGuard) and by flags such as `FREE_ONLY`, `SECURE_CORE_ONLY` and `SERVER_CATEGORIES`, so you only see countries that will work. |
| Persistence | gluetun does not persist runtime settings. The switcher stores your choices in `/data/state.json`. A reconcile loop (every 30 s) re-applies them if a gluetun container comes back with different settings. It also restarts a tailscale sidecar whose gluetun restarted under it, and in exclusive mode it stops any provider that isn't the active one. |

## Setup

1. Copy `docker-compose.example.yml`, `config.example.yaml` → `config.yaml`, and `.env.example` → `.env`, then fill them in. If you already have a stack, merge the relevant parts:
   * **Each gluetun** needs control server access for the switcher. The simplest way is an API key:
     ```yaml
     HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE: '{"auth":"apikey","apikey":"<long random string>"}'
     ```
     Alternatively, use `/gluetun/auth/config.toml` with a role covering
     `GET /v1/vpn/settings`, `PUT /v1/vpn/settings`, `GET /v1/vpn/status` and `GET /v1/publicip/ip`.
   * **Each tailscale sidecar** uses `network_mode: service:<its gluetun>` and mounts the **shared** state dir.
   * **Put the switcher** on the same Docker network as the gluetun containers. It reaches them at `http://<container>:8000`.
2. `docker compose up -d`, then open `http://<docker-host>:8080`.
   * On the very first `up`, every provider starts once. As soon as you press **Activate**, the switcher stops all but the active one. After a host reboot, `restart: unless-stopped` brings back only the provider that was running.
3. Optional: set `UI_PASSWORD` (and `UI_USERNAME`) to turn on basic auth.

### Parallel mode

Set `mode: parallel` in `config.yaml` if you'd rather run every provider at the same time as **separate** exit nodes. Each tailscale sidecar then needs its own state dir and hostname. The UI then shows Start/Stop and location controls for each provider, and switching providers happens on the client by picking a different exit node.

## Docker image

GitHub Actions builds `ghcr.io/simonhaas/vpn-switcher` for `linux/amd64` and `linux/arm64`:

| Event | Tags |
|---|---|
| push to `main` | `latest`, `sha-<short>` |
| tag `v1.2.3` | `1.2.3`, `1.2`, `sha-<short>` |
| pull request | built only, not pushed |

Because the repository is private, the package is private too. Either run
`docker login ghcr.io` on the host (with a PAT that has `read:packages`) or make
the package public under *Package settings*. To build it yourself instead, swap `image:` for
`build: .` in the compose file.

## Security notes

* The switcher needs Docker API access. The example compose file puts `tecnativa/docker-socket-proxy` in front of the socket and allows only container inspect/start/stop/restart/archive. Don't mount the raw socket unless you have to.
* Only expose port 8080 on your LAN or tailnet.

## Development

```
pip install -r requirements.txt
CONFIG_PATH=./config.yaml DATA_DIR=./data uvicorn app.main:app --reload --port 8080
```
API: `GET /api/overview`, `GET /api/providers/{id}/locations[?refresh=1]`,
`PUT /api/providers/{id}/location {"country":"Switzerland","city":"Zurich"}`,
`POST /api/providers/{id}/activate`, `POST /api/providers/{id}/stop`.
