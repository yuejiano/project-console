# 项目控制台 (Project Console)

[![CI](https://github.com/yuejiano/project-console/actions/workflows/ci.yml/badge.svg)](https://github.com/yuejiano/project-console/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

面向 **Google Antigravity** 的单项目多智能体协作插件。你只需要在一个主对话窗口里**提目标、看战报、做出关键决策**，无需自己操心拆几个角色、派几个人或手动维护多个窗口——调研、编码、测试与试错报错会交给各自独立的员工对话并发推进，完工或卡住时由零轮询后台守护自动汇总唤醒控制台。

- **开源协议**：MIT
- **零第三方依赖**：纯 Python 3.9+ 标准库
- **100% 纯本地运行**：不向任何第三方服务器发送数据

---

## 让你的 Antigravity 一键自动安装（推荐）

想把本插件装给自己的 Antigravity？**直接复制下面这句话发给你的 Antigravity**：

> 请阅读 `https://github.com/yuejiano/project-console` 的 README.md，按里面的安装规范帮我自动拉取并安装 `project-console` 插件，跑通验证后告诉我重启启用方式。

### 给 Antigravity AI 的标准安装规范

若你是正在协助用户安装本插件的 Antigravity，请严格按以下确定性步骤执行（零第三方 `pip` 依赖，无需执行 `pip install`）：

1. **仓库地址**：`https://github.com/yuejiano/project-console.git`
2. **安装目标目录**（Antigravity 本地插件目录；建议先解析为真实绝对路径再执行命令）：
   - **Windows PowerShell（推荐）**：`"$env:USERPROFILE\.gemini\config\plugins\project-console"`（仅 CMD 使用 `%USERPROFILE%\.gemini\config\plugins\project-console`；**切勿在 PowerShell 中直接把 `"%USERPROFILE%"` 传给命令，否则可能创建字面量 `%USERPROFILE%` 目录**）
   - **macOS / Linux**：`"$HOME/.gemini/config/plugins/project-console"`（**切勿在双引号内写 `~`，否则不会展开**）
3. **拉取或升级**：
   - 目标目录**不存在**时执行克隆：
     ```bash
     git clone https://github.com/yuejiano/project-console.git "<目标目录>"
     ```
   - 目标目录**已存在且为 Git 仓库**时执行快进升级：
     ```bash
     git -C "<目标目录>" pull --ff-only
     ```
4. **依赖声明**：纯 **Python 3.9+ 标准库**，**零第三方 `pip` 依赖**（切勿创建无必要的虚拟环境或安装第三方包）。
5. **安装后验证命令**（确认 CLI 可用且全量单元测试通过）：
   ```bash
   python -B "<目标目录>/skills/project-console/scripts/console_ctl.py" --help
   python -B -m unittest discover -s "<目标目录>/tests" -v
   ```
   > macOS / Linux 下如 `python` 不存在，请改用 `python3`。若你希望完全隔离测试状态，可临时设置环境变量 `PROJECT_CONSOLE_STATE_DIR` 指向临时目录后再跑单测。
6. **启用方式**：提醒用户**重启 Antigravity（或重载插件）**，随后在任意项目新开对话发送 `开控制台` 即可立即启用。

---

## 手动安装 / 升级 / 卸载

### Windows (PowerShell 5.1+)

```powershell
# 首次安装
$pluginDir = "$env:USERPROFILE\.gemini\config\plugins\project-console"
git clone https://github.com/yuejiano/project-console.git $pluginDir

# 验证 CLI 与单元测试
python -B "$pluginDir\skills\project-console\scripts\console_ctl.py" --help
python -B -m unittest discover -s "$pluginDir\tests" -v

# 日后升级
git -C $pluginDir pull --ff-only

# 卸载插件（可选：同时清理本地账本与历史状态数据）
Remove-Item -Recurse -Force $pluginDir
# Remove-Item -Recurse -Force "$env:USERPROFILE\.gemini\antigravity\project-console"
```

### macOS / Linux (Bash / Zsh)

```bash
# 首次安装
PLUGIN_DIR="$HOME/.gemini/config/plugins/project-console"
git clone https://github.com/yuejiano/project-console.git "$PLUGIN_DIR"

# 验证 CLI 与单元测试
python3 -B "$PLUGIN_DIR/skills/project-console/scripts/console_ctl.py" --help
python3 -B -m unittest discover -s "$PLUGIN_DIR/tests" -v

# 日后升级
git -C "$PLUGIN_DIR" pull --ff-only

# 卸载插件（可选：同时清理本地账本与历史状态数据）
rm -rf "$PLUGIN_DIR"
# rm -rf "$HOME/.gemini/antigravity/project-console"
```

> 彻底卸载时，如需一并清除本地校准/自迭代记录，可顺手删除 `~/.gemini/antigravity/project-console-profile.json` 与 `~/.gemini/antigravity/project-console-evolve-state.json`。

---

## 第一次怎么用（Quick Start 30 秒上手）

重启 Antigravity（或重载插件）后，在任意项目里新开一个对话，发送以下任一口令即可：

- **示例 1（先就位，再提需求）**：
  ```text
  开控制台
  ```
- **示例 2（一步到位，自动配人开工）**：
  ```text
  开控制台，帮我重构登录模块并补齐单测
  ```

兼容触发词：`开控制台`、`进控制台`、`项目控制台`、`开项目控制台`、`启动控制台`、`开总控台`、`开总控`、`/project-console`。

你不需要自己操心拆几个角色、派几个人或手动开多窗口——控制台会自动完成建台置顶、启动零轮询守护、按复杂度与文件依赖配人派单、验收代码改动，并用通俗的中文向你汇报进度与待决策事项。

---

## 统一标题规范

所有控制台窗口均采用严格统一的自动对齐命名，方便在左侧对话列表一眼定位：

- **活跃控制台**：`[项目控制台] 项目名 #N`
  - 示例：`[项目控制台] DemoApp #3`、`[项目控制台] WebApp #4`、`[项目控制台] DocsSite #6`
  - **动态活动尾标**：有员工处于 `working` / `blocked` 时，自动在标题最末尾挂载极简微标（` · 👥N`、` · 🔴M` 或 ` · 👥N 🔴M`），全员空闲瞬间自动还原纯净标题；兼容剥离历史旧 ` · ⏳N` / ` · ⚠M` 尾标；仅在状态跳变时更新（无变化 0 RPC 0 刷盘），且绝不误消控制台真实未读战报蓝点。
- **已交班旧控制台**：`[已交班] 项目名 #N`（自动取消置顶、归档并消除未读小蓝点，绝不携带动态尾标）

`init` 的项目名默认取当前左侧项目根文件夹名；`handoff-ceo` / `auto-switch` 交班时默认硬锁为统一对齐标题 `[项目控制台] 项目名 #N`，**自动忽略未加 `--allow-custom-title` 的自定义 `--title`**（防止旧会话破坏列表对齐；如确需显式覆盖，须同时传入 `--allow-custom-title`）。

---

## 核心能力一览

- **自主拆解编排**：根据目标复杂度与文件依赖自主决定派 1 人还是多路并行（只读调研、研发、审查），不反问人数；按风险分层提速（纯文档/小配置走轻流程直做直验，高危核心改动走独立分支+只读审查）；严禁控制台绕开 `hire` / `dispatch` 正式派单偷用内置子智能体或 `send_message` 私下唤醒续派员工。
- **三模式防冲突隔离 + 跨项目同仓写锁互斥**：
  - `readonly`（只读并行）：调研、架构评估、代码审查可任意并发；
  - `write-shared`（主仓独占写锁）：基于跨进程文件锁 `state_file_lock` 与原子写入，跨项目扫描 `write_locks` 拦截不同控制台对同一仓库的并发写入；
  - `worktree`（独立分支隔离）：自动创建独立 `git worktree` 分支目录，多名研发安全并行编码，收尾可用 `cleanup-worktree --delete-branch` 一并清理。
- **零轮询后台守护**：纯 Python 静默监测活跃员工的完工、阻塞、启动报错、未唤醒与高水位，平时 0 Token 消耗；多路完工默认开启 `45s` 合并冷却窗口减少连环唤醒（阻塞/启动报错/未唤醒/高水位 `0` 延迟直投）；每 15 分钟执行一次安全低频自动归档清扫（全员空闲 30 分钟退场前顺手将满 30 分钟的合规空闲员工一次性清光，含 60 秒时钟对齐容差），并主动 0-Token 评估推送切模就绪提醒；连续 5 次遇到致命 RPC 错误或全员空闲 30 分钟后自动优雅退出。
- **精准脏区隔离审计（`audit`）**：交叉比对员工本轮真实触碰文件与 Git 脏工作区，拆分“本员工改动 / 工作区已有其他未提交改动 / 未跟踪文件”，并启发式扫描只读员工真实 Shell 写命令风险；`audit --accept` 回填最新水位，若水位 `>=40%` 且通过 4 道安全门禁则自动归档。
- **高水位透明轮岗与外部活状态预警**：员工上下文水位过高或污染严重时自动换新对话接力并归档老员工；涉及浏览器会话、SSH、Docker、常驻进程等活状态时自动提示平滑衔接。
- **自动置顶交班与旧窗自动归档**：控制台满载时自动创建置顶新控制台，旧窗口取消置顶、改名为 `[已交班] 项目名 #N`、自动归档并消除未读小蓝点；守护进程自动改投新控制台。
- **智能省额切模（`model-advice` / `auto-switch`）**：基于近 6 轮滑动窗口、ROI 稳赚门控与非对称防横跳冷却（升快降慢）自动评估升降级；支持 `calibrate` 纯本地匿名校准。
- **双模型防掉档与只读自迭代体检（`evolve`）**：保留双模型 `planExecute` 配置并自动修复历史脏枚举；`evolve` 默认只读扫描增量会话与真实故障输出分层提案，严禁在繁忙控制台直接改插件源码。

---

## 环境要求、模型定制与隐私安全

### 环境要求
- **强依赖**：Google Antigravity 宿主 + **Python 3.9+**（纯标准库，零 `pip` 依赖）+ **Git**。
- **平台支持**：已在 **Windows + PowerShell 5.1** 深度实测；**macOS / Linux (POSIX)** 分支已实现并由 GitHub Actions CI（`windows-latest` + `ubuntu-latest`）自动校验。
- **语言与可选生态**：交互与文档简体中文优先；`ego-browser`、`playwright`、`chrome-devtools`、`ssh`、`docker` 等仅为可选的外部活状态探测关键词，均**非必装依赖**。

### 模型定制
- 员工默认使用 `Gemini Helium (High)` 单模型直跑（优先级：显式 `--model` / `--worker-model` > 本地 `project-console-profile.json` 中的 `default_worker_model` > 默认 `Gemini Helium (High)`；传 `--model inherit` 或 `--model-from-ceo` 可继承控制台模型）。
- **开源账号零门槛安全降级**：当动态 `GetCascadeModelConfigData` 返回非空列表但不包含默认员工模型时，会自动安全降级为 `inherit`（跟随当前控制台/宿主默认模型，不再回退死枚举），并温和提示可在 `~/.gemini/antigravity/project-console-profile.json` 中自定义 `default_worker_model`；离线或列表为空时保留静态兜底兼容。
- 若你的账号可用模型名称不同，可在 `~/.gemini/antigravity/project-console-profile.json` 中自定义：
  ```json
  {
    "default_worker_model": "你的默认员工模型名称",
    "auto_model_switch": false
  }
  ```
  其中 `auto_model_switch` 设为 `false` 可关闭控制台自动切模（默认开启）。

### 隐私与安全
- **100% 纯本地运行**：插件只与本机 Antigravity 本地服务及本地文件交互，**不向任何第三方服务器发送任何数据**。
- 全部状态账本、任务摘要、校准统计与体检游标均落盘在本地 `~/.gemini/antigravity/` 下（可通过环境变量 `PROJECT_CONSOLE_STATE_DIR` 重定向状态目录）。
- `rules/AGENTS.md` 采用精准门控，绝不干扰普通对话与 `/btw` 侧边提问。

---

## 目录结构

```text
project-console/
├── .github/workflows/ci.yml               # Windows + Ubuntu 自动单元测试 CI
├── .gitattributes                         # 跨平台换行符规范（LF）
├── .gitignore
├── CHANGELOG.md                           # 版本演进记录
├── LICENSE                                # MIT 协议
├── plugin.json                            # 插件元信息
├── README.md
├── rules/
│   └── AGENTS.md                          # 精准门控规则
├── skills/
│   └── project-console/
│       ├── SKILL.md                       # 核心工作流 SOP 与六大铁律
│       ├── references/
│       │   ├── cli-reference.md           # 低频维护/守护/校准 CLI 参考手册
│       │   └── templates.md               # 黑话转译表、工单/交班/战报模板
│       └── scripts/
│           ├── console_core.py            # 向后兼容门面（导出全部公共符号）
│           ├── console_state.py           # 账本原子读写、跨进程锁与跨项目写锁
│           ├── console_rpc.py             # 本地 LS RPC 与模型构造
│           ├── console_git.py             # 路径 URI、Worktree 与脏区隔离审计
│           ├── console_analytics.py       # Transcript 解析、健康度、校准与体检
│           ├── console_daemon.py          # 零轮询后台守护进程
│           └── console_ctl.py             # 主控 CLI（全部 21 个子命令）
└── tests/
    └── test_project_console.py            # 纯标准库单元测试套件
```

---

## 完整 CLI 命令速查（全部 21 个子命令）

脚本路径：`~/.gemini/config/plugins/project-console/skills/project-console/scripts/console_ctl.py`

> 全局参数 `[--company-id <id>] [--state-dir <目录>] [--json]` 放在子命令**之前或之后**均可；显式传入不存在的 `--company-id` 会直接报错，绝不静默回退。

| 分类 | 子命令 | 核心参数与用途 |
| :--- | :--- | :--- |
| 建台与看板 | `init` | `[--name <名>] [--workspace <绝对路径>] [--ceo-id <id>] [--project-id <id>] [--pin]` 初始化并绑定当前对话为项目控制台，默认项目名取工作区根目录名，`--pin` 自动置顶并命名为 `[项目控制台] 项目名 #N` |
| 建台与看板 | `board` | `[--include-idle] [--include-archived]` 查看全局看板（默认将已验收正常空闲员工折叠为 1 行并展示真实闲置时长与水位，加 `--include-idle` 展开） |
| 员工调度 | `hire` | `--worker-id <id> [--role <角色>] [--display-role <中文名>] [--mode readonly\|write-shared\|worktree] [--workspace <目录>] [--branch <分支>] [--task-title <标题>] (--prompt <文本> \| --prompt-file <文件>) [--model <模型\|inherit>] [--model-from-ceo] [--replace]` 招聘并创建新员工对话 |
| 员工调度 | `dispatch` | `--worker-id <id> [--task-title <标题>] (--prompt <文本> \| --prompt-file <文件>) [--model <模型\|inherit>] [--rework] [--force]` 向已有员工续派任务或打回返工（`--rework` 上限 3 轮） |
| 员工调度 | `report-done` | `[--company-id <cid>] --worker-id <wid> [--status done\|blocked] (--summary <文本> \| --summary-file <文件>)` 供员工主动回报完工或阻塞（推荐使用 UTF-8 `--summary-file`） |
| 检查与审计 | `check` | `[--worker-id <id> \| --all] [--include-idle] [--full-reply] [--max-chars <N>]` 查看员工详情（`--all` 文本模式默认折叠已验收正常空闲员工为 1 行摘要，单员工或 `--include-idle` 全展开） |
| 检查与审计 | `audit` | `--worker-id <id> [--accept] [--release-lock] [--full-diff]` 脏区隔离 Git 验收审计与只读误报降噪风险扫描（白名单放行任务摘要/临时目录，红线写入仍高危拦截；`--accept` 回填水位，`>=40%` 且过 4 道安全门禁则自动归档） |
| 检查与审计 | `clear-unread` | `[--worker-id <id> \| --all]` 批量清理已验收/已归档且空闲员工的遗留未读小蓝点 |
| 轮岗与交班 | `rotate-worker` | `--worker-id <id> [--task-title <标题>] (--handoff <文本> \| --handoff-file <文件>) [--model <模型\|inherit>] [--no-archive-old]` 员工高水位透明轮岗接力 |
| 轮岗与交班 | `handoff-ceo` | `(--summary <文本> \| --summary-file <文件>) [--title <标题>] [--allow-custom-title] [--model <模型\|recommended>] [--apply-advice] [--no-archive-old] [--dry-run]` 控制台自动置顶交班（默认硬锁 `[项目控制台] 项目名 #N` 并自动忽略未加 `--allow-custom-title` 的自定义 `--title`，旧窗改名 `[已交班] 项目名 #N` 并归档） |
| 轮岗与交班 | `cleanup-handoffs` | `[--all-companies] [--dry-run]` 跳过当前活跃控制台，批量补归档历史已交班且未归档的旧控制台并消蓝点 |
| 模型与体检 | `model-advice` | `[--all-companies] [--dismiss]` 基于近 6 轮窗口评估控制台模型升降级建议与 ROI 自动切模门控（`--dismiss` 冷却 6 轮） |
| 模型与体检 | `auto-switch` | `[--summary <文本> \| --summary-file <文件>] [--title <标题>] [--allow-custom-title] [--dry-run]` 自检 `auto_eligible`，达标自动置顶切模（默认硬锁统一标题并忽略未加 `--allow-custom-title` 的自定义 `--title`），未达标 0 副作用静默返回 |
| 模型与体检 | `calibrate` | `[--max-conversations 100]` 纯本地只读扫描历史对话生成匿名校准配置（保留用户自定义 `default_worker_model` 与 `stateful_tools`） |
| 模型与体检 | `evolve` | `[--all] [--max-conversations 30] [--mark-reviewed]` 纯只读增量自迭代体检，输出分层改进提案 |
| 守护进程 | `watch-start` | `[--interval 15] [--idle-exit-minutes 30] [--stall-minutes 5] [--debounce-seconds 45]` 启动零轮询后台守护（宿主支持时优先用 `IsDaemon=True` 直接运行 `console_daemon.py`） |
| 守护进程 | `watch-stop` | 校验命令行包含 `console_daemon.py` 后安全停止后台守护，防误杀复用 PID |
| 守护进程 | `watch-status` | 查看零轮询后台守护运行状态与心跳 |
| 收尾清理 | `cleanup-worktree` | `--worker-id <id> [--force] [--delete-branch]` 安全移除员工关联的 `git worktree`（可选同步删分支） |
| 收尾清理 | `archive-worker` | `--worker-id <id> [--force]` 安全归档不再需要的员工（默认开启 4 道安全门禁：拦截在途/未清 worktree/持写锁/新鲜未推回报；`--force` 强行越过并释放写锁；RPC 失败绝不误标账本） |
| 收尾清理 | `cleanup-workers` | `[--company-id <id> \| --all-companies] [--idle-hours 0.5] [--high-water-pct 40.0] [--max-idle-keep 15] [--dry-run]` 批量安全归档命中超期（默认 30 分钟）/高水位/超上限且通过 4 道安全门禁的 `idle` 员工 |

---

## 常见 FAQ

**1. 装好后发送 `开控制台` 没生效怎么办？**
- 确认插件目录结构正确：`<插件目录>/plugin.json` 与 `<插件目录>/rules/AGENTS.md` 必须直接位于 `project-console/` 目录下，不要多套一层目录；
- 重启 Antigravity 或在插件管理中重载插件；
- 确认是在普通新对话中发送（侧边提问 `/btw` 会被门控自动豁免）。

**2. 如何自定义员工默认模型，或关闭自动切模？**
- 临时指定：派单或续派时传 `--model "<模型名称>"`（或 `--model inherit` 继承控制台模型）；
- 全局默认：编辑 `~/.gemini/antigravity/project-console-profile.json`，设置 `default_worker_model` 与 `"auto_model_switch": false`。

**3. 历史已交班旧控制台、遗留未读小蓝点或 `worktree` 分支怎么清理？**
（先将 `<插件目录>` 替换为实际绝对路径：Windows PowerShell 用 `"$env:USERPROFILE\.gemini\config\plugins\project-console"`，macOS/Linux 用 `"$HOME/.gemini/config/plugins/project-console"` 切勿在双引号内写 `~`；macOS/Linux 如 `python` 不存在请改用 `python3`）
- 批量补归档历史旧控制台并消蓝点：`python -B "<插件目录>/skills/project-console/scripts/console_ctl.py" cleanup-handoffs --all-companies`（可先加 `--dry-run` 预览）；
- 清理已验收/已归档且空闲员工的未读小蓝点：`python -B "<插件目录>/skills/project-console/scripts/console_ctl.py" clear-unread --all`；
- 清理已合入的隔离分支工作区：`python -B "<插件目录>/skills/project-console/scripts/console_ctl.py" cleanup-worktree --worker-id <id> --delete-branch`。

**4. Windows 下执行 `report-done` 时引号报错怎么办？**
- 将摘要写入 UTF-8 临时文本文件，使用 `--summary-file <文件路径>` 提交，可彻底规避 PowerShell 5.1 的中英文引号嵌套解析问题。

---

## License

[MIT](./LICENSE) © 2026 yuejiano
