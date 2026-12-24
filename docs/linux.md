# MiniSkydive for Linux (x86_64)

MiniSkydive runs natively on Linux (`x86_64` — Ubuntu, Debian, Fedora, Arch, X11 / Wayland / Xvfb) with a lightweight native floating companion bar, compositor-independent click-through HUD captions & **Virtual AI Cursor**, full-duplex **OpenAI Realtime**, **Google Gemini Live** & **Qwen Omni Realtime** WebSocket streaming, and pre-bundled offline `SenseVoice-Small int8` + `silero_vad.onnx`.

## Option 1 · Standalone Self-Extracting Installer (`.run`)

1. Download [**`MiniSkydive-Linux-x86_64.run`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.run) (or portable [**`MiniSkydive-Linux-x86_64.tar.gz`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.tar.gz)) from [GitHub Releases](https://github.com/MiG-NJU/MiniSkydive/releases/latest).
2. Run the installer in a terminal:
   ```bash
   chmod +x MiniSkydive-Linux-x86_64.run
   ./MiniSkydive-Linux-x86_64.run
   ```
   - Verifies SHA-256 payload integrity and installs into `~/.local/share/MiniSkydive`.
   - Creates `~/.local/bin/miniskydive` CLI launcher and an Application Menu shortcut (`~/.local/share/applications/miniskydive.desktop`).
   - Bundles standalone `uv` + offline `silero_vad.onnx` & `SenseVoice-Small int8` (bootstraps an isolated Python 3.12 runtime automatically on first run).
3. *(Recommended desktop input packages)* For native GUI clicking & CJK clipboard paste:
   - **Ubuntu / Debian (X11)**: `sudo apt install -y python3-tk xdotool xclip libportaudio2`
   - **Wayland**: `sudo apt install -y python3-tk ydotool wtype wl-clipboard grim libportaudio2`
4. Click **`⚙`** on the bottom Floating Bar to choose **HTTP VLM**, **OpenAI Realtime**, **Gemini Live**, or **Qwen Realtime**, enter your API Key, and toggle **`↖ Virtual AI Cursor ON / OFF`**. The dialog also edits **Capture max edge** (640–3840) and **Capture JPEG quality** (30–95) — the same values as `config.toml`'s `[agent] watch_max_edge` / `jpeg_quality`, re-synced from `/v1/config` on every connect/reconnect.

## Option 2 · Run from Source on Linux

```bash
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive
./linux/install_linux.sh
./linux/start_linux.sh
```

## Qwen Omni Realtime (default in this fork)

`config.toml` defaults to `dialect = "qwen_realtime"` against Alibaba Cloud Bailian `wss://dashscope.aliyuncs.com/api-ws/v1/realtime` with `qwen3.8-omni-flash-realtime`: 16 kHz audio input, 24 kHz audio output, VAD barge-in, Chinese transcription, live screen frames, and `computer_*` tool calls.

Turn detection defaults to `server_vad` (`turn_detection_threshold = 0.5`, `turn_detection_silence_ms = 1500`, `turn_detection_prefix_padding_ms = 500`) so a single sentence is not split into two responses. You can switch to `semantic_vad` / `semantic_vad_ec` (with `semantic_vad_eagerness`) or override via `SKYDIVE_QWEN_VAD_TYPE`, `SKYDIVE_QWEN_VAD_THRESHOLD`, `SKYDIVE_QWEN_VAD_SILENCE_MS`, and `SKYDIVE_QWEN_VAD_PREFIX_MS`.

Safety guards:
- A read-only question (e.g. "list all my open windows") allows only one `computer_list_windows` call; clicking, typing, pressing keys, or opening apps is blocked.
- Very short or ambiguous voice transcripts (≤3 characters) are blocked from calling any tool; the assistant asks you to repeat.
- Repeating the same tool with the same arguments is blocked and stops the current task (`SKYDIVE_QWEN_MAX_STEPS`, default 10).

```bash
cp .env.example .env.local
echo 'DASHSCOPE_API_KEY=sk-...' >> .env.local
./linux/start_linux.sh
```

## niri / wlroots Wayland notes

- **Mouse input**: On niri / wlroots Wayland, `LinuxExecutor` uses the bundled `linux/skydive-niri-input` helper (built on `wlr-virtual-pointer-unstable-v1`; supports move, left/middle/right click, press/release, and wheel scrolling) in addition to `xdotool` / `ydotool`. `linux/start_linux.sh` builds it automatically via `linux/build_niri_input.sh`; install `wayland-scanner`, `gcc`, `pkg-config`, and the Wayland client development package.
- **Keyboard input**: On Wayland, CJK text is pasted with `wl-copy` + `ydotoold`; short ASCII text falls back to `ydotool type`, then `wtype`. Make sure `ydotoold` is running (`systemctl --user enable --now ydotool.service`); `start_linux.sh` also tries to start the user service when the socket is missing.
- **CJK UI fonts**: If the bundled Python Tk only exposes the legacy X11 `fixed` font, create a lightweight UI venv from system Python (with `python3-tk` installed): `uv venv --python /usr/bin/python3 .venv-ui && uv pip install --python .venv-ui/bin/python numpy pillow pydantic websockets sounddevice`. The start script prefers `.venv-ui/bin/python` when present.
- Other dependencies: `grim` (screen-capture fallback), `wl-clipboard`, `libportaudio2`.

## Noctalia bar widget and text input popup

MiniSkydive can live entirely in the Noctalia bar instead of keeping a floating Tk window:

1. Install the plugin with `./linux/install_noctalia_plugin.sh`. It generates `~/.local/share/noctalia/plugins/skydive/widget.luau` using the current repository path; make sure `linux/skydive-daemon.sh` and `linux/skydive_input.py` are executable.
2. Enable `po/skydive` in Noctalia settings, add `skydive` to `bar.default.start` (for example between `tray` and `workspaces`), and keep `[widget.skydive]` with `type = "po/skydive:widget"`. Reload an already-enabled plugin with `noctalia msg plugins disable po/skydive && noctalia msg plugins enable po/skydive`.
3. Clicking the bar pill with **left click** opens the top text-input popup (starting the headless backend first when it is offline). **Right click** stops the backend. In the popup, “麦克风：开/关” toggles live voice capture, “停止” cancels the current task, “× / Esc” closes the popup, and Enter or “发送” submits the typed instruction.
4. The popup is a top-centered GTK4 layer-shell overlay built with `/usr/bin/python3` and `gtk4`, `python-gobject`, and `gtk4-layer-shell`. It stays above every workspace without entering niri's window layout, and re-executes itself with `LD_PRELOAD=/usr/lib/libgtk4-layer-shell.so` when that library is not preloaded. A `Gtk.Application` ID keeps it single-instance.
5. Typed instructions use a **text-only mode** on the same Qwen realtime session: the voice session normally uses `["text", "audio"]`; a typed request temporarily switches it to `["text"]`, skips VAD/audio output, keeps screen frames and `computer_*` tools working, then restores voice mode. This works without a microphone and supports Chinese input methods and clipboard paste (`wl-copy` + `Ctrl+V`).

The headless backend is controlled with `./linux/skydive-daemon.sh {start|stop|restart|status}` (internally `linux/start_linux.sh --headless`). Its HTTP endpoints are `GET /v1/widget`, `POST /v1/live`, `POST /v1/input/submit`, and `GET /v1/input/stream` (SSE). Logs go to `runs/daemon.log` and `runs/brain.log`.
