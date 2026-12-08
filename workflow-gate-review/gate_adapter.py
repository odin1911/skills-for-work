"""Opt-in task gate. Hooks inspect evidence; only explicit CLI verification runs commands."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import re
import shlex
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from hqlib.common import read_json, write_json
from hqlib.verify import run_check

BASE = Path(__file__).resolve().parent
REPO = Path('/Users/limin/work/courseware-next-frontend').resolve()
STATE = BASE / "pilot-state"
RECORDS = BASE / "task-records"
ID = re.compile(r"[a-zA-Z0-9_-]{1,100}\Z")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def local_path(repo, name):
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise ValueError("路径须为仓库相对路径")
    path = (repo / name).resolve()
    if not path.is_relative_to(repo) or path == repo:
        raise ValueError("路径不能越出仓库或覆盖整个仓库")
    return path


def record_path(repo, name):
    if isinstance(name, str) and Path(name).is_absolute():
        path = Path(name).resolve()
        if path.is_relative_to(RECORDS.resolve()) and path != RECORDS.resolve():
            return path
        raise ValueError("个人记录须位于门禁task-records目录")
    return local_path(repo, name)


def validate(spec, repo, state_root=STATE):
    if spec.get("version") != 1 or Path(spec.get("repo", "")).resolve() != repo:
        raise ValueError("任务版本或仓库不匹配")
    for field in ("session_id", "task_id"):
        if not isinstance(spec.get(field), str) or not ID.fullmatch(spec[field]):
            raise ValueError(f"无效 {field}")
    families = spec.get("families")
    if not isinstance(families, list) or not families or any(not isinstance(f, str) or not ID.fullmatch(f) for f in families):
        raise ValueError("须填写模板族归属；启用范围由显式会话登记决定")
    if not record_path(repo, spec.get("plan")).is_file():
        raise ValueError("必须引用已有计划或任务记录")
    if not spec.get("watch"):
        raise ValueError("必须指定受影响内容")
    for name in spec["watch"]:
        path = local_path(repo, name)
        if path.is_relative_to(state_root) or state_root.is_relative_to(path):
            raise ValueError("受检内容不能包含门禁自身状态目录")
    checks, reviews = spec.get("checks", []), spec.get("reviews", [])
    if not checks and not reviews:
        raise ValueError("至少需要一项必需验收")
    ids = []
    for item in checks + reviews:
        if not ID.fullmatch(item.get("id", "")) or not item.get("goal", "").strip():
            raise ValueError("验收项必须有合法id和目标")
        ids.append(item["id"])
    if len(ids) != len(set(ids)):
        raise ValueError("验收id不可重复")
    for check in checks:
        if not isinstance(check.get("cmd"), str) or not check["cmd"].strip():
            raise ValueError("命令检查须声明命令")
        if type(check.get("timeout")) is not int or not 1 <= check["timeout"] <= 3600:
            raise ValueError("timeout须为1到3600秒")


def snapshot(repo, spec):
    files = {}
    for name in spec["watch"]:
        path = local_path(repo, name)
        if not path.exists():
            files[name] = "missing"
            continue
        paths = [path] if path.is_file() else sorted(path.rglob("*"))
        files[name + "/"] = "directory" if path.is_dir() else "file"
        for child in paths:
            resolved = child.resolve()
            if child.is_symlink() or not resolved.is_relative_to(repo):
                raise ValueError("受检内容包含符号链接，须显式选择真实仓库内文件")
            if child.is_file():
                files[child.relative_to(repo).as_posix()] = file_hash(child)
    return digest({"definition": spec, "files": files})


class Gate:
    def __init__(self, repo=REPO, state=STATE):
        self.repo, self.root = Path(repo).resolve(), Path(state).resolve()

    def binding_path(self, session):
        return self.root / "bindings" / (digest(session) + ".json")

    def task_path(self, session, task):
        return self.root / "tasks" / digest([str(self.repo), session, task])

    def set_enabled(self, session, enabled):
        if not isinstance(session, str) or not ID.fullmatch(session):
            raise ValueError("须有合法会话ID")
        path = self.binding_path(session)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            binding = read_json(path, {"repo": str(self.repo), "session_id": session})
            if binding.get("repo") != str(self.repo) or binding.get("session_id") != session:
                raise ValueError("会话归属不匹配")
            binding["enabled"] = enabled
            write_json(path, binding)
        return {"enabled": enabled, "session_id": session}

    def locate(self, session, enabled=True):
        binding = read_json(self.binding_path(session))
        if not binding or not binding.get("task_id") or (enabled and not binding.get("enabled")):
            return None
        if binding.get("session_id") != session or binding.get("repo") != str(self.repo):
            raise ValueError("会话绑定不匹配")
        task = self.task_path(session, binding["task_id"])
        spec = read_json(task / "manifest.json")
        if spec.get("session_id") != session or spec.get("task_id") != binding["task_id"]:
            raise ValueError("任务归属不匹配")
        if digest(spec) != binding["definition_hash"]:
            raise ValueError("验收定义已改变；须保留原任务证据并显式登记新任务，不能沿用旧结果")
        if read_json(task / "state.json", {}).get("status") != "complete":
            validate(spec, self.repo, self.root)
        return binding, task, spec

    @contextmanager
    def lock(self, task):
        with (task / "lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def register(self, spec):
        validate(spec, self.repo, self.root)
        session = spec["session_id"]
        binding_path = self.binding_path(session)
        binding_path.parent.mkdir(parents=True, exist_ok=True)
        with binding_path.with_suffix(".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            previous = read_json(binding_path)
            if previous and (previous.get("repo") != str(self.repo) or previous.get("session_id") != session):
                raise ValueError("会话归属不匹配")
            if previous and previous.get("enabled") and previous.get("task_id"):
                _, old_task, old_spec = self.locate(session)
                with self.lock(old_task):
                    old_state, _, missing = self.inspect(old_task, old_spec)
                    if missing or old_state.get("external_block"):
                        raise ValueError("已有未完成验收，不能静默替换；须先完成或由用户明确调整范围")
            task = self.task_path(session, spec["task_id"])
            task.mkdir(parents=True, exist_ok=False)
            write_json(task / "manifest.json", spec)
            write_json(task / "state.json", {"checks": {}, "reviews": {}, "status": "pending", "definition_hash": digest(spec)})
            write_json(binding_path, {
                "repo": str(self.repo), "session_id": session, "task_id": spec["task_id"],
                "enabled": previous.get("enabled", False) if previous else True, "definition_hash": digest(spec),
            })
        return {"task": str(task), "status": "pending"}

    def inspect(self, task, spec, *, recheck=False):
        state = read_json(task / "state.json", {})
        if state.get("definition_hash", digest(spec)) != digest(spec):
            raise ValueError("验收结果归属不匹配")
        if state.get("status") == "complete" and not state.get("external_block") and not recheck:
            return state, None, []
        if recheck:
            validate(spec, self.repo, self.root)
        current = snapshot(self.repo, spec)
        missing = []
        for check in spec.get("checks", []):
            result = state.get("checks", {}).get(check["id"], {})
            # Old records have no definition hash; their logs still identify the owning task.
            if result and result.get("log") != str(task / ".hq" / "logs" / f"{check['id']}.log"):
                raise ValueError("检查结果归属不匹配")
            reason = "未运行" if not result else "失败"
            if result.get("not_run"):
                reason = "未运行"
            if not result.get("ok") or result.get("not_run"):
                missing.append(f"{check['id']}：{reason} — {check['goal']}")
        for review in spec.get("reviews", []):
            result = state.get("reviews", {}).get(review["id"], {})
            valid = bool(result)
            try:
                evidence = record_path(self.repo, result.get("evidence"))
                valid = valid and evidence.is_file() and file_hash(evidence) == result.get("evidence_hash")
            except (ValueError, OSError):
                valid = False
            if not valid:
                missing.append(f"{review['id']}：缺少有效的审查依据 — {review['goal']}")
        return state, current, missing

    def verify(self, session):
        found = self.locate(session)
        if not found:
            raise ValueError("会话未启用或未登记验收")
        _, task, spec = found
        with self.lock(task):
            state, before, _ = self.inspect(task, spec, recheck=True)
            state.setdefault("definition_hash", digest(spec))
            checks = state.setdefault("checks", {})
            state["status"] = "verifying"
            write_json(task / "state.json", state)
            for check in spec.get("checks", []):
                previous = checks.get(check["id"], {})
                if previous.get("ok") and not previous.get("not_run"):
                    continue
                # Revoke the old result before a runner error can interrupt persistence.
                checks.pop(check["id"], None)
                write_json(task / "state.json", state)
                # hq retains its runner; per-task root isolates logs, explicit cd selects the project.
                command = f"cd {shlex.quote(str(self.repo))} && (\n{check['cmd']}\n)"
                result = run_check(task, {**check, "cmd": command, "tier": "required"})
                result["snapshot"] = before
                checks[check["id"]] = result
                write_json(task / "state.json", state)
            _, _, missing = self.inspect(task, spec)
            state["status"] = "pending" if missing else "verified"
            state.pop("external_block", None)
            write_json(task / "state.json", state)
        return {"status": state["status"], "missing": missing, "task": str(task)}

    def review(self, session, review_id, evidence, note):
        _, task, spec = self.locate(session) or (None, None, None)
        if spec is None or review_id not in {r["id"] for r in spec.get("reviews", [])}:
            raise ValueError("未知审查项")
        path = record_path(self.repo, evidence)
        if not path.is_file() or not path.stat().st_size or not note.strip():
            raise ValueError("须有非空证据文件和审查说明")
        with self.lock(task):
            state, current, _ = self.inspect(task, spec, recheck=True)
            state.setdefault("definition_hash", digest(spec))
            state.setdefault("reviews", {})[review_id] = {
                "evidence": evidence, "evidence_hash": file_hash(path), "note": note,
                "snapshot": current, "kind": "agent_review_not_machine_proof",
            }
            state["status"] = "pending"
            state.pop("external_block", None)
            write_json(task / "state.json", state)

    def control(self, session, action, reason="", evidence=""):
        if action in ("enable", "disable", "resume", "deactivate"):
            return self.set_enabled(session, action in ("enable", "resume"))
        found = self.locate(session, enabled=False)
        if not found:
            raise ValueError("未登记的会话")
        _, task, _ = found
        with self.lock(task):
            if not reason.strip() or not record_path(self.repo, evidence).is_file():
                raise ValueError("外部阻塞须说明原因并引用证据")
            state = read_json(task / "state.json", {})
            state["external_block"] = {"reason": reason, "evidence": evidence}
            state["status"] = "blocked"
            write_json(task / "state.json", state)

    def hook(self, payload):
        if not isinstance(payload, dict):
            return {}
        event, session = payload.get("hook_event_name"), payload.get("session_id")
        if event != "Stop" or not isinstance(session, str) or not ID.fullmatch(session):
            return {}
        if not isinstance(payload.get("cwd"), str) or Path(payload["cwd"]).resolve() != self.repo:
            return {}
        if not self.binding_path(session).is_file():
            return {}
        task = None
        try:
            found = self.locate(session)
            if not found:
                return {}
            _, task, spec = found
            with self.lock(task):
                state, current, missing = self.inspect(task, spec)
                if state.get("status") == "complete" and not state.get("external_block"):
                    return {}
                with (task / "events.jsonl").open("a") as log:
                    log.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "event": event,
                        "session_id": session, "turn_id": payload.get("turn_id"),
                        "stop_hook_active": payload.get("stop_hook_active", False)}, ensure_ascii=False) + "\n")
                if state.get("external_block"):
                    return {"systemMessage": f"[个人试点] 未完成：{state['external_block']['reason']}；证据 {task / 'state.json'}"}
                if not missing:
                    state["status"] = "complete"
                    state.pop("continuation", None)
                    write_json(task / "state.json", state)
                    return {"systemMessage": f"[个人试点] 已登记任务 {spec['task_id']} 的记录满足门禁；不代表后续未登记工作已验收，内容变更后的必要复验仍由Agent判断。{task / 'state.json'}"}
                signature = digest([current, missing])
                prior = state.get("continuation", {})
                attempts = prior.get("attempts", 0) if prior.get("signature") == signature else 0
                state["continuation"] = {"signature": signature, "attempts": attempts + 1}
                state["status"] = "needs_attention" if attempts >= 2 else "pending"
                write_json(task / "state.json", state)
                if attempts >= 2:
                    return {"systemMessage": f"[个人试点] 未完成，重复缺项已停止自动续接：{'；'.join(missing)}。结果：{task / 'state.json'}"}
                command = shlex.join([sys.executable, str(BASE / "gate_adapter.py"), "verify", session])
                return {"decision": "block", "reason":
                    f"当前任务 {spec['task_id']} 尚未完成：{'；'.join(missing)}。继续处理这些已授权事项；"
                    f"命令检查通过正常工具执行：{command}。仅已登记的审查项需要核对原目标并用review命令关联依据。"
                    f"如确有外部阻塞，用block命令记录原因和证据后报告部分完成。任务定义：{task / 'manifest.json'}"}
        except BlockingIOError:
            return {"systemMessage": "[个人试点] 验证仍在执行，未判定完成；不重复启动验证。"}
        except Exception as exc:
            # A previously recorded completion must not survive a broken definition or hook.
            binding = read_json(self.binding_path(session), {})
            if binding.get("session_id") == session and binding.get("repo") == str(self.repo):
                failed = self.task_path(session, binding.get("task_id", ""))
                if failed.is_dir():
                    try:
                        with self.lock(failed):
                            state = read_json(failed / "state.json", {})
                            state["status"] = "gate_error"
                            state["error"] = str(exc)
                            write_json(failed / "state.json", state)
                    except (OSError, TypeError):
                        pass
            return {"systemMessage": f"[个人试点] 门禁错误，未判定完成：{type(exc).__name__}: {exc}"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("hook")
    register = commands.add_parser("register")
    register.add_argument("manifest")
    for name in ("enable", "disable", "verify", "status", "deactivate", "resume", "block", "review"):
        sub = commands.add_parser(name)
        sub.add_argument("session")
        if name in ("review", "block"):
            sub.add_argument("--evidence", required=True)
            sub.add_argument("--note", required=True)
        if name == "review":
            sub.add_argument("--id", required=True)
    args = parser.parse_args()
    gate = Gate()
    if args.action == "hook":
        try:
            result = gate.hook(json.load(sys.stdin))
        except (ValueError, TypeError):
            result = {}
    elif args.action == "register":
        result = gate.register(json.loads(Path(args.manifest).read_text()))
    elif args.action == "verify":
        result = gate.verify(args.session)
    elif args.action == "review":
        result = gate.review(args.session, args.id, args.evidence, args.note)
    elif args.action == "status":
        binding = read_json(gate.binding_path(args.session), {})
        if binding and (not binding.get("enabled") or not binding.get("task_id")):
            print(json.dumps({"status": "not_registered" if binding["enabled"] else "disabled", **binding}, ensure_ascii=False))
            return
        found = gate.locate(args.session, enabled=False)
        if not found:
            result = {"status": "not_registered"}
        else:
            binding, task, spec = found
            state, _, missing = gate.inspect(task, spec)
            result = {"enabled": binding["enabled"], "recorded_status": state.get("status"), "missing": missing, "task": str(task)}
    else:
        result = gate.control(args.session, args.action, getattr(args, "note", ""), getattr(args, "evidence", ""))
    print(json.dumps(result or {}, ensure_ascii=False))


if __name__ == "__main__":
    main()
