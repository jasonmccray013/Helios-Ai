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
- **Office suite:** generate editable presentations and spreadsheets and work
  with documents using the available office tools.
- **Helios Connect:** desktop gateway and Android companion for paired devices.
  Call screening is desktop-side; the Android companion does not screen calls.
- **Smart home:** Atomberg and TP-Link Kasa are the implemented providers.
  Hue, LG, Daikin, Tuya, Nest, and SmartThings are disabled until implemented;
  Home Assistant and Tuya integrations are not available.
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

## Builds

- Windows Setup exe / macOS / Linux: `.github/workflows/build-all-platforms.yml`
  (manual dispatch or `v*` tag).
- Android companion APK: `.github/workflows/android-build.yml`.

## Security notes

Do not expose the gateway beyond a trusted LAN: there is no TLS. API keys are
stored locally in plaintext. Credential-less mobile HELLO queues for admin
approval; pairing codes are single-use and rate-limited.
