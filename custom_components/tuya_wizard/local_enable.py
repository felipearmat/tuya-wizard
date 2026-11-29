"""Generic local capability enablement.

Some Tuya devices ship with local-control features (e.g. a camera's ONVIF
server) disabled by default; enabling them is itself a local DP write, not
part of the device's normal DP set exposed to LocalTuya. Ported from the DP
recipe ekaza-wizard uses for its camera line (DP 237/238/134) and made
declarative per device `category` so other device types can register their
own profile without touching the write logic.
"""

from __future__ import annotations

import json
import logging

import tinytuya

from .const import CAMERA_CATEGORIES
from .models import DeviceInfo, StepResult

_LOGGER = logging.getLogger(__name__)

# DP writes that unlock local control on Tuya's camera/IPC line — same
# profile for every category in CAMERA_CATEGORIES, since they share the same
# underlying IPC DP layout. kind="dp" writes a fixed value. kind="password_dp"
# writes a {"old": ..., "new": ...} JSON blob, trying "" first (factory
# default) then the supplied secret again (already-configured / re-provision
# case).
_CAMERA_PROFILE: list[dict] = [
    {"dp": 237, "kind": "dp", "value": True, "label": "Ativar ONVIF"},
    {"dp": 238, "kind": "password_dp", "label": "Definir senha ONVIF"},
    {"dp": 134, "kind": "dp", "value": True, "label": "Detecção de movimento nativa"},
]

# Tuya device `category` -> ordered list of DP writes that unlock local
# control. Other device types can register their own profile here without
# touching the write logic in apply()/_write_password_dp() below.
_CAPABILITY_PROFILES: dict[str, list[dict]] = {
    category: _CAMERA_PROFILE for category in CAMERA_CATEGORIES
}


def has_profile(category: str) -> bool:
    return category in _CAPABILITY_PROFILES


def requires_secret(category: str) -> bool:
    return any(
        entry["kind"] == "password_dp"
        for entry in _CAPABILITY_PROFILES.get(category, [])
    )


def _is_error(result: object) -> str | None:
    if isinstance(result, dict) and result.get("Error"):
        return str(result["Error"])
    return None


# DP 238 answers with a JSON string: {"res": "ok"} on success or {"errcode": N} on failure.
_PASSWORD_ERRORS = {
    1: "a senha antiga não confere",
    2: "a senha nova é inválida para a câmera",
}


def _dp_value(result: object, dp_id: int) -> object:
    """Return dp_id's value from a tinytuya set_value()/status() reply, if present."""
    if isinstance(result, dict):
        dps = result.get("dps") or {}
        return dps.get(str(dp_id), dps.get(dp_id))
    return None


def _is_true(value: object) -> bool:
    return value is True or str(value).strip().lower() in ("true", "1")


def _password_answer(raw: object) -> tuple[bool | None, str]:
    """Interpret DP 238's reply: (True, "") ok, (False, reason) refused, (None, "") no answer."""
    if raw is None:
        return None, ""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None, ""
    if not isinstance(data, dict):
        return None, ""
    if str(data.get("res", "")).lower() == "ok":
        return True, ""
    if "errcode" in data:
        code = data.get("errcode")
        try:
            code = int(code)
        except (TypeError, ValueError):
            pass
        return False, _PASSWORD_ERRORS.get(code, f"a câmera recusou (código {code})")
    return None, ""


def _write_password_dp(dev: tinytuya.Device, dp_id: int, secret: str) -> str:
    """Write the ONVIF password and return the camera's real answer as a detail text.

    Tries "" first (factory default) then the secret itself (already-configured /
    re-provision case). Raises RuntimeError when the camera refuses both.
    """
    last_error = "sem resposta do dispositivo"
    for old in ("", secret):
        result = dev.set_value(dp_id, json.dumps({"old": old, "new": secret}))
        error = _is_error(result)
        if error is not None:
            last_error = error
            continue
        ok, reason = _password_answer(_dp_value(result, dp_id))
        if ok:
            return "a câmera confirmou a senha nova"
        if ok is False:
            last_error = reason
            continue
        # No DP 238 echo in the reply: the write went through, but the camera did not say.
        return "gravada (a câmera não devolveu confirmação)"
    raise RuntimeError(last_error)


def _read_dps(dev: tinytuya.Device) -> dict:
    try:
        status = dev.status()
    except Exception as exc:  # noqa: BLE001 - a failed read only means "unknown"
        _LOGGER.debug("status() failed: %s", exc)
        return {}
    if not isinstance(status, dict) or _is_error(status):
        return {}
    return {str(k): v for k, v in (status.get("dps") or {}).items()}


# DP 239 tells whether the ONVIF password was ever set; while it is false many
# cameras turn ONVIF off again at the next reboot.
_PASSWORD_SET_DP = "239"
_ONVIF_DP = "237"
_ONVIF_OFF_HINT = (
    "A câmera ainda diz que a senha ONVIF não foi definida (DP 239 = falso): o ONVIF pode "
    "desligar no próximo reinício dela. Ative o ONVIF no app Smart Life usando a senha padrão "
    "do Wizard e clique em tentar de novo."
)


def apply(device: DeviceInfo, secret: str | None) -> list[StepResult]:
    """Run this device's capability profile, if any.

    Blocking (opens a local socket) — call via hass.async_add_executor_job.
    """
    profile = _CAPABILITY_PROFILES.get(device.category, [])
    if not profile or not device.ip:
        return []

    dev = tinytuya.Device(
        device.device_id,
        device.ip,
        device.local_key,
        version=float(device.protocol_version),
    )
    dev.set_socketTimeout(5)

    before = _read_dps(dev)
    results: list[StepResult] = []
    for entry in profile:
        label = entry["label"]
        try:
            if entry["kind"] == "password_dp":
                if not secret:
                    results.append(
                        StepResult(
                            step=label,
                            status="skip",
                            detail="Nenhuma senha padrão informada",
                        )
                    )
                    continue
                if _is_true(before.get(_PASSWORD_SET_DP)):
                    # Re-provision: rewriting would only risk an "old password" error.
                    results.append(
                        StepResult(step=label, status="skip", detail="Senha ONVIF já definida na câmera (DP 239)")
                    )
                    continue
                detail = _write_password_dp(dev, entry["dp"], secret)
                after = _read_dps(dev)
                if _PASSWORD_SET_DP in after and not _is_true(after.get(_PASSWORD_SET_DP)):
                    results.append(StepResult(step=label, status="warn", detail=f"{detail}. {_ONVIF_OFF_HINT}"))
                    continue
                results.append(StepResult(step=label, status="ok", detail=detail))
                continue
            error = _is_error(dev.set_value(entry["dp"], entry["value"]))
            if error:
                raise RuntimeError(error)
            results.append(StepResult(step=label, status="ok"))
        except Exception as exc:
            _LOGGER.debug(
                "Local-enable DP %s failed for %s: %s",
                entry["dp"],
                device.device_id[:8],
                exc,
            )
            results.append(StepResult(step=label, status="error", detail=str(exc)))

    # Read DP 237 back: a camera can accept the write and still report ONVIF off.
    final = _read_dps(dev)
    if _ONVIF_DP in final and not _is_true(final.get(_ONVIF_DP)):
        results.append(
            StepResult(step="Conferir ONVIF", status="warn", detail="A câmera ainda informa o ONVIF desligado (DP 237).")
        )

    return results
