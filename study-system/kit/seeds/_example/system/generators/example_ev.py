"""Course generators for the example course (a template for new courses, kit 0.5.0).

The tracker loads every *.py in <vault>/system/generators/ and injects itself as `tk`.
A generator is fn(rng, lvl, data=None, vary=None) -> dict(statement, fmt, check, solution, data):
  - statement and solution in LaTeX math ($...$);
  - check: a check type the tracker knows (scalar, vector, choice, bool, ...) or one from CHECKS below;
  - the expected answer is computed here, never typed in.
DRILL_PRIOR gives the prior difficulty (1-5) at levels 1, 2, 3. Names must not clash with built-in generators.
"""


def g_ev_trade(rng, lvl, data=None, vary=None):
    p = data["p"] if data else rng.choice([0.4, 0.45, 0.5, 0.55, 0.6] if lvl > 1 else [0.5, 0.6])
    w = data["w"] if data else rng.choice([1, 1.5, 2, 3] if lvl > 1 else [1, 2])
    c = data["c"] if data else (rng.choice([0.05, 0.1, 0.15]) if lvl > 1 else 0.0)
    e = p * w - (1 - p) * 1 - c
    return dict(statement=(f"A trade wins ${tk.tex_num(w)}R$ with probability ${tk.tex_num(p)}$ and otherwise loses $1R$; "
                           f"costs are ${tk.tex_num(c)}R$ per trade. What is the expected value per trade, in $R$?"),
                fmt="scalar", check={"type": "scalar", "expected": e, "tol": 1e-3},
                solution=(f"$E = p\\,W - (1 - p) - c = {tk.tex_num(p)} \\cdot {tk.tex_num(w)} - {tk.tex_num(1 - p)} - "
                          f"{tk.tex_num(c)} = {tk.tex_num(e)}\\,R$."),
                data={"p": p, "w": w, "c": c})


def g_breakeven(rng, lvl, data=None, vary=None):
    w = data["w"] if data else rng.choice([1, 1.5, 2, 3])
    c = data["c"] if data else (rng.choice([0.05, 0.1, 0.2]) if lvl > 1 else 0.0)
    pb = (1 + c) / (w + 1)
    return dict(statement=(f"A trade wins ${tk.tex_num(w)}R$ or loses $1R$, with costs ${tk.tex_num(c)}R$. "
                           "Above which win rate is it worth taking? Answer in percent."),
                fmt="percent", check={"type": "percent", "expected": 100 * pb, "tol": 0.1},
                solution=(f"Break-even when $p\\,W - (1 - p) - c = 0$: $p^* = \\frac{{1 + c}}{{W + 1}} = "
                          f"{tk.tex_num(100 * pb)}\\%$."),
                data={"w": w, "c": c})


def check_percent(chk, ans):
    """A course-specific check type: '55%', '55', 55 or 0.55 all mean 55 percent."""
    x = str(ans["value"]).strip().rstrip("%")
    a = float(x)
    if a <= 1 and chk["expected"] > 1:
        a *= 100
    ok = abs(a - chk["expected"]) <= chk.get("tol", 0.1)
    return {"correct": ok, "detail": "matches" if ok else "value differs"}


GENERATORS = {"ev-trade": g_ev_trade, "breakeven": g_breakeven}
DRILL_PRIOR = {"ev-trade": (1.5, 2, 2.5), "breakeven": (2, 2.5, 3)}
ANSWER_FORMATS = {"percent": '{"value": "55%"}  (a percentage)'}
CHECKS = {"percent": check_percent}
