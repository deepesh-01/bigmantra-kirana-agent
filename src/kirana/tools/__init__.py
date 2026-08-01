"""The capability surface: the tools the model composes to run the shop.

Importing this package registers every tool. The harness needs three things
from here and nothing else::

    from kirana.tools import ToolContext, build_kirana_server, allowed_tools, skill_index

    ctx = ToolContext(owner_id=str(update.effective_user.id))
    options = ClaudeAgentOptions(
        mcp_servers={"kirana": build_kirana_server(ctx)},
        allowed_tools=allowed_tools(),          # nothing but mcp__kirana__*
        system_prompt=PROMPT + "\\n\\n" + skill_index(),
        setting_sources=None,
    )
    ctx.begin_turn(f"tg:{chat_id}:{update.update_id}", owner_id=...)

``begin_turn`` is the only per-message call, and it is what makes idempotency
work: the turn key is derived from the Telegram update id by the transport, and
the mutating calls inside a turn are numbered against it, so a redelivered update
produces the same keys and the effects are not applied twice — even if the model
words itself differently on the second pass. It is also the turn boundary for the
counter itself: ``begin_turn`` releases the previous turn's scope, so a counter
cannot outlive the turn it counts.

No tool schema advertises ``idempotency_key``, and a key the model supplies
anyway is refused rather than honoured. Replay protection is the transport's to
set. Full account in ``docs/HARNESS.md`` §4.

Skills, in the order a request usually touches them:

===============  ==============================================================
inventory        find_products, get_stock_ledger, get_low_stock, receive_stock,
                 add_product, adjust_stock
billing          open_bill, get_draft_bill, add_bill_lines, remove_bill_lines,
                 discard_draft, finalize_bill, void_bill
khata            find_customers, create_customer, record_khata_charge,
                 record_khata_payment, get_khata_statement
reporting        get_sales_summary, get_gst_summary, close_day
documents        create_invoice_pdf, create_analysis_deck, list_artifacts
preferences      get_preferences, set_preference
meta             read_skill
===============  ==============================================================

The reasoning behind every boundary and every argument is in ``docs/TOOLS.md``.
"""

from __future__ import annotations

from . import billing as _billing  # noqa: F401
from . import documents as _documents  # noqa: F401

# Importing for the side effect of registration. Order fixes the order the tools
# are advertised in, which is the order a request usually needs them.
from . import inventory as _inventory  # noqa: F401
from . import khata as _khata  # noqa: F401
from . import preferences as _prefs  # noqa: F401
from . import reporting as _reporting  # noqa: F401
from . import skills as _skills  # noqa: F401
from .context import ToolContext
from .envelope import Refusal, RefusalCode, ToolResult, to_mcp
from .registry import REGISTRY, ToolSpec, allowed_tools, build_kirana_server, dispatch
from .skills import load_skills, skill_index

__all__ = [
    "REGISTRY",
    "Refusal",
    "RefusalCode",
    "ToolContext",
    "ToolResult",
    "ToolSpec",
    "allowed_tools",
    "build_kirana_server",
    "dispatch",
    "load_skills",
    "skill_index",
    "to_mcp",
]
