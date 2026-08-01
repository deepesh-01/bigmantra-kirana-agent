"""Regenerate everything in ``docs/samples/``.

    .venv/bin/python docs/samples/generate.py

The samples are committed so the artifacts can be reviewed without running the
bot. That only means anything if they were produced by the code as it stands,
so this script exists rather than a remembered sequence of manual calls: every
file below comes out of a freshly seeded database, driven through
``kirana.tools.dispatch`` — the same entry point the model uses — with no
hand-written payloads anywhere.

The one exception is the branded invoice, which is rendered directly through
``render_invoice(..., template="branded")`` because ``create_invoice_pdf`` has
no template argument. It uses the payload the tool built for the plain one, so
the two differ only in the skin.

Everything is dated to the day it is run: the invoice's ``business_date`` and
the deck's period come from the database's own IST clock. Regenerating on a
different day therefore produces the same documents with different dates, which
is correct — the renderers read no clock, the *ledger* does.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from kirana.artifacts.invoice_pdf import render_invoice
from kirana.db import connect
from kirana.migrate import migrate
from kirana.seed import seed
from kirana.tools import ToolContext, dispatch
from kirana.tools.documents import build_invoice_payload

HERE = Path(__file__).resolve().parent

# A plausible day at the counter. The order matters: it fixes the invoice
# serials, and four of these bills are the four invoice samples.
#
# Quantities are chosen so the day's trade — not a stocktake fiddle — leaves
# Maggi, Amul Butter and Dairy Milk at or below their reorder levels, which is
# what makes the stock slide worth looking at.
DAY: list[dict[str, Any]] = [
    {"sample": "invoice-mixed-slabs", "mode": "upi", "reference": "UPI/412233998877",
     "lines": [("LOOSE-SUGAR", "2kg"), ("AASH-ATTA-5KG", "1"), ("MAGGI-70G", "6"),
               ("AMUL-BUTTER-100G", "1"), ("PARLEG-250G", "3"),
               ("TATA-SALT-1KG", "2")]},
    {"sample": "invoice-wholly-exempt", "mode": "cash",
     "lines": [("LOOSE-RICE-SONA", "5kg"), ("TATA-SALT-1KG", "2"),
               ("LOOSE-TOOR-DAL", "1kg")]},
    {"sample": "invoice-khata-credit", "mode": "khata", "customer": "Ramesh Tailor",
     "lines": [("FORT-SUNFLOWER-1L", "1"), ("SURF-EXCEL-1KG", "1"),
               ("LIFEBUOY-125G", "4")]},
    {"mode": "card",
     "lines": [("AMUL-BUTTER-100G", "10"), ("DAIRYMILK-50G", "12")]},
    {"mode": "upi", "reference": "UPI/551900314422",
     "lines": [("MAGGI-70G", "20"), ("PARLEG-250G", "5")]},
    {"sample": "invoice-round-off", "mode": "cash",
     "lines": [("LOOSE-RICE-SONA", "1.2kg"), ("LOOSE-TOOR-DAL", "300g"),
               ("LOOSE-SUGAR", "750g")]},
    {"mode": "cash",
     "lines": [("EGGS-DOZEN", "2"), ("AMUL-TAAZA-500ML", "4")]},
    {"mode": "upi", "reference": "UPI/778102244190",
     "lines": [("AMUL-BUTTER-100G", "12"), ("DAIRYMILK-50G", "18")]},
    {"mode": "card",
     "lines": [("LOOSE-ATTA", "3kg"), ("LOOSE-RICE-SONA", "4kg")]},
    {"mode": "cash",
     "lines": [("MAGGI-70G", "22"), ("LIFEBUOY-125G", "6"), ("SURF-EXCEL-1KG", "2")]},
]


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="kirana-samples-"))
    db_path = work / "samples.db"
    conn = connect(db_path)
    migrate(conn)
    seed(conn)
    conn.close()

    ctx = ToolContext(owner_id="7", db_path=db_path, actor="samples",
                      artifacts_dir=work / "artifacts")
    step = [0]

    def call(tool: str, **args: Any) -> dict[str, Any]:
        step[0] += 1
        ctx.begin_turn(f"samples:{step[0]}")
        out = json.loads(dispatch(ctx, tool, args).to_json())
        if not out["ok"]:
            raise SystemExit(f"{tool} refused: {out['refusal']}")
        return out["data"]

    call("create_customer", name="Ramesh Tailor")

    written: list[tuple[str, int]] = []
    mixed_bill_id: int | None = None

    for bill in DAY:
        extra = ({"customer_name": bill["customer"]} if bill.get("customer") else {})
        bill_id = call("open_bill", **extra)["bill"]["bill_id"]
        call("add_bill_lines", bill_id=str(bill_id),
             lines=[{"sku_code": sku, "quantity": qty} for sku, qty in bill["lines"]])
        payment: dict[str, Any] = {"mode": bill["mode"]}
        if bill.get("reference"):
            payment["reference"] = bill["reference"]
        call("finalize_bill", bill_id=str(bill_id), payments=[payment], **extra)

        if not bill.get("sample"):
            continue
        made = call("create_invoice_pdf", bill_id=str(bill_id))
        dest = HERE / f"{bill['sample']}.pdf"
        shutil.copyfile(made["path"], dest)
        written.append((dest.name, made["bytes"]))
        if bill["sample"] == "invoice-mixed-slabs":
            mixed_bill_id = bill_id

    # the branded template, from the same payload as the plain mixed-slab bill
    assert mixed_bill_id is not None
    conn = ctx.connection()
    row = conn.execute("SELECT * FROM bills WHERE id=?", (mixed_bill_id,)).fetchone()
    branded = HERE / "invoice-branded.pdf"
    render_invoice(build_invoice_payload(ctx, conn, row), branded, template="branded")
    written.append((branded.name, branded.stat().st_size))

    deck = call("create_analysis_deck")
    dest = HERE / "analysis-deck.pptx"
    shutil.copyfile(deck["path"], dest)
    written.append((dest.name, deck["bytes"]))

    print(f"{deck['headline']['bill_count']} bills, "
          f"{deck['headline']['total_sales_display']} taken, "
          f"period {deck['period']['label']}")
    for sentence in deck["insights"]:
        print(f"  · {sentence}")
    print()
    for name, size in written:
        print(f"  {name:32} {size:>7,} bytes")

    ctx.close()
    shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
