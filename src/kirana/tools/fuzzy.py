"""Near-miss matching: the last tier, and the only one that may be wrong.

Live round 3, finding H3. The owner typed *"2 parle-g aur 1 lifeboy sabun"*.
``parle-g`` matched. ``lifeboy`` did not, because every tier in
:mod:`kirana.tools.lookup` is an equality or a ``LIKE`` — exact SKU, exact name,
exact alias, prefix, substring — and one transposed letter defeats all five. The
shop holds ``Lifebuoy Total 10 Soap 125g`` under the alias ``sabun``, and the
owner had to retype the full product name to get to it.

The refusal that produced was *correct*: it invented nothing and offered to add
the item rather than guessing. This module does not weaken that. It adds one
tier **below** the exact ones whose output is explicitly *not* a match:

    A near miss is a candidate the owner confirms, never a product the shop
    decided he meant.

``lookup.candidate_block`` labels the result ``near_match`` rather than
``unique``, even when exactly one row comes back, so the model has to put the
catalogue name to him before anything is billed, received or priced. A wrong
guess therefore costs a sentence; the alternative — a silent fuzzy pick — costs
a wrong bill that looks exactly like a right one.

Why this cannot be a similarity score
-------------------------------------
The obvious implementation is "rank the catalogue by trigram similarity and take
anything above 0.8". It was rejected. A single global threshold has to be tuned
against a catalogue, it moves every time the shop adds a product, and it is
tuned on the *average* case while the damage is entirely in the tail: two SKUs
one letter apart. ``Sona Masoori`` and ``Sona Masuri`` are the same word to any
ranker, and a ranker's answer to that is *"the better one"*, which is precisely
the tie-break :mod:`kirana.tools.lookup` refuses to make.

So the rule here is not a score at all, it is a **budget**, and the budget is
spent per word:

* a token containing a digit must match exactly — ``70g`` and ``10g`` are one
  edit apart and are different products, as are ``1kg`` and ``5kg``;
* a token shorter than :data:`MIN_FUZZY_LEN` must match exactly — ``til``
  (sesame) and ``tel`` (oil) are one edit apart in this shop's own language, and
  so are ``dal`` and ``dahi``'s first syllables;
* the first letter has to survive — ``aata`` is one edit from ``atta`` *and* one
  from ``tata``, and without this clause a common way of typing "atta" offers
  Tata Salt as a candidate;
* four to seven letters may spend one edit, eight or more may spend two;
* **every** word the owner typed has to land somewhere. One matched word out of
  two is not a match: ``lifeboy shampoo`` is not the soap;
* every product at the cheapest total cost is returned. Never the first, never
  the one with more stock. Two rows a letter apart come back as two candidates
  and the owner picks.

Distance is Damerau-Levenshtein restricted to adjacent transposition (OSA),
because the commonest typing error on a phone keyboard is two letters swapped
and plain Levenshtein charges two edits for it — ``sugra``/``sugar`` would be
out of budget while a genuine two-letter substitution stayed in.

What this module never sees
---------------------------
It reads tokens, not products, and it takes no connection. It cannot know which
candidate has stock, which has margin, or which sold yesterday, so it cannot use
any of them as a tie-break. That is deliberate: those are exactly the arguments
that would justify collapsing two candidates into one.
"""

from __future__ import annotations

__all__ = [
    "MAX_QUERY_TOKENS",
    "MIN_FUZZY_LEN",
    "best_matches",
    "osa_distance",
    "token_budget",
    "token_cost",
]

#: Below this length a token must be exact. Three letters is the length of a
#: complete Hindi grocery word (``til``, ``tel``, ``dal``, ``ghee`` is four), so
#: an edit budget there does not correct typing — it merges vocabulary.
MIN_FUZZY_LEN = 4

#: A token of this length or more may spend two edits instead of one. Long
#: brand names are where double typos actually happen, and where the odds of two
#: real products landing within two edits of each other collapse.
LONG_TOKEN_LEN = 8

#: More words than this and the owner is not misspelling an item, he is writing
#: a sentence. The tier stops rather than trying to find something in it.
MAX_QUERY_TOKENS = 6

#: If more than this many products tie at the cheapest cost, the query did not
#: identify anything and offering a menu would be worse than saying so.
MAX_NEAR_CANDIDATES = 4


def token_budget(token: str) -> int:
    """How many edits this word may spend. ``0`` means it must match exactly.

    >>> token_budget("70g"), token_budget("til"), token_budget("atta")
    (0, 0, 1)
    >>> token_budget("lifebuoy")
    2
    """
    if any(ch.isdigit() for ch in token):
        return 0
    if len(token) < MIN_FUZZY_LEN:
        return 0
    return 2 if len(token) >= LONG_TOKEN_LEN else 1


def osa_distance(a: str, b: str, limit: int) -> int | None:
    """Optimal string alignment distance, or ``None`` if it exceeds ``limit``.

    Adjacent transposition counts as one edit: ``sugra`` is one typo away from
    ``sugar``, not two. Early-exits on the length difference and on a row whose
    cheapest cell is already over budget, so the whole-catalogue scan stays
    cheap without an index.

    >>> osa_distance("lifeboy", "lifebuoy", 1)
    1
    >>> osa_distance("sugra", "sugar", 1)
    1
    >>> osa_distance("til", "tel", 1)
    1
    >>> osa_distance("quinoa", "atta", 2) is None
    True
    """
    if a == b:
        return 0
    if limit <= 0:
        return None
    if abs(len(a) - len(b)) > limit:
        return None
    prev2: list[int] = []
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        row = [i] + [0] * len(b)
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            row[j] = min(prev[j] + 1, row[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                row[j] = min(row[j], prev2[j - 2] + 1)
        if min(row) > limit:
            return None
        prev2, prev = prev, row
    return prev[-1] if prev[-1] <= limit else None


def token_cost(query_token: str, candidates: frozenset[str]) -> int | None:
    """Cheapest way to spell ``query_token`` using one of ``candidates``.

    ``0`` for an exact hit, ``1``/``2`` for a near miss inside the token's
    budget, ``None`` when the word does not appear in this product at all.
    """
    if query_token in candidates:
        return 0
    budget = token_budget(query_token)
    if budget <= 0:
        return None
    best: int | None = None
    for other in candidates:
        # A candidate token far from this length cannot be within budget, and
        # skipping it here is what keeps a full-catalogue scan cheap.
        if abs(len(other) - len(query_token)) > budget:
            continue
        # The first letter has to survive. It is the character the owner is
        # surest of — a thumb slips in the middle of a word far more often than
        # on the letter it starts with — and without this clause a typo drifts
        # into a different word entirely: `aata` is one edit from `atta` **and**
        # one edit from `tata`, so a perfectly ordinary way of typing "atta"
        # offered Tata Salt as a third candidate. Cost: a typo *in* the first
        # letter is not corrected, and falls to the honest "not in the
        # catalogue" refusal exactly as it did before this tier existed.
        if other[:1] != query_token[:1]:
            continue
        distance = osa_distance(query_token, other, budget)
        if distance is not None and (best is None or distance < best):
            if distance == 0:  # pragma: no cover - equality was handled above
                return 0
            best = distance
    return best


def best_matches(
    query_tokens: list[str],
    rows: list[tuple[int, frozenset[str]]],
) -> list[int]:
    """The row ids that spell the whole query most cheaply, or ``[]``.

    ``rows`` is ``(row_id, every word that names this product)`` — catalogue
    name, brand and aliases, already normalised. The return is **every** row at
    the cheapest total cost, in the order given; ties are the caller's problem
    to put to the owner, and that is the point.
    """
    words = [t for t in query_tokens if t]
    if not words or len(words) > MAX_QUERY_TOKENS:
        return []
    if all(token_budget(word) == 0 for word in words):
        # Nothing here could be a typo — every word had to match exactly, and an
        # exact match is a job for the tiers above this one.
        return []
    best_total: int | None = None
    winners: list[int] = []
    for row_id, tokens in rows:
        if not tokens:
            continue
        total = 0
        for word in words:
            cost = token_cost(word, tokens)
            if cost is None:
                total = -1
                break
            total += cost
        if total < 0:
            continue
        if best_total is None or total < best_total:
            best_total, winners = total, [row_id]
        elif total == best_total:
            winners.append(row_id)
    if best_total is None or not winners:
        return []
    if len(winners) > MAX_NEAR_CANDIDATES:
        return []
    return winners
