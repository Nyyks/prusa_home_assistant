# Prusa Connect for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/npolanosky/prusa_home_assistant)](https://github.com/npolanosky/prusa_home_assistant/releases)
[![License: MIT](https://img.shields.io/github/license/npolanosky/prusa_home_assistant)](LICENSE)

Control your Prusa 3D printers from Home Assistant through **Prusa Connect** (cloud, your Prusa account)
or **PrusaLink** (local network). It comes with a Lovelace card that works as a full printer control panel.

## Features

- **One login for all printers.** Sign in with your Prusa account (two-factor authentication supported) and every printer becomes a device.
- **Live status.** State, temperatures, progress, remaining time, finish time, material, Z height, speed, flow, fans, chamber (CORE One), firmware.
- **Job control.** Pause, resume, stop, set ready / cancel ready, and answer printer dialogs such as filament runout.
- **Remote control.** Set nozzle, bed and chamber temperatures; print speed and flow; chamber light; jog X/Y/Z; home; extrude and retract; unload filament; motors off.
- **Print queue.** Add (optionally scheduled), reorder, remove, retry and clear jobs.
- **Files.** Browse the printer's storage and start a print, or add a file to the queue.
- **Cameras.** Every camera registered in Prusa Connect, plus the print preview (G-code thumbnail). Snapshots are
  rotated like in Prusa Connect.
- **Camera settings** for Prusa cameras (Buddy3D camera), the same ones the Connect web app offers: day/night (IR)
  mode, light, snapshot interval, video quality, continuous timelapse, stream (off / RTSP / WebRTC), speaker volume,
  image rotation, pan & tilt (cameras that can move), restart, take a snapshot. Wi-Fi signal, SD card, chip temperature.
- **Live view.** In the card, a *Live* button plays the camera in real time over WebRTC, like the Connect web app
  (works from anywhere, no port forwarding). Cameras with an RTSP or other stream play through Home Assistant.
- **Firmware updates.** An update entity per printer: an outdated firmware shows up under *Settings → Updates*, and
  *Install* sends the new firmware to the printer and flashes it, like *Update firmware* in Prusa Connect.
- **Cancel object.** Cancel single objects of a running print.
- **History.** The last finished jobs and their results.
- **Lovelace card.** All of the above in one card, with a visual editor.

The only Prusa Connect feature that is not included is uploading files ("send to Connect").

## Installation

### HACS (recommended)

1. HACS → ⋮ → **Custom repositories** → add `https://github.com/npolanosky/prusa_home_assistant` as **Integration**.
2. Install **Prusa Connect** and restart Home Assistant.
3. **Settings → Devices & services → Add integration → Prusa Connect**.

### Manual

Copy `custom_components/prusa_connect` to `config/custom_components/`, restart, then add the integration.

## Setup

You choose one of three options:

### Prusa account (recommended)

Enter the e-mail address and password of your Prusa account (the account you use on connect.prusa3d.com).
If two-factor authentication is enabled, you are asked for the 6-digit code next. Then choose the printers to add.

**Remember my credentials** (on by default) stores the password in Home Assistant, so the integration can log in
again by itself if the session ever expires. Without it you will occasionally be asked to log in again.
2FA accounts always have to confirm a new code in that case.

### Refresh token (advanced)

If the login form does not work for your account (for example a Google / Apple sign-in without a password):

1. Log in at <https://connect.prusa3d.com> in your browser.
2. Open the developer tools (F12) → **Application** (Chrome) / **Storage** (Firefox) → **Local Storage** → `https://connect.prusa3d.com`.
3. Copy the value of `auth.refresh_token` and paste it into the setup form.

The token is rotated automatically from then on. Don't log out of that browser session afterwards; that may revoke the token.

### Local (PrusaLink)

Enter the printer's IP address and its PrusaLink API key (shown in the printer's network / PrusaLink settings).
Local mode gives status, pause/resume/stop, files / print, the printer camera and the preview. Remote control,
queue, history and dialogs need the cloud connection.

### Options

**Configure** on the integration lets you change the polling interval (default 30 s) and which printers are added.

### Upgrading from 2.x

The old cloud setup (per-printer API key + UUID) used tokens that Prusa Connect no longer accepts, which is why the integration stopped working.
After the update, Home Assistant shows **Repair / Re-authenticate** for old cloud entries: log in with your Prusa account once.
Devices and sensors keep their entity IDs and history. The old *Camera* entity of a cloud printer is replaced by one camera entity per Prusa Connect camera; you can delete the old one. Local (PrusaLink) entries keep working without changes.

## Entities (per printer)

| Platform | Entities |
|---|---|
| Sensor | Status, Nozzle / Bed temperature and target, Chamber temperature, Progress, Job, Time remaining, Time printing, Print finishes, Print started, Material, Z height, Print speed, Flow, Queue (jobs as attribute), Last job (history as attribute), Printer message (dialog text + buttons), Nozzle diameter, Firmware, Hotend / Print fan *(disabled by default)*, IP address *(disabled by default)* |
| Binary sensor | Online, Printing, Attention required, Ready for next print |
| Button | Pause, Resume, Stop, Set printer ready, Cancel printer ready, Home X/Y, Home Z, Unload filament, Disable steppers |
| Number | Nozzle target, Bed target, Speed, Flow factor, Chamber target, Chamber light |
| Camera | One per Prusa Connect camera, Print preview |
| Update | Firmware (installed / latest version, install) |

Every Prusa Connect camera also gets its own device (linked to the printer) with *Image rotation*. Prusa cameras that
Prusa Connect can configure remotely (Buddy3D camera) add, depending on what the camera supports:

| Platform | Camera entities |
|---|---|
| Select | Day/night mode (Auto / Day / Night (IR)), Video quality (SD / HD / Full HD), Stream (Off / RTSP / WebRTC), Image rotation, Pan & tilt step (1–90°) |
| Switch | Light, Continuous timelapse (to the camera's SD card) |
| Number | Snapshot interval, Timelapse interval, Speaker volume |
| Button | Take snapshot, Restart, Pan left / right, Tilt up / down (cameras with pan & tilt) |
| Sensor | Wi-Fi signal, SD card free space, Chip temperature, Temperature / Humidity (external sensor) |
| Binary sensor | Connection (whether Home Assistant reaches the camera; `last_error` attribute) |

The camera settings use the same channel as the Connect web app (the Prusa camera signalling service). The camera has
to be online; its entities are unavailable while it is not.

**Live view.** The camera runs one stream at a time, chosen with the *Stream* select:

- *WebRTC* – live view in the card, exactly like the Connect web app: the camera and your browser connect directly or
  through Prusa's relay servers, Home Assistant only passes the connection setup along. Works at home and remotely.
  Pressing *Live* switches the camera to WebRTC if needed.
- *RTSP* – the camera serves `rtsp://<camera ip>/live` on your network. The Home Assistant camera entity then streams
  it (more-info dialog, other cards, the card's *Live* button through Home Assistant's WebRTC / go2rtc), and you can
  open the URL in VLC. Home Assistant has to reach the camera on the LAN.

(3.1.0 had an *RTSP stream* switch; it is replaced by the *Stream* select and removed automatically.)

Buttons and numbers are only available when the printer accepts the command in its current state
(for example, homing is unavailable while printing). Prusa Connect reports the supported commands for each printer.

### Firmware updates

The *Firmware* update entity compares the installed firmware with the latest one Prusa Connect knows for the printer
and links the release notes. *Install* works like Prusa Connect's *Update firmware*: the firmware file is copied to the
printer's USB drive (progress is shown), then the printer is told to flash it and restarts. Flashing is only possible
while the printer is idle (IDLE, READY, FINISHED or STOPPED); if it is busy, the file stays on the USB drive and you can
press *Install* again later. *Install* is offered only for printers for which Prusa Connect allows remote updates.

## Actions

All actions take the printer's `device_id`.

| Action | Fields | |
|---|---|---|
| `prusa_connect.move` | `x`, `y`, `z` (relative mm), `feedrate` | Jog axes |
| `prusa_connect.home` | `axis` (`XYZ`, `XY`, `Z`) | Home axes |
| `prusa_connect.extrude` | `length` (mm, negative = retract), `feedrate` | Needs a hot nozzle |
| `prusa_connect.print_file` | `path` | Start a file from the printer storage now |
| `prusa_connect.list_files` | `path` (optional) | Returns storages and files (response) |
| `prusa_connect.queue_add` | `path`, `position` (-1 = last, 0 = next), `set_ready`, `start_at` | Add a job |
| `prusa_connect.queue_move` | `job_id`, `position` | Reorder |
| `prusa_connect.queue_remove` / `queue_retry` | `job_id` | |
| `prusa_connect.queue_clear` | | |
| `prusa_connect.cancel_object` | `object_id` | IDs are in the `cancelable_objects` attribute of the Job sensor |
| `prusa_connect.dialog_action` | `button` | Answer the dialog shown on the printer (see the Printer message sensor) |
| `prusa_connect.send_command` | `command`, `kwargs` | Any Prusa Connect command (advanced; returns the result) |

```yaml
action: prusa_connect.queue_add
data:
  device_id: 0123456789abcdef
  path: /usb/benchy.bgcode
  start_at: "2026-12-24 07:00:00"
```

## Lovelace card

The card is loaded automatically. Edit a dashboard → **Add card** → **Prusa Connect printer**, then pick the printer.

```yaml
type: custom:prusa-connect-card
device_id: 0123456789abcdef        # required (the editor fills it in)
name: Workshop MK4                 # optional title
camera: camera.workshop_mk4_cam    # optional, default: the printer's first camera
camera_refresh: 10                 # seconds between snapshots
show_camera: true
camera_position: top               # top: camera above the status (default), tab: picture + live view in the Camera tab
tabs: [control, queue, files, history, objects, camera]
default_tab: control
```

What the card shows:

- **Header:** status, model, material, online state. A banner shows printer dialogs with their buttons, another one
  a new firmware (with *Install* and the transfer progress).
- **Camera / preview:** snapshots refresh automatically; switch between cameras and the print preview. Tap to open the
  camera. *Live* plays the camera in real time. Arrows on the picture pan and tilt a movable camera. Below a Prusa
  camera: Auto / Day / Night mode and light.
- **Camera tab:** all settings of the camera on screen – mode, light, timelapse, quality, stream (with the RTSP URL),
  rotation, pan & tilt with step size, snapshot / timelapse interval, volume, take snapshot, restart, Wi-Fi / SD /
  temperature – and the reason
  when the camera cannot be reached.
- **Job:** name, progress, remaining time, finish time, elapsed time; Pause / Resume / Stop / Set ready.
- **Control tab:** temperatures with material presets and cool-down, speed / flow / chamber light sliders,
  X/Y/Z jog pad with step sizes, home, extrude / retract, unload filament, motors off.
- **Queue tab:** reorder, remove, retry, clear.
- **Files tab:** browse storages and folders, print now or add to the queue.
- **History tab:** recent finished prints.
- **Objects tab:** cancel single objects of the running print (only while printing).

A complete dashboard (card, overview tiles, temperature graph) is in [`examples/dashboard.yaml`](examples/dashboard.yaml),
and example automations (print finished, attention needed, start the queue in the morning, new firmware,
night mode with the room light) are in
[`examples/automations.yaml`](examples/automations.yaml).

If the card does not show up (for example with a strict reverse proxy), add it as a dashboard resource:
URL `/prusa_connect/prusa-connect-card.js`, type *JavaScript module*.

## Troubleshooting

- **Diagnostics:** Settings → Devices & services → Prusa Connect → ⋮ → *Download diagnostics*. This contains the raw
  Prusa Connect data with tokens, password, serial numbers and network details removed. Please attach it to issues.
- **Debug log:**
  ```yaml
  logger:
    logs:
      custom_components.prusa_connect: debug
  ```
- **No camera settings:** only Prusa cameras that the Connect web app can configure get them (Prusa Connect →
  Cameras shows the settings panel for them). Other cameras (for example a phone or third-party firmware) only get the
  snapshot and the image rotation. Diagnostics list the camera's features, connection state and last error.
- **"Re-authenticate" keeps appearing:** the stored session was revoked (password change, logout everywhere, …).
  Log in again; enable *Remember my credentials* to let the integration recover by itself.

## Compatibility

- Home Assistant 2025.1 or newer
- Printers connected to Prusa Connect: MK4 / MK4S, MK3.9, CORE One, XL, MINI / MINI+, MK3.5 (and MK3S+ with Prusa Link).
  The commands each printer accepts come from Prusa Connect.

## Development

The tests run against a local mock of Prusa Account / Prusa Connect / PrusaLink (`tests/mock_prusa.py`).
Run them on Linux or WSL (Home Assistant does not run on native Windows):

```bash
python -m venv venv && . venv/bin/activate
pip install pytest-homeassistant-custom-component PyTurboJPEG home-assistant-frontend
pytest
```

## Acknowledgments & Disclosure

This project is a fork of [prusa_mini_home_assistant](https://github.com/sq3tle/prusa_mini_home_assistant) by [@sq3tle](https://github.com/sq3tle), licensed under MIT.

The cloud API is the one used by the Prusa Connect web application. Only publicly observable interface details
(URLs, request and response formats) were used. This is not an official Prusa Research product.

**This integration was developed with the assistance of LLM tools (Anthropic Claude).**

## License

MIT — see [LICENSE](LICENSE) for details.
