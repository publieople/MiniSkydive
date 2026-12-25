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

`config.toml` 默认 `dialect = "qwen_realtime"`，使用阿里云百炼 `wss://dashscope.aliyuncs.com/api-ws/v1/realtime` 与 `qwen3.8-omni-flash-realtime`，支持 16 kHz 语音输入、24 kHz 语音输出、VAD 打断、中文语音转写、实时屏幕帧与 `computer_*` 工具调用。

默认语音检测使用更稳的 `server_vad`（`turn_detection_threshold = 0.5`、`turn_detection_silence_ms = 1500`、`turn_detection_prefix_padding_ms = 500`），避免把一句话拆成两次响应；可改成 `semantic_vad` / `semantic_vad_ec`（用 `semantic_vad_eagerness` 调整）或通过环境变量 `SKYDIVE_QWEN_VAD_TYPE`、`SKYDIVE_QWEN_VAD_THRESHOLD`、`SKYDIVE_QWEN_VAD_SILENCE_MS`、`SKYDIVE_QWEN_VAD_PREFIX_MS` 覆盖。

工具与 P0 鲁棒性（详见 `tests/test_qwen_p0.py`）：
- **小字放大 `computer_zoom`**：模型可把当前截图的一块区域（0..1000 归一化矩形）放大成高清局部图再看；Linux 客户端会按区域原生高清抓屏（`grim -g` / X11 局部裁剪），不再从 1280 宽截图上放大糊图，失败才回退裁剪。之后点击/拖拽/滚动坐标全部相对放大图，控制器自动换算回全屏真实坐标；每次任务最多 3 次，任何实际操作或新截图都会恢复全屏视角。`computer_zoom` 是只读工具，不改变屏幕。
- **结构化目标 `computer_targets` + `click(ref=...)`**：读取 Linux AT-SPI 无障碍元素树（需 `gsettings set org.gnome.desktop.interface toolkit-accessibility true`；可切换窗口并返回 role/name/屏幕坐标/归一化中心），也可在 Chrome 开启 `--remote-debugging-port=9222` 时读取当前页面 DOM 交互元素与中心坐标；元素 ref 在画面或焦点窗口变化后自动失效，过期点击会被拒绝并重新发包。终端等无无障碍树的窗口会回退截图坐标。
- **观察帧绑定**：模型动作（点击/拖拽/滚动/输入等）执行前会校验上次观察帧是否过期、画面是否显著变化或焦点窗口是否切换；过期则拒绝执行并补发最新帧，避免拿旧画面点错位置。`computer_zoom`、只读窗口/目标查询与打开应用/URL 不受此限制。
- **动作后验证 `observed_change`**：每个会改变界面的动作（含 `activate_window`、`open_url`）执行后会抓一张新帧并比较焦点窗口；工具结果附带 `observed_change: yes/no/unknown`、`changed_ratio` 和 `active_window_title`。返回 `no` 时会提示模型重新观察、不要原样重试。
- **去重与旧计划作废**：重复调用签名包含“工具+参数+当前画面指纹+焦点窗口+缩放状态”，画面变了才允许相同点击；同一响应里一次操作（含 zoom）之后排队的旧动作会被取消并要求基于新截图重新规划；连续多次无进展的只读观察/等待会被锁定，直接总结。
- **完成门禁**：如果用户要求的是操作类任务，但模型还没执行任何操作，或最后动作没有观察到变化，会在结束时插入一次系统检查提醒；仍无证据就标记为 `unverified`（UI 提示“未验证完成”），不静默宣称成功。
- **语音轮次（由控制器判断）**：会话 `turn_detection` 使用 `create_response=false` / `interrupt_response=false`，控制器根据转写自己决定。助手说话或任务中，短确认词（嗯、好的、继续、OK 等）不会打断；部分转写一旦确认不是确认词（或检测到“停/暂停/取消”等停止词）立即取消当前响应并停播；较长语音 0.65 秒仍未结束时也会打断，避免等完整 VAD 静音。
- 只是“询问/查看”（如“列出我打开的所有窗口”）时，只允许调用一次 `computer_list_windows`（`computer_zoom` 只读可用），禁止点击、打字、按键或打开应用。
- 语音转写过短或含糊（≤3 个字）时禁止调用工具，助手会先请用户重说。
- 同一工具同一参数在当前画面下重复调用会被阻止并立即停止当前任务（`SKYDIVE_QWEN_MAX_STEPS` 默认 10）。
- **抓帧与验证**：Linux 客户端缓存最近全分辨率帧并按请求裁剪 ROI、合并并发抓屏、快速回应 `media.frame.request`；屏幕变化检测循环默认 0.16s（`SKYDIVE_SCREEN_INTERVAL` 可调）。点击前先移动并短暂悬停，点击后优先比较目标附近局部区域，减少光标/时钟等全屏噪声误判。

回归测试：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_qwen_p0 -v`。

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

## Noctalia 顶栏组件与文字输入浮窗

可以把 MiniSkydive 完全收进 Noctalia 顶栏，不再常驻底部 Tk 窗口：

1. 安装插件：`./linux/install_noctalia_plugin.sh`（按当前仓库路径生成 `~/.local/share/noctalia/plugins/skydive/widget.luau`；同时确认 `linux/skydive-daemon.sh`、`linux/skydive_input.py` 可执行）；
2. 在 Noctalia 设置里启用 `po/skydive` 插件，把 `skydive` 加入 `bar.default.start`（例如放在 `tray` 与 `workspaces` 之间），并确保 `[widget.skydive]` 的 `type = "po/skydive:widget"`；若插件已启用，执行 `noctalia msg plugins disable po/skydive && noctalia msg plugins enable po/skydive` 重载脚本；
3. 用法：顶栏胶囊显示 `Skydive · 在听 / 处理中 / 已暂停 / 离线`。**左键**打开顶部文字输入浮窗（后端离线时先自动启动无窗口后端），**右键**停止后端。浮窗里“麦克风：开/关”切换实时语音监听，“停止”取消当前任务，“× / Esc”关闭浮窗；输入框按回车或点“发送”提交文字指令。
4. 浮窗用系统 `/usr/bin/python3` 的 GTK4 + `gtk4-layer-shell` 实现（Arch 包 `gtk4`、`python-gobject`、`gtk4-layer-shell`）。它是顶部居中的 layer-shell overlay，跨所有工作区可见，不进入 niri 的窗口列表；脚本会自动用 `LD_PRELOAD=/usr/lib/libgtk4-layer-shell.so` 重新执行自身，并通过 `Gtk.Application` 保证单实例。
5. 文字指令走 Qwen 同一实时会话的 **text-only 模式**：语音会话默认模态仍是 `["text", "audio"]`；提交文字时临时切到 `["text"]` 并跳过 VAD/音频输出，屏幕帧与 `computer_*` 工具照常可用，结束后恢复语音模态。因此没开麦克风时也能直接输入指令；浮窗支持中文输入法与剪贴板粘贴（`wl-copy` + `Ctrl+V`）。

无窗口后端命令：`./linux/skydive-daemon.sh {start|stop|restart|status}`，它通过 `linux/start_linux.sh --headless` 启动同一个 Linux 客户端与服务端。状态与文字接口：`GET /v1/widget`、`POST /v1/live`、`POST /v1/input/submit`、`GET /v1/input/stream`（SSE）。日志写入 `runs/daemon.log` 与 `runs/brain.log`。
