# 项目控制台 (Project Console)

把一个主对话变成你的**项目控制台**。你只需要提目标和要什么结果，**不需要自己指定角色或人数**——拆几个角色、派几个人、谁只读谁写代码、要不要开分支并行，全由项目控制台自主决定。员工在各自独立的对话里消化调研、编码、测试与试错报错；干完或卡住时，零轮询后台守护会自动合并战报唤醒控制台。

## 极简启动口令

直接发 **`开控制台`** 或 **`项目控制台`** 即可（兼容 `进控制台`、`开项目控制台`、`启动控制台`、`开总控台`、`开总控`、`/project-console`），支持一句话开局直接派活：

- 纯开局：`开控制台`
- 直接干活：`开控制台，帮我把登录超时的问题查清楚修好，补上测试`

## 核心特性

- **自主配人，不甩负担给老板**：项目控制台根据复杂度与文件依赖自行决定派 1 人还是多路并行（只读调研、研发、审查），不反问你想拆几个角色。
- **单项目三档防冲突**：
  - `readonly`（只读并行）：调研、架构评估、代码审查等角色可同时并发。
  - `write-shared`（主仓写锁）：同一项目同一时间只允许一名写员工修改主工作区，杜绝互相覆盖。
  - `worktree`（独立分支隔离）：自动创建独立 `git worktree` 分支目录，支持多名研发员工安全并行写代码。
- **吸收 `side-leader` 全套实战经验**：
  - **双模型保真与防掉档自愈**：创建员工与控制台交班时完整保留双模型 `planExecute` 配置，自动将历史脏 Orchestrator 枚举自愈回基础规划模型，避免规划/执行阶段模型混取。
  - **精准脏区隔离审计（`audit`）**：交叉比对员工本轮真实触碰文件与 Git 脏工作区，拆分“本员工本轮改动”“工作区已有其他未提交改动”“未跟踪新建文件（Untracked）”，杜绝把主仓原有脏文件误判为只读越权。
  - **精细上下文健康与外部活状态预警**：支持估算当前压缩周期增速与剩余调用次数（`est_calls_to_compaction`）、压缩适宜性判定、免疫瞬态 429/503 API 重试错误与否定短语误报；自动探测 `ego-browser` / `playwright` / `chrome-devtools` / `ssh` / `docker` 等外部活状态并在轮岗/交班时提示衔接。
  - **本地历史校准（`calibrate`）**：纯本地只读扫描历史对话，将匿名统计（按模型校准自动压缩阈值中位数、正常编辑频次基线、常用活状态工具）写入 `<app_data_dir>/project-console-profile.json`（缺失时静默兜底读取 `side-leader-profile.json`）。
  - **零轮询后台守护**：纯 Python 静默监测活跃员工的完工、阻塞、未唤醒与高水位，平时 0 Token 消耗；控制台忙时自动暂存，空闲后合并投递 `【项目控制台战报】`；全员空闲 30 分钟后自动退出。
  - **员工透明轮岗 & 控制台自动置顶交班**：员工高水位/高污染自动换新对话接力并归档老员工；控制台满载经确认后自动创建 `[项目控制台] 项目名 #N` 并置顶（`pinned=true`），旧窗口取消置顶并改名 `[已交班]`，守护进程自动改投新控制台。
  - **只读自迭代体检（`evolve`）**：增量扫描历史控制台与员工对话，提取用户纠偏、黑话/越权风险、阻塞瓶颈、高水位膨胀与高频任务信号，增量游标落盘至 `<app_data_dir>/project-console-evolve-state.json`（默认只读，显式 `--mark-reviewed` 才推进游标）。

## 目录结构

```text
project-console/
├── .gitignore
├── LICENSE
├── plugin.json
├── README.md
├── rules/
│   └── AGENTS.md                          # 精准门控规则（不干扰普通对话与 /btw 侧栏）
├── skills/
│   └── project-console/
│       ├── SKILL.md                       # 项目控制台核心 SOP 与六大铁律
│       ├── references/
│       │   └── templates.md               # 黑话转译表、工单/交班/战报/红线/复盘模板
│       └── scripts/
│           ├── console_core.py            # RPC、双模型自愈、健康度、校准、审计、Worktree、体检
│           ├── console_daemon.py          # 零轮询后台守护进程（0 Token）
│           └── console_ctl.py             # 主控 CLI（含 calibrate / evolve / audit 等全链路）
└── tests/
    └── test_project_console.py            # 纯标准库单元测试套件
```

## CLI 速查

脚本目录：`~/.gemini/config/plugins/project-console/skills/project-console/scripts/`

```bash
# 初始化并绑定当前对话为项目控制台（加 --pin 自动置顶）
python -B console_ctl.py init --name "项目名称" --workspace "<项目目录>" --pin

# 启动 / 查看 / 停止零轮询守护进程
python -B console_ctl.py watch-start
python -B console_ctl.py watch-status
python -B console_ctl.py watch-stop

# 本地历史校准 / 只读自迭代体检
python -B console_ctl.py calibrate [--max-conversations 100]
python -B console_ctl.py evolve [--all] [--max-conversations 30] [--mark-reviewed]

# 查看全局看板（控制台 + 守护 + 写锁 + 活状态 + 员工健康度）
python -B console_ctl.py board

# 招聘员工（readonly / write-shared / worktree）/ 续派或打回返工
python -B console_ctl.py hire --worker-id r1 --role researcher --display-role "只读研究员" --mode readonly --task-title "梳理模块" --prompt "..."
python -B console_ctl.py dispatch --worker-id r1 --task-title "补充边界分析" --prompt "..." [--rework]

# 单员工详情检查 / 脏区隔离验收审计
python -B console_ctl.py check --worker-id dev-1
python -B console_ctl.py audit --worker-id dev-1 --accept --release-lock

# 员工透明轮岗 / 项目控制台自动置顶交班
python -B console_ctl.py rotate-worker --worker-id dev-1 --handoff "..."
python -B console_ctl.py handoff-ceo --summary "..."

# 员工主动回报 / 清理分支目录 / 归档员工
python -B console_ctl.py report-done --company-id <cid> --worker-id <wid> --status done --summary "..."
python -B console_ctl.py cleanup-worktree --worker-id dev-1
python -B console_ctl.py archive-worker --worker-id r1
```
