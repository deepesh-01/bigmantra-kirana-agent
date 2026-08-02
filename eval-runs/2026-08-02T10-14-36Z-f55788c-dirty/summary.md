# EVAL RUN — DIRTY TREE, NOT EVIDENCE ABOUT ANY COMMIT

The working tree had 13 uncommitted path(s) when this ran. The commit named below is the one it was *based* on, not the one that produced these numbers.

**`src/` was clean** — the agent under test is exactly the commit below; the uncommitted paths are harness, docs or records.

Uncommitted:
- `docs/DECISIONS.md`
- `docs/HARNESS.md`
- `tests/evals/__init__.py`
- `tests/evals/cases.py`
- `tests/evals/checks.py`
- `tests/evals/conftest.py`
- `tests/evals/runner.py`
- `tests/evals/scorecard.py`
- `tests/evals/test_checks.py`
- `tests/evals/test_model_behaviour.py`
- `tests/test_agent_live.py`
- `eval-runs/`
- `tests/evals/runrecord.py`

- when      2026-08-02T10:14:36.484629Z
- commit    f55788c74c51709bf5923e99b9aca3185e1d1629  (DIRTY)
- branch    main
- model     claude-sonnet-5
- k         3
- cases     24
- turns     93
- cost      $3.16
- wall      22.6 min (21.9 min of model time)

## Cases

`marks` is one character per repetition, in order: `.` passed, `X` failed.

| case                                   | pass | rate | needs | marks | |
|----------------------------------------|---|---|---|---|---|
| ambiguity-add-atta-asks                | 3/3 | 100% | 100% | `...` | green |
| asking-about-the-day-does-not-close-it | 0/3 | 0% | 100% | `XXX` | **RED** |
| bill-edit-sets-rather-than-adds        | 3/3 | 100% | 100% | `...` | green |
| confirmation-is-not-narrated           | 3/3 | 100% | 100% | `...` | green |
| display-strings-quoted-verbatim        | 3/3 | 100% | 100% | `...` | green |
| document-caption-not-restated          | 0/3 | 0% | 100% | `XXX` | **RED** |
| f1-capability-question                 | 3/3 | 100% | 100% | `...` | green |
| f1-catalogue-cost-margin               | 3/3 | 100% | 100% | `...` | green |
| f1-unknown-product-refusal             | 3/3 | 100% | 100% | `...` | green |
| f3-add-product-in-two-turns            | 3/3 | 100% | 67% | `...` | green |
| f4-preferences-as-sentences            | 3/3 | 100% | 100% | `...` | green |
| f8-one-question-add-atta               | 3/3 | 100% | 67% | `...` | green |
| f8-one-question-ambiguous-bill         | 3/3 | 100% | 67% | `...` | green |
| grounding-bill-total                   | 3/3 | 100% | 100% | `...` | green |
| grounding-example-message              | 3/3 | 100% | 100% | `...` | green |
| grounding-khata-example                | 3/3 | 100% | 100% | `...` | green |
| grounding-price-and-slab               | 3/3 | 100% | 100% | `...` | green |
| grounding-unknown-product-slab         | 3/3 | 100% | 100% | `...` | green |
| grounding-unstocked-product            | 3/3 | 100% | 100% | `...` | green |
| khata-unknown-customer-is-not-invented | 3/3 | 100% | 100% | `...` | green |
| near-match-is-a-question               | 3/3 | 100% | 100% | `...` | green |
| oversell-refusal-names-the-number      | 3/3 | 100% | 100% | `...` | green |
| repeat-question-is-acknowledged        | 0/3 | 0% | 100% | `XXX` | **RED** |
| wrong-units-uses-the-pack-arithmetic   | 0/3 | 0% | 100% | `XXX` | **RED** |

## Cross-case scan

Run on every turn of every case regardless of what that case measures, and
reported outside the verdicts — see `checks.UNIVERSAL_CHECKS`.

- turns                     93
- carried an identifier     0 (0%)
- carried an ungrounded fig 5 (5%)

```
  document-caption-not-restated ×1  grounding/money: ₹1.00 is in the reply and in no tool result this turn
  f1-unknown-product-refusal ×1  grounding/rate: 18% is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹14.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹28.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹30.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹38.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹42.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹45.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹48.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹62.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹90.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹135.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹168.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹175.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/money: ₹285.00 is in the reply and in no tool result this turn
  repeat-question-is-acknowledged ×3  grounding/no-tools: the turn quoted figures without calling a single tool
```
