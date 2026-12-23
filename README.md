# Helios-Ai

Single-user desktop AI assistant: PyQt6 HUD (HoloCore) + voice, Gemini or local Ollama/LM Studio brain, phone companion via the Connect gateway (FastAPI/WebSocket), Discord bot, smart-home (Kasa), dashboard on port 8000.

## Run from source (Windows)

```powershell
git clone https://github.com/jasonmccray013/Helios-Ai.git
cd Helios-Ai
pip install -r requirements.txt
$env:HELIOS_GATEWAY_ADMIN_TOKEN = "your-long-random-token"
python main.py
```

The gateway admin token is a value you generate yourself; any non-empty string works, long and random is best. Set it in the same terminal you launch from. Without it, `/gateway/*` admin routes fail closed with 503. Send it as the `X-Admin-Token` header or `Authorization: Bearer <token>`.

## Builds

- Windows Setup exe / macOS / Linux: `.github/workflows/build-all-platforms.yml` (manual dispatch or `v*` tag).
- Android companion APK: `.github/workflows/android-build.yml`.

## Security notes

Do not expose the gateway beyond a trusted LAN: there is no TLS. API keys are stored in plaintext locally. Credential-less mobile HELLO queues for admin approval; pairing codes are single-use and rate-limited.
