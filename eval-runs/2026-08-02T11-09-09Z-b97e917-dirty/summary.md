# EVAL RUN — DIRTY TREE, NOT EVIDENCE ABOUT ANY COMMIT

The working tree had 10 uncommitted path(s) when this ran. The commit named below is the one it was *based* on, not the one that produced these numbers.

**`src/` was DIRTY TOO** — the agent under test was itself uncommitted, so these numbers describe a state that exists nowhere else.

Uncommitted:
- `eval-runs/index.md`
- `src/kirana/agent/prompt.py`
- `src/kirana/tools/documents.py`
- `src/kirana/tools/reporting.py`
- `tests/evals/cases.py`
- `tests/evals/checks.py`
- `tests/evals/test_checks.py`
- `tests/test_agent_transport.py`
- `tests/test_tools_reporting.py`
- `eval-runs/2026-08-02T10-57-23Z-b97e917-dirty/`

- when      2026-08-02T11:09:09.333372Z
- commit    b97e917f5cd973e2b1f575f15671c7a36d2e623b  (DIRTY)
- branch    main
- model     claude-sonnet-5
- k         8
- cases     2  (PARTIAL — case selection was used)
- turns     24
- cost      $0.85
- wall      5.7 min (5.5 min of model time)

## Cases

`marks` is one character per repetition, in order: `.` passed, `X` failed.

| case                                 | pass | rate | needs | marks | |
|--------------------------------------|---|---|---|---|---|
| repeat-question-is-acknowledged      | 8/8 | 100% | 100% | `........` | green |
| wrong-units-uses-the-pack-arithmetic | 1/8 | 12% | 100% | `XXXXXX.X` | **RED** |

## Cross-case scan

Run on every turn of every case regardless of what that case measures, and
reported outside the verdicts — see `checks.UNIVERSAL_CHECKS`.

- turns                     24
- carried an identifier     0 (0%)
- carried an ungrounded fig 1 (4%)

```
  wrong-units-uses-the-pack-arithmetic ×1  grounding/money: ₹7.14 is in the reply and in no tool result this turn
```
