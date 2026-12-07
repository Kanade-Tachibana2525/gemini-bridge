# Gemini Bridge v2

<p align="center">
  <strong>Local-first auto-relay bridge between local coding agents (Antigravity <code>AGY</code> / DeepSeek Harness <code>DSH</code>) and Web Gemini (<code>gemini.google.com</code>)</strong><br/>
  <strong>面向本地代码 Agent（Antigravity <code>AGY</code> / DeepSeek Harness <code>DSH</code>）与网页端 Gemini 的本机优先自动中继桥梁</strong>
</p>

<p align="center">
  <a href="#简体中文">简体中文</a> · <a href="#english">English</a>
</p>

---

<a id="简体中文"></a>

## 简体中文

**零 Google Drive 同步延迟，零第三方 Python 依赖。** 在网页端 Gemini 完成全局架构审查与修改规划，由本地 Agent 原生落地修改并复用真实 KV Prompt Cache，配套静态高危安全门禁、浏览器原生通知与原地刷新 TUI 进度仪表盘。

### 整体架构

```mermaid
flowchart LR
    A[本地 Agent / CLI<br/>bridge_ctl.py / pack_context.py] -->|1. 脱敏快照 + 原始附件| B[本机 SSD 总线<br/>D:\gemini-bridge-bus]
    B <-->|HTTP 127.0.0.1:18765<br/>X-Bridge-Token 鉴权| C[bridge_daemon.py<br/>队列 + 审计 + 调度]
    C <-->|MV3 扩展直传中继| D[网页端 Gemini 标签页<br/>gemini.google.com]
    C -->|常规计划 → 自动执行| E[本地 AGY / DSH<br/>按项目复用会话缓存]
    C -->|高危命令 / 轮次上限| F[人工审批门禁<br/>扩展面板 / CLI]
    E -->|回执 + 语义去重快照| C
```

### 核心特性
- **本机优先高速总线**：彻底移除云盘中转延迟，采用本地事务队列（`pending` → `inflight` → `sent` / `failed`）+ 零第三方依赖 Python 多线程 HTTP 守护进程（`127.0.0.1:18765`，常量时间 `X-Bridge-Token` 鉴权）。
- **v2.2 规划先行协议（`type: PLAN`）**：网页端只做问题定位与逐文件精确修改规划，采用抗 Markdown 吞字符的 `[[[BRIDGE_TASK]]]` / `[[[BRIDGE_FETCH]]]` / `[[[BRIDGE_HANDOFF]]]` / `[[[BRIDGE_DONE]]]` / `[[[BRIDGE_END]]]` 协议块，不再吐巨型整文件代码或易炸的 `apply.py`，由本地 Agent 用原生文件编辑工具精准落地。
- **双模执行 & KV 缓存复用（`cli` / `ide`）**：
  - `cli` 模式：后台按项目目录复用 `agy --conversation <id>`，多轮实测 KV Cache 命中率 **85%–95%**；
  - `ide` 专属执行窗模式：每次新任务链自动开启 **1 个专属 IDE 执行窗口**（`[Bridge] <项目> · 执行窗`），不占用主聊天窗口，多轮任务全程在该专属窗内原生改代码并展示审阅卡片；实时监测 `transcript.jsonl` 净上下文水位与单窗轮次，满额自动创建接力窗口（W1 → W2）无缝交接。
- **0 Token 按需反查（`BRIDGE_FETCH`）**：网页端发现缺少上下文时可按需申请读取本机文件，严格受 `fetch_allowed_roots` 白名单保护，自动脱敏密钥并隔离同名跨目录文件。
- **上下文自动换窗接力**：实时追踪网页端轮次与估算 Token 水位；逼近上限时通过 `[[[BRIDGE_HANDOFF]]]` 主动压缩交接，遇到网页端上下文溢出提示时自动应急打包并新开会话无缝续跑。
- **静态安全审计门禁**：常规改代码、跑测试、构建全自动闭环；命中删除（`rm -rf`/`Remove-Item -Recurse`）、`git push` / `git reset --hard`、`.env`/凭据修改、系统目录操作、远程管道执行、`requires_human: true` 或轮次上限时强制暂停，等待用户 `approve` / `reject` 拍板。
- **Edge / Chrome MV3 扩展（`v2.2.18`）**：支持多策略文件上传与 Shadow DOM 上传进度检测、`MAIN` 世界发送回退、生成结束后非侵入式代码块折叠、`WAITING_WEB` / 人工补发断联自愈采单看门狗、浏览器原生通知（`chrome.notifications`）、`localhost`/`127.0.0.1` 双端点与超时诊断、状态徽标（含 `IDE` 待领单提示）与一键启停/审批/重置轮次/新本地会话按钮。
- **Windows 持久托管与断联加固**：支持 `start_bridge.ps1 -InstallStartup` / `bridge_ctl.py autostart install` 注册用户级登录自启计划任务（`GeminiBridgeDaemon`，由 Task Scheduler 独立托管，彻底避免重启、终端关闭或 IDE Job Object 回收导致失联）；服务端强制 Windows 独占端口绑定（`SO_EXCLUSIVEADDRUSE` 防双实例静默抢端口）、完整 Private Network Access (`Access-Control-Allow-Private-Network: true`) 响应头、客户端回环代理直连（防 Clash/v2rayN 劫持 `127.0.0.1`）与 `pythonw.exe` 无窗日志重定向。
- **原地刷新 TUI 进度仪表盘（`watch_bridge.ps1`）**：零闪烁 ANSI 仪表盘，实时展示 6 步流水线状态、动态耗时、Worker 进程 CPU/内存活性、轮次与上下文水位条、实时改动文件雷达以及增量事件日志流。

### 运行环境
- **操作系统**：Windows 10 / 11（推荐 PowerShell 7，向下兼容 Windows PowerShell 5.1）
- **Python**：Python 3.10+（仅使用标准库，无需 `pip install`）
- **浏览器**：Microsoft Edge 或 Google Chrome（Manifest V3）
- **本地执行端**：`PATH` 中已安装 `agy`（Antigravity CLI）和/或 `dsh`

### 快速开始

#### 1. 克隆并启动本地守护进程
```powershell
git clone https://github.com/Kanade-Tachibana2525/gemini-bridge.git "$HOME\.gemini\bridge-tools"
# 推荐：注册 Windows 登录自启计划任务并立即持久启动（重启或关闭终端/IDE 后仍在线）
pwsh -NoProfile -ExecutionPolicy Bypass -File "$HOME\.gemini\bridge-tools\start_bridge.ps1" -InstallStartup
```
首次运行会自动初始化总线目录 `D:\gemini-bridge-bus`（可通过 `-BusDir` / `--bus` 自定义），生成 `bridge_config.json` 并输出配对 `PAIR_TOKEN`。

> 如需允许网页端通过 `BRIDGE_FETCH` 反查你的业务仓库，请将对应项目根目录添加到 `D:\gemini-bridge-bus\bridge_config.json` 的 `fetch_allowed_roots` 列表中。

#### 2. 加载 Edge / Chrome 扩展
1. 打开 `edge://extensions`（或 `chrome://extensions`），开启**开发人员模式**。
2. 点击**加载解压缩的扩展**，选择仓库中的 `chrome-extension/` 目录。
3. 打开任意标准 [Google Gemini](https://gemini.google.com/app) 对话页（建议使用「对话」模式）。
4. 点击 **Gemini Bridge Relay** 扩展图标，填入 `PAIR_TOKEN` 保存，再点击**绑定当前页**。

#### 3. 配置网页端 Gemini 协议指令
将 [docs/CLOUD_GEM_PROMPT.md](docs/CLOUD_GEM_PROMPT.md) 内容粘贴到你的 Gemini Web Skill / Gem 指令中，使网页端稳定输出标准 `[[[BRIDGE_*]]]` 协议块。

#### 4. （可选）安装本地 Agent Skill
将 [skills/gemini-bridge/SKILL.md](skills/gemini-bridge/SKILL.md) 复制到你的 Agent Skills 目录（如 AGY 的 `~/.gemini/config/skills/gemini-bridge/SKILL.md` 或 DSH 的 `~/.dsh/skills/gemini-bridge/SKILL.md`），即可直接在对话中使用 `/gemini-bridge <需求>` 一键发单并自动挂后台回告。

### 常用 CLI 命令
```powershell
# 打包目标目录与可选附件并自动发往网页端开启闭环
py -3 bridge_ctl.py send --target "D:\path\to\project" --attach "data.csv" -m "全面审查架构并修复缺陷"

# 等待任务链事件（退出码 10 = IDE 待领单，0 = DONE，2 = PAUSED_HUMAN）
py -3 bridge_ctl.py wait-event --timeout 1800

# 查看守护进程与扩展实时状态 / 管理 Windows 开机自启托管
py -3 bridge_ctl.py status
py -3 bridge_ctl.py autostart install    # 注册登录自启计划任务
py -3 bridge_ctl.py autostart status     # 检查自启任务与存活状态
py -3 bridge_ctl.py autostart uninstall  # 移除自启任务

# 打开实时 ANSI TUI 进度仪表盘
py -3 bridge_ctl.py watch

# 切换 AGY 执行模式（cli = 后台同会话缓存复用；ide = 当前 IDE 同窗闭环 + 满额自动接力换窗）
py -3 bridge_ctl.py mode cli
py -3 bridge_ctl.py mode ide

# 人工审批与运维控制
py -3 bridge_ctl.py approve
py -3 bridge_ctl.py reject --reason "需要人工复核"
py -3 bridge_ctl.py pause
py -3 bridge_ctl.py resume --reset-round
py -3 bridge_ctl.py rollover
py -3 bridge_ctl.py reset-local
py -3 bridge_ctl.py stop
py -3 bridge_ctl.py down
```

### 运行测试
```powershell
py -3 test_bridge_v2.py
```

---

<a id="english"></a>

## English

**Zero Google Drive sync latency. Zero third-party Python dependencies.** Plan and review architecture on Web Gemini, execute edits natively on your local machine with real KV Prompt Cache reuse, backed by a static safety gate, native browser notifications, and an in-place ANSI TUI progress dashboard.

### Architecture

```mermaid
flowchart LR
    A[Local Agent / CLI<br/>bridge_ctl.py / pack_context.py] -->|1. Desensitized Snapshot + Files| B[Local SSD Bus<br/>D:\gemini-bridge-bus]
    B <-->|HTTP 127.0.0.1:18765<br/>X-Bridge-Token| C[bridge_daemon.py<br/>Queue + Audit + Dispatcher]
    C <-->|MV3 Extension Relay| D[Web Gemini Tab<br/>gemini.google.com]
    C -->|Safe Plan -> Auto Run| E[Local AGY / DSH<br/>Per-Project Session Cache]
    C -->|High-Risk / Limit| F[Human Approval Gate<br/>Extension Popup / CLI]
    E -->|Receipt + Semantic Dedupe Snapshot| C
```

### Key Features
- **Local-First High-Speed Bus**: Replaces cloud-drive polling with a local transactional queue (`pending` → `inflight` → `sent` / `failed`) and a zero-dependency Python 3 multi-threaded HTTP daemon (`127.0.0.1:18765`, constant-time `X-Bridge-Token` auth).
- **v2.2 Plan-Only Protocol (`type: PLAN`)**: Web Gemini acts as the architect—outputting structured Markdown-safe protocol blocks (`[[[BRIDGE_TASK]]]`, `[[[BRIDGE_FETCH]]]`, `[[[BRIDGE_HANDOFF]]]`, `[[[BRIDGE_DONE]]]`, `[[[BRIDGE_END]]]`) with file-by-file modification specs instead of bloated full-file dumps. Local agents apply edits natively.
- **Dual Execution Modes (`cli` / `ide`) & KV Prompt Cache Reuse**:
  - `cli` mode: background per-project `agy --conversation <id>` reuse hitting **85%–95%** KV Prompt Cache;
  - `ide` dedicated worker window mode: automatically launches **1 dedicated IDE worker conversation** (`[Bridge] <project> · 执行窗`) per task chain—keeping your main chat free—while reusing that single window across all rounds with native diff review cards; tracks post-compact tokens from `transcript.jsonl` + turn count and auto-relays to W2 when approaching budget.
- **0-Token On-Demand `BRIDGE_FETCH`**: Web Gemini can request additional local files on demand, strictly restricted to `fetch_allowed_roots` with automatic secret redaction and collision isolation.
- **Automatic Context Rollover**: Monitors web session turns & estimated token budget; proactively compresses state via `[[[BRIDGE_HANDOFF]]]` or reactively recovers from web context-overflow prompts into a fresh chat automatically.
- **Static Security Gate**: Auto-runs routine edits, builds, and tests; intercepts destructive commands (`git push`, `git reset --hard`, recursive delete, `.env`/secret edits, system paths, remote pipe execution, `requires_human: true`, or round limits) and pauses for explicit human approval (`approve` / `reject`).
- **Edge/Chrome MV3 Extension (`v2.2.18`)**: Supports multi-strategy file upload with Shadow DOM spinner detection, `MAIN`-world send fallback, post-generation non-invasive code-block folding, `WAITING_WEB` & manual-send self-healing auto-collect watchdog, native browser notifications (`chrome.notifications`), `localhost` + `127.0.0.1` support with `AbortController` timeouts & actionable diagnostics, status badges (`IDE` / `RUN` / `OK` / `!`), and one-click controls.
- **Windows Persistence & Connection Hardening**: `start_bridge.ps1 -InstallStartup` / `bridge_ctl.py autostart install` registers a user-level Windows Scheduled Task (`GeminiBridgeDaemon`) decoupled from caller Job Objects and surviving reboots/IDE restarts; daemon enforces Windows exclusive socket binding (`SO_EXCLUSIVEADDRUSE`), Chromium Private Network Access (`Access-Control-Allow-Private-Network: true`) headers, loopback proxy bypass for CLI requests, and headless `pythonw.exe` log redirection.
- **In-Place TUI Dashboard (`watch_bridge.ps1`)**: Flicker-free ANSI dashboard showing the 6-stage pipeline, live elapsed timer, worker CPU/RAM activity, context budget bars, real-time modified-file radar, and incremental daemon event stream.

### Requirements
- **OS**: Windows 10 / 11 (PowerShell 7 recommended; compatible with Windows PowerShell 5.1)
- **Python**: Python 3.10+ (stdlib only, no `pip install` required)
- **Browser**: Microsoft Edge or Google Chrome (Manifest V3)
- **Local Executor**: `agy` (Antigravity CLI) and/or `dsh` available in `PATH`

### Quick Start

#### 1. Clone & Start the Local Daemon
```powershell
git clone https://github.com/Kanade-Tachibana2525/gemini-bridge.git "$HOME\.gemini\bridge-tools"
# Recommended: install Windows logon Scheduled Task & start persistently
pwsh -NoProfile -ExecutionPolicy Bypass -File "$HOME\.gemini\bridge-tools\start_bridge.ps1" -InstallStartup
```
On first run, the daemon initializes `D:\gemini-bridge-bus` (override via `-BusDir` / `--bus`), creates `bridge_config.json`, and prints your pairing `PAIR_TOKEN`.

> Add your workspace root directories to `fetch_allowed_roots` in `D:\gemini-bridge-bus\bridge_config.json` if you want Web Gemini to use on-demand `BRIDGE_FETCH`.

#### 2. Load the Edge / Chrome Extension
1. Open `edge://extensions` (or `chrome://extensions`) and enable **Developer mode**.
2. Click **Load unpacked** and select the `chrome-extension/` directory.
3. Open a standard [Google Gemini](https://gemini.google.com/app) chat tab.
4. Click the **Gemini Bridge Relay** icon, paste your `PAIR_TOKEN`, save, and click **绑定当前页** (Bind Current Tab).

#### 3. Configure Web Gemini Protocol Instructions
Paste [docs/CLOUD_GEM_PROMPT.md](docs/CLOUD_GEM_PROMPT.md) into your Gemini Web Skill / Gem instructions so Web Gemini consistently emits valid `[[[BRIDGE_*]]]` protocol blocks.

#### 4. (Optional) Install the Agent Skill
Copy [skills/gemini-bridge/SKILL.md](skills/gemini-bridge/SKILL.md) into your agent's skills directory (e.g., `~/.gemini/config/skills/gemini-bridge/SKILL.md` for AGY or `~/.dsh/skills/gemini-bridge/SKILL.md` for DSH) to enable the `/gemini-bridge <task>` slash command with automatic completion callbacks.

### Project Layout / 目录结构

| Path | Description / 说明 |
| --- | --- |
| `bridge_common.py` | Shared config, atomic file writes, protocol parser, dot-path healer, static security auditor / 公共配置、原子写盘、协议解析、安全审计 |
| `bridge_daemon.py` | Local HTTP server, transactional queue, inbox dispatcher, session cache, rollover & FETCH / 本地守护进程、队列与自动调度 |
| `bridge_ctl.py` | CLI controller (`send`, `wait`, `status`, `watch`, `mode`, `approve`, `reject`, `down`, etc.) / 命令行控制器 |
| `bridge_inbox.py` | Inbox scanner, pre-edit backup, git patch applier, collision-free reply materializer / 收件箱扫描、备份、补丁与归档 |
| `pack_context.py` | Zero-token desensitized context packer with symlink guard & semantic SHA-256 dedupe / 脱敏上下文打包与语义去重 |
| `watch_bridge.ps1` | In-place ANSI TUI live progress dashboard / 原地刷新实时进度仪表盘 |
| `start_bridge.ps1` / `stop_bridge.ps1` | Daemon startup & graceful shutdown scripts / 守护进程优雅启停脚本 |
| `chrome-extension/` | Edge/Chrome MV3 relay extension (`v2.2.18`) / 浏览器中继扩展 |
| `docs/CLOUD_GEM_PROMPT.md` | Cloud-side v2.2 Plan-Only protocol prompt / 云端协议提示词 |
| `skills/gemini-bridge/SKILL.md` | Slash-command skill definition for AGY / DSH / 双端 Skill 定义 |
| `test_bridge_v2.py` | Automated unit & integration test suite (23 tests / 27 scenarios, JS syntax, Python compile, PowerShell AST) / 全量回归测试套件 |

### Running Tests
```powershell
py -3 test_bridge_v2.py
```

---

## License

[MIT](LICENSE)
