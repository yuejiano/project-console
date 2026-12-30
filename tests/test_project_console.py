#!/usr/bin/env python3
"""project-console（项目控制台）插件全量单元测试。"""

import contextlib
import io
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from unittest import mock

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(PLUGIN_ROOT, "skills", "project-console", "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import console_core as core  # noqa: E402
import console_ctl as ctl  # noqa: E402
import console_daemon as daemon  # noqa: E402


def _write_jsonl(path: str, events: list) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")


class TestProjectConsolePlugin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = os.path.join(self.tmp.name, "state")
        self.app_data = os.path.join(self.tmp.name, "appdata")
        self.brain_root = os.path.join(self.app_data, "brain")
        self.repo_dir = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.brain_root, exist_ok=True)
        os.makedirs(self.repo_dir, exist_ok=True)

        self.env_patcher = mock.patch.dict(
            os.environ,
            {
                "PROJECT_CONSOLE_STATE_DIR": self.state_dir,
                "ANTIGRAVITY_APP_DATA_DIR": self.app_data,
                "ANTIGRAVITY_CONVERSATION_ID": "ceo-conv-1",
                "ANTIGRAVITY_PROJECT_ID": "proj-1",
            },
            clear=False,
        )
        self.env_patcher.start()
        self._stdout_redirect = contextlib.redirect_stdout(io.StringIO())
        self._stdout_redirect.__enter__()

    def tearDown(self) -> None:
        self._stdout_redirect.__exit__(None, None, None)
        self.env_patcher.stop()
        self.tmp.cleanup()

    def _init_git_repo(self) -> None:
        subprocess.run(["git", "init"], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.repo_dir, check=True, capture_output=True)
        with open(os.path.join(self.repo_dir, "hello.txt"), "w", encoding="utf-8") as fh:
            fh.write("v1\n")
        with open(os.path.join(self.repo_dir, "other.txt"), "w", encoding="utf-8") as fh:
            fh.write("other-v1\n")
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.repo_dir, check=True, capture_output=True)

    def test_plugin_manifest_valid(self) -> None:
        with open(os.path.join(PLUGIN_ROOT, "plugin.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        allowed = {
            "name",
            "displayName",
            "version",
            "description",
            "logo",
            "suggestedPrompts",
            "author",
            "homepage",
            "repository",
            "disabled",
        }
        self.assertTrue(set(data.keys()).issubset(allowed))
        self.assertEqual(data["name"], "project-console")
        self.assertIn("项目控制台", data["displayName"])
        self.assertEqual(len(data["suggestedPrompts"]), 3)

    def test_init_and_atomic_state_persistence(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_upd:
            rc = ctl.cmd_init(Namespace(
                state_dir="", company_id="demo-co", name="Demo 项目", workspace=self.repo_dir,
                ceo_id="ceo-conv-1", project_id="", pin=True, json=True,
            ))
            self.assertEqual(rc, 0)
            mock_upd.assert_called_once()
            self.assertTrue(mock_upd.call_args.kwargs.get("pinned"))
            self.assertEqual(mock_upd.call_args.kwargs.get("title"), "[项目控制台] Demo 项目 #1")

        state = core.load_state(self.state_dir)
        self.assertEqual(state["active_company_id"], "demo-co")
        self.assertTrue(os.path.isfile(state["companies"]["demo-co"]["constraints_path"]))

    def test_write_locks_and_readonly_concurrency(self) -> None:
        comp = {"write_locks": {}}
        self.assertTrue(core.acquire_write_lock(comp, self.repo_dir, "dev-1")[0])
        ok2, msg2 = core.acquire_write_lock(comp, self.repo_dir, "dev-2")
        self.assertFalse(ok2)
        self.assertIn("dev-1", msg2)
        self.assertTrue(core.acquire_write_lock(comp, self.repo_dir, "dev-1")[0])
        self.assertFalse(core.release_write_lock(comp, self.repo_dir, "dev-2")[0])
        self.assertTrue(core.release_write_lock(comp, self.repo_dir, "dev-1")[0])
        self.assertTrue(core.acquire_write_lock(comp, self.repo_dir, "dev-2")[0])

    def test_git_worktree_and_dirty_isolation_audit(self) -> None:
        self._init_git_repo()
        # 主仓先制造一个“已有脏文件” other.txt
        with open(os.path.join(self.repo_dir, "other.txt"), "w", encoding="utf-8") as fh:
            fh.write("other-dirty\n")
        # 再创建一个未跟踪文件
        with open(os.path.join(self.repo_dir, "new_note.md"), "w", encoding="utf-8") as fh:
            fh.write("note\n")

        # 员工仅触碰 hello.txt（未修改）-> audit 应将 other.txt 归类为 other_workspace_changes
        aud = core.run_git_audit(self.repo_dir, touched_files=[os.path.join(self.repo_dir, "hello.txt")])
        self.assertEqual(len(aud["worker_touched_changes"]), 0)
        self.assertEqual(len(aud["other_workspace_changes"]), 2)
        self.assertIn("new_note.md", aud["untracked_files"])

        # 只读员工不会因工作区原有脏文件被误报越权
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="p1", name="P1", workspace=self.repo_dir, ceo_id="ceo-conv-1", project_id="", pin=False, json=True))
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ro-1", "via": "StartCascade"}):
            ctl.cmd_hire(Namespace(
                state_dir="", company_id="p1", worker_id="r1", role="researcher", display_role="研究员",
                mode="readonly", workspace="", branch="", task_title="调研", prompt="只读调研", prompt_file=None,
                model_from_ceo=False, replace=False, json=True,
            ))
        _write_jsonl(
            os.path.join(self.brain_root, "ro-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 1, "type": "PLANNER_RESPONSE", "content": "调研完成", "tool_calls": []}],
        )
        with mock.patch("sys.stdout") as fake_out:
            buf = []
            fake_out.write.side_effect = buf.append
            ctl.cmd_audit(Namespace(state_dir="", company_id="p1", worker_id="r1", accept=False, release_lock=False, json=True))
        ro_res = json.loads("".join(buf))
        self.assertFalse(ro_res["readonly_violation"])
        self.assertEqual(len(ro_res["git_audit"]["other_workspace_changes"]), 2)

        # worktree 并行隔离
        wt_dir = os.path.join(self.tmp.name, "wt-dev-1")
        res_add = core.create_git_worktree(self.repo_dir, wt_dir, "pc/test/dev-1")
        self.assertTrue(res_add["ok"], res_add)
        with open(os.path.join(wt_dir, "hello.txt"), "w", encoding="utf-8") as fh:
            fh.write("v2\n")
        wt_aud = core.run_git_audit(wt_dir)
        self.assertTrue(wt_aud["dirty"])
        self.assertEqual(wt_aud["branch"], "pc/test/dev-1")
        self.assertTrue(core.remove_git_worktree(self.repo_dir, wt_dir, force=True)["ok"])

    def test_stateful_tools_velocity_and_transient_error_immunity(self) -> None:
        events = [
            {"step_index": 0, "type": "USER_INPUT", "content": "start"},
            {"step_index": 1, "type": "ERROR_MESSAGE", "content": "API Error (attempt 1): HTTP 503 No capacity available"},
            {"step_index": 2, "type": "ERROR_MESSAGE", "content": "HTTP 429 rate limit exceeded"},
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "input_tokens": 100000,
                "cache_read_tokens": 0,
                "model": "neon",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ego-browser open https://example.com", "IsDaemon": True}}],
            },
            {"step_index": 4, "type": "PLANNER_RESPONSE", "input_tokens": 150000, "cache_read_tokens": 0, "model": "neon"},
        ]
        h = core.analyze_context_health(events, "", app_data_dir=self.app_data, threshold=500000)
        self.assertEqual(h["health_level"], "HEALTHY")
        self.assertEqual(h["compaction_suitability"], "SUITABLE")
        self.assertEqual(h["error_message_count_recent"], 0)
        self.assertEqual(h["transient_api_error_count_recent"], 2)
        self.assertEqual(h["avg_tokens_per_call_recent"], 50000)
        self.assertEqual(h["est_calls_to_compaction"], 7)
        self.assertIn("ego-browser", h["recent_stateful_tools"])
        self.assertIn("daemon-process", h["recent_stateful_tools"])

    def test_watchdog_diagnosis_and_false_positive_filter(self) -> None:
        now_ts = datetime(2026, 12, 23, 15, 0, 0, tzinfo=timezone.utc).timestamp()
        clean_events = [
            {"step_index": 5, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:59:30Z", "content": "未触发任何验证码或风控，未检测到阻塞，正常推进中。"}
        ]
        wd_ok = core.analyze_watchdog(clean_events, "RUN_STATE_RUNNING", baseline_step=1, now_ts=now_ts)
        self.assertEqual(wd_ok["diagnosis"], "ACTIVE_RUNNING")
        self.assertEqual(wd_ok["blocking_signals"], [])

        ask_events = [
            {
                "step_index": 6,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-23T14:59:30Z",
                "tool_calls": [{"name": "ask_question", "args": {"questions": []}}],
            }
        ]
        wd_blk = core.analyze_watchdog(ask_events, "RUN_STATE_RUNNING", baseline_step=1, now_ts=now_ts)
        self.assertEqual(wd_blk["diagnosis"], "STALLED_OR_BLOCKED")
        self.assertIn("ask_question", wd_blk["blocking_signals"])

        wd_unawake = core.analyze_watchdog(
            [{"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-23T14:58:00Z"}],
            "RUN_STATE_IDLE",
            baseline_step=2,
            now_ts=now_ts,
            dispatched_at="2026-12-23T14:58:00Z",
        )
        self.assertEqual(wd_unawake["diagnosis"], "IDLE_NOT_AWAKENED")

    def test_calibrate_and_evolve_readonly_and_mark_reviewed(self) -> None:
        # 造一条含 CHECKPOINT 与纠偏/黑话的控制台历史日志
        _write_jsonl(
            os.path.join(self.brain_root, "console-hist-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "【项目控制台交班】继续推进"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 420000, "model": "neon-m", "content": "当前处于 RUN_STATE_IDLE。"},
                {"step_index": 2, "type": "CHECKPOINT", "output_tokens": 40000},
                {"step_index": 3, "type": "USER_INPUT", "content": "不对，漏了一个边界条件"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "input_tokens": 380000, "model": "neon-m", "content": "好的。"},
            ],
        )
        cal = core.calibrate_from_local_history(self.brain_root, self.app_data, max_conversations=20)
        self.assertTrue(cal["ok"])
        self.assertTrue(os.path.isfile(cal["profile_path"]))
        self.assertEqual(cal["profile"]["default_compaction_threshold"], 420000)
        self.assertEqual(cal["profile"]["model_compaction_thresholds"]["neon-m"]["threshold"], 420000)

        # evolve 默认只读
        evo1 = core.analyze_console_evolve(self.brain_root, self.app_data, self.state_dir, mark_reviewed=False)
        self.assertTrue(evo1["read_only"])
        self.assertEqual(evo1["scanned_count"], 1)
        self.assertGreaterEqual(evo1["signal_counts"]["user_corrections"], 1)
        self.assertGreaterEqual(evo1["signal_counts"]["jargon_or_boundary"], 1)
        self.assertFalse(os.path.isfile(evo1["evolve_state_path"]))

        # 显式 mark_reviewed 推进游标后再次扫描应跳过
        evo2 = core.analyze_console_evolve(self.brain_root, self.app_data, self.state_dir, mark_reviewed=True)
        self.assertTrue(evo2["marked_reviewed"])
        evo3 = core.analyze_console_evolve(self.brain_root, self.app_data, self.state_dir, mark_reviewed=False)
        self.assertEqual(evo3["scanned_count"], 0)
        self.assertEqual(evo3["skipped_reviewed_count"], 1)

    def test_hire_dispatch_guard_rotate_and_ceo_handoff(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="c1", name="TestCo", workspace=self.repo_dir, ceo_id="ceo-conv-1", project_id="", pin=False, json=True))

        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-conv-1", "via": "StartCascade"}):
            rc = ctl.cmd_hire(Namespace(
                state_dir="", company_id="c1", worker_id="dev-1", role="dev", display_role="主程",
                mode="write-shared", workspace="", branch="", task_title="实现功能",
                prompt="写一个 hello 函数", prompt_file=None, model_from_ceo=True, replace=False, json=True,
            ))
            self.assertEqual(rc, 0)

        rc_blk = ctl.cmd_hire(Namespace(
            state_dir="", company_id="c1", worker_id="dev-2", role="dev", display_role="副程",
            mode="write-shared", workspace="", branch="", task_title="并行改主仓",
            prompt="改同一个文件", prompt_file=None, model_from_ceo=False, replace=False, json=True,
        ))
        self.assertEqual(rc_blk, 1)

        _write_jsonl(
            os.path.join(self.brain_root, "w-conv-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "init"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 410000, "cache_read_tokens": 0, "model": "neon"},
            ],
        )
        rc_rot_hint = ctl.cmd_dispatch(Namespace(
            state_dir="", company_id="c1", worker_id="dev-1", task_title="新需求",
            prompt="继续写", prompt_file=None, rework=False, force=False, json=True,
        ))
        self.assertEqual(rc_rot_hint, 2)

        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-conv-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_arch:
            rc_rot = ctl.cmd_rotate_worker(Namespace(
                state_dir="", company_id="c1", worker_id="dev-1", task_title="接力实现",
                handoff="已完成框架搭建，继续实现核心函数。", handoff_file=None, archive_old=True, json=True,
            ))
            self.assertEqual(rc_rot, 0)
            self.assertTrue(mock_arch.call_args_list[0].kwargs.get("archived"))
            self.assertEqual(mock_arch.call_args_list[-1].args, ("ceo-conv-1",))
            self.assertEqual(mock_arch.call_args_list[-1].kwargs.get("title"), "[项目控制台] TestCo #1 · 👥1")

        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-conv-2", "via": "StartCascade"}) as mock_create_ceo, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_upd_old:
            rc_ceo = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="c1", summary="当前 dev-1 正在接力实现功能。", summary_file=None,
                title="", dry_run=False, json=True,
            ))
            self.assertEqual(rc_ceo, 0)
            self.assertEqual(mock_create_ceo.call_args.kwargs.get("title"), "[项目控制台] TestCo #2")
            self.assertTrue(mock_create_ceo.call_args.kwargs.get("pinned"))
            self.assertEqual(mock_upd_old.call_count, 2)
            first_upd_kw = mock_upd_old.call_args_list[0].kwargs
            second_upd_kw = mock_upd_old.call_args_list[1].kwargs
            self.assertFalse(first_upd_kw.get("pinned"))
            self.assertIn("[已交班]", first_upd_kw.get("title", ""))
            self.assertNotIn("archived", first_upd_kw)
            self.assertTrue(second_upd_kw.get("archived"))

    def test_daemon_defer_merge_deliver_and_dedup(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "c1"
        state["companies"]["c1"] = {
            "company_id": "c1",
            "name": "DaemonCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-1",
            "ceo_generation": 1,
            "workers": {
                "r1": {
                    "worker_id": "r1",
                    "display_role": "研究员",
                    "conversation_id": "w-r1",
                    "status": "working",
                    "baseline_step": 0,
                    "dispatched_at": "2026-12-23T14:00:00Z",
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        _write_jsonl(
            os.path.join(self.brain_root, "w-r1", ".system_generated", "logs", "transcript_full.jsonl"),
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-23T14:00:00Z", "content": "go"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:02:00Z", "content": "调研完成。"},
            ],
        )

        def fake_state_busy(cid: str):
            return {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid == "w-r1" else "RUN_STATE_RUNNING"}}}

        with mock.patch.object(core, "fetch_conversation_state", side_effect=fake_state_busy), \
             mock.patch.object(core, "send_message_to_conversation") as mock_send:
            res1 = daemon.run_poll_cycle(self.state_dir, "c1", brain_root=self.brain_root, app_data_dir=self.app_data)
            self.assertEqual(res1["new_events"], 1)
            self.assertTrue(res1["delivery_deferred"])
            mock_send.assert_not_called()

        st = core.load_state(self.state_dir)
        st["companies"]["c1"]["ceo_conversation_id"] = "ceo-2"
        core.save_state(self.state_dir, st)

        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as mock_send2:
            res2 = daemon.run_poll_cycle(self.state_dir, "c1", brain_root=self.brain_root, app_data_dir=self.app_data)
            self.assertTrue(res2["delivered"])
            self.assertEqual(mock_send2.call_args.args[0], "ceo-2")
            self.assertIn("项目控制台战报", mock_send2.call_args.args[1])

            res3 = daemon.run_poll_cycle(self.state_dir, "c1", brain_root=self.brain_root, app_data_dir=self.app_data)
            self.assertEqual(res3["new_events"], 0)
            self.assertEqual(mock_send2.call_count, 1)

    def test_watch_start_detects_early_exit(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="ws-co", name="WatchCo", workspace=self.repo_dir, ceo_id="ceo-conv-1", project_id="", pin=False, json=True))

        fake_proc = mock.Mock()
        fake_proc.pid = 99999
        fake_proc.poll.return_value = 1

        buf = []
        with mock.patch.object(ctl.subprocess, "Popen", return_value=fake_proc), \
             mock.patch.object(ctl.time, "sleep"), \
             mock.patch.object(core, "is_pid_alive", return_value=False), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_watch_start(Namespace(
                state_dir="", company_id="ws-co", interval=15, idle_exit_minutes=30, stall_minutes=5, json=True,
            ))

        self.assertEqual(rc, 1)
        payload = json.loads("".join(buf))
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["killed_by_host"])
        self.assertIn("console_daemon.py", payload["daemon_command"])

    def test_check_all_workers(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="chk-co", name="CheckCo", workspace=self.repo_dir, ceo_id="ceo-conv-1", project_id="", pin=False, json=True))

        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", side_effect=[
                 {"ok": True, "new_conversation_id": "w-chk-1", "via": "StartCascade"},
                 {"ok": True, "new_conversation_id": "w-chk-2", "via": "StartCascade"},
             ]):
            ctl.cmd_hire(Namespace(
                state_dir="", company_id="chk-co", worker_id="w1", role="researcher", display_role="调研1",
                mode="readonly", workspace="", branch="", task_title="任务1", prompt="p1", prompt_file=None,
                model_from_ceo=False, replace=False, json=True,
            ))
            ctl.cmd_hire(Namespace(
                state_dir="", company_id="chk-co", worker_id="w2", role="researcher", display_role="调研2",
                mode="readonly", workspace="", branch="", task_title="任务2", prompt="p2", prompt_file=None,
                model_from_ceo=False, replace=False, json=True,
            ))

        _write_jsonl(
            os.path.join(self.brain_root, "w-chk-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 2, "type": "PLANNER_RESPONSE", "content": "w1完成"}],
        )
        _write_jsonl(
            os.path.join(self.brain_root, "w-chk-2", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 3, "type": "PLANNER_RESPONSE", "content": "w2完成"}],
        )

        buf = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_check(Namespace(state_dir="", company_id="chk-co", worker_id="", all=True, full_reply=False, json=True))

        self.assertEqual(rc, 0)
        payload = json.loads("".join(buf))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 2)
        ids = {w["worker_id"] for w in payload["workers"]}
        self.assertEqual(ids, {"w1", "w2"})

    def test_extract_config_skips_empty_user_input_and_plan_model_fallback(self) -> None:
        valid_spec = {"builtinAgent": {"defaultAgent": {"planExecute": True}}}
        valid_cfg = {
            "plannerConfig": {
                "planModel": "MODEL_PLACEHOLDER_M1",
                "planExecuteConfig": {"executionModel": "MODEL_EXEC_1"},
            }
        }
        fake_steps = {
            "steps": [
                {"type": "CORTEX_STEP_TYPE_USER_INPUT", "userInput": {"userAgentSpec": valid_spec, "userConfig": valid_cfg}},
                {"type": "CORTEX_STEP_TYPE_USER_INPUT", "userInput": {"userAgentSpec": {}, "userConfig": {}}},
                {"type": "CORTEX_STEP_TYPE_USER_INPUT", "userInput": {}},
            ]
        }
        with mock.patch.object(core, "call_language_server_service", side_effect=lambda method, body, timeout=8: (
            fake_steps if method == "GetCascadeTrajectorySteps" else {"metadata": {"projectId": "p-x"}}
        )):
            cfg = core.extract_source_execution_config("ceo-1", events=[])
        self.assertTrue(cfg["plan_execute"])
        self.assertEqual(cfg["plan_model"], "MODEL_PLACEHOLDER_M1")
        self.assertEqual(cfg["user_agent_spec"], valid_spec)

        # planExecute 开启但 planModel 缺失时，自动回退 fallback_model_name 或 pro
        with mock.patch.object(core, "normalize_plan_execute_model_enum", side_effect=lambda m, fallback_plan_model="": m):
            spec1, cc1 = core.build_cascade_message_config({
                "plan_execute": True,
                "user_agent_spec": valid_spec,
                "user_config": {"plannerConfig": {}},
                "fallback_model_name": "gemini-4-neon",
            })
            self.assertEqual(spec1, valid_spec)
            self.assertEqual(cc1["plannerConfig"]["planModel"], "gemini-4-neon")

            spec2, cc2 = core.build_cascade_message_config({
                "plan_execute": True,
                "user_agent_spec": valid_spec,
                "user_config": None,
                "fallback_model_name": "",
            })
            self.assertEqual(spec2, valid_spec)
            self.assertEqual(cc2["plannerConfig"]["planModel"], "pro")

    def test_daemon_digest_and_dispatch_forward_model_config(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "m1"
        state["companies"]["m1"] = {
            "company_id": "m1",
            "name": "ModelCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-m1",
            "ceo_generation": 1,
            "workers": {
                "dev": {
                    "worker_id": "dev",
                    "display_role": "研发",
                    "mode": "readonly",
                    "conversation_id": "w-m1",
                    "status": "working",
                    "baseline_step": 0,
                    "dispatched_at": "2026-12-23T14:00:00Z",
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)
        _write_jsonl(
            os.path.join(self.brain_root, "w-m1", ".system_generated", "logs", "transcript_full.jsonl"),
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-23T14:00:00Z", "content": "start"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:01:00Z", "content": "done"},
            ],
        )

        expected_spec = {"builtinAgent": {"defaultAgent": {"planExecute": True}}}
        expected_cc = {"plannerConfig": {"planModel": "pro"}, "conversationHistoryConfig": {}}

        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": True, "user_agent_spec": expected_spec, "user_config": {"plannerConfig": {"planModel": "pro"}}}), \
             mock.patch.object(core, "normalize_plan_execute_model_enum", side_effect=lambda m, fallback_plan_model="": m), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as mock_send:
            res = daemon.run_poll_cycle(self.state_dir, "m1", brain_root=self.brain_root, app_data_dir=self.app_data)
        self.assertTrue(res["delivered"])
        self.assertEqual(mock_send.call_args.kwargs.get("custom_agent_spec"), expected_spec)
        self.assertEqual(mock_send.call_args.kwargs.get("cascade_config"), expected_cc)

        # 提取配置异常时降级纯文本发送且写入告警日志
        st2 = core.load_state(self.state_dir)
        st2["companies"]["m1"]["pending_events"] = [{
            "type": "WORKER_DONE", "worker_id": "dev", "display_role": "研发",
            "conversation_id": "w-m1", "step": 9, "summary": "ok", "created_at": "2026-12-23T14:05:00Z",
        }]
        core.save_state(self.state_dir, st2)
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "extract_source_execution_config", side_effect=RuntimeError("boom")), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as mock_send_fb:
            res_fb = daemon.run_poll_cycle(self.state_dir, "m1", brain_root=self.brain_root, app_data_dir=self.app_data)
        self.assertTrue(res_fb["delivered"])
        self.assertIsNone(mock_send_fb.call_args.kwargs.get("custom_agent_spec"))
        log_path = core.get_daemon_log_path(self.state_dir, "m1")
        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertIn("提取控制台模型配置异常", fh.read())

        # dispatch 续派同样透传模型配置
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": True, "user_agent_spec": expected_spec, "user_config": {"plannerConfig": {"planModel": "pro"}}}), \
             mock.patch.object(core, "normalize_plan_execute_model_enum", side_effect=lambda m, fallback_plan_model="": m), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as mock_disp_send:
            rc = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="m1", worker_id="dev", task_title="续派",
                prompt="继续", prompt_file=None, rework=False, force=False, json=True,
            ))
        self.assertEqual(rc, 0)
        self.assertEqual(mock_disp_send.call_args.kwargs.get("custom_agent_spec"), expected_spec)
        self.assertEqual(mock_disp_send.call_args.kwargs.get("cascade_config"), expected_cc)

    def test_dispatch_rework_limit_enforced(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "rw"
        state["companies"]["rw"] = {
            "company_id": "rw",
            "name": "ReworkCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-rw",
            "workers": {
                "dev": {
                    "worker_id": "dev",
                    "display_role": "研发",
                    "mode": "readonly",
                    "conversation_id": "w-rw",
                    "status": "review",
                    "rework_round": 3,
                    "baseline_step": 0,
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        buf = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc_blk = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="rw", worker_id="dev", task_title="第4次返工",
                prompt="再改一次", prompt_file=None, rework=True, force=False, json=True,
            ))
        self.assertEqual(rc_blk, 2)
        payload = json.loads("".join(buf))
        self.assertTrue(payload["rework_limit_reached"])
        self.assertEqual(payload["rework_round"], 3)

        with mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}):
            rc_force = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="rw", worker_id="dev", task_title="强制返工",
                prompt="老板特批", prompt_file=None, rework=True, force=True, json=True,
            ))
        self.assertEqual(rc_force, 0)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["rw"]["workers"]["dev"]["rework_round"], 4)

    def test_path_to_file_uri_percent_encoding(self) -> None:
        if os.name == "nt":
            uri = core.path_to_file_uri(r"D:\Projects\中文项目\my project")
            self.assertEqual(
                uri,
                "file:///d%3A/Projects/%E4%B8%AD%E6%96%87%E9%A1%B9%E7%9B%AE/my%20project",
            )
        else:
            uri = core.path_to_file_uri("/tmp/中文项目/my project")
            self.assertEqual(uri, "file:///tmp/%E4%B8%AD%E6%96%87%E9%A1%B9%E7%9B%AE/my%20project")

    def test_watchdog_60s_grace_and_startup_error_diagnosis(self) -> None:
        now_dt = datetime(2026, 12, 23, 15, 0, 0, tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
        # 45s < 60s 宽限期 -> 仍判定 ACTIVE_RUNNING
        wd_grace = core.analyze_watchdog(
            events=[],
            run_state="RUN_STATE_IDLE",
            baseline_step=-1,
            now_ts=now_ts,
            dispatched_at=(now_dt - timedelta(seconds=45)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            conv_id="c-grace",
        )
        self.assertEqual(wd_grace["diagnosis"], "ACTIVE_RUNNING")

        # 超过 60s 且轨迹存在 CORTEX_STEP_TYPE_ERROR_MESSAGE -> STARTUP_ERROR
        err_resp = {
            "steps": [
                {
                    "type": "CORTEX_STEP_TYPE_ERROR_MESSAGE",
                    "stepIndex": 0,
                    "errorMessage": {"error": {"shortError": "model quota exhausted"}},
                }
            ]
        }
        with mock.patch.object(core, "call_language_server_service", return_value=err_resp):
            wd_err = core.analyze_watchdog(
                events=[],
                run_state="RUN_STATE_IDLE",
                baseline_step=-1,
                now_ts=now_ts,
                dispatched_at=(now_dt - timedelta(seconds=65)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                conv_id="c-err",
            )
        self.assertEqual(wd_err["diagnosis"], "STARTUP_ERROR")
        self.assertIn("model quota exhausted", wd_err["startup_error"])

        digest = daemon.format_digest_message("TestCo", "c1", [{
            "type": "WORKER_STARTUP_ERROR",
            "worker_id": "w1",
            "display_role": "研发",
            "summary": "首步报错：model quota exhausted",
        }])
        self.assertIn("[启动报错]", digest)
        self.assertIn("model quota exhausted", digest)
        self.assertNotIn("轻推", digest)

        # check 文本输出也清晰展示启动报错原因
        state = core.empty_state()
        state["active_company_id"] = "se"
        state["companies"]["se"] = {
            "company_id": "se",
            "name": "ErrCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-se",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "研发",
                    "mode": "readonly",
                    "conversation_id": "c-err",
                    "status": "blocked",
                    "baseline_step": -1,
                    "dispatched_at": (now_dt - timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)
        buf = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "call_language_server_service", return_value=err_resp), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_check(Namespace(state_dir="", company_id="se", worker_id="w1", all=False, full_reply=False, json=False))
        self.assertEqual(rc, 0)
        text_out = "".join(buf)
        self.assertIn("STARTUP_ERROR", text_out)
        self.assertIn("model quota exhausted", text_out)

    def test_daemon_rechecks_and_heals_blocked_worker(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "heal"
        state["companies"]["heal"] = {
            "company_id": "heal",
            "name": "HealCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-heal",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "研发",
                    "conversation_id": "w-heal-1",
                    "status": "blocked",
                    "baseline_step": 0,
                    "last_notified_state": "WORKER_NOT_AWAKENED",
                    "last_notified_step": 0,
                    "dispatched_at": "2026-12-23T14:00:00Z",
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        # 1) 员工从 blocked 恢复运行 -> 自愈为 working
        _write_jsonl(
            os.path.join(self.brain_root, "w-heal-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:01:00Z", "content": "开始干活"}],
        )
        now_ts = datetime(2026, 12, 23, 14, 1, 10, tzinfo=timezone.utc).timestamp()
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}):
            r1 = daemon.run_poll_cycle(self.state_dir, "heal", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts)
        self.assertEqual(r1["working_count"], 1)
        w1 = core.load_state(self.state_dir)["companies"]["heal"]["workers"]["w1"]
        self.assertEqual(w1["status"], "working")

        # 2) 再模拟直接从 blocked 跳到完工（必须真实推进新步骤 step=2 > blocked_at_step=1）-> 自愈为 review 并入队 WORKER_DONE
        st = core.load_state(self.state_dir)
        st["companies"]["heal"]["workers"]["w1"]["status"] = "blocked"
        st["companies"]["heal"]["workers"]["w1"]["blocked_at_step"] = 1
        core.save_state(self.state_dir, st)
        _write_jsonl(
            os.path.join(self.brain_root, "w-heal-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:01:00Z", "content": "开始干活"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:01:30Z", "content": "已推进完工"},
            ],
        )
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: (
            {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid == "w-heal-1" else "RUN_STATE_RUNNING"}}}
        )):
            r2 = daemon.run_poll_cycle(self.state_dir, "heal", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts + 30)
        self.assertEqual(r2["new_events"], 1)
        st2 = core.load_state(self.state_dir)
        self.assertEqual(st2["companies"]["heal"]["workers"]["w1"]["status"], "review")
        self.assertEqual(st2["companies"]["heal"]["pending_events"][0]["type"], "WORKER_DONE")

    def test_blocked_worker_not_flipped_to_done_until_new_step(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "blk"
        state["companies"]["blk"] = {
            "company_id": "blk",
            "name": "BlockCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-blk",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "研发",
                    "mode": "readonly",
                    "conversation_id": "w-blk-1",
                    "status": "working",
                    "baseline_step": 0,
                    "dispatched_at": "2026-12-23T14:00:00Z",
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)
        t_path = os.path.join(self.brain_root, "w-blk-1", ".system_generated", "logs", "transcript_full.jsonl")
        _write_jsonl(
            t_path,
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-23T14:00:00Z", "content": "go"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:01:00Z", "content": "需要人工扫码登录"},
            ],
        )

        # 员工在 step=3 主动回报 blocked（模拟员工本人会话 ID）
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "w-blk-1"}):
            rc = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="blk", worker_id="w1", status="blocked",
                summary="等待人工扫码", summary_file=None, json=True,
            ))
        self.assertEqual(rc, 0)
        w_after_rep = core.load_state(self.state_dir)["companies"]["blk"]["workers"]["w1"]
        self.assertEqual(w_after_rep["blocked_at_step"], 3)
        self.assertEqual(w_after_rep["last_seen_step"], 3)

        now_ts = datetime(2026, 12, 23, 14, 1, 30, tzinfo=timezone.utc).timestamp()
        # 第 1 轮：消费 report-done blocked，置 blocked 并入队 WORKER_BLOCKED
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}):
            r1 = daemon.run_poll_cycle(self.state_dir, "blk", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts)
        self.assertEqual(r1["new_events"], 1)
        st1 = core.load_state(self.state_dir)
        self.assertEqual(st1["companies"]["blk"]["workers"]["w1"]["status"], "blocked")
        self.assertEqual(st1["companies"]["blk"]["workers"]["w1"]["blocked_at_step"], 3)
        self.assertEqual(st1["companies"]["blk"]["pending_events"][0]["type"], "WORKER_BLOCKED")

        # 第 2 轮：IDLE 且 max_step(3) > baseline_step(0)，但未超过 blocked_at_step(3) -> 严禁翻盘为 review / 刷假 WORKER_DONE
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: (
            {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid == "w-blk-1" else "RUN_STATE_RUNNING"}}}
        )):
            r2 = daemon.run_poll_cycle(self.state_dir, "blk", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts + 15)
        self.assertEqual(r2["new_events"], 0)
        st2 = core.load_state(self.state_dir)
        self.assertEqual(st2["companies"]["blk"]["workers"]["w1"]["status"], "blocked")
        self.assertEqual(len(st2["companies"]["blk"]["pending_events"]), 1)

        # 第 3 轮：RUNNING 且无 blocking_signals，但仍停在 step=3 -> 严禁误洗回 working
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}):
            r3 = daemon.run_poll_cycle(self.state_dir, "blk", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts + 30)
        self.assertEqual(r3["working_count"], 0)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["blk"]["workers"]["w1"]["status"], "blocked")

        # 第 4 轮：人工处理完毕，员工真实推进至 step=4（> blocked_at_step=3）-> RUNNING 自愈回 working
        _write_jsonl(
            t_path,
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-23T14:00:00Z", "content": "go"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:01:00Z", "content": "需要人工扫码登录"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:02:10Z", "content": "扫码完成，继续执行"},
            ],
        )
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}):
            r4 = daemon.run_poll_cycle(self.state_dir, "blk", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts + 80)
        self.assertEqual(r4["working_count"], 1)
        w4 = core.load_state(self.state_dir)["companies"]["blk"]["workers"]["w1"]
        self.assertEqual(w4["status"], "working")
        self.assertIsNone(w4.get("blocked_at_step"))

        # 第 5 轮：再次进入 blocked（step=4）后，跳过 running 直接推进到 step=5 并 IDLE -> 正确自愈为 review 并入队 WORKER_DONE
        st4 = core.load_state(self.state_dir)
        st4["companies"]["blk"]["workers"]["w1"]["status"] = "blocked"
        st4["companies"]["blk"]["workers"]["w1"]["blocked_at_step"] = 4
        core.save_state(self.state_dir, st4)
        _write_jsonl(
            t_path,
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-23T14:00:00Z", "content": "go"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:01:00Z", "content": "需要人工扫码登录"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:02:10Z", "content": "继续执行"},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:02:40Z", "content": "已全部完成"},
            ],
        )
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: (
            {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid == "w-blk-1" else "RUN_STATE_RUNNING"}}}
        )):
            r5 = daemon.run_poll_cycle(self.state_dir, "blk", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts + 110)
        self.assertEqual(r5["new_events"], 1)
        st5 = core.load_state(self.state_dir)
        self.assertEqual(st5["companies"]["blk"]["workers"]["w1"]["status"], "review")
        self.assertEqual(st5["companies"]["blk"]["pending_events"][-1]["type"], "WORKER_DONE")

    def test_chinese_project_names_unique_ids_and_conflict_guard(self) -> None:
        ws1 = os.path.join(self.tmp.name, "ws_alpha")
        ws2 = os.path.join(self.tmp.name, "ws_beta")
        os.makedirs(ws1, exist_ok=True)
        os.makedirs(ws2, exist_ok=True)

        id1 = core.slugify_id("中文示例项目", fallback="project", hash_source=ws1)
        id2 = core.slugify_id("中文示例项目", fallback="project", hash_source=ws2)
        self.assertTrue(id1.startswith("proj-"))
        self.assertTrue(id2.startswith("proj-"))
        self.assertNotEqual(id1, id2)

        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            rc1 = ctl.cmd_init(Namespace(state_dir="", company_id="", name="中文项目", workspace=ws1, ceo_id="ceo-1", project_id="", pin=False, json=True))
            rc2 = ctl.cmd_init(Namespace(state_dir="", company_id="", name="中文项目", workspace=ws2, ceo_id="ceo-2", project_id="", pin=False, json=True))
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        comps = core.load_state(self.state_dir)["companies"]
        self.assertEqual(len(comps), 2)

        # 显式传入冲突的 company_id 必须拒绝覆盖
        existing_id = next(iter(comps.keys()))
        buf = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc_conflict = ctl.cmd_init(Namespace(state_dir="", company_id=existing_id, name="冒名项目", workspace=os.path.join(self.tmp.name, "ws_gamma"), ceo_id="ceo-3", project_id="", pin=False, json=True))
        self.assertEqual(rc_conflict, 1)
        self.assertIn("已被其他工作区占用", json.loads("".join(buf))["error"])

    def test_existing_legacy_chinese_project_init_reuses_id_without_splitting(self) -> None:
        ws_old = os.path.join(self.tmp.name, "legacy_cn_ws")
        ws_new = os.path.join(self.tmp.name, "brand_new_cn_ws")
        os.makedirs(ws_old, exist_ok=True)
        os.makedirs(ws_new, exist_ok=True)

        # 模拟历史账本中已存在 company_id="project" 的中文老项目（含在途员工）
        st = core.empty_state()
        st["active_company_id"] = "project"
        st["companies"]["project"] = {
            "company_id": "project",
            "name": "中文示例项目",
            "workspace_dir": ws_old,
            "ceo_conversation_id": "ceo-old",
            "ceo_generation": 2,
            "constraints_path": os.path.join(core.get_company_dir(self.state_dir, "project"), "constraints.md"),
            "write_locks": {},
            "workers": {"w-old": {"worker_id": "w-old", "status": "working"}},
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        # 同一老工作区不传 --company-id 重跑 init -> 必须平滑复用 "project"，不得分裂出 proj-xxxxxx
        buf_old = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_old.append
            rc_old = ctl.cmd_init(Namespace(state_dir="", company_id="", name="中文示例项目", workspace=ws_old, ceo_id="ceo-old-2", project_id="", pin=False, json=True))
        self.assertEqual(rc_old, 0)
        res_old = json.loads("".join(buf_old))
        self.assertEqual(res_old["company_id"], "project")
        st_after_old = core.load_state(self.state_dir)
        self.assertEqual(list(st_after_old["companies"].keys()), ["project"])
        self.assertIn("w-old", st_after_old["companies"]["project"]["workers"])
        self.assertEqual(st_after_old["companies"]["project"]["ceo_generation"], 2)

        # 另一个全新中文工作区 init -> 正常生成新短哈希 ID
        buf_new = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_new.append
            rc_new = ctl.cmd_init(Namespace(state_dir="", company_id="", name="中文示例项目", workspace=ws_new, ceo_id="ceo-new", project_id="", pin=False, json=True))
        self.assertEqual(rc_new, 0)
        res_new = json.loads("".join(buf_new))
        self.assertTrue(res_new["company_id"].startswith("proj-"))
        self.assertEqual(set(core.load_state(self.state_dir)["companies"].keys()), {"project", res_new["company_id"]})

    def test_dispatch_write_shared_releases_lock_on_send_failure(self) -> None:
        st = core.empty_state()
        st["active_company_id"] = "dl"
        st["companies"]["dl"] = {
            "company_id": "dl",
            "name": "LockCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-dl",
            "write_locks": {},
            "workers": {
                "dev": {
                    "worker_id": "dev",
                    "display_role": "研发",
                    "mode": "write-shared",
                    "repo_dir": self.repo_dir,
                    "work_dir": self.repo_dir,
                    "conversation_id": "w-dl",
                    "status": "idle",
                    "baseline_step": 0,
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        with mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": False, "error": "rpc failed"}):
            rc = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="dl", worker_id="dev", task_title="失败续派",
                prompt="测试回滚", prompt_file=None, rework=False, force=False, json=True,
            ))
        self.assertEqual(rc, 1)
        locks_after = core.load_state(self.state_dir)["companies"]["dl"]["write_locks"]
        self.assertEqual(locks_after, {})

    def test_report_done_cross_company_anti_misroute(self) -> None:
        st = core.empty_state()
        st["active_company_id"] = "project"
        st["companies"]["project"] = {
            "company_id": "project",
            "name": "项目A",
            "workspace_dir": os.path.join(self.tmp.name, "ws_a"),
            "ceo_conversation_id": "ceo-a",
            "workers": {
                "shared-name": {
                    "worker_id": "shared-name",
                    "conversation_id": "conv-a",
                    "status": "working",
                }
            },
            "pending_events": [],
        }
        st["companies"]["proj-new001"] = {
            "company_id": "proj-new001",
            "name": "项目B",
            "workspace_dir": os.path.join(self.tmp.name, "ws_b"),
            "ceo_conversation_id": "ceo-b",
            "workers": {
                "shared-name": {
                    "worker_id": "shared-name",
                    "conversation_id": "conv-b",
                    "status": "working",
                },
                "moved-worker": {
                    "worker_id": "moved-worker",
                    "conversation_id": "conv-moved",
                    "status": "working",
                },
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        # 1) 旧工单传了错误的 --company-id=project，但员工 moved-worker 已迁到 proj-new001 -> 自动精准路由到 proj-new001
        buf1 = []
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-moved"}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf1.append
            rc1 = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="project", worker_id="moved-worker",
                status="done", summary="迁移后回报", summary_file=None, json=True,
            ))
        self.assertEqual(rc1, 0)
        res1 = json.loads("".join(buf1))
        self.assertEqual(res1["company_id"], "proj-new001")
        self.assertEqual(res1["rerouted_from_company_id"], "project")
        st1 = core.load_state(self.state_dir)
        self.assertEqual(st1["companies"]["proj-new001"]["workers"]["moved-worker"]["last_report"]["summary"], "迁移后回报")

        # 2) 两家都有同名员工 shared-name，旧工单带了 --company-id=project，但当前会话是 conv-b -> 精准写回 proj-new001 不串写 project
        buf2 = []
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-b"}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf2.append
            rc2 = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="project", worker_id="shared-name",
                status="done", summary="项目B的同名员工回报", summary_file=None, json=True,
            ))
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads("".join(buf2))["company_id"], "proj-new001")
        st2 = core.load_state(self.state_dir)
        self.assertNotIn("last_report", st2["companies"]["project"]["workers"]["shared-name"])
        self.assertEqual(st2["companies"]["proj-new001"]["workers"]["shared-name"]["last_report"]["summary"], "项目B的同名员工回报")

        # 3) 两家都有同名员工且会话未匹配 -> 拒绝写入以防串台
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "unknown-conv"}):
            rc3 = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="project", worker_id="shared-name",
                status="done", summary="不应写入", summary_file=None, json=True,
            ))
        self.assertEqual(rc3, 1)

        # 4) 未传 --company-id 且无会话环境变量时，全局唯一 worker_id 自动反查成功
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            rc4 = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="", worker_id="moved-worker",
                status="done", summary="唯一ID反查回报", summary_file=None, json=True,
            ))
        self.assertEqual(rc4, 0)
        st4 = core.load_state(self.state_dir)
        self.assertEqual(st4["companies"]["proj-new001"]["workers"]["moved-worker"]["last_report"]["summary"], "唯一ID反查回报")

    def test_resolve_company_strict_raises_on_missing_id(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "real-co"
        state["companies"]["real-co"] = {"company_id": "real-co", "ceo_conversation_id": "ceo-conv-1"}
        with self.assertRaises(core.CompanyNotFoundError):
            core.resolve_company(state, "does-not-exist")
        cid, comp = core.resolve_company(state, "real-co")
        self.assertEqual(cid, "real-co")
        self.assertIsNotNone(comp)

    def test_concurrent_state_updates_multiprocess_and_threads(self) -> None:
        core.save_state(self.state_dir, core.empty_state())

        # 多线程并发更新
        errors = []
        def _thread_worker(tid: int) -> None:
            try:
                for i in range(10):
                    key = f"t-{tid}-{i}"
                    core.update_state(self.state_dir, lambda st, k=key: st["companies"].__setitem__(k, {"v": 1}))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_thread_worker, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

        # 真实多进程并发更新（独立子进程调用 update_state）
        helper_code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import console_core as core; "
            "sd, pid_tag = sys.argv[2], sys.argv[3]; "
            "[core.update_state(sd, lambda st, k=f'{pid_tag}-{i}': st['companies'].__setitem__(k, {'v': 1})) for i in range(8)]"
        )
        procs = [
            subprocess.Popen([sys.executable, "-B", "-c", helper_code, SCRIPTS_DIR, self.state_dir, f"p{p}"])
            for p in range(4)
        ]
        for proc in procs:
            self.assertEqual(proc.wait(timeout=20), 0)

        final_state = core.load_state(self.state_dir)
        self.assertEqual(len(final_state["companies"]), 4 * 10 + 4 * 8)

    def test_daemon_preserves_concurrent_pending_events_on_delivery(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "ev"
        state["companies"]["ev"] = {
            "company_id": "ev",
            "name": "EvCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-ev",
            "workers": {},
            "pending_events": [{
                "type": "WORKER_DONE", "worker_id": "w1", "display_role": "研发",
                "conversation_id": "c1", "step": 1, "summary": "first", "created_at": "2026-12-23T14:00:00Z",
            }],
        }
        core.save_state(self.state_dir, state)

        def _send_and_inject(conv_id, text, custom_agent_spec=None, cascade_config=None, timeout=15):
            core.update_state(self.state_dir, lambda st: st["companies"]["ev"]["pending_events"].append({
                "type": "WORKER_DONE", "worker_id": "w2", "display_role": "测试",
                "conversation_id": "c2", "step": 2, "summary": "concurrent", "created_at": "2026-12-23T14:00:01Z",
            }))
            return {"ok": True}

        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "send_message_to_conversation", side_effect=_send_and_inject):
            res = daemon.run_poll_cycle(self.state_dir, "ev", brain_root=self.brain_root, app_data_dir=self.app_data)

        self.assertTrue(res["delivered"])
        self.assertEqual(res["pending_count"], 1)
        remaining = core.load_state(self.state_dir)["companies"]["ev"]["pending_events"]
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["worker_id"], "w2")

    def test_cli_global_args_before_and_after_subcommand(self) -> None:
        ctl_path = os.path.join(SCRIPTS_DIR, "console_ctl.py")
        env = os.environ.copy()
        env["PROJECT_CONSOLE_STATE_DIR"] = self.state_dir
        env["ANTIGRAVITY_APP_DATA_DIR"] = self.app_data
        env["ANTIGRAVITY_LS_ADDRESS"] = ""
        env["ANTIGRAVITY_CSRF_TOKEN"] = ""

        p_init = subprocess.run(
            [sys.executable, "-B", ctl_path, "init", "--name", "ArgsCo", "--workspace", self.repo_dir, "--company-id", "argsco", "--json"],
            env=env, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(p_init.returncode, 0, p_init.stderr or p_init.stdout)
        self.assertTrue(json.loads(p_init.stdout)["ok"])

        # 前置全局参数
        p_before = subprocess.run(
            [sys.executable, "-B", ctl_path, "--company-id", "argsco", "--json", "watch-status"],
            env=env, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(p_before.returncode, 0, p_before.stderr or p_before.stdout)
        self.assertEqual(json.loads(p_before.stdout)["company_id"], "argsco")

        # 后置全局参数
        p_after = subprocess.run(
            [sys.executable, "-B", ctl_path, "watch-status", "--company-id", "argsco", "--json"],
            env=env, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(p_after.returncode, 0, p_after.stderr or p_after.stdout)
        self.assertEqual(json.loads(p_after.stdout)["company_id"], "argsco")

        # 混用（前置 --state-dir，后置 --company-id 和 --json）
        p_mix = subprocess.run(
            [sys.executable, "-B", ctl_path, "--state-dir", self.state_dir, "watch-status", "--company-id", "argsco", "--json"],
            env=env, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(p_mix.returncode, 0, p_mix.stderr or p_mix.stdout)
        self.assertEqual(json.loads(p_mix.stdout)["company_id"], "argsco")

        # 不存在的 --company-id 必须返回非 0 并精确报错
        p_miss = subprocess.run(
            [sys.executable, "-B", ctl_path, "watch-status", "--company-id", "nope-id", "--json"],
            env=env, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(p_miss.returncode, 1)
        self.assertIn("nope-id", p_miss.stdout)

    def test_worker_model_resolution_dynamic_static_and_invalid(self) -> None:
        dynamic_cfgs = [
            {"label": "Gemini Helium (High)", "modelId": "gemini-helium-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M556"}},
            {"label": "Gemini Neon (High)", "modelId": "gemini-4-neon-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M532"}},
            {"label": "Custom Dynamic (Fast)", "modelId": "custom-dyn-fast", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M999"}},
        ]
        # 1) 默认解析为 Gemini Helium (High)
        s_def = core.resolve_worker_model_spec(None, profile=None, model_configs=dynamic_cfgs)
        self.assertEqual(s_def["mode"], "single")
        self.assertEqual(s_def["enum"], "MODEL_PLACEHOLDER_M556")
        self.assertEqual(s_def["model_id"], "gemini-helium-high")

        # 2) 动态匹配忽略大小写、空格和括号
        s_dyn = core.resolve_worker_model_spec("  custom dynamic fast ", profile=None, model_configs=dynamic_cfgs)
        self.assertEqual(s_dyn["enum"], "MODEL_PLACEHOLDER_M999")
        s_dyn_alias = core.resolve_worker_model_spec("neon-high", profile=None, model_configs=dynamic_cfgs)
        self.assertEqual(s_dyn_alias["enum"], "MODEL_PLACEHOLDER_M532")

        # 3) RPC 不可用时静态兜底覆盖别名、label、modelId 与枚举（默认禁用 XHigh 自动收敛同家族 High）
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "rpc offline"}):
            s_hx_cap = core.resolve_worker_model_spec("helium-xhigh")
            self.assertEqual(s_hx_cap["enum"], "MODEL_PLACEHOLDER_M556")
            self.assertTrue(s_hx_cap.get("xhigh_capped"))
            self.assertEqual(
                core.resolve_worker_model_spec("helium-xhigh", profile={"allow_xhigh": True})["enum"],
                "MODEL_PLACEHOLDER_M559",
            )
            self.assertEqual(core.resolve_worker_model_spec("Gemini Helium (Medium)")["enum"], "MODEL_PLACEHOLDER_M557")
            self.assertEqual(core.resolve_worker_model_spec("MODEL_PLACEHOLDER_M558")["model_id"], "gemini-helium-low")
            self.assertEqual(core.resolve_worker_model_spec("orchestrator-neon")["enum"], "MODEL_PLACEHOLDER_M537")
            # 默认禁用 Carbon：orchestrator-carbon 自动封顶降档为 Gemini Neon (High)，显式 allow_carbon=True 才放行
            s_oc_cap = core.resolve_worker_model_spec("orchestrator-carbon")
            self.assertEqual(s_oc_cap["enum"], "MODEL_PLACEHOLDER_M532")
            self.assertTrue(s_oc_cap.get("carbon_capped"))
            self.assertEqual(
                core.resolve_worker_model_spec("orchestrator-carbon", profile={"allow_carbon": True})["enum"],
                "MODEL_PLACEHOLDER_M667",
            )

        # 4) profile 默认值生效 & inherit 模式
        s_prof = core.resolve_worker_model_spec(None, profile={"default_worker_model": "helium-medium"}, model_configs=[])
        self.assertEqual(s_prof["enum"], "MODEL_PLACEHOLDER_M557")
        self.assertEqual(core.resolve_worker_model_spec("inherit", model_configs=[]), {"mode": "inherit"})

        # 5) 未知模型抛 ValueError 拒绝盲发
        with self.assertRaises(ValueError):
            core.resolve_worker_model_spec("nonexistent-model-xyz", model_configs=dynamic_cfgs)

    def test_build_single_model_cascade_config_strips_plan_execute_and_keeps_non_model(self) -> None:
        base_cfg = {
            "plan_execute": True,
            "user_agent_spec": {
                "surface": "AGENT_SURFACE_IDE",
                "builtinAgent": {
                    "defaultAgent": {
                        "planExecute": True,
                        "customFlag": "keep-me",
                    }
                },
            },
            "user_config": {
                "plannerConfig": {
                    "planModel": "MODEL_PLACEHOLDER_M532",
                    "planExecuteConfig": {"executionModel": "MODEL_PLACEHOLDER_M537"},
                    "requestedModel": {"model": "MODEL_PLACEHOLDER_M532"},
                    "toolConfig": {"autoRun": True},
                    "useAiCredits": True,
                    "supportsLatexRendering": True,
                },
                "executorConfig": {"useCoreDirect": True, "timeoutSec": 90},
                "conversationHistoryConfig": {"maxTurns": 20},
            },
        }
        spec, cc = core.build_single_model_cascade_config("MODEL_PLACEHOLDER_M556", base_source_cfg=base_cfg)
        self.assertNotIn("planExecute", spec["builtinAgent"]["defaultAgent"])
        self.assertEqual(spec["builtinAgent"]["defaultAgent"]["customFlag"], "keep-me")
        self.assertEqual(spec["surface"], "AGENT_SURFACE_IDE")
        self.assertEqual(cc["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M556")
        self.assertNotIn("planExecuteConfig", cc["plannerConfig"])
        self.assertNotIn("requestedModel", cc["plannerConfig"])
        self.assertEqual(cc["plannerConfig"]["toolConfig"], {"autoRun": True})
        self.assertTrue(cc["plannerConfig"]["useAiCredits"])
        self.assertTrue(cc["plannerConfig"]["supportsLatexRendering"])
        self.assertEqual(cc["executorConfig"], {"useCoreDirect": True, "timeoutSec": 90})
        self.assertEqual(cc["conversationHistoryConfig"], {"maxTurns": 20})
        # 原对象未被就地破坏
        self.assertTrue(base_cfg["user_agent_spec"]["builtinAgent"]["defaultAgent"]["planExecute"])

        # 无 base_source_cfg 时使用实盘最小结构
        min_spec, min_cc = core.build_single_model_cascade_config("MODEL_PLACEHOLDER_M556")
        self.assertEqual(min_spec, {"surface": "AGENT_SURFACE_HUB"})
        self.assertEqual(min_cc["plannerConfig"], {"planModel": "MODEL_PLACEHOLDER_M556"})
        self.assertEqual(min_cc["executorConfig"], {"useCoreDirect": True})
        self.assertEqual(min_cc["conversationHistoryConfig"], {})

    def test_hire_defaults_to_helium_high_override_inherit_and_orphan_archive(self) -> None:
        ceo_orch_cfg = {
            "plan_execute": True,
            "plan_model": "MODEL_PLACEHOLDER_M532",
            "user_agent_spec": {"builtinAgent": {"defaultAgent": {"planExecute": True}}},
            "user_config": {
                "plannerConfig": {
                    "planModel": "MODEL_PLACEHOLDER_M532",
                    "planExecuteConfig": {"executionModel": "MODEL_PLACEHOLDER_M537"},
                    "toolConfig": {"safe": True},
                }
            },
            "workspace_uris": [],
            "project_id": "proj-1",
            "environment_id": "",
        }
        with mock.patch.object(core, "extract_source_execution_config", return_value=ceo_orch_cfg):
            ctl.cmd_init(Namespace(state_dir="", company_id="hm", name="HeliumCo", workspace=self.repo_dir, ceo_id="ceo-hm", project_id="", pin=False, json=True))

        # 1) 默认 hire 走 Gemini Helium (High) 单模型直跑，剥离 CEO 的 planExecute
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=ceo_orch_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-h1", "via": "StartCascade"}) as mock_create:
            rc = ctl.cmd_hire(Namespace(
                state_dir="", company_id="hm", worker_id="w1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="默认模型测试",
                prompt="执行任务", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc, 0)
        self.assertFalse(mock_create.call_args.kwargs["plan_execute"])
        self.assertEqual(mock_create.call_args.kwargs["fallback_model"], "gemini-helium-high")
        cc = mock_create.call_args.kwargs["cascade_config"]
        self.assertEqual(cc["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M556")
        self.assertNotIn("planExecuteConfig", cc["plannerConfig"])
        self.assertEqual(cc["plannerConfig"]["toolConfig"], {"safe": True})
        w1 = core.load_state(self.state_dir)["companies"]["hm"]["workers"]["w1"]
        self.assertEqual(w1["worker_model"], "gemini-helium-high")
        self.assertEqual(w1["worker_model_enum"], "MODEL_PLACEHOLDER_M556")

        # 2) 显式 --model neon-high 覆盖
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=ceo_orch_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-h2", "via": "StartCascade"}) as mock_create2:
            rc2 = ctl.cmd_hire(Namespace(
                state_dir="", company_id="hm", worker_id="w2", role="dev", display_role="研发2",
                mode="readonly", workspace="", branch="", task_title="覆盖模型",
                prompt="执行任务", prompt_file=None, model="neon-high", model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc2, 0)
        self.assertEqual(mock_create2.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")
        self.assertEqual(mock_create2.call_args.kwargs["fallback_model"], "gemini-4-neon-high")

        # 3) 无效模型拒绝盲发且不占写锁
        rc_bad = ctl.cmd_hire(Namespace(
            state_dir="", company_id="hm", worker_id="w-bad", role="dev", display_role="无效模型",
            mode="write-shared", workspace="", branch="", task_title="错误测试",
            prompt="执行任务", prompt_file=None, model="invalid-model-404", model_from_ceo=False, replace=False, json=True,
        ))
        self.assertEqual(rc_bad, 1)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["hm"]["write_locks"], {})

        # 4) StartCascade 成功但首条工单发送失败 -> 自动 best-effort 归档孤儿对话
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": False, "new_conversation_id": "orphan-1", "error": "send fail"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_orphan:
            rc_fail = ctl.cmd_hire(Namespace(
                state_dir="", company_id="hm", worker_id="w-fail", role="dev", display_role="失败",
                mode="readonly", workspace="", branch="", task_title="首条失败",
                prompt="执行任务", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc_fail, 1)
        mock_orphan.assert_called_once()
        self.assertEqual(mock_orphan.call_args.args[0], "orphan-1")
        self.assertTrue(mock_orphan.call_args.kwargs.get("archived"))

    def test_dispatch_and_rotate_never_pull_worker_back_to_ceo_model(self) -> None:
        ceo_orch_cfg = {
            "plan_execute": True,
            "plan_model": "MODEL_PLACEHOLDER_M532",
            "user_agent_spec": {"builtinAgent": {"defaultAgent": {"planExecute": True}}},
            "user_config": {"plannerConfig": {"planModel": "MODEL_PLACEHOLDER_M532", "planExecuteConfig": {"executionModel": "MODEL_PLACEHOLDER_M537"}}},
        }
        st = core.empty_state()
        st["active_company_id"] = "iso"
        st["companies"]["iso"] = {
            "company_id": "iso",
            "name": "IsoCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-iso",
            "workers": {
                "dev": {
                    "worker_id": "dev",
                    "role": "dev",
                    "display_role": "研发",
                    "mode": "readonly",
                    "conversation_id": "w-iso-1",
                    "worker_model": "gemini-helium-medium",
                    "worker_model_enum": "MODEL_PLACEHOLDER_M557",
                    "status": "idle",
                    "baseline_step": 0,
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        def fake_extract(conv_id, events=None):
            if conv_id == "ceo-iso":
                return ceo_orch_cfg
            return {}

        # dispatch 时员工会话配置为空 -> 使用账本 worker_model（M557），绝不拉回 CEO 双模型
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", side_effect=fake_extract), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as mock_disp:
            rc = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="iso", worker_id="dev", task_title="续派",
                prompt="继续做", prompt_file=None, model=None, rework=False, force=False, json=True,
            ))
        self.assertEqual(rc, 0)
        self.assertEqual(mock_disp.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M557")
        self.assertNotIn("planExecuteConfig", mock_disp.call_args.kwargs["cascade_config"]["plannerConfig"])

        # 显式 --model inherit 才拉取 CEO 双模型
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "normalize_plan_execute_model_enum", side_effect=lambda m, fallback_plan_model="": m), \
             mock.patch.object(core, "extract_source_execution_config", side_effect=fake_extract), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as mock_disp_inh:
            rc_inh = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="iso", worker_id="dev", task_title="继承大脑",
                prompt="按大脑跑", prompt_file=None, model="inherit", rework=False, force=False, json=True,
            ))
        self.assertEqual(rc_inh, 0)
        self.assertIn("planExecuteConfig", mock_disp_inh.call_args.kwargs["cascade_config"]["plannerConfig"])

        # rotate-worker 时清空 worker_model -> 走默认 Helium High (M556)，绝不拉回 CEO 双模型
        st2 = core.load_state(self.state_dir)
        st2["companies"]["iso"]["workers"]["dev"]["worker_model"] = ""
        st2["companies"]["iso"]["workers"]["dev"]["worker_model_enum"] = ""
        core.save_state(self.state_dir, st2)

        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", side_effect=fake_extract), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-iso-2", "via": "StartCascade"}) as mock_rot, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}):
            rc_rot = ctl.cmd_rotate_worker(Namespace(
                state_dir="", company_id="iso", worker_id="dev", task_title="轮岗",
                handoff="接力", handoff_file=None, model=None, archive_old=True, json=True,
            ))
        self.assertEqual(rc_rot, 0)
        self.assertFalse(mock_rot.call_args.kwargs["plan_execute"])
        self.assertEqual(mock_rot.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M556")
        self.assertEqual(mock_rot.call_args.kwargs["fallback_model"], "gemini-helium-high")

    def test_calibrate_preserves_default_worker_model_and_stateful_tools(self) -> None:
        prof_path = core.get_profile_path(self.app_data)
        os.makedirs(os.path.dirname(prof_path), exist_ok=True)
        with open(prof_path, "w", encoding="utf-8") as fh:
            json.dump({"default_worker_model": "helium-xhigh", "stateful_tools": ["my-custom-vpn"]}, fh)

        res = core.calibrate_from_local_history(self.brain_root, self.app_data, max_conversations=10)
        self.assertTrue(res["ok"])
        # 默认 allow_xhigh=False 时，遗留 helium-xhigh 自动收敛为同家族 High
        self.assertEqual(res["profile"].get("default_worker_model"), "gemini-helium-high")
        self.assertFalse(res["profile"].get("allow_xhigh"))
        self.assertEqual(res["profile"].get("stateful_tools"), ["my-custom-vpn"])

    def test_evolve_noise_reduction_and_state_fault_supplement(self) -> None:
        # 1) 员工工单首条含“别/不要”、正常用户输入含“分别/特别”、以及 <plan> 内假告警均不得误报
        _write_jsonl(
            os.path.join(self.brain_root, "w-clean-evo", ".system_generated", "logs", "transcript_full.jsonl"),
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "【项目控制台工单】别忘记检查边界条件，分别验证 A 和 B"},
                {"step_index": 1, "type": "USER_INPUT", "content": "这里特别说明一下，分别记录两份结果即可"},
                {"step_index": 2, "type": "SYSTEM_MESSAGE", "content": "<plan>处理 [未唤醒告警] 的设计草稿</plan> 正常结束，讨论了阻塞恢复逻辑"},
            ],
        )
        # 2) 控制台日志含真实战报告警头与真实用户纠偏
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-real-evo", ".system_generated", "logs", "transcript_full.jsonl"),
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "【项目控制台战报】\n1. [未唤醒告警] 员工 w1 未启动"},
                {"step_index": 1, "type": "USER_INPUT", "content": "你搞错了，刚才漏改了配置文件"},
            ],
        )
        # 3) state.json 登记一名无 transcript 的首步启动报错员工 -> 必须补采
        st = core.empty_state()
        st["active_company_id"] = "evo-co"
        st["companies"]["evo-co"] = {
            "company_id": "evo-co",
            "name": "EvoCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-real-evo",
            "workers": {
                "crashed-w": {
                    "worker_id": "crashed-w",
                    "conversation_id": "conv-no-transcript-crash",
                    "status": "blocked",
                    "last_diagnosis": "STARTUP_ERROR",
                    "last_startup_error": "model quota exhausted",
                }
            },
        }
        core.save_state(self.state_dir, st)

        evo = core.analyze_console_evolve(self.brain_root, self.app_data, self.state_dir, mark_reviewed=False)
        self.assertEqual(evo["signal_counts"]["user_corrections"], 1)
        self.assertIn("搞错了", evo["signals"]["user_corrections"][0]["detail"])
        # 1 条来自战报告警头 + 1 条来自 state.json 真故障补采
        self.assertEqual(evo["signal_counts"]["blocking_or_unawakened"], 2)
        cids_blk = {x["conversation_id"] for x in evo["signals"]["blocking_or_unawakened"]}
        self.assertEqual(cids_blk, {"ceo-real-evo", "conv-no-transcript-crash"})

    def test_concurrent_subagents_and_review_report_blocking_false_positive(self) -> None:
        now_ts = datetime(2026, 12, 23, 15, 10, 0, tzinfo=timezone.utc).timestamp()
        # 并发派 2 个子代理，仅返回 1 个 -> 仍应判定 WAITING_SUBAGENT 而非 STALLED_OR_BLOCKED
        events_2_sub = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-23T15:00:00Z",
                "tool_calls": [
                    {"name": "invoke_subagent", "args": {"Role": "Sub1"}},
                    {"name": "invoke_subagent", "args": {"Role": "Sub2"}},
                ],
            },
            {
                "step_index": 2,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-23T15:01:00Z",
                "content": "[Message] Sub1 finished",
            },
        ]
        wd_wait = core.analyze_watchdog(events_2_sub, "RUN_STATE_RUNNING", baseline_step=0, stall_minutes=5, now_ts=now_ts)
        self.assertEqual(wd_wait["diagnosis"], "WAITING_SUBAGENT")

        # 两个子代理全部返回后若超过 stall_minutes 无新进展 -> 判定 STALLED_OR_BLOCKED
        events_both_done = events_2_sub + [
            {"step_index": 3, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-23T15:02:00Z", "content": "[Message] Sub2 finished"}
        ]
        wd_stall = core.analyze_watchdog(events_both_done, "RUN_STATE_RUNNING", baseline_step=0, stall_minutes=5, now_ts=now_ts)
        self.assertEqual(wd_stall["diagnosis"], "STALLED_OR_BLOCKED")

        # 架构评审/代码审查回复提及登录、验证码、approval、blocked 枚举，不应误报阻塞
        review_events = [
            {
                "step_index": 5,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-23T15:09:30Z",
                "content": (
                    "## 代码评审结论\n"
                    "1. 检查了登录模块和验证码校验逻辑，覆盖了 `captcha`、`login_qr`、`approval`、`manual_action` 枚举；\n"
                    "2. 审查了 `\"status\": \"blocked\"` 的状态机流转和人工介入提醒文案。"
                ),
            }
        ]
        self.assertEqual(core.detect_pending_user_interaction(review_events), [])

        # 明确请求人工介入或遇到验证码必须命中
        real_blk_events = [
            {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "页面弹出滑块验证码，请人工完成验证码后告知我继续。"}
        ]
        self.assertIn("captcha", core.detect_pending_user_interaction(real_blk_events))

    def test_audit_chinese_path_and_readonly_shell_write_warnings(self) -> None:
        self._init_git_repo()
        cn_dir = os.path.join(self.repo_dir, "中文文档")
        os.makedirs(cn_dir, exist_ok=True)
        cn_file = os.path.join(cn_dir, "测试报告.md")
        with open(cn_file, "w", encoding="utf-8") as fh:
            fh.write("初版\n")

        aud = core.run_git_audit(self.repo_dir, touched_files=[cn_file])
        self.assertEqual(len(aud["worker_touched_changes"]), 1)
        self.assertEqual(aud["worker_touched_changes"][0]["path"], "中文文档/测试报告.md")
        self.assertEqual(len(aud["other_workspace_changes"]), 0)

        # 只读模式下 shell 写命令启发式告警
        events = [
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "git status -sb > /dev/null"}},
                    {"name": "run_command", "args": {"CommandLine": "Set-Content -Path foo.txt -Value 'hack'"}},
                    {"name": "run_command", "args": {"CommandLine": "git commit -m 'bad'"}},
                ],
            }
        ]
        warns = core.detect_readonly_shell_write_warnings(events, after_step=0)
        self.assertEqual(len(warns), 2)
        self.assertIn("powershell_file_write", warns[0]["reasons"])
        self.assertIn("git_write_command", warns[1]["reasons"])

        # 端到端验证 cmd_audit 返回 readonly_shell_write_warnings 且 parser 支持 --model / --worker-model / --delete-branch
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="aud-co", name="AudCo", workspace=self.repo_dir, ceo_id="ceo-aud", project_id="", pin=False, json=True))
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ro-sh-1", "via": "StartCascade"}):
            ctl.cmd_hire(Namespace(
                state_dir="", company_id="aud-co", worker_id="rosh", role="researcher", display_role="审查",
                mode="readonly", workspace="", branch="", task_title="只读检查", prompt="只读", prompt_file=None,
                model=None, model_from_ceo=False, replace=False, json=True,
            ))
        _write_jsonl(os.path.join(self.brain_root, "ro-sh-1", ".system_generated", "logs", "transcript_full.jsonl"), events)
        buf_aud = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_aud.append
            rc_aud = ctl.cmd_audit(Namespace(state_dir="", company_id="aud-co", worker_id="rosh", accept=False, release_lock=False, json=True))
        self.assertEqual(rc_aud, 0)
        aud_json = json.loads("".join(buf_aud))
        self.assertEqual(len(aud_json["readonly_shell_write_warnings"]), 2)

        parser = ctl.build_parser()
        p_h = parser.parse_args(["hire", "--worker-id", "w1", "--worker-model", "helium-xhigh", "--prompt", "hi"])
        self.assertEqual(p_h.model, "helium-xhigh")
        self.assertFalse(p_h.model_from_ceo)
        p_d = parser.parse_args(["dispatch", "--worker-id", "w1", "--model", "inherit", "--prompt", "hi"])
        self.assertEqual(p_d.model, "inherit")
        p_r = parser.parse_args(["rotate-worker", "--worker-id", "w1", "--model", "neon-high", "--handoff", "hi"])
        self.assertEqual(p_r.model, "neon-high")
        p_c = parser.parse_args(["cleanup-worktree", "--worker-id", "w1", "--delete-branch"])
        self.assertTrue(p_c.delete_branch)

    def test_watch_stop_verifies_cmdline_and_cleanup_worktree_delete_branch(self) -> None:
        self._init_git_repo()
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="wt-co", name="WtCo", workspace=self.repo_dir, ceo_id="ceo-wt", project_id="", pin=False, json=True))

        # 1) watch-stop 当目标 PID 命令行不含 console_daemon.py 时严禁误杀
        pid_path = core.get_daemon_pid_path(self.state_dir, "wt-co")
        os.makedirs(os.path.dirname(pid_path), exist_ok=True)
        with open(pid_path, "w", encoding="utf-8") as fh:
            fh.write("54321")

        buf_skip = []
        with mock.patch.object(core, "is_pid_alive", return_value=True), \
             mock.patch.object(core, "get_process_command_line", return_value="notepad.exe"), \
             mock.patch.object(ctl.subprocess, "run") as mock_kill, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_skip.append
            rc = ctl.cmd_watch_stop(Namespace(state_dir="", company_id="wt-co", json=True))
        self.assertEqual(rc, 0)
        mock_kill.assert_not_called()
        payload = json.loads("".join(buf_skip))
        self.assertFalse(payload["stopped"])
        self.assertIn("warning", payload)

        # 2) cleanup-worktree --delete-branch 移除 worktree 并删除关联分支
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-wt-1", "via": "StartCascade"}):
            rc_h = ctl.cmd_hire(Namespace(
                state_dir="", company_id="wt-co", worker_id="wtdev", role="dev", display_role="分支开发",
                mode="worktree", workspace=self.repo_dir, branch="pc/wt-co/wtdev", task_title="分支开发",
                prompt="开发", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc_h, 0)

        buf_cwt = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_cwt.append
            rc_cwt = ctl.cmd_cleanup_worktree(Namespace(
                state_dir="", company_id="wt-co", worker_id="wtdev", force=False, delete_branch=True, json=True,
            ))
        self.assertEqual(rc_cwt, 0)
        cwt_res = json.loads("".join(buf_cwt))
        self.assertEqual(cwt_res["deleted_branch"], "pc/wt-co/wtdev")
        rc_br, out_br, _ = core._run_git(self.repo_dir, ["branch", "--list", "pc/wt-co/wtdev"])
        self.assertEqual(rc_br, 0)
        self.assertEqual(out_br.strip(), "")

    def test_daemon_auto_exits_after_consecutive_rpc_fatal_errors(self) -> None:
        st = core.empty_state()
        st["active_company_id"] = "rpc-co"
        st["companies"]["rpc-co"] = {
            "company_id": "rpc-co",
            "name": "RpcCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-rpc",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "研发",
                    "conversation_id": "w-rpc-1",
                    "status": "working",
                    "baseline_step": 0,
                    "dispatched_at": "2026-12-23T14:00:00Z",
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        pid_path = core.get_daemon_pid_path(self.state_dir, "rpc-co")
        log_path = core.get_daemon_log_path(self.state_dir, "rpc-co")

        with mock.patch.object(sys, "argv", ["console_daemon.py", "--company-id", "rpc-co", "--state-dir", self.state_dir, "--interval", "5"]), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"error": "HTTP 401: Unauthorized"}), \
             mock.patch.object(daemon.threading.Event, "wait", return_value=False) as mock_sleep:
            rc = daemon.main()

        self.assertEqual(rc, 0)
        # 第 5 次连续 401 即跳出循环，仅 sleep 4 次，且 PID 文件已清理
        self.assertEqual(mock_sleep.call_count, daemon.MAX_CONSECUTIVE_RPC_FAILURES - 1)
        self.assertFalse(os.path.isfile(pid_path))
        with open(log_path, "r", encoding="utf-8") as fh:
            log_txt = fh.read()
        self.assertIn("连续 5 次 RPC 连接拒绝或鉴权失败", log_txt)
        self.assertIn("自动优雅退出", log_txt)

    def test_rules_forbid_console_subagent_bypass(self) -> None:
        agents_path = os.path.join(PLUGIN_ROOT, "rules", "AGENTS.md")
        skill_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "SKILL.md")
        for path in (agents_path, skill_path):
            with open(path, "r", encoding="utf-8") as fh:
                content = fh.read()
            self.assertIn("invoke_subagent", content, path)
            self.assertIn("swarm", content, path)
            self.assertIn("绕开", content, path)
            self.assertIn("正式派单", content, path)
            self.assertIn("--model", content, path)

    def test_cross_project_write_lock_mutual_exclusion(self) -> None:
        # 1) 底层 acquire_write_lock 跨项目扫描拦截、幂等与释放后接管
        st = core.empty_state()
        st["companies"]["proj-a"] = {
            "company_id": "proj-a",
            "name": "Alpha 项目",
            "workspace_dir": self.repo_dir,
            "write_locks": {},
            "workers": {"dev-a": {"worker_id": "dev-a", "status": "working"}},
        }
        st["companies"]["proj-b"] = {
            "company_id": "proj-b",
            "name": "Beta 项目",
            "workspace_dir": self.repo_dir,
            "write_locks": {},
            "workers": {"dev-b": {"worker_id": "dev-b", "status": "working"}},
        }

        ok_a, _ = core.acquire_write_lock(st["companies"]["proj-a"], self.repo_dir, "dev-a", state=st, current_company_id="proj-a")
        self.assertTrue(ok_a)
        # 项目 A 同一员工续持保持幂等放行
        ok_a_idem, _ = core.acquire_write_lock(st["companies"]["proj-a"], self.repo_dir, "dev-a", state=st, current_company_id="proj-a")
        self.assertTrue(ok_a_idem)

        # 项目 B 对同仓（故意使用含冗余分隔符的等价路径）申请写锁 -> 必须被拦截并携带对方项目信息
        alt_repo_path = os.path.join(self.repo_dir, ".")
        ok_b, msg_b = core.acquire_write_lock(st["companies"]["proj-b"], alt_repo_path, "dev-b", state=st, current_company_id="proj-b")
        self.assertFalse(ok_b)
        self.assertIn("proj-a", msg_b)
        self.assertIn("Alpha 项目", msg_b)
        self.assertIn("dev-a", msg_b)

        # 释放项目 A 写锁后，项目 B 可成功加锁
        self.assertEqual(len(core.release_worker_locks(st["companies"]["proj-a"], "dev-b")), 0)
        self.assertEqual(len(core.release_worker_locks(st["companies"]["proj-a"], "dev-a")), 1)
        ok_b2, _ = core.acquire_write_lock(st["companies"]["proj-b"], self.repo_dir, "dev-b", state=st, current_company_id="proj-b")
        self.assertTrue(ok_b2)

        # 2) 若对方持锁员工在账本中已标记 archived，不阻塞新项目加锁
        st["companies"]["proj-b"]["workers"]["dev-b"]["status"] = "archived"
        ok_a2, _ = core.acquire_write_lock(st["companies"]["proj-a"], self.repo_dir, "dev-a", state=st, current_company_id="proj-a")
        self.assertTrue(ok_a2)

        # 3) CLI 端到端验证：cmd_hire 跨项目写锁拦截 & audit --accept 释放后接管
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            self.assertEqual(ctl.cmd_init(Namespace(state_dir="", company_id="lock-a", name="LockAlpha", workspace=self.repo_dir, ceo_id="ceo-a", project_id="", pin=False, json=True)), 0)
            self.assertEqual(ctl.cmd_init(Namespace(state_dir="", company_id="lock-b", name="LockBeta", workspace=self.repo_dir, ceo_id="ceo-b", project_id="", pin=False, json=True)), 0)

        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-la-1", "via": "StartCascade"}):
            rc_la = ctl.cmd_hire(Namespace(
                state_dir="", company_id="lock-a", worker_id="da", role="dev", display_role="主程A",
                mode="write-shared", workspace=self.repo_dir, branch="", task_title="任务A",
                prompt="改主仓", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc_la, 0)

        buf_err = []
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_err.append
            rc_lb_blk = ctl.cmd_hire(Namespace(
                state_dir="", company_id="lock-b", worker_id="db", role="dev", display_role="主程B",
                mode="write-shared", workspace=self.repo_dir, branch="", task_title="任务B",
                prompt="也改主仓", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc_lb_blk, 1)
        err_payload = json.loads("".join(buf_err))
        self.assertIn("lock-a", err_payload["error"])
        self.assertIn("LockAlpha", err_payload["error"])
        self.assertIn("da", err_payload["error"])

        # 项目 A 验收并释放写锁后，项目 B 可成功招聘 write-shared 员工
        self.assertEqual(ctl.cmd_audit(Namespace(state_dir="", company_id="lock-a", worker_id="da", accept=True, release_lock=True, json=True)), 0)
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-lb-1", "via": "StartCascade"}):
            rc_lb_ok = ctl.cmd_hire(Namespace(
                state_dir="", company_id="lock-b", worker_id="db", role="dev", display_role="主程B",
                mode="write-shared", workspace=self.repo_dir, branch="", task_title="任务B",
                prompt="接管主仓", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc_lb_ok, 0)

    def test_core_modular_facade_compatibility_and_mock_patch(self) -> None:
        import console_analytics as mod_analytics
        import console_git as mod_git
        import console_rpc as mod_rpc
        import console_state as mod_state

        # 1) __all__ 中的全部公共符号均可正常访问
        for sym in core.__all__:
            self.assertTrue(hasattr(core, sym), f"console_core 缺少导出符号: {sym}")

        # 2) 关键符号与拆分后子模块保持同一对象引用
        self.assertIs(core.acquire_write_lock, mod_state.acquire_write_lock)
        self.assertIs(core.state_file_lock, mod_state.state_file_lock)
        self.assertIs(core.resolve_worker_model_spec, mod_rpc.resolve_worker_model_spec)
        self.assertIs(core.build_single_model_cascade_config, mod_rpc.build_single_model_cascade_config)
        self.assertIs(core.run_git_audit, mod_git.run_git_audit)
        self.assertIs(core.path_to_file_uri, mod_git.path_to_file_uri)
        self.assertIs(core.analyze_watchdog, mod_analytics.analyze_watchdog)
        self.assertIs(core.analyze_console_evolve, mod_analytics.analyze_console_evolve)

        # 3) mock.patch('console_core.call_language_server_service') 可正确透传到子模块内部
        fake_models = {
            "clientModelConfigs": [
                {"label": "Patched Model (Pro)", "modelId": "patched-pro", "modelOrAlias": {"model": "MODEL_PATCHED_1"}}
            ]
        }
        with mock.patch("console_core.call_language_server_service", return_value=fake_models):
            spec = mod_rpc.resolve_worker_model_spec("patched-pro")
        self.assertEqual(spec["enum"], "MODEL_PATCHED_1")

        fake_err = {
            "steps": [
                {"type": "CORTEX_STEP_TYPE_ERROR_MESSAGE", "stepIndex": 0, "errorMessage": {"error": {"shortError": "facade patch hit"}}}
            ]
        }
        with mock.patch("console_core.call_language_server_service", return_value=fake_err):
            msg = mod_analytics.inspect_trajectory_startup_error("conv-patch", baseline_step=-1)
        self.assertEqual(msg, "facade patch hit")

        # 4) 直接 mock.patch.object(console_rpc, ...) 同样生效
        with mock.patch.object(mod_rpc, "call_language_server_service", return_value=fake_models):
            spec2 = mod_rpc.resolve_worker_model_spec("patched-pro")
        self.assertEqual(spec2["enum"], "MODEL_PATCHED_1")

    def test_submodules_isolated_import_no_cycles(self) -> None:
        modules = [
            "console_state",
            "console_rpc",
            "console_git",
            "console_analytics",
            "console_core",
            "console_ctl",
            "console_daemon",
        ]
        for mod_name in modules:
            proc = subprocess.run(
                [sys.executable, "-B", "-c", f"import sys; sys.path.insert(0, {SCRIPTS_DIR!r}); import {mod_name}; print('OK')"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"独立导入 {mod_name} 失败: {proc.stderr or proc.stdout}")
            self.assertIn("OK", proc.stdout)

        # 确认 4 个底层子模块均未静态导入 console_core（仅允许通过门面单向汇聚）
        for sub_name in ("console_state", "console_rpc", "console_git", "console_analytics"):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    f"import sys; sys.path.insert(0, {SCRIPTS_DIR!r}); import {sub_name}; assert 'console_core' not in sys.modules",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"子模块 {sub_name} 意外导入了 console_core: {proc.stderr}")

    def test_detect_real_stateful_tools_denoises_source_text(self) -> None:
        noisy_calls = [
            {"name": "write_file", "args": {"Path": "foo.py", "Content": "cmd = 'ssh root@1.2.3.4 docker ps ego-browser'"}},
            {"name": "edit_file", "args": {"Path": "bar.md", "Target": "ssh ", "Replacement": "docker compose up"}},
            {"name": "read_file", "args": {"Path": "ego-browser.md"}},
            {"name": "run_command", "args": {"CommandLine": "rg \"ssh |docker |ego-browser\" skills/"}},
            {"name": "run_command", "args": {"CommandLine": "python -c \"print('ssh host docker ps ego-browser')\""}},
        ]
        self.assertEqual(core.detect_real_stateful_tools_in_calls(noisy_calls), [])

        real_calls = [
            {"name": "run_command", "args": {"CommandLine": "ssh root@10.0.0.1 \"docker ps\""}},
            {"name": "run_command", "args": {"CommandLine": "ego-browser open https://example.com"}},
            {"name": "run_command", "args": {"CommandLine": "python server.py", "IsDaemon": True}},
        ]
        real_tags = core.detect_real_stateful_tools_in_calls(real_calls)
        self.assertIn("ssh", real_tags)
        self.assertIn("docker", real_tags)
        self.assertIn("ego-browser", real_tags)
        self.assertIn("daemon-process", real_tags)

    def test_recommend_console_model_four_states(self) -> None:
        def _make_turns(model: str, routine_count: int, complex_count: int, corrections: int = 0):
            evs = []
            step = 0
            for i in range(routine_count):
                evs.append({"step_index": step, "type": "USER_INPUT", "content": f"帮我看看第 {i} 项进度"})
                step += 1
                evs.append({
                    "step_index": step,
                    "type": "PLANNER_RESPONSE",
                    "model": model,
                    "input_tokens": 50000 + i * 500,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python console_ctl.py check --all"}}],
                })
                step += 1
            for i in range(complex_count):
                prefix = "不对，搞错了，" if i < corrections else ""
                evs.append({"step_index": step, "type": "USER_INPUT", "content": f"{prefix}请重新设计架构并发隔离方案 {i}"})
                step += 1
                evs.append({
                    "step_index": step,
                    "type": "PLANNER_RESPONSE",
                    "model": model,
                    "input_tokens": 80000 + i * 1000,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python console_ctl.py hire --worker-id w1"}}],
                })
                step += 1
            return evs

        # 1) 样本不足（< 6 轮） -> INSUFFICIENT_DATA
        comp_small = {"company_id": "s1", "name": "SmallCo", "ceo_conversation_id": "ceo-s1", "workers": {}}
        adv_small = core.recommend_console_model(
            comp_small, events=_make_turns("MODEL_PLACEHOLDER_M532", 4, 0),
            brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertEqual(adv_small["verdict"], core.MODEL_ADVICE_INSUFFICIENT)

        # 2) Neon 轻负载（无真实活状态，仅源码编辑写过 ssh 字样也不误报） -> RECOMMEND_DOWNGRADE_HELIUM
        _write_jsonl(
            os.path.join(self.brain_root, "w-noisy-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Replacement": "ssh root@host docker ps"}}]}],
        )
        comp_light = {
            "company_id": "l1",
            "name": "LightCo",
            "ceo_conversation_id": "ceo-l1",
            "workers": {
                "w1": {
                    "conversation_id": "w-noisy-1",
                    "status": "idle",
                    "mode": "readonly",
                    "rework_round": 0,
                    "dispatched_at": "2026-12-23T10:00:00Z",
                    "accepted_at": "2026-12-23T10:05:00Z",
                }
            },
        }
        adv_light = core.recommend_console_model(
            comp_light, events=_make_turns("MODEL_PLACEHOLDER_M532", 6, 1),
            brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertEqual(adv_light["verdict"], core.MODEL_ADVICE_DOWNGRADE_HELIUM)
        self.assertEqual(adv_light["recommended_model"], "helium-high")
        self.assertFalse(adv_light["metrics"]["has_real_prod_stateful"])
        self.assertEqual(adv_light["metrics"]["peak_concurrency"], 1)
        self.assertTrue(adv_light["natural_breakpoint"])

        # 3) 近 6 轮高并发（4 路）拦截（模拟 project） -> KEEP_CURRENT
        _write_jsonl(
            os.path.join(self.brain_root, "w-ssh-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ssh admin@prod-1 systemctl status app"}}]}],
        )
        comp_prod = {
            "company_id": "prod1",
            "name": "ProdCo",
            "ceo_conversation_id": "ceo-p1",
            "workers": {
                "w1": {"conversation_id": "w-ssh-1", "mode": "write-shared", "status": "working", "dispatched_at": "2026-12-23T10:00:00Z", "updated_at": "2026-12-23T10:30:00Z"},
                "w2": {"conversation_id": "w-other-2", "status": "working", "dispatched_at": "2026-12-23T10:05:00Z", "updated_at": "2026-12-23T10:30:00Z"},
                "w3": {"conversation_id": "w-other-3", "status": "working", "dispatched_at": "2026-12-23T10:10:00Z", "updated_at": "2026-12-23T10:30:00Z"},
                "w4": {"conversation_id": "w-other-4", "status": "working", "dispatched_at": "2026-12-23T10:12:00Z", "updated_at": "2026-12-23T10:30:00Z"},
            },
        }
        adv_prod = core.recommend_console_model(
            comp_prod, events=_make_turns("MODEL_PLACEHOLDER_M532", 6, 0),
            brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertEqual(adv_prod["verdict"], core.MODEL_ADVICE_KEEP)
        self.assertTrue(adv_prod["metrics"]["high_risk_prod_ops"])
        self.assertGreaterEqual(adv_prod["metrics"]["peak_concurrency"], 4)

        # 4) Helium 重负载 / 高纠偏 -> RECOMMEND_UPGRADE_NEON
        adv_up = core.recommend_console_model(
            comp_light, events=_make_turns("MODEL_PLACEHOLDER_M556", 2, 5, corrections=2),
            brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertEqual(adv_up["verdict"], core.MODEL_ADVICE_UPGRADE_NEON)
        self.assertEqual(adv_up["recommended_model"], "neon-high")

    def test_handoff_ceo_model_flag_and_invalid_rejected(self) -> None:
        ceo_orch_cfg = {
            "plan_execute": True,
            "plan_model": "MODEL_PLACEHOLDER_M532",
            "user_agent_spec": {"builtinAgent": {"defaultAgent": {"planExecute": True}}},
            "user_config": {
                "plannerConfig": {
                    "planModel": "MODEL_PLACEHOLDER_M532",
                    "planExecuteConfig": {"executionModel": "MODEL_PLACEHOLDER_M537"},
                    "toolConfig": {"safe": True},
                }
            },
            "workspace_uris": [],
            "project_id": "proj-1",
            "environment_id": "",
        }
        with mock.patch.object(core, "extract_source_execution_config", return_value=ceo_orch_cfg):
            ctl.cmd_init(Namespace(state_dir="", company_id="hc", name="HandoffCo", workspace=self.repo_dir, ceo_id="ceo-hc-1", project_id="", pin=False, json=True))

        # 1) 不传 --model -> 100% 沿用原模型与 planExecute
        with mock.patch.object(core, "extract_source_execution_config", return_value=ceo_orch_cfg), \
             mock.patch.object(core, "normalize_plan_execute_model_enum", side_effect=lambda m, fallback_plan_model="": m), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-hc-2", "via": "StartCascade"}) as mock_keep, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}):
            rc1 = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="hc", summary="交班保留", summary_file=None,
                title="", model=None, dry_run=False, json=True,
            ))
        self.assertEqual(rc1, 0)
        self.assertTrue(mock_keep.call_args.kwargs["plan_execute"])
        self.assertIn("planExecuteConfig", mock_keep.call_args.kwargs["cascade_config"]["plannerConfig"])

        # 2) 显式 --model helium-high -> 剥离 planExecute 构造纯单模型 M556
        buf_sw = []
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=ceo_orch_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-hc-3", "via": "StartCascade"}) as mock_sw, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_sw.append
            rc2 = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="hc", summary="切换 Helium", summary_file=None,
                title="", model="helium-high", dry_run=False, json=True,
            ))
        self.assertEqual(rc2, 0)
        self.assertFalse(mock_sw.call_args.kwargs["plan_execute"])
        cc = mock_sw.call_args.kwargs["cascade_config"]
        self.assertEqual(cc["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M556")
        self.assertNotIn("planExecuteConfig", cc["plannerConfig"])
        self.assertEqual(cc["plannerConfig"]["toolConfig"], {"safe": True})
        res_sw = json.loads("".join(buf_sw))
        self.assertEqual(res_sw["new_model"], "gemini-helium-high")
        self.assertIn("Helium", res_sw["new_model_label"])

        # 3) 非法模型名 -> 直接报错退出且不创建新会话
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "create_conversation_and_send") as mock_bad:
            rc3 = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="hc", summary="非法测试", summary_file=None,
                title="", model="no-such-model-999", dry_run=False, json=True,
            ))
        self.assertEqual(rc3, 1)
        mock_bad.assert_not_called()

    def test_model_advice_cli_and_board_milestone_hint(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="ma", name="AdviceCo", workspace=self.repo_dir, ceo_id="ceo-ma", project_id="", pin=False, json=True))
        # 制造 12 轮常规交互且占用 >= 45%（250k / 500k = 50%）
        evs = []
        for i in range(12):
            evs.append({"step_index": i * 2, "type": "USER_INPUT", "content": f"查看进展 {i}"})
            evs.append({
                "step_index": i * 2 + 1,
                "type": "PLANNER_RESPONSE",
                "model": "MODEL_PLACEHOLDER_M532",
                "input_tokens": 250000,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python console_ctl.py board"}}],
            })
        _write_jsonl(os.path.join(self.brain_root, "ceo-ma", ".system_generated", "logs", "transcript_full.jsonl"), evs)

        # 1) model-advice 文本输出不泄漏内部枚举
        buf_ma = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_ma.append
            rc_ma = ctl.cmd_model_advice(Namespace(state_dir="", company_id="ma", all_companies=False, json=False))
        self.assertEqual(rc_ma, 0)
        txt_ma = "".join(buf_ma)
        self.assertIn("Helium", txt_ma)
        self.assertNotIn("RECOMMEND_DOWNGRADE_HELIUM", txt_ma)

        # 2) board 显示 1 行模型建议 + 全员空闲高占用里程碑提醒
        buf_bd = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_bd.append
            rc_bd = ctl.cmd_board(Namespace(state_dir="", company_id="ma", include_archived=False, json=False))
        self.assertEqual(rc_bd, 0)
        txt_bd = "".join(buf_bd)
        self.assertIn("模型建议=试降Helium", txt_bd)
        self.assertIn("里程碑提醒", txt_bd)

        # 3) evolve 附带 model_advices
        evo = core.analyze_console_evolve(self.brain_root, self.app_data, self.state_dir, mark_reviewed=False)
        self.assertTrue(len(evo["model_advices"]) >= 1)
        self.assertEqual(evo["model_advices"][0]["verdict"], core.MODEL_ADVICE_DOWNGRADE_HELIUM)

    def test_audit_slim_diff_stat_and_full_diff_flag(self) -> None:
        self._init_git_repo()
        # 制造 7 个历史无关已修改文件
        for i in range(7):
            p = os.path.join(self.repo_dir, f"dirty_{i}.txt")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("v1\n")
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add dirty baseline"], cwd=self.repo_dir, check=True, capture_output=True)
        for i in range(7):
            with open(os.path.join(self.repo_dir, f"dirty_{i}.txt"), "w", encoding="utf-8") as fh:
                fh.write("v2-modified\n")

        # 本员工未触碰任何文件 -> 默认 diff_stat 必须为空
        aud_empty = core.run_git_audit(self.repo_dir, touched_files=[])
        self.assertEqual(aud_empty["diff_stat"], "")
        self.assertEqual(len(aud_empty["other_workspace_changes"]), 7)

        # 本员工仅触碰 hello.txt -> 默认 diff_stat 仅含 hello.txt
        hello_p = os.path.join(self.repo_dir, "hello.txt")
        with open(hello_p, "w", encoding="utf-8") as fh:
            fh.write("worker-edit\n")
        aud_slim = core.run_git_audit(self.repo_dir, touched_files=[hello_p], full_diff=False)
        self.assertIn("hello.txt", aud_slim["diff_stat"])
        self.assertNotIn("dirty_0.txt", aud_slim["diff_stat"])

        # full_diff=True -> 展开全仓
        aud_full = core.run_git_audit(self.repo_dir, touched_files=[hello_p], full_diff=True)
        self.assertIn("dirty_0.txt", aud_full["diff_stat"])
        self.assertIn("hello.txt", aud_full["diff_stat"])

        # CLI 折叠前 5 个并提示 --full-diff
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="slm", name="SlimCo", workspace=self.repo_dir, ceo_id="ceo-s", project_id="", pin=False, json=True))
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-slm", "via": "StartCascade"}):
            ctl.cmd_hire(Namespace(
                state_dir="", company_id="slm", worker_id="ws1", role="dev", display_role="研发",
                mode="write-shared", workspace="", branch="", task_title="瘦身", prompt="改 hello", prompt_file=None,
                model=None, model_from_ceo=False, replace=False, json=True,
            ))
        _write_jsonl(os.path.join(self.brain_root, "w-slm", ".system_generated", "logs", "transcript_full.jsonl"), [])
        buf_slim = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_slim.append
            ctl.cmd_audit(Namespace(state_dir="", company_id="slm", worker_id="ws1", accept=False, release_lock=False, full_diff=False, json=False))
        txt_slim = "".join(buf_slim)
        self.assertIn("加 --full-diff 查看全部", txt_slim)
        self.assertNotIn("dirty_6.txt", txt_slim)

    def test_readonly_shell_write_warnings_ignores_python_inline_operators(self) -> None:
        events = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {
                            "CommandLine": "@'\nimport json\ndef fn(x: int) -> bool:\n    return x >= 10\nprint(fn(12))\n'@ | python -"
                        },
                    },
                    {
                        "name": "run_command",
                        "args": {
                            "CommandLine": "python -c \"d = {'a': 1}; ok = (d['a'] >= 1); f = lambda x: x; # a -> b\""
                        },
                    },
                ],
            }
        ]
        self.assertEqual(core.detect_readonly_shell_write_warnings(events, after_step=-1), [])

        real_events = [
            {
                "step_index": 5,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "python -c \"print('ok')\" > leaked.txt"}},
                    {"name": "run_command", "args": {"CommandLine": "@'\nhi\n'@ | Set-Content out.txt"}},
                    {"name": "run_command", "args": {"CommandLine": "cat > target.txt <<'EOF'\nhello\nEOF"}},
                ],
            }
        ]
        warns = core.detect_readonly_shell_write_warnings(real_events, after_step=-1)
        self.assertEqual(len(warns), 3)
        self.assertIn("shell_redirect_write", warns[0]["reasons"])
        self.assertIn("powershell_file_write", warns[1]["reasons"])
        self.assertIn("shell_redirect_write", warns[2]["reasons"])

    def test_check_summary_first_tail_truncation_and_max_chars(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="ck2", name="Check2Co", workspace=self.repo_dir, ceo_id="ceo-c2", project_id="", pin=False, json=True))
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-ck2", "via": "StartCascade"}):
            ctl.cmd_hire(Namespace(
                state_dir="", company_id="ck2", worker_id="w1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="长输出", prompt="干活", prompt_file=None,
                model=None, model_from_ceo=False, replace=False, json=True,
            ))

        st = core.load_state(self.state_dir)
        st["companies"]["ck2"]["workers"]["w1"]["last_report"] = {"status": "done", "summary": "精简回报结论OK"}
        core.save_state(self.state_dir, st)

        long_reply = ("A" * 5000) + "_FINAL_TAIL_MARKER"
        _write_jsonl(
            os.path.join(self.brain_root, "w-ck2", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 2, "type": "PLANNER_RESPONSE", "content": long_reply}],
        )

        # 1) 默认：摘要优先 + 末尾 <= 1200 字 + 含日志路径
        buf_def = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_def.append
            ctl.cmd_check(Namespace(state_dir="", company_id="ck2", worker_id="w1", all=False, full_reply=False, max_chars=0, json=False))
        txt_def = "".join(buf_def)
        self.assertIn("主动回报摘要：精简回报结论OK", txt_def)
        self.assertIn("_FINAL_TAIL_MARKER", txt_def)
        self.assertIn("transcript_full.jsonl", txt_def)

        # 2) --full-reply 上限收敛为 4000 字
        buf_full = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_full.append
            ctl.cmd_check(Namespace(state_dir="", company_id="ck2", worker_id="w1", all=False, full_reply=True, max_chars=0, json=True))
        rep_full = json.loads("".join(buf_full))["latest_reply"]
        self.assertLessEqual(len(rep_full), 4000)
        self.assertTrue(rep_full.endswith("_FINAL_TAIL_MARKER"))

        # 3) --max-chars 6000 显式放开
        buf_max = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_max.append
            ctl.cmd_check(Namespace(state_dir="", company_id="ck2", worker_id="w1", all=False, full_reply=False, max_chars=6000, json=True))
        rep_max = json.loads("".join(buf_max))["latest_reply"]
        self.assertEqual(len(rep_max), len(long_reply))

    def test_daemon_debounce_window_and_urgent_bypass(self) -> None:
        base_dt = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
        base_ts = base_dt.timestamp()
        base_iso = base_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        st = core.empty_state()
        st["active_company_id"] = "db"
        st["companies"]["db"] = {
            "company_id": "db",
            "name": "DebounceCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-db",
            "workers": {
                "w1": {"worker_id": "w1", "display_role": "员工1", "conversation_id": "c-w1", "status": "working", "baseline_step": 0, "dispatched_at": base_iso},
                "w2": {"worker_id": "w2", "display_role": "员工2", "conversation_id": "c-w2", "status": "working", "baseline_step": 0, "dispatched_at": base_iso},
            },
            "pending_events": [
                {"type": "WORKER_DONE", "worker_id": "w1", "display_role": "员工1", "conversation_id": "c-w1", "step": 2, "summary": "done1", "created_at": base_iso, "enqueued_at": base_iso}
            ],
        }
        core.save_state(self.state_dir, st)
        _write_jsonl(
            os.path.join(self.brain_root, "c-w2", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": base_iso, "content": "干活中"}],
        )

        # 1) 仍有 working 员工且未超 45s -> 合并冷却暂缓投递
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}), \
             mock.patch.object(core, "send_message_to_conversation") as mock_send:
            r1 = daemon.run_poll_cycle(self.state_dir, "db", debounce_seconds=45, brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + 20)
        self.assertTrue(r1["debounce_deferred"])
        self.assertFalse(r1["delivered"])
        mock_send.assert_not_called()

        # 2) 超过 45s -> 立即合并投递
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid == "ceo-db" else "RUN_STATE_RUNNING"}}}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as mock_send2:
            r2 = daemon.run_poll_cycle(self.state_dir, "db", debounce_seconds=45, brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + 50)
        self.assertFalse(r2["debounce_deferred"])
        self.assertTrue(r2["delivered"])
        mock_send2.assert_called_once()

        # 3) 紧急事件 WORKER_BLOCKED -> 即使未超 45s 且有在途员工，仍 0 延迟直投
        st2 = core.load_state(self.state_dir)
        st2["companies"]["db"]["pending_events"] = [
            {"type": "WORKER_DONE", "worker_id": "w1", "display_role": "员工1", "conversation_id": "c-w1", "step": 3, "summary": "done", "created_at": base_iso, "enqueued_at": base_iso},
            {"type": "WORKER_BLOCKED", "worker_id": "w3", "display_role": "员工3", "conversation_id": "c-w3", "step": 1, "summary": "blocked", "created_at": base_iso, "enqueued_at": base_iso},
        ]
        core.save_state(self.state_dir, st2)
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid == "ceo-db" else "RUN_STATE_RUNNING"}}}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as mock_send3:
            r3 = daemon.run_poll_cycle(self.state_dir, "db", debounce_seconds=45, brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + 5)
        self.assertTrue(r3["delivered"])
        mock_send3.assert_called_once()

    def test_constraints_empty_template_skipped_in_ticket(self) -> None:
        empty_c = os.path.join(self.tmp.name, "constraints_empty.md")
        with open(empty_c, "w", encoding="utf-8") as fh:
            fh.write(
                "# Demo 全局红线账本\n\n"
                "## 1. 硬性红线（绝不可违背）\n"
                "- 记录所有角色必须遵守的硬性业务约束、接口契约与禁止事项。\n\n"
                "## 2. 保留约束与已定结论（严禁矫枉过正）\n"
                "- 调整策略时不得擅自丢弃已确定的目标与范围。\n\n"
                "## 3. 已踩坑与证伪路径（严禁重蹈覆辙）\n"
                "- 员工轮岗或控制台交班时自动继承本账本。\n"
            )
        t_empty = ctl._build_worker_ticket("c1", "Demo", "w1", "研发", "readonly", self.repo_dir, "测试", "内容", empty_c)
        self.assertNotIn("全局红线账本", t_empty)

        real_c = os.path.join(self.tmp.name, "constraints_real.md")
        with open(real_c, "w", encoding="utf-8") as fh:
            fh.write("# Demo 全局红线账本\n\n- 严禁修改线上数据库 schema。\n")
        t_real = ctl._build_worker_ticket("c1", "Demo", "w1", "研发", "readonly", self.repo_dir, "测试", "内容", real_c)
        self.assertIn("全局红线账本", t_real)

    def test_rules_and_docs_no_short_schedule_and_model_advice(self) -> None:
        agents_path = os.path.join(PLUGIN_ROOT, "rules", "AGENTS.md")
        skill_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "SKILL.md")
        templates_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "references", "templates.md")

        for path in (agents_path, skill_path):
            with open(path, "r", encoding="utf-8") as fh:
                txt = fh.read()
            self.assertIn("schedule", txt, path)
            self.assertIn("120s", txt, path)
            self.assertIn("model-advice", txt, path)
            self.assertIn("--model", txt, path)

        with open(templates_path, "r", encoding="utf-8") as fh:
            tmpl = fh.read()
        self.assertIn("Helium", tmpl)
        self.assertIn("Neon", tmpl)
        self.assertIn("双向升降级", tmpl)

    def test_recommend_sliding_window_6_turns_front_heavy_and_front_light(self) -> None:
        base_dt = datetime(2026, 12, 24, 9, 0, 0, tzinfo=timezone.utc)

        def _turn(idx: int, model: str, is_complex: bool, text: str = ""):
            ts = (base_dt + timedelta(minutes=idx * 5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            content = text or (f"重构架构并发隔离方案 {idx}" if is_complex else f"查看第 {idx} 项进度")
            cmd = "python console_ctl.py hire --worker-id w1" if is_complex else "python console_ctl.py check --all"
            return [
                {"step_index": idx * 2, "type": "USER_INPUT", "created_at": ts, "content": content},
                {
                    "step_index": idx * 2 + 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": ts,
                    "model": model,
                    "input_tokens": 120000,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": cmd}}],
                },
            ]

        # 1) 前 10 轮复杂 + 最近 6 轮平稳（历史高并发员工已结束于窗口外） -> 立刻推荐降级 Helium
        evs_front_heavy = []
        for i in range(10):
            evs_front_heavy.extend(_turn(i, "MODEL_PLACEHOLDER_M532", True, text=f"不对，重构架构设计 {i}"))
        for i in range(10, 16):
            evs_front_heavy.extend(_turn(i, "MODEL_PLACEHOLDER_M532", False))

        comp_fh = {
            "company_id": "fh",
            "name": "FrontHeavyCo",
            "ceo_conversation_id": "ceo-fh",
            "workers": {
                "old-1": {"status": "idle", "dispatched_at": "2026-12-24T09:05:00Z", "accepted_at": "2026-12-24T09:20:00Z"},
                "old-2": {"status": "idle", "dispatched_at": "2026-12-24T09:05:00Z", "accepted_at": "2026-12-24T09:20:00Z"},
                "old-3": {"status": "idle", "dispatched_at": "2026-12-24T09:05:00Z", "accepted_at": "2026-12-24T09:20:00Z"},
            },
        }
        adv_fh = core.recommend_console_model(
            comp_fh, events=evs_front_heavy, brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertEqual(adv_fh["verdict"], core.MODEL_ADVICE_DOWNGRADE_HELIUM)
        self.assertEqual(adv_fh["metrics"]["window_size"], 6)
        self.assertEqual(adv_fh["metrics"]["user_corrections"], 0)
        self.assertEqual(adv_fh["metrics"]["peak_concurrency"], 0)

        # 2) 前 10 轮平稳 + 最近 6 轮转重（3 路并发 / 复杂） -> 立刻推荐升级 Neon
        evs_front_light = []
        for i in range(10):
            evs_front_light.extend(_turn(i, "MODEL_PLACEHOLDER_M556", False))
        for i in range(10, 16):
            evs_front_light.extend(_turn(i, "MODEL_PLACEHOLDER_M556", i >= 12))

        comp_fl = {
            "company_id": "fl",
            "name": "FrontLightCo",
            "ceo_conversation_id": "ceo-fl",
            "workers": {
                "cur-1": {"status": "working", "dispatched_at": "2026-12-24T09:55:00Z", "updated_at": "2026-12-24T10:15:00Z"},
                "cur-2": {"status": "working", "dispatched_at": "2026-12-24T09:56:00Z", "updated_at": "2026-12-24T10:15:00Z"},
                "cur-3": {"status": "working", "dispatched_at": "2026-12-24T09:57:00Z", "updated_at": "2026-12-24T10:15:00Z"},
            },
        }
        adv_fl = core.recommend_console_model(
            comp_fl, events=evs_front_light, brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertEqual(adv_fl["verdict"], core.MODEL_ADVICE_UPGRADE_NEON)
        self.assertEqual(adv_fl["metrics"]["peak_concurrency"], 3)

    def test_recommend_readonly_ssh_allowed_vs_high_risk_write_blocked(self) -> None:
        evs_neon = []
        for i in range(6):
            evs_neon.append({"step_index": i * 2, "type": "USER_INPUT", "content": f"例行检查 {i}"})
            evs_neon.append({
                "step_index": i * 2 + 1,
                "type": "PLANNER_RESPONSE",
                "model": "MODEL_PLACEHOLDER_M532",
                "input_tokens": 100000,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python console_ctl.py check --all"}}],
            })
        _write_jsonl(
            os.path.join(self.brain_root, "w-ro-ssh", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ssh admin@ro-host uptime"}}]}],
        )

        # 1) 并发 2 路 + 只读例行 ssh -> 不误拦截降级 Helium
        comp_ro = {
            "company_id": "ro-ops",
            "name": "ReadonlyOps",
            "ceo_conversation_id": "ceo-ro",
            "workers": {
                "r1": {"conversation_id": "w-ro-ssh", "mode": "readonly", "status": "idle", "dispatched_at": "2026-12-24T10:00:00Z", "accepted_at": "2026-12-24T10:10:00Z"},
                "r2": {"conversation_id": "w-ro-2", "mode": "readonly", "status": "idle", "dispatched_at": "2026-12-24T10:02:00Z", "accepted_at": "2026-12-24T10:10:00Z"},
            },
        }
        adv_ro = core.recommend_console_model(
            comp_ro, events=evs_neon, brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertEqual(adv_ro["verdict"], core.MODEL_ADVICE_DOWNGRADE_HELIUM)
        self.assertFalse(adv_ro["metrics"]["high_risk_prod_ops"])
        self.assertEqual(adv_ro["metrics"]["readonly_stateful_worker_count"], 1)

        # 2) write-shared 写员工 + 真实 ssh + 返工 2 轮 -> 高危多线写运维拦截降级
        comp_wr = {
            "company_id": "wr-ops",
            "name": "WriteOps",
            "ceo_conversation_id": "ceo-wr",
            "workers": {
                "d1": {"conversation_id": "w-ro-ssh", "mode": "write-shared", "status": "working", "rework_round": 2, "dispatched_at": "2026-12-24T10:00:00Z", "updated_at": "2026-12-24T10:20:00Z"},
                "d2": {"conversation_id": "w-wr-2", "mode": "readonly", "status": "working", "dispatched_at": "2026-12-24T10:02:00Z", "updated_at": "2026-12-24T10:20:00Z"},
            },
        }
        adv_wr = core.recommend_console_model(
            comp_wr, events=evs_neon, brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertEqual(adv_wr["verdict"], core.MODEL_ADVICE_KEEP)
        self.assertTrue(adv_wr["metrics"]["high_risk_prod_ops"])

    def test_model_advice_dismiss_cooldown_6_turns_preserves_upgrade(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="cd", name="CooldownCo", workspace=self.repo_dir, ceo_id="ceo-cd", project_id="", pin=False, json=True))

        def _write_turns(model: str, n: int, complex_tail: bool = False):
            evs = []
            for i in range(n):
                is_c = complex_tail and i >= n - 4
                evs.append({"step_index": i * 2, "type": "USER_INPUT", "content": ("重构架构并发方案" if is_c else f"查进度 {i}")})
                evs.append({
                    "step_index": i * 2 + 1,
                    "type": "PLANNER_RESPONSE",
                    "model": model,
                    "input_tokens": 200000,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": ("python console_ctl.py hire --worker-id w" if is_c else "python console_ctl.py board")}}],
                })
            _write_jsonl(os.path.join(self.brain_root, "ceo-cd", ".system_generated", "logs", "transcript_full.jsonl"), evs)

        _write_turns("MODEL_PLACEHOLDER_M532", 6)

        # 1) 执行 model-advice --dismiss 记录拒绝在第 6 轮
        buf_dis = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_dis.append
            rc = ctl.cmd_model_advice(Namespace(state_dir="", company_id="cd", all_companies=False, dismiss=True, json=True))
        self.assertEqual(rc, 0)
        res_dis = json.loads("".join(buf_dis))
        self.assertTrue(res_dis["suppressed_by_cooldown"])
        self.assertEqual(res_dis["cooldown_remaining_turns"], 6)

        # 2) 第 8 轮（仅过 2 轮 < 6）：board 静默不刷降级建议
        _write_turns("MODEL_PLACEHOLDER_M532", 8)
        buf_bd1 = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_bd1.append
            ctl.cmd_board(Namespace(state_dir="", company_id="cd", include_archived=False, json=False))
        self.assertNotIn("模型建议=试降Helium", "".join(buf_bd1))

        # 3) 即使仍在冷却窗口内，若转为 Helium 重负载需要升级 Neon -> 升级告警永不被屏蔽！
        _write_turns("MODEL_PLACEHOLDER_M556", 8, complex_tail=True)
        buf_bd_up = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_bd_up.append
            ctl.cmd_board(Namespace(state_dir="", company_id="cd", include_archived=False, json=False))
        self.assertIn("模型建议=建议升Neon", "".join(buf_bd_up))

        # 4) 推进到第 12 轮（距 dismiss 恰好 6 轮）：Neon 降级提示恢复
        _write_turns("MODEL_PLACEHOLDER_M532", 12)
        buf_bd2 = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_bd2.append
            ctl.cmd_board(Namespace(state_dir="", company_id="cd", include_archived=False, json=False))
        self.assertIn("模型建议=试降Helium", "".join(buf_bd2))

    def test_handoff_ceo_model_recommended_and_apply_advice(self) -> None:
        ceo_neon_cfg = {
            "plan_execute": False,
            "plan_model": "MODEL_PLACEHOLDER_M532",
            "user_agent_spec": {"surface": "AGENT_SURFACE_HUB"},
            "user_config": {"plannerConfig": {"planModel": "MODEL_PLACEHOLDER_M532"}},
            "workspace_uris": [],
            "project_id": "proj-1",
            "environment_id": "",
        }
        with mock.patch.object(core, "extract_source_execution_config", return_value=ceo_neon_cfg):
            ctl.cmd_init(Namespace(state_dir="", company_id="rec", name="RecCo", workspace=self.repo_dir, ceo_id="ceo-rec-1", project_id="", pin=False, json=True))

        # 1) 样本不足（无建议） -> --model recommended 安全维持原控制台模型，不报错中断交班
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-rec-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 0, "type": "USER_INPUT", "content": "hi"}],
        )
        buf_keep = []
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=ceo_neon_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-rec-2", "via": "StartCascade"}) as mock_keep, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_keep.append
            rc_keep = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="rec", summary="无建议交班", summary_file=None,
                title="", model="recommended", apply_advice=False, dry_run=False, json=True,
            ))
        self.assertEqual(rc_keep, 0)
        res_keep = json.loads("".join(buf_keep))
        self.assertFalse(res_keep["recommended_model_applied"])
        self.assertEqual(mock_keep.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")

        # 2) 近 6 轮平稳 Neon -> --apply-advice 自动切换至 Gemini Helium (High)
        evs_down = []
        for i in range(6):
            evs_down.append({"step_index": i * 2, "type": "USER_INPUT", "content": f"查看进展 {i}"})
            evs_down.append({
                "step_index": i * 2 + 1,
                "type": "PLANNER_RESPONSE",
                "model": "MODEL_PLACEHOLDER_M532",
                "input_tokens": 180000,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python console_ctl.py check --all"}}],
            })
        _write_jsonl(os.path.join(self.brain_root, "ceo-rec-2", ".system_generated", "logs", "transcript_full.jsonl"), evs_down)

        buf_down = []
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=ceo_neon_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-rec-3", "via": "StartCascade"}) as mock_down, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_down.append
            rc_down = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="rec", summary="按建议降级", summary_file=None,
                title="", model=None, apply_advice=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc_down, 0)
        res_down = json.loads("".join(buf_down))
        self.assertTrue(res_down["recommended_model_applied"])
        self.assertEqual(res_down["new_model"], "gemini-helium-high")
        self.assertEqual(mock_down.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M556")

    def test_cpu_throttle_guard_injected_without_duplication(self) -> None:
        required_tokens = (
            "BelowNormal",
            "OMP_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "MKL_NUM_THREADS",
            "NUMEXPR_NUM_THREADS",
            "OPENCV_FOR_THREADS_NUM",
            "ORT_NUM_THREADS",
            "nice -n 10",
        )
        # 1) _build_worker_ticket 首派/续派精简注入，且 body 已含约束时不重复注入
        t_first = ctl._build_worker_ticket("c1", "Demo", "w1", "研发", "readonly", self.repo_dir, "首派", "实现功能", "", is_followup=False)
        for tok in required_tokens:
            self.assertIn(tok, t_first)
        self.assertEqual(t_first.count("BelowNormal"), 1)
        self.assertIn("PriorityClass='BelowNormal'", t_first)

        t_follow = ctl._build_worker_ticket("c1", "Demo", "w1", "研发", "readonly", self.repo_dir, "续派", "继续优化", "", is_followup=True)
        for tok in required_tokens:
            self.assertIn(tok, t_follow)
        self.assertEqual(t_follow.count("BelowNormal"), 1)
        self.assertLess(len(t_follow), len(t_first))

        # 已有约束的正文不重复注入
        existing_body = "已约定 BelowNormal 与 OMP_NUM_THREADS=4。"
        t_dedup = ctl._build_worker_ticket("c1", "Demo", "w1", "研发", "readonly", self.repo_dir, "去重", existing_body, "", is_followup=True)
        self.assertEqual(t_dedup.count("BelowNormal"), 1)
        self.assertEqual(t_dedup.count("OMP_NUM_THREADS"), 1)
        self.assertNotIn("前台防卡顿礼让", t_dedup)

        # 2) 端到端验证 hire / dispatch / rotate-worker 三处拼装的工单正文均带礼让约束且不重复
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="cpu", name="CpuCo", workspace=self.repo_dir, ceo_id="ceo-cpu", project_id="", pin=False, json=True))

        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-cpu-1", "via": "StartCascade"}) as mock_hire:
            rc_h = ctl.cmd_hire(Namespace(
                state_dir="", company_id="cpu", worker_id="dev-cpu", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="开发", prompt="做回归测试",
                prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc_h, 0)
        hire_prompt = mock_hire.call_args.kwargs["prompt_text"]
        self.assertIn("BelowNormal", hire_prompt)
        self.assertIn("OMP_NUM_THREADS", hire_prompt)
        self.assertEqual(hire_prompt.count("BelowNormal"), 1)

        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as mock_disp:
            rc_d = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="cpu", worker_id="dev-cpu", task_title="续派压测",
                prompt="跑一次压测", prompt_file=None, model=None, rework=False, force=False, json=True,
            ))
        self.assertEqual(rc_d, 0)
        disp_prompt = mock_disp.call_args.args[1]
        self.assertIn("BelowNormal", disp_prompt)
        self.assertIn("OMP_NUM_THREADS", disp_prompt)
        self.assertEqual(disp_prompt.count("BelowNormal"), 1)

        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-cpu-2", "via": "StartCascade"}) as mock_rot, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}):
            rc_r = ctl.cmd_rotate_worker(Namespace(
                state_dir="", company_id="cpu", worker_id="dev-cpu", task_title="接力压测",
                handoff="接力执行剩余用例", handoff_file=None, model=None, archive_old=True, json=True,
            ))
        self.assertEqual(rc_r, 0)
        rot_prompt = mock_rot.call_args.kwargs["prompt_text"]
        self.assertIn("BelowNormal", rot_prompt)
        self.assertIn("OMP_NUM_THREADS", rot_prompt)
        self.assertEqual(rot_prompt.count("BelowNormal"), 1)

        # 3) 文档中应包含重型压测错峰提醒
        skill_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "SKILL.md")
        templates_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "references", "templates.md")
        with open(skill_path, "r", encoding="utf-8") as fh:
            self.assertIn("错峰", fh.read())
        with open(templates_path, "r", encoding="utf-8") as fh:
            self.assertIn("错峰", fh.read())

    def test_mark_conversation_read_timestamp_and_merge(self) -> None:
        fixed_now = datetime(2026, 12, 24, 11, 10, 0, 123000, tzinfo=timezone.utc)
        # 1) lastModifiedTime 早于 now -> 取 now
        ts_now = core.compute_last_user_view_time("2026-12-24T11:08:15.201732300Z", now_dt=fixed_now)
        self.assertEqual(ts_now, "2026-12-24T11:10:00.123Z")
        # 2) lastModifiedTime 晚于 now -> 取 lastModifiedTime + 1s（兼容纳秒精度）
        ts_future = core.compute_last_user_view_time("2026-12-24T11:10:05.987654321Z", now_dt=fixed_now)
        self.assertEqual(ts_future, "2026-12-24T11:10:06.987Z")
        # 3) 缺失或非法时间 -> 取 now
        self.assertEqual(core.compute_last_user_view_time("", now_dt=fixed_now), "2026-12-24T11:10:00.123Z")
        self.assertEqual(core.compute_last_user_view_time("not-a-timestamp", now_dt=fixed_now), "2026-12-24T11:10:00.123Z")

        # 4) mark_conversation_read 透传 mergeAnnotations=True 并设置 lastUserViewTime + markedAsUnread=False
        captured = {}

        def _fake_ls(method: str, body: dict, timeout: int = 10):
            captured["method"] = method
            captured["body"] = body
            return {}

        with mock.patch.object(core, "call_language_server_service", side_effect=_fake_ls):
            res = core.mark_conversation_read(
                "conv-read-1",
                last_modified_time="2026-12-24T11:10:05.500000000Z",
                now_dt=fixed_now,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(captured["method"], "UpdateConversationAnnotations")
        self.assertEqual(captured["body"]["cascadeId"], "conv-read-1")
        self.assertTrue(captured["body"]["mergeAnnotations"])
        self.assertEqual(
            captured["body"]["annotations"],
            {"lastUserViewTime": "2026-12-24T11:10:06.500Z", "markedAsUnread": False},
        )

        # 5) RPC 报错或异常时温和降级不崩溃
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "HTTP 500"}):
            res_err = core.mark_conversation_read("conv-read-1", now_dt=fixed_now)
        self.assertFalse(res_err["ok"])
        self.assertIn("HTTP 500", res_err["error"])

        with mock.patch.object(core, "call_language_server_service", side_effect=RuntimeError("boom")):
            res_exc = core.mark_conversation_read("conv-read-1", now_dt=fixed_now)
        self.assertFalse(res_exc["ok"])
        self.assertIn("boom", res_exc["error"])

        # 6) extract_trajectory_unread_info 纳秒级比较与边界
        info_ns = core.extract_trajectory_unread_info({
            "status": "CASCADE_RUN_STATUS_IDLE",
            "lastModifiedTime": "2026-12-24T11:08:15.201732300Z",
            "annotations": {"lastUserViewTime": "2026-12-24T11:08:15.201Z"},
        })
        self.assertTrue(info_ns["is_idle"])
        self.assertTrue(info_ns["needs_mark_read"])

        info_missing = core.extract_trajectory_unread_info({
            "status": "CASCADE_RUN_STATUS_IDLE",
            "lastModifiedTime": "2026-12-24T11:08:15.201Z",
            "annotations": {},
        })
        self.assertTrue(info_missing["needs_mark_read"])

        info_flag = core.extract_trajectory_unread_info({
            "status": "CASCADE_RUN_STATUS_IDLE",
            "lastModifiedTime": "2026-12-24T11:08:15.201Z",
            "annotations": {"lastUserViewTime": "2026-12-24T11:09:00.000Z", "markedAsUnread": True},
        })
        self.assertTrue(info_flag["needs_mark_read"])
        self.assertTrue(info_flag["marked_as_unread"])

        info_done = core.extract_trajectory_unread_info({
            "status": "CASCADE_RUN_STATUS_IDLE",
            "lastModifiedTime": "2026-12-24T11:08:15.201Z",
            "annotations": {"lastUserViewTime": "2026-12-24T11:08:16.201Z", "markedAsUnread": False},
        })
        self.assertFalse(info_done["needs_mark_read"])

        info_running = core.extract_trajectory_unread_info({
            "status": "CASCADE_RUN_STATUS_RUNNING",
            "lastModifiedTime": "2026-12-24T11:08:15.201Z",
            "annotations": {},
        })
        self.assertFalse(info_running["is_idle"])

    def test_audit_accept_marks_read_and_skips_blocked_or_running(self) -> None:
        self._init_git_repo()
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(
                state_dir="", company_id="ur", name="UnreadCo", workspace=self.repo_dir,
                ceo_id="ceo-ur", project_id="", pin=False, json=True,
            ))

        def _seed_worker(wid: str, cid: str, status: str, **extra) -> None:
            def _mut(st: dict) -> None:
                st["companies"]["ur"]["workers"][wid] = {
                    "worker_id": wid,
                    "role": "dev",
                    "display_role": "研发",
                    "mode": "readonly",
                    "repo_dir": self.repo_dir,
                    "work_dir": self.repo_dir,
                    "conversation_id": cid,
                    "generation": 1,
                    "history": [],
                    "title": wid,
                    "task_title": wid,
                    "status": status,
                    "baseline_step": -1,
                    "dispatched_at": "2026-12-24T10:00:00Z",
                    "rework_round": 0,
                    **extra,
                }
            core.update_state(self.state_dir, _mut)

        _seed_worker("w-ok", "c-ok", "review")
        _seed_worker("w-run", "c-run", "review")
        _seed_worker("w-blk", "c-blk", "blocked", blocked_at_step=3, last_diagnosis="STALLED_OR_BLOCKED")
        _seed_worker("w-fail", "c-fail", "review")

        summaries = {
            "c-ok": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:00:00.123Z", "annotations": {}},
            "c-run": {"status": "CASCADE_RUN_STATUS_RUNNING", "lastModifiedTime": "2026-12-24T11:00:00.123Z", "annotations": {}},
            "c-blk": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:00:00.123Z", "annotations": {}},
            "c-fail": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:05:00.000Z", "annotations": {}},
        }

        # 1) 空闲无阻塞员工自动消蓝点并写入元数据 + 输出提示
        buf_ok = []
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True, "last_user_view_time": "2026-12-24T11:00:01.123Z"}) as mock_mr, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_ok.append
            rc = ctl.cmd_audit(Namespace(state_dir="", company_id="ur", worker_id="w-ok", accept=True, release_lock=False, json=False))
        self.assertEqual(rc, 0)
        self.assertIn("已自动标为已读", "".join(buf_ok))
        mock_mr.assert_called_once_with("c-ok", last_modified_time="2026-12-24T11:00:00.123Z")
        w_ok = core.load_state(self.state_dir)["companies"]["ur"]["workers"]["w-ok"]
        self.assertEqual(w_ok["status"], "idle")
        self.assertTrue(w_ok.get("last_marked_read_at"))
        self.assertEqual(w_ok.get("last_marked_read_modified_time"), "2026-12-24T11:00:00.123Z")

        # 2) 运行中员工绝不消蓝点
        buf_run = []
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read") as mock_mr_run, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_run.append
            rc_run = ctl.cmd_audit(Namespace(state_dir="", company_id="ur", worker_id="w-run", accept=True, release_lock=False, json=True))
        self.assertEqual(rc_run, 0)
        res_run = json.loads("".join(buf_run))
        self.assertFalse(res_run["marked_read"])
        mock_mr_run.assert_not_called()

        # 3) blocked 员工绝不消蓝点
        buf_blk = []
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read") as mock_mr_blk, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_blk.append
            rc_blk = ctl.cmd_audit(Namespace(state_dir="", company_id="ur", worker_id="w-blk", accept=True, release_lock=False, json=True))
        self.assertEqual(rc_blk, 0)
        res_blk = json.loads("".join(buf_blk))
        self.assertFalse(res_blk["marked_read"])
        mock_mr_blk.assert_not_called()

        # 4) mark_conversation_read 失败不崩 audit --accept
        buf_fail = []
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": False, "error": "network down"}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_fail.append
            rc_fail = ctl.cmd_audit(Namespace(state_dir="", company_id="ur", worker_id="w-fail", accept=True, release_lock=False, json=True))
        self.assertEqual(rc_fail, 0)
        res_fail = json.loads("".join(buf_fail))
        self.assertTrue(res_fail["accepted"])
        self.assertFalse(res_fail["marked_read"])
        self.assertEqual(core.load_state(self.state_dir)["companies"]["ur"]["workers"]["w-fail"]["status"], "idle")

    def test_daemon_auto_clears_idle_trailing_unread_idempotently(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "dm-ur"
        state["companies"]["dm-ur"] = {
            "company_id": "dm-ur",
            "name": "DaemonUnread",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-dm-ur",
            "workers": {
                "w-idle": {
                    "worker_id": "w-idle",
                    "display_role": "研发",
                    "conversation_id": "c-idle",
                    "status": "idle",
                    "dispatched_at": "2026-12-24T10:00:00Z",
                    "last_marked_read_modified_time": "2026-12-24T11:00:00.000Z",
                },
                "w-arch": {
                    "worker_id": "w-arch",
                    "display_role": "调研",
                    "conversation_id": "c-arch",
                    "status": "archived",
                    "dispatched_at": "2026-12-24T10:00:00Z",
                },
                "w-work": {
                    "worker_id": "w-work",
                    "display_role": "在途",
                    "conversation_id": "c-work",
                    "status": "working",
                    "baseline_step": 0,
                    "dispatched_at": "2026-12-24T11:00:00Z",
                },
                "w-rev": {
                    "worker_id": "w-rev",
                    "display_role": "待验",
                    "conversation_id": "c-rev",
                    "status": "review",
                    "dispatched_at": "2026-12-24T10:00:00Z",
                },
                "w-blk": {
                    "worker_id": "w-blk",
                    "display_role": "阻塞",
                    "conversation_id": "c-blk",
                    "status": "blocked",
                    "baseline_step": 0,
                    "blocked_at_step": 1,
                    "last_diagnosis": "STALLED_OR_BLOCKED",
                    "dispatched_at": "2026-12-24T10:00:00Z",
                },
                "w-idle-blk": {
                    "worker_id": "w-idle-blk",
                    "display_role": "残留阻塞",
                    "conversation_id": "c-idle-blk",
                    "status": "idle",
                    "last_diagnosis": "STARTUP_ERROR",
                    "dispatched_at": "2026-12-24T10:00:00Z",
                },
                "w-idle-run": {
                    "worker_id": "w-idle-run",
                    "display_role": "真实运行中",
                    "conversation_id": "c-idle-run",
                    "status": "idle",
                    "dispatched_at": "2026-12-24T10:00:00Z",
                },
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        summaries_round1 = {
            # 已验收员工吐了新尾句 T2 > view > T1
            "c-idle": {
                "status": "CASCADE_RUN_STATUS_IDLE",
                "lastModifiedTime": "2026-12-24T11:02:00.500Z",
                "annotations": {"lastUserViewTime": "2026-12-24T11:00:01.000Z"},
            },
            # 已归档员工缺失 lastUserViewTime
            "c-arch": {
                "status": "CASCADE_RUN_STATUS_IDLE",
                "lastModifiedTime": "2026-12-24T10:30:00.000Z",
                "annotations": {},
            },
            # 以下均不得被消蓝点
            "c-work": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:05:00.000Z", "annotations": {}},
            "c-rev": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:05:00.000Z", "annotations": {}},
            "c-blk": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:05:00.000Z", "annotations": {}},
            "c-idle-blk": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:05:00.000Z", "annotations": {}},
            "c-idle-run": {"status": "CASCADE_RUN_STATUS_RUNNING", "lastModifiedTime": "2026-12-24T11:05:00.000Z", "annotations": {}},
        }

        now_ts = datetime(2026, 12, 24, 11, 10, 0, tzinfo=timezone.utc).timestamp()
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries_round1}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True, "last_user_view_time": "2026-12-24T11:02:01.500Z"}) as mock_mr:
            r1 = daemon.run_poll_cycle(self.state_dir, "dm-ur", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts)

        self.assertTrue(r1["ok"])
        self.assertEqual(r1["marked_read_count"], 1)
        called_ids = {c.args[0] for c in mock_mr.call_args_list}
        self.assertEqual(called_ids, {"c-idle"})
        self.assertEqual(r1["rpc_fatal_error"], "")

        # 第 2 轮：即使服务端回显尚未刷新，因 last_marked_read_modified_time 相同，必须严格幂等不再刷 RPC
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries_round1}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as mock_mr2:
            r2 = daemon.run_poll_cycle(self.state_dir, "dm-ur", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts)
        self.assertEqual(r2["marked_read_count"], 0)
        mock_mr2.assert_not_called()

        # 第 3 轮：c-idle 又吐了更新尾句 T3，精准补消一次
        summaries_round3 = dict(summaries_round1)
        summaries_round3["c-idle"] = {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "lastModifiedTime": "2026-12-24T11:03:00.000Z",
            "annotations": {"lastUserViewTime": "2026-12-24T11:02:01.500Z"},
        }
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries_round3}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as mock_mr3:
            r3 = daemon.run_poll_cycle(self.state_dir, "dm-ur", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts)
        self.assertEqual(r3["marked_read_count"], 1)
        mock_mr3.assert_called_once_with("c-idle", last_modified_time="2026-12-24T11:03:00.000Z")

    def test_clear_unread_command_filtering_and_idempotency(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(
                state_dir="", company_id="cu", name="ClearUnreadCo", workspace=self.repo_dir,
                ceo_id="ceo-cu", project_id="", pin=False, json=True,
            ))

        def _seed(st: dict) -> None:
            st["companies"]["cu"]["workers"] = {
                "w-idle-unread": {
                    "worker_id": "w-idle-unread",
                    "conversation_id": "cu-1",
                    "status": "idle",
                    "history": [{"generation": 1, "conversation_id": "cu-1-old"}],
                },
                "w-idle-read": {
                    "worker_id": "w-idle-read",
                    "conversation_id": "cu-2",
                    "status": "idle",
                },
                "w-arch-unread": {
                    "worker_id": "w-arch-unread",
                    "conversation_id": "cu-3",
                    "status": "archived",
                },
                "w-working": {
                    "worker_id": "w-working",
                    "conversation_id": "cu-4",
                    "status": "working",
                },
                "w-blocked": {
                    "worker_id": "w-blocked",
                    "conversation_id": "cu-5",
                    "status": "blocked",
                    "blocked_at_step": 2,
                },
                "w-idle-running": {
                    "worker_id": "w-idle-running",
                    "conversation_id": "cu-6",
                    "status": "idle",
                },
            }

        core.update_state(self.state_dir, _seed)

        summaries = {
            "cu-1": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:00:00.000Z", "annotations": {}},
            "cu-1-old": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T09:00:00.000Z", "annotations": {}},
            "cu-2": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:00:00.000Z", "annotations": {"lastUserViewTime": "2026-12-24T11:00:05.000Z"}},
            "cu-3": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T10:00:00.000Z", "annotations": {"markedAsUnread": True, "lastUserViewTime": "2026-12-24T10:01:00.000Z"}},
            "cu-4": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:00:00.000Z", "annotations": {}},
            "cu-5": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:00:00.000Z", "annotations": {}},
            "cu-6": {"status": "CASCADE_RUN_STATUS_RUNNING", "lastModifiedTime": "2026-12-24T11:00:00.000Z", "annotations": {}},
        }

        buf = []
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True, "last_user_view_time": "2026-12-24T11:01:00.000Z"}) as mock_mr, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_clear_unread(Namespace(state_dir="", company_id="cu", worker_id="", all=True, json=True))
        self.assertEqual(rc, 0)
        res = json.loads("".join(buf))
        self.assertEqual(res["cleared_count"], 3)
        self.assertEqual(res["already_read_count"], 1)
        self.assertEqual(res["skipped_count"], 3)
        cleared_cids = {x["conversation_id"] for x in res["cleared"]}
        self.assertEqual(cleared_cids, {"cu-1", "cu-1-old", "cu-3"})
        self.assertEqual(mock_mr.call_count, 3)

        # 按单员工清理指定 w-idle-read（已读 -> 0 清理）
        buf_single = []
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read") as mock_mr_s, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_single.append
            rc_s = ctl.cmd_clear_unread(Namespace(state_dir="", company_id="cu", worker_id="w-idle-read", all=False, json=True))
        self.assertEqual(rc_s, 0)
        res_s = json.loads("".join(buf_single))
        self.assertEqual(res_s["cleared_count"], 0)
        self.assertEqual(res_s["already_read_count"], 1)
        mock_mr_s.assert_not_called()

    def test_archive_and_rotate_worker_mark_read(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(
                state_dir="", company_id="ar", name="ArchRotCo", workspace=self.repo_dir,
                ceo_id="ceo-ar", project_id="", pin=False, json=True,
            ))

        def _seed(st: dict) -> None:
            st["companies"]["ar"]["workers"] = {
                "w-arch": {
                    "worker_id": "w-arch",
                    "role": "dev",
                    "display_role": "研发",
                    "mode": "readonly",
                    "repo_dir": self.repo_dir,
                    "work_dir": self.repo_dir,
                    "conversation_id": "ar-c1",
                    "generation": 1,
                    "status": "idle",
                },
                "w-arch-blk": {
                    "worker_id": "w-arch-blk",
                    "role": "dev",
                    "display_role": "阻塞研发",
                    "mode": "readonly",
                    "repo_dir": self.repo_dir,
                    "work_dir": self.repo_dir,
                    "conversation_id": "ar-c-blk",
                    "generation": 1,
                    "status": "blocked",
                    "blocked_at_step": 1,
                },
                "w-rot": {
                    "worker_id": "w-rot",
                    "role": "dev",
                    "display_role": "轮岗研发",
                    "mode": "readonly",
                    "repo_dir": self.repo_dir,
                    "work_dir": self.repo_dir,
                    "conversation_id": "ar-c2",
                    "generation": 1,
                    "status": "idle",
                },
            }

        core.update_state(self.state_dir, _seed)

        summaries = {
            "ar-c1": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:00:00.000Z", "annotations": {}},
            "ar-c-blk": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:00:00.000Z", "annotations": {}},
            "ar-c2": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:01:00.000Z", "annotations": {}},
        }

        # 1) archive-worker 空闲员工自动消蓝点并落账
        with mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True, "last_user_view_time": "2026-12-24T11:00:01.000Z"}) as mock_mr_a:
            rc_a = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="ar", worker_id="w-arch", json=True))
        self.assertEqual(rc_a, 0)
        mock_mr_a.assert_called_once_with("ar-c1", last_modified_time="2026-12-24T11:00:00.000Z")
        w_a = core.load_state(self.state_dir)["companies"]["ar"]["workers"]["w-arch"]
        self.assertEqual(w_a["status"], "archived")
        self.assertEqual(w_a.get("last_marked_read_modified_time"), "2026-12-24T11:00:00.000Z")

        # 2) archive-worker blocked 员工默认被状态门禁拦截；加 force=True 可强制归档但绝不误消蓝点
        with mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_upd_blk, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read") as mock_mr_ab:
            rc_ab_blocked = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="ar", worker_id="w-arch-blk", force=False, json=True))
        self.assertEqual(rc_ab_blocked, 1)
        mock_upd_blk.assert_not_called()
        mock_mr_ab.assert_not_called()
        self.assertEqual(core.load_state(self.state_dir)["companies"]["ar"]["workers"]["w-arch-blk"]["status"], "blocked")

        with mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read") as mock_mr_ab:
            rc_ab = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="ar", worker_id="w-arch-blk", force=True, json=True))
        self.assertEqual(rc_ab, 0)
        mock_mr_ab.assert_not_called()

        # 3) rotate-worker 归档老员工时同步消蓝点
        buf_rot = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ar-c3", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True, "last_user_view_time": "2026-12-24T11:01:01.000Z"}) as mock_mr_r, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_rot.append
            rc_r = ctl.cmd_rotate_worker(Namespace(
                state_dir="", company_id="ar", worker_id="w-rot", task_title="接力",
                handoff="继续", handoff_file=None, model=None, archive_old=True, json=True,
            ))
        self.assertEqual(rc_r, 0)
        res_r = json.loads("".join(buf_rot))
        self.assertTrue(res_r["old_marked_read"])
        mock_mr_r.assert_called_once_with("ar-c2", last_modified_time="2026-12-24T11:01:00.000Z")

    def _make_routine_events(self, model: str, n: int, input_tokens: int = 200000, complex_tail: bool = False):
        evs = []
        for i in range(n):
            is_c = complex_tail and i >= n - 2
            evs.append({"step_index": i * 2, "type": "USER_INPUT", "content": ("不对，搞错了，重构架构并发方案" if is_c else f"查看进展 {i}")})
            evs.append({
                "step_index": i * 2 + 1,
                "type": "PLANNER_RESPONSE",
                "model": model,
                "input_tokens": input_tokens,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": ("python console_ctl.py hire --worker-id w1" if is_c else "python console_ctl.py board")}}],
            })
        return evs

    def test_auto_switch_upgrade_cooldown_blocks_downgrade_pingpong(self) -> None:
        recent_ts = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_ts = (datetime.now(timezone.utc) - timedelta(minutes=45)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 1) 刚升模到 Neon 仅 6 轮（< 8 轮），即便水位 45% 也严禁降级横跳
        comp_few_turns = {
            "company_id": "sw1",
            "name": "SwitchCo",
            "ceo_conversation_id": "ceo-sw1",
            "ceo_generation": 2,
            "last_model_switch_at": old_ts,
            "last_model_switch_from": "gemini-helium-high",
            "last_model_switch_to": "gemini-4-neon-high",
            "last_model_switch_generation": 2,
            "workers": {},
            "write_locks": {},
        }
        adv_few = core.recommend_console_model(
            comp_few_turns,
            events=self._make_routine_events("MODEL_PLACEHOLDER_M532", 6, input_tokens=225000),
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
        )
        self.assertEqual(adv_few["verdict"], core.MODEL_ADVICE_KEEP)
        self.assertTrue(adv_few["upgrade_cooldown_active"])
        self.assertTrue(adv_few["cooldown_active"])
        self.assertFalse(adv_few["auto_eligible"])
        self.assertEqual(adv_few["auto_action"], "none")

        # 2) 刚升模不足 30 分钟且水位 < 35%（20%），即便跑满 10 轮也严禁降级
        comp_recent = dict(comp_few_turns, last_model_switch_at=recent_ts)
        adv_recent = core.recommend_console_model(
            comp_recent,
            events=self._make_routine_events("MODEL_PLACEHOLDER_M532", 10, input_tokens=100000),
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
        )
        self.assertEqual(adv_recent["verdict"], core.MODEL_ADVICE_KEEP)
        self.assertTrue(adv_recent["upgrade_cooldown_active"])
        self.assertFalse(adv_recent["auto_eligible"])

        # 3) 过冷却期（45 分钟前且跑满 10 轮）且水位 45% -> 恢复放行 auto_downgrade
        adv_ok = core.recommend_console_model(
            comp_few_turns,
            events=self._make_routine_events("MODEL_PLACEHOLDER_M532", 10, input_tokens=225000),
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
        )
        self.assertEqual(adv_ok["verdict"], core.MODEL_ADVICE_DOWNGRADE_HELIUM)
        self.assertFalse(adv_ok["upgrade_cooldown_active"])
        self.assertTrue(adv_ok["auto_eligible"])
        self.assertEqual(adv_ok["auto_action"], "downgrade")

    def test_auto_switch_downgrade_blocked_by_active_worker_or_write_lock(self) -> None:
        evs_golden = self._make_routine_events("MODEL_PLACEHOLDER_M532", 8, input_tokens=220000)

        # 1) 有在途员工 working 时绝不自动降级
        comp_working = {
            "company_id": "wk",
            "name": "WorkingCo",
            "ceo_conversation_id": "ceo-wk",
            "workers": {"w1": {"status": "working", "mode": "readonly"}},
            "write_locks": {},
        }
        adv_wk = core.recommend_console_model(comp_working, events=evs_golden, brain_root=self.brain_root, app_data_dir=self.app_data)
        self.assertFalse(adv_wk["auto_eligible"])
        self.assertEqual(adv_wk["auto_action"], "none")
        self.assertIn("在途员工", adv_wk["roi_gate_reason"])

        # 2) 全员空闲但仍持有 write_lock 时绝不自动降级
        comp_locked = {
            "company_id": "lk",
            "name": "LockedCo",
            "ceo_conversation_id": "ceo-lk",
            "workers": {"w1": {"status": "idle", "mode": "write-shared"}},
            "write_locks": {"norm:/repo": {"repo_path": self.repo_dir, "worker_id": "w1", "acquired_at": core.now_iso()}},
        }
        adv_lk = core.recommend_console_model(comp_locked, events=evs_golden, brain_root=self.brain_root, app_data_dir=self.app_data)
        self.assertFalse(adv_lk["auto_eligible"])
        self.assertEqual(adv_lk["auto_action"], "none")
        self.assertIn("写锁", adv_lk["roi_gate_reason"])

        # 3) 全员空闲且写锁释放 -> 放行自动降级
        comp_clean = {
            "company_id": "cl",
            "name": "CleanCo",
            "ceo_conversation_id": "ceo-cl",
            "workers": {"w1": {"status": "idle", "mode": "write-shared"}},
            "write_locks": {},
        }
        adv_cl = core.recommend_console_model(comp_clean, events=evs_golden, brain_root=self.brain_root, app_data_dir=self.app_data)
        self.assertTrue(adv_cl["auto_eligible"])
        self.assertEqual(adv_cl["auto_action"], "downgrade")

    def test_auto_switch_roi_gates_golden_and_long_stable_and_toggle(self) -> None:
        base_comp = {"company_id": "roi", "name": "RoiCo", "ceo_conversation_id": "ceo-roi", "workers": {}, "write_locks": {}}

        # 1) 7 轮常规 + 水位 40%（>=35%） -> 命中黄金清包袱点
        adv_gold = core.recommend_console_model(
            base_comp, events=self._make_routine_events("MODEL_PLACEHOLDER_M532", 7, input_tokens=200000),
            brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertTrue(adv_gold["auto_eligible"])
        self.assertEqual(adv_gold["auto_action"], "downgrade")
        self.assertIn("黄金清包袱点", adv_gold["roi_gate_reason"])

        # 2) 7 轮常规 + 水位 20%（<35%） -> 未达 ROI 门控，拦截不降
        adv_low = core.recommend_console_model(
            base_comp, events=self._make_routine_events("MODEL_PLACEHOLDER_M532", 7, input_tokens=100000),
            brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertEqual(adv_low["verdict"], core.MODEL_ADVICE_DOWNGRADE_HELIUM)
        self.assertFalse(adv_low["auto_eligible"])
        self.assertEqual(adv_low["auto_action"], "none")

        # 3) 10 轮常规 + 水位 20%（<35%）+ 并发 <= 1 -> 命中长期平稳低负载点
        adv_long = core.recommend_console_model(
            base_comp, events=self._make_routine_events("MODEL_PLACEHOLDER_M532", 10, input_tokens=100000),
            brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertTrue(adv_long["auto_eligible"])
        self.assertEqual(adv_long["auto_action"], "downgrade")
        self.assertIn("长期平稳低负载点", adv_long["roi_gate_reason"])

        # 4) profile auto_model_switch=False 关闭全自动，且 calibrate 保留该设置
        prof_path = core.get_profile_path(self.app_data)
        with open(prof_path, "w", encoding="utf-8") as fh:
            json.dump({"default_compaction_threshold": 500000, "auto_model_switch": False}, fh)
        adv_off = core.recommend_console_model(
            base_comp, events=self._make_routine_events("MODEL_PLACEHOLDER_M532", 10, input_tokens=250000),
            brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertFalse(adv_off["auto_switch_enabled"])
        self.assertFalse(adv_off["auto_eligible"])
        self.assertEqual(adv_off["auto_action"], "none")
        cal_res = core.calibrate_from_local_history(self.brain_root, self.app_data, max_conversations=5)
        self.assertIs(cal_res["profile"].get("auto_model_switch"), False)

    def test_auto_switch_hard_upgrade_breaks_cooldown_even_few_turns(self) -> None:
        just_now = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        comp_rework = {
            "company_id": "up",
            "name": "UpgradeCo",
            "ceo_conversation_id": "ceo-up",
            "ceo_generation": 3,
            "last_model_switch_at": just_now,
            "last_model_switch_from": "gemini-4-neon-high",
            "last_model_switch_to": "gemini-helium-high",
            "last_model_switch_generation": 3,
            "model_advice_dismissed_turn": 2,
            "workers": {"w1": {"status": "working", "mode": "worktree", "rework_round": 2}},
            "write_locks": {},
        }
        # 刚降级 1 分钟且只有 3 轮（< 6 轮），遇到返工 >= 2 轮仍立即打破冷却触发升级止损
        adv_rw = core.recommend_console_model(
            comp_rework,
            events=self._make_routine_events("MODEL_PLACEHOLDER_M556", 3, input_tokens=80000),
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
        )
        self.assertEqual(adv_rw["verdict"], core.MODEL_ADVICE_UPGRADE_NEON)
        self.assertTrue(adv_rw["auto_eligible"])
        self.assertEqual(adv_rw["auto_action"], "upgrade")
        self.assertIn("返工 2 轮", adv_rw["roi_gate_reason"])

        # 无返工但出现 2 次明显纠偏，同样仅 3 轮即打破冷却升级
        comp_corr = dict(comp_rework, workers={})
        evs_corr = self._make_routine_events("MODEL_PLACEHOLDER_M556", 3, input_tokens=80000, complex_tail=True)
        adv_corr = core.recommend_console_model(
            comp_corr, events=evs_corr, brain_root=self.brain_root, app_data_dir=self.app_data,
        )
        self.assertEqual(adv_corr["verdict"], core.MODEL_ADVICE_UPGRADE_NEON)
        self.assertTrue(adv_corr["auto_eligible"])
        self.assertEqual(adv_corr["auto_action"], "upgrade")

    def test_handoff_ceo_records_switch_ledger_and_marks_old_read(self) -> None:
        neon_cfg = {
            "plan_execute": False,
            "plan_model": "MODEL_PLACEHOLDER_M532",
            "user_agent_spec": {"surface": "AGENT_SURFACE_HUB"},
            "user_config": {"plannerConfig": {"planModel": "MODEL_PLACEHOLDER_M532"}},
            "workspace_uris": [],
            "project_id": "proj-1",
            "environment_id": "",
        }
        with mock.patch.object(core, "extract_source_execution_config", return_value=neon_cfg):
            ctl.cmd_init(Namespace(state_dir="", company_id="hf", name="HandoffLedgerCo", workspace=self.repo_dir, ceo_id="ceo-hf-1", project_id="", pin=False, json=True))

        # 1) 切模 Neon -> Helium：记录切模账本 + 自动消掉旧窗蓝点
        summaries = {"ceo-hf-1": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:30:00.000Z", "annotations": {}}}
        buf1 = []
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=neon_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-hf-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True, "last_user_view_time": "2026-12-24T11:30:01.000Z"}) as mock_mr1, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf1.append
            rc1 = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="hf", summary="切到 Helium", summary_file=None,
                title="", model="helium-high", apply_advice=False, dry_run=False, json=True,
            ))
        self.assertEqual(rc1, 0)
        res1 = json.loads("".join(buf1))
        self.assertTrue(res1["model_switched"])
        self.assertTrue(res1["old_marked_read"])
        mock_mr1.assert_called_once_with("ceo-hf-1", last_modified_time="2026-12-24T11:30:00.000Z")
        comp_after1 = core.load_state(self.state_dir)["companies"]["hf"]
        self.assertEqual(comp_after1["model_switch_count"], 1)
        self.assertEqual(comp_after1["last_model_switch_to"], "gemini-helium-high")
        self.assertEqual(comp_after1["last_model_switch_generation"], 2)
        self.assertTrue(comp_after1["last_model_switch_at"])
        self.assertTrue(comp_after1["ceo_history"][-1]["model_switched"])

        # 2) 不切模且消蓝点抛异常：不误增计数、不阻断交班
        buf2 = []
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=neon_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-hf-3", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "error": "offline"}), \
             mock.patch.object(core, "mark_conversation_read", side_effect=RuntimeError("boom")), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf2.append
            rc2 = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="hf", summary="保持模型", summary_file=None,
                title="", model="helium-high", apply_advice=False, dry_run=False, json=True,
            ))
        self.assertEqual(rc2, 0)
        res2 = json.loads("".join(buf2))
        self.assertFalse(res2["model_switched"])
        self.assertFalse(res2["old_marked_read"])
        comp_after2 = core.load_state(self.state_dir)["companies"]["hf"]
        self.assertEqual(comp_after2["model_switch_count"], 1)

    def test_auto_switch_cli_noop_and_executes_with_auto_summary(self) -> None:
        neon_cfg = {
            "plan_execute": False,
            "plan_model": "MODEL_PLACEHOLDER_M532",
            "user_agent_spec": {"surface": "AGENT_SURFACE_HUB"},
            "user_config": {"plannerConfig": {"planModel": "MODEL_PLACEHOLDER_M532"}},
            "workspace_uris": [],
            "project_id": "proj-1",
            "environment_id": "",
        }
        with mock.patch.object(core, "extract_source_execution_config", return_value=neon_cfg):
            ctl.cmd_init(Namespace(state_dir="", company_id="asw", name="AutoSwitchCo", workspace=self.repo_dir, ceo_id="ceo-asw-1", project_id="", pin=False, json=True))

        # 1) 未达标（7 轮低水位 20%）-> auto-switch 0 副作用静默返回 & board 不打扰
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-asw-1", ".system_generated", "logs", "transcript_full.jsonl"),
            self._make_routine_events("MODEL_PLACEHOLDER_M532", 7, input_tokens=100000),
        )
        buf_noop = []
        with mock.patch.object(core, "create_conversation_and_send") as mock_create, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_noop.append
            rc_noop = ctl.cmd_auto_switch(Namespace(state_dir="", company_id="asw", summary=None, summary_file=None, title="", dry_run=False, json=True))
        self.assertEqual(rc_noop, 0)
        res_noop = json.loads("".join(buf_noop))
        self.assertFalse(res_noop["switched"])
        self.assertFalse(res_noop["auto_eligible"])
        mock_create.assert_not_called()

        buf_bd_quiet = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_bd_quiet.append
            ctl.cmd_board(Namespace(state_dir="", company_id="asw", include_archived=False, json=False))
        self.assertNotIn("自动切模就绪", "".join(buf_bd_quiet))

        # 2) 达标（7 轮水位 42%，无在途无写锁）-> board 提示就绪，dry-run 演练，实跑自动合成摘要并切模
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-asw-1", ".system_generated", "logs", "transcript_full.jsonl"),
            self._make_routine_events("MODEL_PLACEHOLDER_M532", 7, input_tokens=210000),
        )
        buf_bd_ready = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_bd_ready.append
            ctl.cmd_board(Namespace(state_dir="", company_id="asw", include_archived=False, json=False))
        self.assertIn("自动切模就绪=downgrade", "".join(buf_bd_ready))

        buf_dry = []
        with mock.patch.object(core, "create_conversation_and_send") as mock_dry_create, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_dry.append
            rc_dry = ctl.cmd_auto_switch(Namespace(state_dir="", company_id="asw", summary=None, summary_file=None, title="", dry_run=True, json=True))
        self.assertEqual(rc_dry, 0)
        res_dry = json.loads("".join(buf_dry))
        self.assertTrue(res_dry["auto_eligible"])
        self.assertEqual(res_dry["auto_action"], "downgrade")
        self.assertFalse(res_dry["switched"])
        self.assertIn("自动智能切模交班", res_dry["summary_preview"])
        mock_dry_create.assert_not_called()

        buf_run = []
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=neon_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-asw-2", "via": "StartCascade"}) as mock_run, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as mock_run_mr, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_run.append
            rc_run = ctl.cmd_auto_switch(Namespace(state_dir="", company_id="asw", summary=None, summary_file=None, title="", dry_run=False, json=True))
        self.assertEqual(rc_run, 0)
        res_run = json.loads("".join(buf_run))
        self.assertTrue(res_run["recommended_model_applied"])
        self.assertTrue(res_run["model_switched"])
        self.assertTrue(res_run["old_marked_read"])
        self.assertEqual(res_run["new_model"], "gemini-helium-high")
        self.assertIn("自动智能切模交班", mock_run.call_args.kwargs["prompt_text"])
        mock_run_mr.assert_called_once()

    def test_rules_and_docs_auto_switch_no_choice_burden(self) -> None:
        agents_path = os.path.join(PLUGIN_ROOT, "rules", "AGENTS.md")
        skill_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "SKILL.md")
        templates_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "references", "templates.md")

        for path in (agents_path, skill_path):
            with open(path, "r", encoding="utf-8") as fh:
                txt = fh.read()
            self.assertIn("auto-switch", txt, path)
            self.assertIn("全自动", txt, path)
            self.assertNotIn("严禁静默强切", txt, path)

        with open(templates_path, "r", encoding="utf-8") as fh:
            tmpl = fh.read()
        self.assertIn("自动降级完成", tmpl)
        self.assertIn("自动升级完成", tmpl)
        self.assertNotIn("选项 1（推荐）**：我直接新开", tmpl)

    def test_watchdog_idle_with_running_background_task_never_false_done(self) -> None:
        conv_id = "w-bg-1"
        state = core.empty_state()
        state["active_company_id"] = "bg-co"
        state["companies"]["bg-co"] = {
            "company_id": "bg-co",
            "name": "BgCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-bg",
            "workers": {
                "evidence-fixer": {
                    "worker_id": "evidence-fixer",
                    "display_role": "开发",
                    "conversation_id": conv_id,
                    "status": "working",
                    "baseline_step": 118,
                    "dispatched_at": "2026-12-24T12:08:00Z",
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        conv_dir = os.path.join(self.brain_root, conv_id)
        t_path = os.path.join(conv_dir, ".system_generated", "logs", "transcript_full.jsonl")
        # 模拟：后台任务启动后阶段回复进入 IDLE 的场景（step 196 调 run_command -> step 199 转后台 task-199 -> step 200 阶段回复后进入 IDLE）
        bg_events = [
            {
                "step_index": 196,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-24T12:14:32Z",
                "tool_calls": [
                    {"name": "update_focus", "args": {"focus": "运行全仓测试"}},
                    {"name": "run_command", "args": {"CommandLine": "python -m pytest -q", "NotificationTimeoutSeconds": 150, "WaitMsBeforeAsync": 10000}},
                ],
            },
            {"step_index": 197, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-24T12:14:39Z", "content": "OK"},
            {
                "step_index": 199,
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-24T12:14:40Z",
                "content": (
                    "Created At: 2026-12-24T20:14:40+08:00\n"
                    f"Tool is running as a background task with task id: {conv_id}/task-199\n"
                    "Task Description: python -m pytest -q\n"
                    f"Task logs are available at: file:///{conv_dir.replace(os.sep, '/')}/.system_generated/tasks/task-199.log\n"
                    "Log output:\n......................"
                ),
            },
            {
                "step_index": 200,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-24T12:14:50Z",
                "content": "已启动全仓 pytest 回归（task-199），等待完成。",
            },
        ]
        _write_jsonl(t_path, bg_events)

        # 即使尚无 task-199.log 文件，也必须识别为 ACTIVE_BACKGROUND_TASK 而非 IDLE_DONE
        now_active = datetime(2026, 12, 24, 12, 15, 20, tzinfo=timezone.utc).timestamp()
        wd_active = core.analyze_watchdog(bg_events, "RUN_STATE_IDLE", baseline_step=118, stall_minutes=5, conv_dir=conv_dir, now_ts=now_active)
        self.assertEqual(wd_active["diagnosis"], "ACTIVE_BACKGROUND_TASK")
        self.assertEqual(wd_active["active_background_tasks"], ["task-199"])

        # 守护巡检在 RUN_STATE_IDLE 下绝不误报 WORKER_DONE，员工保持 working
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}):
            r = daemon.run_poll_cycle(self.state_dir, "bg-co", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_active)
        self.assertEqual(r["new_events"], 0)
        self.assertEqual(r["working_count"], 1)
        st = core.load_state(self.state_dir)
        self.assertEqual(st["companies"]["bg-co"]["workers"]["evidence-fixer"]["status"], "working")
        self.assertEqual(st["companies"]["bg-co"]["workers"]["evidence-fixer"]["last_diagnosis"], "ACTIVE_BACKGROUND_TASK")
        self.assertEqual(st["companies"]["bg-co"]["pending_events"], [])

        # 若任务日志存在且长时间完全静默超兜底阈值（>600s）-> 兜底判定 STALLED_OR_BLOCKED 防永久假活
        tasks_dir = os.path.join(conv_dir, ".system_generated", "tasks")
        os.makedirs(tasks_dir, exist_ok=True)
        log_fp = os.path.join(tasks_dir, "task-199.log")
        with open(log_fp, "w", encoding="utf-8") as fh:
            fh.write("......")
        old_mtime = datetime(2026, 12, 24, 12, 14, 45, tzinfo=timezone.utc).timestamp()
        os.utime(log_fp, (old_mtime, old_mtime))
        now_stale = datetime(2026, 12, 24, 12, 26, 0, tzinfo=timezone.utc).timestamp()
        wd_stale = core.analyze_watchdog(bg_events, "RUN_STATE_IDLE", baseline_step=118, stall_minutes=5, conv_dir=conv_dir, now_ts=now_stale)
        self.assertEqual(wd_stale["diagnosis"], "STALLED_OR_BLOCKED")

        # 0 字节刚创建的日志文件同样不漏判
        with open(log_fp, "w", encoding="utf-8") as fh:
            fh.write("")
        os.utime(log_fp, (now_active - 5, now_active - 5))
        wd_empty_log = core.analyze_watchdog(bg_events, "RUN_STATE_IDLE", baseline_step=118, stall_minutes=5, conv_dir=conv_dir, now_ts=now_active)
        self.assertEqual(wd_empty_log["diagnosis"], "ACTIVE_BACKGROUND_TASK")

        # RUN_STATE_IDLE 下等待子代理回调同样不得误判 IDLE_DONE
        sub_events = [
            {
                "step_index": 120,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-24T12:14:30Z",
                "tool_calls": [{"name": "invoke_subagent", "args": {"Role": "Verifier"}}],
            }
        ]
        wd_sub = core.analyze_watchdog(sub_events, "RUN_STATE_IDLE", baseline_step=118, stall_minutes=5, now_ts=now_active)
        self.assertEqual(wd_sub["diagnosis"], "WAITING_SUBAGENT")

    def test_background_task_finished_or_report_done_triggers_worker_done(self) -> None:
        conv_id = "w-bg-done"
        state = core.empty_state()
        state["active_company_id"] = "bg-done"
        state["companies"]["bg-done"] = {
            "company_id": "bg-done",
            "name": "BgDone",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-bg-done",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "开发",
                    "conversation_id": conv_id,
                    "status": "working",
                    "baseline_step": 118,
                    "dispatched_at": "2026-12-24T12:08:00Z",
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        conv_dir = os.path.join(self.brain_root, conv_id)
        t_path = os.path.join(conv_dir, ".system_generated", "logs", "transcript_full.jsonl")
        events = [
            # 上一轮 baseline_step=118 之前的旧后台任务，不得污染本轮
            {
                "step_index": 50,
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-24T11:00:00Z",
                "content": f"Tool is running as a background task with task id: {conv_id}/task-50",
            },
            {
                "step_index": 199,
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-24T12:14:40Z",
                "content": f"Tool is running as a background task with task id: {conv_id}/task-199",
            },
            {
                "step_index": 200,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-24T12:14:50Z",
                "content": "等待 task-199 完成",
            },
            {
                "step_index": 201,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-24T12:16:59Z",
                "content": (
                    f'[Message] timestamp=2026-12-24T12:16:59Z sender={conv_id}/task-199 '
                    f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{conv_id}/task-199" finished with result:\n'
                    "Duration: 2m19s\nCommand exited with code 0.\n135 passed"
                ),
            },
            {
                "step_index": 202,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-24T12:17:05Z",
                "content": "测试全部通过，已收尾。",
            },
        ]
        _write_jsonl(t_path, events)

        now_ts = datetime(2026, 12, 24, 12, 17, 10, tzinfo=timezone.utc).timestamp()
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: (
            {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid == conv_id else "RUN_STATE_RUNNING"}}}
        )):
            r = daemon.run_poll_cycle(self.state_dir, "bg-done", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts)
        self.assertEqual(r["new_events"], 1)
        self.assertEqual(r["working_count"], 0)
        st = core.load_state(self.state_dir)
        self.assertEqual(st["companies"]["bg-done"]["workers"]["w1"]["status"], "review")
        self.assertEqual(st["companies"]["bg-done"]["pending_events"][0]["type"], "WORKER_DONE")

        # 兼容 killed / cancelled 结束通知
        cancelled_events = events[:3] + [
            {
                "step_index": 201,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-24T12:16:00Z",
                "content": f'Task id "{conv_id}/task-199" was killed',
            }
        ]
        wd_kill = core.analyze_watchdog(cancelled_events, "RUN_STATE_IDLE", baseline_step=118, conv_dir=conv_dir, now_ts=now_ts)
        self.assertEqual(wd_kill["diagnosis"], "IDLE_DONE")
        self.assertEqual(wd_kill["active_background_tasks"], [])

    def test_daemon_task_with_explicit_report_done_completes_normally(self) -> None:
        conv_id = "w-daemon-1"
        state = core.empty_state()
        state["active_company_id"] = "dm-task"
        state["companies"]["dm-task"] = {
            "company_id": "dm-task",
            "name": "DaemonTask",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-dm-task",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "运维",
                    "conversation_id": conv_id,
                    "status": "working",
                    "baseline_step": 10,
                    "dispatched_at": "2026-12-24T12:00:00Z",
                    "last_report": {
                        "status": "done",
                        "summary": "服务已常驻启动并通过健康检查",
                        "reported_at": "2026-12-24T12:05:00Z",
                        "reported_at_step": 22,
                        "notified": False,
                    },
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        conv_dir = os.path.join(self.brain_root, conv_id)
        t_path = os.path.join(conv_dir, ".system_generated", "logs", "transcript_full.jsonl")
        daemon_events = [
            {
                "step_index": 18,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-24T12:03:00Z",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "python server.py", "IsDaemon": True, "WaitMsBeforeAsync": 500}},
                ],
            },
            {
                "step_index": 19,
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-24T12:03:01Z",
                "content": f"Tool is running as a background task with task id: {conv_id}/task-19",
            },
            {
                "step_index": 22,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-24T12:04:59Z",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python console_ctl.py report-done"}}],
            },
        ]
        _write_jsonl(t_path, daemon_events)

        now_ts = datetime(2026, 12, 24, 12, 5, 10, tzinfo=timezone.utc).timestamp()
        # 1) IsDaemon=True 任务本身不阻塞 IDLE_DONE 判定
        wd = core.analyze_watchdog(daemon_events, "RUN_STATE_IDLE", baseline_step=10, conv_dir=conv_dir, now_ts=now_ts)
        self.assertEqual(wd["diagnosis"], "IDLE_DONE")
        self.assertEqual(wd["daemon_tasks"], ["task-19"])
        self.assertEqual(wd["active_background_tasks"], [])

        # 2) 即使还同时存在未标记 IsDaemon 的后台任务，显式 report-done 仍优先正常上报完工
        non_daemon_bg = daemon_events + [
            {
                "step_index": 20,
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-24T12:04:00Z",
                "content": f"Tool is running as a background task with task id: {conv_id}/task-20",
            }
        ]
        _write_jsonl(t_path, non_daemon_bg)
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: (
            {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid == conv_id else "RUN_STATE_RUNNING"}}}
        )):
            r1 = daemon.run_poll_cycle(self.state_dir, "dm-task", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts)
        self.assertEqual(r1["new_events"], 1)
        st1 = core.load_state(self.state_dir)
        w1 = st1["companies"]["dm-task"]["workers"]["w1"]
        self.assertEqual(w1["status"], "review")
        self.assertTrue(w1["last_report"]["notified"])
        self.assertEqual(st1["companies"]["dm-task"]["pending_events"][0]["type"], "WORKER_DONE")

        # 3) report-done 后仅吐工具回显和最终纯文本回复（step 23~24），绝不重复推送或误拉回 working
        _write_jsonl(
            t_path,
            non_daemon_bg + [
                {"step_index": 23, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-24T12:05:01Z", "content": "OK"},
                {"step_index": 24, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-24T12:05:05Z", "content": "全部完成总结。"},
            ],
        )
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}):
            r2 = daemon.run_poll_cycle(self.state_dir, "dm-task", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts + 15)
        self.assertEqual(r2["new_events"], 0)
        self.assertEqual(r2["working_count"], 0)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["dm-task"]["workers"]["w1"]["status"], "review")

    def test_review_worker_consumes_new_report_done_idempotently(self) -> None:
        conv_id = "w-rev-rep"
        state = core.empty_state()
        state["active_company_id"] = "rev-co"
        state["companies"]["rev-co"] = {
            "company_id": "rev-co",
            "name": "RevCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-rev",
            "workers": {
                "evidence-fixer": {
                    "worker_id": "evidence-fixer",
                    "display_role": "开发",
                    "conversation_id": conv_id,
                    "status": "review",
                    "baseline_step": 118,
                    "last_seen_step": 200,
                    "last_notified_state": "WORKER_DONE",
                    "last_notified_step": 200,
                    "dispatched_at": "2026-12-24T12:08:00Z",
                    "last_report": {
                        "status": "done",
                        "summary": "pytest 135 passed，已重启助手并正式回报",
                        "reported_at": "2026-12-24T12:17:30Z",
                        "reported_at_step": 210,
                        "notified": False,
                    },
                },
                "stale-worker": {
                    "worker_id": "stale-worker",
                    "display_role": "旧回报",
                    "conversation_id": "w-stale-rev",
                    "status": "review",
                    "baseline_step": 10,
                    "last_seen_step": 20,
                    "last_notified_state": "WORKER_DONE",
                    "last_notified_step": 20,
                    "dispatched_at": "2026-12-24T12:10:00Z",
                    "last_report": {
                        "status": "done",
                        "summary": "上一轮过期回报",
                        "reported_at": "2026-12-24T12:00:00Z",
                        "reported_at_step": 15,
                        "notified": False,
                    },
                },
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)
        _write_jsonl(
            os.path.join(self.brain_root, conv_id, ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 210, "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T12:17:30Z", "content": "正式完工"}],
        )
        _write_jsonl(
            os.path.join(self.brain_root, "w-stale-rev", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 20, "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T12:11:00Z", "content": "静默待验"}],
        )

        now_ts = datetime(2026, 12, 24, 12, 17, 45, tzinfo=timezone.utc).timestamp()
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: (
            {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid != "ceo-rev" else "RUN_STATE_RUNNING"}}}
        )):
            r1 = daemon.run_poll_cycle(self.state_dir, "rev-co", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts)
        self.assertEqual(r1["new_events"], 1)
        self.assertEqual(r1["unnotified_review_count"], 0)
        st1 = core.load_state(self.state_dir)
        ev_fixer = st1["companies"]["rev-co"]["workers"]["evidence-fixer"]
        self.assertEqual(ev_fixer["status"], "review")
        self.assertEqual(ev_fixer["last_notified_step"], 210)
        self.assertTrue(ev_fixer["last_report"]["notified"])
        self.assertEqual(st1["companies"]["rev-co"]["pending_events"][0]["type"], "WORKER_DONE")
        self.assertIn("135 passed", st1["companies"]["rev-co"]["pending_events"][0]["summary"])
        # 过期旧轮回报未误推
        self.assertEqual(len(st1["companies"]["rev-co"]["pending_events"]), 1)

        # 再次巡检：严格幂等，不重复推送
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: (
            {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid != "ceo-rev" else "RUN_STATE_RUNNING"}}}
        )):
            r2 = daemon.run_poll_cycle(self.state_dir, "rev-co", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts + 20)
        self.assertEqual(r2["new_events"], 0)
        self.assertEqual(r2["unnotified_review_count"], 0)
        self.assertEqual(len(core.load_state(self.state_dir)["companies"]["rev-co"]["pending_events"]), 1)

        # review 态收到 status="blocked" 新回报 -> 切 blocked 并补推 WORKER_BLOCKED
        st_blk = core.load_state(self.state_dir)
        st_blk["companies"]["rev-co"]["workers"]["evidence-fixer"]["last_report"] = {
            "status": "blocked",
            "summary": "遇到权限审批阻塞",
            "reported_at": "2026-12-24T12:19:00Z",
            "reported_at_step": 212,
            "notified": False,
        }
        core.save_state(self.state_dir, st_blk)
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}):
            r3 = daemon.run_poll_cycle(self.state_dir, "rev-co", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts + 80)
        self.assertEqual(r3["new_events"], 1)
        st3 = core.load_state(self.state_dir)
        self.assertEqual(st3["companies"]["rev-co"]["workers"]["evidence-fixer"]["status"], "blocked")
        self.assertEqual(st3["companies"]["rev-co"]["pending_events"][-1]["type"], "WORKER_BLOCKED")

    def test_review_worker_reenters_running_self_heals_to_working_and_re_notifies(self) -> None:
        conv_id = "w-rev-heal"
        state = core.empty_state()
        state["active_company_id"] = "rev-heal"
        state["companies"]["rev-heal"] = {
            "company_id": "rev-heal",
            "name": "RevHeal",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-rev-heal",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "开发",
                    "conversation_id": conv_id,
                    "status": "review",
                    "baseline_step": 118,
                    "last_seen_step": 200,
                    "last_notified_state": "WORKER_DONE",
                    "last_notified_step": 200,
                    "dispatched_at": "2026-12-24T12:08:00Z",
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)
        t_path = os.path.join(self.brain_root, conv_id, ".system_generated", "logs", "transcript_full.jsonl")
        _write_jsonl(
            t_path,
            [{"step_index": 200, "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T12:14:50Z", "content": "阶段说明"}],
        )

        now_ts = datetime(2026, 12, 24, 12, 15, 30, tzinfo=timezone.utc).timestamp()
        # 1) review 员工再次进入 RUN_STATE_RUNNING -> 自动切回 working
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}):
            r1 = daemon.run_poll_cycle(self.state_dir, "rev-heal", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts)
        self.assertEqual(r1["working_count"], 1)
        w1 = core.load_state(self.state_dir)["companies"]["rev-heal"]["workers"]["w1"]
        self.assertEqual(w1["status"], "working")

        # 2) 推进到 step 210 并进入 IDLE -> 补推新 WORKER_DONE
        _write_jsonl(
            t_path,
            [
                {"step_index": 200, "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T12:14:50Z", "content": "阶段说明"},
                {"step_index": 210, "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T12:17:30Z", "content": "真正完工交付"},
            ],
        )
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: (
            {"conversation": {"state": {"runState": "RUN_STATE_IDLE" if cid == conv_id else "RUN_STATE_RUNNING"}}}
        )):
            r2 = daemon.run_poll_cycle(self.state_dir, "rev-heal", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts + 125)
        self.assertEqual(r2["new_events"], 1)
        st2 = core.load_state(self.state_dir)
        self.assertEqual(st2["companies"]["rev-heal"]["workers"]["w1"]["status"], "review")
        self.assertEqual(st2["companies"]["rev-heal"]["workers"]["w1"]["last_notified_step"], 210)
        self.assertEqual(st2["companies"]["rev-heal"]["pending_events"][0]["type"], "WORKER_DONE")
        self.assertIn("真正完工交付", st2["companies"]["rev-heal"]["pending_events"][0]["summary"])

        # 3) 若某无 report-done 的 review 员工在 IDLE 下仍存在活跃后台任务 -> 也能自愈回 working
        _write_jsonl(
            t_path,
            [
                {"step_index": 199, "type": "GENERIC", "status": "RUNNING", "created_at": "2026-12-24T12:18:00Z", "content": f"Tool is running as a background task with task id: {conv_id}/task-199"},
                {"step_index": 210, "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T12:18:05Z", "content": "又起了后台测试"},
            ],
        )
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}):
            r3 = daemon.run_poll_cycle(self.state_dir, "rev-heal", brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=now_ts + 160)
        self.assertEqual(r3["working_count"], 1)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["rev-heal"]["workers"]["w1"]["status"], "working")

    def test_watchdog_bg_task_regex_ignores_source_diff_and_logs(self) -> None:
        conv_id = "w-bg-fp"
        conv_dir = os.path.join(self.brain_root, conv_id)
        now_ts = datetime(2026, 12, 24, 14, 0, 0, tzinfo=timezone.utc).timestamp()

        false_positive_events = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-24T13:55:00Z",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "console_analytics.py"}},
                    {"name": "run_command", "args": {"CommandLine": "git diff"}},
                    {"name": "read_file", "args": {"Path": "audit_report.md"}},
                ],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-24T13:55:05Z",
                "content": (
                    "Showing lines 1470-1485 of 2057\n"
                    r'_BG_TASK_START_RE = re.compile(r"Tool is running as a background task with task id:\s*(?:[^\s\"\'/]+/)?([^\s\"\']+)")'
                ),
            },
            {
                "step_index": 3,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-24T13:55:10Z",
                "content": (
                    "Command exited with code 0.\n\nCommand output:\n"
                    "+Tool is running as a background task with task id: old-conv/task-54.log\n"
                    "Tool is running as a background task with task id: old-conv/task-199\\n\n"
                    "Tool is running as a background task with task id: old-conv/task-50\n"
                ),
            },
            {
                "step_index": 4,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-24T13:55:12Z",
                "content": "Tool is running as a background task with task id: report-conv/task-88",
            },
            {
                "step_index": 5,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-24T13:55:15Z",
                "content": "审查引用：\nTool is running as a background task with task id: quote-conv/task-77",
            },
            {
                "step_index": 6,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-24T13:56:00Z",
                "content": "只读审查报告已输出完毕。",
            },
        ]
        wd_fp = core.analyze_watchdog(
            false_positive_events,
            "RUN_STATE_IDLE",
            baseline_step=0,
            conv_dir=conv_dir,
            now_ts=now_ts,
        )
        self.assertEqual(wd_fp["diagnosis"], "IDLE_DONE")
        self.assertEqual(wd_fp["active_background_tasks"], [])

        # 真实宿主异步后台任务回执（含 Created At 头）仍必须精准命中
        real_bg_events = [
            {
                "step_index": 10,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-24T13:59:00Z",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python -m pytest -q"}}],
            },
            {
                "step_index": 11,
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": "2026-12-24T13:59:10Z",
                "content": (
                    "Created At: 2026-12-24T21:59:10+08:00\n"
                    f"Tool is running as a background task with task id: {conv_id}/task-199\r\n"
                    "Task Description: python -m pytest -q\n"
                ),
            },
            {
                "step_index": 12,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-24T13:59:15Z",
                "content": "等待后台 pytest 完成",
            },
        ]
        wd_real = core.analyze_watchdog(
            real_bg_events,
            "RUN_STATE_IDLE",
            baseline_step=0,
            conv_dir=conv_dir,
            now_ts=now_ts,
        )
        self.assertEqual(wd_real["diagnosis"], "ACTIVE_BACKGROUND_TASK")
        self.assertEqual(wd_real["active_background_tasks"], ["task-199"])

    def test_login_qr_pattern_word_boundary_and_context(self) -> None:
        for clean_text in (
            "V2_qrcode_promo",
            "qrcode_test",
            "test_qr_code_renderer",
            "Display qr code banner on homepage",
            "login_qr",
        ):
            self.assertNotIn("login_qr", core.detect_blocking_signals(clean_text), f"误报: {clean_text}")

        for real_qr_text in (
            "请扫描二维码登录",
            "Please scan the QR code to sign in",
            "QR code login required",
            "QR code expired, please refresh",
            "Scan your qrcode to continue",
            "login required",
        ):
            self.assertIn("login_qr", core.detect_blocking_signals(real_qr_text), f"漏报: {real_qr_text}")

    def test_recommend_console_model_default_brain_root_no_name_error(self) -> None:
        ceo_id = "ceo-default-brain"
        evs = [
            {"step_index": 0, "type": "USER_INPUT", "content": "看一下当前进展"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "MODEL_PLACEHOLDER_M532", "input_tokens": 120000},
        ]
        _write_jsonl(
            os.path.join(self.brain_root, ceo_id, ".system_generated", "logs", "transcript_full.jsonl"),
            evs,
        )
        comp = {
            "company_id": "def-brain",
            "name": "DefBrain",
            "ceo_conversation_id": ceo_id,
            "workers": {},
        }
        # 不显式传 brain_root，依赖默认 get_brain_root() 导入（防回归 NameError）
        adv = core.recommend_console_model(comp)
        self.assertEqual(adv["verdict"], core.MODEL_ADVICE_INSUFFICIENT)
        self.assertEqual(adv["current_model"], "MODEL_PLACEHOLDER_M532")

    def test_evolve_skips_archived_ghosts_retired_high_watermark_and_business_changes(self) -> None:
        def _high_wm_events(user_text: str) -> list:
            return [
                {"step_index": 0, "type": "USER_INPUT", "content": user_text},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 480000, "model": "neon-m", "content": "收到"},
                {"step_index": 2, "type": "CHECKPOINT", "output_tokens": 50000},
                {"step_index": 3, "type": "CHECKPOINT", "output_tokens": 60000},
            ]

        # 已交班旧控制台、活跃控制台、已轮岗员工旧会话、已归档高水位员工、活跃高水位员工
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-old-shift", ".system_generated", "logs", "transcript_full.jsonl"),
            _high_wm_events("【项目控制台交班】旧班次"),
        )
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-active-shift", ".system_generated", "logs", "transcript_full.jsonl"),
            _high_wm_events("算了，不要这样处理了，取消这个功能"),
        )
        _write_jsonl(
            os.path.join(self.brain_root, "w-old-gen", ".system_generated", "logs", "transcript_full.jsonl"),
            _high_wm_events("【项目控制台工单】老一代"),
        )
        _write_jsonl(
            os.path.join(self.brain_root, "w-archived-hwm", ".system_generated", "logs", "transcript_full.jsonl"),
            _high_wm_events("【项目控制台工单】已归档"),
        )
        _write_jsonl(
            os.path.join(self.brain_root, "w-active-hwm", ".system_generated", "logs", "transcript_full.jsonl"),
            _high_wm_events("【项目控制台工单】活跃员工"),
        )
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-correction-check", ".system_generated", "logs", "transcript_full.jsonl"),
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "【项目控制台交班】开始"},
                {"step_index": 1, "type": "USER_INPUT", "content": "需求改一下，不要这样展示了"},
                {"step_index": 2, "type": "USER_INPUT", "content": "先别这样设计，换个产品思路"},
                {"step_index": 3, "type": "USER_INPUT", "content": "这个文案漏了一个字，下期补"},
                {"step_index": 4, "type": "USER_INPUT", "content": "不是让你自己改，派员工去做"},
                {"step_index": 5, "type": "USER_INPUT", "content": "别乱改主仓配置，按我说的做"},
                {"step_index": 6, "type": "USER_INPUT", "content": "说错了，刚才应该看另一个分支"},
                {"step_index": 7, "type": "USER_INPUT", "content": "我没让你删这个测试文件"},
            ],
        )

        st = core.empty_state()
        st["active_company_id"] = "evo-noise"
        st["companies"]["evo-noise"] = {
            "company_id": "evo-noise",
            "name": "EvoNoise",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-active-shift",
            "ceo_history": [{"conversation_id": "ceo-old-shift", "generation": 1}],
            "workers": {
                "ghost-archived": {
                    "worker_id": "ghost-archived",
                    "conversation_id": "w-archived-hwm",
                    "status": "archived",
                    "last_diagnosis": "STALLED_OR_BLOCKED",
                    "last_startup_error": "old error",
                },
                "ghost-no-transcript": {
                    "worker_id": "ghost-no-transcript",
                    "conversation_id": "w-archived-no-tx",
                    "status": "archived",
                    "last_diagnosis": "IDLE_NOT_AWAKENED",
                },
                "active-worker": {
                    "worker_id": "active-worker",
                    "conversation_id": "w-active-hwm",
                    "status": "working",
                    "last_diagnosis": "IDLE_DONE",
                    "history": [{"conversation_id": "w-old-gen", "generation": 1}],
                },
                "real-fault": {
                    "worker_id": "real-fault",
                    "conversation_id": "w-real-fault",
                    "status": "blocked",
                    "last_diagnosis": "STARTUP_ERROR",
                    "last_startup_error": "quota exceeded",
                },
            },
        }
        core.save_state(self.state_dir, st)

        evo = core.analyze_console_evolve(self.brain_root, self.app_data, self.state_dir, mark_reviewed=False)
        # 1) 已归档幽灵阻塞被跳过，仅保留真实故障员工
        blk_cids = {x["conversation_id"] for x in evo["signals"]["blocking_or_unawakened"]}
        self.assertEqual(blk_cids, {"w-real-fault"})

        # 2) 已交班旧控制台、已轮岗员工旧会话、已归档员工不入 high_watermark_bloat，仅保留活跃会话
        hwm_cids = {x["conversation_id"] for x in evo["signals"]["high_watermark_bloat"]}
        self.assertEqual(hwm_cids, {"ceo-active-shift", "w-active-hwm"})

        # 3) 业务改需求不误报，明确纠偏仍命中
        corr_details = [x["detail"] for x in evo["signals"]["user_corrections"]]
        self.assertEqual(len(corr_details), 4)
        self.assertFalse(any("取消这个功能" in d for d in corr_details))
        self.assertFalse(any("不要这样展示" in d for d in corr_details))
        self.assertFalse(any("先别这样设计" in d for d in corr_details))
        self.assertFalse(any("漏了一个字" in d for d in corr_details))
        self.assertTrue(any("不是让你自己改" in d for d in corr_details))
        self.assertTrue(any("别乱改主仓配置" in d for d in corr_details))
        self.assertTrue(any("说错了" in d for d in corr_details))
        self.assertTrue(any("我没让你删这个测试文件" in d for d in corr_details))

    def test_worker_ticket_and_templates_recommend_summary_file(self) -> None:
        ticket = ctl._build_worker_ticket(
            "c1", "Demo", "dev-1", "研发", "worktree", self.repo_dir, "微创加固", "任务正文", "", is_followup=False
        )
        self.assertIn("--summary-file", ticket)
        self.assertIn("PowerShell", ticket)
        self.assertIn("--summary", ticket)

        tpl_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "references", "templates.md")
        with open(tpl_path, "r", encoding="utf-8") as fh:
            tpl_text = fh.read()
        self.assertIn("--summary-file", tpl_text)
        self.assertIn("PowerShell", tpl_text)

    def test_handoff_ceo_default_archives_old_and_never_archives_new(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="ha1", name="ArchiveCo", workspace=self.repo_dir, ceo_id="ceo-old-1", project_id="", pin=False, json=True))

        summaries = {"ceo-old-1": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T12:00:00.000Z", "annotations": {}}}
        buf = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-new-2", "via": "StartCascade"}) as mock_create, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_upd, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True, "last_user_view_time": "2026-12-24T12:00:01.000Z"}) as mock_mr, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="ha1", summary="默认归档测试", summary_file=None,
                title="", dry_run=False, json=True,
            ))

        self.assertEqual(rc, 0)
        res = json.loads("".join(buf))
        self.assertTrue(res["archive_old"])
        self.assertTrue(res["old_unpinned_and_renamed"])
        self.assertTrue(res["old_archived"])
        self.assertTrue(res["old_marked_read"])
        self.assertTrue(mock_create.call_args.kwargs.get("pinned"))
        self.assertEqual(mock_upd.call_count, 2)
        self.assertEqual(mock_upd.call_args_list[0].args[0], "ceo-old-1")
        self.assertFalse(mock_upd.call_args_list[0].kwargs.get("pinned"))
        self.assertNotIn("archived", mock_upd.call_args_list[0].kwargs)
        self.assertIn("[已交班]", mock_upd.call_args_list[0].kwargs.get("title", ""))
        self.assertEqual(mock_upd.call_args_list[1].args[0], "ceo-old-1")
        self.assertEqual(mock_upd.call_args_list[1].kwargs, {"archived": True})
        mock_mr.assert_called_once_with("ceo-old-1", last_modified_time="2026-12-24T12:00:00.000Z")
        # 绝不归档新控制台
        for call in mock_upd.call_args_list:
            self.assertNotEqual(call.args[0], "ceo-new-2")
        hist = core.load_state(self.state_dir)["companies"]["ha1"]["ceo_history"][-1]
        self.assertTrue(hist["archived"])
        self.assertTrue(hist.get("archived_at"))
        self.assertTrue(hist["marked_read"])

        # 自指向异常防护：若返回的新会话 ID 等于旧会话 ID，跳过归档与取消置顶
        buf_self = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-new-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_upd_self, \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as mock_mr_self, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_self.append
            rc_self = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="ha1", summary="自指向防护", summary_file=None,
                title="", dry_run=False, json=True,
            ))
        self.assertEqual(rc_self, 0)
        res_self = json.loads("".join(buf_self))
        self.assertFalse(res_self["old_archived"])
        mock_upd_self.assert_not_called()
        mock_mr_self.assert_not_called()

    def test_handoff_ceo_no_archive_old_and_dry_run(self) -> None:
        parser = ctl.build_parser()
        p_def = parser.parse_args(["handoff-ceo", "--summary", "hi"])
        self.assertTrue(p_def.archive_old)
        p_no = parser.parse_args(["handoff-ceo", "--summary", "hi", "--no-archive-old"])
        self.assertFalse(p_no.archive_old)

        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="ha2", name="NoArchCo", workspace=self.repo_dir, ceo_id="ceo-na-1", project_id="", pin=False, json=True))

        # 1) --dry-run（默认计划归档）：零副作用
        buf_dry = []
        with mock.patch.object(core, "create_conversation_and_send") as mock_c_dry, \
             mock.patch.object(core, "update_conversation_annotations") as mock_u_dry, \
             mock.patch.object(core, "mark_conversation_read") as mock_m_dry, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_dry.append
            rc_dry = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="ha2", summary="演练", summary_file=None,
                title="", archive_old=True, dry_run=True, json=True,
            ))
        self.assertEqual(rc_dry, 0)
        res_dry = json.loads("".join(buf_dry))
        self.assertTrue(res_dry["dry_run"])
        self.assertTrue(res_dry["archive_old_planned"])
        self.assertIn("archive", res_dry["planned_old_actions"])
        mock_c_dry.assert_not_called()
        mock_u_dry.assert_not_called()
        mock_m_dry.assert_not_called()

        # 2) --dry-run + --no-archive-old：计划列表不含 archive
        buf_dry_no = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_dry_no.append
            rc_dry_no = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="ha2", summary="演练不归档", summary_file=None,
                title="", archive_old=False, dry_run=True, json=True,
            ))
        self.assertEqual(rc_dry_no, 0)
        res_dry_no = json.loads("".join(buf_dry_no))
        self.assertFalse(res_dry_no["archive_old_planned"])
        self.assertNotIn("archive", res_dry_no["planned_old_actions"])

        # 3) 实跑 --no-archive-old：仍取消置顶、改名并消蓝点，但不传 archived
        buf_run = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-na-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_upd, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as mock_mr, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_run.append
            rc_run = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="ha2", summary="不归档实跑", summary_file=None,
                title="", archive_old=False, dry_run=False, json=True,
            ))
        self.assertEqual(rc_run, 0)
        res_run = json.loads("".join(buf_run))
        self.assertFalse(res_run["archive_old"])
        self.assertFalse(res_run["old_archived"])
        self.assertTrue(res_run["old_unpinned_and_renamed"])
        self.assertTrue(res_run["old_marked_read"])
        self.assertNotIn("archived", mock_upd.call_args.kwargs)
        self.assertFalse(mock_upd.call_args.kwargs.get("pinned"))
        mock_mr.assert_called_once()
        hist = core.load_state(self.state_dir)["companies"]["ha2"]["ceo_history"][-1]
        self.assertFalse(hist["archived"])

    def test_handoff_ceo_archive_rpc_failure_degrades_gracefully(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="ha3", name="DegCo", workspace=self.repo_dir, ceo_id="ceo-dg-1", project_id="", pin=False, json=True))

        # 第一次带 archived=True 抛异常，第二次降级回退不带 archived 保底成功
        def fake_upd_err(cid: str, **kwargs):
            if kwargs.get("archived") is True:
                raise RuntimeError("archive RPC timeout")
            return {"ok": True}

        buf1 = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-dg-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=fake_upd_err) as mock_upd1, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf1.append
            rc1 = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="ha3", summary="归档异常测试", summary_file=None,
                title="", archive_old=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc1, 0)
        res1 = json.loads("".join(buf1))
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["new_ceo_conversation_id"], "ceo-dg-2")
        self.assertFalse(res1["old_archived"])
        self.assertTrue(res1["old_unpinned_and_renamed"])
        self.assertIn("archive RPC timeout", res1["old_archive_warning"])
        self.assertTrue(any("自动归档失败" in w for w in res1["warnings"]))
        self.assertEqual(mock_upd1.call_count, 2)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["ha3"]["ceo_conversation_id"], "ceo-dg-2")

        # RPC 返回 error dict 且降级回退仍失败，同样不阻断交班主流程
        buf2 = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-dg-3", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"error": "HTTP 500"}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf2.append
            rc2 = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="ha3", summary="归档500测试", summary_file=None,
                title="", archive_old=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc2, 0)
        res2 = json.loads("".join(buf2))
        self.assertTrue(res2["ok"])
        self.assertFalse(res2["old_archived"])
        self.assertFalse(res2["old_unpinned_and_renamed"])
        self.assertIn("HTTP 500", res2["old_archive_warning"])
        self.assertEqual(core.load_state(self.state_dir)["companies"]["ha3"]["ceo_conversation_id"], "ceo-dg-3")

    def test_auto_switch_archives_old_ceo_and_dry_run_plan(self) -> None:
        neon_cfg = {
            "plan_execute": False,
            "plan_model": "MODEL_PLACEHOLDER_M532",
            "user_agent_spec": {"surface": "AGENT_SURFACE_HUB"},
            "user_config": {"plannerConfig": {"planModel": "MODEL_PLACEHOLDER_M532"}},
            "workspace_uris": [],
            "project_id": "proj-1",
            "environment_id": "",
        }
        with mock.patch.object(core, "extract_source_execution_config", return_value=neon_cfg):
            ctl.cmd_init(Namespace(state_dir="", company_id="asa", name="AutoArchCo", workspace=self.repo_dir, ceo_id="ceo-asa-1", project_id="", pin=False, json=True))
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-asa-1", ".system_generated", "logs", "transcript_full.jsonl"),
            self._make_routine_events("MODEL_PLACEHOLDER_M532", 7, input_tokens=210000),
        )

        buf_dry = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_dry.append
            rc_dry = ctl.cmd_auto_switch(Namespace(state_dir="", company_id="asa", summary=None, summary_file=None, title="", dry_run=True, json=True))
        self.assertEqual(rc_dry, 0)
        res_dry = json.loads("".join(buf_dry))
        self.assertTrue(res_dry["archive_old_planned"])

        buf_run = []
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=neon_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-asa-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_upd, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_run.append
            rc_run = ctl.cmd_auto_switch(Namespace(state_dir="", company_id="asa", summary=None, summary_file=None, title="", dry_run=False, json=True))
        self.assertEqual(rc_run, 0)
        res_run = json.loads("".join(buf_run))
        self.assertTrue(res_run["old_archived"])
        self.assertEqual(mock_upd.call_args.args[0], "ceo-asa-1")
        self.assertTrue(mock_upd.call_args.kwargs.get("archived"))

    def test_cleanup_handoffs_dry_run_skips_active_and_batches(self) -> None:
        parser = ctl.build_parser()
        p_ch = parser.parse_args(["cleanup-handoffs", "--all-companies", "--dry-run", "--json"])
        self.assertTrue(p_ch.all_companies)
        self.assertTrue(p_ch.dry_run)
        self.assertTrue(p_ch.json)

        state = core.empty_state()
        state["active_company_id"] = "p1"
        state["companies"]["p1"] = {
            "company_id": "p1",
            "name": "ProjOne",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-p1-active",
            "ceo_generation": 4,
            "ceo_history": [
                {"generation": 1, "conversation_id": "ceo-p1-old-unarch", "handed_off_at": "2026-12-20T00:00:00Z"},
                {"generation": 2, "conversation_id": "ceo-p1-old-clean", "handed_off_at": "2026-12-21T00:00:00Z"},
                {"generation": 3, "conversation_id": "ceo-p1-active", "handed_off_at": "2026-12-22T00:00:00Z"},
                {"generation": 0, "conversation_id": "ceo-p2-active", "handed_off_at": "2026-12-19T00:00:00Z"},
                {"generation": 9, "conversation_id": "ceo-p1-missing", "handed_off_at": "2026-12-18T00:00:00Z"},
            ],
            "workers": {},
        }
        state["companies"]["p2"] = {
            "company_id": "p2",
            "name": "ProjTwo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-p2-active",
            "ceo_generation": 2,
            "ceo_history": [
                {"generation": 1, "conversation_id": "ceo-p2-old-pinned", "handed_off_at": "2026-12-22T00:00:00Z"},
            ],
            "workers": {},
        }
        core.save_state(self.state_dir, state)

        conv_states = {
            "ceo-p1-old-unarch": {"conversation": {"id": "ceo-p1-old-unarch", "annotations": {"title": "[已交班] ProjOne #1", "pinned": False, "archived": False}}},
            "ceo-p1-old-clean": {"conversation": {"id": "ceo-p1-old-clean", "annotations": {"title": "[已交班] ProjOne #2", "pinned": False, "archived": True}}},
            "ceo-p2-old-pinned": {"conversation": {"id": "ceo-p2-old-pinned", "annotations": {"title": "旧标题", "pinned": True, "archived": False}}},
            "ceo-p1-missing": {"error": "HTTP 404: Not Found"},
        }
        summaries = {
            "ceo-p1-old-unarch": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-20T01:00:00.000Z", "annotations": {}},
            "ceo-p1-old-clean": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-21T01:00:00.000Z", "annotations": {"lastUserViewTime": "2026-12-21T02:00:00.000Z"}},
            "ceo-p2-old-pinned": {"status": "CASCADE_RUN_STATUS_RUNNING", "lastModifiedTime": "2026-12-22T01:00:00.000Z", "annotations": {}},
        }

        # 1) --dry-run 零副作用
        buf_dry = []
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: conv_states[cid]), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "update_conversation_annotations") as mock_upd_dry, \
             mock.patch.object(core, "mark_conversation_read") as mock_mr_dry, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_dry.append
            rc_dry = ctl.cmd_cleanup_handoffs(Namespace(state_dir="", company_id="", all_companies=True, dry_run=True, json=True))
        self.assertEqual(rc_dry, 0)
        res_dry = json.loads("".join(buf_dry))
        self.assertTrue(res_dry["dry_run"])
        self.assertEqual(res_dry["planned_count"], 2)
        self.assertEqual(res_dry["already_clean_count"], 1)
        self.assertEqual(res_dry["active_ceo_skipped_count"], 2)
        self.assertEqual(res_dry["skipped_count"], 3)
        mock_upd_dry.assert_not_called()
        mock_mr_dry.assert_not_called()

        # 2) 实跑批量补归档、取消置顶并消空闲蓝点；绝不触碰任何项目的活跃控制台
        buf_run = []
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: conv_states[cid]), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_upd, \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as mock_mr, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_run.append
            rc_run = ctl.cmd_cleanup_handoffs(Namespace(state_dir="", company_id="", all_companies=True, dry_run=False, json=True))
        self.assertEqual(rc_run, 0)
        res_run = json.loads("".join(buf_run))
        self.assertEqual(res_run["cleaned_count"], 2)
        self.assertEqual(res_run["already_clean_count"], 1)
        self.assertEqual(res_run["active_ceo_skipped_count"], 2)
        self.assertEqual(res_run["error_count"], 0)
        upd_by_id = {c.args[0]: c.kwargs for c in mock_upd.call_args_list}
        self.assertEqual(set(upd_by_id.keys()), {"ceo-p1-old-unarch", "ceo-p2-old-pinned"})
        self.assertEqual(upd_by_id["ceo-p1-old-unarch"], {"archived": True})
        self.assertEqual(upd_by_id["ceo-p2-old-pinned"], {"archived": True, "pinned": False, "title": "[已交班] ProjTwo #1"})
        # 仅空闲且未读的 ceo-p1-old-unarch 标已读；运行中的 ceo-p2-old-pinned 不标已读
        mock_mr.assert_called_once_with("ceo-p1-old-unarch", last_modified_time="2026-12-20T01:00:00.000Z")
        st_after = core.load_state(self.state_dir)
        self.assertTrue(st_after["companies"]["p1"]["ceo_history"][0]["archived"])
        self.assertTrue(st_after["companies"]["p1"]["ceo_history"][0]["marked_read"])
        self.assertTrue(st_after["companies"]["p2"]["ceo_history"][0]["archived"])

    def test_daemon_ignores_non_work_tools_after_report_done_but_detects_real_work(self) -> None:
        # 1) 纯 UI 元状态工具与 report-done 自身（同批错位小 1）不误判为重新开工
        only_ui_events = [
            {
                "step_index": 11,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "update_steps", "args": {"steps": []}},
                    {"name": "update_focus", "args": {"focus": "完工"}},
                ],
            },
            {
                "step_index": 12,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "python -B console_ctl.py report-done --worker-id w1 --status done --summary-file s.txt"}},
                ],
            },
            {"step_index": 13, "type": "PLANNER_RESPONSE", "content": "已完工回报。"},
        ]
        self.assertFalse(daemon._has_post_report_activity(only_ui_events, after_step=10))

        # 2) 新 USER_INPUT 或真实业务工具调用必须准确识别为新工作
        new_user_events = [{"step_index": 11, "type": "USER_INPUT", "content": "续派任务"}]
        self.assertTrue(daemon._has_post_report_activity(new_user_events, after_step=10))

        for real_tool, real_args in (
            ("run_command", {"CommandLine": "python -m unittest"}),
            ("edit_file", {"Path": "a.py"}),
            ("write_file", {"Path": "b.py"}),
            ("read_file", {"Path": "c.py"}),
        ):
            self.assertTrue(
                daemon._has_post_report_activity(
                    [{"step_index": 11, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": real_tool, "args": real_args}]}],
                    after_step=10,
                ),
                f"expected post-report activity for {real_tool}",
            )

        # 3) 端到端巡检验证：review + notified done 员工在 report-done 后仅调 update_steps/update_focus 不双推
        state = core.empty_state()
        state["active_company_id"] = "c1"
        state["companies"]["c1"] = {
            "company_id": "c1",
            "name": "NoDupCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-nd-1",
            "ceo_generation": 1,
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "研发",
                    "conversation_id": "conv-nd-1",
                    "status": "review",
                    "baseline_step": 0,
                    "dispatched_at": "2026-12-24T12:00:00Z",
                    "last_seen_step": 10,
                    "last_notified_step": 10,
                    "last_notified_state": "WORKER_DONE",
                    "last_report": {
                        "status": "done",
                        "summary": "已完成",
                        "reported_at": "2026-12-24T12:01:00Z",
                        "reported_at_step": 10,
                        "notified": True,
                    },
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)
        _write_jsonl(
            os.path.join(self.brain_root, "conv-nd-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-24T12:00:00Z", "content": "start"},
                {"step_index": 10, "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T12:01:00Z", "tool_calls": []},
                *only_ui_events,
            ],
        )
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "send_message_to_conversation") as mock_send:
            res = daemon.run_poll_cycle(self.state_dir, "c1", brain_root=self.brain_root, app_data_dir=self.app_data)
        self.assertEqual(res["new_events"], 0)
        mock_send.assert_not_called()

    def test_agents_md_slim_router_keeps_all_core_guards(self) -> None:
        agents_path = os.path.join(PLUGIN_ROOT, "rules", "AGENTS.md")
        with open(agents_path, "r", encoding="utf-8") as fh:
            txt = fh.read()
        self.assertLess(len(txt), 1200, f"AGENTS.md 应保持精简门控路由器，当前 {len(txt)} 字符")
        for token in (
            "<side_question>",
            "side_question_boundary",
            "【项目控制台工单】",
            "【总控台工单】",
            "【一人公司员工工单】",
            "readonly",
            "write-shared",
            "worktree",
            "report-done --summary-file",
            "【项目控制台交班】",
            "【项目控制台战报】",
            "ceo_conversation_id",
            "skills/project-console/SKILL.md",
            "invoke_subagent",
            "swarm",
            "schedule",
            "120s",
            "model-advice",
            "auto-switch",
            "--model",
            "全自动",
            "严禁在繁忙控制台直改插件源码",
        ):
            self.assertIn(token, txt, f"AGENTS.md 缺少核心门控词: {token}")
        # 已移除冗余速查表，避免与 SKILL.md 重复交规则税
        self.assertNotIn("高频核心命令速查", txt)

    def test_dispatch_count_lifecycle_and_skill_reuse_threshold(self) -> None:
        skill_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "SKILL.md")
        with open(skill_path, "r", encoding="utf-8") as fh:
            skill_txt = fh.read()
        self.assertIn("< 25%", skill_txt)
        self.assertIn("25%~40%", skill_txt)

        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="dc1", name="DispatchCountCo", workspace=self.repo_dir, ceo_id="ceo-dc-1", project_id="", pin=False, json=True))

        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-dc-1", "via": "StartCascade"}):
            rc_h = ctl.cmd_hire(Namespace(
                state_dir="", company_id="dc1", worker_id="dev-1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="首单",
                prompt="做第一步", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc_h, 0)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["dc1"]["workers"]["dev-1"]["dispatch_count"], 1)

        buf_d1 = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_d1.append
            rc_d1 = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="dc1", worker_id="dev-1", task_title="二单",
                prompt="做第二步", prompt_file=None, model=None, rework=False, force=False, json=True,
            ))
        self.assertEqual(rc_d1, 0)
        self.assertEqual(json.loads("".join(buf_d1))["dispatch_count"], 2)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["dc1"]["workers"]["dev-1"]["dispatch_count"], 2)

        # 老账本缺失 dispatch_count 时兼容从 1 起递增到 2
        st = core.load_state(self.state_dir)
        st["companies"]["dc1"]["workers"]["dev-1"].pop("dispatch_count", None)
        core.save_state(self.state_dir, st)

        buf_d2 = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_d2.append
            rc_d2 = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="dc1", worker_id="dev-1", task_title="老账本续派",
                prompt="继续", prompt_file=None, model=None, rework=False, force=False, json=True,
            ))
        self.assertEqual(rc_d2, 0)
        self.assertEqual(json.loads("".join(buf_d2))["dispatch_count"], 2)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["dc1"]["workers"]["dev-1"]["dispatch_count"], 2)

    def test_routine_console_turn_exempts_ticket_write_file_only(self) -> None:
        is_routine = core.console_analytics._is_routine_console_turn if hasattr(core, "console_analytics") else __import__("console_analytics")._is_routine_console_turn

        # 1) 控制台仅写 project-console/companies/.../tasks/*.md（Windows 反斜杠）+ 常规 check：常规轮次
        win_ticket_calls = [
            {"name": "write_file", "args": {"Path": r"C:\Users\Admin\.gemini\antigravity\project-console\companies\proj-1\tasks\t1.md", "Content": "hi"}},
            {"name": "run_command", "args": {"CommandLine": "python -B console_ctl.py check --all"}},
        ]
        self.assertTrue(is_routine("看看进展并写工单", win_ticket_calls))

        # 2) 正斜杠 tickets/*.md 也豁免
        posix_ticket_calls = [
            {"name": "write_file", "args": {"Path": "/tmp/project-console/companies/proj-2/tickets/job.md", "Content": "hi"}},
        ]
        self.assertTrue(is_routine("【项目控制台战报】继续处理", posix_ticket_calls))

        # 3) 业务代码路径 write_file 仍一律判为复杂轮次
        biz_calls = [
            {"name": "write_file", "args": {"Path": r"C:\repo\src\app.py", "Content": "x=1"}},
        ]
        self.assertFalse(is_routine("继续", biz_calls))

        # 4) 路径穿越 ../ 必须拒绝豁免
        traversal_calls = [
            {"name": "write_file", "args": {"Path": r"C:\x\project-console\companies\p1\tasks\..\..\evil.py", "Content": "x"}},
        ]
        self.assertFalse(is_routine("继续", traversal_calls))

        # 5) 含复杂关键词或混入 edit_file 仍判为复杂轮次
        self.assertFalse(is_routine("重构架构并发方案", win_ticket_calls))
        self.assertFalse(
            is_routine(
                "继续",
                [*win_ticket_calls, {"name": "edit_file", "args": {"Path": "src/a.py"}}],
            )
        )

    def test_handoff_ceo_commits_state_before_archiving_old(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="ord1", name="OrderCo", workspace=self.repo_dir, ceo_id="ceo-ord-1", project_id="", pin=False, json=True))

        timeline: List[str] = []
        state_snapshots: List[Dict[str, Any]] = []
        real_update_state = core.update_state

        def track_create(**kwargs):
            timeline.append("create_new")
            return {"ok": True, "new_conversation_id": "ceo-ord-2", "via": "StartCascade"}

        def track_upd(cid: str, **kwargs):
            if kwargs.get("archived") is True:
                timeline.append(f"archive:{cid}")
            else:
                timeline.append(f"unpin_rename:{cid}")
                self.assertNotIn("archived", kwargs)
                self.assertFalse(kwargs.get("pinned"))
                self.assertIn("[已交班]", kwargs.get("title", ""))
            return {"ok": True}

        def track_mr(cid: str, **kwargs):
            timeline.append(f"mark_read:{cid}")
            return {"ok": True}

        def track_update_state(s_dir: str, mutator):
            res = real_update_state(s_dir, mutator)
            c_snap = core.load_state(s_dir)["companies"]["ord1"]
            h_last = (c_snap.get("ceo_history") or [{}])[-1]
            state_snapshots.append({
                "ceo_conversation_id": c_snap["ceo_conversation_id"],
                "ceo_generation": c_snap["ceo_generation"],
                "archived": h_last.get("archived"),
                "has_archived_at": bool(h_last.get("archived_at")),
            })
            timeline.append(f"update_state:gen={c_snap['ceo_generation']}:arch={h_last.get('archived')}")
            return res

        buf = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", side_effect=track_create), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=track_upd), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", side_effect=track_mr), \
             mock.patch.object(core, "update_state", side_effect=track_update_state), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="ord1", summary="严格时序校验", summary_file=None,
                title="", archive_old=True, dry_run=False, json=True,
            ))

        self.assertEqual(rc, 0)
        res = json.loads("".join(buf))
        self.assertTrue(res["ok"])
        self.assertTrue(res["old_archived"])
        self.assertEqual(timeline, [
            "create_new",
            "unpin_rename:ceo-ord-1",
            "mark_read:ceo-ord-1",
            "update_state:gen=2:arch=False",
            "archive:ceo-ord-1",
            "update_state:gen=2:arch=True",
        ])
        self.assertEqual(state_snapshots[0]["ceo_conversation_id"], "ceo-ord-2")
        self.assertEqual(state_snapshots[0]["ceo_generation"], 2)
        self.assertFalse(state_snapshots[0]["archived"])
        self.assertFalse(state_snapshots[0]["has_archived_at"])
        self.assertTrue(state_snapshots[1]["archived"])
        self.assertTrue(state_snapshots[1]["has_archived_at"])

        # 验证 auto-switch 复用路径同样严格先落盘再归档
        neon_cfg = {
            "plan_execute": False,
            "plan_model": "MODEL_PLACEHOLDER_M532",
            "user_agent_spec": {"surface": "AGENT_SURFACE_HUB"},
            "user_config": {"plannerConfig": {"planModel": "MODEL_PLACEHOLDER_M532"}},
            "workspace_uris": [],
            "project_id": "proj-1",
            "environment_id": "",
        }
        with mock.patch.object(core, "extract_source_execution_config", return_value=neon_cfg):
            ctl.cmd_init(Namespace(state_dir="", company_id="ord_as", name="OrderAutoCo", workspace=self.repo_dir, ceo_id="ceo-oas-1", project_id="", pin=False, json=True))
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-oas-1", ".system_generated", "logs", "transcript_full.jsonl"),
            self._make_routine_events("MODEL_PLACEHOLDER_M532", 7, input_tokens=210000),
        )
        as_timeline: List[str] = []

        def track_as_upd(cid: str, **kwargs):
            as_timeline.append("archive" if kwargs.get("archived") is True else "unpin_rename")
            return {"ok": True}

        def track_as_mr(cid: str, **kwargs):
            as_timeline.append("mark_read")
            return {"ok": True}

        def track_as_state(s_dir: str, mutator):
            r = real_update_state(s_dir, mutator)
            h_last = (core.load_state(s_dir)["companies"]["ord_as"].get("ceo_history") or [{}])[-1]
            as_timeline.append(f"state:arch={h_last.get('archived')}")
            return r

        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=neon_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-oas-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=track_as_upd), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", side_effect=track_as_mr), \
             mock.patch.object(core, "update_state", side_effect=track_as_state), \
             mock.patch("sys.stdout"):
            rc_as = ctl.cmd_auto_switch(Namespace(state_dir="", company_id="ord_as", summary=None, summary_file=None, title="", dry_run=False, json=True))
        self.assertEqual(rc_as, 0)
        self.assertEqual(as_timeline, ["unpin_rename", "mark_read", "state:arch=False", "archive", "state:arch=True"])

    def test_handoff_ceo_survives_host_kill_on_archive(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}):
            ctl.cmd_init(Namespace(state_dir="", company_id="kill1", name="KillCo", workspace=self.repo_dir, ceo_id="ceo-k-1", project_id="", pin=False, json=True))

        def kill_on_archive(cid: str, **kwargs):
            if kwargs.get("archived") is True:
                raise SystemExit(137)
            return {"ok": True}

        summaries = {"ceo-k-1": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T13:00:00.000Z", "annotations": {}}}
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-k-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=kill_on_archive) as mock_upd, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as mock_mr:
            with self.assertRaises(SystemExit) as ctx:
                ctl.cmd_handoff_ceo(Namespace(
                    state_dir="", company_id="kill1", summary="模拟自归档13ms被强杀", summary_file=None,
                    title="", archive_old=True, dry_run=False, json=True,
                ))
        self.assertEqual(ctx.exception.code, 137)
        # 被强杀时核心账本已提前原子落盘，绝不滞留旧班
        comp_after = core.load_state(self.state_dir)["companies"]["kill1"]
        self.assertEqual(comp_after["ceo_conversation_id"], "ceo-k-2")
        self.assertEqual(comp_after["ceo_generation"], 2)
        hist = comp_after["ceo_history"][-1]
        self.assertEqual(hist["conversation_id"], "ceo-k-1")
        self.assertEqual(hist["generation"], 1)
        self.assertFalse(hist["archived"])
        self.assertNotIn("archived_at", hist)
        self.assertTrue(hist["marked_read"])
        # 旧窗已先完成非归档取消置顶/改名和消蓝点
        self.assertEqual(mock_upd.call_count, 2)
        self.assertFalse(mock_upd.call_args_list[0].kwargs.get("pinned"))
        self.assertNotIn("archived", mock_upd.call_args_list[0].kwargs)
        self.assertTrue(mock_upd.call_args_list[1].kwargs.get("archived"))
        mock_mr.assert_called_once_with("ceo-k-1", last_modified_time="2026-12-24T13:00:00.000Z")

    def test_cleanup_handoffs_idempotent_backfill_when_host_already_archived(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "bf1"
        state["companies"]["bf1"] = {
            "company_id": "bf1",
            "name": "BackfillCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-bf-active",
            "ceo_generation": 3,
            "ceo_history": [
                {"generation": 1, "conversation_id": "ceo-bf-old-read", "handed_off_at": "2026-12-24T10:00:00Z", "archived": False},
                {"generation": 2, "conversation_id": "ceo-bf-old-unread", "handed_off_at": "2026-12-24T11:00:00Z", "archived": False},
            ],
            "workers": {},
        }
        core.save_state(self.state_dir, state)

        conv_states = {
            "ceo-bf-old-read": {"conversation": {"id": "ceo-bf-old-read", "annotations": {"title": "[已交班] BackfillCo #1", "pinned": False, "archived": True}}},
            "ceo-bf-old-unread": {"conversation": {"id": "ceo-bf-old-unread", "annotations": {"title": "[已交班] BackfillCo #2", "pinned": False, "archived": True}}},
        }
        summaries_before = {
            "ceo-bf-old-read": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T10:05:00.000Z", "annotations": {"lastUserViewTime": "2026-12-24T10:06:00.000Z"}},
            "ceo-bf-old-unread": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:05:00.000Z", "annotations": {}},
        }
        summaries_after = {
            "ceo-bf-old-read": summaries_before["ceo-bf-old-read"],
            "ceo-bf-old-unread": {"status": "CASCADE_RUN_STATUS_IDLE", "lastModifiedTime": "2026-12-24T11:05:00.000Z", "annotations": {"lastUserViewTime": "2026-12-24T11:06:00.000Z"}},
        }

        # 1) --dry-run 检出补标计划且零副作用
        buf_dry = []
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: conv_states[cid]), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries_before}), \
             mock.patch.object(core, "update_conversation_annotations") as mock_upd_dry, \
             mock.patch.object(core, "mark_conversation_read") as mock_mr_dry, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_dry.append
            rc_dry = ctl.cmd_cleanup_handoffs(Namespace(state_dir="", company_id="bf1", all_companies=False, dry_run=True, json=True))
        self.assertEqual(rc_dry, 0)
        res_dry = json.loads("".join(buf_dry))
        self.assertEqual(res_dry["planned_count"], 2)
        actions_by_id = {p["conversation_id"]: p["actions"] for p in res_dry["planned"]}
        self.assertEqual(actions_by_id["ceo-bf-old-read"], ["backfill_archived"])
        self.assertEqual(actions_by_id["ceo-bf-old-unread"], ["mark_read", "backfill_archived"])
        mock_upd_dry.assert_not_called()
        mock_mr_dry.assert_not_called()

        # 2) 实跑首次：零多余归档 RPC，幂等补标并消未读蓝点
        buf_run1 = []
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: conv_states[cid]), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries_before}), \
             mock.patch.object(core, "update_conversation_annotations") as mock_upd1, \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as mock_mr1, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_run1.append
            rc_run1 = ctl.cmd_cleanup_handoffs(Namespace(state_dir="", company_id="bf1", all_companies=False, dry_run=False, json=True))
        self.assertEqual(rc_run1, 0)
        res_run1 = json.loads("".join(buf_run1))
        self.assertEqual(res_run1["cleaned_count"], 2)
        self.assertEqual(res_run1["error_count"], 0)
        mock_upd1.assert_not_called()
        mock_mr1.assert_called_once_with("ceo-bf-old-unread", last_modified_time="2026-12-24T11:05:00.000Z")
        hist_after = core.load_state(self.state_dir)["companies"]["bf1"]["ceo_history"]
        for entry in hist_after:
            self.assertTrue(entry["archived"])
            self.assertTrue(entry.get("archived_at"))
        self.assertTrue(hist_after[1]["marked_read"])

        # 3) 实跑第二次：完全幂等，全部落入 already_clean 且零写 RPC
        buf_run2 = []
        with mock.patch.object(core, "fetch_conversation_state", side_effect=lambda cid: conv_states[cid]), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries_after}), \
             mock.patch.object(core, "update_conversation_annotations") as mock_upd2, \
             mock.patch.object(core, "mark_conversation_read") as mock_mr2, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_run2.append
            rc_run2 = ctl.cmd_cleanup_handoffs(Namespace(state_dir="", company_id="bf1", all_companies=False, dry_run=False, json=True))
        self.assertEqual(rc_run2, 0)
        res_run2 = json.loads("".join(buf_run2))
        self.assertEqual(res_run2["cleaned_count"], 0)
        self.assertEqual(res_run2["already_clean_count"], 2)
        self.assertEqual(res_run2["error_count"], 0)
        mock_upd2.assert_not_called()
        mock_mr2.assert_not_called()

    def test_unified_console_title_format_across_all_entrypoints(self) -> None:
        # 1) 辅助函数返回细半角方括号统一标准格式
        self.assertEqual(ctl._format_console_title("WebApp", 4), "[项目控制台] WebApp #4")
        self.assertEqual(ctl._format_console_title("DemoApp", 3), "[项目控制台] DemoApp #3")
        self.assertEqual(ctl._format_handed_off_title("中文示例项目", 6), "[已交班] 中文示例项目 #6")

        # 2) init --pin 使用统一格式（初始第 1 代）
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-1", "environment_id": ""}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_init_upd:
            rc_init = ctl.cmd_init(Namespace(
                state_dir="", company_id="title-co", name="中文示例项目", workspace=self.repo_dir,
                ceo_id="ceo-title-1", project_id="", pin=True, json=True,
            ))
        self.assertEqual(rc_init, 0)
        self.assertEqual(mock_init_upd.call_args.kwargs.get("title"), "[项目控制台] 中文示例项目 #1")
        self.assertTrue(mock_init_upd.call_args.kwargs.get("pinned"))

        # 3) handoff-ceo 未传 --title 自动生成 #2，旧窗自动改名 [已交班] ... #1
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-title-2", "via": "StartCascade"}) as mock_hceo_create, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_hceo_upd, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}):
            rc_hceo = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="title-co", summary="交班验证", summary_file=None,
                title="", model=None, apply_advice=False, archive_old=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc_hceo, 0)
        self.assertEqual(mock_hceo_create.call_args.kwargs.get("title"), "[项目控制台] 中文示例项目 #2")
        self.assertEqual(mock_hceo_upd.call_args_list[0].kwargs.get("title"), "[已交班] 中文示例项目 #1")

        # 4) auto-switch 达标自动切模时未传 --title 生成 #3，旧窗改名 [已交班] ... #2
        fake_advice = {
            "auto_eligible": True,
            "auto_action": "downgrade",
            "auto_switch_enabled": True,
            "recommended_model": "helium-high",
            "recommended_model_label": "Gemini Helium (High)",
            "current_model_label": "Gemini Neon (High)",
            "roi_gate_reason": "测试达标",
        }
        with mock.patch.object(core, "recommend_console_model", return_value=fake_advice), \
             mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-title-3", "via": "StartCascade"}) as mock_as_create, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as mock_as_upd, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}):
            rc_as = ctl.cmd_auto_switch(Namespace(
                state_dir="", company_id="title-co", summary=None, summary_file=None,
                title="", dry_run=False, json=True,
            ))
        self.assertEqual(rc_as, 0)
        self.assertEqual(mock_as_create.call_args.kwargs.get("title"), "[项目控制台] 中文示例项目 #3")
        self.assertEqual(mock_as_upd.call_args_list[0].kwargs.get("title"), "[已交班] 中文示例项目 #2")

    def test_console_title_hard_lock_parser_and_override(self) -> None:
        # 1) argparse 兼容保留 --title，并新增默认 False 的 --allow-custom-title
        parser = ctl.build_parser()
        p_h_def = parser.parse_args(["handoff-ceo", "--summary", "交班", "--title", "任意非标标题"])
        self.assertEqual(p_h_def.title, "任意非标标题")
        self.assertFalse(p_h_def.allow_custom_title)
        p_h_allow = parser.parse_args(["handoff-ceo", "--summary", "交班", "--title", "自定义名", "--allow-custom-title"])
        self.assertTrue(p_h_allow.allow_custom_title)

        p_a_def = parser.parse_args(["auto-switch", "--title", "任意非标标题"])
        self.assertEqual(p_a_def.title, "任意非标标题")
        self.assertFalse(p_a_def.allow_custom_title)
        p_a_allow = parser.parse_args(["auto-switch", "--title", "自定义名", "--allow-custom-title"])
        self.assertTrue(p_a_allow.allow_custom_title)

        # 初始化测试项目（第 1 班）
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "proj-lock", "environment_id": ""}):
            rc_init = ctl.cmd_init(Namespace(
                state_dir="", company_id="lock-co", name="示例项目", workspace=self.repo_dir,
                ceo_id="ceo-lock-1", project_id="", pin=False, json=True,
            ))
        self.assertEqual(rc_init, 0)

        # 2) handoff-ceo 未带 --allow-custom-title 传非标标题：强制忽略并输出 stderr 提示与 JSON ignored_custom_title
        out_buf: list[str] = []
        err_buf: list[str] = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-lock-2", "via": "StartCascade"}) as mock_h_create, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out, \
             mock.patch("sys.stderr") as fake_err:
            fake_out.write.side_effect = out_buf.append
            fake_err.write.side_effect = err_buf.append
            rc_h_ign = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="lock-co", summary="交班硬锁", summary_file=None,
                title="任意非标名", model=None, apply_advice=False, archive_old=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc_h_ign, 0)
        self.assertEqual(mock_h_create.call_args.kwargs.get("title"), "[项目控制台] 示例项目 #2")
        res_h_ign = json.loads("".join(out_buf))
        self.assertEqual(res_h_ign["new_title"], "[项目控制台] 示例项目 #2")
        self.assertEqual(res_h_ign["ignored_custom_title"], "任意非标名")
        self.assertIn("任意非标名", "".join(err_buf))
        self.assertIn("--allow-custom-title", "".join(err_buf))

        # 3) handoff-ceo 同时传 --allow-custom-title 与非标标题：正常采用自定义标题且无 ignored_custom_title
        out_buf2: list[str] = []
        err_buf2: list[str] = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-lock-3", "via": "StartCascade"}) as mock_h_allow, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out, \
             mock.patch("sys.stderr") as fake_err:
            fake_out.write.side_effect = out_buf2.append
            fake_err.write.side_effect = err_buf2.append
            rc_h_allow = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="lock-co", summary="交班显式覆盖", summary_file=None,
                title="自定义名", allow_custom_title=True, model=None, apply_advice=False,
                archive_old=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc_h_allow, 0)
        self.assertEqual(mock_h_allow.call_args.kwargs.get("title"), "自定义名")
        res_h_allow = json.loads("".join(out_buf2))
        self.assertEqual(res_h_allow["new_title"], "自定义名")
        self.assertNotIn("ignored_custom_title", res_h_allow)
        self.assertEqual("".join(err_buf2), "")

        # 4) auto-switch 达标时：未带 --allow-custom-title 强制忽略（含 dry-run 与真实执行），显式允许则透传生效
        fake_advice = {
            "auto_eligible": True,
            "auto_action": "downgrade",
            "auto_switch_enabled": True,
            "recommended_model": "helium-high",
            "recommended_model_label": "Gemini Helium (High)",
            "current_model_label": "Gemini Neon (High)",
            "roi_gate_reason": "测试达标",
        }
        dry_out_buf: list[str] = []
        dry_err_buf: list[str] = []
        with mock.patch.object(core, "recommend_console_model", return_value=fake_advice), \
             mock.patch("sys.stdout") as fake_out, \
             mock.patch("sys.stderr") as fake_err:
            fake_out.write.side_effect = dry_out_buf.append
            fake_err.write.side_effect = dry_err_buf.append
            rc_as_dry = ctl.cmd_auto_switch(Namespace(
                state_dir="", company_id="lock-co", summary=None, summary_file=None,
                title="旧版非标标题", allow_custom_title=False, dry_run=True, json=True,
            ))
        self.assertEqual(rc_as_dry, 0)
        res_as_dry = json.loads("".join(dry_out_buf))
        self.assertEqual(res_as_dry["new_title"], "[项目控制台] 示例项目 #4")
        self.assertEqual(res_as_dry["ignored_custom_title"], "旧版非标标题")
        self.assertIn("旧版非标标题", "".join(dry_err_buf))

        as_out_buf: list[str] = []
        as_err_buf: list[str] = []
        with mock.patch.object(core, "recommend_console_model", return_value=fake_advice), \
             mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-lock-4", "via": "StartCascade"}) as mock_as_ign, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out, \
             mock.patch("sys.stderr") as fake_err:
            fake_out.write.side_effect = as_out_buf.append
            fake_err.write.side_effect = as_err_buf.append
            rc_as_ign = ctl.cmd_auto_switch(Namespace(
                state_dir="", company_id="lock-co", summary=None, summary_file=None,
                title="旧版非标标题", dry_run=False, json=True,
            ))
        self.assertEqual(rc_as_ign, 0)
        self.assertEqual(mock_as_ign.call_args.kwargs.get("title"), "[项目控制台] 示例项目 #4")
        res_as_ign = json.loads("".join(as_out_buf))
        self.assertEqual(res_as_ign["new_title"], "[项目控制台] 示例项目 #4")
        self.assertEqual(res_as_ign["ignored_custom_title"], "旧版非标标题")
        self.assertIn("旧版非标标题", "".join(as_err_buf))

        as_allow_buf: list[str] = []
        as_allow_err: list[str] = []
        with mock.patch.object(core, "recommend_console_model", return_value=fake_advice), \
             mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-lock-5", "via": "StartCascade"}) as mock_as_allow, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out, \
             mock.patch("sys.stderr") as fake_err:
            fake_out.write.side_effect = as_allow_buf.append
            fake_err.write.side_effect = as_allow_err.append
            rc_as_allow = ctl.cmd_auto_switch(Namespace(
                state_dir="", company_id="lock-co", summary=None, summary_file=None,
                title="自定义名", allow_custom_title=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc_as_allow, 0)
        self.assertEqual(mock_as_allow.call_args.kwargs.get("title"), "自定义名")
        res_as_allow = json.loads("".join(as_allow_buf))
        self.assertEqual(res_as_allow["new_title"], "自定义名")
        self.assertNotIn("ignored_custom_title", res_as_allow)
        self.assertEqual("".join(as_allow_err), "")

        # 5) 传与标准标题完全一致的 --title（未加 --allow-custom-title）：不触发忽略提示或 ignored_custom_title
        same_buf: list[str] = []
        same_err: list[str] = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-lock-6", "via": "StartCascade"}) as mock_h_same, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out, \
             mock.patch("sys.stderr") as fake_err:
            fake_out.write.side_effect = same_buf.append
            fake_err.write.side_effect = same_err.append
            rc_same = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="lock-co", summary="交班同标", summary_file=None,
                title="[项目控制台] 示例项目 #6", allow_custom_title=False, model=None,
                apply_advice=False, archive_old=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc_same, 0)
        self.assertEqual(mock_h_same.call_args.kwargs.get("title"), "[项目控制台] 示例项目 #6")
        res_same = json.loads("".join(same_buf))
        self.assertNotIn("ignored_custom_title", res_same)
        self.assertEqual("".join(same_err), "")

        # 6) 非 JSON 模式下忽略非标标题也会在文本输出包含提示
        txt_out_buf: list[str] = []
        txt_err_buf: list[str] = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-lock-7", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out, \
             mock.patch("sys.stderr") as fake_err:
            fake_out.write.side_effect = txt_out_buf.append
            fake_err.write.side_effect = txt_err_buf.append
            rc_txt = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="lock-co", summary="非JSON提示", summary_file=None,
                title="旧版标题文本", allow_custom_title=False, model=None,
                apply_advice=False, archive_old=True, dry_run=False, json=False,
            ))
        self.assertEqual(rc_txt, 0)
        self.assertIn("旧版标题文本", "".join(txt_out_buf))
        self.assertIn("--allow-custom-title", "".join(txt_out_buf))
        self.assertIn("旧版标题文本", "".join(txt_err_buf))

    def test_to_repo_rel_norm_resolves_short_and_long_paths(self) -> None:
        # 模拟 Windows 8.3 短路径（如 RUNNER~1）与 git 返回的长路径（如 runneradmin）混用
        root_parent = os.path.dirname(self.repo_dir)
        short_base = os.path.join(root_parent, "RUNNER~1", "repo")
        long_base = os.path.join(root_parent, "runneradmin", "repo")
        short_file = os.path.join(short_base, "src", "app.py")
        long_file = os.path.join(long_base, "src", "app.py")

        def _fake_realpath(p: str) -> str:
            return p.replace("RUNNER~1", "runneradmin")

        with mock.patch("os.path.realpath", side_effect=_fake_realpath):
            self.assertEqual(core._to_repo_rel_norm(short_file, long_base), "src/app.py")
            self.assertEqual(core._to_repo_rel_norm(long_file, short_base), "src/app.py")
            # 模拟大小写不敏感平台下的目录与文件名大小写差异
            upper_short = os.path.join(root_parent, "RUNNER~1", "repo", "Docs", "README.md")
            with mock.patch("os.path.normcase", side_effect=lambda s: s.lower()):
                self.assertEqual(core._to_repo_rel_norm(upper_short, long_base), "docs/readme.md")

    def test_console_activity_badge_format_and_idempotent_strip(self) -> None:
        base = "[项目控制台] DemoApp #2"
        # 无尾标与各状态格式
        self.assertEqual(core.strip_console_activity_badge(base), base)
        self.assertEqual(core.strip_console_activity_badge(""), "")
        self.assertEqual(core.format_console_activity_title(base, 0, 0), base)
        self.assertEqual(core.format_console_activity_title(base, -1, 0), base)
        self.assertEqual(core.format_console_activity_title(base, 1, 0), f"{base} · 👥1")
        self.assertEqual(core.format_console_activity_title(base, 0, 2), f"{base} · 🔴2")
        self.assertEqual(core.format_console_activity_title(base, 3, 1), f"{base} · 👥3 🔴1")

        # 幂等剥离（防叠罗汉）
        stacked = f"{base} · 👥1 · 👥2 · 🔴1 · 👥3 🔴2"
        once = core.strip_console_activity_badge(stacked)
        twice = core.strip_console_activity_badge(once)
        self.assertEqual(once, base)
        self.assertEqual(twice, base)
        # 重复挂载也绝不叠罗汉
        rebadged = core.format_console_activity_title(f"{base} · 👥1 · 🔴2", 2, 0)
        self.assertEqual(rebadged, f"{base} · 👥2")
        # 保留标题中间的间隔号
        mid_dot = "[项目控制台] Demo · Lab #3"
        self.assertEqual(core.strip_console_activity_badge(f"{mid_dot} · 👥1 🔴2"), mid_dot)
        # 标准标题与已交班标题绝不带尾标
        self.assertEqual(core.format_console_title("DemoApp · 👥2", 4), "[项目控制台] DemoApp #4")
        self.assertEqual(core.format_handed_off_title("DemoApp · 🔴1", 3), "[已交班] DemoApp #3")

        # 兼容剥离历史旧尾标并平滑切换为新图标或纯净标题
        self.assertEqual(core.strip_console_activity_badge(f"{base} · ⏳1"), base)
        self.assertEqual(core.strip_console_activity_badge(f"{base} · ⚠1"), base)
        self.assertEqual(core.strip_console_activity_badge(f"{base} · ⏳2 ⚠1"), base)
        self.assertEqual(core.format_console_activity_title(f"{base} · ⏳1", 0, 0), base)
        self.assertEqual(core.format_console_activity_title(f"{base} · ⚠1", 0, 0), base)
        self.assertEqual(core.format_console_activity_title(f"{base} · ⏳2 ⚠1", 0, 0), base)
        self.assertEqual(core.format_console_activity_title(f"{base} · ⏳1", 2, 0), f"{base} · 👥2")
        self.assertEqual(core.format_console_activity_title(f"{base} · ⚠1", 0, 3), f"{base} · 🔴3")
        self.assertEqual(core.format_console_activity_title(f"{base} · ⏳2 ⚠1", 1, 2), f"{base} · 👥1 🔴2")
        # 新旧混叠同样幂等剥离
        mixed_stacked = f"{base} · ⏳1 · 👥2 · ⚠1 · 🔴1 · ⏳2 ⚠1 · 👥3 🔴2"
        self.assertEqual(core.strip_console_activity_badge(mixed_stacked), base)
        self.assertEqual(core.format_console_title("DemoApp · ⏳2", 4), "[项目控制台] DemoApp #4")
        self.assertEqual(core.format_handed_off_title("DemoApp · ⚠1", 3), "[已交班] DemoApp #3")

        # 仅统计非 archived 的 working / blocked
        comp = {
            "workers": {
                "a": {"status": "working"},
                "b": {"status": "working"},
                "c": {"status": "blocked"},
                "d": {"status": "review"},
                "e": {"status": "idle"},
                "f": {"status": "archived"},
            }
        }
        self.assertEqual(core.count_console_activity_workers(comp), (2, 1))
        self.assertEqual(core.count_console_activity_workers({"workers": {}}), (0, 0))

    def test_sync_console_activity_badge_transitions_zero_rpc_and_custom_title(self) -> None:
        st = core.empty_state()
        st["active_company_id"] = "badge-co"
        st["companies"]["badge-co"] = {
            "company_id": "badge-co",
            "name": "DemoApp",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-badge-1",
            "ceo_generation": 1,
            "workers": {},
        }
        core.save_state(self.state_dir, st)

        # 0) 从未挂标且全员空闲：0 RPC、0 刷盘
        with mock.patch.object(core, "fetch_conversation_state") as m_fetch, \
             mock.patch.object(core, "fetch_all_trajectory_summaries") as m_traj, \
             mock.patch.object(core, "update_conversation_annotations") as m_upd, \
             mock.patch.object(core, "update_state") as m_save:
            r0 = core.sync_console_activity_badge(self.state_dir, "badge-co")
        self.assertTrue(r0["ok"])
        self.assertFalse(r0["changed"])
        m_fetch.assert_not_called()
        m_traj.assert_not_called()
        m_upd.assert_not_called()
        m_save.assert_not_called()

        custom_base = "[自定义标题] 我的控制台"
        fake_conv = {"conversation": {"id": "ceo-badge-1", "annotations": {"title": custom_base}}}
        fake_read_traj = {
            "ok": True,
            "summaries": {
                "ceo-badge-1": {
                    "status": "CASCADE_RUN_STATUS_IDLE",
                    "lastModifiedTime": "2026-12-24T10:00:00.000Z",
                    "annotations": {
                        "lastUserViewTime": "2026-12-24T10:01:00.000Z",
                        "markedAsUnread": False,
                    },
                }
            },
        }

        def _set_statuses(status_map: dict[str, str]) -> None:
            def _mut(s: dict) -> None:
                ws = s["companies"]["badge-co"]["workers"]
                ws.clear()
                for k, v in status_map.items():
                    ws[k] = {"worker_id": k, "status": v}
            core.update_state(self.state_dir, _mut)

        transitions = [
            ({"w1": "working"}, f"{custom_base} · 👥1"),
            ({"w1": "working", "w2": "working"}, f"{custom_base} · 👥2"),
            ({"w1": "working", "w2": "blocked"}, f"{custom_base} · 👥1 🔴1"),
            ({"w1": "review", "w2": "blocked"}, f"{custom_base} · 🔴1"),
            ({"w1": "idle", "w2": "idle"}, custom_base),
        ]
        for idx, (status_map, expected_title) in enumerate(transitions):
            _set_statuses(status_map)
            with mock.patch.object(core, "fetch_conversation_state", return_value=fake_conv) as m_fetch, \
                 mock.patch.object(core, "fetch_all_trajectory_summaries", return_value=fake_read_traj), \
                 mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_upd, \
                 mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as m_mr:
                res = core.sync_console_activity_badge(self.state_dir, "badge-co")
            self.assertTrue(res["ok"])
            self.assertTrue(res["changed"])
            self.assertEqual(res["title"], expected_title)
            m_upd.assert_called_once_with("ceo-badge-1", title=expected_title)
            # 改名后未触发假蓝点 -> 0 次多余 mark_conversation_read
            m_mr.assert_not_called()
            # 仅第一次查 GetConversation 获取基础标题，后续复用缓存
            if idx > 0:
                m_fetch.assert_not_called()

            # 无跳变再次同步：0 RPC、0 刷盘
            with mock.patch.object(core, "fetch_conversation_state") as m_f2, \
                 mock.patch.object(core, "fetch_all_trajectory_summaries") as m_t2, \
                 mock.patch.object(core, "update_conversation_annotations") as m_u2, \
                 mock.patch.object(core, "update_state") as m_s2:
                res_noop = core.sync_console_activity_badge(self.state_dir, "badge-co")
            self.assertTrue(res_noop["ok"])
            self.assertFalse(res_noop["changed"])
            m_f2.assert_not_called()
            m_t2.assert_not_called()
            m_u2.assert_not_called()
            m_s2.assert_not_called()

        # 基础标题缺失时自动回退标准格式 [项目控制台] DemoApp #1
        def _clear_cache_and_work(s: dict) -> None:
            c = s["companies"]["badge-co"]
            c.pop("activity_badge_state", None)
            c["workers"] = {"w1": {"worker_id": "w1", "status": "working"}}

        core.update_state(self.state_dir, _clear_cache_and_work)
        with mock.patch.object(core, "fetch_conversation_state", return_value={"error": "offline"}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_fb:
            r_fb = core.sync_console_activity_badge(self.state_dir, "badge-co")
        self.assertTrue(r_fb["ok"])
        self.assertEqual(r_fb["title"], "[项目控制台] DemoApp #1 · 👥1")
        m_fb.assert_called_once_with("ceo-badge-1", title="[项目控制台] DemoApp #1 · 👥1")

        # 服务端残留旧尾标且缓存持有旧图标时，自动剥离旧尾标并平滑切换为新图标
        def _seed_legacy_cache_and_work(s: dict) -> None:
            c = s["companies"]["badge-co"]
            c["workers"] = {"w1": {"worker_id": "w1", "status": "working"}}
            c["activity_badge_state"] = {
                "ceo_conversation_id": "ceo-badge-1",
                "working_count": 1,
                "blocked_count": 0,
                "base_title": "[项目控制台] DemoApp #1",
                "title": "[项目控制台] DemoApp #1 · ⏳1",
                "dirty": False,
            }

        core.update_state(self.state_dir, _seed_legacy_cache_and_work)
        legacy_conv = {"conversation": {"id": "ceo-badge-1", "annotations": {"title": "[项目控制台] DemoApp #1 · ⏳1"}}}
        with mock.patch.object(core, "fetch_conversation_state", return_value=legacy_conv), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_mig:
            r_mig = core.sync_console_activity_badge(self.state_dir, "badge-co")
        self.assertTrue(r_mig["ok"])
        self.assertTrue(r_mig["changed"])
        self.assertEqual(r_mig["title"], "[项目控制台] DemoApp #1 · 👥1")
        m_mig.assert_called_once_with("ceo-badge-1", title="[项目控制台] DemoApp #1 · 👥1")

    def test_sync_console_activity_badge_unread_guard_and_error_degrade(self) -> None:
        st = core.empty_state()
        st["active_company_id"] = "ug-co"
        st["companies"]["ug-co"] = {
            "company_id": "ug-co",
            "name": "GuardApp",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-ug-1",
            "ceo_generation": 1,
            "workers": {"w1": {"worker_id": "w1", "status": "working"}},
        }
        core.save_state(self.state_dir, st)

        # 1) 改名前原本已未读（真实未读战报蓝点）：绝不误消！
        unread_traj = {
            "ok": True,
            "summaries": {
                "ceo-ug-1": {
                    "status": "CASCADE_RUN_STATUS_IDLE",
                    "lastModifiedTime": "2026-12-24T10:05:00.000Z",
                    "annotations": {
                        "lastUserViewTime": "2026-12-24T10:01:00.000Z",
                        "markedAsUnread": True,
                    },
                }
            },
        }
        with mock.patch.object(core, "fetch_conversation_state", return_value={}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value=unread_traj), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as m_mr1:
            r1 = core.sync_console_activity_badge(self.state_dir, "ug-co")
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["unread_guard_cleared"])
        m_mr1.assert_not_called()

        # 2) 改名前已读，改名后异常触发假蓝点（lastModifiedTime 被刷新）：精准消除 1 次
        read_before = {
            "ok": True,
            "summaries": {
                "ceo-ug-1": {
                    "status": "CASCADE_RUN_STATUS_IDLE",
                    "lastModifiedTime": "2026-12-24T10:00:00.000Z",
                    "annotations": {
                        "lastUserViewTime": "2026-12-24T10:01:00.000Z",
                        "markedAsUnread": False,
                    },
                }
            },
        }
        unread_after = {
            "ok": True,
            "summaries": {
                "ceo-ug-1": {
                    "status": "CASCADE_RUN_STATUS_IDLE",
                    "lastModifiedTime": "2026-12-24T10:02:00.000Z",
                    "annotations": {
                        "lastUserViewTime": "2026-12-24T10:01:00.000Z",
                        "markedAsUnread": False,
                    },
                }
            },
        }
        core.update_state(self.state_dir, lambda s: s["companies"]["ug-co"]["workers"].clear())
        with mock.patch.object(core, "fetch_all_trajectory_summaries", side_effect=[read_before, unread_after]), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}) as m_mr2:
            r2 = core.sync_console_activity_badge(self.state_dir, "ug-co")
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["unread_guard_cleared"])
        m_mr2.assert_called_once_with("ceo-ug-1", last_modified_time="2026-12-24T10:02:00.000Z")

        # 3) RPC 抛异常或返回 error：降级容错绝不抛出异常，并标记 dirty=True 脏缓存防卡死
        core.update_state(
            self.state_dir,
            lambda s: s["companies"]["ug-co"]["workers"].__setitem__("w2", {"worker_id": "w2", "status": "working"}),
        )
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=RuntimeError("boom")):
            r3 = core.sync_console_activity_badge(self.state_dir, "ug-co")
        self.assertFalse(r3["ok"])
        self.assertFalse(r3["changed"])
        self.assertTrue(r3["dirty"])
        self.assertIn("RuntimeError", r3["error"])
        cached_after_err = core.load_state(self.state_dir)["companies"]["ug-co"]["activity_badge_state"]
        self.assertTrue(cached_after_err["dirty"])
        self.assertIsNone(cached_after_err["working_count"])
        self.assertIsNone(cached_after_err["blocked_count"])

    def test_activity_badge_lifecycle_hooks_ctl_daemon_and_handoff(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={"workspace_uris": [], "project_id": "p1", "environment_id": ""}):
            rc_init = ctl.cmd_init(Namespace(
                state_dir="", company_id="lc-co", name="LifeCo", workspace=self.repo_dir,
                ceo_id="ceo-lc-1", project_id="", pin=False, json=True,
            ))
        self.assertEqual(rc_init, 0)

        # 1) hire 0 延迟挂标 · 👥1
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-lc-1", "via": "StartCascade"}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_hire_upd:
            rc_hire = ctl.cmd_hire(Namespace(
                state_dir="", company_id="lc-co", worker_id="dev1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="实现特性",
                prompt="开工", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc_hire, 0)
        m_hire_upd.assert_called_once_with("ceo-lc-1", title="[项目控制台] LifeCo #1 · 👥1")

        # 1b) hire 时挂标 RPC 抛异常也绝不阻断主命令返回 0
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-lc-err", "via": "StartCascade"}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=RuntimeError("rpc down")):
            rc_hire_err = ctl.cmd_hire(Namespace(
                state_dir="", company_id="lc-co", worker_id="dev2", role="dev", display_role="研发2",
                mode="readonly", workspace="", branch="", task_title="容错验证",
                prompt="开工", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc_hire_err, 0)
        # 清理 dev2 以便后续仅针对 dev1 验证 1 -> 0 还原
        core.update_state(self.state_dir, lambda s: s["companies"]["lc-co"]["workers"].pop("dev2", None))

        # 2) daemon 巡检识别完工转 review -> 自动还原纯净标题
        _write_jsonl(
            os.path.join(self.brain_root, "w-lc-1", ".system_generated", "logs", "transcript_full.jsonl"),
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-23T14:00:00Z", "content": "go"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T14:01:00Z", "content": "done"},
            ],
        )

        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"id": "w-lc-1", "state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_d_upd, \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}):
            poll_res = daemon.run_poll_cycle(
                state_dir=self.state_dir,
                company_id="lc-co",
                brain_root=self.brain_root,
                app_data_dir=self.app_data,
                debounce_seconds=0,
            )
        self.assertTrue(poll_res["ok"])
        self.assertTrue(poll_res["title_badge_changed"])
        m_d_upd.assert_called_once_with("ceo-lc-1", title="[项目控制台] LifeCo #1")

        # 3) dispatch 0 延迟重新挂标 · 👥1；audit --accept 0 延迟还原纯净标题
        with mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_disp_upd:
            rc_disp = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="lc-co", worker_id="dev1", task_title="续派",
                prompt="继续", prompt_file=None, rework=False, force=True, json=True,
            ))
        self.assertEqual(rc_disp, 0)
        m_disp_upd.assert_called_once_with("ceo-lc-1", title="[项目控制台] LifeCo #1 · 👥1")

        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"id": "w-lc-1", "state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_aud_upd:
            rc_aud = ctl.cmd_audit(Namespace(
                state_dir="", company_id="lc-co", worker_id="dev1", accept=True, release_lock=False, json=True,
            ))
        self.assertEqual(rc_aud, 0)
        m_aud_upd.assert_called_once_with("ceo-lc-1", title="[项目控制台] LifeCo #1")

        # 4) handoff-ceo 即使 --allow-custom-title 误传尾标，新旧窗口均绝不携带动态尾标
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-lc-2", "via": "StartCascade"}) as m_hc, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_hu, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}):
            rc_hc = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="lc-co", summary="交班纯净标题", summary_file=None,
                title="[自定义] LifeCo #2 · 👥3 🔴1", allow_custom_title=True, model=None,
                apply_advice=False, archive_old=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc_hc, 0)
        self.assertEqual(m_hc.call_args.kwargs.get("title"), "[自定义] LifeCo #2")
        self.assertEqual(m_hu.call_args_list[0].kwargs.get("title"), "[已交班] LifeCo #1")

        # 5) archive-worker 归档后把工作中的员工移出计数并还原标题
        core.update_state(
            self.state_dir,
            lambda s: s["companies"]["lc-co"]["workers"]["dev1"].__setitem__("status", "working"),
        )
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"id": "w-lc-1", "state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_arch_upd:
            rc_sync_first = core.sync_console_activity_badge(self.state_dir, "lc-co")
            self.assertTrue(rc_sync_first["ok"])
            self.assertEqual(rc_sync_first["title"], "[自定义] LifeCo #2 · 👥1")
            m_arch_upd.reset_mock()
            rc_arch = ctl.cmd_archive_worker(Namespace(
                state_dir="", company_id="lc-co", worker_id="dev1", force=True, json=True,
            ))
        self.assertEqual(rc_arch, 0)
        self.assertEqual(m_arch_upd.call_args_list[-1].args, ("ceo-lc-2",))
        self.assertEqual(m_arch_upd.call_args_list[-1].kwargs, {"title": "[自定义] LifeCo #2"})

    def test_sync_console_activity_badge_timeout_dirty_cache_self_heal(self) -> None:
        base = "[项目控制台] SelfHeal #1"
        server_state = {"title": base}
        st = core.empty_state()
        st["active_company_id"] = "sh-co"
        st["companies"]["sh-co"] = {
            "company_id": "sh-co",
            "name": "SelfHeal",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-sh-1",
            "ceo_generation": 1,
            "workers": {"w1": {"worker_id": "w1", "status": "working"}},
            "ceo_history": [
                {"generation": 0, "conversation_id": "ceo-sh-0", "archived": True},
            ],
        }
        core.save_state(self.state_dir, st)

        def _fake_fetch(cid: str):
            if cid == "ceo-sh-0":
                return {
                    "conversation": {
                        "id": "ceo-sh-0",
                        "annotations": {"title": "[已交班] SelfHeal #0 · ⏳2", "archived": True, "pinned": False},
                    }
                }
            return {"conversation": {"id": cid, "annotations": {"title": server_state["title"]}}}

        # 1) working=1 时服务端实际挂上了 · 👥1，但客户端 RPC 返回 timeout error -> 必须标脏缓存
        def _timeout_but_applied(cid: str, title: str = ""):
            server_state["title"] = title
            return {"error": "TimeoutError: timed out"}

        with mock.patch.object(core, "fetch_conversation_state", side_effect=_fake_fetch), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=_timeout_but_applied):
            r_err = core.sync_console_activity_badge(self.state_dir, "sh-co")
        self.assertFalse(r_err["ok"])
        self.assertTrue(r_err["dirty"])
        self.assertEqual(server_state["title"], f"{base} · 👥1")
        dirty_cache = core.load_state(self.state_dir)["companies"]["sh-co"]["activity_badge_state"]
        self.assertTrue(dirty_cache["dirty"])
        self.assertIsNone(dirty_cache["working_count"])

        # 2) 员工完工回到 (0, 0)：普通同步绝不卡死，自动将服务端还原纯净原名并清脏标
        def _ok_upd(cid: str, title: str = ""):
            server_state["title"] = title
            return {"ok": True}

        core.update_state(self.state_dir, lambda s: s["companies"]["sh-co"]["workers"].clear())
        with mock.patch.object(core, "fetch_conversation_state", side_effect=_fake_fetch), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=_ok_upd) as m_heal:
            r_heal = core.sync_console_activity_badge(self.state_dir, "sh-co")
        self.assertTrue(r_heal["ok"])
        self.assertTrue(r_heal["changed"])
        self.assertEqual(server_state["title"], base)
        m_heal.assert_called_once_with("ceo-sh-1", title=base)
        healed_cache = core.load_state(self.state_dir)["companies"]["sh-co"]["activity_badge_state"]
        self.assertFalse(healed_cache["dirty"])
        self.assertEqual(healed_cache["working_count"], 0)

        # 3) force_restore_clean=True 绕过 (0, 0) 短路：服务端残余尾标（兼容历史旧 ⏳）立即还原；本已干净则 0 次改名 RPC
        server_state["title"] = f"{base} · ⏳1"
        with mock.patch.object(core, "fetch_conversation_state", side_effect=_fake_fetch), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=_ok_upd) as m_force:
            r_force = core.sync_console_activity_badge(self.state_dir, "sh-co", force_restore_clean=True)
        self.assertTrue(r_force["ok"])
        self.assertTrue(r_force["changed"])
        self.assertEqual(server_state["title"], base)
        m_force.assert_called_once_with("ceo-sh-1", title=base)

        with mock.patch.object(core, "fetch_conversation_state", side_effect=_fake_fetch), \
             mock.patch.object(core, "update_conversation_annotations") as m_noop:
            r_clean = core.sync_console_activity_badge(self.state_dir, "sh-co", force_restore_clean=True)
        self.assertTrue(r_clean["ok"])
        self.assertFalse(r_clean["changed"])
        self.assertEqual(r_clean["reason"], "already_clean_verified")
        m_noop.assert_not_called()

        # 4) cleanup-handoffs 加固：历史已交班窗标题若残留尾标，自动改名剥离
        out_buf: list[str] = []
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "fetch_conversation_state", side_effect=_fake_fetch), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_ch_upd, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = out_buf.append
            rc_ch = ctl.cmd_cleanup_handoffs(Namespace(
                state_dir="", company_id="sh-co", all_companies=False, dry_run=False, json=True,
            ))
        self.assertEqual(rc_ch, 0)
        m_ch_upd.assert_called_once_with("ceo-sh-0", title="[已交班] SelfHeal #0")
        ch_res = json.loads("".join(out_buf))
        self.assertEqual(ch_res["cleaned_count"], 1)
        self.assertTrue(ch_res["cleaned"][0]["stripped_badge"])

    def test_sync_console_activity_badge_concurrent_stale_snapshot_guard(self) -> None:
        base = "[项目控制台] RaceCo #1"
        server_state = {"title": f"{base} · 👥1"}
        st = core.empty_state()
        st["active_company_id"] = "rc-co"
        st["companies"]["rc-co"] = {
            "company_id": "rc-co",
            "name": "RaceCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-rc-1",
            "ceo_generation": 1,
            "workers": {},
            "activity_badge_state": {
                "ceo_conversation_id": "ceo-rc-1",
                "working_count": 1,
                "blocked_count": 0,
                "base_title": base,
                "title": f"{base} · 👥1",
                "dirty": False,
            },
        }
        core.save_state(self.state_dir, st)

        # 1) 传入过期 (0, 0) 快照，但磁盘最新账本已被并发进程设为 working=1 -> 第一道复核拦截，0 RPC
        stale_idle_snapshot = json.loads(json.dumps(core.load_state(self.state_dir)["companies"]["rc-co"]))
        core.update_state(
            self.state_dir,
            lambda s: s["companies"]["rc-co"]["workers"].__setitem__("w1", {"worker_id": "w1", "status": "working"}),
        )
        with mock.patch.object(core, "update_conversation_annotations") as m_stale_upd:
            r_stale = core.sync_console_activity_badge(
                self.state_dir, "rc-co", company=stale_idle_snapshot
            )
        self.assertTrue(r_stale["ok"])
        self.assertFalse(r_stale["changed"])
        self.assertIn("stale_before_rpc", r_stale["reason"])
        m_stale_upd.assert_not_called()
        self.assertEqual(server_state["title"], f"{base} · 👥1")

        # 2) RPC 执行期间并发进程将 w1 置为 working=1 并写入新缓存 -> 第二道锁内复核拦截，绝不把缓存洗成 0
        core.update_state(self.state_dir, lambda s: s["companies"]["rc-co"]["workers"].clear())

        def _concurrent_hire_during_rpc(cid: str, title: str = ""):
            def _race(s: dict) -> None:
                c = s["companies"]["rc-co"]
                c["workers"]["w_new"] = {"worker_id": "w_new", "status": "working"}
                c["activity_badge_state"] = {
                    "ceo_conversation_id": "ceo-rc-1",
                    "working_count": 1,
                    "blocked_count": 0,
                    "base_title": base,
                    "title": f"{base} · 👥1",
                    "dirty": False,
                }
            core.update_state(self.state_dir, _race)
            return {"ok": True}

        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False, "summaries": {}}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=_concurrent_hire_during_rpc):
            r_race = core.sync_console_activity_badge(self.state_dir, "rc-co")
        self.assertTrue(r_race["ok"])
        self.assertFalse(r_race["changed"])
        self.assertIn("stale_before_cache_commit", r_race["reason"])
        after_race_cache = core.load_state(self.state_dir)["companies"]["rc-co"]["activity_badge_state"]
        self.assertEqual(after_race_cache["working_count"], 1)
        self.assertEqual(after_race_cache["title"], f"{base} · 👥1")

        # 3) 守护 main() 退出进入 finally 瞬间并发进程已派新活 -> 绝不覆盖活跃标题或将缓存洗成 0
        core.update_state(self.state_dir, lambda s: s["companies"]["rc-co"]["workers"].clear())
        orig_load_state = core.load_state
        load_calls = {"n": 0}

        def _load_with_race_on_finally(sdir: str):
            res = orig_load_state(sdir)
            load_calls["n"] += 1
            # 第一次是 finally 内的 st_exit 读取（此时尚为 0/0），随后立即模拟并发进程派单为 working=1
            if load_calls["n"] == 1:
                def _bg_hire(s: dict) -> None:
                    c = s["companies"]["rc-co"]
                    c["workers"]["w_bg"] = {"worker_id": "w_bg", "status": "working"}
                    c["activity_badge_state"] = {
                        "ceo_conversation_id": "ceo-rc-1",
                        "working_count": 1,
                        "blocked_count": 0,
                        "base_title": base,
                        "title": f"{base} · 👥1",
                        "dirty": False,
                    }
                core.update_state(self.state_dir, _bg_hire)
            return res

        with mock.patch("sys.argv", ["console_daemon.py", "--company-id", "rc-co", "--state-dir", self.state_dir]), \
             mock.patch.object(daemon, "run_poll_cycle", return_value={"ok": False, "error": "stop"}), \
             mock.patch.object(core, "load_state", side_effect=_load_with_race_on_finally), \
             mock.patch.object(core, "update_conversation_annotations") as m_daemon_exit_upd:
            rc_daemon = daemon.main()
        self.assertEqual(rc_daemon, 0)
        m_daemon_exit_upd.assert_not_called()
        final_cache = orig_load_state(self.state_dir)["companies"]["rc-co"]["activity_badge_state"]
        self.assertEqual(final_cache["working_count"], 1)
        self.assertEqual(final_cache["title"], f"{base} · 👥1")

    def test_readonly_audit_safe_report_allowlist_and_redlines(self) -> None:
        self._init_git_repo()
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="ro-wl", name="RoWlCo", workspace=self.repo_dir, ceo_id="ceo-rowl", project_id="", pin=False, json=True))
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ro-wl-1", "via": "StartCascade"}):
            ctl.cmd_hire(Namespace(
                state_dir="", company_id="ro-wl", worker_id="r1", role="researcher", display_role="审查",
                mode="readonly", workspace="", branch="", task_title="只读审计", prompt="只读", prompt_file=None,
                model=None, model_from_ceo=False, replace=False, json=True,
            ))

        comp_dir = core.get_company_dir(self.state_dir, "ro-wl")
        safe_task_report = os.path.join(comp_dir, "tasks", "foo-report.txt")
        safe_ticket = os.path.join(comp_dir, "tickets", "t1.md")
        safe_brain_report = os.path.join(self.brain_root, "ro-wl-1", "report-final.txt")
        safe_brain_summary = os.path.join(self.brain_root, "ro-wl-1", "summary.md")
        safe_temp_file = os.path.join(tempfile.gettempdir(), "pc_unit_safe_summary.txt")

        # 1) 安全回报路径白名单放行 -> readonly_violation=False
        safe_events = [
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": safe_task_report}},
                    {"name": "write_file", "args": {"Path": safe_ticket}},
                    {"name": "write_file", "args": {"Path": safe_brain_report}},
                    {"name": "write_file", "args": {"Path": safe_brain_summary}},
                    {"name": "write_file", "args": {"Path": safe_temp_file}},
                ],
            }
        ]
        t_path = os.path.join(self.brain_root, "ro-wl-1", ".system_generated", "logs", "transcript_full.jsonl")
        _write_jsonl(t_path, safe_events)
        buf_ok = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_ok.append
            rc_ok = ctl.cmd_audit(Namespace(state_dir="", company_id="ro-wl", worker_id="r1", accept=False, release_lock=False, json=True))
        self.assertEqual(rc_ok, 0)
        res_ok = json.loads("".join(buf_ok))
        self.assertFalse(res_ok["readonly_violation"])
        self.assertEqual(res_ok["readonly_violation_files"], [])

        # 2) 红线路径必须 100% 拦截 -> readonly_violation=True
        bad_paths = [
            os.path.join(self.repo_dir, "hello.txt"),
            os.path.join(self.state_dir, "state.json"),
            os.path.join(comp_dir, "constraints.md"),
            os.path.join(comp_dir, "worktrees", "other", "a.py"),
            os.path.join(self.state_dir, "companies", "other-co", "tasks", "x.txt"),
            os.path.join(PLUGIN_ROOT, "skills", "project-console", "scripts", "console_ctl.py"),
            os.path.join(self.brain_root, "ro-wl-1", ".system_generated", "report.txt"),
            os.path.join(comp_dir, "tasks", "..", "..", "..", "state.json"),
            "relative/report.txt",
        ]
        for bp in bad_paths:
            self.assertFalse(
                core.is_readonly_safe_report_path(
                    bp,
                    state_dir=self.state_dir,
                    company_id="ro-wl",
                    brain_root=self.brain_root,
                    conv_id="ro-wl-1",
                    workspace_dir=self.repo_dir,
                    work_dir=self.repo_dir,
                ),
                f"红线路径不应被放行: {bp}",
            )
            _write_jsonl(t_path, [{"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": bp}}]}])
            buf_bad = []
            with mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_bad.append
                ctl.cmd_audit(Namespace(state_dir="", company_id="ro-wl", worker_id="r1", accept=False, release_lock=False, json=False))
            txt_bad = "".join(buf_bad)
            self.assertIn("[高危告警]", txt_bad, f"红线路径未触发高危告警: {bp}")

    def test_readonly_shell_write_warnings_denoise_and_keep_real_writes(self) -> None:
        safe_events = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "@'\nimport os\ndef f(x: int) -> bool:\n    return x >= 3\n'@ | python -B -"}},
                    {"name": "run_command", "args": {"CommandLine": "python3 - <<'EOF'\nprint(1 >= 0)\nEOF"}},
                    {"name": "run_command", "args": {"CommandLine": "[System.Diagnostics.Process]::GetCurrentProcess().PriorityClass = 'BelowNormal'; $env:OMP_NUM_THREADS='4'; python -B -m unittest"}},
                    {"name": "run_command", "args": {"CommandLine": "$t = Join-Path $env:TEMP 'pc_ro_test'; New-Item -ItemType Directory -Force -Path $t | Out-Null; Set-Content -Path \"$t\\s.py\" -Value 'print(1)'; Remove-Item -Recurse -Force $t"}},
                    {"name": "run_command", "args": {"CommandLine": "Out-File -FilePath (Join-Path ([System.IO.Path]::GetTempPath()) 'pc_out.txt') -Encoding utf8"}},
                    {"name": "run_command", "args": {"CommandLine": "TMPD=$(mktemp -d); mkdir -p \"$TMPD/sub\"; touch \"$TMPD/sub/a.py\"; echo ok > /tmp/pc_log.txt; rm -rf \"$TMPD\""}},
                    {"name": "run_command", "args": {"CommandLine": "python -B test.py > $env:TEMP\\pc_run.log"}},
                    {"name": "run_command", "args": {"CommandLine": "python -B test.py > $env:TEMP\\pc_run.log 2>&1"}},
                    {"name": "run_command", "args": {"CommandLine": "python3 -c 'print(1)' | tee /tmp/pc_tee.log"}},
                    {"name": "run_command", "args": {"CommandLine": "cat <<'EOF' | tee /tmp/pc_tee2.log\nhello\nEOF"}},
                    {"name": "run_command", "args": {"CommandLine": "git log -n 5 --oneline 2>/dev/null"}},
                    {"name": "run_command", "args": {"CommandLine": "echo \"a > b\""}},
                ],
            }
        ]
        self.assertEqual(core.detect_readonly_shell_write_warnings(safe_events, after_step=-1), [])

        bad_cmds = [
            # 原有基础真实写命令
            ("Set-Content -Path src/evil.py -Value 'x'", "powershell_file_write"),
            ("Set-Content -Path \"$env:TEMP\\ok.txt\" -Value 'a'; Set-Content -Path \"repo\\bad.txt\" -Value 'b'", "powershell_file_write"),
            ("Set-Content -Path \"$env:TEMP\\..\\repo\\bad.txt\" -Value 'b'", "powershell_file_write"),
            ("Copy-Item \"$env:TEMP\\a.py\" src\\a.py", "powershell_file_write"),
            ("Move-Item \"$env:TEMP\\a.py\" src\\a.py", "powershell_file_write"),
            ("Remove-Item -Recurse -Force src", "powershell_file_write"),
            ("rm -rf /tmp/pc_a && echo x > src/evil.txt", "shell_redirect_write"),
            ("echo x >> workspace_file.txt", "shell_redirect_write"),
            ("cat <<'EOF' | tee workspace.txt\nhi\nEOF", "posix_file_write"),
            ("git commit -m 'bad'", "git_write_command"),
            # 1) 引号包裹重定向目标
            ("echo hi > $env:TEMP\\a.txt; echo bad > \"src/a.py\"", "shell_redirect_write"),
            ("echo ok > $TMPDIR/a.txt; echo bad > \"$PWD/src/a.py\"", "shell_redirect_write"),
            ("echo hi > \"src/a.py\"", "shell_redirect_write"),
            ("@'\nhi\n'@ > \"src/a.py\"", "shell_redirect_write"),
            ("cat <<'EOF' > \"src/a.py\"\nhi\nEOF", "shell_redirect_write"),
            ("echo bad >", "shell_redirect_write"),
            # 2) 带 fd 前缀的重定向 (1>/2>/&>/*>/>>)
            ("python x.py > $env:TEMP\\out.log 2> src/err.log", "shell_redirect_write"),
            ("python -B test.py > $env:TEMP\\out.log 2> src\\err.log", "shell_redirect_write"),
            ("python -B test.py 2> src/err.log", "shell_redirect_write"),
            ("python -B test.py &> \"src/all.log\"", "shell_redirect_write"),
            ("python -B test.py *> src/all.log", "shell_redirect_write"),
            # 3) PowerShell 逗号数组多目标 / 多位置参数
            ("Set-Content -Path $env:TEMP\\a.txt,src\\evil.py -Value 'x'", "powershell_file_write"),
            ("Remove-Item -Path $env:TEMP\\a.txt,src\\evil.py -Force", "powershell_file_write"),
            ("Remove-Item $env:TEMP\\a.txt, src\\evil.py", "powershell_file_write"),
            ("Remove-Item $env:TEMP\\a.txt src\\evil.py", "powershell_file_write"),
            # 4) PowerShell 子表达式 $(...) / 引号内命令 / GetTempPath 拼接穿越
            ("New-Item -Path $env:TEMP\\ok.txt; $(Set-Content src/a.py x)", "powershell_file_write"),
            ("Set-Content -Path $env:TEMP\\ok.txt -Value $(Set-Content src/a.py x)", "powershell_file_write"),
            ("$t = (Join-Path $env:TEMP 'a'); $x = (Set-Content src/a.py 'x')", "powershell_file_write"),
            ("Set-Content -Path \"$env:TEMP\\ok.txt; Set-Content src\\a.py x\"", "powershell_file_write"),
            ("Set-Content -Path ([System.IO.Path]::GetTempPath() + '..\\repo\\a.py') -Value x", "powershell_file_write"),
            # 5) 破坏性移动 / 重命名 / 删除 /tmp 根目录
            ("Move-Item src/a.py $env:TEMP\\a.py", "powershell_file_write"),
            ("Move-Item -LiteralPath src/a.py -Destination $env:TEMP\\a.py", "powershell_file_write"),
            ("mv src/a.py /tmp/a.py", "posix_file_write"),
            ("mv -f src/a.py /tmp/", "posix_file_write"),
            ("Rename-Item \"$env:TEMP\\a.py\" -NewName ..\\src\\a.py", "powershell_file_write"),
            ("rm -rf /tmp", "posix_file_write"),
            ("rm -rf /private/tmp", "posix_file_write"),
            ("Remove-Item -Recurse -Force $env:TEMP", "powershell_file_write"),
            # 6) 模块限定 PowerShell Cmdlet
            ("Microsoft.PowerShell.Management\\Set-Content src/a.py 'x'", "powershell_file_write"),
        ]
        bad_events = [
            {
                "step_index": 10 + i,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": cmd}}],
            }
            for i, (cmd, _) in enumerate(bad_cmds)
        ]
        warns = core.detect_readonly_shell_write_warnings(bad_events, after_step=-1)
        self.assertEqual(len(warns), len(bad_cmds), f"存在漏报! 期望 {len(bad_cmds)} 实际 {len(warns)}: {warns}")
        for (cmd_str, expected_reason), w in zip(bad_cmds, warns):
            self.assertIn(expected_reason, w["reasons"], f"命令={cmd_str} 告警={w}")

    def test_audit_hardening_items_from_review(self) -> None:
        # 加固1: is_readonly_safe_report_path 将 work_dir/workspace_dir 禁止判定置于 state_dir 之前
        tasks_dir = os.path.join(self.state_dir, "companies", "harden-co", "tasks")
        os.makedirs(tasks_dir, exist_ok=True)
        nested_file = os.path.join(tasks_dir, "inside_workdir.txt")
        self.assertFalse(
            core.is_readonly_safe_report_path(
                nested_file,
                state_dir=self.state_dir,
                company_id="harden-co",
                work_dir=tasks_dir,
                workspace_dir=self.repo_dir,
            )
        )

        # 加固2: _is_accepted_normal_idle 在异常非空闲诊断态下拒绝折叠
        self.assertTrue(ctl._is_accepted_normal_idle("idle", "2026-12-25T00:00:00Z", [], "", diagnosis="IDLE_DONE"))
        for bad_diag in ("ACTIVE_RUNNING", "STALLED_OR_BLOCKED", "STARTUP_ERROR", "IDLE_NOT_AWAKENED"):
            self.assertFalse(
                ctl._is_accepted_normal_idle("idle", "2026-12-25T00:00:00Z", [], "", diagnosis=bad_diag),
                f"异常诊断不应被折叠: {bad_diag}",
            )

        # 加固3: cmd_dispatch / cmd_rotate_worker 在历史 saved_model 无法解析时安全降级为 inherit 而非硬塞死枚举
        other_cfgs = [
            {"label": "Other Model", "modelId": "other-model", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M901"}},
        ]
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="harden-co", name="HardenCo", workspace=self.repo_dir, ceo_id="ceo-hd", project_id="", pin=False, json=True))
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-hd-1", "via": "StartCascade"}):
            ctl.cmd_hire(Namespace(
                state_dir="", company_id="harden-co", worker_id="w1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="初始", prompt="p", prompt_file=None,
                model=None, model_from_ceo=False, replace=False, json=True,
            ))

        def _set_bad_saved_model(st: dict) -> None:
            w = st["companies"]["harden-co"]["workers"]["w1"]
            w["worker_model"] = "legacy-deleted-model-999"
            w["worker_model_enum"] = "MODEL_PLACEHOLDER_OLD999"

        core.update_state(self.state_dir, _set_bad_saved_model)
        buf_disp = []
        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": other_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as m_send, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_disp.append
            rc_d = ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="harden-co", worker_id="w1", task_title="续派",
                prompt="继续", prompt_file=None, model=None, rework=False, force=True, json=True,
            ))
        self.assertEqual(rc_d, 0)
        disp_json = json.loads("".join(buf_disp))
        self.assertIn("inherit", disp_json["model_fallback_reason"])
        self.assertIsNone(m_send.call_args.kwargs.get("cascade_config"))

        core.update_state(self.state_dir, _set_bad_saved_model)
        buf_rot = []
        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": other_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-hd-2", "via": "StartCascade"}) as m_create, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_rot.append
            rc_r = ctl.cmd_rotate_worker(Namespace(
                state_dir="", company_id="harden-co", worker_id="w1", task_title="轮岗",
                handoff="交接", handoff_file=None, model=None, archive_old=False, json=True,
            ))
        self.assertEqual(rc_r, 0)
        rot_json = json.loads("".join(buf_rot))
        self.assertIn("inherit", rot_json["model_fallback_reason"])
        self.assertIsNone(m_create.call_args.kwargs.get("cascade_config"))
        self.assertNotEqual(m_create.call_args.kwargs.get("fallback_model"), core.DEFAULT_WORKER_MODEL)

    def test_board_and_check_all_fold_accepted_idle_and_reusable_badge(self) -> None:
        parser = ctl.build_parser()
        ns_b = parser.parse_args(["board", "--include-idle"])
        self.assertTrue(ns_b.include_idle)
        ns_c = parser.parse_args(["check", "--all", "--include-idle"])
        self.assertTrue(ns_c.include_idle)

        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="fold-co", name="FoldCo", workspace=self.repo_dir, ceo_id="ceo-fold", project_id="", pin=False, json=True))

        now_dt = datetime.now(timezone.utc)
        acc_18m = (now_dt - timedelta(minutes=18)).strftime("%Y-%m-%dT%H:%M:%SZ")
        acc_2h3 = (now_dt - timedelta(hours=2, minutes=18)).strftime("%Y-%m-%dT%H:%M:%SZ")
        acc_26h = (now_dt - timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%SZ")
        w_specs = [
            ("w_active", "working", "", 50000, "正在执行复杂研发任务", "处理中详情"),
            ("w_unacc", "idle", "", 40000, "未验收空闲任务", "未验收最新回复内容"),
            ("w_idle_low", "idle", acc_18m, 60000, "低水位已验收任务", "低水位超长最新回复" * 12),
            ("w_idle_mid", "idle", acc_2h3, 193000, "中水位已验收任务", "中水位超长最新回复" * 12),
            ("w_idle_blk", "idle", acc_26h, 60000, "阻塞已验收任务", "请人工扫码确认验证码"),
        ]
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", side_effect=[
                 {"ok": True, "new_conversation_id": f"conv-{w[0]}", "via": "StartCascade"} for w in w_specs
             ]):
            for wid, _, _, _, task_title, _ in w_specs:
                ctl.cmd_hire(Namespace(
                    state_dir="", company_id="fold-co", worker_id=wid, role="dev", display_role=f"角色-{wid}",
                    mode="readonly", workspace="", branch="", task_title=task_title, prompt="p", prompt_file=None,
                    model=None, model_from_ceo=False, replace=False, json=True,
                ))

        def _patch_workers(st: dict) -> None:
            ws_map = st["companies"]["fold-co"]["workers"]
            for wid, status, acc_at, _, _, _ in w_specs:
                ws_map[wid]["status"] = status
                if acc_at:
                    ws_map[wid]["accepted_at"] = acc_at
                else:
                    ws_map[wid].pop("accepted_at", None)

        core.update_state(self.state_dir, _patch_workers)
        for wid, _, _, tok, _, reply in w_specs:
            _write_jsonl(
                os.path.join(self.brain_root, f"conv-{wid}", ".system_generated", "logs", "transcript_full.jsonl"),
                [{"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": tok, "content": reply}],
            )

        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}):
            # 1) board 默认折叠
            buf_b_def = []
            with mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_b_def.append
                self.assertEqual(ctl.cmd_board(Namespace(state_dir="", company_id="fold-co", include_archived=False, json=False)), 0)
            txt_b_def = "".join(buf_b_def)
            self.assertIn("`w_idle_low`", txt_b_def)
            self.assertNotIn("[可复用]", txt_b_def)
            self.assertIn("`w_idle_mid`", txt_b_def)
            self.assertNotIn("低水位已验收任务", txt_b_def)
            self.assertNotIn("低水位超长最新回复", txt_b_def)
            self.assertNotIn("中水位已验收任务", txt_b_def)
            # 非“已验收正常 idle”仍完整展示
            self.assertIn("正在执行复杂研发任务", txt_b_def)
            self.assertIn("未验收空闲任务", txt_b_def)
            self.assertIn("阻塞已验收任务", txt_b_def)
            # 折叠行直接展示真实闲置时长（m / h）
            low_line = next(ln for ln in txt_b_def.splitlines() if "`w_idle_low`" in ln)
            mid_line = next(ln for ln in txt_b_def.splitlines() if "`w_idle_mid`" in ln)
            self.assertRegex(low_line, r"idle \d+m")
            self.assertRegex(mid_line, r"idle \d+\.\dh")
            self.assertNotIn("[可复用]", low_line)
            self.assertNotIn("[可复用]", mid_line)

            # 2) board --include-idle 恢复完整展示
            buf_b_full = []
            with mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_b_full.append
                self.assertEqual(ctl.cmd_board(Namespace(state_dir="", company_id="fold-co", include_archived=False, include_idle=True, json=False)), 0)
            txt_b_full = "".join(buf_b_full)
            self.assertIn("低水位已验收任务", txt_b_full)
            self.assertIn("中水位已验收任务", txt_b_full)
            self.assertLess(len(txt_b_def), len(txt_b_full))

            # 3) board --json 保持向后兼容（全部 5 名员工）
            buf_b_json = []
            with mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_b_json.append
                ctl.cmd_board(Namespace(state_dir="", company_id="fold-co", include_archived=False, json=True))
            self.assertEqual(len(json.loads("".join(buf_b_json))["workers"]), 5)

            # 4) check --all 默认折叠为末尾 1 行汇总
            buf_c_def = []
            with mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_c_def.append
                self.assertEqual(ctl.cmd_check(Namespace(state_dir="", company_id="fold-co", worker_id="", all=True, full_reply=False, json=False)), 0)
            txt_c_def = "".join(buf_c_def)
            self.assertIn("=== 检查：`w_active`", txt_c_def)
            self.assertIn("=== 检查：`w_unacc`", txt_c_def)
            self.assertIn("=== 检查：`w_idle_blk`", txt_c_def)
            self.assertNotIn("=== 检查：`w_idle_low`", txt_c_def)
            self.assertNotIn("=== 检查：`w_idle_mid`", txt_c_def)
            self.assertIn("已折叠 2 名已验收空闲员工", txt_c_def)
            self.assertNotIn("[可复用]", txt_c_def)
            self.assertRegex(txt_c_def, r"w_idle_low\[idle \d+m ")
            self.assertRegex(txt_c_def, r"w_idle_mid\[idle \d+\.\dh ")
            self.assertIn("--include-idle", txt_c_def)

            # 5) check --all --include-idle 恢复全展开
            buf_c_full = []
            with mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_c_full.append
                self.assertEqual(ctl.cmd_check(Namespace(state_dir="", company_id="fold-co", worker_id="", all=True, full_reply=False, include_idle=True, json=False)), 0)
            txt_c_full = "".join(buf_c_full)
            self.assertIn("=== 检查：`w_idle_low`", txt_c_full)
            self.assertIn("=== 检查：`w_idle_mid`", txt_c_full)
            self.assertNotIn("已折叠", txt_c_full)
            self.assertLess(len(txt_c_def), len(txt_c_full))

            # 6) 显式 --worker-id w_idle_low 无条件全展开
            buf_c_one = []
            with mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_c_one.append
                self.assertEqual(ctl.cmd_check(Namespace(state_dir="", company_id="fold-co", worker_id="w_idle_low", all=False, full_reply=False, json=False)), 0)
            self.assertIn("=== 检查：`w_idle_low`", "".join(buf_c_one))
            self.assertIn("低水位超长最新回复", "".join(buf_c_one))

            # 7) check --all --json 保持向后兼容
            buf_c_json = []
            with mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_c_json.append
                ctl.cmd_check(Namespace(state_dir="", company_id="fold-co", worker_id="", all=True, full_reply=False, json=True))
            self.assertEqual(json.loads("".join(buf_c_json))["count"], 5)

    def test_worker_model_safe_downgrade_when_default_missing_from_dynamic_list(self) -> None:
        other_account_cfgs = [
            {"label": "Other Account Model (Pro)", "modelId": "other-pro", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M901"}},
        ]
        # 1) 动态列表非空且不含 Gemini Helium (High) -> 默认安全降级 inherit，不返回死枚举 MODEL_PLACEHOLDER_M556
        spec = core.resolve_worker_model_spec(None, profile=None, model_configs=other_account_cfgs)
        self.assertEqual(spec["mode"], "inherit")
        self.assertEqual(spec["model_enum"], "")
        self.assertEqual(spec["enum"], "")
        self.assertIn("default_worker_model", spec["fallback_reason"])
        self.assertIn("project-console-profile.json", spec["fallback_reason"])

        # 2) 动态列表含 Gemini Helium (High) -> 精确命中
        hit_cfgs = [
            {"label": "Gemini Helium (High)", "modelId": "gemini-helium-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M556"}},
        ]
        spec_hit = core.resolve_worker_model_spec(None, profile=None, model_configs=hit_cfgs)
        self.assertEqual(spec_hit["mode"], "single")
        self.assertEqual(spec_hit["enum"], "MODEL_PLACEHOLDER_M556")

        # 3) 动态列表为空/离线 -> 继续沿用静态兜底表
        spec_empty = core.resolve_worker_model_spec(None, profile=None, model_configs=[])
        self.assertEqual(spec_empty["mode"], "single")
        self.assertEqual(spec_empty["enum"], "MODEL_PLACEHOLDER_M556")
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}):
            spec_off = core.resolve_worker_model_spec(None, profile=None)
        self.assertEqual(spec_off["mode"], "single")
        self.assertEqual(spec_off["enum"], "MODEL_PLACEHOLDER_M556")

        # 4) 显式传非法模型名 -> 仍抛 ValueError
        with self.assertRaises(ValueError):
            core.resolve_worker_model_spec("nonexistent-xyz", profile=None, model_configs=other_account_cfgs)

        # 5) 端到端 cmd_hire 在陌生账号下不传死枚举并输出 model_fallback_reason
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="oss-co", name="OssCo", workspace=self.repo_dir, ceo_id="ceo-oss", project_id="", pin=False, json=True))
        buf_h = []
        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": other_account_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-oss-1", "via": "StartCascade"}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_h.append
            rc_h = ctl.cmd_hire(Namespace(
                state_dir="", company_id="oss-co", worker_id="w1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="开源测试", prompt="做点事", prompt_file=None,
                model=None, model_from_ceo=False, replace=False, json=True,
            ))
        self.assertEqual(rc_h, 0)
        hire_json = json.loads("".join(buf_h))
        self.assertEqual(hire_json["worker_model"], "inherit")
        self.assertEqual(hire_json["worker_model_enum"], "")
        self.assertIn("default_worker_model", hire_json["model_fallback_reason"])

    def test_skill_md_slimmed_and_cli_reference_exists(self) -> None:
        skill_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "SKILL.md")
        ref_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "references", "cli-reference.md")
        self.assertTrue(os.path.isfile(ref_path))
        with open(skill_path, "r", encoding="utf-8") as fh:
            skill_txt = fh.read()
        with open(ref_path, "r", encoding="utf-8") as fh:
            ref_txt = fh.read()
        self.assertIn("references/cli-reference.md", skill_txt)
        self.assertIn("watch-status", skill_txt)
        self.assertNotIn("[可复用]", skill_txt)
        self.assertIn("30 分钟", skill_txt)
        self.assertIn("cleanup-workers", skill_txt)
        self.assertIn("风险分层轻重流程", skill_txt)
        self.assertIn("克制并行边界", skill_txt)
        self.assertIn("--include-idle", skill_txt)
        for low_cmd in ("calibrate", "evolve", "cleanup-worktree", "cleanup-handoffs", "cleanup-workers", "clear-unread", "watch-start", "watch-stop", "watch-status", "model-advice", "console_daemon.py"):
            self.assertIn(low_cmd, ref_txt)
        self.assertIn("--force", ref_txt)

    def test_report_done_restores_idle_warns_archived_and_keeps_working_compat(self) -> None:
        same_sec = core.now_iso()
        state = core.empty_state()
        state["active_company_id"] = "rd-co"
        state["companies"]["rd-co"] = {
            "company_id": "rd-co",
            "name": "ReportDoneCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-rd",
            "workers": {
                "w-idle-done": {
                    "worker_id": "w-idle-done",
                    "display_role": "研发",
                    "conversation_id": "conv-idle-done",
                    "status": "idle",
                    "baseline_step": 10,
                    "last_seen_step": 20,
                    "accepted_at": same_sec,
                    "dispatched_at": same_sec,
                },
                "w-idle-blk": {
                    "worker_id": "w-idle-blk",
                    "display_role": "测试",
                    "conversation_id": "conv-idle-blk",
                    "status": "idle",
                    "baseline_step": 10,
                    "last_seen_step": 25,
                    "accepted_at": same_sec,
                    "dispatched_at": same_sec,
                },
                "w-arch": {
                    "worker_id": "w-arch",
                    "display_role": "已归档",
                    "conversation_id": "conv-arch",
                    "status": "archived",
                    "baseline_step": 10,
                    "last_seen_step": 30,
                    "accepted_at": same_sec,
                    "dispatched_at": same_sec,
                },
                "w-work": {
                    "worker_id": "w-work",
                    "display_role": "在途",
                    "conversation_id": "conv-work",
                    "status": "working",
                    "baseline_step": 10,
                    "last_seen_step": 15,
                    "dispatched_at": same_sec,
                },
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        # 1) idle + done -> 自动拉回 review，notified=False，且同秒内保证 reported_at > accepted_at
        buf_d: list = []
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-idle-done"}), \
             mock.patch.object(core, "now_iso", return_value=same_sec), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}) as m_badge_d, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_d.append
            rc_d = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="rd-co", worker_id="w-idle-done",
                status="done", summary="被绕单唤醒完成", summary_file=None, json=True,
            ))
        self.assertEqual(rc_d, 0)
        res_d = json.loads("".join(buf_d))
        self.assertTrue(res_d["ok"])
        self.assertTrue(res_d["restored_from_idle"])
        self.assertEqual(res_d["worker_status"], "review")
        m_badge_d.assert_called_once_with(self.state_dir, "rd-co")
        w_d = core.load_state(self.state_dir)["companies"]["rd-co"]["workers"]["w-idle-done"]
        self.assertEqual(w_d["status"], "review")
        self.assertFalse(w_d["last_report"]["notified"])
        self.assertEqual(w_d["accepted_at"], same_sec)
        self.assertGreater(
            core.parse_iso_datetime(w_d["last_report"]["reported_at"]),
            core.parse_iso_datetime(w_d["accepted_at"]),
        )

        # 2) idle + blocked -> 自动拉回 blocked，notified=False，写入 blocked_at_step 并触发微标同步
        buf_b: list = []
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-idle-blk"}), \
             mock.patch.object(core, "now_iso", return_value=same_sec), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": True}) as m_badge_b, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_b.append
            rc_b = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="rd-co", worker_id="w-idle-blk",
                status="blocked", summary="遇阻需人工确认", summary_file=None, json=False,
            ))
        self.assertEqual(rc_b, 0)
        txt_b = "".join(buf_b)
        self.assertIn("idle 自动拉回 blocked", txt_b)
        self.assertIn("等待后台守护进程推送给项目控制台", txt_b)
        m_badge_b.assert_called_once_with(self.state_dir, "rd-co")
        w_b = core.load_state(self.state_dir)["companies"]["rd-co"]["workers"]["w-idle-blk"]
        self.assertEqual(w_b["status"], "blocked")
        self.assertFalse(w_b["last_report"]["notified"])
        self.assertEqual(w_b["blocked_at_step"], 25)

        # 3) archived -> 不复活、不打印“等待后台守护进程推送”，且输出明确 archived_warning
        buf_a_json: list = []
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-arch"}), \
             mock.patch.object(core, "sync_console_activity_badge") as m_badge_a, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_a_json.append
            rc_aj = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="rd-co", worker_id="w-arch",
                status="done", summary="归档员工误回报", summary_file=None, json=True,
            ))
        self.assertEqual(rc_aj, 0)
        res_a = json.loads("".join(buf_a_json))
        self.assertTrue(res_a["ok"])
        self.assertTrue(res_a["archived"])
        self.assertFalse(res_a["daemon_will_notify"])
        self.assertEqual(res_a["worker_status"], "archived")
        self.assertIn("archived", res_a["archived_warning"])
        self.assertNotIn("等待后台守护进程推送", res_a["archived_warning"])
        m_badge_a.assert_not_called()

        buf_a_txt: list = []
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-arch"}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_a_txt.append
            rc_at = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="rd-co", worker_id="w-arch",
                status="blocked", summary="归档员工报错", summary_file=None, json=False,
            ))
        self.assertEqual(rc_at, 0)
        txt_a = "".join(buf_a_txt)
        self.assertIn("归档", txt_a)
        self.assertIn("不会自动推送", txt_a)
        self.assertNotIn("等待后台守护进程推送", txt_a)
        w_a = core.load_state(self.state_dir)["companies"]["rd-co"]["workers"]["w-arch"]
        self.assertEqual(w_a["status"], "archived")
        self.assertNotIn("blocked_at_step", w_a)

        # 4) working 正常员工 -> 100% 向后兼容
        buf_w: list = []
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-work"}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_w.append
            rc_w = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="rd-co", worker_id="w-work",
                status="done", summary="正常完工", summary_file=None, json=True,
            ))
        self.assertEqual(rc_w, 0)
        res_w = json.loads("".join(buf_w))
        self.assertEqual(set(res_w.keys()), {"ok", "company_id", "worker_id", "status"})
        self.assertEqual(core.load_state(self.state_dir)["companies"]["rd-co"]["workers"]["w-work"]["status"], "working")

    def test_daemon_fresh_idle_report_recovers_without_clearing_unread(self) -> None:
        base_dt = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = base_dt.timestamp()
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        # 纯函数判据单测
        self.assertTrue(daemon.is_fresh_unnotified_idle_report(
            {
                "accepted_at": fmt(base_dt - timedelta(minutes=10)),
                "last_report": {"notified": False, "reported_at": fmt(base_dt - timedelta(minutes=2))},
            },
            now_ts=now_ts,
        ))
        # 无 accepted_at 视为晚于
        self.assertTrue(daemon.is_fresh_unnotified_idle_report(
            {"last_report": {"notified": False, "reported_at": fmt(base_dt - timedelta(seconds=30))}},
            now_ts=now_ts,
        ))
        # reported_at <= accepted_at -> False
        self.assertFalse(daemon.is_fresh_unnotified_idle_report(
            {
                "accepted_at": fmt(base_dt - timedelta(minutes=2)),
                "last_report": {"notified": False, "reported_at": fmt(base_dt - timedelta(minutes=2))},
            },
            now_ts=now_ts,
        ))
        # 超过新鲜时间窗 -> False（支持模块常量覆盖）
        with mock.patch.object(daemon, "IDLE_REPORT_FRESH_SECONDS", 60):
            self.assertFalse(daemon.is_fresh_unnotified_idle_report(
                {
                    "accepted_at": fmt(base_dt - timedelta(minutes=10)),
                    "last_report": {"notified": False, "reported_at": fmt(base_dt - timedelta(seconds=61))},
                },
                now_ts=now_ts,
            ))

        # 端到端巡检：fresh done + fresh blocked + stale 2h + stale 24h + normal accepted + reported<=accepted + archived
        state = core.empty_state()
        state["active_company_id"] = "idle-guard"
        state["companies"]["idle-guard"] = {
            "company_id": "idle-guard",
            "name": "IdleGuard",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-ig",
            "workers": {
                "fresh-done": {
                    "worker_id": "fresh-done",
                    "display_role": "研发",
                    "conversation_id": "c-fresh-done",
                    "status": "idle",
                    "baseline_step": 1,
                    "last_seen_step": 10,
                    "dispatched_at": fmt(base_dt - timedelta(minutes=20)),
                    "accepted_at": fmt(base_dt - timedelta(minutes=10)),
                    "last_report": {
                        "status": "done",
                        "summary": "绕单唤醒后新鲜完工",
                        "reported_at": fmt(base_dt - timedelta(minutes=3)),
                        "reported_at_step": 15,
                        "notified": False,
                    },
                },
                "fresh-blk": {
                    "worker_id": "fresh-blk",
                    "display_role": "测试",
                    "conversation_id": "c-fresh-blk",
                    "status": "idle",
                    "baseline_step": 1,
                    "last_seen_step": 12,
                    "dispatched_at": fmt(base_dt - timedelta(minutes=20)),
                    "accepted_at": fmt(base_dt - timedelta(minutes=10)),
                    "last_report": {
                        "status": "blocked",
                        "summary": "绕单唤醒后新鲜遇阻",
                        "reported_at": fmt(base_dt - timedelta(minutes=1)),
                        "reported_at_step": 18,
                        "notified": False,
                    },
                },
                "stale-2h": {
                    "worker_id": "stale-2h",
                    "display_role": "历史2h",
                    "conversation_id": "c-stale-2h",
                    "status": "idle",
                    "baseline_step": 1,
                    "dispatched_at": fmt(base_dt - timedelta(hours=3)),
                    "accepted_at": fmt(base_dt - timedelta(hours=2, minutes=30)),
                    "last_report": {
                        "status": "done",
                        "summary": "2小时前残留未推",
                        "reported_at": fmt(base_dt - timedelta(hours=2)),
                        "reported_at_step": 20,
                        "notified": False,
                    },
                },
                "stale-24h": {
                    "worker_id": "stale-24h",
                    "display_role": "历史24h",
                    "conversation_id": "c-stale-24h",
                    "status": "idle",
                    "baseline_step": 1,
                    "dispatched_at": fmt(base_dt - timedelta(hours=26)),
                    "accepted_at": fmt(base_dt - timedelta(hours=25)),
                    "last_report": {
                        "status": "done",
                        "summary": "昨天残留未推",
                        "reported_at": fmt(base_dt - timedelta(hours=24)),
                        "reported_at_step": 22,
                        "notified": False,
                    },
                },
                "normal-idle": {
                    "worker_id": "normal-idle",
                    "display_role": "常规空闲",
                    "conversation_id": "c-normal-idle",
                    "status": "idle",
                    "baseline_step": 1,
                    "dispatched_at": fmt(base_dt - timedelta(minutes=40)),
                    "accepted_at": fmt(base_dt - timedelta(minutes=5)),
                    "last_report": {
                        "status": "done",
                        "summary": "已验收旧回报",
                        "reported_at": fmt(base_dt - timedelta(minutes=6)),
                        "reported_at_step": 8,
                        "notified": False,
                    },
                },
                "arch-fresh": {
                    "worker_id": "arch-fresh",
                    "display_role": "归档",
                    "conversation_id": "c-arch-fresh",
                    "status": "archived",
                    "baseline_step": 1,
                    "dispatched_at": fmt(base_dt - timedelta(minutes=20)),
                    "accepted_at": fmt(base_dt - timedelta(minutes=10)),
                    "last_report": {
                        "status": "done",
                        "summary": "归档后新回报",
                        "reported_at": fmt(base_dt - timedelta(minutes=1)),
                        "reported_at_step": 30,
                        "notified": False,
                    },
                },
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        summaries = {
            cid: {
                "status": "CASCADE_RUN_STATUS_IDLE",
                "lastModifiedTime": fmt(base_dt - timedelta(minutes=1)),
                "annotations": {"markedAsUnread": True},
            }
            for cid in ("c-fresh-done", "c-fresh-blk", "c-stale-2h", "c-stale-24h", "c-normal-idle", "c-arch-fresh")
        }
        marked_cids: list = []

        def _fake_mark_read(cid: str, last_modified_time: str = ""):
            marked_cids.append(cid)
            return {"ok": True}

        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": summaries}), \
             mock.patch.object(core, "mark_conversation_read", side_effect=_fake_mark_read), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}) as m_fetch, \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": True}) as m_badge:
            r = daemon.run_poll_cycle(
                self.state_dir,
                "idle-guard",
                brain_root=self.brain_root,
                app_data_dir=self.app_data,
                now_ts=now_ts,
            )

        self.assertTrue(r["ok"])
        self.assertEqual(r["new_events"], 2)
        self.assertEqual(r["blocked_count"], 1)
        # fresh-done / fresh-blk 绝不抹蓝点；stale/normal 保持静默消蓝点；archived 不再被守护每 15s 重复扫描
        self.assertNotIn("c-fresh-done", marked_cids)
        self.assertNotIn("c-fresh-blk", marked_cids)
        self.assertIn("c-normal-idle", marked_cids)
        self.assertIn("c-stale-2h", marked_cids)
        self.assertIn("c-stale-24h", marked_cids)
        self.assertNotIn("c-arch-fresh", marked_cids)
        # 仅对控制台测一次运行态，不对 fresh idle 员工发多余 fetch_conversation_state
        self.assertEqual(m_fetch.call_count, 1)
        self.assertEqual(m_fetch.call_args[0][0], "ceo-ig")
        m_badge.assert_called_once_with(self.state_dir, "idle-guard")

        st_after = core.load_state(self.state_dir)["companies"]["idle-guard"]
        self.assertEqual(st_after["workers"]["fresh-done"]["status"], "review")
        self.assertTrue(st_after["workers"]["fresh-done"]["last_report"]["notified"])
        self.assertEqual(st_after["workers"]["fresh-blk"]["status"], "blocked")
        self.assertTrue(st_after["workers"]["fresh-blk"]["last_report"]["notified"])
        self.assertEqual(st_after["workers"]["stale-2h"]["status"], "idle")
        self.assertEqual(st_after["workers"]["stale-24h"]["status"], "idle")
        self.assertEqual(st_after["workers"]["normal-idle"]["status"], "idle")
        self.assertEqual(st_after["workers"]["arch-fresh"]["status"], "archived")
        ev_by_wid = {e["worker_id"]: e["type"] for e in st_after["pending_events"]}
        self.assertEqual(ev_by_wid, {"fresh-done": "WORKER_DONE", "fresh-blk": "WORKER_BLOCKED"})

    def test_rules_and_skill_forbid_send_message_bypass(self) -> None:
        agents_path = os.path.join(PLUGIN_ROOT, "rules", "AGENTS.md")
        skill_path = os.path.join(PLUGIN_ROOT, "skills", "project-console", "SKILL.md")
        with open(agents_path, "r", encoding="utf-8") as fh:
            agents_txt = fh.read()
        with open(skill_path, "r", encoding="utf-8") as fh:
            skill_txt = fh.read()
        self.assertIn("send_message", agents_txt)
        self.assertLess(len(agents_txt), 1200)
        self.assertIn("send_message", skill_txt)
        self.assertIn("dispatch", skill_txt)
        self.assertIn("账本状态机", skill_txt)

    def test_daemon_proactive_model_advice_upgrade_downgrade_and_dedup(self) -> None:
        base_dt = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        base_ts = base_dt.timestamp()
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        def _make_ceo_events(model_name: str, turns: int, complex_mode: bool = False, tokens: int = 200_000):
            evs = []
            step = 0
            for i in range(turns):
                ts_u = fmt(base_dt + timedelta(seconds=i * 10))
                evs.append({
                    "step_index": step,
                    "type": "USER_INPUT",
                    "content": (
                        ("请按计划推进项目任务" if i == 0 else f"【项目控制台战报】第 {i + 1} 轮常规巡检")
                        if not complex_mode
                        else f"排查并发冲突 {i + 1}"
                    ),
                    "created_at": ts_u,
                })
                step += 1
                tool_calls = (
                    [{"name": "send_message", "args": {"Recipient": "w1", "Message": "仲裁"}}]
                    if complex_mode
                    else [{"name": "run_command", "args": {"CommandLine": "python -B console_ctl.py check --all"}}]
                )
                evs.append({
                    "step_index": step,
                    "type": "PLANNER_RESPONSE",
                    "model": model_name,
                    "input_tokens": tokens,
                    "cache_read_tokens": 0,
                    "tool_calls": tool_calls,
                    "created_at": ts_u,
                })
                step += 1
            return evs

        # 场景 1：Helium + 6 轮复杂调度 -> 守护无其他员工事件也能主动生成并推送 [自动切模就绪] upgrade 战报
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-up", ".system_generated", "logs", "transcript.jsonl"),
            _make_ceo_events("Gemini Helium (High)", 6, complex_mode=True, tokens=120_000),
        )
        state = core.empty_state()
        state["active_company_id"] = "ma-co"
        state["companies"]["ma-co"] = {
            "company_id": "ma-co",
            "name": "ModelAdviceCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-up",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "研发",
                    "conversation_id": "conv-w1",
                    "status": "idle",
                    "accepted_at": fmt(base_dt - timedelta(minutes=2)),
                    "dispatched_at": fmt(base_dt - timedelta(minutes=5)),
                },
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        sent_messages: list = []

        def _fake_send(cid: str, text: str, **kwargs):
            sent_messages.append((cid, text))
            return {"ok": True}

        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "send_message_to_conversation", side_effect=_fake_send), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r1 = daemon.run_poll_cycle(
                self.state_dir, "ma-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts,
            )

        self.assertTrue(r1["ok"])
        self.assertTrue(r1["model_advice_evaluated"])
        self.assertEqual(r1["model_advice_action"], "upgrade")
        self.assertTrue(r1["model_advice_notified"])
        self.assertTrue(r1["delivered"])
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("[自动切模就绪]", sent_messages[0][1])
        self.assertIn("自动切模就绪=upgrade", sent_messages[0][1])
        self.assertIn("Gemini Neon (High)", sent_messages[0][1])
        self.assertIn("auto-switch", sent_messages[0][1])

        st1 = core.load_state(self.state_dir)["companies"]["ma-co"]
        self.assertEqual(st1["last_model_advice_notified"]["ceo_conversation_id"], "ceo-up")
        self.assertEqual(st1["last_model_advice_notified"]["direction"], "upgrade")
        self.assertEqual(st1["last_model_advice_notified"]["total_turns"], 6)

        # 场景 2：全员空闲无新活且轮次未变（120s 后）既不周期重评也不重推
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "send_message_to_conversation", side_effect=_fake_send), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r2 = daemon.run_poll_cycle(
                self.state_dir, "ma-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + 120,
            )
        self.assertFalse(r2["model_advice_evaluated"])
        self.assertFalse(r2["model_advice_notified"])
        self.assertFalse(r2["delivered"])
        self.assertEqual(len(sent_messages), 1)

        # 场景 3：未到 90s 且未满 6 周期、无新事件无并发跃升 -> 不重复调用 recommend_console_model
        with mock.patch.object(core, "recommend_console_model") as m_rec, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r_skip = daemon.run_poll_cycle(
                self.state_dir, "ma-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + 135,
            )
        self.assertFalse(r_skip["model_advice_evaluated"])
        m_rec.assert_not_called()

        # 场景 4：换新班次（ceo_conversation_id 改变）+ Neon 高水位常规轮 -> 方向切为 downgrade，立即可再次推送
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-down", ".system_generated", "logs", "transcript.jsonl"),
            _make_ceo_events("Gemini Neon (High)", 6, complex_mode=False, tokens=220_000),
        )
        st_switch = core.load_state(self.state_dir)
        st_switch["companies"]["ma-co"]["ceo_conversation_id"] = "ceo-down"
        core.save_state(self.state_dir, st_switch)

        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "send_message_to_conversation", side_effect=_fake_send), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r3 = daemon.run_poll_cycle(
                self.state_dir, "ma-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + 150,
            )
        self.assertTrue(r3["model_advice_evaluated"])
        self.assertEqual(r3["model_advice_action"], "downgrade")
        self.assertTrue(r3["model_advice_notified"])
        self.assertEqual(len(sent_messages), 2)
        self.assertIn("自动切模就绪=downgrade", sent_messages[1][1])
        self.assertIn("Gemini Helium (High)", sent_messages[1][1])

        # 场景 5：全员空闲且无新轮次时，哪怕跨过 900s 冷却（+950s）也严禁重推（保障 30 分钟优雅退出）
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "send_message_to_conversation", side_effect=_fake_send), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r4 = daemon.run_poll_cycle(
                self.state_dir, "ma-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + 1100,
            )
        self.assertFalse(r4["model_advice_evaluated"])
        self.assertFalse(r4["model_advice_notified"])
        self.assertEqual(len(sent_messages), 2)

        # 场景 6：recommend_console_model 抛异常绝不打断主巡检链路（以并发跃升触发评估）
        st_conc = core.load_state(self.state_dir)
        st_conc["companies"]["ma-co"]["workers"]["w-run"] = {
            "worker_id": "w-run",
            "display_role": "研发",
            "conversation_id": "conv-wrun",
            "status": "working",
            "baseline_step": 0,
            "dispatched_at": fmt(base_dt + timedelta(seconds=2200)),
        }
        core.save_state(self.state_dir, st_conc)
        with mock.patch.object(core, "recommend_console_model", side_effect=RuntimeError("boom")), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r_err = daemon.run_poll_cycle(
                self.state_dir, "ma-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + 2200,
            )
        self.assertTrue(r_err["ok"])
        self.assertFalse(r_err["model_advice_evaluated"])

        # 场景 7：在途员工存在且超过评估间隔（>=90s）时可正常触发周期评估；有新活且已过 900s 冷却允许再次通知
        with mock.patch.object(core, "recommend_console_model", return_value={"auto_eligible": False, "auto_action": "none"}) as m_rec_c, \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r_conc = daemon.run_poll_cycle(
                self.state_dir, "ma-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + 2300,
            )
        self.assertTrue(r_conc["model_advice_evaluated"])
        self.assertEqual(r_conc["working_count"], 1)
        m_rec_c.assert_called_once()

    def test_routine_console_turn_blocks_send_message_and_exempts_handoff_summaries(self) -> None:
        is_routine = __import__("console_analytics")._is_routine_console_turn

        # send_message 一律判为非例行复杂轮
        self.assertFalse(
            is_routine(
                "【项目控制台战报】继续处理",
                [{"name": "send_message", "args": {"Recipient": "w1", "Message": "不要动主仓"}}],
            )
        )

        # 控制台写交班摘要（根级 handoff*.md/txt 及 handoffs/*）予以豁免，不再拦死降级
        for safe_path in (
            r"C:\Users\Admin\.gemini\antigravity\project-console\companies\proj-1\handoff_ceo_3.md",
            "/home/user/.gemini/antigravity/project-console/companies/proj-1/handoffs/s3.md",
            r"C:\x\project-console\companies\proj-2\handoff_summary.txt",
        ):
            self.assertTrue(
                is_routine("【项目控制台战报】收口", [{"name": "write_file", "args": {"Path": safe_path, "Content": "sum"}}]),
                msg=f"应豁免合法交班摘要路径: {safe_path}",
            )

        # 业务代码、非法扩展名、路径穿越及工作区目录均严禁豁免
        for unsafe_path in (
            r"C:\repo\src\main.py",
            r"C:\repo\handoff_ceo_3.md",
            r"C:\x\project-console\companies\proj-1\handoff_evil.py",
            r"C:\x\project-console\companies\proj-1\handoffs\evil.py",
            r"C:\x\project-console\companies\proj-1\handoffs\..\..\evil.py",
            r"C:\x\project-console\companies\proj-1\worktrees\w1\src\app.py",
        ):
            self.assertFalse(
                is_routine("【项目控制台战报】收口", [{"name": "write_file", "args": {"Path": unsafe_path, "Content": "x"}}]),
                msg=f"绝不能豁免非元数据路径: {unsafe_path}",
            )

        # 集成验证：Neon 6 轮里最后一轮写 handoff_ceo_3.md 仍能判为可降级 Helium
        evs = []
        base_dt = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
        for i in range(6):
            ts_s = (base_dt + timedelta(seconds=i * 10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            evs.append({
                "step_index": i * 2,
                "type": "USER_INPUT",
                "content": "继续推进当前任务" if i == 0 else "【项目控制台战报】例行验收",
                "created_at": ts_s,
            })
            tcs = (
                [{"name": "write_file", "args": {"Path": "/tmp/project-console/companies/p1/handoff_ceo_3.md", "Content": "handoff"}}]
                if i == 5
                else [{"name": "run_command", "args": {"CommandLine": "python -B console_ctl.py check --all"}}]
            )
            evs.append({
                "step_index": i * 2 + 1,
                "type": "PLANNER_RESPONSE",
                "model": "Gemini Neon (High)",
                "input_tokens": 220_000,
                "cache_read_tokens": 0,
                "tool_calls": tcs,
                "created_at": ts_s,
            })
        comp = {"company_id": "p1", "name": "HandoffCo", "workers": {}, "write_locks": {}}
        adv = core.recommend_console_model(comp, events=evs, brain_root=self.brain_root, app_data_dir=self.app_data)
        self.assertEqual(adv["verdict"], core.MODEL_ADVICE_DOWNGRADE_HELIUM)
        self.assertTrue(adv["auto_eligible"])
        self.assertEqual(adv["auto_action"], "downgrade")

    def test_audit_accept_preserves_recent_rework_with_2h_decay(self) -> None:
        acc_dt = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        acc_iso = acc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        state = core.empty_state()
        state["active_company_id"] = "rw-co"
        state["companies"]["rw-co"] = {
            "company_id": "rw-co",
            "name": "ReworkCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-rw",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "研发",
                    "mode": "readonly",
                    "conversation_id": "conv-rw-1",
                    "status": "review",
                    "rework_round": 2,
                    "baseline_step": 0,
                    "dispatched_at": (acc_dt - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            },
            "write_locks": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        with mock.patch.object(core, "now_iso", return_value=acc_iso), \
             mock.patch.object(core, "run_git_audit", return_value={"worker_touched_changes": []}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}), \
             mock.patch.object(ctl, "_try_mark_conversation_read", return_value={"ok": True, "skipped": True}):
            rc = ctl.cmd_audit(Namespace(
                state_dir="", company_id="rw-co", worker_id="w1",
                accept=True, release_lock=False, full_diff=False, json=True,
            ))
        self.assertEqual(rc, 0)
        comp_after = core.load_state(self.state_dir)["companies"]["rw-co"]
        w_after = comp_after["workers"]["w1"]
        self.assertEqual(w_after["status"], "idle")
        self.assertEqual(w_after["rework_round"], 0)
        self.assertEqual(w_after["last_accepted_rework_round"], 2)
        self.assertEqual(w_after["last_accepted_rework_at"], acc_iso)

        # 构造窗口起始晚于 accepted_at 的 6 轮 Helium 对话，验证仍能跨窗口拾取 2 小时内的返工峰值
        evs_late = []
        for i in range(6):
            ts_s = (acc_dt + timedelta(minutes=30, seconds=i * 5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            evs_late.append({
                "step_index": i * 2,
                "type": "USER_INPUT",
                "content": "继续推进" if i == 0 else "【项目控制台战报】继续",
                "created_at": ts_s,
            })
            evs_late.append({
                "step_index": i * 2 + 1,
                "type": "PLANNER_RESPONSE",
                "model": "Gemini Helium (High)",
                "input_tokens": 50_000,
                "tool_calls": [],
                "created_at": ts_s,
            })

        # 1 小时后（3600s <= 7200s）：rework_max 仍为 2，触发硬升级
        adv_in_win = core.recommend_console_model(
            comp_after, events=evs_late, brain_root=self.brain_root, app_data_dir=self.app_data,
            now_ts=acc_dt.timestamp() + 3600,
        )
        self.assertEqual(adv_in_win["metrics"]["rework_max"], 2)
        self.assertEqual(adv_in_win["verdict"], core.MODEL_ADVICE_UPGRADE_NEON)

        # 2 小时后（7201s > 7200s）：返工信号自动衰减为 0，不再永久锁死高模型
        adv_expired = core.recommend_console_model(
            comp_after, events=evs_late, brain_root=self.brain_root, app_data_dir=self.app_data,
            now_ts=acc_dt.timestamp() + 7201,
        )
        self.assertEqual(adv_expired["metrics"]["rework_max"], 0)
        self.assertEqual(adv_expired["verdict"], core.MODEL_ADVICE_KEEP)

        # 异常未来时间戳（now 早于 last_accepted_rework_at）：同样不锁死
        adv_future = core.recommend_console_model(
            comp_after, events=evs_late, brain_root=self.brain_root, app_data_dir=self.app_data,
            now_ts=acc_dt.timestamp() - 600,
        )
        self.assertEqual(adv_future["metrics"]["rework_max"], 0)

    def test_evolve_correction_pattern_expanded_without_false_positives(self) -> None:
        pat = core.EVOLVE_CORRECTION_PATTERN
        positives = [
            "而你又在等什么？东西呢？我没有看到有员工在工作",
            "东西呢？发我看看",
            "没看到员工干活啊",
            "怎么还没动",
            "怎么还没出来结果",
            "怎么还没给我",
            "怎么还没完",
        ]
        for msg in positives:
            self.assertIsNotNone(pat.search(msg), msg=f"应命中老板追责纠偏: {msg}")

        negatives = [
            "帮我看看登录模块怎么优化",
            "请把这些东西整理到 README 里",
            "目前有哪些员工在工作？",
            "如果还没完成就先继续跑测试",
            "没有看到报错日志，按计划推进",
            "帮我设计一个缓存方案",
            "这个组件怎么还没动画效果？",
            "日志里怎么还没输出？",
            "接口怎么还没给返回值？",
            "日志里没看到员工报错",
        ]
        for msg in negatives:
            self.assertIsNone(pat.search(msg), msg=f"不应误报正常指令/提问: {msg}")

    def test_p3_future_timestamp_guard_and_report_done_overflow_safety(self) -> None:
        base_dt = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = base_dt.timestamp()
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        # 允许 300s 内轻微时钟偏差
        self.assertTrue(daemon.is_fresh_unnotified_idle_report(
            {"last_report": {"notified": False, "reported_at": fmt(base_dt + timedelta(seconds=299))}},
            now_ts=now_ts,
        ))
        # 超出 now + 300s 的未来脏时间戳一律拒绝，防永久挂住
        self.assertFalse(daemon.is_fresh_unnotified_idle_report(
            {"last_report": {"notified": False, "reported_at": fmt(base_dt + timedelta(seconds=301))}},
            now_ts=now_ts,
        ))
        self.assertFalse(daemon.is_fresh_unnotified_idle_report(
            {"last_report": {"notified": False, "reported_at": "2099-01-01T00:00:00Z"}},
            now_ts=now_ts,
        ))

        # report-done 同秒 +1s 推进遇到极大年份 OverflowError 时平滑回退为 core.now_iso()
        fallback_iso = "2026-06-01T12:00:00Z"
        state = core.empty_state()
        state["active_company_id"] = "ovf-co"
        state["companies"]["ovf-co"] = {
            "company_id": "ovf-co",
            "name": "OverflowCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-ovf",
            "workers": {
                "w-ovf": {
                    "worker_id": "w-ovf",
                    "display_role": "测试",
                    "conversation_id": "conv-ovf",
                    "status": "idle",
                    "baseline_step": 0,
                    "last_seen_step": 5,
                    "accepted_at": "9999-12-31T23:59:59Z",
                    "dispatched_at": "2026-06-01T11:00:00Z",
                },
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-ovf"}), \
             mock.patch.object(core, "now_iso", return_value=fallback_iso), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            rc = ctl.cmd_report_done(Namespace(
                state_dir="", company_id="ovf-co", worker_id="w-ovf",
                status="done", summary="边界测试", summary_file=None, json=True,
            ))
        self.assertEqual(rc, 0)
        w_ovf = core.load_state(self.state_dir)["companies"]["ovf-co"]["workers"]["w-ovf"]
        self.assertEqual(w_ovf["status"], "review")
        self.assertEqual(w_ovf["last_report"]["reported_at"], fallback_iso)

    def test_daemon_model_advice_notified_persisted_only_after_delivery(self) -> None:
        base_dt = datetime(2026, 6, 2, 12, 0, 0, tzinfo=timezone.utc)
        base_ts = base_dt.timestamp()
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        state = core.empty_state()
        state["active_company_id"] = "delay-co"
        state["companies"]["delay-co"] = {
            "company_id": "delay-co",
            "name": "DelayAdviceCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-delay",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "研发",
                    "conversation_id": "conv-d1",
                    "status": "working",
                    "baseline_step": 0,
                    "dispatched_at": fmt(base_dt - timedelta(minutes=1)),
                },
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        fake_advice = {
            "auto_eligible": True,
            "auto_action": "upgrade",
            "recommended_model": "neon-high",
            "recommended_model_label": "Gemini Neon (High)",
            "auto_reason": "测试延迟送达",
            "metrics": {"total_turns": 6},
        }

        # 1) 控制台 BUSY：仅入队 pending_events，绝不提前写入 last_model_advice_notified，且 model_advice_notified=False
        with mock.patch.object(core, "recommend_console_model", return_value=fake_advice), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r_busy = daemon.run_poll_cycle(
                self.state_dir, "delay-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts,
            )
        self.assertTrue(r_busy["model_advice_evaluated"])
        self.assertFalse(r_busy["model_advice_notified"])
        self.assertTrue(r_busy["delivery_deferred"])
        st_busy = core.load_state(self.state_dir)["companies"]["delay-co"]
        self.assertNotIn("last_model_advice_notified", st_busy)
        self.assertEqual(len(st_busy["pending_events"]), 1)

        # 2) 滞留 >= 900s 后首次转 IDLE 但 RPC 发送失败：依然不得落盘冷却、不谎报送达、不重复入队
        with mock.patch.object(core, "recommend_console_model", return_value=fake_advice), \
             mock.patch.object(core, "fetch_conversation_state", side_effect=[
                 {"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}},
                 {"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}},
             ]), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": False, "error": "transient"}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r_fail = daemon.run_poll_cycle(
                self.state_dir, "delay-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + 950,
            )
        self.assertFalse(r_fail["delivered"])
        self.assertFalse(r_fail["model_advice_notified"])
        st_fail = core.load_state(self.state_dir)["companies"]["delay-co"]
        self.assertNotIn("last_model_advice_notified", st_fail)
        self.assertEqual(len(st_fail["pending_events"]), 1)

        # 3) 真正送达成功（base_ts + 1000）：此刻才按实际送达时刻写入 last_model_advice_notified
        deliver_ts = base_ts + 1000
        with mock.patch.object(core, "recommend_console_model", return_value=fake_advice), \
             mock.patch.object(core, "fetch_conversation_state", side_effect=[
                 {"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}},
                 {"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}},
             ]), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as m_send, \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r_ok = daemon.run_poll_cycle(
                self.state_dir, "delay-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=deliver_ts,
            )
        self.assertTrue(r_ok["delivered"])
        self.assertTrue(r_ok["model_advice_notified"])
        self.assertEqual(m_send.call_count, 1)
        st_ok = core.load_state(self.state_dir)["companies"]["delay-co"]
        self.assertEqual(st_ok["pending_events"], [])
        self.assertEqual(st_ok["last_model_advice_notified"], {
            "ceo_conversation_id": "ceo-delay",
            "direction": "upgrade",
            "total_turns": 6,
            "notified_at": fmt(base_dt + timedelta(seconds=1000)),
        })

        # 4) 从实际送达时刻起 900s 内（deliver_ts + 800）稳定冷却去重，不重推
        with mock.patch.object(core, "recommend_console_model", return_value=fake_advice), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as m_send2, \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r_cool = daemon.run_poll_cycle(
                self.state_dir, "delay-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=deliver_ts + 800,
            )
        self.assertFalse(r_cool["model_advice_notified"])
        self.assertEqual(m_send2.call_count, 0)

    def test_daemon_idle_no_model_advice_renotify_preserves_graceful_exit(self) -> None:
        base_dt = datetime(2026, 6, 3, 12, 0, 0, tzinfo=timezone.utc)
        base_ts = base_dt.timestamp()
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        state = core.empty_state()
        state["active_company_id"] = "exit-co"
        state["companies"]["exit-co"] = {
            "company_id": "exit-co",
            "name": "GracefulExitCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-exit",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "研发",
                    "conversation_id": "conv-e1",
                    "status": "idle",
                    "accepted_at": fmt(base_dt - timedelta(minutes=5)),
                    "dispatched_at": fmt(base_dt - timedelta(minutes=10)),
                },
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)
        _write_jsonl(
            os.path.join(self.brain_root, "ceo-exit", ".system_generated", "logs", "transcript.jsonl"),
            [{"step_index": 0, "type": "USER_INPUT", "content": "hi", "created_at": fmt(base_dt - timedelta(minutes=10))}],
        )

        fake_advice = {
            "auto_eligible": True,
            "auto_action": "downgrade",
            "recommended_model": "helium-high",
            "recommended_model_label": "Gemini Helium (High)",
            "auto_reason": "持续满足降级",
            "metrics": {"total_turns": 8},
        }
        # 首次巡检允许触发一次并送达
        with mock.patch.object(core, "recommend_console_model", return_value=fake_advice), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as m_send, \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            r_first = daemon.run_poll_cycle(
                self.state_dir, "exit-co",
                brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts,
            )
        self.assertTrue(r_first["model_advice_notified"])
        self.assertEqual(m_send.call_count, 1)

        # 全员空闲 + 轮次无新增：跨过 900s（+1000s 与 +1900s）绝不重评重推，pending/working/blocked/review 始终为 0，确保 30min 优雅退出
        for offset in (1000, 1900):
            with mock.patch.object(core, "recommend_console_model", return_value=fake_advice) as m_rec, \
                 mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
                 mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as m_send_later, \
                 mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
                r_idle = daemon.run_poll_cycle(
                    self.state_dir, "exit-co",
                    brain_root=self.brain_root, app_data_dir=self.app_data, now_ts=base_ts + offset,
                )
            self.assertFalse(r_idle["model_advice_evaluated"])
            self.assertFalse(r_idle["model_advice_notified"])
            self.assertEqual(r_idle["working_count"], 0)
            self.assertEqual(r_idle["blocked_count"], 0)
            self.assertEqual(r_idle["pending_count"], 0)
            self.assertEqual(r_idle["unnotified_review_count"], 0)
            m_rec.assert_not_called()
            m_send_later.assert_not_called()

        # 纯函数断言：全员空闲且无新增轮次，即使超过 900s 冷却也绝不放行
        last_rec = core.load_state(self.state_dir)["companies"]["exit-co"]["last_model_advice_notified"]
        self.assertFalse(daemon._should_notify_model_advice(
            last_rec, "ceo-exit", "downgrade", 8, base_ts + 5000, has_active_work=False,
        ))
        # 但一旦确实新增了轮次且已过冷却，则允许再次放行
        self.assertTrue(daemon._should_notify_model_advice(
            last_rec, "ceo-exit", "downgrade", 9, base_ts + 1000, has_active_work=False,
        ))

    def test_audit_accept_handles_corrupted_rework_round_value(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "bad-rw"
        state["companies"]["bad-rw"] = {
            "company_id": "bad-rw",
            "name": "BadReworkCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-brw",
            "workers": {
                "w1": {
                    "worker_id": "w1",
                    "display_role": "研发",
                    "mode": "readonly",
                    "conversation_id": "conv-brw",
                    "status": "review",
                    "rework_round": "not-a-number",
                    "baseline_step": 0,
                },
            },
            "write_locks": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)
        with mock.patch.object(core, "run_git_audit", return_value={"worker_touched_changes": []}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}), \
             mock.patch.object(ctl, "_try_mark_conversation_read", return_value={"ok": True, "skipped": True}):
            rc = ctl.cmd_audit(Namespace(
                state_dir="", company_id="bad-rw", worker_id="w1",
                accept=True, release_lock=False, full_diff=False, json=True,
            ))
        self.assertEqual(rc, 0)
        w1 = core.load_state(self.state_dir)["companies"]["bad-rw"]["workers"]["w1"]
        self.assertEqual(w1["rework_round"], 0)
        self.assertNotIn("last_accepted_rework_round", w1)

    def test_format_idle_duration_and_compute_worker_idle_hours(self) -> None:
        base_dt = datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc)
        base_ts = base_dt.timestamp()
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        self.assertEqual(core.format_idle_duration(None), "")
        self.assertEqual(core.format_idle_duration(-1.0), "0m")
        self.assertEqual(core.format_idle_duration(0.3), "18m")
        self.assertEqual(core.format_idle_duration(0.999), "1.0h")
        self.assertEqual(core.format_idle_duration(2.34), "2.3h")
        self.assertEqual(core.format_idle_duration(26.4), "1.1d")

        # 优先级：accepted_at -> last_report.reported_at -> dispatched_at -> created_at
        w_acc = {
            "accepted_at": fmt(base_dt - timedelta(minutes=30)),
            "last_report": {"reported_at": fmt(base_dt - timedelta(hours=3))},
            "dispatched_at": fmt(base_dt - timedelta(hours=5)),
            "created_at": fmt(base_dt - timedelta(hours=10)),
        }
        self.assertAlmostEqual(core.compute_worker_idle_hours(w_acc, now_ts=base_ts), 0.5, places=3)

        w_rep = {
            "accepted_at": "invalid-ts",
            "last_report": {"reported_at": fmt(base_dt - timedelta(hours=2))},
            "dispatched_at": fmt(base_dt - timedelta(hours=5)),
        }
        self.assertAlmostEqual(core.compute_worker_idle_hours(w_rep, now_ts=base_ts), 2.0, places=3)

        w_disp = {"dispatched_at": fmt(base_dt - timedelta(hours=4))}
        self.assertAlmostEqual(core.compute_worker_idle_hours(w_disp, now_ts=base_ts), 4.0, places=3)

        w_created = {"created_at": fmt(base_dt - timedelta(hours=24))}
        self.assertAlmostEqual(core.compute_worker_idle_hours(w_created, now_ts=base_ts), 24.0, places=3)

        # 未来脏时间戳夹紧为 0.0
        w_future = {"accepted_at": fmt(base_dt + timedelta(hours=5))}
        self.assertEqual(core.compute_worker_idle_hours(w_future, now_ts=base_ts), 0.0)
        self.assertIsNone(core.compute_worker_idle_hours({}, now_ts=base_ts))

    def test_archive_worker_four_safety_gates_force_and_rpc_failure(self) -> None:
        now_dt = datetime.now(timezone.utc)
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        wt_dir = os.path.join(self.tmp.name, "existing-wt")
        os.makedirs(wt_dir, exist_ok=True)
        norm_repo = core.normalize_repo_path(self.repo_dir)

        state = core.empty_state()
        state["active_company_id"] = "gate-co"
        state["companies"]["gate-co"] = {
            "company_id": "gate-co",
            "name": "GateCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-gate",
            "write_locks": {
                norm_repo: {"repo_path": self.repo_dir, "worker_id": "w-lock", "acquired_at": fmt(now_dt)},
            },
            "workers": {
                "w-working": {"worker_id": "w-working", "conversation_id": "c-w", "status": "working"},
                "w-review": {"worker_id": "w-review", "conversation_id": "c-r", "status": "review"},
                "w-blocked": {"worker_id": "w-blocked", "conversation_id": "c-b", "status": "blocked"},
                "w-wt": {"worker_id": "w-wt", "conversation_id": "c-wt", "status": "idle", "worktree_path": wt_dir},
                "w-lock": {"worker_id": "w-lock", "conversation_id": "c-l", "status": "idle"},
                "w-fresh": {
                    "worker_id": "w-fresh",
                    "conversation_id": "c-f",
                    "status": "idle",
                    "accepted_at": fmt(now_dt - timedelta(minutes=10)),
                    "last_report": {"notified": False, "status": "done", "reported_at": fmt(now_dt - timedelta(minutes=1))},
                },
                "w-safe": {"worker_id": "w-safe", "conversation_id": "c-s", "status": "idle", "accepted_at": fmt(now_dt - timedelta(hours=5))},
            },
        }
        core.save_state(self.state_dir, state)

        # 1) 默认模式拦下全部 4 类风险员工，且不调 RPC、不改账本
        for wid, expected_code in (
            ("w-working", "status_active"),
            ("w-review", "status_active"),
            ("w-blocked", "status_active"),
            ("w-wt", "worktree_exists"),
            ("w-lock", "write_lock_held"),
            ("w-fresh", "fresh_unnotified_report"),
        ):
            buf = []
            with mock.patch.object(core, "update_conversation_annotations") as m_upd, \
                 mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf.append
                rc = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="gate-co", worker_id=wid, force=False, json=True))
            self.assertEqual(rc, 1, f"{wid} should be blocked")
            m_upd.assert_not_called()
            payload = json.loads("".join(buf))
            self.assertTrue(payload["blocked"])
            self.assertIn(expected_code, [b["code"] for b in payload["blockers"]])

        # 2) --force 可越过门禁并同步释放写锁
        with mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            rc_force = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="gate-co", worker_id="w-lock", force=True, json=True))
        self.assertEqual(rc_force, 0)
        st_after_force = core.load_state(self.state_dir)["companies"]["gate-co"]
        self.assertEqual(st_after_force["workers"]["w-lock"]["status"], "archived")
        self.assertTrue(st_after_force["workers"]["w-lock"].get("archived_at"))
        self.assertEqual(st_after_force["write_locks"], {})

        # 3) RPC 失败（返回 error 或抛异常）时绝不把账本误标 archived
        with mock.patch.object(core, "update_conversation_annotations", return_value={"error": "rpc down"}):
            rc_err = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="gate-co", worker_id="w-safe", force=False, json=True))
        self.assertEqual(rc_err, 1)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["gate-co"]["workers"]["w-safe"]["status"], "idle")

        with mock.patch.object(core, "update_conversation_annotations", side_effect=RuntimeError("boom")):
            rc_exc = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="gate-co", worker_id="w-safe", force=False, json=True))
        self.assertEqual(rc_exc, 1)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["gate-co"]["workers"]["w-safe"]["status"], "idle")

        # 4) 正常归档成功落账 archived_at
        with mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_ok, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            rc_ok = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="gate-co", worker_id="w-safe", force=False, json=True))
        self.assertEqual(rc_ok, 0)
        self.assertTrue(m_ok.call_args.kwargs.get("archived"))
        self.assertIn("worker-retired", m_ok.call_args.kwargs.get("tags") or [])
        self.assertTrue(m_ok.call_args.kwargs.get("title", "").startswith("[已归档]"))
        w_safe = core.load_state(self.state_dir)["companies"]["gate-co"]["workers"]["w-safe"]
        self.assertEqual(w_safe["status"], "archived")
        self.assertTrue(w_safe.get("archived_at"))

    def test_cleanup_workers_dry_run_all_companies_thresholds_cap_and_rpc_fault_isolation(self) -> None:
        self.assertEqual(core.DEFAULT_IDLE_ARCHIVE_HOURS, 0.5)
        parser = ctl.build_parser()
        self.assertEqual(parser.parse_args(["cleanup-workers"]).idle_hours, 0.5)
        ns_cw = parser.parse_args(["cleanup-workers", "--all-companies", "--idle-hours", "3", "--high-water-pct", "40", "--max-idle-keep", "2", "--dry-run", "--json"])
        self.assertTrue(ns_cw.all_companies)
        self.assertEqual(ns_cw.idle_hours, 3.0)
        self.assertEqual(ns_cw.max_idle_keep, 2)
        self.assertTrue(ns_cw.dry_run)

        now_dt = datetime.now(timezone.utc)
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        wt_dir = os.path.join(self.tmp.name, "cw-wt")
        os.makedirs(wt_dir, exist_ok=True)
        norm_repo = core.normalize_repo_path(self.repo_dir)

        state = core.empty_state()
        state["active_company_id"] = "c1"
        state["companies"]["c1"] = {
            "company_id": "c1",
            "name": "C1",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-c1",
            "write_locks": {norm_repo: {"repo_path": self.repo_dir, "worker_id": "w_lock"}},
            "workers": {
                "w_hw": {"worker_id": "w_hw", "conversation_id": "cv-hw", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=20)), "last_context_usage_pct": 45.2},
                "w_old": {"worker_id": "w_old", "conversation_id": "cv-old", "status": "idle", "accepted_at": fmt(now_dt - timedelta(hours=21, minutes=6)), "last_context_usage_pct": 12.0},
                "w_cap_old": {"worker_id": "w_cap_old", "conversation_id": "cv-co", "status": "idle", "accepted_at": fmt(now_dt - timedelta(hours=2)), "last_context_usage_pct": 10.0},
                "w_keep_1": {"worker_id": "w_keep_1", "conversation_id": "cv-k1", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=50)), "last_context_usage_pct": 10.0},
                "w_keep_2": {"worker_id": "w_keep_2", "conversation_id": "cv-k2", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=10)), "last_context_usage_pct": 10.0},
                "w_wt": {"worker_id": "w_wt", "conversation_id": "cv-wt", "status": "idle", "accepted_at": fmt(now_dt - timedelta(hours=30)), "worktree_path": wt_dir, "last_context_usage_pct": 80.0},
                "w_lock": {"worker_id": "w_lock", "conversation_id": "cv-lk", "status": "idle", "accepted_at": fmt(now_dt - timedelta(hours=30)), "last_context_usage_pct": 80.0},
                "w_working": {"worker_id": "w_working", "conversation_id": "cv-wk", "status": "working", "last_context_usage_pct": 90.0},
            },
        }
        state["companies"]["c2"] = {
            "company_id": "c2",
            "name": "C2",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-c2",
            "workers": {
                "w_c2_fail": {"worker_id": "w_c2_fail", "conversation_id": "cv-c2f", "status": "idle", "accepted_at": fmt(now_dt - timedelta(hours=8)), "last_context_usage_pct": 15.0},
                "w_c2_ok": {"worker_id": "w_c2_ok", "conversation_id": "cv-c2o", "status": "idle", "accepted_at": fmt(now_dt - timedelta(hours=7)), "last_context_usage_pct": 15.0},
            },
        }
        core.save_state(self.state_dir, state)

        # 互斥校验：--all-companies 与 --company-id 不能同时传
        rc_bad = ctl.cmd_cleanup_workers(Namespace(state_dir="", company_id="c1", all_companies=True, idle_hours=4.0, high_water_pct=40.0, max_idle_keep=2, dry_run=True, json=True))
        self.assertEqual(rc_bad, 1)

        # 1) --dry-run 不写盘不调 RPC
        buf_dry = []
        with mock.patch.object(core, "update_conversation_annotations") as m_upd, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_dry.append
            rc_dry = ctl.cmd_cleanup_workers(Namespace(
                state_dir="", company_id="", all_companies=True,
                idle_hours=4.0, high_water_pct=40.0, max_idle_keep=2, dry_run=True, json=True,
            ))
        self.assertEqual(rc_dry, 0)
        m_upd.assert_not_called()
        dry_res = json.loads("".join(buf_dry))
        self.assertEqual(dry_res["archived_count"], 0)
        self.assertEqual(dry_res["planned_count"], 5)
        reasons_map = {x["worker_id"]: x["reason"] for x in dry_res["planned"]}
        self.assertIn("high_water(45.2%)", reasons_map["w_hw"])
        self.assertIn("idle_timeout(", reasons_map["w_old"])
        self.assertEqual(reasons_map["w_cap_old"], "cap_overflow")
        self.assertNotIn("w_keep_1", reasons_map)
        self.assertNotIn("w_keep_2", reasons_map)
        self.assertNotIn("w_wt", reasons_map)
        self.assertNotIn("w_lock", reasons_map)
        self.assertNotIn("w_working", reasons_map)

        # 2) 真实执行：cv-c2f RPC 失败时不误标账本，其余 4 个全部成功归档
        def _fake_ann(cid: str, **kwargs):
            if cid == "cv-c2f":
                return {"error": "simulated failure"}
            return {"ok": True}

        buf_run = []
        with mock.patch.object(core, "update_conversation_annotations", side_effect=_fake_ann), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_run.append
            rc_run = ctl.cmd_cleanup_workers(Namespace(
                state_dir="", company_id="", all_companies=True,
                idle_hours=4.0, high_water_pct=40.0, max_idle_keep=2, dry_run=False, json=True,
            ))
        self.assertEqual(rc_run, 0)
        run_res = json.loads("".join(buf_run))
        self.assertEqual(run_res["archived_count"], 4)
        self.assertEqual(run_res["error_count"], 1)
        self.assertEqual(run_res["errors"][0]["worker_id"], "w_c2_fail")

        st_after = core.load_state(self.state_dir)["companies"]
        self.assertEqual(st_after["c1"]["workers"]["w_hw"]["status"], "archived")
        self.assertEqual(st_after["c1"]["workers"]["w_old"]["status"], "archived")
        self.assertEqual(st_after["c1"]["workers"]["w_cap_old"]["status"], "archived")
        self.assertEqual(st_after["c1"]["workers"]["w_keep_1"]["status"], "idle")
        self.assertEqual(st_after["c1"]["workers"]["w_keep_2"]["status"], "idle")
        self.assertEqual(st_after["c1"]["workers"]["w_wt"]["status"], "idle")
        self.assertEqual(st_after["c1"]["workers"]["w_lock"]["status"], "idle")
        self.assertEqual(st_after["c1"]["workers"]["w_working"]["status"], "working")
        self.assertEqual(st_after["c2"]["workers"]["w_c2_fail"]["status"], "idle")
        self.assertEqual(st_after["c2"]["workers"]["w_c2_ok"]["status"], "archived")

    def test_audit_accept_high_water_auto_archive_and_safety(self) -> None:
        wt_dir = os.path.join(self.tmp.name, "aud-wt")
        os.makedirs(wt_dir, exist_ok=True)
        state = core.empty_state()
        state["active_company_id"] = "aud-hw"
        state["companies"]["aud-hw"] = {
            "company_id": "aud-hw",
            "name": "AudHwCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-ahw",
            "workers": {
                "w-high": {"worker_id": "w-high", "mode": "readonly", "conversation_id": "conv-high", "status": "review", "baseline_step": 0},
                "w-low": {"worker_id": "w-low", "mode": "readonly", "conversation_id": "conv-low", "status": "review", "baseline_step": 0},
                "w-wt-high": {"worker_id": "w-wt-high", "mode": "worktree", "worktree_path": wt_dir, "conversation_id": "conv-wth", "status": "review", "baseline_step": 0},
                "w-rpc-fail": {"worker_id": "w-rpc-fail", "mode": "readonly", "conversation_id": "conv-rf", "status": "review", "baseline_step": 0},
            },
            "write_locks": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        # 默认阈值 500k：210k=42.0%，100k=20.0%
        for conv, tok in (("conv-high", 210000), ("conv-low", 100000), ("conv-wth", 250000), ("conv-rf", 220000)):
            _write_jsonl(
                os.path.join(self.brain_root, conv, ".system_generated", "logs", "transcript_full.jsonl"),
                [{"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": tok, "content": "done"}],
            )

        with mock.patch.object(core, "run_git_audit", return_value={"worker_touched_changes": []}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}), \
             mock.patch.object(ctl, "_try_mark_conversation_read", return_value={"ok": True, "skipped": False, "last_modified_time": "2026-12-25T00:00:00Z"}):
            # 1) >=40% 且安全 -> 自动归档
            buf_h = []
            with mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_upd_h, \
                 mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_h.append
                rc_h = ctl.cmd_audit(Namespace(state_dir="", company_id="aud-hw", worker_id="w-high", accept=True, release_lock=False, full_diff=False, json=True))
            self.assertEqual(rc_h, 0)
            res_h = json.loads("".join(buf_h))
            self.assertTrue(res_h["auto_archived"])
            self.assertIn("high_water(", res_h["auto_archive_reason"])
            m_upd_h.assert_called_once()

            # 2) <40% -> 保持 idle
            buf_l = []
            with mock.patch.object(core, "update_conversation_annotations") as m_upd_l, \
                 mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_l.append
                rc_l = ctl.cmd_audit(Namespace(state_dir="", company_id="aud-hw", worker_id="w-low", accept=True, release_lock=False, full_diff=False, json=True))
            self.assertEqual(rc_l, 0)
            self.assertFalse(json.loads("".join(buf_l))["auto_archived"])
            m_upd_l.assert_not_called()

            # 3) >=40% 但 worktree 仍存在 -> 不自动归档
            buf_w = []
            with mock.patch.object(core, "update_conversation_annotations") as m_upd_w, \
                 mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_w.append
                rc_w = ctl.cmd_audit(Namespace(state_dir="", company_id="aud-hw", worker_id="w-wt-high", accept=True, release_lock=False, full_diff=False, json=True))
            self.assertEqual(rc_w, 0)
            self.assertFalse(json.loads("".join(buf_w))["auto_archived"])
            m_upd_w.assert_not_called()

            # 4) >=40% 但归档 RPC 失败 -> 安全降级保留 idle，不影响验收成功
            buf_f = []
            with mock.patch.object(core, "update_conversation_annotations", return_value={"error": "offline"}), \
                 mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_f.append
                rc_f = ctl.cmd_audit(Namespace(state_dir="", company_id="aud-hw", worker_id="w-rpc-fail", accept=True, release_lock=False, full_diff=False, json=True))
            self.assertEqual(rc_f, 0)
            res_f = json.loads("".join(buf_f))
            self.assertFalse(res_f["auto_archived"])
            self.assertTrue(res_f.get("auto_archive_warning"))

        ws = core.load_state(self.state_dir)["companies"]["aud-hw"]["workers"]
        self.assertEqual(ws["w-high"]["status"], "archived")
        self.assertEqual(ws["w-low"]["status"], "idle")
        self.assertEqual(ws["w-wt-high"]["status"], "idle")
        self.assertEqual(ws["w-rpc-fail"]["status"], "idle")

    def test_handoff_ceo_auto_archives_stale_or_warm_high_workers_only(self) -> None:
        now_dt = datetime.now(timezone.utc)
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        state = core.empty_state()
        state["active_company_id"] = "ho-co"
        state["companies"]["ho-co"] = {
            "company_id": "ho-co",
            "name": "HandoffCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-ho-1",
            "ceo_generation": 1,
            "workers": {
                "w_stale": {"worker_id": "w_stale", "conversation_id": "c-stale", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=35)), "last_context_usage_pct": 10.0},
                "w_pct25": {"worker_id": "w_pct25", "conversation_id": "c-pct25", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=15)), "last_context_usage_pct": 26.0},
                "w_hot": {"worker_id": "w_hot", "conversation_id": "c-hot", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=20)), "last_context_usage_pct": 18.0},
                "w_working": {"worker_id": "w_working", "conversation_id": "c-work", "status": "working", "last_context_usage_pct": 50.0},
            },
            "write_locks": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        buf = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-ho-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="ho-co", summary="交班", summary_file=None,
                title="", allow_custom_title=False, model=None, apply_advice=False,
                archive_old=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc, 0)
        res = json.loads("".join(buf))
        self.assertEqual(res["auto_archived_workers_count"], 2)
        archived_ids = {x["worker_id"] for x in res["auto_archived_workers"]}
        self.assertEqual(archived_ids, {"w_stale", "w_pct25"})
        ws = core.load_state(self.state_dir)["companies"]["ho-co"]["workers"]
        self.assertEqual(ws["w_stale"]["status"], "archived")
        self.assertEqual(ws["w_pct25"]["status"], "archived")
        self.assertEqual(ws["w_hot"]["status"], "idle")
        self.assertEqual(ws["w_working"]["status"], "working")

    def test_hire_replace_auto_archives_old_worker_conversation(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="rep-co", name="RepCo", workspace=self.repo_dir, ceo_id="ceo-rep", project_id="", pin=False, json=True))

        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "conv-old-1", "via": "StartCascade"}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            self.assertEqual(ctl.cmd_hire(Namespace(
                state_dir="", company_id="rep-co", worker_id="w1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="任务1", prompt="p1", prompt_file=None,
                model=None, model_from_ceo=False, replace=False, json=True,
            )), 0)

        # 1) 创建新员工失败时绝不误归档旧员工
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": False, "error": "rpc fail"}), \
             mock.patch.object(core, "update_conversation_annotations") as m_upd_fail:
            rc_fail = ctl.cmd_hire(Namespace(
                state_dir="", company_id="rep-co", worker_id="w1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="任务2", prompt="p2", prompt_file=None,
                model=None, model_from_ceo=False, replace=True, json=True,
            ))
        self.assertEqual(rc_fail, 1)
        m_upd_fail.assert_not_called()

        # 2) 旧员工已完工空闲后，成功替换并自动归档旧对话且消蓝点
        core.update_state(
            self.state_dir,
            lambda s: s["companies"]["rep-co"]["workers"]["w1"].__setitem__("status", "idle"),
        )
        buf_rep = []
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "conv-new-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_upd_ok, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_rep.append
            rc_rep = ctl.cmd_hire(Namespace(
                state_dir="", company_id="rep-co", worker_id="w1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="任务2", prompt="p2", prompt_file=None,
                model=None, model_from_ceo=False, replace=True, json=True,
            ))
        self.assertEqual(rc_rep, 0)
        res_rep = json.loads("".join(buf_rep))
        self.assertTrue(res_rep["replaced_old_archived"])
        self.assertEqual(res_rep["replaced_old_conversation_id"], "conv-old-1")
        self.assertEqual(m_upd_ok.call_args.args, ("conv-old-1",))
        self.assertTrue(m_upd_ok.call_args.kwargs.get("archived"))
        self.assertIn("worker-retired", m_upd_ok.call_args.kwargs.get("tags") or [])

    def test_daemon_auto_archive_periodic_and_idle_exit_without_resetting_idle_since(self) -> None:
        self.assertEqual(daemon.AUTO_ARCHIVE_SWEEP_INTERVAL_SECONDS, 900)
        state = core.empty_state()
        state["active_company_id"] = "dm-arch"
        state["companies"]["dm-arch"] = {
            "company_id": "dm-arch",
            "name": "DmArchCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-dm",
            "workers": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        # 模拟时间线：0(启动) -> 100(设 idle_since=100) -> 950(触发 900s periodic 清扫，不重置 idle_since) -> 1950(距 idle_since 1850>=1800 合并仅触发一次 idle_exit 清扫并退出)
        mono_seq = iter([0.0, 100.0, 950.0, 1950.0])
        sweep_calls = []

        idle_poll = {"ok": True, "working_count": 0, "blocked_count": 0, "pending_count": 0, "unnotified_review_count": 0}
        with mock.patch.object(sys, "argv", ["console_daemon.py", "--company-id", "dm-arch", "--state-dir", self.state_dir, "--interval", "5", "--idle-exit-minutes", "30"]), \
             mock.patch.object(daemon.time, "monotonic", side_effect=lambda: next(mono_seq)), \
             mock.patch.object(daemon.time, "sleep"), \
             mock.patch.object(daemon, "run_poll_cycle", return_value=idle_poll), \
             mock.patch.object(daemon, "_run_auto_archive_sweep_safe", side_effect=lambda sd, cid, lp, reason="periodic", idle_hours=None: sweep_calls.append((reason, idle_hours))) as m_sweep, \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            rc = daemon.main()
        self.assertEqual(rc, 0)
        self.assertEqual([r for r, _ in sweep_calls], ["periodic", "idle_exit"])
        self.assertIsNone(sweep_calls[0][1])
        self.assertAlmostEqual(sweep_calls[1][1], core.DEFAULT_IDLE_ARCHIVE_HOURS - 1.0 / 60.0, places=6)
        self.assertEqual(m_sweep.call_count, 2)

        # 异常隔离验证：auto_archive_company_workers 抛异常时绝不外泄
        log_path = core.get_daemon_log_path(self.state_dir, "dm-arch")
        with mock.patch.object(core, "auto_archive_company_workers", side_effect=RuntimeError("sweep boom")):
            res_err = daemon._run_auto_archive_sweep_safe(self.state_dir, "dm-arch", log_path, reason="periodic")
        self.assertIsNone(res_err)

    def test_daemon_idle_exit_sweep_alignment_tolerance_and_short_exit_guard(self) -> None:
        self.assertEqual(core.DEFAULT_IDLE_ARCHIVE_HOURS, 0.5)
        self.assertAlmostEqual(daemon._compute_idle_exit_archive_hours(1800), 0.5 - 1.0 / 60.0, places=6)
        self.assertAlmostEqual(daemon._compute_idle_exit_archive_hours(1740), 0.5 - 1.0 / 60.0, places=6)
        self.assertEqual(daemon._compute_idle_exit_archive_hours(300), 0.5)

        now_dt = datetime.now(timezone.utc)
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        idle_poll = {"ok": True, "working_count": 0, "blocked_count": 0, "pending_count": 0, "unnotified_review_count": 0}

        # 1) 默认 idle_exit_minutes=30：闲置 29.5m 命中 60s 容差安全归档，28.5m 与 5.5m 保持 idle
        state_30 = core.empty_state()
        state_30["active_company_id"] = "dm-tol-30"
        state_30["companies"]["dm-tol-30"] = {
            "company_id": "dm-tol-30",
            "name": "DmTol30",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-tol-30",
            "workers": {
                "w_29_5m": {"worker_id": "w_29_5m", "conversation_id": "c-295", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=29, seconds=30)), "last_context_usage_pct": 10.0},
                "w_28_5m": {"worker_id": "w_28_5m", "conversation_id": "c-285", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=28, seconds=30)), "last_context_usage_pct": 10.0},
                "w_5_5m": {"worker_id": "w_5_5m", "conversation_id": "c-055", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=5, seconds=30)), "last_context_usage_pct": 10.0},
            },
            "write_locks": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, state_30)

        mono_30 = iter([0.0, 10.0, 1820.0])
        with mock.patch.object(sys, "argv", ["console_daemon.py", "--company-id", "dm-tol-30", "--state-dir", self.state_dir, "--interval", "5", "--idle-exit-minutes", "30"]), \
             mock.patch.object(daemon.time, "monotonic", side_effect=lambda: next(mono_30)), \
             mock.patch.object(daemon.time, "sleep"), \
             mock.patch.object(daemon, "run_poll_cycle", return_value=idle_poll), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            self.assertEqual(daemon.main(), 0)

        ws_30 = core.load_state(self.state_dir)["companies"]["dm-tol-30"]["workers"]
        self.assertEqual(ws_30["w_29_5m"]["status"], "archived")
        self.assertEqual(ws_30["w_28_5m"]["status"], "idle")
        self.assertEqual(ws_30["w_5_5m"]["status"], "idle")

        # 2) 短退出时间 --idle-exit-minutes 5：不提前误归档 5.5m / 28.5m，且不启用 60s 容差误归档 29.5m
        state_5 = core.empty_state()
        state_5["active_company_id"] = "dm-tol-5"
        state_5["companies"]["dm-tol-5"] = {
            "company_id": "dm-tol-5",
            "name": "DmTol5",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-tol-5",
            "workers": {
                "w_29_5m": {"worker_id": "w_29_5m", "conversation_id": "c-s-295", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=29, seconds=30)), "last_context_usage_pct": 10.0},
                "w_5_5m": {"worker_id": "w_5_5m", "conversation_id": "c-s-055", "status": "idle", "accepted_at": fmt(now_dt - timedelta(minutes=5, seconds=30)), "last_context_usage_pct": 10.0},
            },
            "write_locks": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, state_5)

        mono_5 = iter([0.0, 10.0, 320.0])
        with mock.patch.object(sys, "argv", ["console_daemon.py", "--company-id", "dm-tol-5", "--state-dir", self.state_dir, "--interval", "5", "--idle-exit-minutes", "5"]), \
             mock.patch.object(daemon.time, "monotonic", side_effect=lambda: next(mono_5)), \
             mock.patch.object(daemon.time, "sleep"), \
             mock.patch.object(daemon, "run_poll_cycle", return_value=idle_poll), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_upd_5, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            self.assertEqual(daemon.main(), 0)

        m_upd_5.assert_not_called()
        ws_5 = core.load_state(self.state_dir)["companies"]["dm-tol-5"]["workers"]
        self.assertEqual(ws_5["w_29_5m"]["status"], "idle")
        self.assertEqual(ws_5["w_5_5m"]["status"], "idle")

    def test_auto_archive_reads_missing_context_pct_from_transcript_and_ignores_nan_inf(self) -> None:
        now_dt = datetime.now(timezone.utc)
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        state = core.empty_state()
        state["active_company_id"] = "miss-pct"
        state["companies"]["miss-pct"] = {
            "company_id": "miss-pct",
            "name": "MissPctCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-mp",
            "workers": {
                "w_miss_hw": {
                    "worker_id": "w_miss_hw",
                    "conversation_id": "conv-mp-hw",
                    "status": "idle",
                    "accepted_at": fmt(now_dt - timedelta(minutes=10)),
                },
                "w_nan": {
                    "worker_id": "w_nan",
                    "conversation_id": "conv-mp-nan",
                    "status": "idle",
                    "accepted_at": fmt(now_dt - timedelta(minutes=10)),
                    "last_context_usage_pct": float("nan"),
                },
                "w_inf": {
                    "worker_id": "w_inf",
                    "conversation_id": "conv-mp-inf",
                    "status": "idle",
                    "accepted_at": fmt(now_dt - timedelta(minutes=10)),
                    "last_context_usage_pct": "inf",
                },
            },
            "write_locks": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        # 真实 transcript：220k / 500k = 44.0% >= 40%
        _write_jsonl(
            os.path.join(self.brain_root, "conv-mp-hw", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 220000, "content": "done"}],
        )

        # 1) 验证 dry_run 能正确读取 transcript 识别高水位，且 NaN/Inf 安全忽略不误归档
        plan_res = core.auto_archive_company_workers(
            self.state_dir,
            "miss-pct",
            dry_run=True,
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
        )
        self.assertEqual(plan_res["planned_count"], 1)
        self.assertEqual(plan_res["planned"][0]["worker_id"], "w_miss_hw")
        self.assertIn("high_water(44.0%)", plan_res["planned"][0]["reason"])

        # 2) 验证真实执行也成功归档 w_miss_hw，而 w_nan / w_inf 保持 idle
        with mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            exec_res = core.auto_archive_company_workers(
                self.state_dir,
                "miss-pct",
                dry_run=False,
                brain_root=self.brain_root,
                app_data_dir=self.app_data,
            )
        self.assertEqual(exec_res["archived_count"], 1)
        ws = core.load_state(self.state_dir)["companies"]["miss-pct"]["workers"]
        self.assertEqual(ws["w_miss_hw"]["status"], "archived")
        self.assertEqual(ws["w_nan"]["status"], "idle")
        self.assertEqual(ws["w_inf"]["status"], "idle")

    def test_archive_worker_and_auto_archive_commit_race_guards(self) -> None:
        now_dt = datetime.now(timezone.utc)
        fmt = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        norm_repo = core.normalize_repo_path(self.repo_dir)

        state = core.empty_state()
        state["active_company_id"] = "race-co"
        state["companies"]["race-co"] = {
            "company_id": "race-co",
            "name": "RaceCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-race",
            "workers": {
                "w_wake": {"worker_id": "w_wake", "conversation_id": "c-old-wake", "status": "idle", "accepted_at": fmt(now_dt - timedelta(hours=5))},
                "w_swap": {"worker_id": "w_swap", "conversation_id": "c-old-swap", "status": "idle", "accepted_at": fmt(now_dt - timedelta(hours=5))},
                "w_auto": {"worker_id": "w_auto", "conversation_id": "c-auto", "status": "idle", "accepted_at": fmt(now_dt - timedelta(hours=5)), "last_context_usage_pct": 50.0},
            },
            "write_locks": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        # 1) cmd_archive_worker RPC 期间员工被唤醒为 working 且持锁 -> 锁内复核拦截，不落盘、不释锁
        def _rpc_wakes_worker(cid: str, **kwargs):
            def _mut(st: dict) -> None:
                c = st["companies"]["race-co"]
                c["workers"]["w_wake"]["status"] = "working"
                c["write_locks"][norm_repo] = {"repo_path": self.repo_dir, "worker_id": "w_wake"}
            core.update_state(self.state_dir, _mut)
            return {"ok": True}

        buf_w = []
        with mock.patch.object(core, "update_conversation_annotations", side_effect=_rpc_wakes_worker), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_w.append
            rc_w = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="race-co", worker_id="w_wake", force=False, json=True))
        self.assertEqual(rc_w, 1)
        self.assertTrue(json.loads("".join(buf_w))["conflict"])
        st_w = core.load_state(self.state_dir)["companies"]["race-co"]
        self.assertEqual(st_w["workers"]["w_wake"]["status"], "working")
        self.assertIn(norm_repo, st_w["write_locks"])

        # 2) cmd_archive_worker --force RPC 期间员工被替换为新对话 -> 锁内校验 conversation_id 拦截，不覆写不释锁
        def _rpc_swaps_conv(cid: str, **kwargs):
            def _mut(st: dict) -> None:
                c = st["companies"]["race-co"]
                c["workers"]["w_swap"]["conversation_id"] = "c-new-swap"
                c["workers"]["w_swap"]["status"] = "working"
                c["write_locks"][norm_repo] = {"repo_path": self.repo_dir, "worker_id": "w_swap"}
            core.update_state(self.state_dir, _mut)
            return {"ok": True}

        buf_s = []
        with mock.patch.object(core, "update_conversation_annotations", side_effect=_rpc_swaps_conv), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_s.append
            rc_s = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="race-co", worker_id="w_swap", force=True, json=True))
        self.assertEqual(rc_s, 1)
        res_s = json.loads("".join(buf_s))
        self.assertTrue(res_s["conflict"])
        self.assertEqual(res_s["reason"], "conversation_changed")
        st_s = core.load_state(self.state_dir)["companies"]["race-co"]
        self.assertEqual(st_s["workers"]["w_swap"]["conversation_id"], "c-new-swap")
        self.assertEqual(st_s["workers"]["w_swap"]["status"], "working")
        self.assertIn(norm_repo, st_s["write_locks"])

        # 3) execute_auto_archive_candidates RPC 期间员工刚拿到写锁（status 仍为 idle） -> _commit_one 二次门禁拦截
        def _rpc_acquires_lock(cid: str, **kwargs):
            def _mut(st: dict) -> None:
                c = st["companies"]["race-co"]
                c["write_locks"][norm_repo] = {"repo_path": self.repo_dir, "worker_id": "w_auto"}
            core.update_state(self.state_dir, _mut)
            return {"ok": True}

        with mock.patch.object(core, "update_conversation_annotations", side_effect=_rpc_acquires_lock), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}):
            res_auto = core.execute_auto_archive_candidates(
                self.state_dir,
                "race-co",
                [{"worker_id": "w_auto", "conversation_id": "c-auto", "title": "t", "reason": "high_water(50.0%)"}],
                dry_run=False,
            )
        self.assertEqual(res_auto["archived_count"], 0)
        self.assertEqual(res_auto["skipped_count"], 1)
        self.assertEqual(core.load_state(self.state_dir)["companies"]["race-co"]["workers"]["w_auto"]["status"], "idle")

        # 4) 验证 future_skew_seconds 在 auto_archive_company_workers 中生效透传
        future_rep_dt = now_dt + timedelta(seconds=600)
        core.update_state(
            self.state_dir,
            lambda st: st["companies"]["race-co"]["workers"].__setitem__(
                "w_skew",
                {
                    "worker_id": "w_skew",
                    "conversation_id": "c-skew",
                    "status": "idle",
                    "accepted_at": fmt(now_dt - timedelta(hours=5)),
                    "last_report": {"notified": False, "status": "done", "reported_at": fmt(future_rep_dt)},
                },
            ),
        )
        res_skew = core.auto_archive_company_workers(
            self.state_dir,
            "race-co",
            dry_run=True,
            now_ts=now_dt.timestamp(),
            fresh_window_seconds=1800,
            future_skew_seconds=900,
            read_missing_context_pct=False,
        )
        skipped_ids = {s["worker_id"] for s in res_skew["skipped"]}
        self.assertIn("w_skew", skipped_ids)

    def test_p1_1_corrupt_state_blocks_update_state_without_overwrite(self) -> None:
        state_path = core.get_state_path(self.state_dir)
        os.makedirs(self.state_dir, exist_ok=True)
        # 1) 损坏 JSON：strict=True 与 update_state 必须抛错且原文件毫发无损
        corrupt_raw = "{corrupt json!!!"
        with open(state_path, "w", encoding="utf-8") as fh:
            fh.write(corrupt_raw)
        # 默认 strict=False 保持只读向后兼容
        compat = core.load_state(self.state_dir)
        self.assertEqual(compat["companies"], {})
        with self.assertRaises(json.JSONDecodeError):
            core.load_state(self.state_dir, strict=True)
        with self.assertRaises(json.JSONDecodeError):
            core.update_state(self.state_dir, lambda st: st.__setitem__("active_company_id", "oops"))
        with open(state_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), corrupt_raw)

        # 2) 非 dict 根节点 JSON：strict=True 与 update_state 必须抛 ValueError 且原文件不被覆盖
        list_raw = '["not", "a", "dict"]'
        with open(state_path, "w", encoding="utf-8") as fh:
            fh.write(list_raw)
        with self.assertRaises(ValueError):
            core.load_state(self.state_dir, strict=True)
        with self.assertRaises(ValueError):
            core.update_state(self.state_dir, lambda st: st.__setitem__("active_company_id", "oops"))
        with open(state_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), list_raw)

        # 3) 文件不存在时 update_state 正常初始化 empty_state 并落盘
        os.remove(state_path)
        _, _ = core.update_state(self.state_dir, lambda st: st.__setitem__("active_company_id", "fresh"))
        self.assertEqual(core.load_state(self.state_dir, strict=True)["active_company_id"], "fresh")

    def test_p1_2_rotate_worker_clears_old_fields_prevents_false_auto_archive(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(
                state_dir="", company_id="rot-clr", name="RotClrCo", workspace=self.repo_dir,
                ceo_id="ceo-rc", project_id="", pin=False, json=True,
            ))

        def _seed(st: dict) -> None:
            st["companies"]["rot-clr"]["workers"]["dev"] = {
                "worker_id": "dev",
                "role": "dev",
                "display_role": "研发",
                "mode": "readonly",
                "repo_dir": self.repo_dir,
                "work_dir": self.repo_dir,
                "conversation_id": "old-conv-75",
                "generation": 1,
                "status": "idle",
                "dispatch_count": 7,
                "rework_round": 2,
                "last_context_usage_pct": 75.0,
                "last_health_level": "CRITICAL",
                "last_seen_step": 120,
                "last_diagnosis": "IDLE_DONE",
                "last_run_state": "RUN_STATE_IDLE",
                "last_startup_error": "old err",
                "last_stateful_tools": ["ssh"],
                "accepted_at": "2020-01-01T00:00:00Z",
                "last_accepted_rework_round": 2,
                "last_accepted_rework_at": "2020-01-01T00:00:00Z",
                "last_marked_read_modified_time": "2026-12-24T01:00:00Z",
                "last_marked_read_at": "2026-12-24T01:00:05Z",
            }

        core.update_state(self.state_dir, _seed)
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "new-conv-0", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}):
            rc = ctl.cmd_rotate_worker(Namespace(
                state_dir="", company_id="rot-clr", worker_id="dev", task_title="接力",
                handoff="交接单", handoff_file=None, model=None, archive_old=True, json=True,
            ))
        self.assertEqual(rc, 0)
        w = core.load_state(self.state_dir)["companies"]["rot-clr"]["workers"]["dev"]
        self.assertEqual(w["conversation_id"], "new-conv-0")
        self.assertIsNone(w["last_context_usage_pct"])
        self.assertIsNone(w["last_health_level"])
        self.assertEqual(w["last_seen_step"], -1)
        self.assertIsNone(w["last_diagnosis"])
        self.assertIsNone(w["accepted_at"])
        self.assertIsNone(w["last_marked_read_modified_time"])
        self.assertIsNone(w["last_marked_read_at"])
        self.assertEqual(w["rework_round"], 0)
        self.assertEqual(w["dispatch_count"], 1)
        self.assertNotIn("last_startup_error", w)
        self.assertNotIn("last_stateful_tools", w)
        self.assertNotIn("last_accepted_rework_round", w)
        self.assertNotIn("last_accepted_rework_at", w)

        # 新员工 transcript 为空时验收，绝不会回退读到上一任 75% 高水位而被误自动归档
        buf = []
        with mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}) as m_arch, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc_a = ctl.cmd_audit(Namespace(
                state_dir="", company_id="rot-clr", worker_id="dev",
                accept=True, release_lock=False, full_diff=False, json=True,
            ))
        self.assertEqual(rc_a, 0)
        aud_res = json.loads("".join(buf))
        self.assertFalse(aud_res["auto_archived"])
        arch_calls = [
            c for c in m_arch.call_args_list
            if (c.args and c.args[0] == "new-conv-0") or c.kwargs.get("archived") is True
        ]
        self.assertEqual(arch_calls, [])
        w_after = core.load_state(self.state_dir)["companies"]["rot-clr"]["workers"]["dev"]
        self.assertEqual(w_after["status"], "idle")

    def test_p1_3_rotate_worker_commits_before_archiving_old(self) -> None:
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(
                state_dir="", company_id="rot-ord", name="RotOrdCo", workspace=self.repo_dir,
                ceo_id="ceo-ro", project_id="", pin=False, json=True,
            ))
        core.update_state(
            self.state_dir,
            lambda st: st["companies"]["rot-ord"]["workers"].__setitem__("dev", {
                "worker_id": "dev", "role": "dev", "display_role": "研发", "mode": "readonly",
                "repo_dir": self.repo_dir, "work_dir": self.repo_dir,
                "conversation_id": "old-ro-1", "generation": 1, "status": "idle",
            }),
        )

        # 1) 正常流程：必须先落盘新员工，再归档旧对话
        events_seq = []
        orig_update_state = core.update_state

        def _spy_update(sdir, mutator, *a, **kw):
            res = orig_update_state(sdir, mutator, *a, **kw)
            w_now = res[0]["companies"]["rot-ord"]["workers"]["dev"]
            if w_now.get("conversation_id") == "new-ro-2":
                events_seq.append("commit_new")
            return res

        def _spy_ann(cid, **kw):
            if cid == "old-ro-1" and kw.get("archived") is True:
                events_seq.append("archive_old")
            return {"ok": True}

        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "new-ro-2", "via": "StartCascade"}), \
             mock.patch.object(core, "update_state", side_effect=_spy_update), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=_spy_ann), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}}):
            rc = ctl.cmd_rotate_worker(Namespace(
                state_dir="", company_id="rot-ord", worker_id="dev", task_title="接力",
                handoff="交接单", handoff_file=None, model=None, archive_old=True, json=True,
            ))
        self.assertEqual(rc, 0)
        self.assertEqual(events_seq, ["commit_new", "archive_old"])

        # 2) 落盘失败时绝不归档旧对话
        arch_called = []
        def _fail_commit(sdir, mutator, *a, **kw):
            raise RuntimeError("disk full")

        def _spy_ann_fail(cid, **kw):
            arch_called.append((cid, kw))
            return {"ok": True}

        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "new-ro-3", "via": "StartCascade"}), \
             mock.patch.object(core, "update_state", side_effect=_fail_commit), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=_spy_ann_fail):
            with self.assertRaises(RuntimeError):
                ctl.cmd_rotate_worker(Namespace(
                    state_dir="", company_id="rot-ord", worker_id="dev", task_title="接力2",
                    handoff="交接单2", handoff_file=None, model=None, archive_old=True, json=True,
                ))
        old_arch_calls = [c for c in arch_called if c[0] == "new-ro-2"]
        self.assertEqual(old_arch_calls, [])
        orphan_arch_calls = [c for c in arch_called if c[0] == "new-ro-3"]
        self.assertEqual(len(orphan_arch_calls), 1)
        self.assertTrue(orphan_arch_calls[0][1].get("archived"))

        # 3) 旧对话归档 RPC 失败仅记录警告，已落盘的新员工完好无损
        buf_warn = []
        with mock.patch.object(core, "extract_source_execution_config", return_value={"plan_execute": False}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "new-ro-4", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"error": "timeout"}), \
             mock.patch("sys.stdout") as fake_out, \
             mock.patch("sys.stderr"):
            fake_out.write.side_effect = buf_warn.append
            rc_w = ctl.cmd_rotate_worker(Namespace(
                state_dir="", company_id="rot-ord", worker_id="dev", task_title="接力3",
                handoff="交接单3", handoff_file=None, model=None, archive_old=True, json=True,
            ))
        self.assertEqual(rc_w, 0)
        res_w = json.loads("".join(buf_warn))
        self.assertFalse(res_w["archived_old"])
        self.assertTrue(res_w.get("archive_old_warning"))
        self.assertEqual(core.load_state(self.state_dir)["companies"]["rot-ord"]["workers"]["dev"]["conversation_id"], "new-ro-4")

    def test_p2_1_daemon_skips_archived_workers_from_trajectory_summaries_rpc(self) -> None:
        state = core.empty_state()
        state["active_company_id"] = "arch-skip"
        state["companies"]["arch-skip"] = {
            "company_id": "arch-skip",
            "name": "ArchSkip",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-as",
            "workers": {
                "w-a1": {"worker_id": "w-a1", "conversation_id": "c-a1", "status": "archived"},
                "w-a2": {"worker_id": "w-a2", "conversation_id": "c-a2", "status": "archived"},
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)
        with mock.patch.object(core, "fetch_all_trajectory_summaries") as mock_traj, \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}):
            res = daemon.run_poll_cycle(self.state_dir, "arch-skip", brain_root=self.brain_root, app_data_dir=self.app_data)
        self.assertTrue(res["ok"])
        mock_traj.assert_not_called()

    def test_p2_2_normalize_repo_path_uses_realpath(self) -> None:
        fake_real = os.path.join(self.tmp.name, "real_repo")
        with mock.patch.object(os.path, "realpath", return_value=fake_real) as mock_rp:
            out = core.normalize_repo_path(os.path.join(self.tmp.name, "short~1"))
        mock_rp.assert_called_once()
        self.assertEqual(out, os.path.normcase(fake_real))

    def test_p2_3_hire_rolls_back_lock_and_worktree_on_midway_exception(self) -> None:
        self._init_git_repo()
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(
                state_dir="", company_id="hire-rb", name="HireRbCo", workspace=self.repo_dir,
                ceo_id="ceo-hr", project_id="", pin=False, json=True,
            ))

        # 1) write-shared 在 create_conversation_and_send 抛异常时自动释放写锁
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                ctl.cmd_hire(Namespace(
                    state_dir="", company_id="hire-rb", worker_id="wsdev", role="dev", display_role="共享开发",
                    mode="write-shared", workspace=self.repo_dir, branch="", task_title="任务",
                    prompt="干活", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
                ))
        self.assertEqual(core.load_state(self.state_dir)["companies"]["hire-rb"]["write_locks"], {})

        # 2) worktree 在 create_conversation_and_send 抛异常时自动清理 worktree 与新建分支
        wt_branch = "pc/hire-rb/wtfail"
        wt_expected = os.path.join(core.get_company_dir(self.state_dir, "hire-rb"), "worktrees", "wtfail")
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", side_effect=RuntimeError("wt boom")):
            with self.assertRaises(RuntimeError):
                ctl.cmd_hire(Namespace(
                    state_dir="", company_id="hire-rb", worker_id="wtfail", role="dev", display_role="分支开发",
                    mode="worktree", workspace=self.repo_dir, branch=wt_branch, task_title="任务",
                    prompt="干活", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
                ))
        self.assertFalse(os.path.exists(wt_expected))
        rc_b, out_b, _ = core._run_git(self.repo_dir, ["branch", "--list", wt_branch])
        self.assertEqual(rc_b, 0)
        self.assertEqual(out_b.strip(), "")

        # 3) --replace 替换原本已持有写锁的同名员工，中途抛异常回滚时不得误释放原有写锁
        norm_repo = core.normalize_repo_path(self.repo_dir)
        core.update_state(
            self.state_dir,
            lambda st: (
                st["companies"]["hire-rb"]["workers"].__setitem__(
                    "helddev",
                    {
                        "worker_id": "helddev",
                        "role": "dev",
                        "display_role": "持锁开发",
                        "mode": "write-shared",
                        "repo_dir": self.repo_dir,
                        "work_dir": self.repo_dir,
                        "conversation_id": "old-held-1",
                        "generation": 1,
                        "status": "idle",
                    },
                ),
                st["companies"]["hire-rb"]["write_locks"].__setitem__(
                    norm_repo,
                    {"repo_path": self.repo_dir, "worker_id": "helddev", "acquired_at": "2026-12-25T00:00:00Z"},
                ),
            ),
        )
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", side_effect=RuntimeError("replace boom")):
            with self.assertRaises(RuntimeError):
                ctl.cmd_hire(Namespace(
                    state_dir="", company_id="hire-rb", worker_id="helddev", role="dev", display_role="持锁开发",
                    mode="write-shared", workspace=self.repo_dir, branch="", task_title="替换任务",
                    prompt="干活", prompt_file=None, model=None, model_from_ceo=False, replace=True, json=True,
                ))
        locks_after = core.load_state(self.state_dir)["companies"]["hire-rb"]["write_locks"]
        self.assertIn(norm_repo, locks_after)
        self.assertEqual(locks_after[norm_repo]["worker_id"], "helddev")

    def test_p2_4_daemon_pid_cmdline_check_and_atomic_pid_write(self) -> None:
        pid_path = core.get_daemon_pid_path(self.state_dir, "pid-co")
        log_path = core.get_daemon_log_path(self.state_dir, "pid-co")
        os.makedirs(os.path.dirname(pid_path), exist_ok=True)
        with open(pid_path, "w", encoding="utf-8") as fh:
            fh.write("99999")

        # 1) _get_daemon_status 拒绝被无关进程复用的 PID
        with mock.patch.object(core, "is_pid_alive", return_value=True), \
             mock.patch.object(core, "get_process_command_line", return_value="python unrelated_server.py"):
            st_reused = ctl._get_daemon_status(self.state_dir, "pid-co")
        self.assertFalse(st_reused["running"])
        self.assertTrue(st_reused.get("pid_reused"))

        # 2) _get_daemon_status 正常识别真正的 console_daemon.py
        with mock.patch.object(core, "is_pid_alive", return_value=True), \
             mock.patch.object(core, "get_process_command_line", return_value="python console_daemon.py --company-id pid-co"):
            st_ok = ctl._get_daemon_status(self.state_dir, "pid-co")
        self.assertTrue(st_ok["running"])

        # 3) _try_acquire_and_write_pid：旧 PID 被复用时允许新实例接管并原子写入自己 PID
        with mock.patch.object(core, "is_pid_alive", return_value=True), \
             mock.patch.object(core, "get_process_command_line", return_value="notepad.exe"):
            acquired = daemon._try_acquire_and_write_pid(pid_path, log_path)
        self.assertTrue(acquired)
        with open(pid_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), str(os.getpid()))

        # 4) _try_acquire_and_write_pid：旧 PID 确系存活守护时拒绝双实例启动
        with open(pid_path, "w", encoding="utf-8") as fh:
            fh.write("88888")
        with mock.patch.object(core, "is_pid_alive", return_value=True), \
             mock.patch.object(core, "get_process_command_line", return_value="python console_daemon.py --company-id pid-co"):
            acquired_dup = daemon._try_acquire_and_write_pid(pid_path, log_path)
        self.assertFalse(acquired_dup)

        # 5) _is_daemon_pid_running / _try_acquire_and_write_pid：PID 存活但 cmdline 为 None 时保守判定存活，阻止双守护启动
        with mock.patch.object(core, "is_pid_alive", return_value=True), \
             mock.patch.object(core, "get_process_command_line", return_value=None):
            self.assertTrue(daemon._is_daemon_pid_running(88888))
            acquired_unknown = daemon._try_acquire_and_write_pid(pid_path, log_path)
        self.assertFalse(acquired_unknown)
        with open(pid_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), "88888")

    def test_p2_5_archive_race_rollback_rpc_and_narrowed_exceptions(self) -> None:
        norm_repo = core.normalize_repo_path(self.repo_dir)
        state = core.empty_state()
        state["active_company_id"] = "rb-arch"
        state["companies"]["rb-arch"] = {
            "company_id": "rb-arch",
            "name": "RbArchCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-rb",
            "workers": {
                "w_cli": {"worker_id": "w_cli", "role": "dev", "title": "[员工·研发 #1] 任务A", "conversation_id": "c-cli", "status": "idle"},
                "w_auto": {"worker_id": "w_auto", "role": "dev", "title": "[员工·研发 #1] 任务B", "conversation_id": "c-auto", "status": "idle", "last_context_usage_pct": 55.0},
            },
            "write_locks": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, state)

        # 1) cmd_archive_worker 竞态拒写后触发 archived=False 反向恢复 RPC
        cli_calls = []
        def _cli_upd(cid, **kw):
            cli_calls.append((cid, dict(kw)))
            if kw.get("archived") is True:
                core.update_state(self.state_dir, lambda st: st["companies"]["rb-arch"]["workers"]["w_cli"].__setitem__("status", "working"))
            return {"ok": True}

        buf = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"annotations": {"title": "原标题A", "tags": ["t1"]}, "state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=_cli_upd), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out, \
             mock.patch("sys.stderr"):
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_archive_worker(Namespace(state_dir="", company_id="rb-arch", worker_id="w_cli", force=False, json=True))
        self.assertEqual(rc, 1)
        payload = json.loads("".join(buf))
        self.assertTrue(payload["rollback_attempted"])
        self.assertTrue(payload["rollback_ok"])
        self.assertEqual(len(cli_calls), 2)
        self.assertFalse(cli_calls[1][1]["archived"])
        self.assertEqual(cli_calls[1][1]["title"], "原标题A")
        self.assertEqual(cli_calls[1][1]["tags"], ["t1"])

        # 2) execute_auto_archive_candidates 竞态拒写后触发 archived=False 反向恢复 RPC
        auto_calls = []
        def _auto_upd(cid, **kw):
            auto_calls.append((cid, dict(kw)))
            if kw.get("archived") is True:
                core.update_state(self.state_dir, lambda st: st["companies"]["rb-arch"]["write_locks"].__setitem__(norm_repo, {"repo_path": self.repo_dir, "worker_id": "w_auto"}))
            return {"ok": True}

        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"annotations": {"title": "原标题B", "tags": ["t2"]}, "state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "update_conversation_annotations", side_effect=_auto_upd), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch("sys.stderr"):
            res_auto = core.execute_auto_archive_candidates(
                self.state_dir, "rb-arch",
                [{"worker_id": "w_auto", "conversation_id": "c-auto", "title": "t", "reason": "high_water(55.0%)"}],
                dry_run=False,
            )
        self.assertEqual(res_auto["archived_count"], 0)
        self.assertTrue(res_auto["skipped"][0]["rollback_ok"])
        self.assertEqual(len(auto_calls), 2)
        self.assertFalse(auto_calls[1][1]["archived"])
        self.assertEqual(auto_calls[1][1]["title"], "原标题B")
        self.assertEqual(auto_calls[1][1]["tags"], ["t2"])

        # 3) 收窄后的 except 不再吞掉 TypeError 编程级错误
        core.update_state(
            self.state_dir,
            lambda st: st["companies"]["rb-arch"]["workers"].__setitem__("w_err", {
                "worker_id": "w_err", "conversation_id": "c-err", "status": "idle", "last_context_usage_pct": None,
            }),
        )
        with mock.patch.object(core, "find_transcript_path", return_value=os.path.join(self.tmp.name, "fake.jsonl")), \
             mock.patch.object(core, "load_transcript", side_effect=TypeError("bug!")):
            with self.assertRaises(TypeError):
                core.auto_archive_company_workers(self.state_dir, "rb-arch", dry_run=True, read_missing_context_pct=True)

    def test_docs_sync_cleanup_workers_and_no_reusable_label(self) -> None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for doc_name in ("README.md", "CHANGELOG.md"):
            doc_path = os.path.join(repo_root, doc_name)
            with open(doc_path, "r", encoding="utf-8") as fh:
                content = fh.read()
            self.assertNotIn("[可复用]", content, f"{doc_name} 不得再残留 [可复用]")
            self.assertIn("cleanup-workers", content, f"{doc_name} 必须包含 cleanup-workers")
        with open(os.path.join(repo_root, "README.md"), "r", encoding="utf-8") as fh:
            readme = fh.read()
        self.assertIn("21 个子命令", readme)
        self.assertNotIn("20 个子命令", readme)

    def test_l1_1_readonly_reports_whitelist_and_audit_prints_violation_paths(self) -> None:
        """L1-1: 放行 reports/ 安全文本与 brain 非 .system_generated 摘要，严拒逃逸与脚本，并在文本告警列出越权路径。"""
        self._init_git_repo()
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="l1-ro", name="L1RO", workspace=self.repo_dir, ceo_id="ceo-l1", project_id="", pin=False, json=True))
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "conv-l1-ro", "via": "StartCascade"}):
            ctl.cmd_hire(Namespace(
                state_dir="", company_id="l1-ro", worker_id="r1", role="researcher", display_role="体检",
                mode="readonly", workspace="", branch="", task_title="只读报告", prompt="只读", prompt_file=None,
                model=None, model_from_ceo=False, replace=False, json=True,
            ))

        comp_dir = core.get_company_dir(self.state_dir, "l1-ro")
        # 1) 应放行的安全路径
        allow_paths = [
            os.path.join(comp_dir, "reports", "pc_evolve_audit.md"),
            os.path.join(comp_dir, "reports", "sub", "notes.txt"),
            os.path.join(comp_dir, "reports", "summary_draft.json"),
            os.path.join(self.brain_root, "conv-l1-ro", "iter-self-oss-summary.txt"),
            os.path.join(self.brain_root, "conv-l1-ro", "pc-l1-report-final.md"),
            os.path.join(self.brain_root, "conv-l1-ro", "中文摘要.md"),
            os.path.join(self.brain_root, "conv-l1-ro", "notes", "draft.txt"),
        ]
        for ap in allow_paths:
            self.assertTrue(
                core.is_readonly_safe_report_path(
                    ap,
                    state_dir=self.state_dir,
                    company_id="l1-ro",
                    brain_root=self.brain_root,
                    conv_id="conv-l1-ro",
                    workspace_dir=self.repo_dir,
                    work_dir=self.repo_dir,
                ),
                f"合法报告路径应被放行: {ap}",
            )

        # 2) 必须 100% 拦截的对抗路径
        deny_paths = [
            os.path.join(comp_dir, "reports", "evil.py"),
            os.path.join(comp_dir, "reports", "evil.ps1"),
            os.path.join(comp_dir, "reports", "evil.sh"),
            os.path.join(comp_dir, "reports", "evil.bat"),
            os.path.join(comp_dir, "reports", "evil.cmd"),
            os.path.join(comp_dir, "reports", "evil.exe"),
            os.path.join(comp_dir, "reports", "state.json"),
            os.path.join(comp_dir, "reports", "constraints.md"),
            os.path.join(comp_dir, "reports", ".state.lock"),
            os.path.join(comp_dir, "reports", "..", "constraints.md"),
            os.path.join(comp_dir, "reports", "..", "worktrees", "wt1", "a.md"),
            os.path.join(comp_dir, "reports", "..", "..", "..", "state.json"),
            os.path.join(self.state_dir, "companies", "other-co", "reports", "a.md"),
            os.path.join(self.brain_root, "conv-l1-ro", "evil.py"),
            os.path.join(self.brain_root, "conv-l1-ro", "evil.ps1"),
            os.path.join(self.brain_root, "conv-l1-ro", "evil.sh"),
            os.path.join(self.brain_root, "conv-l1-ro", "evil.bat"),
            os.path.join(self.brain_root, "conv-l1-ro", "evil.cmd"),
            os.path.join(self.brain_root, "conv-l1-ro", "data.json"),
            os.path.join(self.brain_root, "conv-l1-ro", ".hidden.md"),
            os.path.join(self.brain_root, "conv-l1-ro", ".system_generated", "iter-summary.txt"),
            os.path.join(self.brain_root, "other-conv", "summary.txt"),
            os.path.join(PLUGIN_ROOT, "skills", "project-console", "scripts", "console_git.py"),
            os.path.join(self.repo_dir, "report.md"),
            os.path.join(comp_dir, "reports", "report.md:hidden"),
        ]
        for dp in deny_paths:
            self.assertFalse(
                core.is_readonly_safe_report_path(
                    dp,
                    state_dir=self.state_dir,
                    company_id="l1-ro",
                    brain_root=self.brain_root,
                    conv_id="conv-l1-ro",
                    workspace_dir=self.repo_dir,
                    work_dir=self.repo_dir,
                ),
                f"越权/危险路径不应被放行: {dp}",
            )

        # 3) cmd_audit 文本模式直接透出前 5 条违规路径并注明总数
        t_path = os.path.join(self.brain_root, "conv-l1-ro", ".system_generated", "logs", "transcript_full.jsonl")
        seven_bad = [os.path.join(comp_dir, "reports", f"bad_{i}.py") for i in range(7)]
        _write_jsonl(
            t_path,
            [
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [{"name": "write_file", "args": {"Path": p}} for p in seven_bad],
                }
            ],
        )
        buf = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_audit(Namespace(state_dir="", company_id="l1-ro", worker_id="r1", accept=False, release_lock=False, json=False))
        self.assertEqual(rc, 0)
        txt = "".join(buf)
        self.assertIn("[高危告警]", txt)
        self.assertIn("bad_0.py", txt)
        self.assertIn("bad_4.py", txt)
        self.assertNotIn("bad_5.py", txt)
        self.assertIn("共 7 条", txt)

    def test_l1_2_git_write_command_precision_and_bypass_defense(self) -> None:
        """L1-2: 精准放行只读 git config / stash list|show / 引号内关键词，严格拦截写操作与拼接绕过。"""
        safe_cmds = [
            "git -C $wt status --short --branch; git -C $wt config user.name; git -C $wt config user.email",
            'git -C "C:\\my repo" config user.name',
            "git config --get user.name",
            "git config --get-all core.autocrlf",
            "git config --get-regexp '^user\\.'",
            "git config --show-origin user.name",
            "git config --show-scope user.name",
            "git config --local user.email",
            "git config --list",
            "git config -l",
            "git stash list",
            "git stash show",
            "git stash show -p",
            "git stash show stash@{0}",
            'rg "git add" README.md',
            'echo "git checkout main"',
            'Select-String -Pattern "git reset --hard" -Path src\\a.py',
            "git -c core.quotepath=false status --short",
            "git branch -a",
            "git branch --show-current",
            "git tag -l",
            "git worktree list",
        ]
        safe_events = [
            {
                "step_index": i + 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": cmd}}],
            }
            for i, cmd in enumerate(safe_cmds)
        ]
        safe_warns = core.detect_readonly_shell_write_warnings(safe_events, after_step=-1)
        self.assertEqual(safe_warns, [], f"只读 Git/搜索命令不应误报: {safe_warns}")

        bad_cmds = [
            'git config user.name "Alice"',
            'git config --local user.name "Alice"',
            "git config --unset user.name",
            "git config --unset-all user.name",
            'git config --add user.name "Alice"',
            'git config --replace-all user.name "Alice"',
            "git config --edit",
            "git config -e",
            "git config --remove-section user",
            "git config --rename-section old new",
            "git config",
            "git config --show-origin",
            "git config user.name=Alice",
            "git config set user.name Alice",
            "git config --get --unset user.name",
            "git stash",
            "git stash -u",
            "git stash push -m wip",
            "git stash pop",
            "git stash apply",
            "git stash drop",
            "git stash clear",
            "git stash save wip",
            "git stash store deadbeef",
            "git stash branch new-br",
            "git stash create",
            "git branch -D tmp",
            "git branch --delete tmp",
            "git tag -a v1.0 -m release",
            "git worktree add ../wt2 HEAD",
            "git status; git reset --hard",
            "git status && git reset --hard",
            "git status || git checkout main",
            "echo hi | git apply",
            "echo $(git reset --hard)",
            'echo "$(git commit -m oops)"',
            'bash -c "git status; git reset --hard"',
            "powershell -NoProfile -Command 'git reset --hard'",
            'git -c alias.s="!echo pwn" s',
            "& git.exe reset --hard",
            "git status & git reset --hard",
        ]
        bad_events = [
            {
                "step_index": 100 + i,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": cmd}}],
            }
            for i, cmd in enumerate(bad_cmds)
        ]
        bad_warns = core.detect_readonly_shell_write_warnings(bad_events, after_step=-1)
        hit_steps = {w["step_index"] for w in bad_warns if "git_write_command" in w["reasons"]}
        for i, cmd in enumerate(bad_cmds):
            self.assertIn(100 + i, hit_steps, f"真实 Git 写命令/绕过未被拦截: {cmd}")

    def test_l1_3_context_health_and_calibration_use_denoised_stateful_detection(self) -> None:
        """L1-3: analyze_context_health 与 calibrate_from_local_history 均使用去噪版活状态检测，且保留旧导出兼容。"""
        self.assertTrue(callable(core.detect_stateful_tools_in_calls))
        noisy_events = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "MODEL_PLACEHOLDER_M532",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "a.py", "Content": "ego-browser playwright ssh docker"}},
                    {"name": "write_file", "args": {"Path": "report.md", "Content": "调研 ego-browser 与 playwright"}},
                    {"name": "run_command", "args": {"CommandLine": "Select-String -Pattern 'ego-browser|playwright|ssh' console.py"}},
                    {"name": "run_command", "args": {"CommandLine": "rg 'docker ps' README.md"}},
                ],
            }
        ]
        health_noisy = core.analyze_context_health(noisy_events, os.path.join(self.brain_root, "noisy-c"), self.app_data)
        self.assertEqual(health_noisy["recent_stateful_tools"], [])

        real_events = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "MODEL_PLACEHOLDER_M532",
                "tool_calls": [
                    {"name": "mcp_playwright_click", "args": {"selector": "#btn"}},
                    {"name": "run_command", "args": {"CommandLine": "ssh user@host 'docker ps'"}},
                ],
            }
        ]
        health_real = core.analyze_context_health(real_events, os.path.join(self.brain_root, "real-c"), self.app_data)
        self.assertIn("playwright", health_real["recent_stateful_tools"])
        self.assertIn("ssh", health_real["recent_stateful_tools"])
        self.assertIn("docker", health_real["recent_stateful_tools"])

        # 本地校准也应完全去噪（仅统计真实工具调用）
        _write_jsonl(
            os.path.join(self.brain_root, "cal-noisy", ".system_generated", "logs", "transcript_full.jsonl"),
            noisy_events,
        )
        _write_jsonl(
            os.path.join(self.brain_root, "cal-real", ".system_generated", "logs", "transcript_full.jsonl"),
            real_events,
        )
        cal = core.calibrate_from_local_history(self.brain_root, self.app_data)
        st_counts = cal["profile"]["stateful_tool_counts"]
        self.assertEqual(st_counts.get("ego-browser", 0), 0)
        self.assertEqual(st_counts.get("playwright", 0), 1)
        self.assertEqual(st_counts.get("ssh", 0), 1)
        self.assertEqual(st_counts.get("docker", 0), 1)

    def test_l1_4_evolve_backlog_count_and_blocking_worker_status(self) -> None:
        """L1-4: evolve 返回 unscanned_backlog_count 并在文本摘要提醒，同时为战报阻塞标注最新状态并剥离冗余前缀。"""
        st = core.empty_state()
        st["active_company_id"] = "evo-l1"
        workers = {
            "w-done": {
                "worker_id": "w-done",
                "conversation_id": "conv-w-done",
                "status": "archived",
                "last_report": {"status": "done"},
            },
            "w-arch": {
                "worker_id": "w-arch",
                "conversation_id": "conv-w-arch",
                "status": "archived",
                "last_report": {"status": "blocked"},
            },
            "w-blk": {
                "worker_id": "w-blk",
                "conversation_id": "conv-w-blk",
                "status": "blocked",
                "last_diagnosis": "STALLED_OR_BLOCKED",
            },
        }
        # 补足到 34 个 worker + 1 个 console = 35 条未审会话，max_conversations=30 => backlog=5
        for i in range(31):
            wid = f"w-extra-{i:02d}"
            cid = f"conv-extra-{i:02d}"
            workers[wid] = {"worker_id": wid, "conversation_id": cid, "status": "idle"}
            _write_jsonl(
                os.path.join(self.brain_root, cid, ".system_generated", "logs", "transcript_full.jsonl"),
                [{"step_index": 0, "type": "USER_INPUT", "content": "【项目控制台工单】ok"}],
            )
        for cid in ("conv-w-done", "conv-w-arch", "conv-w-blk"):
            _write_jsonl(
                os.path.join(self.brain_root, cid, ".system_generated", "logs", "transcript_full.jsonl"),
                [{"step_index": 0, "type": "USER_INPUT", "content": "【项目控制台工单】ok"}],
            )
        # 控制台历史战报：含 <USER_REQUEST> 【项目控制台战报】项目：... 冗余前缀
        ceo_tpath = os.path.join(self.brain_root, "ceo-evo-l1", ".system_generated", "logs", "transcript_full.jsonl")
        _write_jsonl(
            ceo_tpath,
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "content": (
                        "<USER_REQUEST>\n"
                        "【项目控制台战报】\n"
                        "项目：测试项目（evo-l1）\n"
                        "1. [阻塞/需人工] 员工 `w-done`：需要扫码登录后台\n"
                        "</USER_REQUEST>"
                    ),
                },
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "content": (
                        "<USER_REQUEST>\n"
                        "【项目控制台战报】\n"
                        "项目：测试项目（evo-l1）\n"
                        "1. [阻塞/需人工] 员工 `w-arch`：等待人工审批权限\n"
                        "</USER_REQUEST>"
                    ),
                },
            ],
        )
        # 确保控制台与三条目标员工对话排在 mtime 最前面
        import time as _time
        now_t = _time.time()
        for idx, cid in enumerate(("ceo-evo-l1", "conv-w-done", "conv-w-arch", "conv-w-blk")):
            fp = os.path.join(self.brain_root, cid, ".system_generated", "logs", "transcript_full.jsonl")
            os.utime(fp, (now_t + 100 - idx, now_t + 100 - idx))

        st["companies"]["evo-l1"] = {
            "company_id": "evo-l1",
            "name": "EvoL1",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-evo-l1",
            "workers": workers,
        }
        core.save_state(self.state_dir, st)

        evo = core.analyze_console_evolve(
            self.brain_root, self.app_data, self.state_dir, max_conversations=30, mark_reviewed=False
        )
        self.assertEqual(evo["unscanned_backlog_count"], 5)
        blk_items = evo["signals"]["blocking_or_unawakened"]
        by_wid = {x.get("worker_id"): x for x in blk_items}
        self.assertIn("w-done", by_wid)
        self.assertEqual(by_wid["w-done"]["worker_status"], "resolved_done")
        self.assertIn("需要扫码登录后台", by_wid["w-done"]["detail"])
        self.assertNotIn("<USER_REQUEST>", by_wid["w-done"]["detail"])
        self.assertNotIn("【项目控制台战报】", by_wid["w-done"]["detail"])
        self.assertIn("w-arch", by_wid)
        self.assertEqual(by_wid["w-arch"]["worker_status"], "archived")
        self.assertIn("等待人工审批权限", by_wid["w-arch"]["detail"])
        self.assertIn("w-blk", by_wid)
        self.assertEqual(by_wid["w-blk"]["worker_status"], "still_blocked")

        # 文本模式摘要显式提示尚余未审数量
        buf = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_evolve(Namespace(state_dir="", max_conversations=30, all=False, mark_reviewed=False, json=False))
        self.assertEqual(rc, 0)
        self.assertIn("尚余未审 5 个", "".join(buf))

    def test_l1_redteam_r1_fixes_p1_all_21_and_p2_hardening(self) -> None:
        """红队 r1 返工回归：100% 根治 P1-1~P1-4（21 项绕过全拦）及 P2-1/P2-2/P2-4，且保持合法只读零误报。"""
        self._init_git_repo()
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(state_dir="", company_id="rt-r1", name="RTR1", workspace=self.repo_dir, ceo_id="ceo-rt", project_id="", pin=False, json=True))
        comp_dir = core.get_company_dir(self.state_dir, "rt-r1")

        # 1) P1-4 + P2-4 + P2-1: NUL/控制字符、尾空格/尾点、隐藏目录、tasks/tickets 可执行脚本全拦
        bad_paths = [
            os.path.join(comp_dir, "reports", "a.ps1\x00.md"),
            os.path.join(self.brain_root, "conv-rt", "a.ps1\x00.md"),
            os.path.join(comp_dir, "reports", "a.md\n.txt"),
            os.path.join(comp_dir, "reports", "a.md "),
            os.path.join(comp_dir, "reports", "a.md."),
            os.path.join(self.brain_root, "conv-rt", "a.md "),
            os.path.join(self.brain_root, "conv-rt", "a.md."),
            os.path.join(comp_dir, "reports", ".hidden", "a.md"),
            os.path.join(self.brain_root, "conv-rt", ".hidden", "a.md"),
            os.path.join(comp_dir, "tasks", "evil.ps1"),
            os.path.join(comp_dir, "tickets", "evil.py"),
        ]
        for bp in bad_paths:
            self.assertFalse(
                core.is_readonly_safe_report_path(
                    bp,
                    state_dir=self.state_dir,
                    company_id="rt-r1",
                    brain_root=self.brain_root,
                    conv_id="conv-rt",
                    workspace_dir=self.repo_dir,
                    work_dir=self.repo_dir,
                ),
                f"红队 r1 越权路径必须被拦截: {bp!r}",
            )

        # 合法报告路径（含 tasks/tickets/reports 安全文本）仍 100% 放行
        good_paths = [
            os.path.join(comp_dir, "tasks", "ok.txt"),
            os.path.join(comp_dir, "tickets", "ok.md"),
            os.path.join(comp_dir, "reports", "sub", "ok.json"),
            os.path.join(self.brain_root, "conv-rt", "sub", "pc_redteam_report.md"),
        ]
        for gp in good_paths:
            self.assertTrue(
                core.is_readonly_safe_report_path(
                    gp,
                    state_dir=self.state_dir,
                    company_id="rt-r1",
                    brain_root=self.brain_root,
                    conv_id="conv-rt",
                    workspace_dir=self.repo_dir,
                    work_dir=self.repo_dir,
                ),
                f"合法报告路径不应被误拦: {gp!r}",
            )

        # 2) P1-1 + P1-2 + P1-3（21 项基线回归）+ P2-2 危险 Git 选项与未覆盖写子命令
        must_block_cmds = [
            # P1-1: git stash 选项吞并 & stash show --output=
            "git stash -m list",
            "git stash -m show",
            "git stash -u list",
            "git stash -k show",
            "git stash show --output=evil.patch",
            "git stash show --output evil.patch",
            # P1-2: PowerShell 尾反斜杠引号 & POSIX 双引号内反引号
            'echo "C:\\"; git add .',
            'echo "a\\"; git reset --hard',
            'echo "line1\nline2\\"; git reset --hard',
            'echo "`git reset --hard`"',
            'echo "`git add .`"',
            # P1-3: Shell 包装器参数截断与前缀命令绕过（11 项全列）
            "powershell -NoProfile -Command git reset --hard",
            "pwsh -Command git add .",
            "cmd /c git reset --hard",
            "cmd.exe /c git add .",
            'cmd /k "git reset --hard"',
            'bash -lc "git reset --hard"',
            'sh -ec "git reset --hard"',
            "env -i git add .",
            "call git add .",
            'iex "git reset --hard"',
            'Invoke-Expression "git add ."',
            # P2-2: 危险 Git 全局选项、落盘输出与未覆盖写子命令
            "git --exec-path=/evil status",
            "git --config-env=core.pager=EVIL log",
            "git --config-env core.pager=EVIL log",
            "git diff --output=evil.txt",
            "git log --output=evil.txt",
            "git format-patch -1",
            "git archive -o out.zip HEAD",
            "git bundle create out.bundle --all",
            "git fetch origin",
            "git pull origin main",
            "git notes add -m hi",
            "git submodule update --init",
            "git maintenance run",
            "git pack-refs --all",
            "git branch new-branch",
            "git branch -f main HEAD",
            "git tag v1.0",
            "git tag v1.0 HEAD",
        ]
        bad_events = [
            {
                "step_index": 200 + i,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": cmd}}],
            }
            for i, cmd in enumerate(must_block_cmds)
        ]
        bad_warns = core.detect_readonly_shell_write_warnings(bad_events, after_step=-1)
        hit_steps = {w["step_index"] for w in bad_warns if "git_write_command" in w["reasons"]}
        for i, cmd in enumerate(must_block_cmds):
            self.assertIn(200 + i, hit_steps, f"红队 r1 绕过未被拦截: {cmd!r}")

        # 3) 全部合法只读命令保持 0 误报
        must_allow_cmds = [
            "git -C $wt config user.name",
            "git config --local user.email",
            "git config --get user.name",
            "git config --list",
            "git stash list",
            "git stash show -p",
            "git stash show --stat stash@{0}",
            'rg "git add" README.md',
            'echo "git checkout main"',
            'Select-String "git reset --hard"',
            "git -C $wt status --short --branch; git -C $wt config user.name; git -C $wt config user.email",
            'git -C "C:\\dir with space\\" status',
            "git branch",
            "git branch -a",
            "git branch -r",
            "git branch -v",
            "git branch -vv",
            "git branch -l",
            "git branch --list",
            "git branch --show-current",
            "git branch --contains HEAD",
            "git tag",
            "git tag -l",
            "git tag --list",
            "git tag -n 5",
            "git tag -v v1.0",
            "git diff --stat",
            "git log -n 5 --oneline",
            "git submodule status",
            "git notes list",
            "git bundle verify test.bundle",
        ]
        allow_events = [
            {
                "step_index": 1 + i,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": cmd}}],
            }
            for i, cmd in enumerate(must_allow_cmds)
        ]
        allow_warns = core.detect_readonly_shell_write_warnings(allow_events, after_step=-1)
        self.assertEqual(allow_warns, [], f"合法只读命令被误报: {allow_warns}")

    def test_role_tiered_default_models_and_anti_inversion(self) -> None:
        dynamic_cfgs = [
            {"label": "Gemini Hydrogen (High)", "modelId": "gemini-4-hydrogen-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M525"}},
            {"label": "Gemini Helium (High)", "modelId": "gemini-helium-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M556"}},
            {"label": "Gemini Helium (Medium)", "modelId": "gemini-helium-medium", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M557"}},
            {"label": "Gemini Neon (High)", "modelId": "gemini-4-neon-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M532"}},
            {"label": "Gemini Neon (XHigh)", "modelId": "gemini-4-neon-xhigh", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M535"}},
            {"label": "Gemini Carbon (High)", "modelId": "gemini-4-carbon-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M427"}},
            {"label": "Custom Dynamic (Fast)", "modelId": "custom-dyn-fast", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M999"}},
        ]

        # 1) 档位序严格递增：Hydrogen < Helium < Neon < Carbon
        self.assertLess(core.get_model_tier_rank("hydrogen-high"), core.get_model_tier_rank("helium-high"))
        self.assertLess(core.get_model_tier_rank("helium-high"), core.get_model_tier_rank("neon-high"))
        self.assertLess(core.get_model_tier_rank("neon-high"), core.get_model_tier_rank("carbon-high"))
        self.assertEqual(core.get_model_tier_rank("custom-dyn-fast"), 0)

        # 2) 无 profile 时：普通角色默认 Helium High，reviewer/architect（大小写不敏感）保底升档 Neon High
        for normal_role in ("dev", "tester", "researcher", "worker", None):
            s_norm = core.resolve_worker_model_spec(None, profile=None, model_configs=dynamic_cfgs, role=normal_role)
            self.assertEqual(s_norm["enum"], "MODEL_PLACEHOLDER_M556", f"role={normal_role}")
        for gate_role in ("reviewer", "architect", "Reviewer", "ARCHITECT"):
            s_gate = core.resolve_worker_model_spec(None, profile=None, model_configs=dynamic_cfgs, role=gate_role)
            self.assertEqual(s_gate["enum"], "MODEL_PLACEHOLDER_M532", f"role={gate_role}")

        # 3) 防倒挂保护 + 默认 Carbon 成本封顶保护：
        # 3a) 默认 allow_carbon=False 时，即使遗留 default_worker_model 为 Carbon，普通角色与把关角色也一律硬封顶在 Neon High
        prof_carbon_default = {"default_worker_model": "Gemini Carbon (High)"}
        s_dev_cap = core.resolve_worker_model_spec(None, profile=prof_carbon_default, model_configs=dynamic_cfgs, role="dev")
        self.assertEqual(s_dev_cap["enum"], "MODEL_PLACEHOLDER_M532")
        self.assertTrue(s_dev_cap.get("carbon_capped"))
        s_rev_cap = core.resolve_worker_model_spec(None, profile=prof_carbon_default, model_configs=dynamic_cfgs, role="reviewer")
        self.assertEqual(s_rev_cap["enum"], "MODEL_PLACEHOLDER_M532")
        self.assertTrue(s_rev_cap.get("carbon_capped"))
        # 3b) 仅显式 allow_carbon=True 时，防倒挂保护允许保持 Carbon 不反降为 Neon
        prof_carbon_allowed = {"allow_carbon": True, "default_worker_model": "Gemini Carbon (High)"}
        self.assertEqual(
            core.resolve_worker_model_spec(None, profile=prof_carbon_allowed, model_configs=dynamic_cfgs, role="dev")["enum"],
            "MODEL_PLACEHOLDER_M427",
        )
        self.assertEqual(
            core.resolve_worker_model_spec(None, profile=prof_carbon_allowed, model_configs=dynamic_cfgs, role="reviewer")["enum"],
            "MODEL_PLACEHOLDER_M427",
        )
        # 默认 allow_xhigh=False 时 neon-xhigh 收敛为 Neon High；显式 allow_xhigh=True 放行 M535
        self.assertEqual(
            core.resolve_worker_model_spec(None, profile={"default_worker_model": "neon-xhigh"}, model_configs=dynamic_cfgs, role="architect")["enum"],
            "MODEL_PLACEHOLDER_M532",
        )
        self.assertEqual(
            core.resolve_worker_model_spec(None, profile={"allow_xhigh": True, "default_worker_model": "neon-xhigh"}, model_configs=dynamic_cfgs, role="architect")["enum"],
            "MODEL_PLACEHOLDER_M535",
        )
        prof_low = {"default_worker_model": "helium-medium"}
        self.assertEqual(
            core.resolve_worker_model_spec(None, profile=prof_low, model_configs=dynamic_cfgs, role="dev")["enum"],
            "MODEL_PLACEHOLDER_M557",
        )
        self.assertEqual(
            core.resolve_worker_model_spec(None, profile=prof_low, model_configs=dynamic_cfgs, role="reviewer")["enum"],
            "MODEL_PLACEHOLDER_M532",
        )
        prof_custom = {"default_worker_model": "custom-dyn-fast"}
        self.assertEqual(
            core.resolve_worker_model_spec(None, profile=prof_custom, model_configs=dynamic_cfgs, role="dev")["enum"],
            "MODEL_PLACEHOLDER_M999",
        )
        self.assertEqual(
            core.resolve_worker_model_spec(None, profile=prof_custom, model_configs=dynamic_cfgs, role="architect")["enum"],
            "MODEL_PLACEHOLDER_M532",
        )

        # 4) role_worker_models 优先级（大小写归一化）高于 default_worker_model 和内置保底，但低于显式 --model，且受 allow_carbon 封顶约束
        prof_role_map = {
            "default_worker_model": "helium-high",
            "role_worker_models": {
                "Reviewer": "carbon-high",
                "architect": "Gemini Neon (XHigh)",
                "researcher": "helium-medium",
            },
        }
        s_rm_cap = core.resolve_worker_model_spec(None, profile=prof_role_map, model_configs=dynamic_cfgs, role="reviewer")
        self.assertEqual(s_rm_cap["enum"], "MODEL_PLACEHOLDER_M532")
        self.assertTrue(s_rm_cap.get("carbon_capped"))
        self.assertEqual(
            core.resolve_worker_model_spec(
                None,
                profile={**prof_role_map, "allow_carbon": True},
                model_configs=dynamic_cfgs,
                role="reviewer",
            )["enum"],
            "MODEL_PLACEHOLDER_M427",
        )
        self.assertEqual(
            core.resolve_worker_model_spec(None, profile=prof_role_map, model_configs=dynamic_cfgs, role="architect")["enum"],
            "MODEL_PLACEHOLDER_M532",
        )
        self.assertEqual(
            core.resolve_worker_model_spec(
                None,
                profile={**prof_role_map, "allow_xhigh": True},
                model_configs=dynamic_cfgs,
                role="architect",
            )["enum"],
            "MODEL_PLACEHOLDER_M535",
        )
        self.assertEqual(
            core.resolve_worker_model_spec(None, profile=prof_role_map, model_configs=dynamic_cfgs, role="researcher")["enum"],
            "MODEL_PLACEHOLDER_M557",
        )
        # 显式参数最高优先级
        self.assertEqual(
            core.resolve_worker_model_spec("helium-high", profile=prof_role_map, model_configs=dynamic_cfgs, role="reviewer")["enum"],
            "MODEL_PLACEHOLDER_M556",
        )
        self.assertEqual(
            core.resolve_worker_model_spec("inherit", profile=prof_role_map, model_configs=dynamic_cfgs, role="reviewer")["mode"],
            "inherit",
        )

        # 5) 陌生账号动态列表不含 Neon 时，reviewer 保底升档安全降级为 inherit，绝不返回死枚举
        other_cfgs = [
            {"label": "Other Model", "modelId": "other-fast", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M901"}},
        ]
        s_deg = core.resolve_worker_model_spec(None, profile=None, model_configs=other_cfgs, role="reviewer")
        self.assertEqual(s_deg["mode"], "inherit")
        self.assertEqual(s_deg["enum"], "")
        self.assertIn("role_worker_models", s_deg["fallback_reason"])

        # 6) 端到端 cmd_hire 验证普通角色 / reviewer / architect / 默认禁用 Carbon 强制封顶 Neon
        with mock.patch.object(core, "extract_source_execution_config", return_value={}):
            ctl.cmd_init(Namespace(
                state_dir="", company_id="rtm", name="RoleTierCo",
                workspace=self.repo_dir, ceo_id="ceo-rtm", project_id="", pin=False, json=True,
            ))
        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": dynamic_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", side_effect=[
                 {"ok": True, "new_conversation_id": "w-dev-1", "via": "StartCascade"},
                 {"ok": True, "new_conversation_id": "w-rev-1", "via": "StartCascade"},
                 {"ok": True, "new_conversation_id": "w-arch-1", "via": "StartCascade"},
                 {"ok": True, "new_conversation_id": "w-carb-1", "via": "StartCascade"},
             ]) as m_create:
            self.assertEqual(ctl.cmd_hire(Namespace(
                state_dir="", company_id="rtm", worker_id="dev1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="常规开发",
                prompt="写代码", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            )), 0)
            self.assertEqual(ctl.cmd_hire(Namespace(
                state_dir="", company_id="rtm", worker_id="rev1", role="reviewer", display_role="审查",
                mode="readonly", workspace="", branch="", task_title="代码审查",
                prompt="做审查", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            )), 0)
            self.assertEqual(ctl.cmd_hire(Namespace(
                state_dir="", company_id="rtm", worker_id="arch1", role="architect", display_role="架构师",
                mode="readonly", workspace="", branch="", task_title="架构评审",
                prompt="审架构", prompt_file=None, model=None, model_from_ceo=False, replace=False, json=True,
            )), 0)
            buf_cap: list = []
            with mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = buf_cap.append
                self.assertEqual(ctl.cmd_hire(Namespace(
                    state_dir="", company_id="rtm", worker_id="hard1", role="dev", display_role="核心攻坚",
                    mode="readonly", workspace="", branch="", task_title="攻坚",
                    prompt="解难题", prompt_file=None, model="carbon-high", model_from_ceo=False, replace=False, json=True,
                )), 0)
        ws = core.load_state(self.state_dir)["companies"]["rtm"]["workers"]
        self.assertEqual(ws["dev1"]["worker_model_enum"], "MODEL_PLACEHOLDER_M556")
        self.assertEqual(ws["rev1"]["worker_model_enum"], "MODEL_PLACEHOLDER_M532")
        self.assertEqual(ws["arch1"]["worker_model_enum"], "MODEL_PLACEHOLDER_M532")
        # 默认禁用 Carbon -> 自动降档封顶为 Gemini Neon (High)
        self.assertEqual(ws["hard1"]["worker_model_enum"], "MODEL_PLACEHOLDER_M532")
        self.assertEqual(m_create.call_args_list[1].kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")
        self.assertEqual(m_create.call_args_list[3].kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")
        hard1_json = json.loads("".join(buf_cap))
        self.assertTrue(hard1_json.get("carbon_capped"))
        self.assertIn("Neon", hard1_json.get("carbon_cap_reason", ""))

    def test_calibrate_preserves_role_worker_models_and_carbon_guard(self) -> None:
        prof_path = core.get_profile_path(self.app_data)
        os.makedirs(os.path.dirname(prof_path), exist_ok=True)
        # 1) 默认 allow_carbon 未设置（False）且原 default_worker_model 遗留为 Carbon -> 落盘 allow_carbon=False 并安全收敛为 Helium High
        with open(prof_path, "w", encoding="utf-8") as fh:
            json.dump({
                "default_worker_model": "Gemini Carbon (High)",
                "role_worker_models": {
                    "Reviewer": "Gemini Neon (High)",
                    "architect": "neon-high",
                    "empty_role": "   ",
                },
                "auto_model_switch": False,
                "stateful_tools": ["custom-db-tunnel"],
            }, fh)

        res = core.calibrate_from_local_history(self.brain_root, self.app_data, max_conversations=10)
        self.assertTrue(res["ok"])
        prof = res["profile"]
        self.assertIs(prof.get("allow_carbon"), False)
        self.assertEqual(prof.get("default_worker_model"), "Gemini Helium (High)")
        self.assertEqual(prof.get("role_worker_models"), {
            "reviewer": "Gemini Neon (High)",
            "architect": "neon-high",
        })
        self.assertIs(prof.get("auto_model_switch"), False)
        self.assertEqual(prof.get("stateful_tools"), ["custom-db-tunnel"])

        # 2) 显式 allow_carbon=True 时保留 allow_carbon=True 与原 default_worker_model
        with open(prof_path, "w", encoding="utf-8") as fh:
            json.dump({
                "allow_carbon": True,
                "default_worker_model": "Gemini Carbon (High)",
            }, fh)
        res2 = core.calibrate_from_local_history(self.brain_root, self.app_data, max_conversations=10)
        self.assertTrue(res2["ok"])
        self.assertIs(res2["profile"].get("allow_carbon"), True)
        self.assertEqual(res2["profile"].get("default_worker_model"), "Gemini Carbon (High)")

    def test_carbon_hard_cap_full_pipeline_and_escape_hatch(self) -> None:
        dynamic_cfgs = [
            {"label": "Gemini Carbon (High)", "modelId": "gemini-4-carbon-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M427"}},
            {"label": "Gemini Carbon (Medium)", "modelId": "gemini-4-carbon-medium", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M437"}},
            {"label": "Gemini Carbon (Low)", "modelId": "gemini-4-carbon-low", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M438"}},
            {"label": "Orchestrator (Carbon)", "modelId": "gemini-pro-orchestrator", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M667"}},
            {"label": "Gemini Neon (High)", "modelId": "gemini-4-neon-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M532"}},
            {"label": "Gemini Helium (High)", "modelId": "gemini-helium-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M556"}},
        ]
        all_carbon_variants = (
            "carbon-high",
            "carbon",
            "carbon-medium",
            "carbon-low",
            "gemini-carbon-high",
            "gemini-4-carbon-high",
            "Gemini Carbon (High)",
            "Gemini Carbon (Medium)",
            "Gemini Carbon (Low)",
            "MODEL_PLACEHOLDER_M427",
            "MODEL_PLACEHOLDER_M437",
            "MODEL_PLACEHOLDER_M438",
            "orchestrator-carbon",
            "gemini-pro-orchestrator",
            "Orchestrator (Carbon)",
            "MODEL_PLACEHOLDER_M667",
        )

        # 1) 默认 allow_carbon=False：所有 Carbon 变体（含高/中/低与 Orchestrator Carbon）在动态与静态路径一律强制降档封顶为 Neon High
        for variant in all_carbon_variants:
            s_dyn = core.resolve_worker_model_spec(variant, profile=None, model_configs=dynamic_cfgs)
            self.assertEqual(s_dyn["enum"], "MODEL_PLACEHOLDER_M532", f"default cap dynamic variant={variant}")
            self.assertTrue(s_dyn.get("carbon_capped"), f"expected carbon_capped dynamic variant={variant}")
            self.assertIn("Neon", s_dyn.get("carbon_cap_reason", ""))
            s_sta = core.resolve_worker_model_spec(variant, profile=None, model_configs=[])
            self.assertEqual(s_sta["enum"], "MODEL_PLACEHOLDER_M532", f"default cap static variant={variant}")
            self.assertTrue(s_sta.get("carbon_capped"), f"expected carbon_capped static variant={variant}")

        # 2) classify_model_family 正确识别 Carbon 各写法（含 Orchestrator (Carbon)）
        for raw in ("Gemini Carbon (High)", "gemini-carbon-high", "gemini-4-carbon-high", "MODEL_PLACEHOLDER_M427", "gemini-pro-orchestrator"):
            fam, lbl = core.classify_model_family(raw)
            self.assertEqual(fam, "carbon", f"raw={raw}")
            self.assertEqual(lbl, "Gemini Carbon", f"raw={raw}")

        # 3) 默认 allow_carbon=False 时，端到端全入口均强制降档封顶为 Gemini Neon (High)：
        #    - hire --model carbon-high
        #    - hire --model "Gemini Carbon (High)"
        #    - hire --model-from-ceo 遇 Carbon CEO（绝不把 Carbon 传染给员工！）
        #    - dispatch --model carbon-high & dispatch --model inherit 遇 Carbon CEO
        #    - rotate-worker --model carbon-high
        #    - handoff-ceo --model carbon-high & handoff-ceo 沿用 Carbon 旧控制台
        carbon_ceo_cfg = {
            "plan_execute": True,
            "plan_model": "MODEL_PLACEHOLDER_M427",
            "execution_model": "MODEL_PLACEHOLDER_M667",
            "user_agent_spec": {"builtinAgent": {"defaultAgent": {"planExecute": True}}},
            "user_config": {
                "plannerConfig": {
                    "planModel": "MODEL_PLACEHOLDER_M427",
                    "planExecuteConfig": {"executionModel": "MODEL_PLACEHOLDER_M667"},
                }
            },
            "workspace_uris": [],
            "project_id": "proj-c",
            "environment_id": "",
        }
        with mock.patch.object(core, "extract_source_execution_config", return_value=carbon_ceo_cfg):
            ctl.cmd_init(Namespace(
                state_dir="", company_id="capco", name="CapCo",
                workspace=self.repo_dir, ceo_id="ceo-cap-1", project_id="", pin=False, json=True,
            ))

        # 3a) hire --model "Gemini Carbon (High)" -> 封顶 Neon High
        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": dynamic_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-cap-1", "via": "StartCascade"}) as m_h1:
            self.assertEqual(ctl.cmd_hire(Namespace(
                state_dir="", company_id="capco", worker_id="w1", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="显式Carbon拦截",
                prompt="开始", prompt_file=None, model="Gemini Carbon (High)", model_from_ceo=False, replace=False, json=True,
            )), 0)
        self.assertEqual(m_h1.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")
        self.assertFalse(m_h1.call_args.kwargs["plan_execute"])

        # 3b) hire --model-from-ceo 遇 Carbon CEO -> 拦截并降档封顶 Neon High（剥离 planExecute）
        buf_hceo: list = []
        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": dynamic_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=carbon_ceo_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-cap-ceo", "via": "StartCascade"}) as m_hceo, \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_hceo.append
            self.assertEqual(ctl.cmd_hire(Namespace(
                state_dir="", company_id="capco", worker_id="w_from_ceo", role="dev", display_role="继承测试",
                mode="readonly", workspace="", branch="", task_title="防Carbon传染",
                prompt="开始", prompt_file=None, model=None, model_from_ceo=True, replace=False, json=True,
            )), 0)
        self.assertFalse(m_hceo.call_args.kwargs["plan_execute"])
        self.assertEqual(m_hceo.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")
        self.assertNotIn("planExecuteConfig", m_hceo.call_args.kwargs["cascade_config"]["plannerConfig"])
        hceo_json = json.loads("".join(buf_hceo))
        self.assertTrue(hceo_json.get("carbon_capped"))
        self.assertEqual(hceo_json["worker_model_enum"], "MODEL_PLACEHOLDER_M532")

        # 3c) dispatch --model carbon-high 与 dispatch --model inherit (遇 Carbon CEO) -> 均封顶 Neon High
        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": dynamic_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as m_disp1:
            self.assertEqual(ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="capco", worker_id="w1", task_title="续派Carbon拦截",
                prompt="继续", prompt_file=None, model="carbon-high", rework=False, force=False, json=True,
            )), 0)
        self.assertEqual(m_disp1.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")

        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": dynamic_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", side_effect=lambda cid, evs=None: carbon_ceo_cfg if cid == "ceo-cap-1" else {}), \
             mock.patch.object(core, "send_message_to_conversation", return_value={"ok": True}) as m_disp2:
            self.assertEqual(ctl.cmd_dispatch(Namespace(
                state_dir="", company_id="capco", worker_id="w1", task_title="续派Inherit防传染",
                prompt="继续", prompt_file=None, model="inherit", rework=False, force=False, json=True,
            )), 0)
        self.assertEqual(m_disp2.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")
        self.assertNotIn("planExecuteConfig", m_disp2.call_args.kwargs["cascade_config"]["plannerConfig"])

        # 3d) rotate-worker --model carbon-high -> 封顶 Neon High
        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": dynamic_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-cap-rot", "via": "StartCascade"}) as m_rot, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}):
            self.assertEqual(ctl.cmd_rotate_worker(Namespace(
                state_dir="", company_id="capco", worker_id="w1", task_title="轮岗Carbon拦截",
                handoff="接力", handoff_file=None, model="carbon-high", archive_old=True, json=True,
            )), 0)
        self.assertEqual(m_rot.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")

        # 3e) handoff-ceo --model carbon-high -> 封顶 Neon High
        buf_ho: list = []
        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": dynamic_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-cap-2", "via": "StartCascade"}) as m_ho, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf_ho.append
            self.assertEqual(ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="capco", summary="交班Carbon拦截", summary_file=None,
                title="", model="carbon-high", dry_run=False, json=True,
            )), 0)
        self.assertEqual(m_ho.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")
        ho_json = json.loads("".join(buf_ho))
        self.assertTrue(ho_json.get("carbon_capped"))
        self.assertEqual(ho_json["new_model_enum"], "MODEL_PLACEHOLDER_M532")

        # 3f) handoff-ceo 不传 --model 但旧控制台误挂 Carbon -> 交班自动降回 Neon High 止血
        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": dynamic_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value=carbon_ceo_cfg), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-cap-3", "via": "StartCascade"}) as m_ho_old, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}):
            self.assertEqual(ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="capco", summary="旧Carbon交班止血", summary_file=None,
                title="", model=None, dry_run=False, json=True,
            )), 0)
        self.assertFalse(m_ho_old.call_args.kwargs["plan_execute"])
        self.assertEqual(m_ho_old.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")

        # 4) model-advice 遇 Carbon 控制台且 allow_carbon=False -> 无论轮次多少均立刻预警建议降回 Neon (High) 止血
        def _make_carbon_events(model_raw: str, turns: int, complex_flag: bool = False):
            evs = []
            for i in range(turns):
                text = f"不对，搞错了，请重新设计架构并发隔离方案 {i}" if complex_flag else f"查看第 {i} 项进度"
                evs.append({"step_index": i * 2, "type": "USER_INPUT", "content": text})
                evs.append({
                    "step_index": i * 2 + 1,
                    "type": "PLANNER_RESPONSE",
                    "model": model_raw,
                    "input_tokens": 220000,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python console_ctl.py check --all"}}],
                })
            return evs

        comp_heavy = {
            "company_id": "carb-heavy",
            "name": "CarbonHeavy",
            "ceo_conversation_id": "ceo-ch",
            "workers": {
                "w1": {"status": "working", "mode": "write-shared", "rework_round": 2, "real_stateful_tools": ["ssh"]},
                "w2": {"status": "working", "mode": "worktree"},
                "w3": {"status": "working", "mode": "worktree"},
            },
        }
        # 4a) 仅 2 轮（未满 6 轮）+ 默认 allow_carbon=False -> 立刻建议降回 neon-high 止血
        adv_cap_short = core.recommend_console_model(
            comp_heavy,
            events=_make_carbon_events("Gemini Carbon (High)", 2, complex_flag=True),
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
        )
        self.assertEqual(adv_cap_short["current_model_family"], "carbon")
        self.assertEqual(adv_cap_short["verdict"], core.MODEL_ADVICE_DOWNGRADE_NEON)
        self.assertEqual(adv_cap_short["recommended_model"], "neon-high")
        self.assertEqual(adv_cap_short["recommended_model_label"], "Gemini Neon (High)")
        self.assertTrue(adv_cap_short["auto_eligible"])
        self.assertEqual(adv_cap_short["auto_action"], "downgrade")

        # 4b) 满 6 轮 + 默认 allow_carbon=False -> 同样建议降回 neon-high 止血
        adv_cap_heavy = core.recommend_console_model(
            comp_heavy,
            events=_make_carbon_events("gemini-carbon-high", 6, complex_flag=True),
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
        )
        self.assertEqual(adv_cap_heavy["verdict"], core.MODEL_ADVICE_DOWNGRADE_NEON)
        self.assertEqual(adv_cap_heavy["recommended_model"], "neon-high")
        self.assertFalse(adv_cap_heavy["metrics"]["allow_carbon"])

        # 4c) Neon 控制台在极限高负载/高纠偏/高返工下，最高建议也绝不超过 Neon（维持 KEEP_CURRENT，绝不推 Carbon）
        adv_neon_ceiling = core.recommend_console_model(
            comp_heavy,
            events=_make_carbon_events("MODEL_PLACEHOLDER_M532", 6, complex_flag=True),
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
        )
        self.assertEqual(adv_neon_ceiling["verdict"], core.MODEL_ADVICE_KEEP)
        self.assertEqual(adv_neon_ceiling["recommended_model"], "")

        # 5) 逃生舱验证：显式在 profile 配置 "allow_carbon": true 后，解除拦截并放行 Carbon（且不误报升级 Neon）
        prof_path = core.get_profile_path(self.app_data)
        os.makedirs(os.path.dirname(prof_path), exist_ok=True)
        with open(prof_path, "w", encoding="utf-8") as fh:
            json.dump({"allow_carbon": True}, fh)

        for alias in ("carbon-high", "carbon", "gemini-carbon-high", "Gemini Carbon (High)", "MODEL_PLACEHOLDER_M427"):
            s_esc = core.resolve_worker_model_spec(alias, profile={"allow_carbon": True}, model_configs=dynamic_cfgs)
            self.assertEqual(s_esc["enum"], "MODEL_PLACEHOLDER_M427", f"escape alias={alias}")
            self.assertFalse(s_esc.get("carbon_capped", False))

        with mock.patch.object(core, "call_language_server_service", return_value={"clientModelConfigs": dynamic_cfgs}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-esc-1", "via": "StartCascade"}) as m_ho_esc, \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}):
            self.assertEqual(ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="capco", summary="逃生舱放行Carbon", summary_file=None,
                title="", model="carbon-high", dry_run=False, json=True,
            )), 0)
        self.assertEqual(m_ho_esc.call_args.kwargs["cascade_config"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M427")

        adv_esc_short = core.recommend_console_model(
            comp_heavy,
            events=_make_carbon_events("Gemini Carbon (High)", 3, complex_flag=True),
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
        )
        self.assertEqual(adv_esc_short["verdict"], core.MODEL_ADVICE_INSUFFICIENT)
        self.assertFalse(adv_esc_short["auto_eligible"])

        adv_esc_heavy = core.recommend_console_model(
            comp_heavy,
            events=_make_carbon_events("gemini-carbon-high", 6, complex_flag=True),
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
        )
        self.assertEqual(adv_esc_heavy["verdict"], core.MODEL_ADVICE_KEEP)
        self.assertEqual(adv_esc_heavy["recommended_model"], "")
        self.assertTrue(adv_esc_heavy["metrics"]["allow_carbon"])

    def test_model_advice_ignores_archived_workers_prevents_false_hard_upgrade(self) -> None:
        now_dt = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
        now_iso_str = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_jsonl(
            os.path.join(self.brain_root, "w-old-arch-ssh", ".system_generated", "logs", "transcript_full.jsonl"),
            [{"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ssh admin@prod-1 docker restart app"}}]}],
        )
        # 刚降档到 Helium 接班（仅 2 轮常规互动，0 名在途员工），但历史旧班留有 3 名已 archived 员工（含真实 ssh 写运维与返工记录）
        comp_fresh_helium = {
            "company_id": "arch-clean",
            "name": "ArchivedCleanCo",
            "ceo_conversation_id": "ceo-ac-2",
            "ceo_generation": 2,
            "workers": {
                "old-w1": {
                    "conversation_id": "w-old-arch-ssh",
                    "mode": "write-shared",
                    "status": "archived",
                    "rework_round": 2,
                    "last_accepted_rework_round": 2,
                    "last_accepted_rework_at": now_iso_str,
                    "dispatched_at": now_iso_str,
                    "updated_at": now_iso_str,
                },
                "old-w2": {
                    "conversation_id": "w-old-arch-2",
                    "mode": "worktree",
                    "status": "archived",
                    "dispatched_at": now_iso_str,
                    "updated_at": now_iso_str,
                },
                "old-w3": {
                    "conversation_id": "w-old-arch-3",
                    "mode": "worktree",
                    "status": "archived",
                    "dispatched_at": now_iso_str,
                    "updated_at": now_iso_str,
                },
            },
            "write_locks": {},
        }
        evs_2 = [
            {"step_index": 0, "type": "USER_INPUT", "content": "看看看板状态", "created_at": now_iso_str},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "MODEL_PLACEHOLDER_M556", "input_tokens": 30000, "tool_calls": []},
            {"step_index": 2, "type": "USER_INPUT", "content": "继续等待新需求", "created_at": now_iso_str},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "model": "MODEL_PLACEHOLDER_M556", "input_tokens": 32000, "tool_calls": []},
        ]
        adv = core.recommend_console_model(
            comp_fresh_helium,
            events=evs_2,
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
            now_ts=now_dt.timestamp() + 60,
        )
        self.assertEqual(adv["metrics"]["real_stateful_worker_count"], 0)
        self.assertEqual(adv["metrics"]["prod_write_worker_count"], 0)
        self.assertEqual(adv["metrics"]["peak_concurrency"], 0)
        self.assertEqual(adv["metrics"]["rework_max"], 0)
        self.assertFalse(adv["metrics"]["high_risk_prod_ops"])
        self.assertEqual(adv["verdict"], core.MODEL_ADVICE_INSUFFICIENT)
        self.assertFalse(adv["auto_eligible"])

    def test_p0_1_xhigh_capped_all_paths_and_escape_hatch(self) -> None:
        # 1) 静态与动态下均拦截 XHigh 并自动收敛为同家族 High
        self.assertFalse(core.resolve_allow_xhigh(None))
        self.assertFalse(core.resolve_allow_xhigh({"allow_xhigh": False}))
        self.assertTrue(core.resolve_allow_xhigh({"allow_xhigh": True}))
        self.assertTrue(core.is_xhigh_model("neon-xhigh"))
        self.assertTrue(core.is_xhigh_model("Gemini Helium (XHigh)"))
        self.assertTrue(core.is_xhigh_model("MODEL_PLACEHOLDER_M528"))
        self.assertFalse(core.is_xhigh_model("gemini-4-neon-high"))

        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}):
            for raw, exp_id, exp_enum in (
                ("neon-xhigh", "gemini-4-neon-high", "MODEL_PLACEHOLDER_M532"),
                ("helium-xhigh", "gemini-helium-high", "MODEL_PLACEHOLDER_M556"),
                ("hydrogen-xhigh", "gemini-4-hydrogen-high", "MODEL_PLACEHOLDER_M525"),
            ):
                spec = core.resolve_worker_model_spec(raw)
                self.assertEqual(spec["model_id"], exp_id)
                self.assertEqual(spec["enum"], exp_enum)
                self.assertTrue(spec.get("xhigh_capped"))
                self.assertTrue(spec.get("xhigh_cap_reason"))
            # 逃生舱放行
            self.assertEqual(
                core.resolve_worker_model_spec("neon-xhigh", profile={"allow_xhigh": True})["enum"],
                "MODEL_PLACEHOLDER_M535",
            )

        # 2) is_over_cap_execution_config 覆盖继承链检测
        hit, kind, model = core.is_over_cap_execution_config({"plan_model": "MODEL_PLACEHOLDER_M535"})
        self.assertTrue(hit)
        self.assertEqual(kind, "xhigh")
        self.assertEqual(model, "MODEL_PLACEHOLDER_M535")
        self.assertEqual(
            core.is_over_cap_execution_config({"plan_model": "MODEL_PLACEHOLDER_M535"}, allow_xhigh=True),
            (False, "", ""),
        )

        # 3) hire --model-from-ceo 继承 XHigh CEO 时自动收敛为同家族 High
        st = core.empty_state()
        st["active_company_id"] = "xh-co"
        st["companies"]["xh-co"] = {
            "company_id": "xh-co",
            "name": "XhCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-xh",
            "ceo_model": "gemini-4-neon-xhigh",
            "ceo_model_enum": "MODEL_PLACEHOLDER_M535",
            "workers": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        buf = []
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={"plan_model": "MODEL_PLACEHOLDER_M535"}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "w-xh-1", "via": "StartCascade"}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_hire(Namespace(
                state_dir="", company_id="xh-co", worker_id="dev-xh", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="t", prompt="go", prompt_file=None,
                model=None, model_from_ceo=True, replace=False, json=True,
            ))
        self.assertEqual(rc, 0)
        res = json.loads("".join(buf))
        self.assertTrue(res.get("xhigh_capped"))
        self.assertEqual(res["worker_model"], "gemini-4-neon-high")
        self.assertEqual(res["worker_model_enum"], "MODEL_PLACEHOLDER_M532")

        # 4) model-advice 文本输出包含 1 行策略摘要
        adv_buf = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = adv_buf.append
            rc_ma = ctl.cmd_model_advice(Namespace(
                state_dir="", company_id="xh-co", all_companies=False, dismiss=False, json=False,
            ))
        self.assertEqual(rc_ma, 0)
        adv_txt = "".join(adv_buf)
        self.assertIn("当前策略：", adv_txt)
        self.assertIn("XHigh=已禁用(收敛High)", adv_txt)
        self.assertIn("Carbon=已禁用(封顶Neon High)", adv_txt)

    def test_p0_2_idle_daemon_zero_state_writes_and_sidecar_heartbeat(self) -> None:
        st = core.empty_state()
        st["active_company_id"] = "hb-co"
        st["companies"]["hb-co"] = {
            "company_id": "hb-co",
            "name": "HbCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-hb",
            "daemon_last_model_eval_at": "2026-12-30T10:00:00Z",
            "daemon_last_model_eval_ceo_id": "ceo-hb",
            "daemon_last_working_count": 0,
            "workers": {
                "w-idle": {
                    "worker_id": "w-idle",
                    "conversation_id": "c-idle",
                    "status": "idle",
                    "accepted_at": "2026-12-30T09:50:00Z",
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        with mock.patch.object(core, "update_state", wraps=core.update_state) as mock_upd, \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            res = daemon.run_poll_cycle(
                state_dir=self.state_dir,
                company_id="hb-co",
                check_ceo_health=False,
                brain_root=self.brain_root,
                app_data_dir=self.app_data,
                now_ts=1798624800.0,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(mock_upd.call_count, 0)
        hb_path = core.get_daemon_heartbeat_path(self.state_dir, "hb-co")
        self.assertTrue(os.path.isfile(hb_path))
        hb_data = core.read_daemon_heartbeat(self.state_dir, "hb-co")
        self.assertTrue(hb_data.get("heartbeat_at"))
        self.assertEqual(core.get_daemon_last_heartbeat_at(self.state_dir, "hb-co"), hb_data["heartbeat_at"])

        # watch-status 优先读 sidecar 心跳
        ws_buf = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = ws_buf.append
            self.assertEqual(ctl.cmd_watch_status(Namespace(state_dir="", company_id="hb-co", json=True)), 0)
        self.assertEqual(json.loads("".join(ws_buf))["last_heartbeat_at"], hb_data["heartbeat_at"])

        # 无 sidecar 时回退兼容旧字段 daemon_last_heartbeat_at
        os.remove(hb_path)
        self.assertEqual(
            core.get_daemon_last_heartbeat_at(self.state_dir, "hb-co", {"daemon_last_heartbeat_at": "2026-12-29T00:00:00Z"}),
            "2026-12-29T00:00:00Z",
        )

    def test_p0_2_workers_cold_hot_archive_migration_and_compat_reads(self) -> None:
        st = core.empty_state()
        st["active_company_id"] = "ch-co"
        st["companies"]["ch-co"] = {
            "company_id": "ch-co",
            "name": "ColdHotCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-ch",
            "workers": {
                "w-hot": {"worker_id": "w-hot", "conversation_id": "c-hot", "status": "idle", "role": "dev"},
                "w-cold": {"worker_id": "w-cold", "conversation_id": "c-cold", "status": "archived", "role": "dev", "archived_at": "2026-12-29T10:00:00Z"},
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        # 磁盘 state.json 仅保留非归档活跃员工 + archived_worker_count
        with open(core.get_state_path(self.state_dir), "r", encoding="utf-8") as fh:
            raw_disk = json.load(fh)
        disk_comp = raw_disk["companies"]["ch-co"]
        self.assertIn("w-hot", disk_comp["workers"])
        self.assertNotIn("w-cold", disk_comp["workers"])
        self.assertEqual(disk_comp["archived_worker_count"], 1)

        # 冷档案独立落盘
        arch_path = core.get_workers_archive_path(self.state_dir, "ch-co")
        self.assertTrue(os.path.isfile(arch_path))
        self.assertIn("w-cold", core.load_workers_archive(self.state_dir, "ch-co"))

        # 默认 load_state 向后兼容合并冷热账本；include_archived=False 仅读热数据
        self.assertIn("w-cold", core.load_state(self.state_dir)["companies"]["ch-co"]["workers"])
        self.assertNotIn("w-cold", core.load_state(self.state_dir, include_archived=False)["companies"]["ch-co"]["workers"])

        # board --include-archived 与 check --worker-id 联合冷档案读取
        b_buf = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = b_buf.append
            self.assertEqual(ctl.cmd_board(Namespace(state_dir="", company_id="ch-co", include_idle=True, include_archived=True, json=True)), 0)
        wids = {w["worker_id"] for w in json.loads("".join(b_buf))["workers"]}
        self.assertEqual(wids, {"w-hot", "w-cold"})

        c_buf = []
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = c_buf.append
            self.assertEqual(ctl.cmd_check(Namespace(state_dir="", company_id="ch-co", worker_id="w-cold", all=False, include_idle=False, full_reply=False, max_chars=0, json=True)), 0)
        self.assertEqual(json.loads("".join(c_buf))["status"], "archived")

    def test_p0_3_handoff_archive_requested_reconcile_and_pid_retry(self) -> None:
        st = core.empty_state()
        st["active_company_id"] = "ho-req"
        st["companies"]["ho-req"] = {
            "company_id": "ho-req",
            "name": "HoReqCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-old-req",
            "ceo_generation": 1,
            "ceo_history": [],
            "workers": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        # 自交班落盘 archive_requested=True（模拟宿主在归档瞬间强杀，回写未完成）
        with mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "ceo-new-req", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"error": "killed mid-archive"}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": True, "summaries": {}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "auto_archive_company_workers", return_value={"archived": [], "errors": []}), \
             mock.patch("sys.stdout"):
            rc = ctl.cmd_handoff_ceo(Namespace(
                state_dir="", company_id="ho-req", summary="交班", summary_file=None,
                title="", allow_custom_title=False, model=None, apply_advice=False,
                archive_old=True, dry_run=False, json=True,
            ))
        self.assertEqual(rc, 0)
        hist0 = core.load_state(self.state_dir)["companies"]["ho-req"]["ceo_history"][0]
        self.assertTrue(hist0.get("archive_requested"))
        self.assertFalse(hist0.get("archived"))

        # board 对账发现宿主已归档 -> 静默补齐 archived=True + archive_backfilled=True
        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"id": "ceo-old-req", "annotations": {"archived": True}, "state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch("sys.stdout"):
            self.assertEqual(ctl.cmd_board(Namespace(state_dir="", company_id="ho-req", include_idle=False, include_archived=False, json=True)), 0)
        hist_after = core.load_state(self.state_dir)["companies"]["ho-req"]["ceo_history"][0]
        self.assertTrue(hist_after.get("archived"))
        self.assertTrue(hist_after.get("archive_backfilled"))

        # _write_pid_file 遇到 Windows 瞬时 PermissionError 时重试成功
        pid_path = core.get_daemon_pid_path(self.state_dir, "ho-req")
        real_replace = os.replace
        calls = {"n": 0}
        def _flaky_replace(src: str, dst: str) -> None:
            calls["n"] += 1
            if calls["n"] < 2:
                raise PermissionError("busy")
            real_replace(src, dst)
        with mock.patch.object(daemon.os, "replace", side_effect=_flaky_replace):
            daemon._write_pid_file(pid_path)
        self.assertGreaterEqual(calls["n"], 2)
        self.assertTrue(os.path.isfile(pid_path))

    def test_p0_3_hire_replace_safety_gates_and_lock_release(self) -> None:
        other_repo = os.path.join(self.tmp.name, "other_repo")
        os.makedirs(other_repo, exist_ok=True)
        wt_dir = os.path.join(self.tmp.name, "existing_wt")
        os.makedirs(wt_dir, exist_ok=True)
        norm_other = core.normalize_repo_path(other_repo)

        st = core.empty_state()
        st["active_company_id"] = "rp-gate"
        st["companies"]["rp-gate"] = {
            "company_id": "rp-gate",
            "name": "RpGate",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-rp",
            "workers": {
                "w-work": {"worker_id": "w-work", "status": "working", "conversation_id": "c-w"},
                "w-wt": {"worker_id": "w-wt", "status": "idle", "conversation_id": "c-wt", "worktree_path": wt_dir},
                "w-lock": {"worker_id": "w-lock", "status": "idle", "conversation_id": "c-lk", "mode": "write-shared", "repo_dir": other_repo},
            },
            "write_locks": {
                norm_other: {"repo_path": other_repo, "worker_id": "w-lock", "acquired_at": "2026-12-30T00:00:00Z"},
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        with mock.patch("sys.stdout"):
            # 1) working 态拦截
            self.assertEqual(ctl.cmd_hire(Namespace(
                state_dir="", company_id="rp-gate", worker_id="w-work", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="t", prompt="go", prompt_file=None,
                model=None, model_from_ceo=False, replace=True, json=True,
            )), 1)
            # 2) 磁盘存在 worktree 拦截
            self.assertEqual(ctl.cmd_hire(Namespace(
                state_dir="", company_id="rp-gate", worker_id="w-wt", role="dev", display_role="研发",
                mode="readonly", workspace="", branch="", task_title="t", prompt="go", prompt_file=None,
                model=None, model_from_ceo=False, replace=True, json=True,
            )), 1)

        # 3) 替换持锁 idle 员工并改为 readonly 时，提交后释放遗留跨仓写锁
        with mock.patch.object(core, "call_language_server_service", return_value={"error": "offline"}), \
             mock.patch.object(core, "extract_source_execution_config", return_value={}), \
             mock.patch.object(core, "create_conversation_and_send", return_value={"ok": True, "new_conversation_id": "c-lk-new", "via": "StartCascade"}), \
             mock.patch.object(core, "update_conversation_annotations", return_value={"ok": True}), \
             mock.patch.object(core, "fetch_all_trajectory_summaries", return_value={"ok": False}), \
             mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "mark_conversation_read", return_value={"ok": True}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}), \
             mock.patch("sys.stdout"):
            rc_ok = ctl.cmd_hire(Namespace(
                state_dir="", company_id="rp-gate", worker_id="w-lock", role="researcher", display_role="调研",
                mode="readonly", workspace="", branch="", task_title="t", prompt="go", prompt_file=None,
                model=None, model_from_ceo=False, replace=True, json=True,
            ))
        self.assertEqual(rc_ok, 0)
        self.assertNotIn(norm_other, core.load_state(self.state_dir)["companies"]["rp-gate"]["write_locks"])

    def test_p0_3_main_error_envelope_and_corrupted_state_stderr_warning(self) -> None:
        # 1) load_state(strict=False) 遇损坏 JSON 向 stderr 打印告警
        sp = core.get_state_path(self.state_dir)
        os.makedirs(os.path.dirname(sp), exist_ok=True)
        with open(sp, "w", encoding="utf-8") as fh:
            fh.write("{corrupted json")
        err_buf = []
        with mock.patch("sys.stderr") as fake_err:
            fake_err.write.side_effect = err_buf.append
            loaded = core.load_state(self.state_dir, strict=False)
        self.assertEqual(loaded["companies"], {})
        self.assertIn("读取账本失败", "".join(err_buf))

        # 2) main() 捕获 OSError / TimeoutError / JSONDecodeError 并输出统一 JSON 信封
        for exc_obj in (OSError("disk full"), TimeoutError("lock timeout"), json.JSONDecodeError("bad", "{", 0)):
            out_buf = []
            with mock.patch.object(sys, "argv", ["console_ctl.py", "board", "--json"]), \
                 mock.patch.object(ctl, "cmd_board", side_effect=exc_obj), \
                 mock.patch("sys.stdout") as fake_out:
                fake_out.write.side_effect = out_buf.append
                rc = ctl.main()
            self.assertEqual(rc, 1)
            parsed = json.loads("".join(out_buf))
            self.assertFalse(parsed["ok"])
            self.assertIn(type(exc_obj).__name__, parsed["error"])

    def test_p1_1_evolve_head_probe_friction_denoise_and_infra_health(self) -> None:
        # 1) 头部探针仅读头部，不触发全量 load_transcript
        unrelated = os.path.join(self.brain_root, "unrelated-big", ".system_generated", "logs", "transcript_full.jsonl")
        _write_jsonl(unrelated, [{"step_index": 0, "type": "USER_INPUT", "content": "普通聊天内容"}])

        # 2) 仅普通业务命令非 0 退出不应误报 tool_friction
        w_routine = os.path.join(self.brain_root, "w-routine", ".system_generated", "logs", "transcript_full.jsonl")
        _write_jsonl(w_routine, [
            {"step_index": 0, "type": "USER_INPUT", "content": "【项目控制台工单】跑单测"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "pytest tests/a.py"}},
                {"name": "run_command", "args": {"CommandLine": "pytest tests/b.py"}},
                {"name": "run_command", "args": {"CommandLine": "pytest tests/c.py"}},
            ]},
            {"step_index": 2, "type": "GENERIC", "content": "Command exited with code 1."},
            {"step_index": 3, "type": "GENERIC", "content": "Command exited with code 1."},
            {"step_index": 4, "type": "GENERIC", "content": "Command exited with code 1."},
        ])
        # 3) 插件自身命令非 0 退出命中 tool_friction 并附命令摘要
        w_plugin_err = os.path.join(self.brain_root, "w-plug-err", ".system_generated", "logs", "transcript_full.jsonl")
        _write_jsonl(w_plugin_err, [
            {"step_index": 0, "type": "USER_INPUT", "content": "【项目控制台工单】回报"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "python console_ctl.py report-done --worker-id x"}},
            ]},
            {"step_index": 2, "type": "GENERIC", "content": "Command exited with code 2."},
        ])

        # 制造 1 个孤儿 worktree 与 1 条未归档旧班记录
        orphan_wt = os.path.join(core.get_company_dir(self.state_dir, "ev-ih"), "worktrees", "orphan-wt")
        os.makedirs(orphan_wt, exist_ok=True)
        st = core.empty_state()
        st["active_company_id"] = "ev-ih"
        st["companies"]["ev-ih"] = {
            "company_id": "ev-ih",
            "name": "EvIh",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-ev",
            "ceo_history": [{"generation": 1, "conversation_id": "ceo-old-ev", "archived": False, "archive_requested": True}],
            "workers": {
                "w-arch-ih": {"worker_id": "w-arch-ih", "conversation_id": "c-arch-ih", "status": "archived"},
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        res = core.analyze_console_evolve(
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
            state_dir=self.state_dir,
            max_conversations=30,
        )
        self.assertEqual(res["signal_counts"]["tool_friction"], 1)
        fr_entry = res["signals"]["tool_friction"][0]
        self.assertEqual(fr_entry["conversation_id"], "w-plug-err")
        self.assertIn("console_ctl.py", fr_entry["detail"])

        ih = res["infra_health"]
        self.assertGreater(ih["state_size_kb"], 0.0)
        self.assertEqual(ih["total_workers"], 1)
        self.assertEqual(ih["archived_workers"], 1)
        self.assertEqual(ih["archived_ratio"], 1.0)
        self.assertEqual(ih["orphan_worktree_count"], 1)
        self.assertEqual(ih["unarchived_ceo_history"], 1)
        self.assertEqual(ih["archive_requested_pending"], 1)

    def test_p1_2_daemon_external_archived_auto_heal_and_stale_pid_log(self) -> None:
        wt_keep = os.path.join(self.tmp.name, "wt_keep")
        os.makedirs(wt_keep, exist_ok=True)
        norm_repo = core.normalize_repo_path(self.repo_dir)

        st = core.empty_state()
        st["active_company_id"] = "ext-co"
        st["companies"]["ext-co"] = {
            "company_id": "ext-co",
            "name": "ExtCo",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-ext",
            "workers": {
                "w-ext": {
                    "worker_id": "w-ext", "conversation_id": "c-ext",
                    "status": "review", "mode": "write-shared", "repo_dir": self.repo_dir,
                    "dispatched_at": "2026-12-30T00:00:00Z",
                },
                "w-ext-wt": {
                    "worker_id": "w-ext-wt", "conversation_id": "c-ext-wt",
                    "status": "review", "mode": "worktree", "worktree_path": wt_keep,
                    "dispatched_at": "2026-12-30T00:00:00Z",
                },
            },
            "write_locks": {
                norm_repo: {"repo_path": self.repo_dir, "worker_id": "w-ext", "acquired_at": "2026-12-30T00:00:00Z"},
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        with mock.patch.object(core, "fetch_conversation_state", return_value={"conversation": {"annotations": {"archived": True}, "state": {"runState": "RUN_STATE_IDLE"}}}), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            res = daemon.run_poll_cycle(
                state_dir=self.state_dir,
                company_id="ext-co",
                brain_root=self.brain_root,
                app_data_dir=self.app_data,
            )
        self.assertTrue(res["ok"])
        st_after = core.load_state(self.state_dir)["companies"]["ext-co"]
        self.assertEqual(st_after["workers"]["w-ext"]["status"], "archived")
        self.assertEqual(st_after["workers"]["w-ext"]["archive_reason"], "external_archived")
        self.assertNotIn(norm_repo, st_after["write_locks"])
        # 有残留 worktree_path 的员工拒绝误收敛
        self.assertEqual(st_after["workers"]["w-ext-wt"]["status"], "review")

        # 接管死 PID 记日志
        pid_path = core.get_daemon_pid_path(self.state_dir, "ext-co")
        log_path = core.get_daemon_log_path(self.state_dir, "ext-co")
        os.makedirs(os.path.dirname(pid_path), exist_ok=True)
        with open(pid_path, "w", encoding="utf-8") as fh:
            fh.write("88888")
        with mock.patch.object(daemon, "_is_daemon_pid_running", return_value=False):
            self.assertTrue(daemon._try_acquire_and_write_pid(pid_path, log_path))
        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertIn("接管上次非优雅退出守护（stale pid=88888）", fh.read())

    def test_p1_3_corrupted_profile_refuses_blind_overwrite_and_evolve_cursor_warns(self) -> None:
        # 1) 损坏 profile.json 时 calibrate 拒绝覆盖保护用户红线配置
        prof_path = core.get_profile_path(self.app_data)
        os.makedirs(os.path.dirname(prof_path), exist_ok=True)
        bad_raw = "{not valid json!!!"
        with open(prof_path, "w", encoding="utf-8") as fh:
            fh.write(bad_raw)

        err_buf = []
        with mock.patch("sys.stderr") as fake_err:
            fake_err.write.side_effect = err_buf.append
            res = core.calibrate_from_local_history(self.brain_root, self.app_data, max_conversations=10)
        self.assertFalse(res["ok"])
        with open(prof_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), bad_raw)
        self.assertIn("已拒绝覆盖", "".join(err_buf))

        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(ctl.cmd_calibrate(Namespace(max_conversations=10, json=True)), 1)

        # 2) 损坏 evolve-state.json 向 stderr 打印告警
        evo_path = core.get_evolve_state_path(self.app_data)
        with open(evo_path, "w", encoding="utf-8") as fh:
            fh.write("{bad cursor")
        err_evo = []
        with mock.patch("sys.stderr") as fake_err:
            fake_err.write.side_effect = err_evo.append
            evo_st = core._load_evolve_state(self.app_data)
        self.assertEqual(evo_st["reviewed_conversation_ids"], [])
        self.assertIn("读取进化游标失败", "".join(err_evo))

    def test_r1_p0_1_workers_archive_strict_read_prevents_wipe(self) -> None:
        # 预置 10 条历史冷档案
        existing_10 = {
            f"w-hist-{i}": {"worker_id": f"w-hist-{i}", "conversation_id": f"c-h-{i}", "status": "archived"}
            for i in range(10)
        }
        core.save_workers_archive(self.state_dir, "safe-arch", existing_10)
        arch_path = core.get_workers_archive_path(self.state_dir, "safe-arch")

        st = core.empty_state()
        st["active_company_id"] = "safe-arch"
        st["companies"]["safe-arch"] = {
            "company_id": "safe-arch",
            "name": "SafeArch",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-sa",
            "workers": {},
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        # 1) 读冷档案抛 PermissionError -> 事务中止，冷档案 10 条完好无损，主账本不删记录
        real_open = open
        def _deny_archive_open(file, *args, **kwargs):
            if os.path.normcase(os.path.abspath(str(file))) == os.path.normcase(os.path.abspath(arch_path)):
                raise PermissionError("antivirus lock")
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=_deny_archive_open):
            with self.assertRaises(PermissionError):
                core.update_state(
                    self.state_dir,
                    lambda s: s["companies"]["safe-arch"]["workers"].__setitem__(
                        "w-new", {"worker_id": "w-new", "status": "archived"}
                    ),
                )
        self.assertEqual(len(core.load_workers_archive(self.state_dir, "safe-arch", strict=True)), 10)
        self.assertNotIn("w-new", core.load_state(self.state_dir, include_archived=False)["companies"]["safe-arch"]["workers"])

        # 2) 冷档案文件损坏 -> 事务中止，不覆盖损坏文件（保留人工抢救现场）
        corrupt_raw = "{corrupted half written"
        with open(arch_path, "w", encoding="utf-8") as fh:
            fh.write(corrupt_raw)
        with self.assertRaises(json.JSONDecodeError):
            core.update_state(
                self.state_dir,
                lambda s: s["companies"]["safe-arch"]["workers"].__setitem__(
                    "w-new-2", {"worker_id": "w-new-2", "status": "archived"}
                ),
            )
        with open(arch_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), corrupt_raw)

    def test_r1_p1_1_daemon_external_archive_protects_running_worker_and_lock(self) -> None:
        norm_repo = core.normalize_repo_path(self.repo_dir)
        st = core.empty_state()
        st["active_company_id"] = "run-prot"
        st["companies"]["run-prot"] = {
            "company_id": "run-prot",
            "name": "RunProt",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-rp",
            "workers": {
                "w-running": {
                    "worker_id": "w-running",
                    "conversation_id": "c-run",
                    "status": "working",
                    "mode": "write-shared",
                    "repo_dir": self.repo_dir,
                    "dispatched_at": "2026-12-30T00:00:00Z",
                },
                "w-wait": {
                    "worker_id": "w-wait",
                    "conversation_id": "c-wait",
                    "status": "review",
                    "mode": "write-shared",
                    "repo_dir": self.repo_dir,
                    "dispatched_at": "2026-12-30T00:00:00Z",
                },
            },
            "write_locks": {
                norm_repo: {"repo_path": self.repo_dir, "worker_id": "w-running", "acquired_at": "2026-12-30T00:00:00Z"},
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        def _fake_rpc(cid: str):
            if cid == "c-run":
                return {"conversation": {"annotations": {"archived": True}, "state": {"runState": "RUN_STATE_RUNNING"}}}
            return {"conversation": {"annotations": {"archived": True}, "state": {"runState": "RUN_STATE_WAITING_FOR_USER"}}}

        with mock.patch.object(core, "fetch_conversation_state", side_effect=_fake_rpc), \
             mock.patch.object(core, "sync_console_activity_badge", return_value={"ok": True, "changed": False}):
            res = daemon.run_poll_cycle(
                state_dir=self.state_dir,
                company_id="run-prot",
                brain_root=self.brain_root,
                app_data_dir=self.app_data,
            )
        self.assertTrue(res["ok"])
        after = core.load_state(self.state_dir)["companies"]["run-prot"]
        self.assertEqual(after["workers"]["w-running"]["status"], "working")
        self.assertEqual(after["workers"]["w-wait"]["status"], "review")
        self.assertIn(norm_repo, after["write_locks"])
        self.assertEqual(after["write_locks"][norm_repo]["worker_id"], "w-running")

    def test_r1_p1_2_cleanup_worktree_archived_cold_worker_and_archive_hint(self) -> None:
        self._init_git_repo()
        wt_path = os.path.join(core.get_company_dir(self.state_dir, "cold-wt"), "worktrees", "w-arch-wt")
        wt_res = core.create_git_worktree(self.repo_dir, wt_path, "pc/cold-wt/w-arch-wt")
        self.assertTrue(wt_res["ok"])
        self.assertTrue(os.path.isdir(wt_path))

        st = core.empty_state()
        st["active_company_id"] = "cold-wt"
        st["companies"]["cold-wt"] = {
            "company_id": "cold-wt",
            "name": "ColdWt",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-cw",
            "workers": {
                "w-arch-wt": {
                    "worker_id": "w-arch-wt",
                    "conversation_id": "c-aw",
                    "status": "archived",
                    "mode": "worktree",
                    "repo_dir": self.repo_dir,
                    "work_dir": wt_path,
                    "worktree_path": wt_path,
                    "branch": "pc/cold-wt/w-arch-wt",
                }
            },
            "pending_events": [],
        }
        core.save_state(self.state_dir, st)

        # 确认已在冷档案且不在热账本
        self.assertNotIn("w-arch-wt", core.load_state(self.state_dir, include_archived=False)["companies"]["cold-wt"]["workers"])
        self.assertIn("w-arch-wt", core.load_workers_archive(self.state_dir, "cold-wt"))

        # cleanup-worktree 成功清理冷档案员工的 worktree 并回写冷档案
        buf = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = buf.append
            rc = ctl.cmd_cleanup_worktree(Namespace(
                state_dir="", company_id="cold-wt", worker_id="w-arch-wt",
                force=True, delete_branch=True, json=True,
            ))
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(wt_path))
        cold_after = core.load_workers_archive(self.state_dir, "cold-wt")["w-arch-wt"]
        self.assertEqual(cold_after["worktree_path"], "")
        self.assertEqual(cold_after["branch"], "")
        self.assertEqual(cold_after["work_dir"], self.repo_dir)

        # archive-worker 查冷档案返回明确 already_archived 提示
        abuf = []
        with mock.patch("sys.stdout") as fake_out:
            fake_out.write.side_effect = abuf.append
            rc_a = ctl.cmd_archive_worker(Namespace(
                state_dir="", company_id="cold-wt", worker_id="w-arch-wt", force=False, json=True,
            ))
        self.assertEqual(rc_a, 1)
        a_res = json.loads("".join(abuf))
        self.assertTrue(a_res.get("already_archived"))
        self.assertIn("已归档", a_res["error"])

    def test_r1_p1_3_probe_transcript_role_long_line_and_cjk_prefix(self) -> None:
        # 1) 20KB 单行首条工单
        p_long = os.path.join(self.tmp.name, "long_first.jsonl")
        _write_jsonl(p_long, [{"step_index": 0, "type": "USER_INPUT", "content": "【项目控制台工单】" + "A" * 20000}])
        self.assertEqual(core.analytics._probe_transcript_role(p_long) if hasattr(core, "analytics") else __import__("console_analytics")._probe_transcript_role(p_long), "worker")

        # 2) 第 1 行 6,000 中文前置 SYSTEM + 第 2 行工单
        ca = __import__("console_analytics")
        p_cjk = os.path.join(self.tmp.name, "cjk_prefix.jsonl")
        _write_jsonl(p_cjk, [
            {"step_index": 0, "type": "SYSTEM_MESSAGE", "content": "前" * 6000},
            {"step_index": 1, "type": "USER_INPUT", "content": "【项目控制台工单】短任务"},
        ])
        self.assertEqual(ca._probe_transcript_role(p_cjk), "worker")

        # 3) 超长首行含 JSON Unicode 转义 marker（ensure_ascii=True）
        p_esc = os.path.join(self.tmp.name, "esc_long.jsonl")
        with open(p_esc, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "【项目控制台交班】" + "B" * 20000}, ensure_ascii=True) + "\n")
        self.assertEqual(ca._probe_transcript_role(p_esc), "console")

    def test_r1_p1_4_analyze_tool_friction_background_daemon_no_misalignment(self) -> None:
        ca = __import__("console_analytics")
        # 1) 先启动后台 console_daemon.py（含无 IsDaemon 的后台回显），再运行 pytest 非 0 退出 -> 绝不诬报插件报错
        evs_bg = [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "python console_daemon.py --company-id x"}},
            ]},
            {"step_index": 1, "type": "GENERIC", "content": "Background command started with task_id=123"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "pytest tests/test_a.py"}},
            ]},
            {"step_index": 3, "type": "GENERIC", "content": "Command exited with code 1."},
        ]
        fr_bg = ca._analyze_tool_friction(evs_bg)
        self.assertEqual(fr_bg["plugin_error_count"], 0)
        self.assertEqual(fr_bg["routine_nonzero_count"], 1)
        self.assertFalse(fr_bg["is_friction"])

        # 2) IsDaemon=True 跳过压队列 + 跨轮 USER_INPUT 清空残留
        evs_daemon = [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "python console_daemon.py --company-id y", "IsDaemon": True}},
            ]},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "pytest tests/test_b.py"}},
            ]},
            {"step_index": 2, "type": "GENERIC", "content": "Command exited with code 1."},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "python console_ctl.py board"}},
            ]},
            {"step_index": 4, "type": "USER_INPUT", "content": "新一轮指令"},
            {"step_index": 5, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "git status"}},
            ]},
            {"step_index": 6, "type": "GENERIC", "content": "Command exited with code 1."},
        ]
        fr_d = ca._analyze_tool_friction(evs_daemon)
        self.assertEqual(fr_d["plugin_error_count"], 0)
        self.assertFalse(fr_d["is_friction"])

        # 3) tail_limit 窗口恰巧切在 PLANNER_RESPONSE 与 GENERIC 之间时仍能正确配对插件报错
        evs_boundary = [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "python console_ctl.py bad-cmd"}},
            ]},
            {"step_index": 1, "type": "GENERIC", "content": "Command exited with code 2."},
        ]
        fr_b = ca._analyze_tool_friction(evs_boundary, tail_limit=1)
        self.assertEqual(fr_b["plugin_error_count"], 1)
        self.assertTrue(fr_b["is_friction"])

    def test_r1_p2_xhigh_recommend_downgrade_and_dict_family_merge(self) -> None:
        # P2-3: downgrade_xhigh_to_high 合并字典各键识别家族
        self.assertEqual(
            core.downgrade_xhigh_to_high({"model_id": "custom-alias", "enum": "MODEL_PLACEHOLDER_M559"}),
            "gemini-helium-high",
        )
        # P2-1: recommend_console_model 对 M535 (Neon XHigh) 且 allow_xhigh=False 给出止血降档 Neon High 建议
        comp_xh = {
            "company_id": "xh-adv",
            "name": "XhAdv",
            "workspace_dir": self.repo_dir,
            "ceo_conversation_id": "ceo-xha",
            "workers": {},
        }
        evs_xh = [
            {"step_index": 0, "type": "USER_INPUT", "content": "看看状态"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "MODEL_PLACEHOLDER_M535", "input_tokens": 20000, "tool_calls": []},
        ]
        adv = core.recommend_console_model(
            comp_xh,
            events=evs_xh,
            brain_root=self.brain_root,
            app_data_dir=self.app_data,
            profile={"allow_xhigh": False},
        )
        self.assertEqual(adv["verdict"], core.MODEL_ADVICE_DOWNGRADE_NEON)
        self.assertEqual(adv["recommended_model"], "neon-high")
        self.assertFalse(adv["metrics"]["allow_xhigh"])


if __name__ == "__main__":
    unittest.main()
