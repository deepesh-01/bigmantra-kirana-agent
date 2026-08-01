"""The surface itself: schemas, the SDK binding, the skill files, and the docs.

These are the tests that stop the capability surface drifting away from the
document that explains it. Everything asserted here is a property of the
*design*, not of any one scenario.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest
from tools_fixtures import agent, ctx, db_path, sku

from kirana.tools import REGISTRY, allowed_tools, dispatch, load_skills
from kirana.tools.common import translate_db_error
from kirana.tools.envelope import RefusalCode

__all__ = ["agent", "ctx", "db_path", "sku"]

REPO = Path(__file__).resolve().parents[1]
SKILLS = {"inventory", "billing", "khata", "reporting", "documents", "preferences",
          "meta"}


class TestSchemas:
    @pytest.mark.parametrize("name", sorted(REGISTRY))
    def test_every_tool_is_fully_described(self, name):
        spec = REGISTRY[name]
        assert spec.skill in SKILLS, f"{name} belongs to no skill"
        assert len(spec.description) > 120, f"{name}: the model reads this; make it say something"
        assert spec.schema["type"] == "object"
        assert spec.schema["additionalProperties"] is False
        for arg, body in spec.schema["properties"].items():
            assert body.get("description"), f"{name}.{arg} has no description"

    @pytest.mark.parametrize("name", sorted(REGISTRY))
    def test_every_required_argument_actually_exists(self, name):
        spec = REGISTRY[name]
        for arg in spec.schema.get("required", []):
            assert arg in spec.schema["properties"], f"{name}: required {arg} undeclared"

    @pytest.mark.parametrize("name", sorted(REGISTRY))
    def test_every_mutating_tool_names_the_rules_it_enforces(self, name):
        spec = REGISTRY[name]
        if spec.mutating:
            assert spec.rules, f"{name} mutates state but documents no rule"

    def test_no_tool_accepts_a_price_or_slab_for_an_existing_sku(self):
        """Grounding. add_product is the one place the owner supplies these."""
        offenders = []
        for name, spec in REGISTRY.items():
            if name == "add_product":
                continue
            for arg in spec.schema["properties"]:
                if arg in ("gst_rate_percent", "hsn_code", "mrp_rupees",
                           "cost_rupees", "sell_price_rupees"):
                    offenders.append(f"{name}.{arg}")
        # receive_stock is the deliberate exception: a delivery is where the
        # owner restates cost and MRP. It cannot invent a slab or an HSN.
        assert all(o.startswith("receive_stock.") for o in offenders), offenders
        assert "gst_rate_percent" not in REGISTRY["receive_stock"].schema["properties"]
        assert "hsn_code" not in REGISTRY["receive_stock"].schema["properties"]

    def test_a_price_override_is_named_so_it_cannot_be_passed_casually(self):
        props = REGISTRY["add_bill_lines"].schema["properties"]["lines"]["items"]
        price = props["properties"]["override_unit_price_rupees"]
        assert "ONLY when the owner has stated a price" in price["description"]
        assert "override_unit_price_rupees" not in props["required"]

    def test_missing_required_arguments_produce_a_useful_refusal(self, ctx):
        out = dispatch(ctx, "add_bill_lines", {"bill_id": "1"})
        assert out.refusal.code == RefusalCode.INVALID_ARGUMENT
        assert out.refusal.details["missing"] == ["lines"]
        assert "schema" in out.refusal.details


class TestSdkBinding:
    def test_the_allow_list_is_exactly_our_tools(self):
        names = allowed_tools()
        assert len(names) == len(REGISTRY)
        assert all(n.startswith("mcp__kirana__") for n in names)
        assert "mcp__kirana__finalize_bill" in names

    def test_the_server_builds_and_advertises_every_tool(self, ctx):
        from kirana.tools import build_kirana_server
        server = build_kirana_server(ctx)
        assert server["type"] == "sdk"
        assert server["name"] == "kirana"

    async def test_a_tool_round_trips_through_the_mcp_handler(self, ctx):
        """The async wrapper the SDK calls must produce parseable MCP content."""
        from claude_agent_sdk import tool as sdk_tool

        from kirana.tools.registry import _bind
        handler = _bind(ctx, REGISTRY["find_products"], sdk_tool)
        out = await handler.handler({"queries": ["atta"]})
        assert out["is_error"] is False
        body = json.loads(out["content"][0]["text"])
        assert body["data"]["results"][0]["resolution"] == "ambiguous"

    async def test_a_refusal_is_flagged_as_an_error_but_still_structured(self, ctx):
        from claude_agent_sdk import tool as sdk_tool

        from kirana.tools.registry import _bind
        handler = _bind(ctx, REGISTRY["record_khata_payment"], sdk_tool)
        out = await handler.handler({"customer_name": "Nobody", "amount_rupees": "10"})
        assert out["is_error"] is True
        body = json.loads(out["content"][0]["text"])
        assert body["refusal"]["code"] == "UNKNOWN_CUSTOMER"
        assert body["refusal"]["next_steps"]


class TestRefusalQuality:
    """A refusal that does not say what to do next makes the model improvise."""

    def test_every_refusal_path_reached_by_the_suite_carries_next_steps(self, agent, sku):
        seen: dict[str, dict] = {}

        def collect(tool, **args):
            out = agent(tool, **args)
            if not out["ok"]:
                seen[out["refusal"]["code"]] = out["refusal"]
            return out

        collect("find_products", queries=[])
        collect("receive_stock", lines=[{"sku_code": "X", "quantity": "1"}])
        collect("record_khata_payment", customer_name="Nobody", amount_rupees="1")
        collect("set_preference", key="nope", value="x")
        collect("get_draft_bill", bill_id="999")
        agent.turn("tg:7:rq")
        bill = agent.ok("open_bill")["bill"]["bill_id"]
        collect("finalize_bill", bill_id=str(bill))
        collect("add_bill_lines", bill_id=str(bill),
                lines=[{"sku_code": sku("maggi"), "quantity": "999"}])

        assert len(seen) >= 6
        for code, refusal in seen.items():
            assert refusal["message"], code
            assert refusal["next_steps"], f"{code} tells the model nothing to do"

    @pytest.mark.parametrize("db_message,expected", [
        ("CHECK constraint failed: balance_after_base >= 0", "OVERSELL_REFUSED"),
        ("CHECK constraint failed: gross_paise >= cogs_paise OR below_cost_ack = 1",
         "BELOW_COST"),
        ("CHECK constraint failed: unit_price_paise <= mrp_paise_snapshot", "ABOVE_MRP"),
        ("customer has no outstanding khata balance to settle", "KHATA_NO_BALANCE"),
        (("payment exceeds the outstanding khata balance; confirm to record it as an "
         "advance"), "KHATA_OVERPAY"),
        ("that business day is already closed", "DAY_CLOSED"),
        ("UNIQUE constraint failed: customers.normalized_name", "DUPLICATE_CUSTOMER"),
        ("a finalized invoice cannot be deleted; void it", "BILL_NOT_DRAFT"),
        ("database is locked", "BUSY"),
    ])
    def test_the_databases_own_refusals_are_translated(self, db_message, expected):
        """Each of these is a real message from schema.sql, not an invention."""
        out = translate_db_error("t", sqlite3.IntegrityError(db_message))
        assert out.refusal.code == expected
        assert out.refusal.next_steps

    def test_an_untranslated_error_still_says_nothing_was_applied(self):
        out = translate_db_error("t", sqlite3.OperationalError("no such column: zzz"))
        assert out.refusal.code == RefusalCode.CONSTRAINT_VIOLATION
        assert "nothing was applied" in out.refusal.message
        assert "Do not retry" in " ".join(out.refusal.next_steps)


class TestSkillFiles:
    def test_all_six_playbooks_load_with_frontmatter(self):
        skills = load_skills()
        names = {s.name for s in skills}
        assert names == {f"kirana-{s}" for s in
                         ("inventory", "billing", "khata", "reporting", "documents",
                          "preferences")}
        for s in skills:
            assert s.description and len(s.description) > 40, s.name
            assert len(s.body) > 500, s.name

    def test_the_index_is_short_enough_to_live_in_the_system_prompt(self):
        from kirana.tools import skill_index
        index = skill_index()
        assert index.count("\n") == 6
        assert len(index) < 1200

    def test_read_skill_serves_a_body_and_refuses_an_unknown_name(self, agent):
        body = agent.ok("read_skill", name="kirana-billing")["body"]
        assert "drop the butter" in body
        r = agent.refusal("read_skill", name="kirana-nonsense")
        assert [a["name"] for a in r["details"]["available"]]

    def test_a_skill_carries_no_enforcement(self):
        """If deleting a skill could make the books wrong, it should be a tool."""
        for skill in load_skills():
            body = skill.body.lower()
            # a playbook may *describe* a guard, but must not be the guard: no
            # file here may be the only place a rule is written down.
            assert "sql" not in body
            assert "insert into" not in body

    @pytest.mark.parametrize("skill", ["billing", "inventory", "khata"])
    def test_each_playbook_tells_the_model_how_to_handle_its_refusals(self, skill):
        body = next(s.body for s in load_skills() if s.name == f"kirana-{skill}")
        assert any(code in body for code in
                   ("INSUFFICIENT_STOCK", "BELOW_COST", "UNKNOWN_CUSTOMER",
                    "NEGATIVE_MARGIN", "KHATA_NO_BALANCE"))


class TestSkillFilesCarryNoCatalogueFacts:
    """M1. A skill body is prompt content delivered through a *tool result*.

    ``read_skill`` returns it as a tool result, and the system prompt's rule is
    "if you have not seen it in a tool result this turn, you do not know it". So
    a price written into a playbook is a price the model is licensed to quote
    without ever calling ``find_products``.

    The audit found four such facts in `kirana-billing` alone — Aashirvaad 5 kg
    at 5% and ₹285, loose atta at 0% and ₹42/kg — every one of them an exact
    match for the seed. All four were *correct on the day they were written*,
    which is the whole problem: the day the owner changes a price the playbook
    becomes confidently wrong and nothing fails. The brief's words are "never
    invent a product, price or GST slab", and a stale fact is an invented one.

    So the rule is not "no numbers in skill files" — a ₹412 bill total in a
    worked dialogue is obviously an example and teaches the shape of a reply.
    The rule is **no money figure or slab percentage on the same line as the
    name of something this shop actually stocks**, because that combination is
    indistinguishable from a claim about the catalogue.
    """

    #: Money (``₹285``, ``Rs 42``) or a GST slab (``5%``, ``0 %``). Deliberately
    #: does not match ``<mrp>`` or ``₹<its price>`` — placeholders are the fix,
    #: so they must not trip the guard.
    FIGURE = re.compile(r"₹\s*\d|\bRs\.?\s*\d|\b\d{1,2}(?:\.\d+)?\s*%")

    @staticmethod
    def catalogue_nouns() -> set[str]:
        """Every word this shop's catalogue answers to, from the seed itself.

        Built from ``SEED_PRODUCTS`` rather than hard-coded, so adding a SKU
        widens the guard automatically and the test cannot drift away from what
        the shop actually sells.
        """
        from kirana.seed import SEED_PRODUCTS, normalize_name

        nouns: set[str] = set()
        for product in SEED_PRODUCTS:
            for phrase in (product.name, product.brand or "", *product.aliases):
                for word in normalize_name(phrase).split():
                    # single letters and pure numbers are not nouns; '5kg'
                    # normalises to '5 kg' and would match every pack size
                    if len(word) > 2 and not word.isdigit():
                        nouns.add(word)
        # Words that are ordinary English as well as catalogue words. Keeping
        # them in would make the guard fire on sentences like "the price the
        # tool returned" and teach people to weaken it.
        return nouns - {"fresh", "farm", "loose", "original", "total", "easy",
                        "wash", "whole", "toned", "refined", "instant", "masala",
                        "minute", "iodised", "glucose", "powder", "detergent",
                        "chocolate", "sunlite", "sunflower"}

    def test_no_price_or_slab_sits_next_to_a_product_this_shop_stocks(self):
        nouns = self.catalogue_nouns()
        offences: list[str] = []
        for skill in load_skills():
            for lineno, line in enumerate(skill.body.splitlines(), start=1):
                if not self.FIGURE.search(line):
                    continue
                words = set(re.findall(r"[a-z0-9]+", line.lower()))
                hits = sorted(words & nouns)
                if hits:
                    offences.append(f"{skill.name}:{lineno} {hits} :: {line.strip()}")
        assert not offences, (
            "a skill file states a price or a GST slab beside a real catalogue "
            "item. Replace the number with the behaviour — 'the price the tool "
            "returned', '<sell_price>' — because this file is prompt content and "
            "the model will quote it instead of calling find_products:\n"
            + "\n".join(offences))

    def test_the_four_facts_the_audit_found_are_gone(self):
        """Named explicitly, so a revert is loud rather than quiet."""
        bodies = "\n".join(s.body for s in load_skills())
        for fact in ("₹285", "₹42 a kilo", "5% GST, ₹285", "0% GST, ₹42"):
            assert fact not in bodies, f"{fact!r} is back in a skill file"

    def test_a_distinctive_seeded_price_does_not_appear_anywhere_in_the_playbooks(self):
        """The cross-line case the adjacency test cannot see.

        ``> Which atta — Aashirvaad 5 kg at ₹285,`` and the price would be two
        lines apart in a wrapped paragraph, so line-by-line adjacency is not
        enough on its own.

        Restricted to MRPs of ₹100 and up on purpose. A two-digit figure like
        ₹28 is indistinguishable from a plausible example total ("₹28 for two
        packets") and banning those outright would fire on honest worked
        dialogue, which teaches the next person to weaken the guard instead of
        obeying it. Three-digit shelf prices are where a number stops looking
        like an example and starts looking like a price list.
        """
        from kirana.money import format_paise
        from kirana.seed import SEED_PRODUCTS

        bodies = "\n".join(s.body for s in load_skills())
        distinctive = {format_paise(p.mrp_paise).replace(".00", "")
                       for p in SEED_PRODUCTS if p.mrp_paise >= 10_000}
        # (?![\d.]) so ₹30 does not match inside "₹300"
        found = sorted(v for v in distinctive
                       if re.search(re.escape(v) + r"(?![\d.])", bodies))
        assert not found, f"seeded catalogue prices appear in a playbook: {found}"


class TestDocsMatchTheCode:
    def test_tools_md_documents_every_tool(self):
        text = (REPO / "docs" / "TOOLS.md").read_text(encoding="utf-8")
        missing = [n for n in REGISTRY if f"`{n}`" not in text]
        assert not missing, f"docs/TOOLS.md does not mention {missing}"

    def test_every_tool_has_its_own_section_and_no_section_is_orphaned(self):
        import re
        text = (REPO / "docs" / "TOOLS.md").read_text(encoding="utf-8")
        declared: set[str] = set()
        for heading in re.findall(r"^####\s+(.+)$", text, re.MULTILINE):
            declared |= set(re.findall(r"`([a-z_]+)`", heading))
        assert declared <= set(REGISTRY), f"documented but gone: {declared - set(REGISTRY)}"
        assert declared == set(REGISTRY), f"undocumented: {set(REGISTRY) - declared}"


class TestGroundingContract:
    def test_no_tool_returns_a_bare_money_number(self, agent, sku):
        """Every money value is {paise, display} so the model quotes, never formats."""
        data = agent.ok("find_products", queries=["maggi"])
        card = data["results"][0]["candidates"][0]
        for key in ("cost", "mrp", "sell_price", "margin"):
            assert set(card[key]) == {"paise", "display"}
            assert card[key]["display"].startswith("₹")

    def test_quantities_always_come_with_a_display_string(self, agent, sku):
        card = agent.ok("find_products", queries=["atta"]
                        )["results"][0]["candidates"][0]
        assert "qty_display" in card["stock"]
        assert card["pack_size_display"] in ("5 kg", None)

    def test_the_result_envelope_is_json_serialisable_for_every_tool(self, agent, sku):
        """A tool whose result cannot be serialised is a tool the model never sees."""
        for name in ("find_products", "get_low_stock", "get_sales_summary",
                     "get_gst_summary", "find_customers", "get_preferences",
                     "list_artifacts", "get_draft_bill"):
            out = agent(name, **({"queries": ["maggi"]} if name == "find_products" else {}))
            assert json.dumps(out)


class TestABuggyToolDoesNotEscapeAsATraceback:
    """A defect in a tool must still reach the model as a structured refusal.

    Without this backstop the SDK wraps the traceback into a JSONRPC error and
    the model receives an unstructured blob, so it cannot tell the owner whether
    anything was applied. Found during harness work: ``dispatch`` caught only
    ``sqlite3.Error``, ``TypeError`` and ``ValueError``, so a ``KeyError`` from
    inside a tool escaped.
    """

    def test_an_unexpected_exception_becomes_an_internal_error_refusal(self, ctx, caplog):
        from kirana.tools import registry
        from kirana.tools.envelope import RefusalCode

        def exploding(_ctx, _conn, **_kw):
            raise KeyError("shelf")

        spec = registry.ToolSpec(
            name="_exploding_probe", skill="kirana-inventory",
            description="probe", schema={"type": "object", "properties": {}},
            fn=exploding, mutating=True,
        )
        registry.REGISTRY[spec.name] = spec
        try:
            result = registry.dispatch(ctx, spec.name, {})
        finally:
            del registry.REGISTRY[spec.name]

        assert result.ok is False
        assert result.refusal.code == RefusalCode.INTERNAL_ERROR
        assert "nothing was changed" in result.refusal.message
        assert "KeyError" in result.refusal.details["error"]
        assert result.refusal.next_steps, "the model needs to be told what to do next"
