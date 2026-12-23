# FollowRec

Records whichever monitor the mouse cursor is on. When the cursor stays on another monitor
for 250 ms, the recording hard-cuts to it. Everything goes into one continuous 1920x1080,
30 fps H.264 MP4 (or the display's own size with the background off). Screens with another aspect ratio are letterboxed, and the cursor is drawn
into the video.

The desktop app also polishes the video when you save it: it zooms in on clicks, smooths
the cursor, adds click rings and shortcut-key badges, frames the screen on a gradient
background, and can add your microphone and a webcam bubble. You can trim the start and end
before saving.

It needs no admin rights: a venv, pip packages, the ffmpeg binary that ships inside the
`imageio-ffmpeg` package, and the WebView2 runtime that Windows 11 already has. Nothing is
installed system-wide and nothing touches the registry.

## Setup (once)

Needs Windows 10 or 11 and Python 3.10 or later. In PowerShell, from this folder (adjust
the path if Python is installed somewhere else):

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python310\python.exe" -m venv .venv
```

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

If the corporate proxy blocks PyPI, add `--proxy http://<proxy>:<port>` to the pip command.

## Desktop app (FollowRec.exe)

Build it once. This installs PyInstaller into the venv and needs no admin rights:

```powershell
cmd /c build.cmd
```

The result is `dist\FollowRec\FollowRec.exe`. Keep the whole `dist\FollowRec` folder
together (about 290 MB, mostly OpenCV, ffmpeg and .NET interop). If the old exe is still
open, build somewhere else first with `set DIST=dist_new` before `build.cmd`, then swap the
folders after closing it. To run the app without building, use
`.\.venv\Scripts\python.exe followrec_app.py`.

### Recording

- Press the red button or **Ctrl+Alt+R** (works while minimized) to start and stop. A
  countdown (3 seconds by default, 0 to 10) appears on the screen you're about to record;
  pressing stop during it cancels. The pill shows **Starting** while the mic and camera
  open, then **Recording** once frames are actually being captured. The title bar shows
  `● REC 00:01:23` for the taskbar.
- **Tray icon**: a red dot by the clock while recording (it may sit in the hidden-icons
  overflow). Click it to stop; right-click to stop, mute the mic or show the window.
- **Microphone**: on/off and device. A level meter moves while recording; mute with the
  button next to the timer, the tray menu or **Ctrl+Alt+M**. Muted stretches are silent.
- **Camera**: on/off and which corner the round bubble goes in.
- **Recording**: follow the cursor or record only one chosen monitor, show the review
  screen after recording, countdown length, minimize the window when recording starts,
  the tray icon, and opening the folder when a video is saved.
- **Shortcuts**: click a shortcut and press new keys to change start, stop and mute. The
  same keys for start and stop make one toggle; Backspace clears one. A shortcut another app
  already owns is flagged.
- **Saves to**: the output folder, with **Change folder** at the bottom of the window.

### Effects (applied when the video is saved)

| Effect | What it does |
|---|---|
| Auto zoom on clicks | Eases in (1.5x to 2.6x) just before each click and follows the cursor while zoomed. Clicks close together share one zoom. |
| Smooth cursor | Removes jitter. |
| Cursor size | **Automatic** keeps the pointer about the same readable size whatever the monitor's resolution or scaling (a 4K screen shrunk to 1080p would otherwise make it tiny). **Default** draws it as on screen; or pick 1.25x to 2.5x. |
| Hide idle cursor | Fades the cursor out after 2 seconds without movement. |
| Click rings | A short amber pulse where you click. |
| Shortcut keys | Key-cap badges such as `Ctrl + Z`. Only combinations with Ctrl, Alt or Win are shown; plain typing, Shift-only and the numpad are never logged. |
| Background | Padding, rounded corners and a shadow on one of six gradients. Off saves just the recorded display at its own size (for example 1920x1200); if the recording covers displays of different sizes, it stays 1920x1080 with black bars. |

Effects can be changed on the review screen too, so one recording can be saved several ways.
The review player previews them live: zoom, cursor, click rings, shortcut keys, background
and webcam bubble are drawn over the raw capture with the same plans the export uses.

### Review and trim

After you stop, the review screen plays the capture with your effects. Drag the handles on the timeline,
or press **I** and **O** to set the start and end at the playhead. **Space** plays. The
timeline shows which monitor was recorded and a tick for every click. **Save video**
renders the polished MP4 (roughly twice real time on the test laptop); **Save and copy**
does the same, then puts the file on the clipboard so you can paste it straight into a chat,
an email or a folder. **Discard** throws the recording away after asking. **Copy last** on
the main screen copies the most recent video again.

Closing the window while recording or reviewing saves the whole recording first. Only one
window runs at a time; launching it again brings the open window to the front.

### Updates

Once a day FollowRec asks GitHub whether a newer release is out. When there is one, a banner
offers **Update**, **Later** or **Skip this version**; **What's new** opens the release
page. **Update** downloads the release zip next to the app folder, checks it against the
SHA-256 GitHub publishes for it, and restarts into the new version. The old folder is moved
aside and replaced in place, so desktop shortcuts and taskbar pins keep working, and any
failure puts the old version back. Nothing installs while you are recording or saving.

Turn the daily check off, or check now, under **Updates** in the window. No admin rights are
needed, but the app folder's parent must be writable. If company policy blocks the
download or the swap, the update falls back to opening the release page. Each step is
logged in `%USERPROFILE%\.followrec\update.log`.

Copies older than 1.2.0 don't have the updater: install 1.2.0 by hand once.

### Where data goes

- Videos: `%USERPROFILE%\Videos\FollowRec\FollowRec_YYYY-MM-DD_HH-MM-SS.mp4` (changeable).
- Raw sessions: `%USERPROFILE%\.followrec\sessions\`. Each holds the clean screen video, the
  cursor and click log, and the mic and webcam files if used. The newest 10 are kept so you
  can re-save; older ones are deleted automatically. Delete the folder at any time.
- Settings: `%USERPROFILE%\.followrec\settings.json`.

Recordings never leave the machine. The only network traffic is the daily update check (and
the download, when you click Update), which goes to github.com and sends nothing about you
or your recordings. The review player is served from `127.0.0.1` on a random port with a
per-recording token.

To re-render a session from the console:

```powershell
.\.venv\Scripts\python.exe polish.py "$env:USERPROFILE\.followrec\sessions\<name>" --start 2 --end 30
```

The exe is unsigned. If Defender SmartScreen or company policy blocks it, run the app from
source with the command above.

## Run from the console

The original console recorder is unchanged. It writes the plain video directly, with no
effects, review or audio.

```powershell
.\.venv\Scripts\python.exe followrec.py
```

Startup takes about 5 seconds while dxcam opens each display. Wait for the
`Ready.` line, then press **Ctrl+Alt+R** to start recording and again to stop. You can start and stop several
recordings in one session. **Ctrl+C** stops the current recording, saves it and quits.
Press Ctrl+C a second time to force-quit.

### Options

These work for `followrec.py` and, where they make sense, for `FollowRec.exe`.

| Option | Meaning |
|---|---|
| `--list` | Print the detected monitors and exit |
| `--monitor-lock N` | Always record monitor N (numbers from `--list`, left to right) |
| `--debounce-ms MS` | How long the cursor must stay on a new monitor before the cut (default 250) |
| `--fps N` | Output frame rate (default 30) |
| `--hotkey KEYS` | Start/stop hotkey, for example `ctrl+shift+f9` (default `ctrl+alt+r`) |
| `--out-dir PATH` | Output folder |
| `--duration SEC` | Start immediately, record SEC seconds, save, exit |
| `--start-now` | Start recording immediately, then use the hotkey as usual |
| `--backend auto\|dxcam\|mss` | Capture backend (default: dxcam, then mss) |
| `--crf N`, `--preset P` | x264 quality and speed (console only; defaults 23, veryfast) |
| `--no-cursor` | Don't draw the cursor (console only) |

## How it works

- The process is per-monitor DPI aware, so every coordinate is in physical pixels. A laptop
  panel at 150% scaling shows its physical size: 1920x1200, not the logical 1280x800.
- A background thread polls `GetCursorPos`. The cut happens only once the cursor has stayed
  on the new monitor for the debounce time.
- Capture uses dxcam (DXGI Desktop Duplication), falling back to mss (GDI). Frames are
  written on a fixed 30 fps clock; late captures repeat the previous frame.
- The app records a clean session (no cursor drawn) plus an event log: which monitor each
  frame shows, the cursor position and shape, clicks, and modifier shortcuts. Saving reads
  that back and renders every effect in `polish.py`. Rendering afterwards is what lets the
  zoom start before a click instead of reacting to it.
- The camera is a critically damped spring: zoom eases in 0.6 s before a click, holds, and
  eases out; it never crosses a monitor cut.
- The window is HTML (`ui/`) in pywebview, talking to Python through its JS bridge.
- The tray icon and the countdown overlay (`shell_ui.py`) are plain Win32 calls through
  ctypes: `Shell_NotifyIcon` and a click-through layered window, closed before capture starts.
- Updates (`updater.py`) read the latest release from the GitHub API, or, when its
  anonymous rate limit is used up (common behind a shared office address), from the
  `/releases/latest` redirect plus the `.sha256` file beside the zip. The running app
  starts the downloaded exe with `--finish-update`; that exe waits for the old process to
  exit, swaps the folders and starts the new app, which deletes the leftovers.

## Releasing

1. Set `__version__` in `version.py` (for example `1.4.0`), commit and push.
2. Build (`build.cmd`), copy the `licenses` folder into `dist\FollowRec`, and zip the folder
   as `FollowRec-v1.4.0-win64.zip` with `FollowRec\` at the top of the zip.
3. Write its checksum beside it, in `sha256sum` format:
   ```powershell
   $h = (Get-FileHash FollowRec-v1.4.0-win64.zip -Algorithm SHA256).Hash.ToLower()
   "$h  FollowRec-v1.4.0-win64.zip" | Set-Content -Encoding ascii FollowRec-v1.4.0-win64.zip.sha256
   ```
4. Publish a GitHub release tagged `v1.4.0` (not a draft or prerelease) with both files.
   Running copies offer it within a day.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

`test_followrec.py` covers monitor lookup, gaps, the debounce timer, hotkey parsing and
letterbox geometry. `test_polish.py` covers the camera plan (anticipation, clamping, dead
zone, hard cuts), cursor smoothing and fading, badges, trimming, audio alignment and the
rule that plain typing is never logged. `test_app.py` covers the settings rules, shortcut
names and the automatic cursor size. `test_updater.py` covers version comparison, release
parsing, the download size and checksum checks and safe unzipping.

## Known limits

- Display changes are picked up within about 2 seconds, even mid-recording. Expect a short
  freeze (about 1 s, filled with repeated frames) while capture restarts.
- Protected content (DRM video, some secure windows) can appear black. That is a Windows
  capture restriction.
- Saving takes time proportional to the recording (about half its length).
- `build_pyi.py` works around a Python 3.10.0 bug that crashes PyInstaller; it does nothing
  on 3.10.1 or later.

## License

MIT. See [LICENSE](LICENSE).
