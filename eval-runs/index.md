# Eval run index

One line per run, appended. `dirty` means the working tree had uncommitted
changes, so the run says nothing about the commit named beside it.

| when | commit | | model | k | cases | green | turns | leaks | ungrounded | $ | min |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 2026-08-02 09:47 | `f55788c` | **dirty** | claude-sonnet-5 | 3 | 24 | 15/24 | 93 | 0 | 3 | 3.35 | 22.5 |
| 2026-08-02 10:14 | `f55788c` | **dirty** | claude-sonnet-5 | 3 | 24 | 20/24 | 93 | 0 | 5 | 3.16 | 22.6 |
| 2026-08-02 10:57 | `b97e917` | **dirty** | default | 8 | 2 | 0/2 | 24 | 0 | 0 | 1.76 | 5.5 |
| 2026-08-02 11:09 | `b97e917` | **dirty** | claude-sonnet-5 | 8 | 2 | 1/2 | 24 | 0 | 1 | 0.85 | 5.7 |
| 2026-08-02 11:16 | `b97e917` | **dirty** | claude-sonnet-5 | 8 | 2 | 0/2 | 24 | 0 | 1 | 0.90 | 5.4 |
