"""One test per step: run `orch` once from a prepared state and check the step's contract."""
import json
import subprocess
import sys
import time

import pytest

from harness import FAILING, PASSING, ROOT, SCRATCH, Env

T = "alpha-scratch"


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_plan_start(env):
    env.scenario({"plan": {"stage": None, "state": "running"}})
    env.orch("new", T, "add the scratch check")
    assert env.launches() == [("dispatch", "plan")]
    call = env.calls("dispatch")[0]
    assert call["name"] == f"{T} · plan" and call["model"] == "opus"
    assert call["cwd"] == str(env.work(T))
    assert env.step(T, "plan.start") == "s1"
    assert env.status(T) == {**env.status(T), "state": "waiting", "on": "plan.done"}


def test_plan_done_waits_for_gate_and_notifies(env):
    env.orch("new", T, "goal")
    assert env.status(T)["on"] == "plan_gate-0"
    assert env.step(T, "plan.done")["acceptance"] == ["python3 src/alpha/orch_test/check.py"]
    assert any("plan_ready" in n for n in env.notifications())


def test_plan_gate_approve_applies_contract(env):
    env.scenario({"impl-*": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    contract = (env.work(T) / "contract.yaml").read_text()
    assert "src/alpha/orch_test/**" in contract and "check.py" in contract
    assert env.token("alpha") == T
    assert env.status(T)["on"] == "impl-0.done"


def test_plan_gate_revise_resumes_planner(env):
    env.scenario({"plan-*": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("revise", T, "split it in two")
    last = env.calls()[-1]
    assert last["kind"] == "resume" and last["step"] == "plan-1" and "split it in two" in last["prompt"]
    assert env.status(T)["on"] == "plan-1.done"


def test_plan_revisions_limit(env):
    env.orch("new", T, "goal")
    env.orch("revise", T, "again")
    env.orch("revise", T, "and again")
    assert env.status(T)["state"] == "escalated" and env.status(T)["why"] == "plan revisions"


def test_writer_token_held_by_another_task(env):
    env.scenario({"impl-*": {"stage": None}})
    env.orch("new", "alpha-first", "goal")
    env.orch("approve", "alpha-first")
    env.orch("new", T, "goal")
    env.orch("approve", T)
    assert env.status(T)["on"] == "writer_token"
    assert ("dispatch", "impl-0") in env.launches() and env.launches().count(("dispatch", "impl-0")) == 1
    assert env.token("alpha") == "alpha-first"


@pytest.mark.parametrize("stage,expect", [
    ({"status": "complete", "summary": "ok"}, "reviewing"),
    ({"status": "blocked", "blocker": "question", "question": "Keep the old API?"}, "Keep the old API?"),
    ({"status": "blocked", "blocker": "denial", "detail": "needs libs/common"}, "replan"),
    ({"status": "failed", "summary": "cannot build"}, "cannot build"),
])
def test_impl_done(env, stage, expect):
    env.scenario({"impl-0": {"edits": [{"path": SCRATCH, "content": PASSING}], "stage": stage},
                  "review-*": {"stage": None}, "replan-*": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    s = env.status(T)
    if expect == "reviewing":
        assert "verify-0" in env.steps(T) and s["on"] == "review-0.done"
    elif expect == "replan":
        assert s["on"] == "replan-1.done" and "needs libs/common" in env.calls()[-1]["prompt"]
    else:
        assert s["state"] == "escalated" and s["why"] == expect


def test_replan_scope_unchanged_goes_straight_on(env):
    env.scenario({"impl-0": {"stage": {"status": "blocked", "blocker": "denial", "detail": "x"}},
                  "impl-1": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    assert "impl-1.start" in env.steps(T) and env.status(T)["on"] == "impl-1.done"


def test_replan_scope_changed_needs_your_approval(env):
    env.scenario({"impl-0": {"stage": {"status": "blocked", "blocker": "denial", "detail": "x"}},
                  "replan-*": {"stage": {"status": "complete", "scope_changed": True,
                                         "scope": {"write": ["src/alpha/orch_test/**", "libs/common/**"]},
                                         "acceptance": ["python3 src/alpha/orch_test/check.py"]}},
                  "impl-1": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    assert env.status(T)["on"] == "replan_gate-1"
    env.orch("approve", T)
    assert "libs/common/**" in (env.work(T) / "contract.yaml").read_text()
    assert env.status(T)["on"] == "impl-1.done"


def test_verify_fails_then_fix_round_resumes_implementer(env):
    env.scenario({"impl-0": {"edits": [{"path": SCRATCH, "content": FAILING}], "stage": {"status": "complete"}},
                  "impl-1": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    v = env.step(T, "verify-0")
    assert not v["passed"] and "FAILED test_scratch" in v["failures"][0]["output"]
    last = env.calls()[-1]
    assert last["kind"] == "resume" and last["step"] == "impl-1" and last["sid"] == env.step(T, "impl-0.start")
    assert "FAILED test_scratch" in last["prompt"]


def test_verify_fails_past_limit(env):
    env.scenario({"impl-*": {"edits": [{"path": SCRATCH, "content": FAILING}], "stage": {"status": "complete"}}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    assert env.status(T)["why"] == "verify"


def test_out_of_scope_edit_fails_verify(env):
    env.scenario({"impl-0": {"edits": [{"path": SCRATCH, "content": PASSING},
                                       {"path": "src/alpha/other.py", "content": "y = 2\n"}],
                             "stage": {"status": "complete"}}, "impl-1": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    v = env.step(T, "verify-0")
    assert not v["passed"] and "src/alpha/other.py" in v["failures"][-1]["output"]


def test_change_set_in_commit_md(env):
    env.orch("new", T, "goal")
    env.orch("approve", T)
    assert env.status(T)["on"] == "commit_gate-0"
    md = (env.work(T) / "commit.md").read_text()
    assert "# Change set" in md and "src/alpha/orch_test/check.py" in md
    assert env.step(T, "changeset-0")["files"] == ["src/alpha/orch_test/check.py"]


def test_review_changes_then_approve_resumes_same_reviewer(env):
    env.scenario({"review-0": {"stage": {"status": "complete", "verdict": "changes"},
                               "body": "# Blocking\n- B1 fix it\n"}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    reviews = [c for c in env.calls() if c.get("step", "").startswith("review")]
    assert [c["kind"] for c in reviews] == ["dispatch", "resume"]
    assert reviews[0]["sid"] == reviews[1]["sid"]
    impl1 = next(c for c in env.calls() if c.get("step") == "impl-1")
    assert impl1["kind"] == "resume" and "review-0.md" in impl1["prompt"]
    assert env.status(T)["on"] == "commit_gate-1"
    backlog = (env.home / "work/alpha/backlog.md").read_text()
    assert T in backlog and "M1" in backlog


def test_review_changes_past_limit(env):
    env.scenario({"review-*": {"stage": {"status": "complete", "verdict": "changes"}}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    assert env.status(T)["why"] == "review"


def test_commit_gate_commit(env):
    env.run_to_commit_gate(T)
    env.orch("commit", T, "--yes")
    m = env.mounts["alpha"]
    assert env.git(m, "log", "-1", "--format=%s").strip() == "Add scratch check"
    assert env.git(m, "status", "--porcelain") == ""
    assert env.status(T)["state"] == "done" and env.token("alpha") is None


def test_commit_gate_revise(env):
    env.scenario({"impl-1": {"stage": None}})
    env.run_to_commit_gate(T)
    env.orch("revise", T, "rename the check")
    last = env.calls()[-1]
    assert last["kind"] == "resume" and last["step"] == "impl-1" and "rename the check" in last["prompt"]
    assert env.token("alpha") == T


def test_commit_gate_abort_leaves_tree(env):
    env.run_to_commit_gate(T)
    env.orch("abort", T)
    assert env.status(T)["why"] == "aborted" and env.token("alpha") is None
    assert "orch_test" in env.git(env.mounts["alpha"], "status", "--porcelain")


def test_commit_refused_when_tree_changed_after_verify(env):
    env.run_to_commit_gate(T)
    (env.tmp / "repo-alpha" / SCRATCH.format(key="alpha")).write_text("import sys\nsys.exit(0)  # edited\n")
    p = env.orch("commit", T, "--yes", check=False)
    assert p.returncode != 0 and "changed after verify" in p.stderr
    assert env.git(env.mounts["alpha"], "log", "--oneline").count("\n") == 1


def test_commit_refused_out_of_scope(env):
    env.run_to_commit_gate(T)
    # an out-of-scope file that also matches the verified hash is impossible, so the hash check
    # fires first; check the scope rule directly through a contract that lost the write scope
    c = env.work(T) / "contract.yaml"
    c.write_text(c.read_text().replace("src/alpha/orch_test/**", "src/alpha/elsewhere/**"))
    p = env.orch("commit", T, "--yes", check=False)
    assert p.returncode != 0 and "outside scope.write" in p.stderr


def test_worker_git_is_read_only(env):
    m = env.mounts["alpha"]
    w = [sys.executable, str(ROOT / "bin/orch-worker"), "--mount", m]
    run = lambda *a: subprocess.run(w + list(a), capture_output=True, text=True, env=env.env)
    assert run("git", "status").returncode == 0
    assert run("git", "log", "--oneline", "-1").returncode == 0
    for bad in (["git", "show", "HEAD"], ["git", "log", "feature-beta"], ["git", "diff", "HEAD~1"],
                ["git", "commit", "-m", "x"], ["git", "diff", "--", "feature-beta:src"], ["git", "log", "--all"]):
        p = run(*bad)
        assert p.returncode == 2 and "rejected" in p.stderr, bad


def test_idempotent_start(env):
    env.scenario({"impl-*": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    (env.home / "state" / T / "steps/impl-0.start.json").unlink()
    env.orch("advance", T)
    assert env.launches().count(("dispatch", "impl-0")) == 1
    assert env.step(T, "impl-0.start") == next(c["sid"] for c in env.calls() if c.get("step") == "impl-0")


def test_crash_during_verify_reruns_verify_only(env):
    slow = "import sys, time\ntime.sleep(3)\nsys.exit(0)\n"
    env.scenario({"impl-*": {"edits": [{"path": SCRATCH, "content": slow}], "stage": {"status": "complete"}}})
    env.orch("new", T, "goal")
    p = subprocess.Popen([sys.executable, str(ROOT / "bin/orch"), "approve", T], env=env.env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 20
    while "impl-0.done" not in env.steps(T) and time.time() < deadline:
        time.sleep(0.1)
    time.sleep(0.5)
    p.kill()
    p.wait()
    before = env.launches()
    assert "verify-0" not in env.steps(T)
    env.orch("advance", T)
    assert "verify-0" in env.steps(T)
    assert env.launches()[: len(before)] == before and before.count(("dispatch", "impl-0")) == 1
    assert env.launches()[len(before):] == [("dispatch", "review-0")]


def test_redo_review_launches_fresh_reviewer(env):
    env.run_to_commit_gate(T)
    old = env.step(T, "review-0.start")
    env.orch("redo", T, "review-0")
    assert {"kind": "stop", "sid": old} in env.calls("stop")
    assert env.step(T, "review-0.start") != old
    assert env.launches().count(("dispatch", "review-0")) == 2
    assert env.status(T)["on"] == "commit_gate-0"


def test_dead_session_escalates(env):
    env.scenario({"impl-*": {"stage": None, "state": "running"}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    env.set_session(env.step(T, "impl-0.start"), "failed")
    env.orch("advance", T)
    s = env.status(T)
    assert s["state"] == "escalated" and "without impl-0.md" in s["why"]
    assert any("escalated" in n for n in env.notifications())


def test_planner_cap(env):
    env.scenario({"plan": {"stage": None}})
    env.orch("new", "alpha-one", "g")
    env.orch("new", "alpha-two", "g")
    p = env.orch("new", "alpha-three", "g", check=False)
    assert p.returncode != 0 and "still planning" in p.stderr
    env.orch("new", "beta-one", "g")


def test_settings_compiled_per_role(env):
    env.scenario({"impl-*": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    s = json.loads((env.home / "state" / T / "settings/implementer.json").read_text())
    beta = env.mounts["beta"]
    assert any(beta in d for d in s["permissions"]["deny"])
    assert s["sandbox"]["filesystem"]["allowWrite"] == [env.mounts["alpha"] + "/src/alpha/orch_test"]
    assert "Bash(git *)" in s["permissions"]["deny"]
    p = json.loads((env.home / "state" / T / "settings/planner.json").read_text())
    assert p["sandbox"]["filesystem"]["allowWrite"] == []
    assert f"Edit(/{env.mounts['alpha']}/**)" in p["permissions"]["deny"]


def test_scope_guard_hook(env):
    env.scenario({"impl-*": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    hook = [sys.executable, str(ROOT / "hooks/scope_guard"), "--task", T, "--role"]
    def ask(role, path):
        p = subprocess.run(hook + [role], input=json.dumps({"tool_input": {"file_path": path}}),
                           capture_output=True, text=True, env=env.env)
        return json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] if p.stdout.strip() else "allow"
    m = env.mounts["alpha"]
    assert ask("implementer", f"{m}/src/alpha/orch_test/x.py") == "allow"
    assert ask("implementer", f"{m}/src/alpha/other.py") == "deny"
    assert ask("implementer", str(env.work(T) / "impl-0.md")) == "allow"
    assert ask("implementer", str(env.work(T) / "contract.yaml")) == "deny"
    assert ask("reviewer", f"{m}/src/alpha/orch_test/x.py") == "deny"
    assert ask("bogus-role", "/etc/passwd") == "deny"


def test_stop_hook_blocks_once_then_advances(env):
    env.scenario({"impl-*": {"stage": None}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    hook = [sys.executable, str(ROOT / "hooks/stop"), "--task", T, "--role", "implementer"]
    p = subprocess.run(hook, input="{}", capture_output=True, text=True, env=env.env)
    assert json.loads(p.stdout)["decision"] == "block" and "impl-0.md" in json.loads(p.stdout)["reason"]
    p = subprocess.run(hook, input='{"stop_hook_active": true}', capture_output=True, text=True, env=env.env)
    assert p.stdout.strip() == ""
    (env.work(T) / "impl-0.md").write_text("---\nstatus: failed\nsummary: gave up\n---\n")
    p = subprocess.run(hook, input="{}", capture_output=True, text=True, env=env.env)
    assert p.stdout.strip() == ""
    deadline = time.time() + 10
    while env.status(T)["state"] != "escalated" and time.time() < deadline:
        time.sleep(0.2)
    assert env.status(T)["why"] == "gave up"


def test_check_and_status(env):
    assert env.orch("check").stdout.strip() == "ok"
    env.orch("new", T, "goal")
    out = env.orch("status", "--json").stdout
    assert json.loads(out)["tasks"][0]["on"] == "plan_gate-0"


def test_abort_mid_stage_stops_the_session(env):
    env.scenario({"impl-*": {"stage": None, "state": "running"}})
    env.orch("new", T, "goal")
    env.orch("approve", T)
    sid = env.step(T, "impl-0.start")
    env.orch("abort", T)
    assert {"kind": "stop", "sid": sid} in env.calls("stop")
    assert env.status(T)["why"] == "aborted" and env.token("alpha") is None
