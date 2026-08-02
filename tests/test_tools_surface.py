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


# ---------------------------------------------------------------------------
# The specimen-figure rule (D213). Module level so the registry sweep and its
# two negative controls below run the same code on the same strings.
# ---------------------------------------------------------------------------

#: A rupee amount, a percentage, or a bare two-decimal number — the same three
#: shapes ``tests/evals/checks.py::grounded_figures`` scans a *reply* for. If
#: the model can read one out of a tool definition it can quote one to the
#: owner, and the eval will score it as invented, which is what happened.
_SPECIMEN_MONEY = re.compile(r"₹\s*\d|\bRs\.?\s*\d|\d[\d,.]*\s*(?:rupees|rupaye)\b",
                             re.IGNORECASE)
_SPECIMEN_PERCENT = re.compile(r"\d\s*%")
_SPECIMEN_TWO_DP = re.compile(r"(?<![\d.,])\d[\d,]*\.\d{2}(?![\d])")
#: ``INV/2026-27/00007``. Two digits are required after the separator so that
#: ``GSTR-1`` — the name of a statutory return, not a specimen of anything —
#: does not fire.
_SPECIMEN_SERIAL = re.compile(r"\b[A-Z]{2,}[/-]\d{2,}")
#: Money and tax arguments get the strictest rule, because a numeral in one of
#: these reads as a price or a slab wherever it lands: no digit inside quotes at
#: all. ``4-digit HSN`` describes a format and is fine; ``e.g. '12'`` is a price.
_VALUED_ARGUMENT = re.compile(r"_(?:rupees|paise)$|price|cost|mrp|amount|gst_rate")
_QUOTED_DIGIT = re.compile(r"['\"][^'\"]*\d[^'\"]*['\"]")


def specimen_figures(path: str, text: str) -> list[str]:
    """Every way ``text`` offers the model a plausible value instead of a format."""
    found = []
    for label, pattern in (("a rupee amount", _SPECIMEN_MONEY),
                           ("a percentage", _SPECIMEN_PERCENT),
                           ("a two-decimal figure", _SPECIMEN_TWO_DP),
                           ("a specimen serial", _SPECIMEN_SERIAL)):
        if pattern.search(text):
            found.append(f"{path}: {label} — {text[:90]!r}")
    leaf = path.rsplit(".", 1)[-1]
    if _VALUED_ARGUMENT.search(leaf) and _QUOTED_DIGIT.search(text):
        found.append(f"{path}: a quoted specimen value on a money/tax argument "
                     f"— {text[:90]!r}")
    return found


#: A playbook line that shows what the **owner** types, rather than what the
#: model writes back: the backticked heading every ``##`` section opens with.
_TRIGGER_LINE = re.compile(r"^\**`[^`]+`\**")
#: ``<what he paid>``, ``₹__``, ``[jo pay kiya]``.
_SLOT = re.compile(r"<[^>]{1,40}>|₹\s*(?:__|\.\.\.)|\[[^\]]{1,30}\]")
#: Money (``₹285``, ``Rs 42``) or a GST slab (``5%``). Same shape the
#: catalogue-fact guard below uses.
_SKILL_FIGURE = re.compile(r"₹\s*\d|\bRs\.?\s*\d|\b\d{1,2}(?:\.\d+)?\s*%")
_MONEY_WORD = re.compile(r"\b(cost|mrp|price|rate|amount|₹)\b", re.IGNORECASE)


def trigger_line_offence(line: str) -> list[str]:
    """Why this playbook trigger line hands the model a figure to reach for."""
    if not _TRIGGER_LINE.match(line):
        return []
    if _SKILL_FIGURE.search(line):
        return [f"a figure :: {line.strip()}"]
    if _SLOT.search(line) and _MONEY_WORD.search(line):
        return [f"a money slot :: {line.strip()}"]
    return []


def _described(spec) -> list[tuple[str, str]]:
    """``(path, description)`` for the tool and every argument, however nested."""
    out = [(f"{spec.name}.<description>", spec.description)]

    def walk(node, path):
        if isinstance(node, dict):
            if isinstance(node.get("description"), str):
                out.append((path, node["description"]))
            for key, value in node.items():
                if key != "description":
                    walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for item in node:
                walk(item, path)

    walk(spec.schema, spec.name)
    return out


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

    @pytest.mark.parametrize("name", sorted(REGISTRY))
    def test_no_description_carries_a_specimen_figure(self, name):
        """A schema description is in the model's context on **every turn**.

        D205/D206 located three runs of ungrounded rupee figures in the ``e.g.``
        values of two schemas: ``receive_stock`` declared ``cost_rupees`` as
        *"e.g. '12'"* and ``mrp_rupees`` as *"e.g. '14'"*, and the failing
        replies quoted *"cost ₹12, MRP ₹14"* as a pair, in the right roles, on
        turns that called no tool at all. ``registry._bind`` passes
        ``spec.description`` and ``spec.schema`` straight to the SDK, so every
        one of these strings is re-sent with every turn — the system prompt says
        *"leave the figures out of an example"* once, and the tool definitions
        demonstrate an example with figures in it at the same time.

        So the rule is structural rather than a list of the strings that were
        wrong (D213): a description says what **shape** of value belongs in the
        argument, never what a plausible value would be. Three shapes are
        refused, and the third is the reason this is parametrized over the
        registry instead of being a one-off assertion — the next tool gets the
        same rule for free.

        A figure that states what the *tool itself does* is not a specimen and
        stays: ``Default 20``, ``hard maximum 50``, ``the last 30 days`` are the
        answer to "what will this return", and deleting them would make the
        model guess a window instead of quoting one.
        """
        spec = REGISTRY[name]
        problems = [p for path, text in _described(spec)
                    for p in specimen_figures(path, text)]
        assert not problems, (
            "a description must give the format, not a value (D213):\n"
            + "\n".join(problems))

    @pytest.mark.parametrize("path,text", [
        # The two D205 located, verbatim.
        ("receive_stock.cost_rupees",
         "New landed cost per pack, only if the owner stated it. e.g. '12'."),
        ("receive_stock.mrp_rupees", "New MRP, only if the owner stated it. e.g. '14'."),
        # The two D206 predicted from them, verbatim.
        ("record_khata_charge.amount_rupees", "The amount going on credit, e.g. '500'."),
        ("record_khata_payment.amount_rupees", "How much, e.g. '300'."),
        # And the four the D213 sweep found beyond those.
        ("record_khata_charge.<description>",
         ("Put an amount on a customer's credit with no bill behind it — "
          "'put ₹500 on Ramesh's credit'.")),
        ("record_khata_payment.<description>",
         "Record a customer settling their khata — 'Ramesh paid ₹300'."),
        ("add_product.gst_rate_percent",
         "The slab the OWNER stated: '0', '5', '12', '18', '28'. Do not infer one."),
        ("create_invoice_pdf.invoice_no",
         "Alternative to bill_id, e.g. 'INV/2026-27/00007'."),
    ])
    def test_the_specimen_rule_rejects_the_strings_that_caused_the_defect(self, path, text):
        """The negative control. A rule that has only ever agreed with the code is
        not a rule, so it is fed the eight strings this repository actually
        shipped — the four measured (D205, D206) and the four the sweep found —
        and must reject every one.
        """
        assert specimen_figures(path, text), f"{path} should have been rejected"

    @pytest.mark.parametrize("path,text", [
        # A figure that says what the tool does is not a specimen.
        ("list_catalogue.page_size", "Rows per page. Default 20, hard maximum 50."),
        ("get_low_stock.<description>", "…how much sold in the last 30 days."),
        ("create_analysis_deck.date_from", "Start of the period, YYYY-MM-DD."),
        # A format stated as a format, which is the thing that replaces a value.
        ("add_product.hsn_code", "4-digit HSN, from the owner. Mandatory."),
        ("get_gst_summary.<description>", "The shape a GSTR-1 return wants."),
        ("receive_stock.cost_rupees",
         ("New landed cost per pack, only if the owner stated it. "
          "Just the number, as he said it.")),
    ])
    def test_the_specimen_rule_leaves_a_behavioural_figure_alone(self, path, text):
        """And the other half: it must not fire on the figures that stay. A rule
        that ate ``Default 20`` would push the model into guessing the page size
        rather than quoting it, which is the defect pointed the other way.
        """
        assert not specimen_figures(path, text), f"{path} should have been left alone"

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


def _enum_paths() -> list[tuple[str, str, list]]:
    """Every ``enum`` in every registered schema, as ``(tool, path, values)``.

    Walks the same two shapes the validator does — a top-level property and a
    property of an array's item object — because ``add_bill_lines.mode``, the
    one that caused the damage, lives at ``lines[].mode`` and a top-level-only
    sweep would have missed it.
    """
    found: list[tuple[str, str, list]] = []

    def walk(tool: str, schema: dict, prefix: str) -> None:
        for key, prop in (schema.get("properties") or {}).items():
            if isinstance(prop.get("enum"), list) and prop["enum"]:
                found.append((tool, f"{prefix}{key}", prop["enum"]))
            items = prop.get("items")
            if prop.get("type") == "array" and isinstance(items, dict):
                walk(tool, items, f"{prefix}{key}[].")

    for name, spec in REGISTRY.items():
        walk(name, spec.schema, "")
    return sorted(found)


def _placeholder(prop: dict):
    """Something non-empty and shape-correct for a required argument."""
    if prop.get("type") == "array":
        items = prop.get("items") or {}
        if isinstance(items.get("properties"), dict):
            return [{k: _placeholder(items["properties"][k])
                     for k in items.get("required") or []}]
        return ["x"]
    if prop.get("type") == "integer":
        return prop.get("minimum", 1)
    if prop.get("enum"):
        return prop["enum"][0]
    return "x"


class TestTheSchemaIsBinding:
    """A declared closed set is a constraint, not advice to the model.

    The in-process MCP path hands ``args`` straight to the tool: nothing
    validates the JSON Schema on the way. So every ``enum`` in every schema was
    a comment, and each tool either re-checked it by hand or fell through to a
    default. Four of the six did not re-check:

    * ``add_bill_lines.mode`` — anything but ``"increase"`` became ``"set"``, so
      ``mode="add"`` turned "two more" into "make it two" with ``ok: true``.
    * ``adjust_stock.movement`` — anything unrecognised became ``"adjustment"``,
      turning a ``return_in`` into a write-off.
    * ``list_artifacts.kind`` — an unrecognised kind returned an empty list, a
      false statement about the shop.
    * ``add_product.sold_by`` — raised ``KeyError`` and reached the model as
      "a fault in the till software".

    These tests are written against the *class*, not the four instances: the
    sweep below fails for any enum added to any schema in future that dispatch
    does not enforce.
    """

    @pytest.mark.parametrize("tool,path,values", _enum_paths(),
                             ids=lambda v: v if isinstance(v, str) else "")
    def test_every_declared_closed_set_is_enforced(self, ctx, tool, path, values):
        """Not one tool's enum. Every enum, including ones not written yet.

        Driven through ``dispatch`` rather than through ``validate_arguments``,
        because the claim is about the path the SDK takes, not about a function
        in isolation. Required arguments are filled with placeholders so the
        earlier ``required`` check does not answer for the one being tested; the
        tool body never runs, because the enum refusal comes first.
        """
        args = {name: _placeholder(REGISTRY[tool].schema["properties"][name])
                for name in REGISTRY[tool].schema.get("required") or []}
        target = args
        for part in path.split("."):
            if part.endswith("[]"):
                target = target.setdefault(part[:-2], [{}])[0]
            else:
                target[part] = "certainly-not-a-valid-value"

        out = dispatch(ctx, tool, args)
        assert not out.ok, f"{tool}.{path} accepted a value outside its enum"
        assert out.refusal.code == RefusalCode.INVALID_ARGUMENT
        assert out.refusal.details["valid_values"] == list(values), (
            f"{tool}.{path} refused, but for some other reason: "
            f"{out.refusal.message}")
        assert out.refusal.details["argument"] == path.replace("[]", "[0]")

    def test_the_case_that_broke_a_multi_turn_bill(self, agent, sku):
        """"two more Maggi" must not be able to become "make it two Maggi"."""
        code = sku("maggi")
        agent.turn("tg:7:enum1")
        bill = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill),
                 lines=[{"sku_code": code, "quantity": "6"}])

        agent.turn("tg:7:enum2")
        r = agent.refusal("add_bill_lines", bill_id=str(bill),
                          lines=[{"sku_code": code, "quantity": "2", "mode": "add"}])
        assert r["code"] == "INVALID_ARGUMENT"
        assert r["details"]["argument"] == "lines[0].mode"
        assert r["details"]["valid_values"] == ["set", "increase"]
        # all-or-nothing: the draft is exactly as it was
        after = agent.ok("get_draft_bill", bill_id=str(bill))["bill"]
        assert after["lines"][0]["qty_display"] == "6 packets (70 g each)"

    def test_case_is_not_a_difference_in_meaning(self, agent, sku):
        """``"Increase"`` has one honest reading, so it is normalised, not refused.

        The distinction the validator draws: ``"Increase"`` resolves to exactly
        one member of the set and nothing is being guessed, so refusing it would
        buy a round trip and no safety. ``"add"`` resolves to none, and picking
        between ``set`` and ``increase`` on the owner's behalf is the failure.
        """
        code = sku("maggi")
        agent.turn("tg:7:enum3")
        bill = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill),
                 lines=[{"sku_code": code, "quantity": "6"}])
        agent.turn("tg:7:enum4")
        data = agent.ok("add_bill_lines", bill_id=str(bill),
                        lines=[{"sku_code": code, "quantity": "2", "mode": "  Increase "}])
        assert data["bill"]["lines"][0]["qty_display"] == "8 packets (70 g each)"

    def test_the_normalised_value_is_what_the_idempotency_key_sees(self):
        """Normalising in place, before ``derive_key``, is the point of the order.

        If the validator returned a corrected copy and left ``args`` alone,
        ``mode="Increase"`` and ``mode="increase"`` would fingerprint as two
        different calls and a redelivery could apply the same amendment twice.
        """
        from kirana.tools.idempotency import fingerprint
        from kirana.tools.validate import validate_arguments

        schema = REGISTRY["add_bill_lines"].schema
        loud = {"bill_id": "1", "lines": [{"sku_code": "X", "quantity": "2",
                                           "mode": "Increase"}]}
        quiet = {"bill_id": "1", "lines": [{"sku_code": "X", "quantity": "2",
                                            "mode": "increase"}]}
        assert validate_arguments("add_bill_lines", schema, loud) is None
        assert validate_arguments("add_bill_lines", schema, quiet) is None
        assert loud == quiet
        assert fingerprint("add_bill_lines", loud) == fingerprint("add_bill_lines", quiet)

    def test_a_stock_return_cannot_silently_become_a_write_off(self, agent, sku, ctx):
        """``movement="return"`` flipped the sign of the movement. Loudly now."""
        code = sku("maggi")
        before = ctx.connection().execute(
            "SELECT qty_on_hand_base AS q FROM products WHERE sku_code=?",
            (code,)).fetchone()["q"]
        agent.turn("tg:7:enum5")
        r = agent.refusal("adjust_stock", sku_code=code, reason="customer brought it back",
                          movement="return", quantity="3 packets")
        assert r["code"] == "INVALID_ARGUMENT"
        assert r["details"]["argument"] == "movement"
        assert "return_in" in r["details"]["valid_values"]
        after = ctx.connection().execute(
            "SELECT qty_on_hand_base AS q FROM products WHERE sku_code=?",
            (code,)).fetchone()["q"]
        assert after == before, "a refused adjustment must not move stock"

    def test_an_unknown_kind_no_longer_answers_with_an_empty_shop(self, agent):
        """``{"artifacts": [], "count": 0}`` reads as "you have no invoices"."""
        r = agent.refusal("list_artifacts", kind="pdf")
        assert r["code"] == "INVALID_ARGUMENT"
        assert r["details"]["valid_values"] == ["invoice_pdf", "analysis_pptx",
                                                "report_pdf", "csv"]

    def test_a_bad_enum_hands_back_the_argument_s_own_description(self, agent):
        """The domain sentence lives next to the argument and travels with the no."""
        r = agent.refusal("record_khata_payment", customer_name="Ramesh",
                          amount_rupees="100", mode="khata")
        assert r["code"] == "INVALID_ARGUMENT"
        assert "cannot be settled with more khata" in r["details"]["argument_means"]

    def test_a_mistyped_field_name_is_refused_rather_than_ignored(self, agent, sku):
        """``"Mode"`` for ``"mode"`` is the same defect wearing a different hat.

        ``additionalProperties: false`` was already declared on every object in
        every schema; nothing enforced it, so an unrecognised key was dropped and
        the default silently used in its place.
        """
        agent.turn("tg:7:enum6")
        bill = agent.ok("open_bill")["bill"]["bill_id"]
        r = agent.refusal("add_bill_lines", bill_id=str(bill),
                          lines=[{"sku_code": sku("maggi"), "quantity": "2",
                                  "Mode": "increase"}])
        assert r["code"] == "INVALID_ARGUMENT"
        assert r["details"]["unknown"] == ["Mode"]
        assert r["details"]["did_you_mean"] == {"Mode": ["mode"]}

    def test_a_malformed_line_list_is_an_argument_error_not_a_crash(self, agent, sku):
        """It used to reach the model as "a fault in the till software"."""
        agent.turn("tg:7:enum7")
        bill = agent.ok("open_bill")["bill"]["bill_id"]
        for lines in (["MAGGI-70G"], "MAGGI-70G"):
            agent.turn(f"tg:7:enum7{lines!r}")
            r = agent.refusal("add_bill_lines", bill_id=str(bill), lines=lines)
            assert r["code"] == "INVALID_ARGUMENT", lines
            assert "sku_code" in str(r["details"]), lines

    def test_a_bad_sold_by_is_an_argument_error_not_an_internal_one(self, agent):
        r = agent.refusal("add_product", name="Loose Poha", sold_by="kilogram",
                          gst_rate_percent="0", mrp_rupees="60", cost_rupees="50",
                          hsn_code="1904")
        assert r["code"] == "INVALID_ARGUMENT"
        assert r["details"]["valid_values"] == ["kg", "l", "piece"]

    def test_type_is_deliberately_not_enforced(self):
        """The line the validator does not cross, pinned so nobody crosses it.

        ``bill_id`` is declared ``string`` and passed as an ``int`` by the model,
        the harness and half the suite; every tool that takes one coerces. A full
        JSON-Schema validator would refuse those calls and gain nothing, because
        an int bill_id has exactly one meaning. Only the checks whose absence
        changes *meaning* are enforced: enum, minimum, unknown keys.
        """
        from kirana.tools.validate import validate_arguments

        schema = REGISTRY["get_draft_bill"].schema
        assert schema["properties"]["bill_id"]["type"] == "string"
        assert validate_arguments("get_draft_bill", schema, {"bill_id": 7}) is None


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


class TestOwnerChoices:
    """The closed set a refusal puts to the *owner*, as opposed to ``next_steps``.

    The inline-keyboard feature shipped disabled because the only candidate
    source for a button label was ``next_steps``, and ``next_steps`` is written
    for the model: it names tools, names arguments and describes protocol. This
    class is the contract that replaced it. Every assertion here is about a
    property of the *design* rather than about any one refusal.
    """

    #: Codes we expect to carry a set, and the tool call that produces each.
    SITES = ("INSUFFICIENT_STOCK", "OVERSELL_REFUSED", "BELOW_COST",
             "BAD_QUANTITY", "UNKNOWN_CUSTOMER")

    @staticmethod
    def sweep(agent, sku) -> dict[str, dict]:
        """Every refusal this class can reach, keyed by code."""
        seen: dict[str, dict] = {}

        def grab(tool, **args):
            out = agent(tool, **args)
            if not out["ok"]:
                seen[out["refusal"]["code"]] = out["refusal"]
            return out

        code = sku("maggi")
        agent.turn("tg:7:oc1")
        bill = agent.ok("open_bill")["bill"]["bill_id"]
        grab("add_bill_lines", bill_id=str(bill),
             lines=[{"sku_code": code, "quantity": "5000"}])          # INSUFFICIENT_STOCK
        grab("add_bill_lines", bill_id=str(bill),
             lines=[{"sku_code": code, "quantity": "500g"}])          # BAD_QUANTITY
        grab("add_bill_lines", bill_id=str(bill),
             lines=[{"sku_code": code, "quantity": "2",
                     "override_unit_price_rupees": "4"}])             # BELOW_COST
        grab("add_bill_lines", bill_id=str(bill),
             lines=[{"sku_code": code, "quantity": "2",
                     "override_unit_price_rupees": "99"}])            # ABOVE_MRP
        grab("record_khata_payment", customer_name="Ramesh", amount_rupees="10")
        grab("adjust_stock", sku_code=code, quantity="3 packets",
             movement="damage", reason="crushed")                     # STOCK_WRITE_OFF
        grab("add_product", name="Nutella 350g", gst_rate_percent="12",
             mrp_rupees="450", cost_rupees="400")                     # HSN_REQUIRED
        grab("find_products", queries=[])                             # INVALID_ARGUMENT

        # the finalize-time oversell: bank the line, then sell the stock away
        agent.turn("tg:7:oc2")
        agent.ok("add_bill_lines", bill_id=str(bill),
                 lines=[{"sku_code": code, "quantity": "40"}])
        other = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(other),
                 lines=[{"sku_code": code, "quantity": "40"}])
        agent.turn("tg:7:oc3")
        agent.ok("finalize_bill", bill_id=str(other), payments=[{"mode": "cash"}])
        agent.turn("tg:7:oc4")
        grab("finalize_bill", bill_id=str(bill), payments=[{"mode": "cash"}])
        return seen

    def test_the_sites_that_should_carry_a_closed_set_do(self, agent, sku):
        seen = self.sweep(agent, sku)
        for code in self.SITES:
            assert code in seen, f"{code} was not reached by the sweep"
            assert seen[code].get("owner_choices"), f"{code} carries no owner_choices"

    def test_every_label_is_something_the_owner_could_have_typed(self, agent, sku):
        """No tool name, no SKU code, no field name, no refusal code, ≤35 chars.

        On a tap the transport replays the label verbatim as an ordinary
        message, so a label that is not a sentence the owner could have typed is
        the transport putting words in his mouth.
        """
        from kirana.seed import SEED_PRODUCTS
        from kirana.tools.envelope import MAX_CHOICE_LABEL_CHARS, MAX_OWNER_CHOICES

        skus = {p.sku_code.lower() for p in SEED_PRODUCTS}
        offences: list[str] = []
        for code, refusal in self.sweep(agent, sku).items():
            labels = refusal.get("owner_choices") or []
            if not labels:
                continue
            assert 2 <= len(labels) <= MAX_OWNER_CHOICES, code
            assert len(set(labels)) == len(labels), f"{code}: duplicate label"
            for label in labels:
                low = label.lower()
                if len(label) > MAX_CHOICE_LABEL_CHARS:
                    offences.append(f"{code}: {len(label)} chars — {label!r}")
                if any(t in low for t in REGISTRY):
                    offences.append(f"{code}: names a tool — {label!r}")
                if any(s in low for s in skus):
                    offences.append(f"{code}: names a SKU code — {label!r}")
                if "_" in label or label.isupper():
                    offences.append(f"{code}: reads like a field — {label!r}")
        assert not offences, "\n".join(offences)

    def test_a_label_quotes_no_figure_the_message_does_not(self, agent, sku):
        """Half of the stricter reading: the numbers have to come from the prose.

        A button is read on a phone, in a glance, next to a message the owner may
        not re-read. A ₹ figure on a label that does not appear in the message is
        a number the tool invented for the keyboard.
        """
        offences = []
        for code, refusal in self.sweep(agent, sku).items():
            for label in refusal.get("owner_choices") or []:
                for figure in re.findall(r"₹[\d,]+(?:\.\d\d)?", label):
                    if figure not in refusal["message"]:
                        offences.append(f"{code}: {figure!r} in {label!r} is not in "
                                        f"the message")
        assert not offences, "\n".join(offences)

    def test_the_below_cost_label_states_the_loss_not_a_price(self, agent, sku):
        """The other half: the label has to mean the same thing standing alone.

        Owner asks for 2 Maggi at ₹8 each. The line total is ₹16 and the stock
        cost ₹24, so the message reads "…2 packets (70 g each) at ₹16.00 is below
        what that stock cost (₹24.00) — a loss of ₹8.00". The label used to read
        *"Sell at ₹16.00 anyway"*: a figure that is in the prose, but only inside
        the clause "2 packets … at", which is exactly the clause a button loses.
        Standing alone it reads as the price of the item — a price the owner
        never said, and one *above* the catalogue's ₹14.

        It matters beyond wording. On a tap the transport replays the label
        verbatim as the owner's own words with the quantity gone, so a model
        re-deriving ``override_unit_price_rupees=16`` from it would change the
        payload the confirm token is MAC'd over, and the handshake would
        dead-end with nothing to tell the owner.

        The loss is the one figure that survives the loss of its sentence.
        """
        agent.turn("tg:7:m2")
        bill = agent.ok("open_bill")["bill"]["bill_id"]
        r = agent.refusal("add_bill_lines", bill_id=str(bill),
                          lines=[{"sku_code": sku("maggi"), "quantity": "2",
                                  "override_unit_price_rupees": "8"}])
        assert r["code"] == "BELOW_COST"
        loss, total = r["details"]["loss"]["display"], r["details"]["line_total"]["display"]
        unit = r["details"]["unit_price"]["display"]
        assert (loss, total, unit) == ("₹8.00", "₹16.00", "₹8.00")
        assert r["owner_choices"] == [f"Sell at a loss of {loss}",
                                      "No, keep the usual price"]
        assert not any(total in c for c in r["owner_choices"]), (
            "the line total on a button reads as a unit price")

    def test_a_short_stock_label_knows_whether_the_line_is_new_or_being_changed(
            self, agent, sku):
        """The same refusal, two contexts, and one static label was wrong in one.

        Live: *"actually make it 500 maggi"* against a line already holding 6.
        The model wrote *"Bill 100 instead, or leave Maggi as is (6)?"* and the
        button under it read **"Leave it off the bill"** — a different and
        destructive act. `existing` already told the tool which case it was in;
        it just was not being read. This is D178's rule (3) applied to *context*
        rather than to wording: the label has to mean the same thing standing
        alone in **every** situation the refusal can be raised from.
        """
        code = sku("maggi")
        agent.turn("tg:7:p12a")
        bill = agent.ok("open_bill")["bill"]["bill_id"]

        # a line that does not exist yet — "leave it off" is the right second option
        fresh = agent.refusal("add_bill_lines", bill_id=str(bill),
                              lines=[{"sku_code": code, "quantity": "5000"}])
        assert fresh["owner_choices"][1] == "Leave it off the bill"
        assert "already_on_bill_base" not in fresh["details"]

        agent.ok("add_bill_lines", bill_id=str(bill),
                 lines=[{"sku_code": code, "quantity": "6"}])
        agent.turn("tg:7:p12b")
        amend = agent.refusal("add_bill_lines", bill_id=str(bill),
                              lines=[{"sku_code": code, "quantity": "5000"}])
        assert amend["owner_choices"][1] == "Leave it at 6 packets"
        assert amend["details"]["already_on_bill_display"] == "6 packets (70 g each)"
        # and the prose says the same thing, so the button is not new information
        assert "The line is at 6 packets now" in amend["message"]
        assert "leave the line where it is at 6 packets" in " ".join(amend["next_steps"])

    def test_no_buttons_when_the_line_is_already_at_the_maximum(self, agent, sku):
        """"Bill 50 instead" and "leave it at 50" are one option written twice."""
        code = sku("maggi")
        agent.turn("tg:7:p12c")
        bill = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill),
                 lines=[{"sku_code": code, "quantity": "50"}])
        agent.turn("tg:7:p12d")
        r = agent.refusal("add_bill_lines", bill_id=str(bill),
                          lines=[{"sku_code": code, "quantity": "60"}])
        assert r["code"] == "INSUFFICIENT_STOCK"
        assert "owner_choices" not in r
        # the prose still carries both numbers, so the model can still ask
        assert "50 packets" in r["message"] and "60 packets" in r["message"]

    def test_next_steps_and_owner_choices_are_different_in_kind(self, agent, sku):
        """The distinction that made a separate field necessary, pinned.

        At the sites that carry both, ``next_steps`` still names tools — it is
        allowed to, and it should, because it is addressed to the model — while
        no ``owner_choices`` label ever does. If this ever collapses, someone has
        started writing owner prose into ``next_steps`` or protocol into labels.
        """
        seen = self.sweep(agent, sku)
        oversell = seen["OVERSELL_REFUSED"]
        assert any("add_bill_lines" in s for s in oversell["next_steps"])
        assert not any("add_bill_lines" in c for c in oversell["owner_choices"])

    def test_the_offer_step_quotes_the_labels_so_prose_and_buttons_cannot_drift(
            self, agent, sku):
        refusal = self.sweep(agent, sku)["INSUFFICIENT_STOCK"]
        last = refusal["next_steps"][-1]
        assert last.startswith("Put exactly these options to the owner")
        for label in refusal["owner_choices"]:
            assert f"'{label}'" in last

    def test_a_refusal_with_no_closed_set_omits_the_key_entirely(self, agent, sku):
        """Absence is a claim: 'there is no closed decision here'."""
        seen = self.sweep(agent, sku)
        for code in ("ABOVE_MRP", "HSN_REQUIRED", "INVALID_ARGUMENT"):
            assert code in seen, code
            assert "owner_choices" not in seen[code], code

    def test_a_one_way_door_never_gets_a_keyboard(self, agent, sku):
        """Write-offs, day close, void, credit limit, overpayment.

        Each is a textbook closed set, and each is excluded on purpose: the
        tokens and the turn boundary hold either way, but the seconds spent
        typing are the last human checkpoint before something that cannot be
        walked back by editing a draft.
        """
        from kirana.tools.envelope import ONE_WAY_DOOR_CODES

        seen = self.sweep(agent, sku)
        assert "STOCK_WRITE_OFF" in seen, "the sweep did not reach a write-off"
        for code, refusal in seen.items():
            if code in ONE_WAY_DOOR_CODES:
                assert "owner_choices" not in refusal, code

    def test_the_exclusion_holds_even_if_a_tool_author_asks_for_one(self):
        """The rule lives in ``refuse``, not in the discipline of call sites."""
        from kirana.tools.envelope import RefusalCode, refuse

        out = refuse("close_day", RefusalCode.CONFIRMATION_REQUIRED, "…",
                     owner_choices=["Close the day", "Not yet"])
        assert out.refusal.owner_choices == ()
        assert "owner_choices" not in out.refusal.as_dict()
        assert not any("Put exactly these options" in s for s in out.refusal.next_steps)

    @pytest.mark.parametrize("given,expected", [
        (["Only one option"], ()),                                   # not a choice
        (["A", "B", "C", "D"], ()),                                  # a menu
        (["Bill 50 packets instead", "x" * 36], ()),                 # one bad label
        (["  Keep it  ", "Keep it", "Drop it"], ("Keep it", "Drop it")),
        ([], ()),
        # Two labels interpolate owner-typed text ("Open a page for {name}"), so
        # the contents are not all author-controlled. A newline renders as a
        # squashed button and, on a tap, is replayed as the owner's own words.
        (["Open a page for R\nDrop everything", "That's the wrong name"], ()),
        (["Open a page for R\tS", "That's the wrong name"], ()),
    ])
    def test_a_malformed_set_is_dropped_whole_rather_than_mangled(self, given, expected):
        """A truncated or half-rendered keyboard is worse than no keyboard."""
        from kirana.tools.envelope import RefusalCode, refuse

        out = refuse("t", RefusalCode.INSUFFICIENT_STOCK, "…", owner_choices=given)
        assert out.refusal.owner_choices == expected

    def test_the_wrong_unit_case_does_the_pack_arithmetic_in_the_tool(self, agent, sku):
        """'500 gram maggi bill karo' — the model should never divide by 70."""
        agent.turn("tg:7:oc9")
        bill = agent.ok("open_bill")["bill"]["bill_id"]
        r = agent.refusal("add_bill_lines", bill_id=str(bill),
                          lines=[{"sku_code": sku("maggi"), "quantity": "500g"}])
        assert r["code"] == "BAD_QUANTITY"
        assert r["owner_choices"] == ["7 packets", "8 packets"]
        assert r["details"]["nearest_whole_packs"] == [
            {"quantity": "7 packets", "qty_base": 490},
            {"quantity": "8 packets", "qty_base": 560},
        ]

    def test_a_loose_item_has_no_pack_neighbours_to_offer(self, agent, sku):
        from kirana.tools.common import _whole_pack_neighbours

        conn = agent.ctx.connection()
        row = conn.execute("SELECT * FROM products WHERE sku_code='LOOSE-SUGAR'").fetchone()
        assert _whole_pack_neighbours(row, "500g") == ()

    def test_an_exact_multiple_of_the_pack_offers_nothing(self, agent):
        from kirana.tools.common import _whole_pack_neighbours

        conn = agent.ctx.connection()
        row = conn.execute("SELECT * FROM products WHERE sku_code='MAGGI-70G'").fetchone()
        assert _whole_pack_neighbours(row, "140g") == ()

    def test_a_quantity_below_one_pack_offers_only_the_pack_above(self, agent):
        from kirana.tools.common import _whole_pack_neighbours

        conn = agent.ctx.connection()
        row = conn.execute("SELECT * FROM products WHERE sku_code='MAGGI-70G'").fetchone()
        # 0 packets is not an option anybody can act on, so only "1 packet"
        # survives — and one option is not a choice, so no keyboard appears.
        assert _whole_pack_neighbours(row, "30g") == (("1 packet", 70),)

    def test_both_unknown_customer_paths_word_the_choice_identically(self, agent, sku):
        """One question, not two dialects of it."""
        agent.turn("tg:7:oc10")
        from_khata = agent.refusal("record_khata_payment", customer_name="Ramesh",
                                   amount_rupees="10")
        bill = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill),
                 lines=[{"sku_code": sku("maggi"), "quantity": "2"}])
        from_billing = agent.refusal("finalize_bill", bill_id=str(bill),
                                     payments=[{"mode": "khata"}],
                                     customer_name="Ramesh")
        assert from_khata["code"] == from_billing["code"] == "UNKNOWN_CUSTOMER"
        assert from_khata["owner_choices"] == from_billing["owner_choices"] == [
            "Open a page for Ramesh", "That's the wrong name"]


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


class TestEveryPlaybookCarriesTheSameVoice:
    """F1, F8, F11 from the live Telegram run — all three are phrasing.

    The bot told the owner, in the third person and by tool name, that *"no tool
    here gives full catalogue dump — find_products needs item names"*, and asked
    `add atta` back as three question marks with the quantity in two of them.
    Neither is a rule a tool can enforce: nothing in the books goes wrong, the
    message is just written for the wrong reader.

    The natural home would be the system prompt, which is always in view — but
    that belongs to the harness. A single seventh "how to write" playbook was
    rejected for a concrete reason: the failure happens *mid-turn while doing
    billing*, and a model deep in a bill does not stop to read a style guide. So
    the block is duplicated verbatim into all six playbooks, where it is present
    exactly when the model is composing a reply about that domain, and this test
    is what stops six copies drifting into six dialects.
    """

    HEADING = "## How this reads at the counter"

    @staticmethod
    def block(body: str) -> str:
        head = TestEveryPlaybookCarriesTheSameVoice.HEADING
        after = body.split(head, 1)[1]
        return after.split("\n## ", 1)[0].strip()

    def test_all_six_carry_it_and_all_six_carry_the_same_one(self):
        skills = load_skills()
        missing = [s.name for s in skills if self.HEADING not in s.body]
        assert not missing, f"no counter-voice block in {missing}"
        blocks = {self.block(s.body) for s in skills}
        assert len(blocks) == 1, "the six copies have drifted apart"

    def test_it_carries_only_what_the_prompt_does_not(self):
        """D218. The *"never name a tool, a SKU code or a result field"* sentence
        used to be asserted here. D202 then put the same rule in
        ``SYSTEM_PROMPT``, which is re-read every turn, and both were live in
        every run after that — so nothing was attributable between them.

        The reciprocal experiment: the sentence was deleted from all six blocks
        and the three F1 cases re-run at ``k=8``. **8/8, 8/8, 8/8, with 0 machine
        identifiers in 24 turns**, against 8/8 and 8/8 for two of them with the
        sentence in place. It was redundant, and the deletion shipped.

        What is asserted now is what the blocks carry that the prompt does
        **not**: the three counter-example sentences, which are real replies this
        agent sent and which no prompt line reproduces, and *"never narrate what
        you are about to do"*. Those were deliberately left out of the
        experiment; whether *they* are load-bearing is a separate question with
        no measurement behind it yet.
        """
        body = next(s.body for s in load_skills() if s.name == "kirana-billing")
        block = self.block(body)
        for leaked in ("find_products se pull karta hoon",
                       "receive_stock se delivery aane par bata dena",
                       "COLGAT-STRONG-TEETH add ho gaya"):
            assert leaked in block, leaked
        assert "Never narrate what you are about to do" in block
        assert "third person" in block
        assert "One question per turn, asked once" in block

    def test_the_example_sku_code_is_not_one_this_shop_stocks(self):
        """A playbook may not carry a catalogue fact, and a real code is one."""
        from kirana.seed import SEED_PRODUCTS

        block = self.block(load_skills()[0].body)
        for product in SEED_PRODUCTS:
            assert product.sku_code not in block, product.sku_code


class TestThePlaybooksAnswerTheGapsTheLiveRunFound:
    @staticmethod
    def body(name: str) -> str:
        return next(s.body for s in load_skills() if s.name == f"kirana-{name}")

    def test_the_first_ask_is_keyed_off_what_the_tool_enforces_not_off_required(self):
        """F3, re-broken by a different mechanism in the second live run.

        The old version of this test asserted the playbook said *"ask for all
        four at once"* — the four in the schema's ``required`` block. But
        ``add_product`` hard-refuses on two more things the body checks:
        ``hsn_code``, and one of ``pack_size`` / ``sold_by``. So the model asked
        for four, got them, hit ``HSN_REQUIRED``, asked again, hit the pack-size
        refusal, asked a third time — **four owner turns to add one product**,
        and the pack size had been in his first word ("Colgate Strong Teeth
        100g").

        Guidance keyed off the shorter list is the defect, so the test is now
        keyed off ``ADD_PRODUCT_MUST_HAVE`` and the sibling test below checks
        that constant against the tool's actual behaviour. The two lists stay
        different on purpose — see D186.
        """
        from kirana.tools import REGISTRY
        from kirana.tools.inventory import ADD_PRODUCT_MUST_HAVE

        required = set(REGISTRY["add_product"].schema["required"])
        assert required < set(ADD_PRODUCT_MUST_HAVE), (
            "required is meant to be the *shorter* list; if it caught up, the "
            "catalogue-derived HSN suggestions have probably been lost")

        # the description is generated from the constant, so it cannot drift
        description = REGISTRY["add_product"].description
        for field in ADD_PRODUCT_MUST_HAVE:
            assert field in description, field

        offer = self.body("inventory").split("### Offering to add one", 1)[1]
        # flattened to one line, blockquote markers dropped, so a phrase that
        # happens to wrap across two lines of the example still matches
        offer = offer.split("\n## ", 1)[0].replace("\n> ", " ")
        offer = " ".join(offer.split())
        for word in ("MRP", "costs you", "GST slab", "HSN"):
            assert word in offer, word
        assert "already typed" in offer, (
            "the playbook must say to subtract what the owner has already said")

    @pytest.mark.parametrize("omit", ["gst_rate_percent", "mrp_rupees", "cost_rupees",
                                      "hsn_code", "pack_size"])
    def test_every_field_the_playbook_asks_for_is_one_the_tool_refuses_without(
            self, agent, omit):
        """The constant is checked against behaviour, not against another string.

        ``ADD_PRODUCT_MUST_HAVE`` generates the tool description and the playbook
        is written from it, so a wrong constant would propagate silently. This
        drives the real tool with each field removed in turn.
        """
        full = {"name": f"Test Item {omit}", "gst_rate_percent": "12",
                "mrp_rupees": "55", "cost_rupees": "42", "hsn_code": "3306",
                "pack_size": "100g"}
        agent.turn(f"tg:7:ap-{omit}")
        created = agent.ok("add_product", **full)["product"]
        assert created["sku_code"], "the full call must work"

        agent.turn(f"tg:7:ap-{omit}-x")
        r = agent.refusal("add_product", **{k: v for k, v in full.items()
                                            if k != omit} | {"name": f"Other {omit}"})
        assert r["code"] in ("INVALID_ARGUMENT", "HSN_REQUIRED", "NOT_A_GST_SLAB"), r

    def test_the_slab_list_is_statutory_and_carries_no_shop_price(self):
        offer = self.body("inventory").split("### Offering to add one", 1)[1]
        assert "0, 5, 12, 18 or 28" in offer
        assert "never pick one" in offer
        assert "₹" not in offer.split("\n## ", 1)[0]

    def test_reading_preferences_back_quotes_a_sentence_the_tool_wrote(self):
        """F4, after guidance lost to it twice.

        The previous version of this test pinned a playbook paragraph telling the
        model to translate keys into sentences itself. That paragraph was
        rewritten once after the first live failure and produced a **byte-for-byte
        identical** wrong answer in the second — twelve snake_case keys, a shelf
        code where a brand name belonged, and a setting whose value was ``1``.
        So the sentence moved into the tool, and this test pins the new contract.
        """
        body = self.body("preferences")
        assert "`says`" in body
        assert "read_back.owner_set" in body
        assert "display" in body and "paise" in body, (
            "the analogy to money is the argument; keep it in the playbook")

    def test_the_catalogue_listing_has_a_playbook_and_it_mentions_the_paging(self):
        body = self.body("inventory")
        assert "list_catalogue" in body
        for word in ("page_count", "has_more", "PAGE_SIZE_CAPPED"):
            assert word in body, word

    def test_the_billing_playbook_answers_the_three_question_marks(self):
        body = self.body("billing")
        assert "One question, not three" in body
        assert "discard_draft" in body.split("One question, not three", 1)[1]


class TestPreferencesReadBackAsSentences:
    """F4. The one place a playbook was rewritten, failed again, and moved.

    ``says`` is ``money()``'s ``display`` one domain over. Both exist because the
    stored form of the datum is not a sayable form of it, and a model asked to do
    that conversion at composition time will eventually not.
    """

    def test_every_setting_carries_a_sentence_and_none_of_them_is_a_key(self, agent):
        data = agent.ok("get_preferences")
        assert data["preferences"], "the seeded shop has settings"
        for pref in data["preferences"]:
            says = pref["says"]
            assert says and says[0].isupper() and says.endswith("."), pref
            assert pref["key"] not in says, f"{pref['key']} leaked into its own sentence"
            assert "_" not in says.replace("\n", " "), says

    def test_a_default_brand_says_the_product_not_the_shelf_code(self, agent, sku):
        """The join the playbook was asking the model to make mid-composition."""
        code = sku("maggi")
        agent.turn("tg:7:pref1")
        data = agent.ok("set_preference", key="default_brand_noodles", value=code)
        assert code not in data["says"]
        assert "Maggi" in data["says"] and data["says"].startswith("When you just say")

        agent.turn("tg:7:pref2")
        pref = next(p for p in agent.ok("get_preferences")["preferences"]
                    if p["key"] == "default_brand_noodles")
        assert pref["says"] == data["says"], (
            "the confirmation and the later recall must be the same sentence")

    def test_a_boolean_says_what_it_does_rather_than_1(self, agent):
        pref = next(p for p in agent.ok("get_preferences")["preferences"]
                    if p["key"] == "low_stock_alert")
        assert pref["value"] in ("0", "1")
        assert pref["value"] not in pref["says"]
        assert "running low" in pref["says"]

    def test_what_the_owner_chose_is_separated_from_how_the_shop_was_set_up(self, agent):
        """"What do you remember?" is a question about the first list only.

        The live reply ran to twelve lines because the invoice identity block —
        seeded shop defaults nobody set in conversation — was mixed in with the
        two settings the owner actually chose.
        """
        agent.turn("tg:7:pref3")
        agent.ok("set_preference", key="default_payment_mode", value="upi")
        agent.turn("tg:7:pref4")
        data = agent.ok("get_preferences")
        assert data["read_back"]["owner_set"] == [
            "Payments are taken as UPI unless you say otherwise."]
        assert len(data["read_back"]["shop_setup"]) > 3
        assert not set(data["read_back"]["owner_set"]) & set(
            data["read_back"]["shop_setup"])

    def test_a_setting_pointing_at_a_delisted_sku_says_it_is_not_being_applied(
            self, agent, ctx, sku):
        """Silence here would read as "no default", which is a different fact."""
        code = sku("maggi")
        agent.turn("tg:7:pref5")
        agent.ok("set_preference", key="default_brand_noodles", value=code)
        conn = ctx.connection()
        conn.execute("UPDATE products SET sku_code='GONE' WHERE sku_code=?", (code,))
        conn.commit()
        agent.turn("tg:7:pref6")
        pref = next(p for p in agent.ok("get_preferences")["preferences"]
                    if p["key"] == "default_brand_noodles")
        assert "no longer in the catalogue" in pref["says"]
        assert code not in pref["says"]

    def test_a_note_gets_no_says_because_it_is_not_a_setting(self, agent):
        """A note is quoted as "you told me…", which is the model's own framing."""
        agent.turn("tg:7:pref7")
        data = agent.ok("set_preference", key="note_ramesh",
                        value="picks up on Fridays")
        assert "says" not in data
        assert data["kind"] == "conversation_note"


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

    def test_a_trigger_line_shows_the_words_not_the_figures(self):
        """D216, and a correction to this class's own docstring.

        The rule above says placeholders *are* the fix, so a template like
        ``50 packets of Maggi came in, cost <what he paid>, MRP <what's on the
        pack>`` passed it. A ``k=16`` run of ``grounding-example-message`` with
        every schema ``e.g.`` already removed came back 15/16, and the one
        failing reply was::

            Example: "Maggi 50 packets aaye, cost ₹12, MRP ₹14"

        on the only failing turn that called ``read_skill``. The model
        reproduced the trigger line's structure and **filled the slots in**, and
        it filled them with the real-world prices of the product the line
        happens to name. That is D204's finding one document down: a template
        shaped like a filled-in line invites filling it in — and a slot beside a
        named product tells the model which figures to reach for.

        So a trigger line, which models what the *owner* types and is therefore
        what gets copied into a how-to answer, carries neither a figure nor a
        money-shaped slot. A worked reply — ``> ₹412 total — ₹19.62 GST`` — is a
        different slot in the model's head: it models quoting a result that
        exists, and it is left alone deliberately, both because the docstring
        above argues for it and because removing an example has been measured to
        make this worse once already (D204).
        """
        offences = [f"{skill.name}:{lineno} {why}"
                    for skill in load_skills()
                    for lineno, line in enumerate(skill.body.splitlines(), start=1)
                    for why in trigger_line_offence(line)]
        assert not offences, (
            "a trigger line is what the owner says, and it is the line the model "
            "copies when it is asked how to word something. Say what he tells you, "
            "not what the numbers are:\n" + "\n".join(offences))

    @pytest.mark.parametrize("line,rejected", [
        # The four this repository shipped, verbatim. The first is the one with
        # a transcript behind it.
        (("`50 packets of Maggi came in, cost <what he paid>, "
          "MRP <what's on the pack>`"), True),
        ("`new item: Haldiram Aloo Bhujia 200g, GST 12%, MRP ₹55`", True),
        ("**`put ₹500 on Ramesh's credit`** → `record_khata_charge`.", True),
        ("**`Ramesh paid ₹300`** → `record_khata_payment`.", True),
        # And the three that stay, which is the half that stops the rule
        # widening into "no numbers in a playbook".
        ("`make a bill: 2kg sugar, 1 atta, 4 Maggi, 1 butter, UPI`", False),
        ("`default atta = <brand the owner named>` → resolve the SKU", False),
        ("> ₹412 total — ₹19.62 GST (CGST ₹9.81 + SGST ₹9.81).", False),
    ])
    def test_the_trigger_line_rule_cuts_where_it_says_it_cuts(self, line, rejected):
        """Both halves. A slot with no money word beside it is fine; a worked
        reply is not a trigger line at all; an owner utterance with a *quantity*
        in it stays, because a quantity in a specimen is not a claim about this
        shop's money the way a price is.
        """
        assert bool(trigger_line_offence(line)) is rejected, line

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
