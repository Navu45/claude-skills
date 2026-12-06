"""Test harness: a temp ORCH_HOME with small limits, two real git mounts, and a PATH that starts
with tests/bin, where the fake `claude` lives. Tests touch only what a user or a hook touches:
the CLI, rules/, state/, work/, the mounts and the binaries on PATH."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
ORCH = ROOT / "bin" / "orch"

PASSING = "import sys\nsys.exit(0)\n"
FAILING = "import sys\nprint('FAILED test_scratch')\nsys.exit(1)\n"
SCRATCH = "src/{key}/orch_test/check.py"

DEFAULT = {
    "steps": {
        "plan": {"stage": {"status": "complete", "summary": "plan the scratch change", "kind": "change",
                           "scope": {"read": ["src/{key}/**"], "write": ["src/{key}/orch_test/**"]},
                           "acceptance": ["python3 src/{key}/orch_test/check.py"]}},
        "plan-*": {"stage": {"status": "complete", "summary": "revised plan",
                             "scope": {"read": ["src/{key}/**"], "write": ["src/{key}/orch_test/**"]},
                             "acceptance": ["python3 src/{key}/orch_test/check.py"]}},
        "replan-*": {"stage": {"status": "complete", "summary": "replan", "scope_changed": False,
                               "scope": {"read": ["src/{key}/**"], "write": ["src/{key}/orch_test/**"]},
                               "acceptance": ["python3 src/{key}/orch_test/check.py"]}},
        "impl-*": {"edits": [{"path": SCRATCH, "content": PASSING}], "stage": {"status": "complete", "summary": "done"}},
        "review-*": {"stage": {"status": "complete", "verdict": "approve", "summary": "looks right"},
                     "body": "# Blocking\nnone\n# Major\n- M1 `check.py:1` - name the test\n# Nit\nnone\n",
                     "commit_md": "# Commit message\nAdd scratch check\n\nBody.\n"},
    }
}


def fill(obj, key):
    if isinstance(obj, str):
        return obj.replace("{key}", key)
    if isinstance(obj, list):
        return [fill(x, key) for x in obj]
    if isinstance(obj, dict):
        return {k: fill(v, key) for k, v in obj.items()}
    return obj


def merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) and k != "stage" else v
    return out


class Env:
    def __init__(self, tmp: Path, limits=None):
        self.tmp = tmp
        self.home = tmp / "orchestra"
        self.fake = tmp / "fake"
        self.fake.mkdir(parents=True)
        shutil.copytree(ROOT / "rules", self.home / "rules")
        lim = yaml.safe_load((self.home / "rules/limits.yaml").read_text())
        lim.update({"plan_revisions": 1, "replans": 1, "fix_rounds": 1, "review_rounds": 1,
                    "planners_per_branch": 2, "stall_minutes": 30})
        lim.update(limits or {})
        (self.home / "rules/limits.yaml").write_text(yaml.safe_dump(lim))
        self.mounts = {}
        branches = {}
        for key in ("alpha", "beta"):
            m = tmp / f"repo-{key}"
            m.mkdir()
            (m / f"src/{key}").mkdir(parents=True)
            (m / f"src/{key}/__init__.py").write_text("")
            (m / "libs/common").mkdir(parents=True)
            (m / "libs/common/util.py").write_text("X = 1\n")
            self.git(m, "init", "-q", "-b", f"feature-{key}")
            self.git(m, "add", "-A")
            self.git(m, "commit", "-q", "-m", "init")
            self.mounts[key] = str(m)
            branches[key] = {"mount": str(m), "branch": f"feature-{key}", "subpath": f"src/{key}", "deps": ["libs/common"]}
        (self.home / "rules/branches.yaml").write_text(yaml.safe_dump(branches))
        cmds = yaml.safe_load((self.home / "rules/commands.yaml").read_text())
        cmds["notify"] = [str(ROOT / "tests/bin/notify"), "{task}", "{message}"]
        (self.home / "rules/commands.yaml").write_text(yaml.safe_dump(cmds))
        self.env = dict(os.environ, ORCH_HOME=str(self.home), FAKE_DIR=str(self.fake),
                        FAKE_MOUNTS=json.dumps(self.mounts), PATH=f"{ROOT / 'tests/bin'}:{ROOT / 'bin'}:{os.environ['PATH']}",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        self.scenario({})

    @staticmethod
    def git(mount, *args):
        return subprocess.run(["git", *args], cwd=mount, capture_output=True, text=True,
                              env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")).stdout

    def scenario(self, steps: dict, key="alpha"):
        sc = {"steps": merge(DEFAULT["steps"], steps)}
        (self.fake / "scenario.yaml").write_text(yaml.safe_dump(fill(sc, key)))

    def orch(self, *args, check=True, timeout=60):
        p = subprocess.run([sys.executable, str(ORCH), *args], env=self.env, capture_output=True, text=True,
                           timeout=timeout)
        if check and p.returncode != 0:
            raise AssertionError(f"orch {' '.join(args)} failed ({p.returncode}):\n{p.stdout}\n{p.stderr}")
        return p

    def calls(self, kind=None):
        f = self.fake / "calls.jsonl"
        recs = [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []
        return [r for r in recs if kind is None or r["kind"] == kind]

    def launches(self):
        return [(c["kind"], c["step"]) for c in self.calls() if c["kind"] in ("dispatch", "resume")]

    def status(self, task):
        return json.loads((self.home / "state" / task / "status.json").read_text())

    def steps(self, task):
        return sorted(p.stem for p in (self.home / "state" / task / "steps").glob("*.json"))

    def step(self, task, name):
        return json.loads((self.home / "state" / task / "steps" / f"{name}.json").read_text())["result"]

    def work(self, task):
        return self.home / "work" / task.split("-", 1)[0] / task

    def token(self, key):
        p = self.home / "state/locks" / f"{key}.writer"
        return p.read_text().strip() if p.exists() else None

    def sessions(self):
        p = self.fake / "sessions.json"
        return json.loads(p.read_text()) if p.exists() else []

    def set_session(self, sid, state):
        s = self.sessions()
        for a in s:
            if a["id"] == sid:
                a["state"] = state
        (self.fake / "sessions.json").write_text(json.dumps(s))

    def notifications(self):
        p = self.fake / "notify.log"
        return p.read_text().splitlines() if p.exists() else []

    def run_to_commit_gate(self, task, goal="add the scratch check"):
        self.orch("new", task, goal)
        self.orch("approve", task)
        return self.status(task)
