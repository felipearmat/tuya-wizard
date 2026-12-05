# Tuya Wizard

[![hassfest](https://github.com/felipearmat/tuya-wizard/actions/workflows/validate.yml/badge.svg)](https://github.com/felipearmat/tuya-wizard/actions/workflows/validate.yml)

A Home Assistant custom integration that discovers your Tuya devices (cloud + local network) and provisions them into [LocalTuya](https://github.com/rospogrigio/localtuya), so they're controlled entirely over your LAN instead of through Tuya's cloud.

## What it does

- **Discovery**: queries your Tuya IoT Platform project for devices, scans the local network for their IPs, and pulls each device's full DP (data point) schema from the cloud so every controllable feature — not just whatever happens to be reporting live — gets exposed.
- **Provisioning**: writes the discovered devices straight into your existing LocalTuya config entry. No manual LocalTuya YAML/UI editing.
- **Local capability enablement**: some devices (e.g. cameras) ship with local-control features such as ONVIF disabled by default; the wizard enables them via a local DP write during provisioning, using a password you provide.
- **Model catalog**: each product gets a JSON file with its full thing model (vendor DPs the short cloud specification hides, with code, type, unit, scale and range), so energy/power readings reach LocalTuya with the right scale and read-only DPs become sensors. New products are learned into `<config>/tuya_wizard/modelos/` (reviewed files can also be placed in a `modelos/` folder inside the integration; none ship yet).
- **Cameras in Frigate** (optional, when Frigate is found): after enabling ONVIF it reports the camera's real answer to the password change (DP 238/239), waits for the RTSP server, uses the sub-stream for detection, picks `hwaccel_args` from the server's VA-API support, keeps any tuning already in the camera block, restarts Frigate and only reports success once frames arrive.
- **Tuya Proxy Companion**: cameras are registered in the [Tuya Proxy Companion](https://github.com/felipearmat/tuya-proxy-companion) add-on (local motion events into Frigate), if it is installed.
- **High privacy (cloud tab)**: block a device from the Tuya cloud through AdGuard Home (rules only for its IP, on every AdGuard you use), with an automatic short window when a camera loses its clock, an hourly leak check, a switch and a state sensor per device, and the `tuya_wizard_privacy` event for your own automations.
- **Homes**: choose which Tuya home to discover after entering the credentials; the last choice per account is remembered.
- **Card generation**: automatically generates and deploys a generic Lovelace card per provisioned device, rendering the right control (toggle/dropdown/slider) for each DP type.
- **Removal**: cleanly removes a device from LocalTuya (and from the Companion, for cameras) and its orphaned entity/device registry entries.

## Requirements

- [LocalTuya](https://github.com/rospogrigio/localtuya) already installed and configured with at least one config entry (Tuya Wizard adds devices into it, it doesn't replace it).
- A Tuya IoT Platform project (Cloud > Development in [iot.tuya.com](https://iot.tuya.com)) with your devices linked to it, for its `Client ID` / `Client Secret` — needed to discover devices and pull their DP schema.

## Installation

Via [HACS](https://hacs.xyz/): add this repository as a custom repository, install "Tuya Wizard", restart Home Assistant, then add the integration from **Settings > Devices & Services**.

## Configuration

Set your Tuya IoT Platform credentials during setup, or later via **Settings > Devices & Services > Tuya Wizard > Configure**.

## Status

Working end to end from the side-panel UI (`static/index.html`): discovery, provisioning, local enable, Frigate, Companion, cloud tab, cards and removal. Planned next (0.8.1): a per-device "retry Frigate" button, marking already-added devices in discovery, and a complete removal that also cleans Frigate, the generated card and modem rules. See [CHANGELOG](CHANGELOG.md) and [TESTING](TESTING.md).

## License

MIT — see [LICENSE](LICENSE).
