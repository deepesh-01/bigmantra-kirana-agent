"""Seed catalogue: real Indian SKUs, real HSN codes, real slabs.

HONESTY NOTE - read before trusting a number in this file
=========================================================
Two classes of value here have different confidence levels, and they are tagged
per row so nobody has to guess:

``hsn`` and ``gst_rate_bp``
    Taken from the GST tariff (Notification 1/2017-Central Tax (Rate) schedules
    and Notification 2/2017 for the exempt list), as amended up to the
    18 July 2022 "pre-packaged and labelled" changes. Each row carries a
    ``note`` giving the reasoning. Where the classification is genuinely
    arguable the note says so rather than projecting false confidence. **No HSN
    code in this file was invented to look plausible.** See docs/DOMAIN.md
    "HSN codes and what we could not verify".

``mrp_paise`` / ``cost_paise``
    **Plausible, not verified.** These are street prices from memory, not a
    price list. They are realistic to within a few rupees, which is enough for a
    demo and for the arithmetic to be checkable, but they are not authoritative
    and are not presented as such. The two figures the brief itself supplies
    (Maggi cost ₹12 / MRP ₹14, Amul Butter 100g MRP ₹62) are used verbatim.

RATE-REGIME CAVEAT
==================
The slabs below follow the regime the brief describes ("packaged staples 5%,
FMCG like chocolates/soaps 12-18%"). A GST rate rationalisation took effect on
22 September 2025 which moved a number of these items - notably butter,
biscuits and detergents/soaps - down to 5%. We have seeded to the brief's stated
regime and flagged the divergence in docs/QUESTIONS_FOR_BIGMANTRA.md rather than
quietly picking one. Because ``bill_items`` snapshots the slab at bill time, a
rate revision is a one-row UPDATE per product and does not rewrite history.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field

from .db import connect, transaction
from .money import rupees

__all__ = ["SEED_PREFS", "SEED_PRODUCTS", "SeedProduct", "normalize_name", "seed"]


def normalize_name(text: str) -> str:
    """Lowercase, collapse punctuation and whitespace. Used for lookup keys."""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


@dataclass(frozen=True, slots=True)
class SeedProduct:
    sku_code: str
    name: str
    brand: str | None
    category: str
    dimension: str            # mass | volume | count
    is_loose: bool
    pack_qty_base: int | None  # base units per sealed pack; None for loose
    display_unit: str
    price_basis_base_qty: int
    hsn: str
    gst_rate_bp: int
    cost_paise: int
    mrp_paise: int
    sell_price_paise: int
    opening_qty_base: int
    reorder_level_base: int
    note: str
    aliases: tuple[str, ...] = field(default=())

    @property
    def base_unit(self) -> str:
        return {"mass": "g", "volume": "ml", "count": "pc"}[self.dimension]


# ---------------------------------------------------------------------------
# Packaged SKUs named in the brief
# ---------------------------------------------------------------------------

SEED_PRODUCTS: tuple[SeedProduct, ...] = (
    SeedProduct(
        sku_code="AASH-ATTA-5KG",
        name="Aashirvaad Whole Wheat Atta 5kg",
        brand="Aashirvaad",
        category="Staples",
        dimension="mass",
        is_loose=False,
        pack_qty_base=5000,
        display_unit="packet",
        price_basis_base_qty=5000,
        hsn="1101",
        gst_rate_bp=500,
        cost_paise=rupees(255),
        mrp_paise=rupees(285),
        sell_price_paise=rupees(285),
        opening_qty_base=5000 * 12,
        reorder_level_base=5000 * 3,
        note=(
            "HSN 1101 = wheat or meslin flour. Pre-packaged and labelled wheat flour is "
            "taxable at 5% (Sch I, S.No 59A, inserted 18-Jul-2022); the same flour sold "
            "loose is nil. Confident."
        ),
        aliases=("atta", "aashirvaad atta", "aashirvaad", "wheat flour", "gehu atta",
                 "ashirvad atta"),
    ),
    SeedProduct(
        sku_code="TATA-SALT-1KG",
        name="Tata Salt Iodised 1kg",
        brand="Tata",
        category="Staples",
        dimension="mass",
        is_loose=False,
        pack_qty_base=1000,
        display_unit="packet",
        price_basis_base_qty=1000,
        hsn="2501",
        gst_rate_bp=0,
        cost_paise=rupees(24),
        mrp_paise=rupees(28),
        sell_price_paise=rupees(28),
        opening_qty_base=1000 * 40,
        reorder_level_base=1000 * 10,
        note=(
            "HSN 2501 = salt, all types. NIL rated (Notification 2/2017, S.No 108). "
            "Salt was deliberately left exempt even when the pre-packaged/labelled rule "
            "brought other staples into 5% in July 2022 - so a branded 1kg pack is still "
            "0%. This is the counter-example to 'packaged means 5%'. Confident."
        ),
        aliases=("salt", "tata salt", "namak", "iodised salt"),
    ),
    SeedProduct(
        sku_code="AMUL-BUTTER-100G",
        name="Amul Butter 100g",
        brand="Amul",
        category="Dairy",
        dimension="mass",
        is_loose=False,
        pack_qty_base=100,
        display_unit="pack",
        price_basis_base_qty=100,
        hsn="0405",
        gst_rate_bp=1200,
        cost_paise=rupees(56),
        mrp_paise=rupees(62),   # figure supplied by the brief
        sell_price_paise=rupees(62),
        opening_qty_base=100 * 24,
        reorder_level_base=100 * 6,
        note=(
            "HSN 0405 = butter and other fats derived from milk. 12% (Sch II, S.No 13). "
            "MRP ₹62 is the brief's own figure. See the rate-regime caveat: the "
            "22-Sep-2025 rationalisation moved butter to 5%."
        ),
        aliases=("butter", "amul butter", "makhan", "amul"),
    ),
    SeedProduct(
        sku_code="FORT-SUNFLOWER-1L",
        name="Fortune Sunlite Refined Sunflower Oil 1L",
        brand="Fortune",
        category="Oils",
        dimension="volume",
        is_loose=False,
        pack_qty_base=1000,
        display_unit="pouch",
        price_basis_base_qty=1000,
        hsn="1512",
        gst_rate_bp=500,
        cost_paise=rupees(158),
        mrp_paise=rupees(175),
        sell_price_paise=rupees(175),
        opening_qty_base=1000 * 18,
        reorder_level_base=1000 * 5,
        note=(
            "HSN 1512 = sunflower-seed oil (edible grade, 1512 11 / 1512 19). All edible "
            "vegetable oils are 5% (Sch I, S.No 66-90 range). Confident on the 4-digit "
            "heading; the 8-digit sub-heading depends on refined vs crude and is not "
            "modelled - 4-digit HSN is all a shop below the ₹5cr turnover threshold is "
            "required to print."
        ),
        aliases=("oil", "sunflower oil", "fortune oil", "cooking oil", "refined oil", "tel"),
    ),
    SeedProduct(
        sku_code="MAGGI-70G",
        name="Maggi 2-Minute Masala Noodles 70g",
        brand="Nestle",
        category="Packaged Foods",
        dimension="mass",
        is_loose=False,
        pack_qty_base=70,
        display_unit="packet",
        price_basis_base_qty=70,
        hsn="1902",
        gst_rate_bp=1200,
        cost_paise=rupees(12),   # figure supplied by the brief
        mrp_paise=rupees(14),    # figure supplied by the brief
        sell_price_paise=rupees(14),
        opening_qty_base=70 * 50,
        reorder_level_base=70 * 15,
        note=(
            "HSN 1902 = pasta, whether or not cooked or stuffed, incl. instant noodles. "
            "12% (Sch II, S.No 32AA). Note 1902 is split: 'seviyan (vermicelli)' sits at "
            "5% under Sch I S.No 97, instant noodles at 12%. Same heading, different "
            "slab - which is exactly why the slab is stored per SKU and not derived "
            "from the HSN. Cost ₹12 / MRP ₹14 are the brief's figures."
        ),
        aliases=("maggi", "noodles", "instant noodles", "maggie", "magi"),
    ),
    SeedProduct(
        sku_code="PARLEG-250G",
        name="Parle-G Original Glucose Biscuits 250g",
        brand="Parle",
        category="Biscuits & Snacks",
        dimension="mass",
        is_loose=False,
        pack_qty_base=250,
        display_unit="packet",
        price_basis_base_qty=250,
        hsn="1905",
        gst_rate_bp=1800,
        cost_paise=rupees(26),
        mrp_paise=rupees(30),
        sell_price_paise=rupees(30),
        opening_qty_base=250 * 40,
        reorder_level_base=250 * 10,
        note=(
            "HSN 1905 (sweet biscuits: 1905 31). Biscuits were moved to a uniform 18% in "
            "Nov 2017, with no price-based concession - a ₹5 Parle-G and a premium cream "
            "biscuit carry the same slab. Confident for the pre-Sep-2025 regime."
        ),
        aliases=("parle g", "parle-g", "biscuit", "biscuits", "parleg", "glucose biscuit"),
    ),
    SeedProduct(
        sku_code="SURF-EXCEL-1KG",
        name="Surf Excel Easy Wash Detergent Powder 1kg",
        brand="Surf Excel",
        category="Home Care",
        dimension="mass",
        is_loose=False,
        pack_qty_base=1000,
        display_unit="packet",
        price_basis_base_qty=1000,
        hsn="3402",
        gst_rate_bp=1800,
        cost_paise=rupees(118),
        mrp_paise=rupees(135),
        sell_price_paise=rupees(135),
        opening_qty_base=1000 * 15,
        reorder_level_base=1000 * 4,
        note=(
            "HSN 3402 = organic surface-active agents and washing/cleaning preparations "
            "(detergent powder is 3402 90). 18%. Note the neighbouring heading 3401 is "
            "soap - a different HSN at the same slab, so both are modelled separately "
            "rather than lumped as 'FMCG'."
        ),
        aliases=("surf", "surf excel", "detergent", "washing powder", "detergent powder"),
    ),
    # ---------------------------------------------------------------------
    # Additional packaged SKUs: exercise ml, dozen, and the 0% packaged case
    # ---------------------------------------------------------------------
    SeedProduct(
        sku_code="AMUL-TAAZA-500ML",
        name="Amul Taaza Toned Milk 500ml",
        brand="Amul",
        category="Dairy",
        dimension="volume",
        is_loose=False,
        pack_qty_base=500,
        display_unit="pouch",
        price_basis_base_qty=500,
        hsn="0401",
        gst_rate_bp=0,
        cost_paise=rupees(26),
        mrp_paise=rupees(28),
        sell_price_paise=rupees(28),
        opening_qty_base=500 * 30,
        reorder_level_base=500 * 10,
        note=(
            "HSN 0401 = milk, not concentrated or sweetened. Fresh/pasteurised milk is "
            "NIL (Notification 2/2017, S.No 25). A second packaged-but-0% example, and a "
            "millilitre-based one. UHT milk sat at 5% before Sep-2025; a poly pouch of "
            "toned milk is the nil entry."
        ),
        aliases=("milk", "amul milk", "doodh", "taaza", "amul taaza"),
    ),
    SeedProduct(
        sku_code="EGGS-DOZEN",
        name="Farm Fresh Eggs (dozen)",
        brand=None,
        category="Fresh",
        dimension="count",
        is_loose=False,
        pack_qty_base=12,
        display_unit="dozen",
        price_basis_base_qty=12,
        hsn="0407",
        gst_rate_bp=0,
        cost_paise=rupees(78),
        mrp_paise=rupees(90),
        sell_price_paise=rupees(90),
        opening_qty_base=12 * 20,
        reorder_level_base=12 * 5,
        note=(
            "HSN 0407 = birds' eggs in shell, fresh. NIL (Notification 2/2017, S.No 9). "
            "Stocked in pieces, priced per dozen - the case that proves the base unit and "
            "the pricing basis are separate concepts."
        ),
        aliases=("eggs", "egg", "anda", "ande"),
    ),
    SeedProduct(
        sku_code="DAIRYMILK-50G",
        name="Cadbury Dairy Milk Chocolate 50g",
        brand="Cadbury",
        category="Confectionery",
        dimension="mass",
        is_loose=False,
        pack_qty_base=50,
        display_unit="bar",
        price_basis_base_qty=50,
        hsn="1806",
        gst_rate_bp=1800,
        cost_paise=rupees(38),
        mrp_paise=rupees(45),
        sell_price_paise=rupees(45),
        opening_qty_base=50 * 30,
        reorder_level_base=50 * 10,
        note=(
            "HSN 1806 = chocolate and other food preparations containing cocoa. 18% "
            "(Sch III, S.No 12AA). The brief names chocolates as the 12-18% example."
        ),
        aliases=("chocolate", "dairy milk", "cadbury", "dairymilk", "choco"),
    ),
    SeedProduct(
        sku_code="LIFEBUOY-125G",
        name="Lifebuoy Total 10 Soap 125g",
        brand="Lifebuoy",
        category="Personal Care",
        dimension="mass",
        is_loose=False,
        pack_qty_base=125,
        display_unit="bar",
        price_basis_base_qty=125,
        hsn="3401",
        gst_rate_bp=1800,
        cost_paise=rupees(30),
        mrp_paise=rupees(38),
        sell_price_paise=rupees(38),
        opening_qty_base=125 * 36,
        reorder_level_base=125 * 12,
        note=(
            "HSN 3401 = soap; organic surface-active products in bar form for toilet use. "
            "18% (Sch III, S.No 43). Bathing soap was reduced from 28% to 18% in Nov 2017."
        ),
        aliases=("soap", "lifebuoy", "bathing soap", "sabun", "nahane ka sabun"),
    ),
    # ---------------------------------------------------------------------
    # Loose staples - sold by weight, stocked in grams, priced per kg
    # ---------------------------------------------------------------------
    SeedProduct(
        sku_code="LOOSE-SUGAR",
        name="Sugar (loose)",
        brand=None,
        category="Staples",
        dimension="mass",
        is_loose=True,
        pack_qty_base=None,
        display_unit="kg",
        price_basis_base_qty=1000,
        hsn="1701",
        gst_rate_bp=500,
        cost_paise=rupees(42),
        mrp_paise=rupees(48),
        sell_price_paise=rupees(48),
        opening_qty_base=50_000,   # 50 kg
        reorder_level_base=10_000,
        note=(
            "HSN 1701 = cane or beet sugar. 5% (Sch I, S.No 91) - and this is the "
            "important one: sugar is 5% WHETHER OR NOT it is loose. The 'loose staples "
            "are 0%' heuristic is wrong for sugar, because the exemption for rice/atta/ "
            "pulses hangs on the 'pre-packaged and labelled' test while sugar is taxable "
            "in its own right. Jaggery/gur (1701 13/14 as gur) is separately NIL. Flagged "
            "in docs/DOMAIN.md because it contradicts the brief's summary framing."
        ),
        aliases=("sugar", "cheeni", "chini", "shakkar", "loose sugar"),
    ),
    SeedProduct(
        sku_code="LOOSE-RICE-SONA",
        name="Sona Masoori Rice (loose)",
        brand=None,
        category="Staples",
        dimension="mass",
        is_loose=True,
        pack_qty_base=None,
        display_unit="kg",
        price_basis_base_qty=1000,
        hsn="1006",
        gst_rate_bp=0,
        cost_paise=rupees(55),
        mrp_paise=rupees(62),
        sell_price_paise=rupees(62),
        opening_qty_base=100_000,  # 100 kg
        reorder_level_base=20_000,
        note=(
            "HSN 1006 = rice. Rice that is NOT pre-packaged and labelled is NIL "
            "(Notification 2/2017, S.No 51 as amended 18-Jul-2022); scooped from a sack "
            "at the counter it is 0%. The identical grain in a labelled 5kg bag is 5%. "
            "Confident."
        ),
        aliases=("rice", "chawal", "sona masoori", "loose rice", "chaval"),
    ),
    SeedProduct(
        sku_code="LOOSE-TOOR-DAL",
        name="Toor (Arhar) Dal (loose)",
        brand=None,
        category="Staples",
        dimension="mass",
        is_loose=True,
        pack_qty_base=None,
        display_unit="kg",
        price_basis_base_qty=1000,
        hsn="0713",
        gst_rate_bp=0,
        cost_paise=rupees(148),
        mrp_paise=rupees(168),
        sell_price_paise=rupees(168),
        opening_qty_base=40_000,   # 40 kg
        reorder_level_base=8_000,
        note=(
            "HSN 0713 = dried leguminous vegetables, shelled (toor/arhar is 0713 60). "
            "Not pre-packaged and labelled = NIL; pre-packaged and labelled = 5%. Sold "
            "loose here, so 0%."
        ),
        aliases=("dal", "daal", "toor dal", "arhar dal", "tur dal", "pulses", "loose dal"),
    ),
    SeedProduct(
        sku_code="LOOSE-ATTA",
        name="Chakki Fresh Atta (loose)",
        brand=None,
        category="Staples",
        dimension="mass",
        is_loose=True,
        pack_qty_base=None,
        display_unit="kg",
        price_basis_base_qty=1000,
        hsn="1101",
        gst_rate_bp=0,
        cost_paise=rupees(36),
        mrp_paise=rupees(42),
        sell_price_paise=rupees(42),
        opening_qty_base=60_000,   # 60 kg
        reorder_level_base=15_000,
        note=(
            "Same HSN 1101 as Aashirvaad, different slab: loose (not pre-packaged and "
            "labelled) wheat flour is NIL. This pair exists deliberately - it is the "
            "brief's 'add atta -> which one?' ambiguity, and it demonstrates that the "
            "slab is a property of the SKU's packaging status, not of the HSN."
        ),
        aliases=("atta", "loose atta", "chakki atta", "khula atta", "wheat flour"),
    ),
)


# ---------------------------------------------------------------------------
# Owner preferences - cross-session memory. Seeded so an invoice can be printed
# before the owner has said anything.
# ---------------------------------------------------------------------------

SEED_PREFS: tuple[tuple[str, str, str, str], ...] = (
    # (pref_key, pref_value, value_type, description)
    ("shop_name", "Shree Ganesh Kirana Stores", "string",
     "Printed as the supplier name on every tax invoice."),
    ("shop_legal_name", "Shree Ganesh Kirana Stores", "string",
     "Registered trade name as it appears on the GST certificate."),
    ("shop_address", "Shop No. 4, Laxmi Market, FC Road, Shivajinagar, Pune 411005", "string",
     "Supplier address block on the invoice."),
    ("shop_gstin", "27XXXXX0000X1Z5", "string",
     ("PLACEHOLDER - format-valid but obviously synthetic (state code 27 = "
      "Maharashtra, then XXXXX0000X as the PAN). Deliberately NOT the "
      "widely-circulated 27AABCU9603R1ZM sample, which belongs to a real "
      "registration and would look like a copied credential on an invoice. "
      "Replace with the shop's real GSTIN before any invoice is issued.")),
    ("shop_state_code", "27", "string",
     "GST state code (27 = Maharashtra). Drives the CGST+SGST vs IGST decision."),
    ("shop_state_name", "Maharashtra", "string", "Printed next to the state code."),
    ("shop_phone", "+919812345678", "string", "Contact line on the invoice footer."),
    ("invoice_series", "INV", "string", "Prefix of the per-FY invoice serial."),
    ("default_payment_mode", "upi", "string",
     "Assumed tender when the owner does not say. 'always assume UPI unless I say cash'."),
    # NO `default_brand_atta` here, and that absence is deliberate (D263).
    #
    # Seeding it made a fresh shop answer "add atta" with *"using your default —
    # Aashirvaad 5 kg"*, which is the one question the brief explicitly wants
    # asked: two attas, different pack, different price, different GST slab (0%
    # loose vs 5% packaged). Shipping the answer to the worked example removes
    # the example. It also hid the memory feature it was meant to show, because
    # a default that was always there demonstrates nothing — the owner never saw
    # it being set, and `/new` cannot be shown failing to clear it.
    #
    # So the shop starts with no brand default and earns one: "default atta =
    # Aashirvaad 5kg" writes the row, and from the next message on — and after
    # `/new`, and after a restart — the lookup comes back `default_applies`
    # instead of `ambiguous`. Both behaviours are now reachable in one sitting,
    # in the order that shows what changed.
    # No `round_off_invoice_total`: `bills` has CHECK (total_payable_paise % 100 = 0),
    # so a non-rounded invoice total is unrepresentable and the key could never do
    # anything. A setting that silently does nothing teaches the owner not to trust
    # the others. Tender-level round-off is Q5 for BigMantra; if they want it, that
    # is a deliberate schema change, not a preference.
    ("low_stock_alert", "1", "bool", "Mention items at or below reorder level after a sale."),
    ("language", "en", "string", "Reply language. 'en' | 'hi' | 'hinglish'."),
)


def _fy_label(iso_date: str) -> str:
    """Indian financial year label for a date: 1 Apr - 31 Mar. '2026-08-01' -> '2026-27'."""
    year, month = int(iso_date[0:4]), int(iso_date[5:7])
    start = year if month >= 4 else year - 1
    return f"{start}-{(start + 1) % 100:02d}"


def seed(conn: sqlite3.Connection | None = None, *, path: str | None = None,
         with_opening_stock: bool = True) -> dict[str, int]:
    """Load the catalogue, aliases, preferences and opening stock.

    Idempotent: re-running inserts nothing new. Opening stock is written as
    ``stock_movements`` rows of type ``opening`` — even the seed cannot set a
    quantity directly, because the trigger guard applies to it too.
    """
    conn = conn or connect(path)
    counts = {"products": 0, "aliases": 0, "prefs": 0, "opening_movements": 0}

    with transaction(conn):
        for product in SEED_PRODUCTS:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO products (
                    sku_code, name, normalized_name, brand, category,
                    dimension, base_unit, is_loose, pack_qty_base, display_unit,
                    price_basis_base_qty, hsn_code, gst_rate_bp, gst_rate_note,
                    price_is_tax_inclusive, cost_paise, mrp_paise, sell_price_paise,
                    reorder_level_base
                ) VALUES (?,?,?,?,?, ?,?,?,?,?, ?,?,?,?, 1,?,?,?, ?)
                """,
                (
                    product.sku_code, product.name, normalize_name(product.name),
                    product.brand, product.category,
                    product.dimension, product.base_unit, int(product.is_loose),
                    product.pack_qty_base, product.display_unit,
                    product.price_basis_base_qty, product.hsn, product.gst_rate_bp,
                    product.note,
                    product.cost_paise, product.mrp_paise, product.sell_price_paise,
                    product.reorder_level_base,
                ),
            )
            counts["products"] += max(0, cursor.rowcount)

            row = conn.execute(
                "SELECT id FROM products WHERE sku_code = ?", (product.sku_code,)
            ).fetchone()
            product_id = row["id"]

            for alias in {normalize_name(a) for a in product.aliases}:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO product_aliases(alias, product_id, source) "
                    "VALUES (?,?,'seed')",
                    (alias, product_id),
                )
                counts["aliases"] += max(cur.rowcount, 0)

            if with_opening_stock and product.opening_qty_base > 0:
                already = conn.execute(
                    "SELECT 1 FROM stock_movements WHERE product_id=? LIMIT 1", (product_id,)
                ).fetchone()
                if already is None:
                    conn.execute(
                        """
                        INSERT INTO stock_movements (
                            product_id, movement_type, delta_base, balance_after_base,
                            unit_cost_paise, reason, ref_type, ref_id, actor
                        ) VALUES (?, 'opening', ?, ?, ?, 'seed opening stock', NULL, NULL, 'seed')
                        """,
                        (product_id, product.opening_qty_base, product.opening_qty_base,
                         product.cost_paise),
                    )
                    counts["opening_movements"] += 1

        for pref_key, pref_value, value_type, description in SEED_PREFS:
            cur = conn.execute(
                "INSERT OR IGNORE INTO owner_prefs(owner_id, pref_key, pref_value, "
                "value_type, description) VALUES ('*',?,?,?,?)",
                (pref_key, pref_value, value_type, description),
            )
            counts["prefs"] += max(cur.rowcount, 0)

        today = conn.execute("SELECT date('now','+330 minutes') AS d").fetchone()["d"]
        conn.execute(
            "INSERT OR IGNORE INTO invoice_sequences(fy, series, next_seq) VALUES (?,?,1)",
            (_fy_label(today), "INV"),
        )

    return counts


if __name__ == "__main__":  # pragma: no cover
    from .migrate import migrate

    connection = connect()
    migrate(connection)
    print(seed(connection))
