"""orch: your commands. Each one writes a file (a task, a gate) and then advances."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import time
from pathlib import Path


from . import claude, util
from .durable import advance
from .pipeline import notify
from .verify import changed_files, diff_hash, out_of_scope

ID = re.compile(r"^[a-z0-9]+-[a-z0-9][a-z0-9-]*$")


def task_ids() -> list[str]:
    root = util.state_root()
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if (p / "task.json").exists())


def status_of(tid) -> dict:
    return util.read_json(util.task_state_dir(tid) / "status.json", {}) or {}


def waiting_on(tid) -> str:
    s = status_of(tid)
    return s.get("on", "") if s.get("state") == "waiting" else ""


def say(obj) -> None:
    print(json.dumps(obj, indent=1) if not isinstance(obj, str) else obj)


def confirm(question, yes) -> bool:
    if yes:
        return True
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def git(mount, *args) -> str:
    return subprocess.run(["git", *args], cwd=mount, capture_output=True, text=True).stdout


# --------------------------------------------------------------------------- commands

def cmd_new(a):
    tid = a.id
    if not ID.match(tid):
        raise SystemExit("task id must look like <key>-<slug>, e.g. alpha-cache-layer")
    key = util.key_of(tid)
    util.branch(key)
    d = util.task_state_dir(tid)
    if (d / "task.json").exists():
        raise SystemExit(f"task {tid} exists")
    cap = util.load_rules().limits.planners_per_branch
    planning = [t for t in task_ids() if util.key_of(t) == key and re.match(r"(re)?plan", waiting_on(t))]
    if len(planning) >= cap:
        raise SystemExit(f"{len(planning)} tasks on {key} are still planning (cap {cap}): {', '.join(planning)}")
    work = util.work_dir(tid)
    (work / "inputs").mkdir(parents=True, exist_ok=True)
    inputs = []
    for p in a.input or []:
        src = Path(p).expanduser()
        shutil.copy2(src, work / "inputs" / src.name)
        inputs.append(f"inputs/{src.name}")
    util.write_json(d / "task.json", {"id": tid, "branch": key, "goal": a.goal, "created": util.now()})
    util.write_contract(util.load_task(d), {"id": tid, "branch": key, "goal": a.goal, "inputs": inputs,
                                            "scope": {"read": [], "write": []}, "acceptance": []})
    say(advance(tid))


def _gate(tid, choice, text="", kinds=("plan_gate", "replan_gate", "commit_gate")):
    on = waiting_on(tid)
    if not on.startswith(kinds):
        raise SystemExit(f"{tid} is not waiting on a gate for '{choice}' (status: {status_of(tid)})")
    gates = util.task_state_dir(tid) / "gates"
    gates.mkdir(exist_ok=True)
    util.atomic_write(gates / f"{on}.{choice}", text)
    return on


def cmd_approve(a):
    _gate(a.id, "approve", kinds=("plan_gate", "replan_gate"))
    say(advance(a.id))


def cmd_revise(a):
    _gate(a.id, "revise", a.text, kinds=("plan_gate", "commit_gate"))
    say(advance(a.id))


def commit_message(task) -> str:
    msg = util.section(task.work / "commit.md", "Commit message")
    return msg or task.goal


def cmd_commit(a):
    tid = a.id
    on = waiting_on(tid)
    if not on.startswith("commit_gate-"):
        raise SystemExit(f"{tid} is not commit-ready (status: {status_of(tid)})")
    n = on.split("-", 1)[1]
    d = util.task_state_dir(tid)
    task = util.load_task(d)
    msg = commit_message(task)
    summary = msg.splitlines()[0].strip()
    head = git(task.mount, "log", "-1", "--format=%s").strip()
    already = head == summary and not changed_files(task.mount)
    if not already:
        verified = util.read_json(d / "steps" / f"verify-{n}.json")["result"]["diff_hash"]
        if diff_hash(task.mount) != verified:
            raise SystemExit("refused: the tree changed after verify; run `orch revise` or `orch redo`")
        oos = out_of_scope(task.mount, (util.contract(task).get("scope") or {}).get("write"))
        if oos:
            raise SystemExit("refused: changes outside scope.write: " + ", ".join(oos))
        print(git(task.mount, "status", "--short"))
        print(git(task.mount, "diff", "--stat", "HEAD"))
        print("---\n" + msg + "\n---")
        if not confirm(f"Commit {len(changed_files(task.mount))} files to {task.b['branch']}?", a.yes):
            raise SystemExit("not committed")
        subprocess.run(["git", "add", "-A"], cwd=task.mount, check=True)
        subprocess.run(["git", "commit", "-q", "-F", "-"], cwd=task.mount, input=msg + "\n", text=True, check=True)
    _gate(tid, "commit", kinds=("commit_gate",))
    say(advance(tid))
    advance_branch(task.branch)


def stop_live_stages(tid) -> list[str]:
    """Stop every stage session of a task that started and has no done step."""
    steps = util.task_state_dir(tid) / "steps"
    stopped = []
    for p in steps.glob("*.start.json"):
        name = p.name[: -len(".start.json")]
        if not (steps / f"{name}.done.json").exists():
            claude.stop(util.read_json(p)["result"])
            stopped.append(name)
    return stopped


def cmd_abort(a):
    tid = a.id
    stop_live_stages(tid)
    if waiting_on(tid).startswith("commit_gate-"):
        _gate(tid, "abort", kinds=("commit_gate",))
    else:
        gates = util.task_state_dir(tid) / "gates"
        gates.mkdir(exist_ok=True)
        util.atomic_write(gates / "abort", "")
    say(advance(tid))
    advance_branch(util.key_of(tid))


def advance_branch(key) -> None:
    """Advance tasks waiting for this mount's token, in approval order. The queue is a function of
    the state files, so it can't go stale."""
    waiting = []
    for t in task_ids():
        if util.key_of(t) == key and waiting_on(t) == "writer_token":
            ap = util.read_json(util.task_state_dir(t) / "steps" / "apply_plan.json", {}) or {}
            waiting.append((ap.get("seq", 0), t))
    for _, t in sorted(waiting):
        advance(t)


def cmd_advance(a):
    if a.all:
        for t in task_ids():
            if status_of(t).get("state") in ("done", "escalated"):
                continue
            advance(t)
        stall_check()
    elif a.branch:
        advance_branch(a.branch)
    elif a.id:
        say(advance(a.id))
    else:
        raise SystemExit("give a task id, --branch <key> or --all")


def stall_check() -> None:
    """Notify once when a stage has been running longer than stall_minutes."""
    mins = util.load_rules().limits.stall_minutes
    for t in task_ids():
        s = status_of(t)
        on = s.get("on", "")
        if s.get("state") != "waiting" or not on.endswith(".done"):
            continue
        start = util.read_json(util.task_state_dir(t) / "steps" / f"{on[:-5]}.start.json")
        if not start:
            continue
        age = (time.time_ns() - start["seq"]) / 6e10
        marker = util.task_state_dir(t) / "steps" / f".stall-{on}"
        if age > mins and not marker.exists():
            notify(util.load_task(util.task_state_dir(t)), f"{on} running for {int(age)} min")
            marker.touch()


def cmd_status(a):
    rows = []
    for t in task_ids():
        if a.key and util.key_of(t) != a.key:
            continue
        s = status_of(t)
        steps = [p.stem for p in (util.task_state_dir(t) / "steps").glob("*.json")]
        rounds = max([int(m.group(1)) for x in steps if (m := re.match(r"impl-(\d+)\.start$", x))], default=-1) + 1
        rows.append((t, s.get("state", "?"), s.get("on") or s.get("why") or str(s.get("result", "")), rounds))
    owners = {p.stem.split(".")[0]: p.read_text().strip() for p in util.locks_dir().glob("*.writer")} \
        if util.locks_dir().is_dir() else {}
    if a.json:
        say({"tasks": [dict(zip(("task", "state", "on", "impl_rounds"), r)) for r in rows], "tokens": owners})
        return
    print(f"{'task':28} {'state':10} {'waiting on / why':28} impl rounds")
    for r in rows:
        print(f"{r[0]:28} {r[1]:10} {r[2][:28]:28} {r[3]}")
    for k, o in owners.items():
        print(f"writer token {k}: {o}")


def cmd_redo(a):
    """Stop that step's session if it has one, delete its step file and every later one, advance."""
    d = util.task_state_dir(a.id)
    steps = d / "steps"
    target = [steps / f"{a.step}{suf}.json" for suf in ("", ".start", ".done")]
    found = [util.read_json(p) for p in target if p.exists()]
    if not found:
        raise SystemExit(f"no step {a.step} in {a.id}")
    start = util.read_json(steps / f"{a.step}.start.json")
    if start and start.get("result"):
        claude.stop(start["result"])
    seq = min(f["seq"] for f in found)
    task = util.load_task(d)
    for p in steps.glob("*.json"):
        rec = util.read_json(p)
        if rec and rec.get("seq", 0) >= seq:
            name = rec["step"]
            p.unlink()
            base = name.rsplit(".", 1)[0] if name.endswith((".start", ".done")) else name
            for f in (task.work / f"{base}.md", task.work / f"{base}.json"):
                f.unlink(missing_ok=True)
            for g in (d / "gates").glob(f"{name}.*") if (d / "gates").is_dir() else []:
                g.unlink()
    say(advance(a.id))


def cmd_check(a=None) -> list[str]:
    problems = []
    r = util.rules_dir()
    for f in ("limits.yaml", "stages.yaml", "commands.yaml", "branches.yaml", "profiles/base.yaml"):
        if not (r / f).exists():
            problems.append(f"missing rules/{f}")
    if problems:
        say(problems or "ok")
        return problems
    rules = util.load_rules()
    fields = {k: "x" for k in ("task", "role", "stage", "output", "goal", "feedback", "finding", "failures",
                               "review", "session_name", "session", "model", "settings", "role_prompt", "prompt",
                               "message", "branch")}
    for p in (r / "prompts").glob("*.md"):
        try:
            p.read_text().format(**fields)
        except (KeyError, IndexError, ValueError) as e:
            problems.append(f"prompts/{p.name}: placeholder {e}")
    for name, tmpl in rules.commands.items():
        if isinstance(tmpl, list):
            for arg in tmpl:
                if arg == "{add_dirs}":
                    continue
                try:
                    arg.format(**fields)
                except (KeyError, IndexError, ValueError) as e:
                    problems.append(f"commands.yaml {name}: placeholder {e}")
    for role, st in rules.stages.items():
        for f in (f"roles/{st['role_file']}", f"profiles/{st['profile']}.yaml"):
            if not (r / f).exists():
                problems.append(f"stages.yaml {role}: missing {f}")
    if a is not None:
        say(problems or "ok")
    return problems


def cmd_doctor(a):
    report = {"rules": cmd_check() or "ok"}
    claude_bin = util.load_rules().commands["agents"][0]
    report["claude"] = shutil.which(claude_bin) or f"{claude_bin} not on PATH"
    for k in util.load_rules().branches:
        b = util.branch(k)
        cur = git(b["mount"], "rev-parse", "--abbrev-ref", "HEAD").strip()
        report[f"mount {k}"] = "ok" if cur == b["branch"] else f"{b['mount']} is on '{cur or '?'}', expected {b['branch']}"
    timer = subprocess.run(["systemctl", "--user", "is-enabled", "orch-advance.timer"], capture_output=True, text=True) \
        if shutil.which("systemctl") else None
    report["timer"] = "enabled" if timer and timer.stdout.strip() == "enabled" else "not enabled (see systemd/)"
    say(report)


def cmd_push(a):
    b = util.branch(a.key)
    log = git(b["mount"], "log", "--oneline", "@{u}..HEAD")
    if not log.strip():
        say("nothing to push")
        return
    print(log)
    if confirm(f"Push {len(log.splitlines())} commits from {b['branch']}?", a.yes):
        subprocess.run(["git", "push"], cwd=b["mount"], check=True)


def main(argv=None):
    p = argparse.ArgumentParser(prog="orch")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("new"); s.add_argument("id"); s.add_argument("goal"); s.add_argument("--input", action="append")
    s.set_defaults(fn=cmd_new)
    s = sub.add_parser("approve"); s.add_argument("id"); s.set_defaults(fn=cmd_approve)
    s = sub.add_parser("revise"); s.add_argument("id"); s.add_argument("text"); s.set_defaults(fn=cmd_revise)
    s = sub.add_parser("commit"); s.add_argument("id"); s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_commit)
    s = sub.add_parser("abort"); s.add_argument("id"); s.set_defaults(fn=cmd_abort)
    s = sub.add_parser("advance"); s.add_argument("id", nargs="?"); s.add_argument("--branch"); s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_advance)
    s = sub.add_parser("status"); s.add_argument("key", nargs="?"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_status)
    s = sub.add_parser("redo"); s.add_argument("id"); s.add_argument("step"); s.set_defaults(fn=cmd_redo)
    s = sub.add_parser("check"); s.set_defaults(fn=cmd_check)
    s = sub.add_parser("doctor"); s.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("push"); s.add_argument("key"); s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_push)
    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
