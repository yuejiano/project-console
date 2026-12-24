# Changelog

本项目重要变更均记录于此文档。

## [Unreleased]

### Added
- **开源分享精装**：重写面向外部用户与 Antigravity AI 一键自动安装的 `README.md`，补全全部 20 个 CLI 子命令速查、快速上手、隐私与模型定制说明及常见 FAQ。
- **工程配套完善**：新增 `.gitattributes`（统一 LF 换行符）、`CHANGELOG.md` 与 GitHub Actions CI（`.github/workflows/ci.yml`，覆盖 `windows-latest` 与 `ubuntu-latest` Python 3.11 全量单元测试）。
- **跨平台测试校验**：核查并确保单元测试在 Windows 与 POSIX（Ubuntu）环境下均兼容通过。

### Changed
- **统一控制台标题规范**：封装 `_format_console_title` 与 `_format_handed_off_title`，所有控制台命名入口（`init --pin`、`handoff-ceo`、`auto-switch`）统一生成 `[项目控制台] 项目名 #N`，已交班旧窗统一为 `[已交班] 项目名 #N`（`cleanup-handoffs` 继续兼容已有 `[已交班]` 前缀的历史窗口）。
- **清理文档诱导与内部痕迹**：移除 `SKILL.md` / `README.md` 中诱导手动覆盖 `--title` 的提示，清理对外文档与主控脚本注释中的旧内部来源表述（代码兼容别名保留并标注 `legacy alias`）。
- **完善许可证与忽略规则**：补全 `LICENSE` 版权信息为 `Copyright (c) 2026 yuejiano`，完善 `.gitignore`（补充 `.env`、`*.log`、`*.pid`、`.vscode/`、`.idea/`、`*.swp` 等）。

## [1.0.0] - 2026-12

### Added
- **核心协作基线（`v1.0.0-baseline`）**：自主拆解编排、`readonly` / `write-shared` / `worktree` 三档防冲突隔离、零轮询后台守护、高水位透明轮岗、自动置顶交班、精准脏区隔离审计、本地历史校准与只读自迭代体检。
- **稳定性与防撞加固**：中文项目名稳定短哈希 ID、跨进程文件锁 `state_file_lock` 与跨项目同仓写锁互斥、60s 宽限期与首步启动报错透视、后台任务防误判完工、员工前台防卡顿礼让约束与 `--summary-file` 推荐回报规范。
- **架构模块化**：核心脚本拆分为 `console_state.py`、`console_rpc.py`、`console_git.py`、`console_analytics.py`、`console_daemon.py` 与 `console_ctl.py`，并保留 `console_core.py` 向后兼容门面。
- **智能省额与自动化体验**：默认员工 `Gemini Helium (High)` 单模型直跑、近 6 轮窗口 `model-advice` 与 ROI 防横跳门控 `auto-switch` 自动置顶切模、交班默认先落盘后归档旧窗、`cleanup-handoffs` 历史批量补归档及 `clear-unread` 遗留未读小蓝点清理。
