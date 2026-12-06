"""The only module that knows the `claude` binary. Every call runs a template from commands.yaml,
so swapping the CLI for the Agent SDK later means replacing these four functions."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import yaml

from . import util

LIVE = {"running", "working", "waiting", "needs_input", "starting"}
DEAD = {"stopped", "failed"}


def _fill(template, fields) -> list[str]:
    argv = []
    for a in template:
        if a == "{add_dirs}":
            for d in fields["add_dirs"]:
                argv += [fields["add_dir_flag"], d]
        else:
            argv.append(a.format(**fields))
    return argv


def agents() -> list[dict]:
    cmd = util.load_rules().commands
    out = subprocess.run(cmd["agents"], capture_output=True, text=True)
    if out.returncode != 0:
        return []
    try:
        data = json.loads(out.stdout or "[]")
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else data.get("agents", [])


def session_name(task, name) -> str:
    return f"{task.id} · {name}"


def _prompt(task, role, name, prompt, fill) -> str:
    rules = util.load_rules()
    tmpl = (rules.dir / "prompts" / f"{prompt or 'first'}.md").read_text()
    fields = {"task": task.id, "role": role, "stage": name, "output": f"{name}.md", "goal": task.goal,
              "feedback": "", "finding": "", "failures": "", "review": ""}
    for k, v in (fill or {}).items():
        fields[k] = v if isinstance(v, str) else json.dumps(v, indent=1)
    return tmpl.format(**fields).strip()


def start(task, role, name, resume, prompt, fill) -> str:
    """Name the session `<task> · <name>`. If a live session with that name already exists,
    return its id without launching: this is what makes a replayed start safe."""
    sname = session_name(task, name)
    for a in agents():
        if a.get("name") == sname and a.get("state") not in DEAD:
            return a["id"]
    rules = util.load_rules()
    stage = rules.stages[role]
    fields = {
        "session_name": sname, "session": resume or "", "model": stage["model"],
        "settings": str(settings(task, role)),
        "role_prompt": (rules.dir / "roles" / stage["role_file"]).read_text(),
        "prompt": _prompt(task, role, name, prompt, fill),
        "add_dirs": add_dirs(task), "add_dir_flag": rules.commands.get("add_dir_flag", "--add-dir"),
    }
    argv = _fill(rules.commands["resume" if resume else "dispatch"], fields)
    task.work.mkdir(parents=True, exist_ok=True)
    out = subprocess.run(argv, cwd=task.work, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"claude launch failed ({out.returncode}): {out.stderr.strip()[-500:]}")
    sid = out.stdout.strip().split()[-1] if out.stdout.strip() else ""
    if not sid:  # some versions print nothing: find the session by name
        sid = next((a["id"] for a in agents() if a.get("name") == sname), "")
    if not sid:
        raise RuntimeError(f"launched {sname} but found no session id")
    return sid


def result(task, name, sid):
    """The stage file's front matter plus the session id; failed if the session died without one;
    None while it is still running or waiting for input."""
    fm = util.front_matter(task.work / f"{name}.md")
    if fm and fm.get("status"):
        return {**fm, "session": sid}
    a = next((a for a in agents() if a.get("id") == sid), None)
    if a is not None and a.get("state") in LIVE:
        return None
    why = "session not found" if a is None else f"session {a.get('state')} without {name}.md"
    return {"status": "failed", "summary": why, "session": sid}


def stop(sid) -> None:
    subprocess.run(_fill(util.load_rules().commands["stop"], {"session": sid}), capture_output=True)


# --------------------------------------------------------------------------- settings

def add_dirs(task) -> list[str]:
    b = task.b
    dirs = [str(Path(b["mount"]) / b["subpath"])]
    dirs += [str(Path(b["mount"]) / d) for d in b.get("deps", [])]
    return dirs


def settings(task, role) -> Path:
    """Compile state/<task>/settings/<role>.json from the role profile, the branch entry and the
    contract: absolute paths, denies, sandbox and hooks. What a session may do is decided here and
    in the hooks, never in prompts."""
    rules = util.load_rules()
    prof = yaml.safe_load((rules.dir / "profiles" / f"{rules.stages[role]['profile']}.yaml").read_text())
    base = yaml.safe_load((rules.dir / "profiles" / "base.yaml").read_text())
    b, h = task.b, util.home()
    mount = Path(b["mount"])
    c = util.contract(task)
    write_scope = [str(mount / p.rstrip("*").rstrip("/")) for p in (c.get("scope") or {}).get("write", [])]

    others = [util.branch(k) for k in rules.branches if k != task.branch]
    deny_read = [o["mount"] for o in others if o["mount"] != b["mount"]]
    deny_read += [str(mount / o["subpath"]) for o in others if o["mount"] == b["mount"]]
    deny_read += [str(h / "work" / o["key"]) for o in others] + [str(util.state_root())]
    deny_read += [str(Path(p).expanduser()) for p in base.get("deny_read_home", [])]

    deny = list(base.get("deny", []))
    deny += [f"Read(/{p}/**)" for p in deny_read]
    deny += [f"Edit(/{task.work / 'contract.yaml'})", f"Write(/{task.work / 'contract.yaml'})"]
    if prof.get("read_only"):
        deny += [f"Edit(/{mount}/**)", f"Write(/{mount}/**)"]
    hooks_dir = Path(__file__).resolve().parent.parent / "hooks"
    hook = lambda name: {"type": "command", "command": f"{sys.executable} {hooks_dir / name} --task {task.id} --role {role}"}
    s = {
        "includeGitInstructions": False,
        "crossSessionInbound": "refuse",
        "env": {"ORCH_HOME": str(h), "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD": "1"},
        "permissions": {
            "defaultMode": base.get("default_mode", "dontAsk"),
            "additionalDirectories": add_dirs(task),
            "deny": deny,
            "allow": list(base.get("allow", [])) + list(prof.get("allow", [])),
        },
        "sandbox": {
            "enabled": base.get("sandbox", True), "failIfUnavailable": True, "allowUnsandboxedCommands": False,
            "filesystem": {"allowWrite": [] if prof.get("read_only") else write_scope,
                           "denyWrite": [str(task.work / "contract.yaml")], "denyRead": deny_read},
        },
        "hooks": {
            "PreToolUse": [{"matcher": "Edit|Write|MultiEdit|NotebookEdit", "hooks": [hook("scope_guard")]}],
            "Stop": [{"hooks": [hook("stop")]}],
        },
    }
    path = task.state / "settings" / f"{role}.json"
    util.write_json(path, s)
    return path
