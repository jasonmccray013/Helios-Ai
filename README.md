# Helios-Ai

Helios-Ai is a single-user desktop AI assistant with a PyQt6 HUD, voice and
screen input, desktop tools, and a phone companion. It can use Gemini or a
local AI backend; integrations depend on their credentials, software, and
network availability.

## Features

- **Circuit HUD:** schematic presets for DHT11, HC-SR04, and SG90; Gemini can
  also attempt circuits from component names or a screen capture. Verify all
  wiring, voltages, and AI-generated instructions before connecting hardware.
- **Project Ultron and Crucible:** synthesize, check, and register Python
  skills. Crucible uses AST containment and an isolated test subprocess; it is
  **not a full security sandbox**. Dependency installation is gated.
- **Auto-Heal:** diagnoses and proposes/applies repairs with protected-file
  safeguards and rollback support.
- **HoloGlobe:** map views, locations, routes, weather, flights, and other
  overlays where their services are available.
- **Spotify MCP:** the bundled Spotify MCP integration supports playback,
  search, playlists, and queues with configured Spotify credentials; it is not
  an official Spotify server.
- **API Setup Hub:** configure service credentials and integrations in the UI.
- **Native audio and vision:** microphone/live voice and screen analysis,
  subject to device permissions and configured AI services.
- **Windows orchestration:** application, desktop, system, and browser actions.
- **Office suite:** generate editable PowerPoint presentations (speaker
  notes go to the notes slide, not the visible slide) and Excel workbooks;
  create/edit/read Word documents; and create PDFs, convert
  DOCX/TXT/MD/RST/LOG to PDF, merge PDFs, and extract PDF pages or text.
  Unknown actions and empty inputs return an explicit error rather than a
  placeholder file.
- **Helios Connect:** desktop gateway and Android companion for paired devices.
  Optional phone sync (each feature off until you opt in on the phone and
  grant its Android permission): incoming SMS and foreground location sync
  to the paired PC, and on-phone call screening that rejects only numbers
  on your own blocklist (needs Android 10+ and the call-screening role;
  every other call rings as usual, and reporting screened calls to the PC
  is a separate opt-in). Synced SMS/calls are held in the gateway's memory
  only (latest location per device, no location history) and are lost on
  restart; the gateway log records sync metadata, never message bodies.
- **Smart home:** Atomberg, TP-Link Kasa, and Home Assistant are the
  implemented providers (see "Smart home" below). Hue, LG, Daikin, Tuya,
  Nest, and SmartThings are disabled until implemented.
- **Long-term memory:** stores and recalls facts and preferences locally.

## Quick start (Windows)

Install Python 3.12 and Git, then from PowerShell:

```powershell
git clone https://github.com/jasonmccray013/Helios-Ai.git
cd Helios-Ai
python setup.py
$env:HELIOS_GATEWAY_ADMIN_TOKEN = "your-long-random-token"
python main.py
```

`setup.py` installs `requirements.txt` and Playwright browsers. Alternatively,
after setup, launch with `start_helios-ai.bat`. Configure the desired AI and
integration credentials in the API Setup Hub. Audio, vision, Spotify, and
device integrations require the relevant hardware, services, and configuration.

The gateway admin token is a value you generate yourself; any non-empty string
works, long and random is best. Set it in the same terminal you launch from.
Without it, `/gateway/*` admin routes fail closed with 503. Send it as the
`X-Admin-Token` header or an `Authorization` header with the `Bearer` scheme
followed by the token.

## Voice and command examples

Type or speak requests such as:

| Request | Feature |
| --- | --- |
| “Connect a DHT11 to an Arduino” | Circuit HUD |
| “Show the globe” | HoloGlobe |
| “Play music on Spotify” | Spotify control |
| “Create a presentation about solar energy” | Office generation |
| “Remember that I prefer concise answers” | Long-term memory |
| “Heal yourself” | Auto-Heal |

Results depend on the selected backend and configured integrations. Generated
content and proposed actions should be reviewed.

### Voice provider (Gemini / ElevenLabs / system)

Settings → Voice chooses who speaks replies and announcements: Gemini
(Charon, default), ElevenLabs, or the system voice (Edge/SAPI). ElevenLabs
needs your own API key (Settings → Voice, stored in `api_keys.json` as
`elevenlabs_api_key`, or the `ELEVENLABS_API_KEY` environment variable) and
uses your ElevenLabs credits per character. Refresh voices loads your
account's voice list; model, stability, similarity, and style are adjustable,
and Test voice plays a sample. Speech is streamed for low latency and
barge-in stops it. If ElevenLabs fails (bad key, no credits, offline),
Helios-Ai logs an explicit notice and falls back to the system voice unless
fallback is turned off — it never pretends the ElevenLabs voice played.
Persona presets (including "Assertive & Loyal (female)") set an editable
persona prompt plus suggested sliders; pick a matching voice from your list,
since a preset cannot change a voice's identity. Note: live Gemini duplex
conversation audio still uses Gemini's native voice; the provider choice
governs spoken replies/announcements routed through `speak()`.

## Architecture

```text
main.py, ui.py                 Desktop assistant and HUD
actions/                       Desktop, circuit, office, and integration tools
core/                          Voice, registry, forge, Crucible, HUDs, memory
features/                      Built-in and forged feature modules
memory/                        Memory and configuration management
smart_home/                    Smart-home service and providers
helios_ai_connect/             Companion gateway and service
helios-ai-connect-android/     Android companion
config/                        Configuration examples and defaults
tests/                         Automated tests
```

### Desktop color / state palette

The desktop UI is electric cyan on near-black (no gold). Voice/state
colors come from `core/voice_spectrum.py` (`STATE_COLORS`) and are shared
by the waveform, status badges, and HUD glow:

| State | Color |
| --- | --- |
| Idle / standby | Bright white-cyan `#e0fbff` |
| Listening / capturing / speaking | Electric cyan `#00e5ff` |
| Thinking / reasoning / processing | Purple `#a855f7` |
| Executing / working | Green `#22c55e` |
| Muted / error | Red `#ff3b30` |

The default app theme is **Cyan**; a saved legacy `"Gold"` theme value is
migrated to electric cyan on load.

## Smart home

Implemented providers: **Atomberg**, **TP-Link Kasa**, and **Home
Assistant**. Hue, LG, Daikin, Tuya, Nest, and SmartThings cards are shown
disabled ("Not implemented yet") and cannot save devices.

### Home Assistant

Helios talks to your own Home Assistant server over its REST API.

1. In Home Assistant, create a long-lived access token: your profile →
   **Security** → **Long-lived access tokens** → *Create token*. Copy it
   once; Home Assistant will not show it again.
2. In Helios, open the smart-home page → **Add Device** → **Home
   Assistant**, and enter:
   - **Home Assistant URL** — e.g. `http://homeassistant.local:8123`
     (use the address this PC can actually reach; a trailing `/api` is
     stripped automatically).
   - **Long-Lived Access Token** — the token from step 1.
   - **Verify SSL Certificate** — leave blank/`true`; set `false` only
     for a self-signed HTTPS certificate on your own LAN.
3. Helios verifies the token, lists controllable entities, and you pick
   which to save. Credentials typed here are stored in Helios's encrypted
   local credential vault.

Alternatively set environment variables before launching Helios and leave
the form fields blank: `HELIOS_HOME_ASSISTANT_URL`,
`HELIOS_HOME_ASSISTANT_TOKEN`, and optionally
`HELIOS_HOME_ASSISTANT_VERIFY_SSL=false`. Form values win over the
environment, and an environment token is never copied into Helios's
stored credentials. To revoke access, delete the token in Home Assistant
(profile → Security) or unset the environment variable.

What works: discovery of `light`, `switch`, `input_boolean`, `climate`,
and `fan` entities (with Home Assistant area names as rooms where
available); power on/off and toggle; light brightness and colour
temperature (Kelvin); climate target temperature and HVAC mode; fan
speed and preset; light effects. After every command Helios re-reads the
entity from Home Assistant and reports the state Home Assistant actually
shows — if it still reports the old state, Helios says so instead of
claiming success. Unsupported actions fail with an explicit error.

Limits: REST only, no push updates — state is refreshed on discovery,
status checks, and after commands, not live. Locks, scenes, scripts,
media players, covers, and sensors are not exposed. Climate temperatures
use Home Assistant's configured unit. This provider has been tested
against a mocked Home Assistant API; it still needs a check against a
real Home Assistant instance (URL/token entry, discovery list, and one
light/switch/climate command each).

### Tuya / Smart Life (not implemented)

There is no safe Tuya route without account credentials, so Tuya stays
disabled rather than shipping unverified code. A real implementation
would need from you: a Tuya IoT Platform project with its **Access ID**
and **Access Secret**; the **data-centre region** matching your Smart
Life / Tuya Smart account; that app account **linked to the project**
(its UID); and each device's DP ("data point") schema, which differs per
product. The local-control alternative needs every device's **device
ID, local key, and protocol version**, extracted via the IoT platform.
Working route today: add the Tuya devices to Home Assistant using its
Tuya integration, then control them through the Home Assistant provider
above.

## Builds

- Windows Setup exe / macOS / Linux: `.github/workflows/build-all-platforms.yml`
  (manual dispatch or `v*` tag).
- Android companion APK: `.github/workflows/android-build.yml`.

## Security notes

Do not expose the gateway beyond a trusted LAN: there is no TLS. API keys are
stored locally in plaintext. Credential-less mobile HELLO queues for admin
approval; pairing codes are single-use and rate-limited.

### Paired-device revocation and expiry

- **Gateway (phone companion):** a paired device's credential expires
  90 days after pairing (`device_ttl_seconds` in
  `config/helios-ai_connect.json`). After that the device gets an explicit
  `DEVICE_EXPIRED` error and must re-pair; there is no silent renewal.
  Devices paired before expiry existed are backfilled from their pairing
  date on load. Revoking a device (HUD device card **Revoke**, or
  `POST /gateway/devices/{device_id}/revoke` with the admin token) cuts its
  live socket immediately and every later auth/command fails with
  `DEVICE_REVOKED`. The `/gateway/*` admin routes still require
  `HELIOS_GATEWAY_ADMIN_TOKEN` and fail closed (503) without it.
- **Dashboard (browser remote):** session tokens expire after 12 hours and
  paired-device tokens after 30 days (override with
  `HELIOS_DASHBOARD_SESSION_TTL_SECONDS` /
  `HELIOS_DASHBOARD_DEVICE_TTL_SECONDS`). Expiry and revocation are enforced
  server-side on every request and every WebSocket message, with explicit
  error codes (`TOKEN_EXPIRED`, `TOKEN_REVOKED`, `DEVICE_TOKEN_EXPIRED`,
  `DEVICE_REVOKED`, ...). `GET /api/devices` lists paired devices (ids and
  expiry only, never tokens), `POST /api/devices/{device_id}/revoke` revokes
  one device plus its live sessions and sockets, `POST /api/revoke-devices`
  revokes all of them, and `POST /api/logout` revokes your own session.

### cmd_control safe subset

`cmd_control` (used by the planner) implements only commands that do not
weaken security: `open_file` (document/media files, optionally in an
allowlisted editor such as Notepad; executables/scripts are never launched),
`open_folder`, `open_url` (http/https only), `list_dir`, `disk_usage`,
`system_info`, `process_list` (names/PIDs/memory only, never command lines),
`ping`, and `dns_lookup`. Paths are confined to your home folder and
credential locations are refused. Explicitly excluded and refused with
`EXCLUDED_COMMAND`: arbitrary shell/cmd/PowerShell, running executables or
scripts, installing/uninstalling software, deleting files (use
`file_controller`), killing processes, shutdown/restart, registry/service/
firewall/network changes, admin/elevation, and reading credentials, tokens,
or environment variables. There is no shell execution path in the module.

### Remote phone unlock: not implemented

`unlock_phone` is deliberately **not implemented** and is refused with
`NOT_IMPLEMENTED` by the desktop action, the gateway command router, and
the Android companion (it is not an advertised capability). Implementing it
would require storing the lock-screen PIN on the desktop and replaying it
over the plaintext LAN gateway, then typing it into the lock screen via
accessibility automation. That would reduce the phone's lock screen to the
strength of LAN access plus desktop file access, and Android provides no
API for a third-party app to dismiss a secure lock screen, by design. No
lock-screen PIN is stored anywhere; unlock the phone on the phone, then
paired-device commands work as normal. Do not work around this with UI
automation PIN entry.

### Boot progress

The boot overlay shows real startup progress from `core/boot_progress.py`:
steps (configuration, attention monitor, dashboard, AI backend, audio
tasks, finalize) move pending -> running -> done/failed/skipped only when
the work actually happens, percent is derived from completed steps, failed
steps stay visible with their error, and the overlay does not finish while
startup is still running (Esc dismisses it; the launcher status line keeps
showing progress). The particle animation is decoration only.
