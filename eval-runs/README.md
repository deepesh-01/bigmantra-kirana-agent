# Eval runs

Every run of the model-behaviour suite writes a directory here. They are committed,
because they are the evidence behind every rate quoted in `docs/HARNESS.md` §10.

This exists because of a gap rather than a plan. Round 3 established, correctly, that
a single pass is not a verdict and that what the suite reports is a **pass rate** —
and then reported those rates into a document and threw the runs away. `F1: 8 leaks
in 39 turns → 1 in 74` was true when it was written. Nobody who was not there can
check it, and in six months nobody who *was* there will be able to either.

So: recording is the default, not a flag. `KIRANA_EVAL_NO_RECORD=1` turns it off.

## Reading one

```
2026-08-02T18-30-00Z-f55788c/
  summary.md      the diffable artifact — read this one
  run.json        the machine record, including failing transcripts
  scorecard.txt   the terminal output, verbatim
```

`index.md` is one line per run, appended, newest last.

## Diffing two

```bash
diff -u eval-runs/<older>/summary.md eval-runs/<newer>/summary.md
```

`summary.md` is one line per case in a stable sort order, so the diff is the cases
that moved and nothing else. Each row carries `marks` — one character per repetition,
`.` passed and `X` failed — because `..X` and `.X.` are the same rate and a different
story when you are asking whether the third repetition is always the one that fails.

## The thing to check first

**Whether the tree was dirty.** A run against uncommitted code says nothing about the
commit it was based on, so a dirty run is named `…-<sha>-dirty`, its `summary.md`
opens with a line in capitals saying so and naming every uncommitted path, and
`run.json` carries `"evidence_about_this_commit": false`. Three places, because only
one of them will be read.

Dirty runs are still worth keeping — an A/B arm is measured by patching, running and
reverting, which is how the schema-example cause was found in round 3 (D205). They
just must never be quoted as *"at f55788c, X"*.

## Why the transcripts are asymmetric

A failing repetition keeps every reply. A passing one keeps the reply's length and a
twelve-character hash and drops the text.

The hash answers the only question a passing reply gets asked later — *"did the model
say the same thing as last time"* — and costs twelve characters. Findings and
cross-case scan hits are kept for every step regardless of outcome, because a scan hit
on a passing turn is the larger sample of F1 and that is the entire argument for
having the scan.

**Measured, not estimated.** The first two records are 82 KB and 94 KB, with
`run.json` about 90% of each; `summary.md` is 4–5 KB and `scorecard.txt` 8–10 KB. Two
k=3 runs over 24 cases come to 196 KB. Keeping every passing reply as well would
roughly double that. If this directory ever becomes the biggest thing in the
repository, prune old `run.json` files and keep the `summary.md` files — those are
what the comparisons are made from.

One thing `run.json` carries that it arguably need not: each case's full `measures`
prose, which is static, lives in `tests/evals/cases.py`, and is a large share of the
file. It is kept so that a record is readable on its own, without checking out the
commit it names. That is a deliberate trade and the place to look first if size
becomes a problem.

## What none of this can see

The suite drives `AgentRuntime`, not Telegram. Nothing in these records observes
message bubbles, typing indicators, inline keyboards, attachment timing or latency as
the owner experiences it. `caption_not_restated` comes closest and still only sees the
record the transport would caption *from*. For the rest there is
`session-logs/UX_FINDINGS_R*.md`, which is a human driving the real bot.
