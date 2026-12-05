# Changelog

## 0.9.0

Per-device "high privacy" through AdGuard Home, replacing the Tuya Proxy Companion block:

- New privacy guard (`privacy_guard.py`): for each guarded device, AdGuard user rules valid only
  for its IP (`||<domain>^$client=<ip>`, under a `! tuya_wizard <slug>` marker) are written
  directly to every registered AdGuard (main and reserve DNS), keeping all other user rules.
  Re-checked every minute; if an AdGuard does not answer the state is "erro" and nothing is opened.
- Clock window: every 5 min the camera's clock is read over ONVIF (read only; credentials from
  the Frigate config, else the default ONVIF password). A year below 2025 (power loss on cheap
  cameras that only set the time through the cloud) opens the cloud for that device only until
  the clock is right (at most 5 min), with a notification that clears itself.
- Leak check every hour: Tuya cloud log entries (online and reports) outside the windows raise a
  notification.
- Entities per guarded device: `switch.alta_privacidade_<slug>` (on = blocked) and
  `sensor.guarda_privacidade_<slug>` (`bloqueada` / `janela_aberta` / `liberada` / `erro`).
- Event `tuya_wizard_privacy` (`window_opened`, `window_closed`, `clock_not_fixed`, `leak`,
  `state`) so an install can add its own reactions (router firewall rule, its own alert queue);
  the built-in notifications can be turned off (`notify` setting).
- Cloud tab rewritten: AdGuard list (passwords never sent back to the page), "Proteger" with
  domain suggestions from the AdGuard query log, block/allow, leak check, remove from the guard.
- `cloud_block` keeps only the leak check (now with log types, size and the raw logs).

## 0.8.0

Camera setup in Frigate without manual fixes:

- Local enable reads the camera's real answers: DP 238 (`{"res": "ok"}`, or `errcode` 1 = old
  password does not match, 2 = invalid new password) is shown instead of a fixed "ok"; DP 239
  is read before (the password step is skipped when it is already set) and after (a warning
  explains that ONVIF may turn off at the next reboot and how to fix it in the Smart Life app);
  DP 237 is read back at the end.
- The RTSP probe keeps trying for up to 60 s after ONVIF is enabled (cameras restart their RTSP
  server for a while after the password write).
- The camera's sub-stream (`stream1` / `onvif2`) is used for detection and the main stream for
  recording; the detection size follows the sub-stream.
- The server is checked before writing the camera: Frigate's `/api/vainfo` and the stream codec
  decide `hwaccel_args` (`preset-vaapi` when VA-API decodes the codec, `[]` otherwise, since a
  hardware preset that does not work leaves the camera with no image). The detector in use is
  reported.
- Re-adding a camera keeps its existing tuning (objects, zones, record retention, detect fps);
  only the inputs, detect size and hwaccel are set.
- Frigate is restarted after saving and the step only reports success once the camera's frames
  arrive (up to 90 s).
- Warnings show as ⚠️ in the provisioning log.

## 0.7.5

- Model catalog (`catalogo.py`): each Tuya product (product_id) gets one JSON file with the full
  thing model (`/v2.0/cloud/thing/<device_id>/model`), so vendor DPs that the short cloud
  specification hides (raw phase data, unnamed "DP 1xx") are described with code, type, unit,
  scale and range. Known products are read from the file (no cloud call); unknown ones are fetched
  once, probed on the LAN and saved with `"revisado": false` for the user to review names.
  Files live in `<config>/tuya_wizard/modelos/`; the integration also reads a bundled `modelos/` folder (empty for now).
- Scale and unit are passed to LocalTuya (`scaling` = 10^-scale), so energy and power readings
  come out in the right magnitude.
- Values `0` and `False` are no longer dropped when reading the device locally.
- A `temp_value` DP with a °C unit is named "Temperatura" (not "Temperatura de cor").
- Read-only DPs are created as sensors only.

## 0.7.4

- Frigate step: the RTSP probe no longer fails on cameras that send non-UTF-8
  bytes in the SDP (ffprobe output is decoded leniently; before, the decode
  error made every candidate look like "no stream").
- Frigate step: reading `/api/config/raw` accepts the JSON-encoded string that
  Frigate 0.18 serves as `text/plain` (and plain YAML), instead of requiring an
  `application/json` content type.

## 0.7.3

- Removing a device now also removes it from the Tuya Proxy Companion when it was
  registered there (cameras), so the Companion stops proxying/blocking a device
  that no longer exists in Home Assistant.

## 0.7.2

- The home list now comes from the credentials typed in the form ("Carregar
  casas" button; `POST /api/tuya_wizard/homes` with `credentials`), so the home
  is chosen after the key and secret. Changing the credentials asks to reload
  the list; discovery uses the same credentials and requires a loaded home.
- The last home used is remembered per account (Client ID) on the server and
  comes pre-selected ("última usada"); no more global default.
- Wrong credentials show "Nenhuma casa encontrada" instead of an empty list.

## 0.7.1

- Default Tuya home saved on the server (`GET/POST /api/tuya_wizard/homes`,
  private store `tuya_wizard.prefs`): every browser starts on the same home, the
  default comes first and is marked "padrão". Choosing another home asks whether
  it becomes the default; "Todas as casas" warns that installer accounts also see
  their clients' homes.

## 0.7.0

- Motion binary sensor per camera registered in the Tuya Proxy Companion
  (`binary_sensor.movimento_da_camera_<slug>`, device class motion): polls
  Frigate's event API every 10 s for the Companion's manual "motion" events and
  stays on for 30 s after each one. Attributes: last event, events today, source.
- Unit tests (`tests/test_units.py`, stdlib unittest; pytest-compatible) for DP
  mapping, discovery filters, home listing, Companion sync comparison and the
  cloud leak check; see `TESTING.md`.

## 0.6.0

- New "Nuvem" (cloud) tab: per-device cloud block through the Tuya Proxy
  Companion (`GET/POST /api/tuya_wizard/cloud`), available only when the
  Companion is running. Devices added only for the block leave the Companion
  again when unblocked (each entry keeps a local connection open).
- The tab explains the limits learned in the field: the ARP-based block can
  leak; Tuya cameras validate the cloud TLS certificate and many stop detecting
  motion without the cloud; the block stops if Home Assistant/the Companion is
  down and is re-applied when they return.
- Router help: reserve a fixed IP and block it to the internet (generic steps
  plus Vivo/MitraStar, TP-Link, Intelbras and OpenWrt), or use an IoT Wi-Fi
  without internet.
- Leak check: reads the device's cloud log and reports anything the cloud
  received after the block started.

## 0.5.0

- Home selector: the page lists the Tuya homes (spaces) the cloud project sees
  (`GET /api/tuya_wizard/homes`) and discovery shows only the chosen home's
  devices. Installer accounts also see client homes; homes without read
  permission are labelled as such. The last choice is remembered per browser.
- Discovery uses the credentials saved in the config entry; the page no longer
  sends the secret on every scan.
- Device names in Portuguese for common DP codes (cameras, switches, lights,
  breakers), with the code in Title Case as fallback.
- Raw / long-payload DPs (event pictures and messages, e.g. `movement_detect_pic`,
  `alarm_message`, `initiative_message`) are left out of LocalTuya: they exceed
  Home Assistant's 255-char state limit. Camera events come via the Companion.
- Re-provisioning updates the existing LocalTuya device (new IP, local key or
  DP list after re-pairing) instead of skipping it.

## 0.4.0

- Tuya Proxy Companion: the wizard now stores the camera list in Home Assistant
  (`.storage/tuya_wizard.companion`) and re-sends it whenever the add-on loses it
  (checked every 5 minutes and 30 s after startup). Cameras provisioned by the
  wizard are registered automatically (local motion events -> Frigate). The list
  already present in the add-on is adopted on first run.
- Cloud block stays off by default: Tuya cameras validate the cloud TLS
  certificate, so the Companion cannot impersonate the cloud, and many cameras
  stop detecting motion without it.
- Frigate step: RTSP probe retries (4 x 5 s) because cameras restart their RTSP
  server right after the ONVIF password is written.

