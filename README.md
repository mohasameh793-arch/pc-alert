# PC Alert

Control your own Windows PCs from your iPhone: full-screen alerts, live screen, mouse and keyboard, apps, volume, PowerShell, AI.

Install on a PC you own (no admin needed):

1. `winget install astral-sh.uv` (once), then open a new terminal
2. `uvx --from https://github.com/mohasameh793-arch/pc-alert/archive/main.zip pc-alert`

It shows a QR code. Scanning it links that iPhone. Anyone who scans it gets full control of the PC, so don't share it.

- A red bar is on screen whenever the PC is being viewed, controlled, or used by the AI.
- Screens, commands and alerts are end-to-end encrypted (ChaCha20-Poly1305). The relay can't read them. AI conversations are read by the relay and the AI provider.
- The AI asks on the iPhone before any command that could change the PC.
- Remove it: `pc-alert --uninstall`, then `uv tool uninstall pc-alert`.

It only works with the owner's private relay and iPhone app. Font: Playpen Sans Arabic (OFL).
