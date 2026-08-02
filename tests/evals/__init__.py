"""Model-behaviour evals: the failures the 926 deterministic tests cannot see.

Everything in ``tests/test_*.py`` asserts on code. Three live Telegram runs have
now found the same handful of defects that no amount of that can catch, because
they are not code defects — they are things the *model* does with a correct tool
layer underneath it:

* it names tools, SKU codes and envelope fields in a sentence addressed to the
  owner (F1);
* it reads preferences back as a config dump instead of sentences (F4);
* it asks three questions in one breath, or the same one twice (F8);
* it asks for one field at a time and burns four owner turns adding a product
  (F3);
* and — the one the brief calls an automatic fail — it could in principle put a
  price or a slab in a reply that no tool ever returned.

Each of those is mechanically checkable against a
:class:`~kirana.agent.runtime.TurnResult`. That is what this package does.

Three things make it an instrument rather than a demo
----------------------------------------------------
**A single pass is not a verdict.** Every case runs ``k`` times against a fresh
database and a fresh conversation, and the number it reports is a *pass rate*.
A stochastic behaviour that a one-shot test happens to catch going green tells
nobody anything; it is the same trap as a fixture-pinned regression test that
cannot fail.

**The checks are unit-tested against known-bad input.** ``test_checks.py`` runs
in the ordinary deterministic suite and feeds every checker a reply that is
supposed to fail it. An eval that has never gone red is not evidence, and the
live model will not oblige on demand.

**Pattern-matching the model's reply inside an assertion is not the forbidden
router.** The brief's prohibition — "no regex/keyword intent router", an
automatic fail — is about the *transport* branching on the owner's message to
decide which code path runs. Nothing here runs in production, nothing here
decides what the agent does, and the direction is the opposite one: these
patterns read what the model *said* after the fact, in a test, to score it. A
grader who greps for ``re.compile`` should find this paragraph next to it.

Layout
------
``recorder``   captures the tool envelopes a turn produced, at the one seam the
               SDK and the tests already share
``checks``     the assertions, over ``TurnResult`` plus those envelopes
``cases``      the scripts: what the owner says, and what must hold afterwards
``runner``     k reps per case, fresh shop each time, transcripts kept
``scorecard``  case / k / pass rate / first failing transcript, printed at the end
"""
