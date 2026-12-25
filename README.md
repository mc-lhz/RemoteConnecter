# RemoteConnecter — 学校电脑管理系统

Flask 后端 + 浏览器控制端的局域网远程管理工具：在一台机房电脑上运行单文件服务，任何浏览器打开即可远程操作它——无需在被控端安装客户端。

## 功能特性

- **多会话远程终端**：Windows ConPTY / Linux 真 PTY（xterm.js），多会话 + 断线保活重连 + 刷新恢复画面回放
- **实时屏幕 + 远程键鼠**：MJPEG 推流带画质预设（流畅/标准/高清，页面隐藏自动暂停），远程点击/滚轮/拖拽/键盘（含 IME 与修饰键处理）
- **文件管理器**：网格视图 + 图片缩略图、拖拽/框选/长按批量操作、上传下载、压缩、预览、右键菜单（12 项）、排序与隐藏项
- **系统面板**：硬件状态（CPU/内存/磁盘/运行时长 + 走势曲线）、快动作（音量/锁屏/关显示器/睡眠）、电源管理、进程/窗口/应用管理
- **在线 Office 文档**：浏览器内编辑 docx/xlsx/pptx/pdf（OnlyOffice 系），见独立插件仓库 [RemoteOffice](https://github.com/mc-lhz/RemoteOffice)
- **VS Code 风格代码工作台**：Monaco 编辑、文件树、搜索/替换、快捷键、内嵌终端、F5 运行，见独立插件仓库 [RemoteVSCode](https://github.com/mc-lhz/RemoteVSCode)
- **插件系统**：`plugins/` 目录 + `plugin.json` 清单，四级目录覆盖（程序自带 / exe 同级 / ProgramData / APPDATA）
- 插件目录（Linux）：`plugins/`（自带）→ 可执行文件同级 `plugins` → `/usr/local/share/RemoteConnecter/plugins`、`/usr/share/RemoteConnecter/plugins` → `~/.local/share/RemoteConnecter/plugins`、`~/.config/RemoteConnecter/plugins`
- 其它：B 站音乐播放/转码、屏幕截图控制、自动更新

> **安全提示**：本项目本身**无鉴权**，任何能访问该端口的人都可读取/修改文件、执行命令。请勿直接暴露到公网，仅在可信局域网使用，必要时配合防火墙或反向代理鉴权。

## 快速开始

```bat
:: 开发运行（默认监听 0.0.0.0:80；RC_PORT 覆盖端口，RC_DEBUG=0 关闭调试器）
python39\python.exe RemoteConnecter.py

:: 生产打包（单文件 exe + UPX，产物 dist\RemoteConnecter.exe）
build.cmd
:: 调试打包（保留控制台窗口看日志）
build.cmd --show-console
```

浏览器打开 `http://<主机IP>/` 即进入首页；`/monitor` 系统面板、`/files` 文件管理器、`/terminal` 终端、`/screenshot` 实时屏幕、`/code` 代码工作台。

## Linux 运行（Ubuntu 22.04/24.04、Kali 等，优先 X11 桌面）

```bash
# 1. 系统依赖（按实际需要安装）
sudo apt-get install -y python3-venv python3-pip xdg-utils wmctrl xdotool \
    x11-xserver-utils xprintidle pulseaudio-utils playerctl ffmpeg \
    libx11-6 libxcb1 libsdl2-2.0-0 libsdl2-mixer-2.0-0

# 2. Python 依赖（pywinpty 通过环境标记自动跳过）
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 3. 启动（Linux 非 root 默认端口 8080；RC_PORT 可覆盖）
RC_PORT=8080 .venv/bin/python RemoteConnecter.py
# 若需绑定 80：RC_PORT=80 sudo .venv/bin/python RemoteConnecter.py
# 或：sudo setcap cap_net_bind_service=+ep "$(readlink -f .venv/bin/python)"
```

浏览器打开 `http://<主机IP>:8080/`。终端默认使用 `$SHELL`（回退 `/bin/bash`），预设按钮为 bash/sh；屏幕、键鼠、窗口列表依赖 X11 + `wmctrl`/`xdotool`/`python-xlib`，Wayland 或无 DISPLAY 环境下这些接口会返回明确错误而不影响终端/文件/面板等基础功能。

### Linux 打包

```bash
./build.sh              # 默认 --onedir，产物 dist/RemoteConnecter/RemoteConnecter
./build.sh --onefile    # 单文件（需留意 /tmp noexec 与启动解压耗时）
./build.sh --upx        # 可选，需要系统安装 upx
```

`build.sh` 自动扫描 `functions/**/*_bp.py` 生成 `--hidden-import`、自动收集各模块 `templates`/`static` 与 `plugins`。打包用 Python 需带共享库 `libpython3.x.so`（Ubuntu 安装 `python3-dev`；pyenv 静态编译版不可用，可用 `PYTHON=/path/to/python ./build.sh` 指定）。若需打包 B 站音乐转码能力，把 Linux 版 ffmpeg 放到 `bin/ffmpeg`（否则运行时回退系统 PATH 中的 `ffmpeg`）。`Installer/` 为 Windows 专属安装器，Linux 跳过。更新资产名默认 `RemoteConnecter-linux-x86_64`，可用 `RC_UPDATE_ASSET` 覆盖。

## 目录结构

```
RemoteConnecter/
├── RemoteConnecter.py    # 入口（装配宿主：内置蓝图 + 插件 + WebSocket）
├── hosts/                # 宿主层：blueprintHost（内置模块发现）/ pluginHost（插件加载）
├── functions/            # 内置业务模块（自动扫描 *_bp.py）
│   ├── main/             # 首页/文件浏览/上传
│   ├── term/             # 终端（多会话 ConPTY）
│   ├── screen/           # 实时屏幕 + 远程键鼠
│   ├── monitor/          # 系统面板
│   ├── files/            # 文件管理器
│   ├── bilimusic/        # B 站音乐
│   └── update/           # 自动更新
├── plugins/              # 插件目录（sample / proxy / process 入库；code、office 为独立仓库）
├── python39/             # 内嵌 Python 环境（不入库）
└── build.cmd             # 打包脚本（自动扫描模块与数据目录）
```

## 插件开发

新插件最小结构（放入 `plugins/<id>/`）：

```
plugins/<id>/
├── plugin.json       # {"id": "<id>", "entry": "<id>_bp.py"}
├── <id>_bp.py        # Blueprint，路由 /<id>/...
├── templates/        # 页面模板（可选）
└── static/           # 静态资源，自动挂载到 /<id>/static（可选）
```

插件在宿主中以 `rcplugin_<id>` 独立加载，单个插件失败不阻断启动；打包时 `build.cmd` 自动收集 `plugins/` 与内置模块，无需改脚本。

## 构建注意

- 必须用仓库内 `python39\python.exe`（嵌入式 3.9，干净依赖）
- **绝不能加 `-w`**（windowed 子系统会导致 ConPTY 崩溃 0xc0000142），生产用 `--hide-console hide-early`
- 新增业务零改脚本：`functions/<name>/<name>_bp.py` + 自动扫描（详见 `MEMORY.md` 打包章节）

## 已知限制

- **Wayland**：截图/鼠标键盘/窗口列表依赖 X11（`mss`/`python-xlib`/`wmctrl`）；Wayland 下相关接口返回明确不可用，终端/文件/首页/面板数据仍可用（可选 `ydotool` 扩展）。
- **无头服务器**：无 `DISPLAY` 时 `/screenshot/api/size` 返回 503、`/screenshot/api/stream` 返回 503 JSON、`/screenshot/api/control` 返回 501；文件记事本打开返回 `ok:false`，服务不崩溃。
- **无音频设备**：`pygame.mixer` 初始化失败时 B 站音乐控制返回 `success:false` + 原因。
- **权限**：Linux 非 root 不能绑定 80 端口（默认 8080）；锁屏/休眠/重启/关机依赖 `loginctl`/`systemctl`，容器内或无 systemd 时返回 `ok:false` + 原因。
- **Windows 回归**：全部平台差异由 `sys.platform == 'win32'` 分支隔离，Windows 原有 ConPTY/ConPTY 保活/ConPTY 回放/DEC 模式追踪/安装器逻辑未删除，Windows 行为以静态审查为准（Linux 环境无法实测）。

## 长期维护文档

`MEMORY.md` 记录了历年关键改动、踩坑与打包/测试约定，是本项目的工程记忆主文档。