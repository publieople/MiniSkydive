# MiniSkydive Linux (x86_64) 使用指南

MiniSkydive 原生支持 Linux 桌面（`x86_64` — Ubuntu / Debian / Fedora / Arch，兼容 X11 / Wayland / Xvfb），提供轻量原生底部悬浮条、鼠标穿透的屏幕字幕与**虚拟 AI 鼠标光标（Virtual AI Cursor）**、原生全双工 **OpenAI Realtime**、**Google Gemini Live** 与 **Qwen Omni Realtime** 实时音视频流接口，并内置离线 `SenseVoice-Small int8` 与 `silero_vad.onnx` 语音模型。

## 方式一 · 单文件自解压安装包（`.run`）

1. 前往 [GitHub Releases](https://github.com/MiG-NJU/MiniSkydive/releases/latest) 下载 [**`MiniSkydive-Linux-x86_64.run`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.run)（或便携压缩包 [**`MiniSkydive-Linux-x86_64.tar.gz`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.tar.gz)）。
2. 在终端执行一键安装：
   ```bash
   chmod +x MiniSkydive-Linux-x86_64.run
   ./MiniSkydive-Linux-x86_64.run
   ```
   - 自动完成 SHA-256 完整性校验并解压安装至 `~/.local/share/MiniSkydive`；
   - 自动注册 `~/.local/bin/miniskydive` 启动命令与系统应用菜单图标（`miniskydive.desktop`）；
   - 内置独立 `uv` 以及离线 `silero_vad.onnx` 和 `SenseVoice-Small int8`，首次启动自动准备隔离的 Python 3.12 运行环境。
3. *（推荐系统桌面依赖）* 为获得完整的窗口点击与中文剪贴板输入体验：
   - **Ubuntu / Debian (X11)**：`sudo apt install -y python3-tk xdotool xclip libportaudio2`
   - **Wayland**：`sudo apt install -y python3-tk ydotool wtype wl-clipboard grim libportaudio2`
4. 点击悬浮栏右侧 **`⚙`** 设置按钮，即可一键切换 **HTTP VLM / OpenAI Realtime / Gemini Live / Qwen Realtime** 协议、填写 API Key，以及开关 **`↖ Virtual AI Cursor`** 虚拟鼠标光标；同时可设置 **Capture max edge**（640–3840）与 **Capture JPEG quality**（30–95）调整抓帧分辨率 / JPEG 质量（与 `config.toml` 的 `[agent] watch_max_edge` / `jpeg_quality` 同源，每次连接 / 重连从 `/v1/config` 同步）。

## 方式二 · 从源码在 Linux 上运行

```bash
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive
./linux/install_linux.sh
./linux/start_linux.sh
```

## Qwen Omni Realtime（本 fork 默认）

`config.toml` 默认 `dialect = "qwen_realtime"`，使用阿里云百炼 `wss://dashscope.aliyuncs.com/api-ws/v1/realtime` 与 `qwen3.8-omni-flash-realtime`，支持 16 kHz 语音输入、24 kHz 语音输出、语义 VAD 打断、中文语音转写、实时屏幕帧与 `computer_*` 工具调用。

```bash
cp .env.example .env.local
# 在 .env.local 中写入（也可用环境变量 DASHSCOPE_API_KEY 覆盖）
echo 'DASHSCOPE_API_KEY=sk-...' >> .env.local
./linux/start_linux.sh
```

## niri / wlroots Wayland 说明

- **鼠标输入**：除 `xdotool` / `ydotool` 外，Linux 执行器会在 niri / wlroots Wayland 下调用自带的 `linux/skydive-niri-input`（基于 `wlr-virtual-pointer-unstable-v1` 协议，支持移动、左右/中键点击、按下/抬起、滚轮）。`linux/start_linux.sh` 会在首次启动或 C 源码更新时调用 `linux/build_niri_input.sh` 自动编译；需要 `wayland-scanner`、`gcc`、`pkg-config` 和 Wayland 开发库。
- **键盘输入**：在 Wayland 下优先用 `wl-copy` + `ydotoold` 粘贴中文文本，英文短文本回退 `ydotool type`，最后回退 `wtype`。请确保 `ydotoold` 已运行（`systemctl --user enable --now ydotool.service`）；`start_linux.sh` 检测到 socket 缺失时也会尝试启动该 user service。
- **中文 UI 字体**：若 `.venv` 自带的 Python Tk 只提供 X11 `fixed` 字体（中文显示为方块/问号），可用系统 Python（需 `python3-tk`）创建轻量 UI 环境：`uv venv --python /usr/bin/python3 .venv-ui && uv pip install --python .venv-ui/bin/python numpy pillow pydantic websockets sounddevice`。启动脚本会优先使用 `.venv-ui/bin/python`。
- 其他依赖：`grim`（抓屏回退）、`wl-clipboard`、`libportaudio2`。
