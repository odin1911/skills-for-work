import concurrent.futures
import copy
import json
import io
from contextlib import redirect_stdout
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from gate_adapter import Gate, digest, file_hash, run_check, main
from hqlib.common import read_json, write_json


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="task-gate-tests-")
        self.repo = Path(self.tmp.name).resolve()
        (self.repo / "plan.md").write_text("existing task plan")
        (self.repo / "source.py").write_text("original")
        self.gate = Gate(self.repo, self.repo / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def spec(self, session="session-a", task="task-a", cmd="true", reviews=False):
        return {
            "version": 1, "repo": str(self.repo), "session_id": session,
            "task_id": task, "families": ["hangman"], "plan": "plan.md",
            "watch": ["source.py"],
            "checks": [{"id": "required", "goal": "required behavior", "cmd": cmd, "timeout": 2}],
            "reviews": [{"id": "coverage", "goal": "compare original intent and final result"}] if reviews else [],
        }

    def register(self, **kwargs):
        spec = self.spec(**kwargs)
        self.gate.register(spec)
        return self.gate.task_path(spec["session_id"], spec["task_id"])

    def event(self, session="session-a", name="Stop", cwd=None):
        return {"hook_event_name": name, "session_id": session, "cwd": str(cwd or self.repo), "turn_id": "turn-a"}

    def state(self, task):
        return read_json(task / "state.json")

    def test_unknown_session_has_no_writes_and_no_commands(self):
        before = sorted(str(p) for p in self.repo.rglob("*"))
        with patch("gate_adapter.run_check", side_effect=AssertionError("must not run")):
            self.assertEqual(self.gate.hook(self.event("unknown")), {})
        self.assertEqual(before, sorted(str(p) for p in self.repo.rglob("*")))

    def test_other_session_cannot_consume_registered_results(self):
        task = self.register()
        before = (task / "state.json").read_bytes()
        self.assertEqual(self.gate.hook(self.event("session-b")), {})
        self.assertEqual(before, (task / "state.json").read_bytes())

    def test_other_repository_and_linked_worktree_path_skip(self):
        self.register()
        other = self.repo / "another-worktree"
        other.mkdir()
        self.assertEqual(self.gate.hook(self.event(cwd=other)), {})
        self.assertEqual(self.gate.hook(self.event(cwd=self.repo.parent)), {})

    def test_subagent_and_unrelated_event_skip(self):
        self.register()
        for name in ("SubagentStop", "SessionStart", "UserPromptSubmit", ""):
            self.assertEqual(self.gate.hook(self.event(name=name)), {})

    def test_first_stop_blocks_missing_evidence_without_running_command(self):
        task = self.register(cmd="touch forbidden.txt")
        with patch("gate_adapter.run_check", side_effect=AssertionError("hook cannot execute")):
            result = self.gate.hook(self.event())
        self.assertEqual(result["decision"], "block")
        self.assertFalse((self.repo / "forbidden.txt").exists())
        self.assertNotEqual(self.state(task)["status"], "complete")

    def test_real_runner_success_and_per_task_logs(self):
        task = self.register(cmd="test -f source.py")
        self.gate.verify("session-a")
        result = self.gate.hook(self.event())
        self.assertNotIn("decision", result)
        self.assertIn("不代表后续未登记工作已验收", result["systemMessage"])
        self.assertEqual(self.state(task)["status"], "complete")
        self.assertEqual(self.state(task)["reviews"], {})
        self.assertTrue((task / ".hq/logs/required.log").is_file())
        self.assertFalse((self.repo / ".hq").exists())

    def test_two_registered_sessions_have_independent_results(self):
        a = self.register()
        b = self.register(session="session-b", task="task-b", cmd="false")
        self.gate.verify("session-a")
        self.gate.verify("session-b")
        self.gate.hook(self.event())
        self.assertEqual(self.gate.hook(self.event("session-b"))["decision"], "block")
        self.assertEqual(self.state(a)["status"], "complete")
        self.assertNotEqual(self.state(b)["status"], "complete")

    def test_same_session_new_task_does_not_inherit_old_pass(self):
        self.register()
        with self.assertRaises(ValueError):
            self.register(task="task-b")
        self.gate.verify("session-a")
        b = self.register(task="task-b")
        self.assertTrue(read_json(self.gate.binding_path("session-a"))["enabled"])
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")
        self.assertEqual(self.state(b)["checks"], {})

    def test_completed_history_skips_deleted_files_and_allows_next_task(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                session = "legacy-session" if legacy else "session-a"
                (self.repo / "plan.md").write_text("plan")
                (self.repo / "source.py").write_text("source")
                evidence = self.repo / "evidence.md"
                evidence.write_text("reviewed")
                task = self.register(session=session, reviews=True)
                self.gate.verify(session)
                self.gate.review(session, "coverage", "evidence.md", "checked")
                self.gate.hook(self.event(session))
                if legacy:
                    state = self.state(task)
                    state.pop("definition_hash")
                    write_json(task / "state.json", state)
                original = {str(p): p.read_bytes() for p in task.rglob("*") if p.is_file()}
                (self.repo / "plan.md").unlink()
                (self.repo / "source.py").unlink()
                evidence.unlink()
                (self.repo / "next-plan.md").write_text("next plan")
                next_spec = self.spec(session=session, task="task-b")
                next_spec["plan"] = "next-plan.md"
                with patch("gate_adapter.snapshot", side_effect=AssertionError("history must not scan")):
                    self.assertEqual(self.gate.hook(self.event(session)), {})
                    output = io.StringIO()
                    with patch("gate_adapter.Gate", return_value=self.gate), patch.object(
                        sys, "argv", ["gate_adapter.py", "status", session]
                    ), redirect_stdout(output):
                        main()
                    status = json.loads(output.getvalue())
                    self.assertEqual(status["recorded_status"], "complete")
                    self.assertEqual(status["missing"], [])
                    with self.gate.lock(task), self.assertRaises(BlockingIOError):
                        self.gate.register(next_spec)
                    self.gate.register(next_spec)
                self.assertEqual({str(p): p.read_bytes() for p in task.rglob("*") if p.is_file()}, original)
                new_task = self.gate.task_path(session, "task-b")
                self.assertEqual(self.state(new_task)["checks"], {})
                self.assertEqual(self.gate.hook(self.event(session))["decision"], "block")

    def test_unfinished_failure_missing_review_and_block_cannot_be_replaced(self):
        for kind in ("missing", "failed", "review", "blocked"):
            with self.subTest(kind=kind):
                session = "session-" + kind
                task = self.register(session=session, cmd="false" if kind == "failed" else "true",
                                     reviews=kind == "review")
                if kind in ("failed", "review"):
                    self.gate.verify(session)
                if kind == "blocked":
                    (self.repo / "block.md").write_text("device unavailable")
                    self.gate.control(session, "block", "device unavailable", "block.md")
                original = (task / "state.json").read_bytes()
                with self.assertRaises(ValueError):
                    self.gate.register(self.spec(session=session, task="task-b"))
                self.assertEqual((task / "state.json").read_bytes(), original)
                self.assertNotEqual(self.state(task)["status"], "complete")

    def test_review_reopens_completed_history_using_existing_entry(self):
        task = self.register(reviews=True)
        evidence = self.repo / "evidence.md"
        evidence.write_text("first review")
        self.gate.verify("session-a")
        self.gate.review("session-a", "coverage", "evidence.md", "checked")
        self.gate.hook(self.event())
        evidence.write_text("second review")
        self.gate.review("session-a", "coverage", "evidence.md", "checked again")
        self.assertEqual(self.state(task)["status"], "pending")
        evidence.unlink()
        self.assertIn("coverage", self.gate.hook(self.event())["reason"])

    def test_content_change_preserves_historical_result(self):
        task = self.register()
        self.gate.verify("session-a")
        original = self.state(task)["checks"]
        path = self.repo / "source.py"
        stat = path.stat()
        path.write_text("modified")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertNotIn("decision", self.gate.hook(self.event()))
        self.assertEqual(self.state(task)["checks"], original)

    def test_unrelated_file_change_does_not_invalidate_task(self):
        task = self.register()
        self.gate.verify("session-a")
        (self.repo / "unrelated.py").write_text("another session")
        self.gate.hook(self.event())
        self.assertEqual(self.state(task)["status"], "complete")

    def test_directory_addition_and_deletion_preserve_results(self):
        (self.repo / "src").mkdir()
        spec = self.spec()
        spec["watch"] = ["src"]
        self.gate.register(spec)
        self.gate.verify("session-a")
        added = self.repo / "src/new.py"
        added.write_text("new")
        self.assertNotIn("decision", self.gate.hook(self.event()))
        added.unlink()
        self.assertNotIn("decision", self.gate.hook(self.event()))

    def test_definition_change_or_requirement_removal_cannot_reuse_pass(self):
        task = self.register()
        self.gate.verify("session-a")
        spec = read_json(task / "manifest.json")
        spec["checks"][0]["cmd"] = "false"
        write_json(task / "manifest.json", spec)
        with self.assertRaises(ValueError):
            self.gate.verify("session-a")
        result = self.gate.hook(self.event())
        self.assertIn("门禁错误", result["systemMessage"])
        self.assertNotEqual(self.state(task)["status"], "complete")

    def test_full_is_not_implicitly_optional(self):
        spec = self.spec()
        spec["checks"].append({"id": "delivery", "goal": "delivery is required", "cmd": "false", "timeout": 2, "tier": "full"})
        self.gate.register(spec)
        self.gate.verify("session-a")
        self.assertIn("delivery", self.gate.hook(self.event())["reason"])

    def test_not_run_is_not_pass(self):
        task = self.register(cmd="exit 3")
        self.gate.verify("session-a")
        self.assertIn("未运行", self.gate.hook(self.event())["reason"])
        self.assertTrue(self.state(task)["checks"]["required"]["not_run"])

    def test_repeated_failures_stop_continuation_but_never_pass(self):
        task = self.register(cmd="false")
        self.gate.verify("session-a")
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")
        self.gate.verify("session-a")
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")
        self.gate.verify("session-a")
        self.assertIn("未完成", self.gate.hook(self.event())["systemMessage"])
        self.assertEqual(self.state(task)["status"], "needs_attention")

    def test_failure_then_real_fix_and_reverify(self):
        task = self.register(cmd="test -f fixed.txt")
        self.gate.verify("session-a")
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")
        (self.repo / "fixed.txt").write_text("external fix")
        self.gate.verify("session-a")
        self.gate.hook(self.event())
        self.assertEqual(self.state(task)["status"], "complete")

    def test_change_during_verification_does_not_override_command_result(self):
        task = self.register(cmd="printf changed > source.py")
        result = self.gate.verify("session-a")
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["missing"], [])
        self.assertTrue(self.state(task)["checks"]["required"]["ok"])
        self.assertNotIn("decision", self.gate.hook(self.event()))

    def test_verify_reuses_success_after_watched_input_changes(self):
        spec = self.spec()
        spec["checks"].append({**spec["checks"][0], "id": "second"})
        self.gate.register(spec)
        task = self.gate.task_path("session-a", "task-a")
        with patch("gate_adapter.run_check", wraps=run_check) as runner:
            self.gate.verify("session-a")
            original = self.state(task)["checks"]
            logs = {r["log"]: Path(r["log"]).stat().st_mtime_ns for r in original.values()}
            self.assertEqual(self.gate.verify("session-a")["missing"], [])
            self.assertEqual(runner.call_count, 2)
            self.assertEqual(self.state(task)["checks"], original)
            self.assertEqual({p: Path(p).stat().st_mtime_ns for p in logs}, logs)
            (self.repo / "source.py").write_text("changed")
            self.assertEqual(self.gate.verify("session-a")["missing"], [])
            self.assertEqual(runner.call_count, 2)
            self.assertEqual(self.state(task)["checks"], original)
            self.assertEqual({p: Path(p).stat().st_mtime_ns for p in logs}, logs)

    def test_verify_retries_failed_not_run_and_missing_only(self):
        spec = self.spec()
        for check_id, cmd in (("failed", "test -f fixed.txt"),
                              ("not-run", "test -f fixed.txt || exit 3"),
                              ("missing", "true")):
            spec["checks"].append({**spec["checks"][0], "id": check_id, "cmd": cmd})
        self.gate.register(spec)
        task = self.gate.task_path("session-a", "task-a")

        def interrupted_run(root, check):
            if check["id"] == "missing":
                raise OSError("runner unavailable")
            return run_check(root, check)

        with patch("gate_adapter.run_check", side_effect=interrupted_run):
            with self.assertRaises(OSError):
                self.gate.verify("session-a")
        original = self.state(task)["checks"]
        self.assertFalse(original["failed"]["ok"])
        self.assertTrue(original["not-run"]["not_run"])
        self.assertNotIn("missing", original)
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")
        (self.repo / "fixed.txt").write_text("external fix")
        with patch("gate_adapter.run_check", wraps=run_check) as runner:
            self.assertEqual(self.gate.verify("session-a")["missing"], [])
        self.assertEqual([call.args[1]["id"] for call in runner.call_args_list],
                         ["failed", "not-run", "missing"])
        self.assertEqual(self.state(task)["checks"]["required"], original["required"])

    def test_reused_pass_remains_when_another_check_changes_input(self):
        spec = self.spec()
        spec["checks"].append({**spec["checks"][0], "id": "changes-input",
                               "cmd": "test -f fixed.txt && printf changed > source.py"})
        self.gate.register(spec)
        self.gate.verify("session-a")
        (self.repo / "fixed.txt").write_text("external fix")
        with patch("gate_adapter.run_check", wraps=run_check) as runner:
            result = self.gate.verify("session-a")
        self.assertEqual([call.args[1]["id"] for call in runner.call_args_list], ["changes-input"])
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["missing"], [])
        self.assertNotIn("decision", self.gate.hook(self.event()))

    def test_runner_exception_leaves_failed_check_missing(self):
        task = self.register(cmd="false")
        self.gate.verify("session-a")
        with patch("gate_adapter.run_check", side_effect=OSError("runner unavailable")):
            with self.assertRaises(OSError):
                self.gate.verify("session-a")
        self.assertEqual(self.state(task)["checks"], {})
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")

    def test_review_requires_unchanged_evidence(self):
        task = self.register(reviews=True)
        self.gate.verify("session-a")
        self.assertIn("coverage", self.gate.hook(self.event())["reason"])
        (self.repo / "evidence.md").write_text("Original rule -> current location; scope checked")
        self.gate.review("session-a", "coverage", "evidence.md", "Compared source and target")
        self.gate.hook(self.event())
        self.assertEqual(self.state(task)["status"], "complete")
        (self.repo / "evidence.md").write_text("changed evidence")
        self.assertEqual(self.gate.hook(self.event()), {})
        self.assertIn("coverage", self.gate.verify("session-a")["missing"][0])
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")

    def test_external_block_requires_evidence_and_is_not_complete(self):
        task = self.register(cmd="false")
        with self.assertRaises(ValueError):
            self.gate.control("session-a", "block", "device unavailable", "missing.md")
        (self.repo / "block.md").write_text("Required physical device not available")
        self.gate.control("session-a", "block", "device unavailable", "block.md")
        self.assertIn("未完成", self.gate.hook(self.event())["systemMessage"])
        self.assertEqual(self.state(task)["status"], "blocked")

    def test_interrupt_does_not_disable_session_or_force_continuation(self):
        a = self.register()
        self.register(session="session-b", task="task-b")
        before = self.gate.binding_path("session-a").read_bytes()
        with self.gate.lock(a):
            self.assertEqual(self.gate.hook(self.event(name="Interrupt")), {})
        self.assertEqual(self.gate.binding_path("session-a").read_bytes(), before)
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")
        self.assertEqual(self.gate.hook(self.event("session-b"))["decision"], "block")

    def test_same_task_parallel_execution_is_locked(self):
        task = self.register()
        with self.gate.lock(task):
            with self.assertRaises(BlockingIOError):
                self.gate.verify("session-a")
            self.assertIn("仍在执行", self.gate.hook(self.event())["systemMessage"])

    def test_parallel_sessions_keep_separate_logs(self):
        a = self.register(cmd="printf session-a")
        b = self.register(session="session-b", task="task-b", cmd="printf session-b")
        with concurrent.futures.ThreadPoolExecutor() as executor:
            list(executor.map(self.gate.verify, ["session-a", "session-b"]))
        self.assertTrue((a / ".hq/logs/required.log").read_text().endswith("session-a"))
        self.assertTrue((b / ".hq/logs/required.log").read_text().endswith("session-b"))

    def test_invalid_scope_path_empty_checks_and_duplicate_ids_rejected(self):
        for field, value in [("families", [""]), ("families", "pilot"), ("watch", ["../outside"]), ("watch", ["state"]), ("checks", [])]:
            spec = self.spec()
            spec[field] = value
            with self.assertRaises(ValueError):
                self.gate.register(spec)
        spec = self.spec()
        spec["checks"].append(copy.deepcopy(spec["checks"][0]))
        with self.assertRaises(ValueError):
            self.gate.register(spec)

    def test_symlink_to_other_repository_rejected(self):
        (self.repo / "linked").symlink_to(self.repo.parent, target_is_directory=True)
        spec = self.spec()
        spec["watch"] = ["linked"]
        with self.assertRaises(ValueError):
            self.gate.register(spec)

    def test_copied_results_from_other_task_are_rejected(self):
        a = self.register()
        b = self.register(session="session-b", task="task-b")
        self.gate.verify("session-a")
        write_json(b / "state.json", self.state(a))
        self.assertIn("归属不匹配", self.gate.hook(self.event("session-b"))["systemMessage"])
        self.assertEqual(self.state(b)["status"], "gate_error")

    def test_changed_definition_clears_previous_completion(self):
        task = self.register()
        self.gate.verify("session-a")
        self.gate.hook(self.event())
        self.assertEqual(self.state(task)["status"], "complete")
        spec = read_json(task / "manifest.json")
        spec["checks"] = []
        write_json(task / "manifest.json", spec)
        self.gate.hook(self.event())
        self.assertEqual(self.state(task)["status"], "gate_error")

    def test_malformed_payload_does_not_touch_unregistered_state(self):
        for payload in (None, [], {}, {"cwd": 2}, self.event(session="../bad")):
            self.assertEqual(self.gate.hook(payload), {})
        self.assertFalse(self.gate.root.exists())

    def test_review_survives_source_change_but_not_missing_evidence(self):
        task = self.register(reviews=True)
        evidence = self.repo / "evidence.md"
        evidence.write_text("evidence")
        self.gate.review("session-a", "coverage", "evidence.md", "checked")
        self.gate.verify("session-a")
        original = self.state(task)["reviews"]
        (self.repo / "source.py").write_text("new implementation")
        self.gate.verify("session-a")
        self.assertNotIn("decision", self.gate.hook(self.event()))
        self.assertEqual(self.state(task)["reviews"], original)
        evidence.unlink()
        self.assertEqual(self.gate.hook(self.event()), {})
        self.gate.verify("session-a")
        self.assertIn("coverage", self.gate.hook(self.event())["reason"])

    def test_legacy_results_survive_content_change_without_rerun(self):
        task = self.register(reviews=True)
        (self.repo / "evidence.md").write_text("evidence")
        self.gate.verify("session-a")
        self.gate.review("session-a", "coverage", "evidence.md", "checked")
        legacy = self.state(task)
        legacy.pop("definition_hash")
        write_json(task / "state.json", legacy)
        (self.repo / "source.py").write_text("changed")
        with patch("gate_adapter.run_check", side_effect=AssertionError("must not rerun")):
            self.assertEqual(self.gate.verify("session-a")["missing"], [])
        self.assertEqual(self.state(task)["checks"], legacy["checks"])
        self.assertEqual(self.state(task)["reviews"], legacy["reviews"])

    def test_copied_legacy_command_results_are_rejected(self):
        a = self.register()
        b = self.register(session="session-b", task="task-b")
        self.gate.verify("session-a")
        legacy = self.state(a)
        legacy.pop("definition_hash")
        write_json(b / "state.json", legacy)
        self.assertIn("归属不匹配", self.gate.hook(self.event("session-b"))["systemMessage"])

    def test_review_only_state_cannot_be_copied_to_another_task(self):
        spec = self.spec(reviews=True)
        spec["checks"] = []
        self.gate.register(spec)
        (self.repo / "evidence.md").write_text("evidence")
        self.gate.review("session-a", "coverage", "evidence.md", "checked")
        a = self.gate.task_path("session-a", "task-a")
        spec.update(session_id="session-b", task_id="task-b")
        self.gate.register(spec)
        b = self.gate.task_path("session-b", "task-b")
        write_json(b / "state.json", self.state(a))
        self.assertIn("归属不匹配", self.gate.hook(self.event("session-b"))["systemMessage"])

    def test_command_timeout_is_failure(self):
        spec = self.spec(cmd="sleep 3")
        spec["checks"][0]["timeout"] = 1
        self.gate.register(spec)
        self.gate.verify("session-a")
        task = self.gate.task_path("session-a", "task-a")
        self.assertTrue(self.state(task)["checks"]["required"]["timed_out"])
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")

    def test_concurrent_registration_same_session_cannot_overwrite_binding(self):
        def register(task):
            try:
                self.register(task=task)
                return "registered"
            except (ValueError, BlockingIOError):
                return "rejected"
        with concurrent.futures.ThreadPoolExecutor() as executor:
            results = list(executor.map(register, ["task-a", "task-b"]))
        self.assertEqual(sorted(results), ["registered", "rejected"])

    def test_enabled_unregistered_session_skips_without_writes_or_commands(self):
        self.gate.set_enabled("session-a", True)
        payload = self.event()
        payload.pop("turn_id")
        before = {str(p): p.read_bytes() for p in self.gate.root.rglob("*") if p.is_file()}
        with patch("gate_adapter.run_check", side_effect=AssertionError("must not run")):
            self.assertEqual(self.gate.hook(payload), {})
            self.assertEqual(self.gate.hook(self.event("session-b")), {})
            self.assertEqual(self.gate.hook(self.event(cwd=self.repo.parent)), {})
        after = {str(p): p.read_bytes() for p in self.gate.root.rglob("*") if p.is_file()}
        self.assertEqual(after, before)
        self.assertIsNone(self.gate.locate("session-a"))

    def test_session_remains_enabled_without_registration_across_turns(self):
        self.gate.set_enabled("session-a", True)
        before = self.gate.binding_path("session-a").read_bytes()
        for turn in ("old-turn", "new-turn", "another-turn"):
            self.assertEqual(self.gate.hook({**self.event(), "turn_id": turn}), {})
        self.assertEqual(self.gate.binding_path("session-a").read_bytes(), before)
        binding = read_json(self.gate.binding_path("session-a"))
        self.assertTrue(binding["enabled"])
        self.assertNotIn("attempts", binding)
        self.assertNotIn("active_turn_id", binding)
        self.assertNotIn("after_turn_id", binding)

    def test_registration_can_happen_immediately_after_session_enable(self):
        self.gate.set_enabled("session-a", True)
        spec = self.spec()
        spec["families"] = ["pilot"]
        self.gate.register(spec)
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")
        self.gate.verify("session-a")
        self.gate.hook(self.event())
        self.assertEqual(self.state(self.gate.task_path("session-a", "task-a"))["status"], "complete")
        self.assertTrue(read_json(self.gate.binding_path("session-a"))["enabled"])

    def test_interrupt_before_registration_leaves_switch_unchanged(self):
        self.gate.set_enabled("session-a", True)
        before = self.gate.binding_path("session-a").read_bytes()
        self.assertEqual(self.gate.hook(self.event(name="Interrupt")), {})
        self.assertEqual(self.gate.hook(self.event()), {})
        self.assertEqual(self.gate.binding_path("session-a").read_bytes(), before)

    def test_explicit_disable_and_enable_work_without_task_registration(self):
        self.gate.set_enabled("session-a", True)
        self.gate.control("session-a", "disable")
        before = self.gate.binding_path("session-a").read_bytes()
        self.assertEqual(self.gate.hook(self.event()), {})
        self.assertEqual(self.gate.binding_path("session-a").read_bytes(), before)
        self.gate.control("session-a", "enable")
        self.assertEqual(self.gate.hook(self.event()), {})
        self.assertTrue(read_json(self.gate.binding_path("session-a"))["enabled"])

    def test_register_does_not_reenable_explicitly_disabled_session(self):
        self.gate.set_enabled("session-a", False)
        self.gate.register(self.spec())
        self.assertFalse(read_json(self.gate.binding_path("session-a"))["enabled"])
        self.assertEqual(self.gate.hook(self.event()), {})
        self.gate.set_enabled("session-a", True)
        self.assertEqual(self.gate.hook(self.event())["decision"], "block")

    def test_switch_preserves_completed_evidence_and_other_sessions(self):
        task = self.register()
        self.register(session="session-b", task="task-b")
        self.gate.verify("session-a")
        self.gate.hook(self.event())
        before = (task / "state.json").read_bytes()
        self.gate.control("session-a", "deactivate")
        self.assertEqual((task / "state.json").read_bytes(), before)
        self.assertTrue(read_json(self.gate.binding_path("session-b"))["enabled"])
        self.gate.control("session-a", "resume")
        self.assertEqual((task / "state.json").read_bytes(), before)

    def test_personal_plan_and_review_evidence_outside_repository(self):
        with tempfile.TemporaryDirectory() as temp:
            records = Path(temp).resolve()
            evidence = records / "analysis.md"
            evidence.write_text("original goal -> checked source -> conclusion")
            with patch("gate_adapter.RECORDS", records):
                spec = self.spec(reviews=True)
                spec["plan"] = str(evidence)
                spec["families"] = ["pilot"]
                self.gate.register(spec)
                self.gate.verify("session-a")
                self.gate.review("session-a", "coverage", str(evidence), "checked sources")
                self.gate.hook(self.event())
                self.assertEqual(self.state(self.gate.task_path("session-a", "task-a"))["status"], "complete")
                evidence.write_text("changed evidence")
                self.assertEqual(self.gate.hook(self.event()), {})
                self.gate.verify("session-a")
                self.assertEqual(self.gate.hook(self.event())["decision"], "block")

    def test_external_records_outside_personal_directory_still_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / "plan.md"
            file.write_text("unapproved external record")
            spec = self.spec()
            spec["plan"] = str(file)
            with self.assertRaises(ValueError):
                self.gate.register(spec)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(IsolationTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    base = Path(__file__).resolve().parent
    write_json(base / "adapter-results.json", {
        "passed": result.wasSuccessful(), "tests_run": result.testsRun,
        "failures": [str(test) for test, _ in result.failures],
        "errors": [str(test) for test, _ in result.errors],
        "adapter_sha256": file_hash(base / "gate_adapter.py"),
        "test_sha256": file_hash(base / "test_gate_adapter.py"),
        "scope": "direct adapter and real command runner; no live Codex continuation",
    })
    sys.exit(0 if result.wasSuccessful() else 1)
