"""Tuya cloud leak check: what the cloud received from a device after a time.

The per-device block itself lives in privacy_guard (AdGuard rules per device
IP). This module only reads the device's cloud log: anything the cloud
received while the block was on (outside the clock windows) means the block
is leaking.
"""

from __future__ import annotations

import time

import tinytuya

from .models import TuyaCredentials


def leak_check(
    creds: TuyaCredentials, device_id: str, since_ms: int, types: str = "7", size: int = 20
) -> dict:
    """Blocking. Cloud log entries of `types` received after `since_ms`.

    Types: 1 = online, 7 = data report (see Tuya "device log" API).
    """
    c = tinytuya.Cloud(
        apiRegion=creds.region, apiKey=creds.access_id, apiSecret=creds.access_secret
    )
    now_ms = int(time.time() * 1000)
    res = c.cloudrequest(
        f"/v1.0/devices/{device_id}/logs",
        query={"type": types, "start_time": since_ms, "end_time": now_ms, "size": size},
    ) or {}
    logs = (res.get("result") or {}).get("logs") or []
    return {
        "ok": bool(res.get("success", True)),
        "leaking": bool(logs),
        "count": len(logs),
        "last": max((log.get("event_time", 0) for log in logs), default=None),
        "codes": sorted({log.get("code", "") for log in logs})[:10],
        "logs": logs,
    }
