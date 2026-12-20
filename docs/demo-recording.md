# Recording `docs/demo.gif` (30 seconds)

This guide keeps the launch demo GIF crisp, small, and privacy-safe.

## Pre-recording checklist

1. Close personal apps, browser tabs, notifications, and `.env` files.
2. Enable Windows **Do Not Disturb** and use a clean desktop wallpaper.
3. Open a fresh terminal inside `D:\SayRun` with `.venv` activated and a blank **Notepad** window ready.
4. Confirm no API keys, emails, or personal file paths are visible in the terminal history (`Clear-Host`).

## 30-second shot list

| Time | Action | What viewers see |
| --- | --- | --- |
| 0:00–0:05 | Run `sayrun "Open Notepad and type hello"` | Typed command invocation |
| 0:05–0:13 | Wait for proposal & confirmation prompt | Local policy classification and explicit confirmation wall |
| 0:13–0:22 | Approve the action | Notepad launches/focuses and `hello` is typed |
| 0:22–0:30 | Show `logs/actions.jsonl` tail (redacted) or press `Ctrl+Alt+X` | Structured latency/safety log or instant kill switch halt |

## Capture & convert to GIF

Use **ScreenToGif** (recommended on Windows) or **OBS Studio** + **ffmpeg**:

1. Record at `1280×720`, `15 fps`, max 30 seconds.
2. If using OBS/MP4, convert to an optimized GIF:

```powershell
ffmpeg -i demo.mp4 -vf "fps=12,scale=960:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse" docs/demo.gif
```

3. Verify file size is under **5 MB** and visually inspect every frame to confirm no API keys, personal windows, or sensitive text leaked before committing `docs/demo.gif`.
