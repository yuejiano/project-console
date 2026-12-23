#!/usr/bin/env python3
"""project-console（项目控制台）插件全量单元测试。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from datetime import datetime, timezone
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

    def tearDown(self) -> None:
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
            self.assertTrue(mock_arch.call_args.kwargs.get("archived"))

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
            self.assertFalse(mock_upd_old.call_args.kwargs.get("pinned"))
            self.assertIn("[已交班]", mock_upd_old.call_args.kwargs.get("title", ""))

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


if __name__ == "__main__":
    unittest.main()
