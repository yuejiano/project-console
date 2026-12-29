# 项目控制台（Project Console）低频维护 CLI 参考手册

> 主干高频命令（`init`、`board`、`hire`、`dispatch`、`check`、`audit`、`rotate-worker`、`handoff-ceo`、`auto-switch`、`report-done`）见 `SKILL.md`。本文档收录按需查阅的低频维护、守护与校准参数。

脚本路径：`<skill_dir>/scripts/console_ctl.py`（守护脚本：`<skill_dir>/scripts/console_daemon.py`）

> 全局参数 `[--company-id <id>] [--state-dir <目录>] [--json]` 放在子命令**之前或之后**均可；显式传入不存在的 `--company-id` 会直接报错，绝不静默回退到其他项目。

## 1. 模型建议与自动切模评估

- `model-advice [--all-companies] [--dismiss] [--json]`
  - 基于近 6 轮滑动窗口、ROI 稳赚门控与非对称防横跳冷却（升快降慢）评估控制台模型升降级建议，最高满配严格封顶 `Gemini Neon (High)`；
  - 默认禁用 Carbon 防烧额（`project-console-profile.json` 中 `allow_carbon` 缺省 `false`）：一旦检测到控制台误运行在 Carbon 会立刻触发成本预警并建议降回 `Gemini Neon (High)`；常规执行岗默认 `Gemini Helium (High)`，`reviewer` / `architect` 把关岗默认保底 `Gemini Neon (High)`（可配 `role_worker_models`）；
  - 默认开启 `auto_model_switch=True`，升级止损可打破冷却期；
  - `--all-companies`：汇总评估全部已登记项目；
  - `--dismiss`：记录暂不切换，冷却 6 轮内看板不再重复提示降级。

## 2. 清理与归档维护

- `clear-unread [--worker-id <id> | --all] [--json]`
  - 批量清理已验收/已归档且空闲员工的历史遗留未读小蓝点，自动跳过运行中与阻塞员工。
- `cleanup-handoffs [--all-companies] [--dry-run] [--json]`
  - 跳过当前活跃控制台，批量补归档历史已交班且未归档的旧控制台并消除未读小蓝点；
  - `--all-companies`：扫描全部已登记项目；`--dry-run`：仅预览不落盘。
- `cleanup-worktree --worker-id <id> [--force] [--delete-branch]`
  - 安全移除员工关联的 `git worktree`；加 `--force` 强制移除脏工作区，加 `--delete-branch` 同步删除关联 Git 分支。
- `archive-worker --worker-id <id> [--force]`
  - 安全归档不再需要的员工（改名 `[已归档]`、RPC 归档、标已读并保留 `archived_at` 历史记录）；
  - 默认开启 4 道防误杀门禁：① 拦截 `working`/`review`/`blocked` 在途态；② 拦截磁盘仍存在的 `worktree_path`（提示先跑 `cleanup-worktree`）；③ 拦截仍持有 `write_locks` 写锁；④ 拦截存在新鲜未推回报（防吞战报）；
  - `--force`：显式越过 4 道安全门禁并同步释放写锁；若归档 RPC 失败则拒绝写入账本 `archived` 以防状态分裂。
- `cleanup-workers [--company-id <id> | --all-companies] [--idle-hours 0.5] [--high-water-pct 40.0] [--max-idle-keep 15] [--dry-run] [--json]`
  - 批量安全清理满足全部 4 道门禁且命中任一条件的 `idle` 员工：① 水位 `>= high-water-pct`；② 闲置 `>= idle-hours`；③ 超出单项目 `max-idle-keep` 安全空闲上限（按闲置最久优先归档）；
  - `--all-companies`：一次扫描并安全归档所有已登记项目（不可与 `--company-id` 同时指定）；
  - `--dry-run`：仅预览拟归档名单与原因（`high_water(...)`、`idle_timeout(...)`、`cap_overflow`），不写盘不调 RPC；
  - 单个员工归档 RPC 失败时自动记录错误并跳过，绝不误标账本状态，其余员工继续容错处理。

## 3. 本地历史校准与只读自迭代体检

- `calibrate [--max-conversations 100]`
  - 纯本地只读扫描历史对话并生成匿名校准预设（落盘 `<app_data_dir>/project-console-profile.json`）；
  - 重新校准时会保留用户自定义的 `allow_carbon`（默认 `false`）、`default_worker_model`（当 `allow_carbon=false` 且原值为 Carbon 时自动安全收敛为 `Gemini Helium (High)`）、`role_worker_models`、`auto_model_switch` 与 `stateful_tools`。
- `evolve [--all] [--max-conversations 30] [--mark-reviewed]`
  - 纯只读扫描增量控制台/员工记录并补采账本真实故障，输出分层改进提案（顺带输出各控制台模型配比建议）；
  - `--all`：扫描全部记录；`--mark-reviewed`：审阅完成后显式推进游标；
  - 严禁在繁忙业务控制台直改插件源码，源码改动须在独立分支施工并跑通全量单测。

## 4. 零轮询后台守护

- `watch-status`
  - 查看当前项目后台守护存活态、PID 与最近心跳（提示：`board` 首行已内置守护存活态，日常无需在跑完 `board` 后重复调用 `watch-status`）。
- `watch-stop`
  - 校验进程命令行包含 `console_daemon.py` 后安全停止后台守护，防误杀复用 PID。
- `watch-start [--interval 15] [--idle-exit-minutes 30] [--stall-minutes 5] [--debounce-seconds 45]`
  - 仅在宿主不支持 `IsDaemon=True` 时作为回退使用；脚本会自动实测存活，若被宿主回收会直接报错并打印精确守护命令。
- `console_daemon.py --company-id <id> [--state-dir <目录>] [--interval 15] [--idle-exit-minutes 30] [--stall-minutes 5] [--debounce-seconds 45] [--once]`
  - 首选由宿主 `run_command(..., IsDaemon=True)` 直接拉起，避开 Windows Job Object 回收子进程；
  - `--interval`：轮询间隔秒数（默认 `15`）；
  - `--idle-exit-minutes`：全员空闲自动优雅退出分钟数（默认 `30`，退场前顺手归档满 30 分钟的合规空闲员工，含 60 秒时钟对齐容差）；
  - `--stall-minutes`：无新进展停滞预警分钟数（默认 `5`）；
  - `--debounce-seconds`：多路普通完工合并冷却窗口秒数（默认 `45`，设为 `0` 关闭；阻塞/启动报错/未唤醒/高水位 `0` 延迟直投）；
  - `--once`：仅执行一轮巡检后退出（排查/测试用）。
