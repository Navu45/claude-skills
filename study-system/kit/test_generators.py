"""Generator self-checks: every drill generator against its own checker, over seeds and levels.

Usage: python3 test_generators.py <kit dir> [seeds]
Since 0.4.0 also: every twist follow-up built from the data of each task it applies to (same_data / vary)
passes its own check, and an answer that is off fails it.
"""
import json
import sys
from pathlib import Path

KIT = Path(sys.argv[1]).resolve()
N = int(sys.argv[2]) if len(sys.argv) > 2 else 40
sys.path.insert(0, str(KIT))
import tracker as T  # noqa: E402

fails, n = [], 0


def wrong_answer(ans):
    """A clearly wrong answer in the same format (to check that the checker can say no)."""
    a = json.loads(json.dumps(ans))
    if "R" in a:
        a["R"][0][0] = float(T.val(a["R"][0][0])) + 0.5
    elif "v" in a:
        a["v"][0] = float(T.val(a["v"][0])) + 0.5
    elif "value" in a and isinstance(a["value"], bool):
        a["value"] = not a["value"]
    elif "value" in a and isinstance(a["value"], str):
        a["value"] = "__none__"
    elif "value" in a:
        a["value"] = float(a["value"]) + 0.5
    elif "values" in a:
        a["values"] = [float(x) + 0.5 for x in a["values"]]
    elif "solutions" in a and a["solutions"] and isinstance(a["solutions"][0], dict):
        a["solutions"] = a["solutions"][:1]
        a["solutions"][0]["theta"] = float(a["solutions"][0]["theta"]) + 0.5
    elif "solutions" in a:
        a["solutions"] = [[float(x) + 0.5 for x in s] for s in a["solutions"]]
    elif "eta" in a:
        a["eta"], a["eps"] = 0.6, [0.8, 0, 0]
    return a


def check_drill(label, d):
    global n
    exp = T._self_answer(d)
    if exp is None:
        return
    n += 1
    r = T.check_part(d["parts"][0]["check"], exp)
    if r["correct"] is not True:
        fails.append(f"{label}: own answer rejected ({r['detail']})")
    r2 = T.check_part(d["parts"][0]["check"], wrong_answer(exp))
    if r2["correct"] is not False:
        fails.append(f"{label}: a wrong answer was accepted")
    json.dumps(d)  # data must be JSON-safe


for gen in T.GENERATORS:
    for lvl in (1, 2, 3):
        for seed in range(1, N + 1):
            try:
                check_drill(f"{gen} L{lvl} seed {seed}", T.make_drill(gen, lvl, seed))
            except Exception as e:  # noqa: BLE001
                fails.append(f"{gen} L{lvl} seed {seed}: {type(e).__name__}: {e}")

# twist follow-ups built from the source task's data (0.4.0)
seed_course = KIT / "seeds" / "robotics-1" / "tracker" / "course.json"
if seed_course.exists() and hasattr(T, "_twist_applies"):
    course = json.loads(seed_course.read_text())
    for c in course["concepts"]:
        for tw in c.get("twists", []):
            tk = tw.get("task") or {}
            if not tk.get("gen"):
                continue
            for src in tw.get("applies_to", []):
                if src not in T.GENERATORS:
                    continue
                for lvl in (1, 2, 3):
                    for seed in range(1, min(N, 15) + 1):
                        sd = T.make_drill(src, lvl, seed)
                        if not T._twist_applies(tw, sd["id"], sd.get("data")):
                            continue
                        data = sd.get("data") if tk.get("same_data") else None
                        try:
                            fd = T.make_drill(tk["gen"], tk.get("level", 2), seed + 1000, data=data, vary=tk.get("vary"))
                            check_drill(f"{tw['id']} after {src} L{lvl} seed {seed}", fd)
                            if tk.get("vary") and fd["parts"][0]["check"] == sd["parts"][0]["check"]:
                                fails.append(f"{tw['id']} after {src} seed {seed}: follow-up has the same answer as its source")
                        except Exception as e:  # noqa: BLE001
                            fails.append(f"{tw['id']} after {src} L{lvl} seed {seed}: {type(e).__name__}: {e}")

print(f"{n} generated tasks checked against their own answers and a wrong one")
print("ALL PASS" if not fails else f"{len(fails)} FAILED:\n" + "\n".join(fails[:40]))
sys.exit(1 if fails else 0)
