"""End-to-end smoke test on the bundled example course (no private course data needed).

Usage: python3 test_example_course.py [kit dir]

Installs a fresh vault from seeds/_example, runs one study session through the tracker CLI
and checks that the hard rules (gates) hold: no hint before the attempt window ends (S1),
no solution reveal before rung 3 (S6), wrong answers are named but not fixed, a correct answer
is accepted, an exam twist follows only a solved practice task (T1), the learner model
updates, and the vault passes its own health check.
"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

KIT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent).resolve()
fails = []


def expect(label, cond):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        fails.append(label)


with tempfile.TemporaryDirectory() as tmp:
    V = Path(tmp) / "vault"

    def st(*args):
        r = subprocess.run([sys.executable, str(KIT / "tracker.py"), "--vault", str(V), *args],
                           capture_output=True, text=True)
        if r.returncode != 0 and not r.stdout.strip():
            raise SystemExit(f"tracker {' '.join(args)} crashed:\n{r.stderr}")
        return json.loads(r.stdout)

    expect("init installs the example course",
           st("init", "--seed", str(KIT / "seeds/_example"), "--templates", str(KIT / "templates"))["ok"])
    vt = st("verify-tasks")
    expect("every bank task passes its own self-test",
           vt["ok"] and all(t["status"] == "pass" for t in vt["tasks"]))

    s = st("start")
    expect("start opens a session with a plan", s["ok"] and "plan" in s)

    task = st("next")
    expect("next serves a task with a statement and an answer format",
           task["ok"] and task["statement"] and task["parts"][0]["answer_format"])

    h = st("hint", "--level", "1", "--text", "see the pointer")
    expect("S1: no hint before the attempt window ends", not h["ok"] and h["rule"] == "S1")

    r = st("reveal")
    expect("S6: no solution before rung 3", not r["ok"] and r["rule"] == "S6")

    wrong = st("check", "--part", "a", "--answer", json.dumps({"value": -999}))
    expect("a wrong answer is rejected with the first differing item, not the fix",
           wrong["correct"] is False and "next_step" in wrong)

    # recompute the expected answer from the course's own generator (the tracker never shows it)
    sys.path.insert(0, str(KIT))
    import tracker as T  # noqa: E402
    T.load_course_generators(V / "system/generators")
    gen, lvl, seed = task["task_id"].split(":")[1:4]
    right = {"value": T.make_drill(gen, int(lvl[1:]), int(seed))["parts"][0]["check"]["expected"]}
    ok = st("check", "--part", "a", "--answer", json.dumps(right))
    expect("the correct answer is accepted", ok["correct"] is True and ok["task_solved"])

    lg = st("log", "--result", "solved")
    expect("log records the attempt", lg["ok"])
    expect("T1: no exam twist after a diagnostic task", not lg.get("twist_due"))

    task2 = st("next")
    gen, lvl, seed = task2["task_id"].split(":")[1:4]
    right2 = {"value": T.make_drill(gen, int(lvl[1:]), int(seed))["parts"][0]["check"]["expected"]}
    st("check", "--part", "a", "--answer", json.dumps(right2))
    lg2 = st("log", "--result", "solved")
    tw = st("twist") if lg2.get("twist_due") else {}
    expect("T1: a solved practice task gets the twist that varies it",
           (tw.get("twist") or {}).get("id") == "tw-ev-breakeven" and tw["for_task"] == task2["task_id"])

    end = st("end")
    expect("end updates the learner model", end["ok"] and end["model"])

    expect("doctor finds no problems", st("doctor")["problems"] == [])

print("ALL PASS" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
