"""Frigate/go2rtc integration — configures camera audio+video streaming.

Optional and skipped entirely when no Frigate URL is configured (it varies
per installation and can't be guessed). When set, adds/updates a go2rtc
stream + Frigate camera block for a provisioned camera device using the
"ffmpeg:...#video=copy#audio=opus" recipe: several Tuya IPC cameras' raw
RTSP audio (PCM mu-law) isn't tagged correctly by the container formats
go2rtc's ffmpeg producer uses internally and gets silently dropped unless
told to transcode to a properly-tagged codec — Opus, which also happens to
be WebRTC's native audio codec, so the browser needs no further
transcoding to play it back live.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time

import aiohttp
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import ONVIF_USERNAME
from .models import DeviceInfo

_LOGGER = logging.getLogger(__name__)

# Common default when Frigate runs as a HA OS add-on with host networking
# on the same machine as HA Core — tried only when no URL was configured.
DEFAULT_FRIGATE_URL = "http://localhost:5000"


async def resolve_url(hass: HomeAssistant, configured_url: str | None) -> str | None:
    """Return the Frigate URL to use, or None to skip Frigate integration.

    An explicitly configured URL is trusted as-is (no health check — if
    it's wrong, the caller should see a real error, not a silent skip).
    With nothing configured, probe the common HA-OS-addon default and use
    it only if it actually answers: most installs have no Frigate at all,
    and that must stay a silent no-op, not surface as an error.
    """
    if configured_url:
        return configured_url.rstrip("/")

    session = async_get_clientsession(hass)
    try:
        async with session.get(
            f"{DEFAULT_FRIGATE_URL}/api/version",
            timeout=aiohttp.ClientTimeout(total=3),
        ) as resp:
            if resp.status == 200:
                return DEFAULT_FRIGATE_URL
    except Exception as exc:
        _LOGGER.debug("No Frigate found at default URL: %s", exc)
    return None

# (port, path) conventions seen across Tuya-ecosystem IPC cameras so far —
# tried in order until one responds with a real video stream. Different
# camera models/firmwares use different conventions; there's no single
# universal one, so this list is expected to grow as more models are seen.
_RTSP_CANDIDATES: list[tuple[int, str]] = [
    (8554, "stream0"),
    (554, "onvif1"),
    (554, "stream1"),
]


# Sub-stream conventions paired with each main path: detection runs on the small
# stream (as Frigate recommends) and recording keeps the full-resolution one.
_SUB_PATHS: dict[str, list[str]] = {
    "stream0": ["stream1"],
    "onvif1": ["onvif2"],
    "stream1": [],
}

# How long to keep probing right after ONVIF was enabled: several cameras take
# up to ~60 s to open the RTSP server after the password write.
_RTSP_WAIT_S = 60.0
_RTSP_RETRY_S = 5.0

# Frames must arrive within this time after the Frigate restart.
_FRAMES_WAIT_S = 90.0


def _ffprobe_streams(url: str) -> list[dict]:
    """Blocking. Return ffprobe's stream list (codec_type, codec_name, width, height) at url."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-rtsp_transport", "tcp",
                "-timeout", "5000000",
                "-show_entries", "stream=codec_type,codec_name,width,height",
                "-of", "json",
                url,
            ],
            capture_output=True,
            timeout=10,
        )
        # Some cameras (e.g. EKAZA T5293) send non-UTF-8 bytes in the SDP that ffprobe echoes on
        # stderr; text=True made subprocess raise UnicodeDecodeError and the probe wrongly
        # reported "no stream". Decode leniently and only parse stdout (the JSON).
        data = json.loads(result.stdout.decode("utf-8", "replace") or "{}")
        return list(data.get("streams", []))
    except Exception as exc:
        _LOGGER.debug("ffprobe failed for %s: %s", url, exc)
        return []


def _ffprobe_codec_types(url: str) -> set[str]:
    """Blocking. Return the set of codec_types (video/audio) ffprobe finds at url."""
    return {s.get("codec_type") for s in _ffprobe_streams(url)}


def _video_of(streams: list[dict]) -> dict | None:
    return next((s for s in streams if s.get("codec_type") == "video"), None)


def _probe_rtsp(
    ip: str,
    password: str,
    wait_s: float = _RTSP_WAIT_S,
    retry_s: float = _RTSP_RETRY_S,
    probe=_ffprobe_streams,
    sleep=time.sleep,
    clock=time.monotonic,
) -> dict | None:
    """Blocking. Find the main stream (and a sub-stream, when there is one).

    Keeps trying for up to wait_s: right after the local-enable step writes the
    ONVIF password many cameras restart their RTSP server, and a single probe in
    that window wrongly reports "no stream". Returns
    {"port", "path", "video": {...}, "sub_path", "sub_video"} or None.
    """
    deadline = clock() + wait_s
    while True:
        for port, path in _RTSP_CANDIDATES:
            base = f"rtsp://{ONVIF_USERNAME}:{password}@{ip}:{port}/"
            video = _video_of(probe(base + path))
            if not video:
                continue
            found = {"port": port, "path": path, "video": video, "sub_path": None, "sub_video": None}
            for sub in _SUB_PATHS.get(path, []):
                sub_video = _video_of(probe(base + sub))
                if sub_video:
                    found.update(sub_path=sub, sub_video=sub_video)
                    break
            return found
        if clock() + retry_s > deadline:
            return None
        sleep(retry_s)


# vainfo profile names that decode each ffprobe codec_name.
_VAAPI_PROFILES = {
    "h264": ("VAProfileH264Main", "VAProfileH264High", "VAProfileH264ConstrainedBaseline"),
    "hevc": ("VAProfileHEVCMain",),
}


def choose_hwaccel(vainfo: dict | None, codec: str | None) -> tuple[str | list, str]:
    """Pick the camera's ffmpeg hwaccel_args from Frigate's /api/vainfo and the stream codec.

    Returns (hwaccel_args, explanation). Without a working VA-API decoder for the
    codec it returns [] (software decoding): a hardware preset that does not work
    makes Frigate show no image at all (ffmpeg error -38), which is worse than
    using some CPU.
    """
    codec = (codec or "").lower()
    if not vainfo or vainfo.get("return_code") != 0:
        return [], "sem aceleração de vídeo no servidor (VA-API indisponível): decodificação pela CPU"
    out = str(vainfo.get("stdout", ""))
    profiles = _VAAPI_PROFILES.get(codec)
    if not profiles:
        return [], f"codec {codec or 'desconhecido'} sem decodificador VA-API conhecido: decodificação pela CPU"
    lines = [ln for ln in out.splitlines() if "VAEntrypointVLD" in ln]
    if any(p in ln for ln in lines for p in profiles):
        return "preset-vaapi", f"aceleração VA-API para {codec.upper()} encontrada no servidor"
    return [], f"o gráfico do servidor não decodifica {codec.upper()} por VA-API: decodificação pela CPU"


def _detector_summary(config: dict) -> str:
    detectors = config.get("detectors") or {}
    kinds = sorted({str((d or {}).get("type", "cpu")) for d in detectors.values()}) or ["cpu"]
    return "detector " + ", ".join(kinds)


def build_camera_config(
    config: dict,
    slug: str,
    main_url: str,
    sub_url: str | None,
    hwaccel_args,
    detect_size: tuple[int, int],
) -> dict:
    """Return config with this camera's go2rtc streams and Frigate block added or updated.

    Only the stream inputs, detect size and hwaccel are set; anything else already in the
    camera block (objects, zones, record retention, motion masks) is kept, so re-adding a
    camera never undoes manual tuning.
    """
    streams = config.setdefault("go2rtc", {}).setdefault("streams", {})
    streams[slug] = [f"ffmpeg:{main_url}#video=copy#audio=opus"]
    if sub_url:
        streams[f"{slug}_sub"] = [f"ffmpeg:{sub_url}#video=copy"]
    else:
        streams.pop(f"{slug}_sub", None)

    inputs = [{"path": f"rtsp://127.0.0.1:8554/{slug}", "roles": ["record"] if sub_url else ["record", "detect"]}]
    if sub_url:
        inputs.append({"path": f"rtsp://127.0.0.1:8554/{slug}_sub", "roles": ["detect"]})

    camera = config.setdefault("cameras", {}).setdefault(slug, {})
    ffmpeg = camera.setdefault("ffmpeg", {})
    ffmpeg["inputs"] = inputs
    ffmpeg["hwaccel_args"] = hwaccel_args
    detect = camera.setdefault("detect", {})
    detect.update({"width": detect_size[0], "height": detect_size[1]})
    detect.setdefault("fps", 5)
    camera.setdefault("record", {}).setdefault("enabled", True)
    return config


def _detect_size(found: dict) -> tuple[int, int]:
    """Detection resolution: the sub-stream's own size, else 640x360 (scaled from the main)."""
    sub = found.get("sub_video") or {}
    w, h = sub.get("width"), sub.get("height")
    if isinstance(w, int) and isinstance(h, int) and 0 < w <= 1280 and 0 < h <= 720:
        return w, h
    return 640, 360


async def _get_json(session, url: str, timeout: float = 10):
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
        if resp.status != 200:
            return None
        return await resp.json(content_type=None)


async def _wait_frames(session, frigate_url: str, slug: str, wait_s: float = _FRAMES_WAIT_S) -> bool:
    """After a restart, wait until Frigate reports frames for this camera."""
    loop_deadline = time.monotonic() + wait_s
    while time.monotonic() < loop_deadline:
        await asyncio.sleep(5)
        try:
            stats = await _get_json(session, f"{frigate_url}/api/stats", timeout=5)
        except Exception:  # noqa: BLE001 - Frigate is still restarting
            continue
        cam = ((stats or {}).get("cameras") or {}).get(slug) or {}
        if float(cam.get("camera_fps") or 0) > 0:
            return True
    return False


async def configure_camera(
    hass: HomeAssistant,
    frigate_url: str,
    device: DeviceInfo,
    password: str,
    restart: bool = True,
) -> tuple[bool, str]:
    """Add/update this device's go2rtc streams + Frigate camera block, then restart and check.

    Checks the server first (VA-API decoder for the camera's codec, detector in use) and
    picks the camera's hwaccel from that. Uses the camera's sub-stream for detection when
    it has one. With restart=True, Frigate is restarted (this briefly interrupts every
    camera's recording) and the result only says "ok" once frames arrive.
    """
    if not device.ip:
        return False, "IP do dispositivo desconhecido"

    found = await hass.async_add_executor_job(_probe_rtsp, device.ip, password)
    if found is None:
        return False, (
            f"Nenhuma porta/caminho RTSP conhecido respondeu nessa câmera em {int(_RTSP_WAIT_S)} s. "
            "Confira se o ONVIF está ligado e se a senha foi aceita."
        )

    session = async_get_clientsession(hass)
    try:
        async with session.get(f"{frigate_url}/api/config/raw") as resp:
            # Frigate 0.18 answers a JSON-encoded string but labels it text/plain; older versions
            # used application/json. Accept both (and plain YAML) instead of trusting the header.
            body = await resp.text()
            try:
                decoded = json.loads(body)
                raw_text = decoded if isinstance(decoded, str) else body
            except ValueError:
                raw_text = body
    except Exception as exc:
        return False, f"Falha ao ler config do Frigate: {exc}"

    try:
        vainfo = await _get_json(session, f"{frigate_url}/api/vainfo", timeout=15)
    except Exception as exc:  # noqa: BLE001 - treated as "no hardware acceleration"
        _LOGGER.debug("vainfo failed: %s", exc)
        vainfo = None

    config = yaml.safe_load(raw_text) or {}
    slug = device.slug
    hwaccel, hw_note = choose_hwaccel(vainfo, (found["video"] or {}).get("codec_name"))
    base = f"rtsp://{ONVIF_USERNAME}:{password}@{device.ip}:{found['port']}/"
    sub_url = base + found["sub_path"] if found["sub_path"] else None
    detect_size = _detect_size(found)
    build_camera_config(config, slug, base + found["path"], sub_url, hwaccel, detect_size)

    main = found["video"] or {}
    summary = (
        f"porta {found['port']}/{found['path']} "
        f"({main.get('codec_name', '?')} {main.get('width', '?')}×{main.get('height', '?')}); "
        + (f"detecção no stream {found['sub_path']} {detect_size[0]}×{detect_size[1]}" if sub_url
           else f"sem stream secundário: detecção no principal reduzido para {detect_size[0]}×{detect_size[1]}")
        + f"; {hw_note}; {_detector_summary(config)}"
    )

    new_raw = yaml.safe_dump(config, sort_keys=False)
    try:
        async with session.post(
            f"{frigate_url}/api/config/save",
            params={"save_option": "restart" if restart else "saveonly"},
            data=new_raw.encode("utf-8"),
            headers={"Content-Type": "text/plain"},
        ) as resp:
            if resp.status != 200:
                detail = await resp.text()
                return False, f"Frigate rejeitou a configuração: {detail}"
    except Exception as exc:
        return False, f"Falha ao salvar configuração do Frigate: {exc}"

    if not restart:
        return True, f"Câmera '{slug}' gravada no Frigate ({summary}) — reinicie o Frigate para aplicar"
    if await _wait_frames(session, frigate_url, slug):
        return True, f"Câmera '{slug}' no Frigate e com imagem ({summary})"
    return False, (
        f"Câmera '{slug}' gravada e Frigate reiniciado, mas não chegaram quadros em {int(_FRAMES_WAIT_S)} s "
        f"({summary}). Veja o log do Frigate."
    )
