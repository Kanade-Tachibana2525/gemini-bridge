---
name: gemini-bridge
description: 通用跨端自动桥梁 v2（Antigravity / DSH 双端通用）：本机高速总线（D:\gemini-bridge-bus）+ Edge/Chrome 扩展直传通道，零谷歌云盘延迟打通本地 AGY/DSH 与网页端 Gemini。支持零 Token 打包上下文/数据自动发信给网页端、网页端按需反查本机文件、自动收信安全审计并按 executor 路由拉起 AGY/DSH 执行与多轮回传闭环。当用户说“发给云端”、“自动联调”、“收信”、“接单”、“打包快照给云端”、“启动桥接”或输入 /gemini-bridge 时触发。
---

# gemini-bridge v2 · AGY / DSH ⇄ 网页端 Gemini 自动中继桥梁

> 架构升级：彻底移除 Google Drive 同步中转，改为 **本机总线 (`D:\gemini-bridge-bus`) + 本地守护进程 (`127.0.0.1:18765`, Token 鉴权) + Edge/Chrome MV3 扩展直传**。常规改代码与跑验证命令全自动闭环，高危动作强制拦截弹窗人工拍板。

## `/gemini-bridge` 快捷指令一键路由（最高优先级 · 严格执行）

> **铁律（严禁违背）**：只要用户输入 `/gemini-bridge <需求>`，**第一步必须立即把目标目录/文件打包发往网页端（`bridge_ctl.py send`）**。**严禁**先在本地擅自读代码分析、擅自改文件或替云端做方案——规划与修改方案全权交由网页端完成，本地只做打包发信与后续接单落地。

当用户直接输入 `/gemini-bridge`（可带参数）时，**立即按以下规则直接执行，不要反问废话**：

1. **`/gemini-bridge`（无参数，或“启动”/“开启”）**
   - 先执行 `py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" status`；若守护进程离线，优先执行 `py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" up`（若已通过 `start_bridge.ps1 -InstallStartup` 注册 `GeminiBridgeDaemon` 计划任务，将由 Task Scheduler 持久拉起，退出对话/重启不掉线）；仅当仍未存活时在 AGY 中回退用 `run_command(..., IsDaemon=True)` 启动 `py -3 "$HOME\.gemini\bridge-tools\bridge_daemon.py" --bus "D:\gemini-bridge-bus"`，再查一次 `bridge_ctl.py status`。
   - 简短汇报：守护状态（已在线/刚启动）、`bound_tab` 是否已绑定 Edge/Chrome 的 Gemini 标签页（若为 `null` 提醒去 Edge 点扩展「绑定当前页」）、轮次与收件箱数。

2. **`/gemini-bridge <任务需求>`（带需求描述，可夹带路径/数据文件）**
   - 直接以当前工作区为 `--target`（若用户明确指定其他路径则用其路径），把提到的 `.csv`/`.xlsx`/`.pdf`/`.png` 等放入 `--attach`，执行（`send` 会自动拉起未运行的守护进程，并返回 `completion_seq`）：
     ```powershell
     py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" send --target "<当前工作区或指定目录>" --attach "<可选文件>" -m "<用户的需求>"
     ```
   - 若用户明确说“用 DSH 执行”，加 `--executor dsh`。
   - **自动闭环回告与 IDE 专属执行窗分工**：
     - 发单成功后，检查返回 JSON 中的 `completion_seq` 与 `ide_worker_conv_id`：
       - **若返回了非空 `ide_worker_conv_id`（`ide` 专属执行窗已自动在侧边栏拉起）或当前为 `cli` 模式**：主窗口**只需挂 `bridge_ctl.py wait`**（不抢领单，主窗口自由），设 `WaitMsBeforeAsync=500`, `IsDaemon=False`, `NotificationTimeoutSeconds=1800`：
         ```powershell
         py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" wait --since-seq <completion_seq> --timeout 1800
         ```
         随后简短回复用户「已发往网页端并开启专属 IDE 执行窗（或后台 CLI），全部跑完或需拍板时自动回报」。
       - **若在专属执行窗 W1/W2 内（或显式加了 `--in-current-window`）**：挂 `bridge_ctl.py wait-event --since-seq <completion_seq> --timeout 1800`。唤醒后若输出 JSON `outcome == "ready_for_ide"`（`READY_FOR_IDE`）：
         1. 立即执行 `bridge_ctl.py ide-claim <task_id>`；
         2. 在本执行窗口内读取 `ide_pending_task.task_file`，原生使用 `edit_file`/`write_file` 落地改动、跑验收测试、写回执到 `02-outbox_from_agy/<task_id>-receipt.md` 并归档；
         3. 执行 `bridge_ctl.py ide-submit <task_id>`（自动计算本窗口 `transcript.jsonl` 净上下文水位、刷新快照推回网页端）；
         4. 根据 `ide-submit` 返回的 `next_action`：
            - `"wait_next"`：继续在本窗口挂下一个 `bridge_ctl.py wait-event --since-seq <completion_seq> --timeout 1800`；
            - `"handoff_done"`：本窗口上下文/轮次已达阈值并已自动创建接力窗口 W2（`handoff_conv_id`），汇报交接结果并优雅结束本窗口，不再挂 `wait-event`；
            - `"stopped_or_done"`：直接向用户播报阶段结果。
     - 当 `wait` / `wait-event` 收到 `done` 或 `paused_human` 时，直接按返回 JSON（`outcome`、`last_completion.summary`、`pause_reason`、`pending_approval`）把结果或待审批项简洁播报给用户。

3. **`/gemini-bridge <子命令>` 快捷运维**
   - `status` → `bridge_ctl.py status`
   - `stop` / `关闭` → `bridge_ctl.py stop`（仅急停队列）或 `bridge_ctl.py down`（停止后台守护进程）
   - `pause` / `resume` / `approve` / `reject` / `rollover` / `test` → 分别执行 `bridge_ctl.py pause | resume --reset-round | approve | reject | rollover | test-web`
   - `ide` / `专属窗` → `bridge_ctl.py mode ide`（切换为 IDE 专属单执行窗模式：每次任务链只开 1 个专属执行窗，满额自动换窗接力）
   - `cli` / `后台` → `bridge_ctl.py mode cli`（切回静默后台 CLI 缓存复用模式）
   - `watch` / `监控` → `bridge_ctl.py watch`（弹出原地刷新 TUI 进度仪表盘）
   - `wait` / `等完成` → 后台挂 `bridge_ctl.py wait-event --timeout 1800`（`ide` 模式自动唤醒领单，`cli` 模式完成后自动回告）
   - `new-local` / `重置本地会话` → `bridge_ctl.py reset-local`（清空本地缓存会话绑定，下一轮新开 Antigravity 对话）
   - `收信` / `接单` → 直接走下方「动作二」执行 `01-inbox_from_gemini` 中的任务单。

## 固定目录与工具
- **本机总线根目录**：`D:\gemini-bridge-bus`
  - `01-inbox_from_gemini` — 网页端直采落盘的任务单与附件
  - `02-outbox_from_agy` — 本地 AGY / DSH 执行回执与交接单
  - `03-context_snapshots` — `pack_context.py` 生成的脱敏上下文快照
  - `04-web_queue` — 出站发信队列（`pending` / `inflight` / `sent` / `failed`）
  - `99-archive` — 已消费归档与覆写前备份
  - `bridge_config.json` — 端口、Token、默认执行端（默认 `agy`）、`max_rounds`（默认 `5`）、`fetch_allowed_roots`、可选 `mirror_drive_dir`
  - `CLOUD_GEM_PROMPT.md` — 粘贴到网页端 Gemini Gem 的 v2 协议指令
- **本地工具集**：`$HOME\.gemini\bridge-tools`（统一用 `py -3` 调用）
  - `start_bridge.ps1` / `stop_bridge.ps1` — 后台启停自动中继守护进程
  - `bridge_ctl.py` — 发信、查状态、放行/驳回、暂停/恢复/急停、连通测试
  - `pack_context.py` — 0 Token 脱敏打包（支持 `--auto-send` 直接推给网页端）
  - `bridge_inbox.py` — 收件箱扫描、备份、Patch 校验、静态安全审计、归档
  - `chrome-extension\` — Edge / Chrome 通用 MV3 扩展目录

## 安全熔断规则
1. **自动放行范围**：常规文件写入/修改、运行任务单指定脚本/测试/编译命令。
2. **强制拦截拍板**：涉及删除正式文件（`rm -rf`/`Remove-Item -Recurse`/`shutil.rmtree`）、`git push` / `git reset --hard`、修改 `.env`/密钥/凭据、系统目录变更、任务单标明 `requires_human: true` 或触发 `max_rounds` 轮次上限，守护进程自动暂停并弹窗通知，必须经用户 `bridge_ctl.py approve` 或扩展面板点击「放行」后才可执行。
3. **禁止擅自改写方案**：云端任务单已明确步骤、脚本、文本或补丁时直接落地执行；若报错如实写入回执交回云端定位修复。
4. **覆盖前备份**：覆写重要原文件前先执行 `bridge_inbox.py backup`。

---

## 动作一：打包上下文 / 数据并自动发信给网页端（推荐）

一行命令完成 **脱敏打包 + 附加原始数据文件（`.csv`/`.xlsx`/`.pdf`/`.png` 等）+ 自动推给网页端开始规划**：

```powershell
py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" send `
  --target "<目标目录或文件>" `
  --attach "<可选数据文件1>" "<可选数据文件2>" `
  --executor agy `
  -m "<给网页端的具体需求或任务说明>"
```

- 也可以直接用打包脚本加 `--auto-send`：
  ```powershell
  py -3 "$HOME\.gemini\bridge-tools\pack_context.py" --target "<目标目录>" --auto-send -m "<说明>"
  ```
- 仅本地打包不发信时去掉 `--auto-send` 即可。
- 完成后告知用户已入队发信及估算 Token 数，**不要**再在本地把整个仓库内容总结一遍浪费额度。

---

## 动作二：收信接单执行（守护进程自动触发 或 用户手动说“收信”）

1. **扫描校验**
   ```powershell
   py -3 "$HOME\.gemini\bridge-tools\bridge_inbox.py" scan
   ```
   - `inbox_count == 0`：告知收件箱为空并附上 `latest_archived`。
   - 任一任务 `ready == false`：停止并提示附件不完整。

2. **解析与安全前置**
   - 读取任务单 `.md`，确认 `target_dir`、`executor`、`verify_commands`、`forbidden`。
   - 手动触发场景下，若遇高危命令/删除/`git push`/`.env`/待拍板项，先停步向用户确认；覆写重要原文件前先备份：
     ```powershell
     py -3 "$HOME\.gemini\bridge-tools\bridge_inbox.py" backup "<task_id>" --base "<target_dir>" "<file1>" "<file2>"
     ```

3. **确定性落地与校验**
   - **云端规划单（`type: PLAN` / 无外挂脚本，默认主力模式）**：直接读取目标目录中的真实文件，严格按云端列出的逐文件修改方案，用原生 `edit_file` / `write_file` 工具精准落地修改（IDE 会自动呈现 `N 个文件变更 +XX -YY [审阅]` 卡片），并跑完验收测试。
   - **完整文件 / 脚本 / 文档（如有外挂文件）**：按 UTF-8 落盘或运行外挂脚本。
   - **Git Patch**：
     ```powershell
     py -3 "$HOME\.gemini\bridge-tools\bridge_inbox.py" apply-patch "<patch_file>" --repo "<target_dir>"
     ```
   - **命令与验证**：按序跑完 `verify_commands`，完整保留退出码与关键 stdout/stderr（报错保留 traceback）。

4. **写客观回执、刷新快照并归档**
   - 写入 `D:\gemini-bridge-bus\02-outbox_from_agy\<task_id>-receipt.md`（只写客观事实）：
     - **执行端**：`AGY` 或 `DSH`
     - **状态**：`COMPLETED` / `PARTIAL` / `FAILED` / `BLOCKED`
     - **产物与改动清单**：文件路径、大小/行数
     - **执行与校验输出**：退出码、关键输出或报错堆栈
     - **阻塞 / 待拍板项**：无则写 `None`
   - 守护进程执行结束后会自动对 `target_dir` 做确定性快照刷新，并用忽略时间戳的语义 SHA-256 去重（仅内容有变化才附加新快照）；手动收信场景若改动了目标目录内容，可主动刷新快照（**不要加 `--auto-send`**）：
     ```powershell
     py -3 "$HOME\.gemini\bridge-tools\pack_context.py" --target "<target_dir>"
     ```
   - 归档已消费任务单：
     ```powershell
     py -3 "$HOME\.gemini\bridge-tools\bridge_inbox.py" archive "<task_id>"
     ```
   - **注意**：如果是用户手动触发“收信”且希望执行完立刻自动发回网页端，再补一句：
     ```powershell
     py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" send --attach "D:\gemini-bridge-bus\02-outbox_from_agy\<task_id>-receipt.md" -m "已执行 <task_id>，请审阅回执"
     ```

---

## 动作三：启停与运维控制

```powershell
# 后台启动守护进程并显示配对 Token（加 -InstallStartup 注册开机自启计划任务，防重启或关闭 IDE 后失联）
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.gemini\bridge-tools\start_bridge.ps1" -InstallStartup

# 查看状态 / 放行高危单 / 驳回 / 暂停 / 恢复 / 急停 / 连通测试
py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" status
py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" approve
py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" reject
py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" pause
py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" resume --reset-round
py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" stop
py -3 "$HOME\.gemini\bridge-tools\bridge_ctl.py" test-web
```
