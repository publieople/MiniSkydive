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

`config.toml` defaults to `dialect = "qwen_realtime"` against Alibaba Cloud Bailian `wss://dashscope.aliyuncs.com/api-ws/v1/realtime` with `qwen3.8-omni-flash-realtime`: 16 kHz audio input, 24 kHz audio output, semantic-VAD barge-in, Chinese transcription, live screen frames, and `computer_*` tool calls.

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
