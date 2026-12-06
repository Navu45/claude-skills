# Study system

**What it solves:** studying with a chat model drifts into long explanations, early answers and endless easy repeats. This skill turns Claude into a task-first study coach for a university course: real past-exam tasks, answers checked by code, help one small hint at a time, and a vault that maintains itself.

**How it works**

```mermaid
flowchart LR
    S[setting-up-course<br/>builds a verified task bank] --> L[study-ladder<br/>runs a session]
    L --> T[tracker.py<br/>checks answers, gates hints,<br/>updates the learner model]
    T --> L
    L --> V[(Vault: notes,<br/>logs, progress)]
    V --> M[maintaining-study-vault<br/>weekly check-up, upgrades]
    M --> L
```

- `setting-up-course` installs the vault and extracts exam tasks, keeping only those whose recomputed answer matches the official one.
- `study-ladder` serves the task the learner should solve about 3 times in 4, checks the answer with `tracker.py`, and gives hints one rung at a time; the tracker refuses a hint before the attempt window ends or a solution before rung 3.
- `maintaining-study-vault` files notes, turns repeated issues from the logs into playbook lessons, and upgrades the vault with a backup.

**Agents at once:** 1. One part runs at a time, in its own thread: sessions never overlap, and maintenance waits until no session is open.
