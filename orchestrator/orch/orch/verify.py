"""Deterministic verification: acceptance commands through orch-worker, the change set and its hash."""
from __future__ import annotations

import fnmatch
import hashlib
import subprocess
import sys
from pathlib import Path

from . import util

WORKER = Path(__file__).resolve().parent.parent / "bin" / "orch-worker"


def changed_files(mount) -> list[str]:
    out = subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=mount, capture_output=True, text=True).stdout
    files = []
    for line in out.splitlines():
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        files.append(path.strip('"'))
    return sorted(files)


def untracked_files(mount) -> list[str]:
    out = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], cwd=mount,
                         capture_output=True, text=True).stdout
    return sorted(out.splitlines())


def diff_hash(mount) -> str:
    h = hashlib.sha256()
    h.update(subprocess.run(["git", "diff", "HEAD", "--binary"], cwd=mount, capture_output=True).stdout)
    for f in untracked_files(mount):
        h.update(b"\0" + f.encode() + b"\0")
        p = Path(mount) / f
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


def in_scope(path: str, globs) -> bool:
    for g in globs or []:
        g = g.rstrip("/")
        if fnmatch.fnmatch(path, g) or path == g or path.startswith(g.rstrip("*").rstrip("/") + "/"):
            return True
    return False


def out_of_scope(mount, globs) -> list[str]:
    return [f for f in changed_files(mount) if not in_scope(f, globs)]


def run_verify(task, n) -> dict:
    """Run each acceptance command from the mount root through orch-worker, so worker-written code
    runs under the same sandbox profile the implementer had."""
    c = util.contract(task)
    failures = []
    for cmd in c.get("acceptance") or []:
        p = subprocess.run([sys.executable, str(WORKER), "--mount", task.mount, "run", "--", "sh", "-c", cmd],
                           cwd=task.mount, capture_output=True, text=True)
        if p.returncode != 0:
            failures.append({"command": cmd, "exit": p.returncode,
                             "output": "\n".join((p.stdout + p.stderr).splitlines()[-60:])})
    oos = out_of_scope(task.mount, (c.get("scope") or {}).get("write"))
    if oos:
        failures.append({"command": "scope check", "exit": 1, "output": "outside scope.write: " + ", ".join(oos)})
    res = {"passed": not failures, "failures": failures, "files": changed_files(task.mount),
           "diff_hash": diff_hash(task.mount)}
    util.write_json(task.work / f"verify-{n}.json", res)
    return res
