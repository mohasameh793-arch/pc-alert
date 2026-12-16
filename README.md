# PC Alert

Control your own Windows PCs from your iPhone: full-screen alerts, live screen, mouse and keyboard, apps, volume, PowerShell, AI.

Install on a PC you own (no admin needed):

1. `winget install astral-sh.uv` (once), then open a new terminal
2. `uvx --from https://github.com/mohasameh793-arch/pc-alert/archive/main.zip pc-alert`

Open PC Alert on the iPhone, on the same Wi-Fi: the PC shows up there by itself. Tap Add.
**It links to the owner's iPhone only (its public key is in the code), so install it only if that is you.**

- A red bar is on screen whenever the PC is being viewed, controlled, or used by the AI.
- Screens, commands and alerts are end-to-end encrypted (ChaCha20-Poly1305). The relay can't read them. AI conversations are read by the relay and the AI provider.
- The AI asks on the iPhone before any command that could change the PC.
- Remove it: `pc-alert --uninstall`, then `uv tool uninstall pc-alert`.

It only works with the owner's private relay and iPhone app. Font: Playpen Sans Arabic (OFL).
