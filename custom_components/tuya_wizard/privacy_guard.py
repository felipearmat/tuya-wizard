"""Privacy guard: per-device Tuya cloud block through AdGuard Home, with a clock window.

Replaces the Companion-based block (the Companion left the design on 2026-12-04).

How it works, per device ("high privacy" switch on):

* Block: AdGuard user rules valid only for the device's IP
  (``||<domain>^$client=<ip>``), written directly to EVERY configured AdGuard
  (main and reserve DNS), under a marker line ``! tuya_wizard <slug>``. Other
  user rules are kept untouched. Re-checked every minute (fails closed: if an
  AdGuard is unreachable the sensor says "erro", nothing is opened).
* Clock window: cheap Tuya cameras (e.g. EKAZA) lose their clock on power loss
  and only fix it through the cloud; with a wrong clock video and Tuya local
  stop. Every ``clock_every_s`` the guard asks the time over ONVIF (read only).
  A year below ``min_year`` opens a window for THAT device only (rules
  removed), raises a notification, closes as soon as the clock is right (cap
  ``window_max_s``) and resolves the notification. No confirmation is asked.
* Leak check: the device's Tuya cloud log outside the windows means the block
  is leaking (e.g. the device uses hard-coded IPs); a firewall rule on the
  router is then needed. Checked every ``leak_every_s``.
* NEVER reboots or reconfigures the device.

Every change fires the ``tuya_wizard_privacy`` event (``type``: window_opened,
window_closed, clock_not_fixed, leak, state), so an installation can add its
own reactions (e.g. a router firewall rule) without changing this module.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import json
import logging
import os
import re
import time
from typing import Any

import aiohttp
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from . import cloud_block, frigate_integration
from .const import CONF_FRIGATE_URL, CONF_ONVIF_DEFAULT_PASSWORD, DOMAIN, ONVIF_USERNAME
from .models import TuyaCredentials

_LOGGER = logging.getLogger(__name__)

STORE_KEY = "tuya_wizard_privacy"
STORE_VERSION = 1
MARK = "! tuya_wizard"
# Marker of the stand-alone script this module replaced; its lines are cleaned up on the first write.
LEGACY_MARKS = ("! guarda-cameras",)
EVENT = "tuya_wizard_privacy"
SIGNAL_NEW = f"{DOMAIN}_privacy_new"
SIGNAL_UPDATE = f"{DOMAIN}_privacy_update"
PASS_EVERY = datetime.timedelta(seconds=60)

DEFAULT_SETTINGS: dict[str, Any] = {
    "clock_every_s": 300,
    "window_max_s": 300,
    "min_year": 2025,
    "leak_every_s": 3600,
    "notify": True,  # persistent notifications; turn off when the install maps the event itself
}

# States of the per-device sensor.
BLOCKED, WINDOW, ALLOWED, ERROR = "bloqueada", "janela_aberta", "liberada", "erro"


# ---------------------------------------------------------------------------
# Pure helpers (unit tested)
# ---------------------------------------------------------------------------


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_") or "device"


def rules_for(ip: str, domains: list[str]) -> list[str]:
    return [f"||{d.strip().lower()}^$client={ip}" for d in domains if d.strip()]


def merge_rules(current: list[str], slug: str, ip: str, domains: list[str], block: bool) -> list[str]:
    """Return the AdGuard user rules with this device's block added or removed.

    Removes this device's marker (current and legacy) and any rule that names its
    IP as client for one of its domains, then appends the block when asked.
    Everything else keeps its order.
    """
    mine = set(rules_for(ip, domains))
    markers = {f"{MARK} {slug}"} | {f"{m} {slug}" for m in LEGACY_MARKS}
    rest = [r for r in current if r not in mine and r not in markers]
    if block:
        rest += [f"{MARK} {slug}"] + rules_for(ip, domains)
    return rest


def rules_present(current: list[str], ip: str, domains: list[str]) -> bool:
    return set(rules_for(ip, domains)) <= set(current)


_LABEL = re.compile(r"^[a-z0-9-]{1,63}$")
# Local suffixes: lookups that never reach the vendor cloud (reverse DNS, mDNS, DHCP search domains).
_LOCAL_SUFFIXES = ("arpa", "local", "lan", "home", "localdomain", "internal", "wlan0", "eth0")


def registrable_domain(name: str) -> str:
    """'a1-us.lifeaiot.com.' -> 'lifeaiot.com' (last two labels; good enough for cloud hosts).

    Returns "" for anything that is not a public host name (reverse lookups, local
    search domains such as 'x.arpa.home', names with odd characters).
    """
    parts = [p for p in (name or "").lower().rstrip(".").split(".") if p]
    if len(parts) < 2 or not all(_LABEL.match(p) for p in parts):
        return ""
    if "arpa" in parts or parts[-1] in _LOCAL_SUFFIXES or not parts[-1].isalpha():
        return ""
    return ".".join(parts[-2:])


def domains_from_querylog(entries: list[dict], ip: str) -> list[str]:
    """Registrable domains the device at `ip` looked up, most frequent first."""
    count: dict[str, int] = {}
    for e in entries:
        if str(e.get("client", "")) != ip:
            continue
        d = registrable_domain((e.get("question") or {}).get("name", ""))
        if d:
            count[d] = count.get(d, 0) + 1
    return [d for d, _ in sorted(count.items(), key=lambda kv: -kv[1])]


def onvif_time_envelope(user: str, password: str, nonce: bytes, created: str) -> str:
    """SOAP GetSystemDateAndTime with a WS-Security digest (some cameras demand auth even for it)."""
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    wsse = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
    wsu = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
    ptype = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
    etype = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary"
    return (
        '<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Header>'
        f'<Security s:mustUnderstand="1" xmlns="{wsse}"><UsernameToken><Username>{user}</Username>'
        f'<Password Type="{ptype}">{digest}</Password>'
        f'<Nonce EncodingType="{etype}">{base64.b64encode(nonce).decode()}</Nonce>'
        f'<Created xmlns="{wsu}">{created}</Created></UsernameToken></Security></s:Header>'
        '<s:Body><GetSystemDateAndTime xmlns="http://www.onvif.org/ver10/device/wsdl"/></s:Body></s:Envelope>'
    )


def year_from_onvif(xml: str) -> int | None:
    m = re.search(r"UTCDateTime>.*?Year>(\d{4})<", xml or "", re.S)
    return int(m.group(1)) if m else None


def onvif_credentials_from_frigate(raw_config: str, ip: str) -> tuple[str, str] | None:
    m = re.search(r"rtsp://([^:@/\s]+):(\S+?)@%s:" % re.escape(ip), raw_config or "")
    return (m.group(1), m.group(2)) if m else None


def outside_windows(logs: list[dict], windows: list[list[int]], before_ms: int = 60_000, after_ms: int = 300_000) -> list[dict]:
    """Cloud log entries that do not fall in any window (with margins: the cloud logs late)."""
    return [
        lg
        for lg in logs
        if not any(a - before_ms <= lg.get("event_time", 0) <= b + after_ms for a, b in windows)
    ]


# ---------------------------------------------------------------------------
# Guard
# ---------------------------------------------------------------------------


class PrivacyGuard:
    """Owns the stored config, the AdGuard rules and the per-device loop."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store = Store(hass, STORE_VERSION, STORE_KEY)
        self.adguards: list[dict] = []
        self.settings: dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.devices: dict[str, dict] = {}
        self.state: dict[str, dict] = {}  # runtime: sensor state + attributes per device_id
        self._windows: dict[str, asyncio.Task] = {}
        self._pass_lock = asyncio.Lock()
        self._unsub = None

    # ----- persistence -----
    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.adguards = data.get("adguards", [])
        self.settings = {**DEFAULT_SETTINGS, **data.get("settings", {})}
        self.devices = data.get("devices", {})

    async def async_save(self) -> None:
        await self._store.async_save(
            {"adguards": self.adguards, "settings": self.settings, "devices": self.devices}
        )

    # ----- lifecycle -----
    async def async_start(self) -> None:
        await self.async_load()
        self._unsub = async_track_time_interval(self.hass, self._async_tick, PASS_EVERY)
        self.hass.async_create_background_task(self.async_pass(), f"{DOMAIN}_privacy_first_pass")

    @callback
    def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        for task in self._windows.values():
            task.cancel()

    async def _async_tick(self, _now=None) -> None:
        await self.async_pass()

    # ----- AdGuard -----
    async def _ag(self, ag: dict, path: str, body: dict | None = None) -> Any:
        session = async_get_clientsession(self.hass)
        auth = aiohttp.BasicAuth(ag["username"], ag.get("password", "")) if ag.get("username") else None
        method = session.post if body is not None else session.get
        async with method(
            ag["url"].rstrip("/") + path, json=body, auth=auth, timeout=aiohttp.ClientTimeout(total=10)
        ) as r:
            r.raise_for_status()
            text = await r.text()
        return json.loads(text) if text.strip().startswith(("{", "[")) else text

    async def _ag_rules(self, ag: dict) -> list[str]:
        return (await self._ag(ag, "/control/filtering/status")).get("user_rules") or []

    async def async_apply(self, dev: dict, block: bool) -> bool:
        """Write (or remove) one device's rules on every AdGuard. True only if all succeeded."""
        ok = bool(self.adguards)
        for ag in self.adguards:
            try:
                cur = await self._ag_rules(ag)
                new = merge_rules(cur, dev["slug"], dev["ip"], dev["domains"], block)
                if new != cur:
                    await self._ag(ag, "/control/filtering/set_rules", {"rules": new})
                    _LOGGER.info("AdGuard %s: %s %s", ag.get("name"), "block" if block else "allow", dev["slug"])
            except Exception as exc:  # noqa: BLE001 - any failure means "not applied"
                ok = False
                _LOGGER.warning("AdGuard %s unreachable for %s: %s", ag.get("name"), dev["slug"], exc)
        return ok

    async def async_test_adguard(self, ag: dict) -> tuple[bool, str]:
        try:
            st = await self._ag(ag, "/control/status")
            return True, f"AdGuard {st.get('version', '?')}"
        except Exception as exc:  # noqa: BLE001
            return False, str(exc) or exc.__class__.__name__

    async def async_suggest_domains(self, ip: str) -> list[str]:
        """Domains the device looked up, from the AdGuard query logs."""
        entries: list[dict] = []
        for ag in self.adguards:
            try:
                q = await self._ag(ag, f"/control/querylog?search={ip}&limit=500")
                entries += q.get("data") or []
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("querylog %s: %s", ag.get("name"), exc)
        return domains_from_querylog(entries, ip)

    # ----- ONVIF clock (read only) -----
    async def _onvif_year(self, dev: dict) -> int | None:
        creds = await self._onvif_credentials(dev)
        if not creds:
            return None
        nonce = os.urandom(16)
        created = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = onvif_time_envelope(creds[0], creds[1], nonce, created)
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                f"http://{dev['ip']}:{dev.get('onvif_port', 5000)}/onvif/device_service",
                data=body.encode(),
                headers={"Content-Type": "application/soap+xml; charset=utf-8"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                xml = await r.text(errors="replace")
        except Exception:  # noqa: BLE001 - ONVIF closed or slow is not a clock verdict
            return None
        return year_from_onvif(xml)

    async def _onvif_credentials(self, dev: dict) -> tuple[str, str] | None:
        from . import _current_entry  # late import: avoids a cycle at module load

        entry = _current_entry(self.hass)
        url = await frigate_integration.resolve_url(self.hass, entry.data.get(CONF_FRIGATE_URL) if entry else None)
        if url:
            try:
                session = async_get_clientsession(self.hass)
                async with session.get(f"{url}/api/config/raw", timeout=aiohttp.ClientTimeout(total=10)) as r:
                    raw = await r.text()
                if raw.startswith('"'):
                    raw = json.loads(raw)
                found = onvif_credentials_from_frigate(raw, dev["ip"])
                if found:
                    return found
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("Frigate config for ONVIF credentials: %s", exc)
        pw = entry.data.get(CONF_ONVIF_DEFAULT_PASSWORD) if entry else None
        return (ONVIF_USERNAME, pw) if pw else None

    # ----- notifications / events -----
    def _fire(self, dev: dict, kind: str, **extra) -> None:
        self.hass.bus.async_fire(
            EVENT, {"type": kind, "device_id": dev["device_id"], "slug": dev["slug"], "name": dev["name"], **extra}
        )

    def _notify(self, dev: dict, key: str, title: str, message: str) -> None:
        if self.settings.get("notify", True):
            persistent_notification.async_create(
                self.hass, message, title=title, notification_id=f"{DOMAIN}_{key}_{dev['slug']}"
            )

    def _dismiss(self, dev: dict, key: str) -> None:
        if self.settings.get("notify", True):
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_{key}_{dev['slug']}")

    def _publish(self, dev: dict, state: str, **attrs) -> None:
        prev = self.state.get(dev["device_id"], {}).get("state")
        self.state[dev["device_id"]] = {
            "state": state,
            "ip": dev["ip"],
            "dominios": dev["domains"],
            "ano_do_relogio": dev.get("clock_year"),
            "ultima_janela": dev.get("last_window"),
            "bloqueado_desde": dev.get("blocked_since"),
            **attrs,
        }
        async_dispatcher_send(self.hass, SIGNAL_UPDATE, dev["device_id"])
        if prev != state:
            self._fire(dev, "state", state=state)

    # ----- device management (from the API) -----
    async def async_add_device(
        self, device_id: str, name: str, ip: str, domains: list[str], slug: str | None = None
    ) -> dict:
        slug = self.devices.get(device_id, {}).get("slug") or slugify(slug or name)
        taken = {d["slug"] for k, d in self.devices.items() if k != device_id}
        base, n = slug, 2
        while slug in taken:
            slug, n = f"{base}_{n}", n + 1
        dev = self.devices.get(device_id, {})
        new = device_id not in self.devices
        dev.update({"device_id": device_id, "slug": slug, "name": name, "ip": ip, "domains": domains})
        dev.setdefault("enabled", True)
        self.devices[device_id] = dev
        await self.async_save()
        if new:
            async_dispatcher_send(self.hass, SIGNAL_NEW, device_id)
        await self.async_pass(only=device_id)
        return dev

    async def async_remove_device(self, device_id: str) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False
        if (t := self._windows.pop(device_id, None)) is not None:
            t.cancel()
        ok = await self.async_apply(dev, False)
        self.devices.pop(device_id, None)
        self.state.pop(device_id, None)
        await self.async_save()
        async_dispatcher_send(self.hass, SIGNAL_UPDATE, device_id)
        return ok

    async def async_set_enabled(self, device_id: str, enabled: bool) -> None:
        dev = self.devices[device_id]
        dev["enabled"] = enabled
        if not enabled:
            dev["blocked_since"] = None
        await self.async_save()
        await self.async_pass(only=device_id)

    # ----- the loop -----
    async def async_pass(self, only: str | None = None) -> None:
        async with self._pass_lock:
            changed = False
            for dev in list(self.devices.values()):
                if only and dev["device_id"] != only:
                    continue
                if dev["device_id"] in self._windows:
                    continue  # a window is running for it
                try:
                    changed |= await self._pass_device(dev)
                except Exception as exc:  # noqa: BLE001 - one device must not stop the others
                    _LOGGER.exception("Privacy pass failed for %s: %s", dev.get("slug"), exc)
                    self._publish(dev, ERROR, erro=str(exc))
            if changed:
                await self.async_save()

    async def _pass_device(self, dev: dict) -> bool:
        now = time.time()
        if not dev.get("enabled", True):
            ok = await self.async_apply(dev, False)
            self._publish(dev, ALLOWED if ok else ERROR)
            return False
        changed = False
        if not dev.get("blocked_since"):
            dev["blocked_since"] = int(now * 1000)
            changed = True
        ok = await self.async_apply(dev, True)
        if now - dev.get("last_clock", 0) >= self.settings["clock_every_s"]:
            dev["last_clock"] = now
            year = await self._onvif_year(dev)
            dev["clock_year"] = year
            changed = True
            if year is not None and year < self.settings["min_year"]:
                self._windows[dev["device_id"]] = self.hass.async_create_background_task(
                    self._window(dev, year), f"{DOMAIN}_privacy_window_{dev['slug']}"
                )
                return changed
        if now - dev.get("last_leak", 0) >= self.settings["leak_every_s"]:
            changed |= await self._leak_check(dev, now)
        self._publish(dev, BLOCKED if ok else ERROR, **({} if ok else {"erro": "AdGuard sem resposta"}))
        return changed

    async def _window(self, dev: dict, year: int) -> None:
        """Open the cloud for one device until its clock is right (cap window_max_s), then block again."""
        t0 = time.time()
        cap = self.settings["window_max_s"]
        right = None
        try:
            _LOGGER.warning("%s: clock at year %s, opening the cloud window", dev["slug"], year)
            self._notify(
                dev, "clock", f"{dev['name']} perdeu o relógio interno",
                f"A câmera voltou com o relógio errado (ano {year}), provavelmente depois de falta de energia, e fica "
                f"sem vídeo. Abri a conversa dela com a nuvem só até o relógio acertar (no máximo {cap // 60} min); "
                "depois bloqueio de novo. Este aviso some sozinho.",
            )
            self._fire(dev, "window_opened", year=year)
            await self.async_apply(dev, False)
            self._publish(dev, WINDOW, motivo=f"relógio perdido (ano {year})",
                          desde=datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
            while time.time() - t0 < cap:
                await asyncio.sleep(10)
                y = await self._onvif_year(dev)
                if y and y >= self.settings["min_year"]:
                    right = y
                    break
        finally:
            # Re-block unless the device left the guard or was switched off meanwhile.
            still = self.devices.get(dev["device_id"]) is dev and dev.get("enabled", True)
            ok = await self.async_apply(dev, True) if still else True
            dur = int(time.time() - t0)
            dev.setdefault("windows", []).append([int(t0 * 1000), int(time.time() * 1000)])
            dev["windows"] = dev["windows"][-20:]
            dev["last_window"] = {
                "inicio": datetime.datetime.fromtimestamp(t0).astimezone().isoformat(timespec="seconds"),
                "duracao_s": dur,
                "acertou": bool(right),
            }
            dev["clock_year"] = right or year
            self._windows.pop(dev["device_id"], None)
            await self.async_save()
            if right:
                self._dismiss(dev, "clock")
                self._fire(dev, "window_closed", seconds=dur, clock_fixed=True)
            else:
                self._notify(
                    dev, "clock", f"{dev['name']} perdeu o relógio interno",
                    f"Abri a nuvem por {dur // 60} min e o relógio não acertou; bloqueei de novo e tento na próxima "
                    f"volta ({self.settings['clock_every_s'] // 60} min). Se continuar, veja se a câmera está ligada e no Wi-Fi.",
                )
                self._fire(dev, "clock_not_fixed", seconds=dur)
                self._fire(dev, "window_closed", seconds=dur, clock_fixed=False)
            if still:
                self._publish(dev, BLOCKED if ok else ERROR)

    async def _leak_check(self, dev: dict, now: float) -> bool:
        from . import _build_creds, _current_entry  # late import: avoids a cycle at module load

        entry = _current_entry(self.hass)
        creds: TuyaCredentials | None = _build_creds(entry.data) if entry else None
        if not creds:
            return False
        since = max(dev["blocked_since"], dev.get("leak_until", 0))
        try:
            res = await self.hass.async_add_executor_job(
                cloud_block.leak_check, creds, dev["device_id"], since, "1,7", 50
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Leak check failed for %s: %s", dev["slug"], exc)
            return False
        dev["last_leak"] = now
        dev["leak_until"] = int(now * 1000)
        out = outside_windows(res.get("logs", []), dev.get("windows", []))
        dev["leak"] = {"quando": int(now * 1000), "fora_da_janela": len(out)}
        if out:
            codes = sorted({lg.get("code") or "online" for lg in out})[:8]
            _LOGGER.warning("%s: %d cloud contacts outside windows: %s", dev["slug"], len(out), codes)
            self._notify(
                dev, "leak", f"{dev['name']} falou com a nuvem fora da janela",
                f"A nuvem Tuya registrou {len(out)} contato(s) com o bloqueio ligado ({', '.join(codes)}). "
                "O aparelho pode usar endereços fixos: bloqueie o IP dele para a internet no roteador.",
            )
            self._fire(dev, "leak", count=len(out), codes=codes)
        return True
