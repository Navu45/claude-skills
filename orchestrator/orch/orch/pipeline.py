"""The pipeline: the v2 state diagram written as control flow, plus the side-effect steps it calls."""
from __future__ import annotations

import datetime as dt
import os
import subprocess
from pathlib import Path

from . import claude, util
from .durable import Escalate
from .verify import changed_files, run_verify


def run_stage(cp, task, role, name, resume=None, prompt=None, **fill):
    """A Claude stage is two steps, start and done, so a crash between launching a session and
    its finish never launches twice."""
    sid = cp.step(f"{name}.start", claude.start, task, role, name, resume, prompt, fill)
    return cp.wait(f"{name}.done", lambda: claude.result(task, name, sid))


def task_pipeline(cp, task, rules):
    lim = rules.limits
    if (cp.dir / "gates" / "abort").exists():
        release_token(task)
        raise Escalate("aborted")

    # Plan, then your gate. Revise resumes the same planner.
    plan = run_stage(cp, task, "planner", "plan")
    for r in range(lim.plan_revisions + 1):
        cp.step(f"notify-plan-{r}", notify, task, "plan_ready")
        g = cp.gate(f"plan_gate-{r}", "approve", "revise")
        if g["choice"] == "approve":
            break
        if r == lim.plan_revisions:
            raise Escalate("plan revisions")
        plan = run_stage(cp, task, "planner", f"plan-{r+1}",
                         resume=plan["session"], prompt="your_feedback", feedback=g["text"])
    cp.step("apply_plan", apply_plan, task, plan)              # scope and acceptance into the contract

    cp.wait("writer_token", lambda: take_token(task) or None)  # one writer per mount

    n = fixes = reviews = replans = 0
    rev_session = None
    impl = run_stage(cp, task, "implementer", "impl-0")
    while True:
        if impl["status"] == "blocked" and impl.get("blocker") == "denial":
            replans += 1
            if replans > lim.replans:
                raise Escalate("replans")
            plan = run_stage(cp, task, "planner", f"replan-{replans}",
                             resume=plan["session"], prompt="replan", finding=impl.get("detail", ""))
            if plan.get("scope_changed"):
                cp.gate(f"replan_gate-{replans}", "approve")
                cp.step(f"apply_plan-{replans}", apply_plan, task, plan)
            n += 1
            impl = run_stage(cp, task, "implementer", f"impl-{n}")
            continue
        if impl["status"] != "complete":
            raise Escalate(impl.get("question") or impl.get("summary") or impl["status"])

        v = cp.step(f"verify-{n}", run_verify, task, n)
        if not v["passed"]:
            fixes += 1
            if fixes > lim.fix_rounds:
                raise Escalate("verify")
            n += 1
            impl = run_stage(cp, task, "implementer", f"impl-{n}",
                             resume=impl["session"], prompt="fix_round", failures=v)
            continue

        rev = run_stage(cp, task, "reviewer", f"review-{n}",
                        resume=rev_session, prompt="re_review" if rev_session else None)
        rev_session = rev["session"]                            # later reviews resume the first reviewer
        if rev.get("verdict") != "approve":
            reviews += 1
            if reviews > lim.review_rounds:
                raise Escalate("review")
            n += 1
            impl = run_stage(cp, task, "implementer", f"impl-{n}",
                             resume=impl["session"], prompt="review_feedback", review=f"review-{n-1}.md")
            continue

        cp.step(f"changeset-{n}", write_changeset, task)
        cp.step(f"backlog-{n}", append_backlog, task, f"review-{n}.md")
        cp.step(f"notify-{n}", notify, task, "commit_ready")
        g = cp.gate(f"commit_gate-{n}", "commit", "revise", "abort")
        if g["choice"] == "revise":
            n += 1
            impl = run_stage(cp, task, "implementer", f"impl-{n}",
                             resume=impl["session"], prompt="your_feedback", feedback=g["text"])
            continue
        cp.step("release_token", release_token, task)
        if g["choice"] == "commit":
            return "done"
        raise Escalate("aborted")


# --------------------------------------------------------------------------- side-effect steps

def apply_plan(task, plan) -> dict:
    """Copy the approved plan's scope and acceptance into the contract (read-only to sessions)."""
    c = util.contract(task)
    c["scope"] = plan.get("scope") or {"read": [], "write": []}
    c["acceptance"] = plan.get("acceptance") or []
    c["kind"] = plan.get("kind", "change")
    util.write_contract(task, c)
    return {"scope": c["scope"], "acceptance": c["acceptance"]}


def token_path(task) -> Path:
    return util.locks_dir() / f"{task.branch}.writer"


def take_token(task) -> bool:
    """Exclusive create of the writer token. Idempotent: True if this task already holds it."""
    p = token_path(task)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return p.read_text().strip() == task.id
    with os.fdopen(fd, "w") as f:
        f.write(task.id + "\n")
    return True


def release_token(task) -> bool:
    """Unlink the token only when this task owns it."""
    p = token_path(task)
    try:
        if p.read_text().strip() == task.id:
            p.unlink()
    except FileNotFoundError:
        pass
    return True


def write_changeset(task) -> dict:
    """Append the actual change set to the reviewer's commit.md, from git, not from a model."""
    mount = task.mount
    status = subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=mount, capture_output=True, text=True).stdout
    stat = subprocess.run(["git", "diff", "--stat", "HEAD"], cwd=mount, capture_output=True, text=True).stdout
    files = changed_files(mount)
    path = task.work / "commit.md"
    text = path.read_text() if path.exists() else "# Commit message\n" + task.goal + "\n"
    text = text.rstrip() + "\n\n# Change set\n\n```\n" + status + "\n" + stat + "```\n"
    util.atomic_write(path, text)
    return {"files": files}


def append_backlog(task, review_file) -> bool:
    major = util.section(task.work / review_file, "Major")
    nit = util.section(task.work / review_file, "Nit")
    lines = [ln for ln in (major + "\n" + nit).splitlines() if ln.strip().startswith("-") and "none" not in ln.lower()]
    if lines:
        path = util.home() / "work" / task.branch / "backlog.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(f"\n## {task.id} · {dt.date.today().isoformat()}\n" + "\n".join(lines) + "\n")
    return True


def notify(task, message) -> bool:
    tmpl = util.load_rules().commands.get("notify")
    if tmpl:
        argv = [a.format(task=task.id, message=message, branch=task.branch) for a in tmpl]
        subprocess.run(argv, capture_output=True)
    return True
