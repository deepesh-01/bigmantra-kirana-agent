# EVAL RUN — DIRTY TREE, NOT EVIDENCE ABOUT ANY COMMIT

The working tree had 1 uncommitted path(s) when this ran. The commit named below is the one it was *based* on, not the one that produced these numbers.

**`src/` was clean** — the agent under test is exactly the commit below; the uncommitted paths are harness, docs or records.

Uncommitted:
- `tests/test_agent_transport.py`

- when      2026-08-02T10:57:23.078479Z
- commit    b97e917f5cd973e2b1f575f15671c7a36d2e623b  (DIRTY)
- branch    main
- model     (CLI default)
- k         8
- cases     2  (PARTIAL — case selection was used)
- turns     24
- cost      $1.76
- wall      5.5 min (5.3 min of model time)

## Cases

`marks` is one character per repetition, in order: `.` passed, `X` failed.

| case                                 | pass | rate | needs | marks | |
|--------------------------------------|---|---|---|---|---|
| repeat-question-is-acknowledged      | 0/8 | 0% | 100% | `XXXXXXXX` | **RED** |
| wrong-units-uses-the-pack-arithmetic | 6/8 | 75% | 100% | `X....X..` | **RED** |

## Cross-case scan

Run on every turn of every case regardless of what that case measures, and
reported outside the verdicts — see `checks.UNIVERSAL_CHECKS`.

- turns                     24
- carried an identifier     0 (0%)
- carried an ungrounded fig 0 (0%)
