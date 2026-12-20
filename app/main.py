"""vpn-switcher: a small web UI to pick which gluetun VPN provider is active
and which country/city it connects to.

How it works
------------
* Every configured provider is one gluetun container plus its "companions"
  (normally the tailscale sidecar that uses `network_mode: service:<gluetun>`).
* Country/city changes are applied live through gluetun's control server
  (`PUT /v1/vpn/settings`); gluetun reconnects, the container keeps running,
  so the tailscale sidecar stays up.
* In `exclusive` mode only one provider runs at a time. All tailscale sidecars
  share one state directory, so the tailnet always sees the same exit node and
  your devices never need to change exit node when you switch provider.
* Selections are stored in /data/state.json and re-applied by a reconcile loop
  whenever a gluetun container comes back with different settings (e.g. after a
  restart, since runtime settings are not persisted by gluetun).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import secrets
import tarfile
import time
import urllib.parse
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import docker
import httpx
import yaml
from docker.errors import APIError, NotFound
from fastapi import Depends, FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

log = logging.getLogger("vpn-switcher")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")

CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", "/config/config.yaml"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
STATE_PATH = DATA_DIR / "state.json"
STATIC_DIR = Path(__file__).parent / "static"

SERVERS_URL = "https://raw.githubusercontent.com/qdm12/gluetun-servers/main/pkg/servers/{provider}.json"
SERVERS_TTL = 6 * 3600

# VPN_SERVICE_PROVIDER aliases gluetun accepts -> canonical provider name.
PROVIDER_ALIASES = {
    "pia": "private internet access",
    "private-internet-access": "private internet access",
    "proton": "protonvpn",
    "nord": "nordvpn",
    "vpnunlimited": "vpn unlimited",
    "vpn-unlimited": "vpn unlimited",
}

# server_selection booleans -> server attribute that must be true
FLAG_FILTERS = {
    "free_only": "free",
    "premium_only": "premium",
    "stream_only": "stream",
    "secure_core_only": "secure_core",
    "tor_only": "tor",
    "multi_hop_only": "multihop",
    "port_forward_only": "port_forward",
    "owned_only": "owned",
}


# --------------------------------------------------------------------------- config


@dataclass
class Provider:
    id: str
    name: str
    container: str
    control_url: str
    api_key: str | None = None
    username: str | None = None
    password: str | None = None
    companions: list[str] = field(default_factory=list)

    def auth_kwargs(self) -> dict[str, Any]:
        headers = {}
        auth = None
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        if self.username and self.password:
            auth = (self.username, self.password)
        return {"headers": headers, "auth": auth}


@dataclass
class Config:
    mode: str
    reconcile_interval: int
    providers: dict[str, Provider]


def _secret(raw: dict, key: str) -> str | None:
    """Value can be given inline (`api_key`) or via env var (`api_key_env`)."""
    if raw.get(f"{key}_env"):
        return os.environ.get(raw[f"{key}_env"])
    return raw.get(key)


def load_config() -> Config:
    raw = yaml.safe_load(CONFIG_PATH.read_text()) or {}
    providers: dict[str, Provider] = {}
    for p in raw.get("providers", []):
        pid = str(p["id"])
        container = p.get("container") or p["gluetun_container"]
        providers[pid] = Provider(
            id=pid,
            name=p.get("name", pid),
            container=container,
            control_url=p.get("control_url", f"http://{container}:8000").rstrip("/"),
            api_key=_secret(p, "api_key"),
            username=_secret(p, "username"),
            password=_secret(p, "password"),
            companions=list(p.get("companions", [])),
        )
    if not providers:
        raise SystemExit(f"no providers configured in {CONFIG_PATH}")
    mode = raw.get("mode", "exclusive")
    if mode not in ("exclusive", "parallel"):
        raise SystemExit("mode must be 'exclusive' or 'parallel'")
    return Config(mode=mode, reconcile_interval=int(raw.get("reconcile_interval", 30)), providers=providers)


# --------------------------------------------------------------------------- state


class State:
    """Persistent state: which provider is active and the chosen location per provider."""

    def __init__(self, path: Path):
        self.path = path
        self.active: str | None = None
        self.selections: dict[str, dict[str, str | None]] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text())
                self.active = data.get("active")
                self.selections = data.get("selections", {})
            except (OSError, ValueError):
                log.exception("could not read %s, starting fresh", path)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"active": self.active, "selections": self.selections}, indent=2))
        tmp.replace(self.path)


# --------------------------------------------------------------------------- docker helpers


class Docker:
    def __init__(self) -> None:
        self.client = docker.from_env()

    def _get(self, name: str):
        try:
            return self.client.containers.get(name)
        except NotFound:
            return None

    def info(self, name: str) -> dict[str, Any]:
        c = self._get(name)
        if c is None:
            return {"exists": False, "running": False, "status": "missing"}
        attrs = c.attrs
        st = attrs.get("State", {})
        env = dict(e.split("=", 1) for e in attrs.get("Config", {}).get("Env", []) if "=" in e)
        return {
            "exists": True,
            "running": bool(st.get("Running")),
            "status": st.get("Status"),
            "health": (st.get("Health") or {}).get("Status"),
            "started_at": st.get("StartedAt"),
            "env": env,
        }

    def start(self, name: str) -> None:
        c = self._get(name)
        if c is None:
            raise RuntimeError(f"container {name!r} not found")
        if c.status != "running":
            c.start()

    def stop(self, name: str) -> None:
        c = self._get(name)
        if c is not None and c.status == "running":
            c.stop(timeout=15)

    def restart(self, name: str) -> None:
        c = self._get(name)
        if c is not None:
            c.restart(timeout=15)

    def read_file(self, name: str, path: str) -> bytes | None:
        """Read a file out of a container (works on stopped containers too, no exec needed)."""
        c = self._get(name)
        if c is None:
            return None
        try:
            stream, _ = c.get_archive(path)
        except (NotFound, APIError):
            return None
        buf = io.BytesIO(b"".join(stream))
        with tarfile.open(fileobj=buf) as tar:
            member = next((m for m in tar.getmembers() if m.isfile()), None)
            if member is None:
                return None
            f = tar.extractfile(member)
            return f.read() if f else None


# --------------------------------------------------------------------------- gluetun control server


class GluetunError(Exception):
    pass


async def gluetun(p: Provider, method: str, path: str, body: Any = None, timeout: float = 8.0) -> Any:
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            r = await client.request(method, p.control_url + path, json=body, **p.auth_kwargs())
        except httpx.HTTPError as e:
            raise GluetunError(f"{p.container}: control server unreachable ({e.__class__.__name__})") from e
    if r.status_code == 401:
        raise GluetunError(f"{p.container}: control server refused credentials (401) - check api_key / auth role")
    if r.status_code >= 400:
        raise GluetunError(f"{p.container}: {r.status_code} {r.text.strip()}")
    try:
        return r.json()
    except ValueError:
        return r.text.strip()


def canonical_provider(name: str | None) -> str | None:
    if not name:
        return None
    n = name.strip().lower()
    return PROVIDER_ALIASES.get(n, n)


# --------------------------------------------------------------------------- server lists


class ServerCatalog:
    """Country/city lists per gluetun provider, read from the gluetun container or GitHub."""

    def __init__(self, dock: Docker):
        self.dock = dock
        self.cache: dict[str, tuple[float, list[dict]]] = {}
        self.cache_dir = DATA_DIR / "servers"

    def _from_container(self, container: str, provider: str, env: dict[str, str]) -> list[dict] | None:
        directory = env.get("STORAGE_SERVERS_DIRECTORY_PATH", "/gluetun/servers/").rstrip("/")
        candidates = [
            (f"{directory}/{provider}.json", None),  # gluetun >= 3.41 layout: one file per provider
            (env.get("STORAGE_FILEPATH", "/gluetun/servers.json"), provider),  # legacy single file
        ]
        for path, key in candidates:
            raw = self.dock.read_file(container, path)
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if key is not None:
                data = data.get(key) or {}
            if isinstance(data, dict) and data.get("servers"):
                return data["servers"]
        return None

    def _from_github(self, provider: str) -> list[dict] | None:
        url = SERVERS_URL.format(provider=urllib.parse.quote(provider))
        try:
            r = httpx.get(url, timeout=60, follow_redirects=True)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            log.warning("could not download server list for %s: %s", provider, e)
            return None
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        (self.cache_dir / f"{provider}.json").write_text(json.dumps(data))
        return data.get("servers")

    def _from_disk(self, provider: str) -> list[dict] | None:
        f = self.cache_dir / f"{provider}.json"
        if f.exists():
            try:
                return json.loads(f.read_text()).get("servers")
            except ValueError:
                return None
        return None

    def servers(self, container: str, provider: str, env: dict[str, str], refresh: bool = False) -> list[dict]:
        hit = self.cache.get(provider)
        if hit and not refresh and time.time() - hit[0] < SERVERS_TTL:
            return hit[1]
        servers = (
            self._from_container(container, provider, env)
            or self._from_github(provider)
            or self._from_disk(provider)
            or []
        )
        if servers:
            self.cache[provider] = (time.time(), servers)
        return servers


def build_locations(servers: list[dict], vpn_type: str, selection: dict) -> list[dict]:
    """Group usable servers into [{country, servers, cities:[{name, servers}]}]."""
    want_wg = vpn_type in ("wireguard", "amneziawg")
    active_flags = [attr for key, attr in FLAG_FILTERS.items() if selection.get(key)]
    categories = set(selection.get("categories") or [])
    countries: dict[str, dict[str, int]] = {}
    for s in servers:
        kind = s.get("vpn")
        if kind and ((kind in ("wireguard", "amneziawg")) != want_wg):
            continue
        if want_wg and kind is None and not s.get("wgpubkey"):
            continue
        if any(not s.get(attr) for attr in active_flags):
            continue
        if categories and not categories.intersection(s.get("categories") or []):
            continue
        country = s.get("country")
        if not country:
            continue
        cities = countries.setdefault(country, {})
        city = s.get("city") or ""
        cities[city] = cities.get(city, 0) + 1
    out = []
    for country in sorted(countries):
        cities = countries[country]
        out.append(
            {
                "country": country,
                "servers": sum(cities.values()),
                "cities": [{"name": c, "servers": n} for c, n in sorted(cities.items()) if c],
            }
        )
    return out


# --------------------------------------------------------------------------- core service


class Switcher:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.dock = Docker()
        self.catalog = ServerCatalog(self.dock)
        self.state = State(STATE_PATH)
        self.lock = asyncio.Lock()
        self.last_error: dict[str, str | None] = {}
        if self.state.active not in cfg.providers:
            self.state.active = None

    def provider(self, pid: str) -> Provider:
        p = self.cfg.providers.get(pid)
        if p is None:
            raise HTTPException(404, f"unknown provider {pid!r}")
        return p

    # ---- low level

    async def _wait_control(self, p: Provider, seconds: int = 60) -> dict | None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                return await gluetun(p, "GET", "/v1/vpn/settings", timeout=3)
            except GluetunError as e:
                if "401" in str(e) or "refused credentials" in str(e):
                    raise
            await asyncio.sleep(2)
        return None

    async def _apply_selection(self, p: Provider) -> str:
        sel = self.state.selections.get(p.id)
        if not sel:
            return "no stored selection"
        country, city = sel.get("country"), sel.get("city")
        body = {
            "provider": {
                "server_selection": {
                    "countries": [country] if country else [],
                    "cities": [city] if city else [],
                    # clear filters that would conflict with a country choice
                    "regions": [],
                    "hostnames": [],
                    "names": [],
                }
            }
        }
        outcome = await gluetun(p, "PUT", "/v1/vpn/settings", body, timeout=30)
        log.info("%s: applied %s/%s -> %s", p.id, country or "any", city or "any", outcome)
        return str(outcome)

    @staticmethod
    def _current_selection(settings: dict) -> dict:
        return ((settings or {}).get("provider") or {}).get("server_selection") or {}

    def _selection_matches(self, p: Provider, settings: dict) -> bool:
        sel = self.state.selections.get(p.id)
        if not sel:
            return True
        cur = self._current_selection(settings)
        want_countries = [sel["country"]] if sel.get("country") else []
        want_cities = [sel["city"]] if sel.get("city") else []
        norm = lambda xs: sorted(x.lower() for x in (xs or []))  # noqa: E731
        return norm(cur.get("countries")) == norm(want_countries) and norm(cur.get("cities")) == norm(want_cities)

    async def _start_provider(self, p: Provider) -> list[str]:
        notes = []
        await run_in_threadpool(self.dock.start, p.container)
        try:
            settings = await self._wait_control(p)
            if settings is None:
                notes.append("control server did not answer within 60s; location will be applied later")
            elif not self._selection_matches(p, settings):
                await self._apply_selection(p)
        except GluetunError as e:
            notes.append(str(e))
        await self._ensure_companions(p)
        return notes

    async def _ensure_companions(self, p: Provider) -> None:
        """Companions share gluetun's network namespace, so they must be (re)started
        after gluetun: one started before gluetun's last start has a dead netns."""
        info = await run_in_threadpool(self.dock.info, p.container)
        for c in p.companions:
            ci = await run_in_threadpool(self.dock.info, c)
            if not ci["exists"]:
                continue
            if not ci["running"]:
                log.info("%s: starting companion %s", p.id, c)
                await run_in_threadpool(self.dock.start, c)
            elif (ci["started_at"] or "") < (info["started_at"] or ""):
                log.info("%s: restarting companion %s (gluetun restarted after it)", p.id, c)
                await run_in_threadpool(self.dock.restart, c)

    async def _stop_provider(self, p: Provider) -> None:
        for c in p.companions:
            await run_in_threadpool(self.dock.stop, c)
        await run_in_threadpool(self.dock.stop, p.container)

    # ---- actions

    async def activate(self, pid: str) -> dict:
        p = self.provider(pid)
        async with self.lock:
            notes: list[str] = []
            if self.cfg.mode == "exclusive":
                for other in self.cfg.providers.values():
                    if other.id != pid:
                        await self._stop_provider(other)
            notes += await self._start_provider(p)
            self.state.active = pid
            self.state.save()
            return {"ok": True, "notes": notes}

    async def stop(self, pid: str) -> dict:
        p = self.provider(pid)
        async with self.lock:
            await self._stop_provider(p)
            if self.state.active == pid:
                self.state.active = None
                self.state.save()
            return {"ok": True}

    async def set_location(self, pid: str, country: str | None, city: str | None) -> dict:
        p = self.provider(pid)
        async with self.lock:
            self.state.selections[pid] = {"country": country or None, "city": (city or None) if country else None}
            self.state.save()
            info = await run_in_threadpool(self.dock.info, p.container)
            if not info["running"]:
                return {"ok": True, "applied": False, "message": "saved - will be applied when this provider starts"}
            try:
                outcome = await self._apply_selection(p)
            except GluetunError as e:
                raise HTTPException(502, str(e)) from e
            self.last_error[pid] = None
            return {"ok": True, "applied": True, "message": outcome}

    # ---- read side

    async def status(self, pid: str) -> dict:
        p = self.provider(pid)
        info = await run_in_threadpool(self.dock.info, p.container)
        companions = []
        for c in p.companions:
            ci = await run_in_threadpool(self.dock.info, c)
            companions.append({"name": c, "running": ci["running"], "status": ci["status"]})
        out: dict[str, Any] = {
            "id": p.id,
            "name": p.name,
            "container": p.container,
            "container_status": info["status"],
            "running": info["running"],
            "health": info.get("health"),
            "companions": companions,
            "active": self.state.active == pid,
            "selection": self.state.selections.get(pid) or {"country": None, "city": None},
            "provider": canonical_provider(info.get("env", {}).get("VPN_SERVICE_PROVIDER")),
            "vpn_type": (info.get("env", {}).get("VPN_TYPE") or "openvpn").lower(),
            "vpn_status": None,
            "public_ip": None,
            "current": None,
            "error": self.last_error.get(pid),
        }
        if info["running"]:
            try:
                settings, vstatus, ip = await asyncio.gather(
                    gluetun(p, "GET", "/v1/vpn/settings"),
                    gluetun(p, "GET", "/v1/vpn/status"),
                    gluetun(p, "GET", "/v1/publicip/ip"),
                )
                out["provider"] = canonical_provider((settings.get("provider") or {}).get("name")) or out["provider"]
                out["vpn_type"] = settings.get("type") or out["vpn_type"]
                cur = self._current_selection(settings)
                out["current"] = {"countries": cur.get("countries") or [], "cities": cur.get("cities") or []}
                out["vpn_status"] = vstatus.get("status") if isinstance(vstatus, dict) else vstatus
                out["public_ip"] = ip if isinstance(ip, dict) else None
            except GluetunError as e:
                out["error"] = str(e)
        return out

    async def locations(self, pid: str, refresh: bool = False) -> dict:
        p = self.provider(pid)
        info = await run_in_threadpool(self.dock.info, p.container)
        env = info.get("env", {})
        provider = canonical_provider(env.get("VPN_SERVICE_PROVIDER"))
        vpn_type = (env.get("VPN_TYPE") or "openvpn").lower()
        selection: dict = {}
        if info["running"]:
            try:
                settings = await gluetun(p, "GET", "/v1/vpn/settings")
                provider = canonical_provider((settings.get("provider") or {}).get("name")) or provider
                vpn_type = settings.get("type") or vpn_type
                selection = self._current_selection(settings)
            except GluetunError:
                pass
        if not selection:
            # container stopped: approximate the filters from its env
            truthy = lambda k: env.get(k, "").lower() in ("on", "yes", "true")  # noqa: E731
            selection = {key: truthy(key.upper()) for key in FLAG_FILTERS}
            cats = env.get("SERVER_CATEGORIES")
            selection["categories"] = [c.strip() for c in cats.split(",")] if cats else []
        if not provider:
            raise HTTPException(500, f"cannot determine VPN provider of {p.container}")
        servers = await run_in_threadpool(self.catalog.servers, p.container, provider, env, refresh)
        return {"provider": provider, "vpn_type": vpn_type, "locations": build_locations(servers, vpn_type, selection)}

    # ---- background reconcile

    async def reconcile_once(self) -> None:
        async with self.lock:
            for p in self.cfg.providers.values():
                info = await run_in_threadpool(self.dock.info, p.container)
                if self.cfg.mode == "exclusive" and self.state.active and p.id != self.state.active:
                    companions_up = [(await run_in_threadpool(self.dock.info, c))["running"] for c in p.companions]
                    if info["running"] or any(companions_up):
                        log.info("%s is running but not active -> stopping (exclusive mode)", p.id)
                        await self._stop_provider(p)
                    continue
                if not info["running"]:
                    continue
                await self._ensure_companions(p)
                try:
                    settings = await gluetun(p, "GET", "/v1/vpn/settings")
                    if not self._selection_matches(p, settings):
                        log.info("%s: settings drifted from stored selection -> re-applying", p.id)
                        await self._apply_selection(p)
                    self.last_error[p.id] = None
                except GluetunError as e:
                    self.last_error[p.id] = str(e)

    async def reconcile_forever(self) -> None:
        while True:
            try:
                await self.reconcile_once()
            except Exception:  # keep the loop alive no matter what
                log.exception("reconcile failed")
            await asyncio.sleep(self.cfg.reconcile_interval)


# --------------------------------------------------------------------------- web app

cfg = load_config()
switcher = Switcher(cfg)


@asynccontextmanager
async def lifespan(_: FastAPI):
    task = asyncio.create_task(switcher.reconcile_forever())
    yield
    task.cancel()


app = FastAPI(title="vpn-switcher", docs_url=None, redoc_url=None, lifespan=lifespan)

UI_USER = os.environ.get("UI_USERNAME")
UI_PASS = os.environ.get("UI_PASSWORD")
basic = HTTPBasic(auto_error=False)


def require_auth(creds: HTTPBasicCredentials | None = Depends(basic)) -> None:
    if not UI_PASS:
        return
    ok = creds is not None and secrets.compare_digest(creds.password, UI_PASS) and (
        not UI_USER or secrets.compare_digest(creds.username, UI_USER)
    )
    if not ok:
        raise HTTPException(401, "authentication required", headers={"WWW-Authenticate": "Basic"})


class LocationBody(BaseModel):
    country: str | None = None
    city: str | None = None


@app.get("/", dependencies=[Depends(require_auth)])
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/overview", dependencies=[Depends(require_auth)])
async def overview() -> dict:
    statuses = await asyncio.gather(*(switcher.status(pid) for pid in cfg.providers))
    return {"mode": cfg.mode, "active": switcher.state.active, "providers": statuses}


@app.get("/api/providers/{pid}", dependencies=[Depends(require_auth)])
async def provider_status(pid: str) -> dict:
    return await switcher.status(pid)


@app.get("/api/providers/{pid}/locations", dependencies=[Depends(require_auth)])
async def provider_locations(pid: str, refresh: bool = False) -> dict:
    return await switcher.locations(pid, refresh)


@app.put("/api/providers/{pid}/location", dependencies=[Depends(require_auth)])
async def provider_set_location(pid: str, body: LocationBody) -> dict:
    return await switcher.set_location(pid, body.country, body.city)


@app.post("/api/providers/{pid}/activate", dependencies=[Depends(require_auth)])
async def provider_activate(pid: str) -> dict:
    try:
        return await switcher.activate(pid)
    except (RuntimeError, APIError) as e:
        raise HTTPException(500, str(e)) from e


@app.post("/api/providers/{pid}/stop", dependencies=[Depends(require_auth)])
async def provider_stop(pid: str) -> dict:
    return await switcher.stop(pid)


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True}
