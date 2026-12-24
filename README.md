# 项目控制台 (Project Console)

把一个主对话变成你的**项目控制台**。你只需要提目标和要什么结果，**不需要自己指定角色或人数**——拆几个角色、派几个人、谁只读谁写代码、要不要开分支并行，全由项目控制台自主决定。员工在各自独立的对话里消化调研、编码、测试与试错报错；干完或卡住时，零轮询后台守护会自动合并战报唤醒控制台。

## 极简启动口令

直接发 **`开控制台`** 或 **`项目控制台`** 即可（兼容 `进控制台`、`开项目控制台`、`启动控制台`、`开总控台`、`开总控`、`/project-console`），支持一句话开局直接派活：

- 纯开局：`开控制台`
- 直接干活：`开控制台，帮我把登录超时的问题查清楚修好，补上测试`

## 核心特性

- **自主配人，不甩负担给老板**：项目控制台根据复杂度与文件依赖自行决定派 1 人还是多路并行（只读调研、研发、审查），不反问你想拆几个角色。
- **严禁绕开正式派单偷用内置子智能体**：项目控制台只做拆解、配人、派单、验收与通俗汇报，**严禁调用 `invoke_subagent` / `swarm` 绕开 `hire` / `dispatch` 正式派单流程**；如需切换模型，一律通过正式派单参数 `--model` 或员工默认模型完成。
- **员工模型与控制台大脑解耦**：
  - **员工默认 `Gemini Helium (High)` 单模型直跑**（优先级：显式 `--model` / `--worker-model` > 本地 `project-console-profile.json` 中的 `default_worker_model` > 默认 `Gemini Helium (High)`；传 `--model inherit` 或 `--model-from-ceo` 才继承控制台模型）。
  - **控制台大脑独立自选与近 6 轮双向配比闭环**：`model-advice` 基于近 6 轮滑动窗口（纯本地 0 Token：常规/复杂占比、近期并发峰值、区分只读例行运维与高危多线写运维、纠偏与单任务返工）给出可解释的升/降级参考建议，支持 `--dismiss` 冷却 6 轮防打扰（升级告警永不被屏蔽）；`handoff-ceo` 默认 100% 保留原模型，传 `--model recommended` / `--apply-advice` 可一键按最新建议自动新开置顶切模。
- **三档防冲突 + 跨项目同仓写锁互斥**：
  - `readonly`（只读并行）：调研、架构评估、代码审查等角色可同时并发。
  - `write-shared`（主仓写锁，含跨项目互斥）：基于跨进程文件锁 `state_file_lock` 与原子账本写入，**同时扫描全部项目的 `write_locks`**；若同一标准化仓库路径已被本项目或其他项目的活跃员工占用，直接拦截并提示冲突项目与员工，杜绝双写覆盖。
  - `worktree`（独立分支隔离）：自动创建独立 `git worktree` 分支目录，支持多名研发员工安全并行写代码；收尾可用 `cleanup-worktree --delete-branch` 一并清理分支。
- **吸收 `side-leader` 全套实战经验**：
  - **双模型保真与防掉档自愈**：创建继承型员工与控制台交班时完整保留双模型 `planExecute` 配置，自动将历史脏 Orchestrator 枚举自愈回基础规划模型，避免规划/执行阶段模型混取。
  - **首步崩溃透视与阻塞自愈**：派单后 60 秒宽限期内不误报未唤醒；超时空闲自动读取轨迹识别真实首步报错（`STARTUP_ERROR`）；`blocked` 员工仅在真实推进新步骤且无未解除阻塞信号时才自愈回 `working` / `review`，防止旧状态反复翻盘。
  - **中文项目名短哈希防撞 ID**：中文或非 ASCII 项目名自动结合工作区路径生成稳定唯一短哈希 ID（如 `proj-xxxxxx`），既有中文老工作区自动复用原 ID 不分裂账本，显式传错 `--company-id` 会直接报错不静默回退。
  - **精准脏区隔离审计（`audit`）**：交叉比对员工本轮真实触碰文件与 Git 脏工作区，拆分“本员工本轮改动”“工作区已有其他未提交改动”“未跟踪新建文件（Untracked）”，默认仅对本员工触碰文件算 `diff_stat` 并折叠工作区其他脏文件（`--full-diff` 可展开全仓），同时启发式扫描只读员工本轮真实 Shell 写命令风险（自动忽略 Python 内联脚本 / here-string 里的 `>=`、`->` 误报）。
  - **精细上下文健康与外部活状态预警**：支持估算当前压缩周期增速与剩余调用次数（`est_calls_to_compaction`）、压缩适宜性判定、免疫瞬态 429/503 API 重试错误与否定短语误报；自动探测 `ego-browser` / `playwright` / `chrome-devtools` / `ssh` / `docker` / `daemon-process` 等外部活状态并在轮岗/交班时提示衔接。
  - **本地历史校准（`calibrate`）**：纯本地只读扫描历史对话，将匿名统计写入 `<app_data_dir>/project-console-profile.json`（缺失时静默兜底读取 `side-leader-profile.json`），重新校准时自动保留用户自定义的 `default_worker_model` 与 `stateful_tools`。
  - **零轮询后台守护**：纯 Python 静默监测活跃员工的完工、阻塞、启动报错、未唤醒与高水位，平时 0 Token 消耗；普通完工且仍有其他在途员工时默认开启 `45s` 合并冷却窗口减少连环唤醒（阻塞/启动报错/未唤醒/高水位 `0` 延迟直投，`--debounce-seconds 0` 可关闭）；控制台忙时自动暂存，空闲后按事件指纹精准合并投递 `【项目控制台战报】`；连续 5 次遇到致命 RPC 错误或全员空闲 30 分钟后自动优雅退出。
  - **员工透明轮岗 & 控制台自动置顶交班**：员工高水位/高污染自动换新对话接力并归档老员工；控制台满载经确认后自动创建 `[项目控制台] 项目名 #N` 并置顶（`pinned=true`），旧窗口取消置顶并改名 `[已交班]`，守护进程自动改投新控制台。
  - **只读自迭代体检与独立分支安全迭代（`evolve`）**：增量扫描历史控制台与员工对话并补采账本内真实故障记录，默认只读出分层提案，显式 `--mark-reviewed` 才推进游标；**严禁在繁忙业务控制台直接修改插件源码**，源码改动须经老板拍板后在独立对话/分支施工并跑通全量单测。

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
│           ├── console_core.py            # 统一向后兼容门面（Facade，导出全部公共符号）
│           ├── console_state.py           # 账本原子读写、跨进程文件锁、跨项目同仓写锁与进程探测
│           ├── console_rpc.py             # 本地 LS RPC、模型解析（默认 Helium High）与双/单模型构造
│           ├── console_git.py             # 路径 URI、Git Worktree、脏区隔离审计与只读写命令扫描
│           ├── console_analytics.py       # Transcript 解析、健康度、看门狗/启动报错透视、校准与体检
│           ├── console_daemon.py          # 零轮询后台守护进程（0 Token，阻塞自愈与致命错误退出）
│           └── console_ctl.py             # 主控 CLI（全局参数前后置兼容、全链路命令）
└── tests/
    └── test_project_console.py            # 纯标准库单元测试套件
```

## CLI 速查

脚本目录：`~/.gemini/config/plugins/project-console/skills/project-console/scripts/`

> 全局参数 `[--company-id <id>] [--state-dir <目录>] [--json]` 放在子命令**之前或之后**均可；显式指定不存在的 `--company-id` 会直接报错。

```bash
# 初始化并绑定当前对话为项目控制台（加 --pin 自动置顶；中文项目名自动生成短哈希防撞 ID）
python -B console_ctl.py init --name "项目名称" --workspace "<项目目录>" --pin

# 启动零轮询守护进程（宿主支持时首选 IsDaemon=True 直接跑 console_daemon.py）
python -B console_daemon.py --company-id "<id>" --interval 15 --debounce-seconds 45
python -B console_ctl.py watch-start [--debounce-seconds 45]   # 回退方案（含存活实测，避免被宿主静默回收）
python -B console_ctl.py watch-status
python -B console_ctl.py watch-stop    # 校验命令行包含 console_daemon.py，防误杀复用 PID

# 本地历史校准 / 只读自迭代体检 / 控制台模型配比建议（纯本地 0 Token）
python -B console_ctl.py calibrate [--max-conversations 100]
python -B console_ctl.py evolve [--all] [--max-conversations 30] [--mark-reviewed]
python -B console_ctl.py model-advice [--all-companies] [--dismiss] [--json]

# 查看全局看板（控制台 + 守护 + 写锁 + 活状态 + 员工健康度 + 1行模型建议/里程碑提醒）
python -B console_ctl.py board [--include-archived]

# 招聘员工（默认 Gemini Helium (High) 单模型直跑，传 --model 覆盖或 inherit 继承控制台）
python -B console_ctl.py hire --worker-id r1 --role researcher --display-role "只读研究员" --mode readonly --task-title "梳理模块" --prompt "..." [--model <模型|inherit>]
python -B console_ctl.py dispatch --worker-id r1 --task-title "补充边界分析" --prompt "..." [--model <模型|inherit>] [--rework] [--force]

# 批量/单员工详情检查（默认摘要 + 末尾 1200 字，--full-reply 上限 4000 字） / 脏区隔离验收审计（默认瘦身）
python -B console_ctl.py check [--worker-id dev-1 | --all] [--full-reply] [--max-chars <N>]
python -B console_ctl.py audit --worker-id dev-1 [--accept] [--release-lock] [--full-diff]

# 员工透明轮岗 / 项目控制台自动置顶交班（默认保留原模型，显式 --model 才切换单模型）
python -B console_ctl.py rotate-worker --worker-id dev-1 --handoff "..." [--model <模型|inherit>]
python -B console_ctl.py handoff-ceo --summary "..." [--title "<当前真实项目主题>"] [--model <helium-high|neon-high|recommended>] [--apply-advice]

# 员工主动回报 / 清理分支目录（可选同步删分支） / 归档员工
python -B console_ctl.py report-done --company-id <cid> --worker-id <wid> --status done --summary "..."
python -B console_ctl.py cleanup-worktree --worker-id dev-1 [--force] [--delete-branch]
python -B console_ctl.py archive-worker --worker-id r1
```
