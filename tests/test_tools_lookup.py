"""Resolution: the owner's words -> catalogue rows, and the three ways that ends.

The matcher is the one place in the system where a *guess* would be invisible.
Everything else either refuses or writes an audited row; a lookup that picks the
wrong SKU produces a perfectly ordinary bill for the wrong product. So the tests
here are mostly about what the matcher must **not** do:

* never turn a near miss into a found item (``near_match``, not ``unique``);
* never collapse two real products that differ by one letter into one;
* never fuzz a pack size or a three-letter word;
* never leave a decision on the screen that the shop has already made
  (``default_applies``, and no button set behind it).

Round-3 live findings H3 and M1/P19 are the reason the first and last of those
exist. See ``docs/TOOLS.md`` §5 and D261/D262.
"""

from __future__ import annotations

from tools_fixtures import agent, ctx, db_path, sku

__all__ = ["agent", "ctx", "db_path", "sku"]


def _block(agent, query: str) -> dict:
    return agent.ok("find_products", queries=[query])["results"][0]


# ===========================================================================
# H3 — a one-letter typo must cost a confirmation, not a round trip
# ===========================================================================


class TestNearMatch:
    def test_a_one_letter_typo_reaches_the_product_as_a_candidate(self, agent):
        """The live failure: 'lifeboy sabun' found nothing at all.

        ``Lifebuoy Total 10 Soap 125g`` is in the catalogue under the alias
        ``sabun``; the owner mistyped one letter of the brand and had to retype
        the whole product name.
        """
        block = _block(agent, "lifeboy sabun")
        assert block["resolution"] == "near_match"
        assert [c["sku_code"] for c in block["candidates"]] == ["LIFEBUOY-125G"]
        assert block["match_kind"] == "near"

    def test_a_near_match_is_never_reported_as_found(self, agent):
        """A fuzzy hit is a question, not an answer. It may never read `unique`.

        This is the whole safety property of the tier: the model can quote the
        real name and the real price, but it cannot treat the item as resolved,
        because the tool never said it was.
        """
        data = agent.ok("find_products", queries=["lifeboy sabun"])
        block = data["results"][0]
        assert block["resolution"] != "unique"
        assert data["needs_confirmation"] == ["lifeboy sabun"]
        assert data["unmatched"] == []
        assert "confirm" in block["_note"].lower()

    def test_the_candidate_carries_the_real_figures_so_nothing_is_paraphrased(self, agent):
        card = _block(agent, "lifeboy sabun")["candidates"][0]
        assert card["name"] == "Lifebuoy Total 10 Soap 125g"
        assert card["sell_price"]["display"] == "₹38.00"
        assert card["gst_rate"] == "18%"

    def test_an_exact_tier_still_wins_and_is_still_unique(self, agent):
        """The tier runs only after everything else has failed."""
        assert _block(agent, "sugar")["resolution"] == "unique"
        assert _block(agent, "atta")["resolution"] == "ambiguous"
        assert _block(agent, "maggi")["match_kind"] in ("alias", "name", "prefix")

    def test_nothing_close_is_still_nothing(self, agent):
        """The round-2 rule survives: no match means no match."""
        data = agent.ok("find_products", queries=["quinoa"])
        assert data["results"][0]["resolution"] == "none"
        assert data["results"][0]["candidates"] == []
        assert data["unmatched"] == ["quinoa"]

    def test_a_phrase_that_spans_a_name_and_an_alias_resolves(self, agent):
        """'maggi 70g' — every word is real, the whole string is in no column."""
        block = _block(agent, "maggi 70g")
        assert block["resolution"] == "near_match"
        assert [c["sku_code"] for c in block["candidates"]] == ["MAGGI-70G"]


class TestTheMatcherRefusesToGuess:
    """The false-positive side. Every one of these is a wrong bill if it fails."""

    def test_a_pack_size_is_never_fuzzed(self, agent):
        """'70g' and '10g' are one letter apart and are different products.

        A digit-bearing token has to match exactly. The alternative is a matcher
        that sells a 70 g packet to a man who asked for 10 g.
        """
        data = agent.ok("find_products", queries=["maggi 10g"])
        assert data["results"][0]["resolution"] == "none"
        assert data["unmatched"] == ["maggi 10g"]

    def test_a_three_letter_word_is_never_fuzzed(self, agent):
        """'til' (sesame) and 'tel' (oil) are one letter apart in this shop's own
        language. Below four letters the tier demands an exact token."""
        agent.ok("add_product", name="Til Sesame Seeds 100g", gst_rate_percent="5",
                 mrp_rupees="40", cost_rupees="32", hsn_code="1207",
                 pack_size="100g", aliases=["til"])
        block = _block(agent, "tel 1l")
        for candidate in block["candidates"]:
            assert candidate["name"] != "Til Sesame Seeds 100g", block

    def test_two_products_one_letter_apart_never_collapse_into_one(self, agent):
        """The rule the whole tier is judged on.

        Two real rice SKUs whose names differ by a single letter. A typo that is
        equally close to both must return **both** — the owner picks. Returning
        the first, or the one with more stock, is the silent wrong bill.
        """
        for name, code in (("Sona Masoori Premium Rice", "SONA-MASOORI-PREM"),
                           ("Sona Masuri Premium Rice", "SONA-MASURI-PREM")):
            agent.ok("add_product", name=name, sku_code=code, gst_rate_percent="0",
                     mrp_rupees="62", cost_rupees="55", hsn_code="1006", sold_by="kg")
        block = _block(agent, "sona masori premium rice")
        assert block["resolution"] == "near_match"
        found = {c["sku_code"] for c in block["candidates"]}
        assert found == {"SONA-MASOORI-PREM", "SONA-MASURI-PREM"}, block

    def test_every_word_the_owner_typed_has_to_land_somewhere(self, agent):
        """'lifeboy shampoo' is not the soap. One matched word is not a match."""
        data = agent.ok("find_products", queries=["lifeboy shampoo"])
        assert data["results"][0]["resolution"] == "none"

    def test_a_typo_that_matches_half_the_shop_is_not_a_typo(self, agent):
        """A single letter cannot be allowed to mean 'show me everything'."""
        block = _block(agent, "a")
        assert block["resolution"] in ("none", "unique", "ambiguous")
        assert block["match_kind"] != "near"


# ===========================================================================
# M1 / P19 — a standing default is a decision already taken
# ===========================================================================


class TestADefaultIsNotAnAmbiguity:
    def test_a_default_resolves_the_lookup_without_dropping_the_alternative(self, agent):
        agent.ok("set_preference", key="default_brand_atta", value="AASH-ATTA-5KG")
        data = agent.ok("find_products", queries=["atta"])
        block = data["results"][0]
        assert block["resolution"] == "default_applies"
        # the alternative is still on the result — he can still say "no, the other"
        assert {c["sku_code"] for c in block["candidates"]} == {
            "AASH-ATTA-5KG", "LOOSE-ATTA"}
        assert block["preference_hint"]["sku_code"] == "AASH-ATTA-5KG"
        # and it is not counted as a question the owner still owes an answer to
        assert data["ambiguous_count"] == 0

    def test_no_button_set_survives_a_resolved_default(self, agent):
        """P19, end to end and across the layer boundary.

        The transport derives its keyboard from the *structure* of a tool result
        (``kirana.agent.choices``), never from the reply text. So the only place
        this can be fixed is here: once a default has decided the match, the
        result must stop describing an open question — otherwise two buttons
        naming the two products sit under a sentence that has already announced
        which one was used, and tapping the second silently reverses it.
        """
        from kirana.agent.choices import ChoiceTracker

        agent.ok("set_preference", key="default_brand_atta", value="AASH-ATTA-5KG")
        payload = agent.ok("find_products", queries=["atta"])
        tracker = ChoiceTracker()
        tracker.observe(payload)
        assert tracker.choices == []

    def test_without_a_default_the_ambiguity_still_asks(self, agent):
        """The control. Nothing about the P19 fix may weaken the brief's example."""
        from kirana.agent.choices import ChoiceTracker

        data = agent.ok("find_products", queries=["atta"])
        assert data["results"][0]["resolution"] == "ambiguous"
        assert data["ambiguous_count"] == 1
        tracker = ChoiceTracker()
        tracker.observe(data)
        assert len(tracker.choices) == 2

    def test_a_default_pointing_at_a_delisted_sku_leaves_the_question_open(self, agent):
        """A default that no longer matches anything must not silently vanish
        *and* must not resolve anything: the owner still has to choose."""
        agent.ok("set_preference", key="default_brand_atta", value="MAGGI-70G")
        block = _block(agent, "atta")
        assert block["resolution"] == "ambiguous"
        assert "preference_hint" not in block


# ===========================================================================
# a customer typo must not open a second khata page
# ===========================================================================


class TestCustomerNearMiss:
    def test_a_mistyped_customer_offers_the_existing_page_first(self, agent):
        agent.ok("create_customer", name="Ramesh Kumar")
        refusal = agent.refusal("record_khata_charge", customer_name="Ramash Kumar",
                                amount_rupees="500", reason="udhaar")
        assert refusal["code"] == "UNKNOWN_CUSTOMER"
        near = refusal["details"]["did_you_mean"]
        assert [c["name"] for c in near] == ["Ramesh Kumar"]
        # and the closed set offers the page that exists before the new one
        assert refusal["owner_choices"][0] == "It's Ramesh Kumar"

    def test_a_genuinely_new_name_still_offers_to_open_a_page(self, agent):
        refusal = agent.refusal("record_khata_charge", customer_name="Yashodhara",
                                amount_rupees="500", reason="udhaar")
        assert refusal["details"]["did_you_mean"] == []
        assert refusal["owner_choices"] == ["Open a page for Yashodhara",
                                            "That's the wrong name"]

    def test_a_near_miss_never_resolves_a_customer_on_its_own(self, agent):
        """Unlike a product, a wrong customer moves money on somebody's page.
        The near miss is offered and never applied."""
        agent.ok("create_customer", name="Ramesh Kumar")
        out = agent("record_khata_charge", customer_name="Ramash Kumar",
                    amount_rupees="500", reason="udhaar")
        assert not out["ok"]
        statement = agent.ok("get_khata_statement", customer_name="Ramesh Kumar")
        assert statement["balance"]["paise"] == 0


# ===========================================================================
# L1 — a zero reads in the unit the thing is sold in
# ===========================================================================


class TestZeroReadsInTheSellingUnit:
    def test_a_kg_sold_item_that_is_out_says_zero_kilos(self, agent):
        agent.ok("add_product", name="Kabuli Chana (loose)", sku_code="LOOSE-KABULI",
                 gst_rate_percent="0", mrp_rupees="120", cost_rupees="98",
                 hsn_code="0713", sold_by="kg")
        card = _block(agent, "kabuli chana")["candidates"][0]
        assert card["stock"]["qty_display"] == "0 kg"

    def test_a_partial_kilo_still_reads_in_grams(self, agent, sku):
        """The fix is about zero only. 500 g of sugar is 500 g."""
        code = sku("sugar")
        agent.handshake("adjust_stock", sku_code=code, counted_quantity="500g",
                        reason="stock count")
        card = _block(agent, "sugar")["candidates"][0]
        assert card["stock"]["qty_display"] == "500 g"


# ===========================================================================
# the flip side of H3: a near miss must not become a second SKU
# ===========================================================================


class TestANearMissDoesNotBecomeADuplicate:
    """The live turn that produced H3 also offered to *add* the item.

    *"Lifebuoy sabun catalogue mein nahi mila — naam alag hai kya, ya naya item
    add karna hai?"* — and if the owner had said "haan, naya", the shop would
    have gained a second Lifebuoy SKU one letter from the first, splitting the
    stock across two rows for good. Every count, every reorder list and every
    margin figure would be wrong from that moment, and nothing would look wrong.
    """

    def test_adding_a_near_duplicate_asks_first(self, agent):
        r = agent.refusal("add_product", name="Lifeboy Total 10 Soap 125g",
                          gst_rate_percent="18", mrp_rupees="38", cost_rupees="30",
                          hsn_code="3401", pack_size="125g")
        assert r["code"] == "POSSIBLE_DUPLICATE"
        assert [c["sku_code"] for c in r["details"]["possible_duplicates"]] == [
            "LIFEBUOY-125G"]
        assert r["details"]["confirm_token"]

    def test_the_owner_can_still_add_it_after_saying_yes(self, agent):
        data = agent.handshake("add_product", name="Lifeboy Total 10 Soap 125g",
                               gst_rate_percent="18", mrp_rupees="38",
                               cost_rupees="30", hsn_code="3401", pack_size="125g")
        assert data["product"]["name"] == "Lifeboy Total 10 Soap 125g"

    def test_a_genuinely_new_product_is_not_challenged(self, agent):
        data = agent.ok("add_product", name="Bournvita Health Drink 500g",
                        gst_rate_percent="18", mrp_rupees="245", cost_rupees="210",
                        hsn_code="1806", pack_size="500g")
        assert data["product"]["sku_code"]

    def test_a_different_pack_of_the_same_brand_is_not_challenged(self, agent):
        """'Amul Butter 500g' beside 'Amul Butter 100g' is a real second SKU.

        The pack size is the difference, and a digit-bearing word never fuzzes,
        so the check cannot fire on the one case where two similar names are
        both correct.
        """
        data = agent.ok("add_product", name="Amul Butter 500g",
                        gst_rate_percent="12", mrp_rupees="290", cost_rupees="260",
                        hsn_code="0405", pack_size="500g")
        assert data["product"]["sku_code"]

    def test_a_typo_may_not_drift_into_a_different_word(self, agent):
        """'aata' is one edit from 'atta' and one edit from 'tata'.

        Without the first-letter rule, a perfectly ordinary way of typing atta
        offered Tata Salt as a third candidate — a tie that is arithmetically
        real and conversationally absurd.
        """
        block = _block(agent, "aata")
        names = {c["name"] for c in block["candidates"]}
        assert names == {"Aashirvaad Whole Wheat Atta 5kg", "Chakki Fresh Atta (loose)"}


class TestTheWholeTurnAsItRanLive:
    """Round 3 turn 1, replayed through the tracker that produced the buttons.

    The single-payload tests above would pass even if the tracker accumulated
    across calls, which is exactly what it does (P11): it keeps the last
    candidate set it saw until something consumes one. So the regression has to
    be driven the way the turn ran — three tool calls, ambiguity in the middle.
    """

    def _turn(self, agent, *calls) -> list[str]:
        from kirana.agent.choices import ChoiceTracker

        tracker = ChoiceTracker()
        for tool, args in calls:
            tracker.observe(agent(tool, **args))
        return tracker.choices

    def test_with_a_default_the_turn_ends_with_no_buttons(self, agent):
        agent.ok("set_preference", key="default_brand_atta", value="AASH-ATTA-5KG")
        choices = self._turn(
            agent,
            ("get_draft_bill", {}),
            ("open_bill", {}),
            ("find_products", {"queries": ["atta"]}),
        )
        assert choices == []

    def test_without_one_the_same_turn_still_offers_the_choice(self, agent):
        choices = self._turn(
            agent,
            ("get_draft_bill", {}),
            ("open_bill", {}),
            ("find_products", {"queries": ["atta"]}),
        )
        assert choices == ["Aashirvaad Whole Wheat Atta 5kg", "Chakki Fresh Atta (loose)"]
