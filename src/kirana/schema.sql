-- ===========================================================================
-- kirana ops agent - baseline schema (migration 0001)
--
-- Read docs/DOMAIN.md alongside this file. Every non-obvious CHECK, trigger and
-- view here exists because it enforces a business rule that would otherwise be
-- "hoped for" in application code or, worse, in a system prompt.
--
-- Conventions
--   *_paise      integer paise. Never a float, never a REAL column.
--   *_base       integer quantity in the product's canonical base unit
--                (g / ml / pc). See kirana/units.py for why grams, not kg.
--   *_bp         basis points. 5% GST == 500 bp. Integers, so the CGST half of
--                the 5% slab (250 bp) is exact.
--   timestamps   TEXT, ISO-8601 UTC with a trailing Z, via strftime.
--   business_date  IST calendar date (UTC + 5:30). "Today's sales" for a shop in
--                Pune must not roll over at 05:30 local time.
--
-- Every CREATE is IF NOT EXISTS so this file is safely re-runnable; migrate.py
-- additionally records it in schema_migrations.
-- ===========================================================================

-- ---------------------------------------------------------------------------
-- migration bookkeeping
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     TEXT PRIMARY KEY,
    filename    TEXT NOT NULL,
    checksum    TEXT NOT NULL,
    applied_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- ---------------------------------------------------------------------------
-- NOTE ON THE STOCK CACHE GUARD (no `_guard` flag table any more)
--
-- An earlier revision used a one-row `_guard` flag that the stock-movement
-- trigger raised around its own UPDATE of products.qty_on_hand_base, so that a
-- BEFORE UPDATE guard could block every other writer. That table was itself
-- unprotected: three statements could flip the flag, write the cache directly
-- and flip it back. The guard now validates the *value* instead of trusting a
-- flag — see trg_products_qty_is_ledger_derived below. There is nothing to
-- forge, so there is no flag to steal.
-- ---------------------------------------------------------------------------

-- ---------------------------------------------------------------------------
-- owner_prefs - cross-session memory, outside the context window
--
-- First-class table, not a JSON blob, so a preference is readable with a single
-- indexed lookup on every turn and a tool can enumerate what the shop knows.
-- owner_id '*' holds shop-wide defaults; a Telegram user id may override.
-- Lookup order is user-specific then '*' (see v_owner_prefs_effective).
--
-- The GSTIN CHECK is real format validation: 2-digit state code + 10-char PAN
-- + 1 entity digit + 'Z' + 1 checksum char. An invoice carrying a malformed
-- GSTIN is not a valid tax invoice, so the database refuses to store one.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS owner_prefs (
    owner_id    TEXT NOT NULL DEFAULT '*',
    pref_key    TEXT NOT NULL,
    pref_value  TEXT NOT NULL,
    value_type  TEXT NOT NULL DEFAULT 'string'
                CHECK (value_type IN ('string','int','paise','bool','sku','json')),
    description TEXT,
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (owner_id, pref_key),

    CHECK (pref_key = lower(pref_key) AND pref_key <> ''),

    -- a GSTIN that reaches an invoice must be well-formed
    CHECK (
        pref_key <> 'shop_gstin'
        OR pref_value GLOB
           '[0-9][0-9][A-Z][A-Z][A-Z][A-Z][A-Z][0-9][0-9][0-9][0-9][A-Z][0-9A-Z]Z[0-9A-Z]'
    ),
    -- the two-digit GST state code drives CGST/SGST vs IGST
    CHECK (pref_key <> 'shop_state_code' OR pref_value GLOB '[0-9][0-9]'),
    CHECK (
        pref_key <> 'default_payment_mode'
        OR pref_value IN ('cash','upi','card','khata')
    )
) STRICT;

-- A preference declared to be a SKU must name a SKU that exists. `value_type`
-- was previously advisory: `default_brand_atta = 'AASH-ATA-5KG'` (typo) was
-- accepted and would then silently fail to resolve every time the owner said
-- "atta". A trigger rather than a FK because pref_value is a general-purpose
-- TEXT column. Defined after `products` so the reference exists.
-- (see the trigger pair below the products table)

-- ---------------------------------------------------------------------------
-- products
--
-- Structural rules enforced here rather than in code:
--   * base_unit is determined by dimension - a mass product cannot be stocked
--     in ml.
--   * loose <=> no pack size; packaged <=> a pack size. Not both, not neither.
--   * sell_price_paise <= mrp_paise. Selling above MRP is an offence under the
--     Legal Metrology Act; the database will not hold such a row.
--   * gst_rate_bp must be an actual GST slab, not an arbitrary number.
--   * qty_on_hand_base >= 0. This is the oversell guard's last line of defence
--     and it lives in the schema, not the prompt.
--
-- qty_on_hand_base is a MATERIALISED CACHE of the stock_movements ledger. It is
-- writable only by the stock-movement trigger below; a direct UPDATE aborts.
-- v_stock_drift proves the cache matches the ledger and should always be empty.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS products (
    id                    INTEGER PRIMARY KEY,
    sku_code              TEXT NOT NULL UNIQUE,
    name                  TEXT NOT NULL,
    normalized_name       TEXT NOT NULL,
    brand                 TEXT,
    category              TEXT,
    barcode               TEXT UNIQUE,

    dimension             TEXT NOT NULL CHECK (dimension IN ('mass','volume','count')),
    base_unit             TEXT NOT NULL CHECK (base_unit IN ('g','ml','pc')),
    is_loose              INTEGER NOT NULL DEFAULT 0 CHECK (is_loose IN (0,1)),
    pack_qty_base         INTEGER CHECK (pack_qty_base IS NULL OR pack_qty_base > 0),
    display_unit          TEXT NOT NULL,
    price_basis_base_qty  INTEGER NOT NULL CHECK (price_basis_base_qty > 0),

    hsn_code              TEXT NOT NULL CHECK (length(hsn_code) BETWEEN 4 AND 8),
    -- Slabs of the pre-22-Sep-2025 regime, which is the regime the seed follows
    -- (see docs/DECISIONS.md D10). 40% is a post-reform demerit rate and is
    -- deliberately NOT in this set: admitting both regimes at once would let a
    -- product carry a rate that has never coexisted with the others.
    gst_rate_bp           INTEGER NOT NULL
                          CHECK (gst_rate_bp IN (0,25,300,500,1200,1800,2800)),
    gst_rate_note         TEXT,
    price_is_tax_inclusive INTEGER NOT NULL DEFAULT 1
                          CHECK (price_is_tax_inclusive IN (0,1)),

    cost_paise            INTEGER NOT NULL CHECK (cost_paise >= 0),
    mrp_paise             INTEGER NOT NULL CHECK (mrp_paise > 0),
    sell_price_paise      INTEGER NOT NULL CHECK (sell_price_paise > 0),

    qty_on_hand_base      INTEGER NOT NULL DEFAULT 0 CHECK (qty_on_hand_base >= 0),
    reorder_level_base    INTEGER NOT NULL DEFAULT 0 CHECK (reorder_level_base >= 0),

    is_active             INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),

    CHECK (
        (dimension = 'mass'   AND base_unit = 'g')  OR
        (dimension = 'volume' AND base_unit = 'ml') OR
        (dimension = 'count'  AND base_unit = 'pc')
    ),
    CHECK (
        (is_loose = 1 AND pack_qty_base IS NULL) OR
        (is_loose = 0 AND pack_qty_base IS NOT NULL)
    ),
    -- a packaged item is priced per pack; a loose item per kg / litre / piece
    CHECK (
        (is_loose = 0 AND price_basis_base_qty = pack_qty_base) OR
        (is_loose = 1 AND price_basis_base_qty IN (1, 1000))
    ),
    CHECK (sell_price_paise <= mrp_paise)
) STRICT;

CREATE INDEX IF NOT EXISTS ix_products_normalized_name ON products(normalized_name);
CREATE INDEX IF NOT EXISTS ix_products_brand           ON products(brand);
CREATE INDEX IF NOT EXISTS ix_products_category        ON products(category);
CREATE INDEX IF NOT EXISTS ix_products_low_stock
    ON products(is_active, qty_on_hand_base, reorder_level_base);

-- Search aliases. Deliberately NOT unique: 'atta' maps to both Aashirvaad 5kg
-- and loose atta, which is exactly the ambiguity the agent must resolve by
-- asking a question. The data models the ambiguity; the model handles it.
CREATE TABLE IF NOT EXISTS product_aliases (
    alias       TEXT NOT NULL,
    product_id  INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    source      TEXT NOT NULL DEFAULT 'seed' CHECK (source IN ('seed','owner','learned')),
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (alias, product_id),
    CHECK (alias = lower(alias) AND alias <> '')
) STRICT;

CREATE INDEX IF NOT EXISTS ix_product_aliases_alias ON product_aliases(alias);

-- owner_prefs.value_type = 'sku' is now referential (see the note above the
-- products table).
CREATE TRIGGER IF NOT EXISTS trg_owner_prefs_sku_exists_insert
BEFORE INSERT ON owner_prefs
FOR EACH ROW
WHEN NEW.value_type = 'sku'
 AND NOT EXISTS (SELECT 1 FROM products WHERE sku_code = NEW.pref_value)
BEGIN
    SELECT RAISE(ABORT, 'that preference names a sku_code that does not exist');
END;

CREATE TRIGGER IF NOT EXISTS trg_owner_prefs_sku_exists_update
BEFORE UPDATE ON owner_prefs
FOR EACH ROW
WHEN NEW.value_type = 'sku'
 AND NOT EXISTS (SELECT 1 FROM products WHERE sku_code = NEW.pref_value)
BEGIN
    SELECT RAISE(ABORT, 'that preference names a sku_code that does not exist');
END;

-- ---------------------------------------------------------------------------
-- stock_receipts - the header for "50 packets of Maggi came in"
-- The received quantities live in stock_movements referencing this row.
-- idempotency_key is UNIQUE here as well as in idempotency_keys: defence in
-- depth, so a redelivered Telegram update cannot double-receive stock even if
-- the central replay table were bypassed.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS stock_receipts (
    id                 INTEGER PRIMARY KEY,
    supplier_name      TEXT,
    supplier_invoice_no TEXT,
    note               TEXT,
    received_by        TEXT,
    idempotency_key    TEXT UNIQUE,
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
) STRICT;

-- ---------------------------------------------------------------------------
-- stock_movements - APPEND-ONLY LEDGER. The single source of truth for stock.
--
-- Stock never changes except by inserting a row here. There is no code path,
-- tool or manual UPDATE that can move a quantity without leaving an audit row,
-- because products.qty_on_hand_base is trigger-guarded.
--
-- balance_after_base is validated on insert against the *previous* movement for
-- that product, so the ledger is a chain: if every link is checked, the whole
-- chain equals the running sum. That is O(log n) per insert instead of a full
-- SUM, and it makes tampering with a historical row detectable.
--
-- CHECK (balance_after_base >= 0) is the oversell guard. Billing 10 when 6 are
-- in stock raises a constraint error inside the finalise transaction, which
-- rolls the whole bill back. Refused by the database, not by the prompt.
--
-- Two CHECKs here exist because omitting a column used to be a way past a
-- trigger:
--   * a 'sale' MUST name its bill. trg_stock_movement_bill_must_be_final only
--     fires when ref_type='bill', so a sale with ref_type NULL used to walk
--     straight past it and move stock with no bill anywhere.
--   * an outbound movement that is not a sale (damage, expiry, a negative
--     adjustment) requires write_off_ack = 1. "Don't delete stock" is one of
--     the brief's three guardrails; the other two (below-cost, overpay) are
--     acknowledgement flags, so this one is too. Refusal by constraint.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS stock_movements (
    id                 INTEGER PRIMARY KEY,
    product_id         INTEGER NOT NULL REFERENCES products(id),
    movement_type      TEXT NOT NULL CHECK (movement_type IN (
                           'opening','receipt','sale','sale_reversal',
                           'adjustment','damage','expiry','return_in')),
    delta_base         INTEGER NOT NULL CHECK (delta_base <> 0),
    balance_after_base INTEGER NOT NULL CHECK (balance_after_base >= 0),
    unit_cost_paise    INTEGER CHECK (unit_cost_paise IS NULL OR unit_cost_paise >= 0),
    reason             TEXT,
    ref_type           TEXT CHECK (ref_type IS NULL OR ref_type IN ('bill','receipt','manual')),
    ref_id             INTEGER,
    write_off_ack      INTEGER NOT NULL DEFAULT 0 CHECK (write_off_ack IN (0,1)),
    actor              TEXT,
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),

    -- inbound types add, outbound types subtract; no silently-signed rows
    CHECK (
        (movement_type IN ('opening','receipt','return_in','sale_reversal') AND delta_base > 0) OR
        (movement_type IN ('sale','damage','expiry')                        AND delta_base < 0) OR
        (movement_type = 'adjustment')
    ),
    -- an adjustment must say why; an unexplained stock change is shrinkage
    CHECK (movement_type <> 'adjustment' OR (reason IS NOT NULL AND reason <> '')),
    CHECK ((ref_type IS NULL) = (ref_id IS NULL)),

    -- a sale, and the reversal of a sale, always name their bill. Without this
    -- the "must be final" trigger below is opt-in.
    CHECK (movement_type NOT IN ('sale','sale_reversal')
           OR (ref_type = 'bill' AND ref_id IS NOT NULL)),

    -- DESTROYING STOCK REQUIRES AN EXPLICIT ACKNOWLEDGEMENT, exactly like
    -- selling below cost. A sale is excluded: it is acknowledged by the bill.
    CHECK (delta_base > 0 OR movement_type = 'sale' OR write_off_ack = 1)
) STRICT;

CREATE INDEX IF NOT EXISTS ix_stock_movements_product ON stock_movements(product_id, id);
CREATE INDEX IF NOT EXISTS ix_stock_movements_created ON stock_movements(created_at);
CREATE INDEX IF NOT EXISTS ix_stock_movements_ref     ON stock_movements(ref_type, ref_id);

-- Belt and braces on top of the finalise trigger: one sale movement per
-- (bill, product), and one reversal per (bill, product). Replaying the stock
-- step of a finalise collides here instead of double-decrementing.
CREATE UNIQUE INDEX IF NOT EXISTS ux_stock_movement_bill_sale
    ON stock_movements(ref_id, product_id)
    WHERE movement_type = 'sale' AND ref_type = 'bill';
CREATE UNIQUE INDEX IF NOT EXISTS ux_stock_movement_bill_reversal
    ON stock_movements(ref_id, product_id)
    WHERE movement_type = 'sale_reversal' AND ref_type = 'bill';

-- the chain check: balance_after_base must follow from the previous movement
CREATE TRIGGER IF NOT EXISTS trg_stock_movement_chain
BEFORE INSERT ON stock_movements
FOR EACH ROW
WHEN NEW.balance_after_base <> COALESCE(
        (SELECT balance_after_base FROM stock_movements
          WHERE product_id = NEW.product_id ORDER BY id DESC LIMIT 1), 0) + NEW.delta_base
BEGIN
    SELECT RAISE(ABORT,
      'stock_movements.balance_after_base does not follow from the previous movement');
END;

-- (trg_stock_movement_bill_must_be_final and the sale/line matching triggers
--  are defined after `bills`, below.)

-- apply the movement to the cached quantity
CREATE TRIGGER IF NOT EXISTS trg_stock_movement_apply
AFTER INSERT ON stock_movements
FOR EACH ROW
BEGIN
    UPDATE products SET qty_on_hand_base = NEW.balance_after_base,
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
     WHERE id = NEW.product_id;
END;

-- The cache guard. It does NOT ask "who is writing?" - it asks "is the value
-- you are writing the value the ledger says?". By the time trg_stock_movement_
-- apply runs, the new movement row is already inserted, so SUM(delta_base)
-- includes it and the write is permitted. Every other writer is proposing a
-- number the ledger does not support, and is refused.
--
-- This replaces a `_guard` flag table, which was itself writable: three
-- statements could raise the flag, set the quantity to anything and lower it
-- again. There is no flag to forge here.
--
-- Cost is a SUM over one product's movements, indexed by (product_id, id). At
-- kirana volumes (hundreds of movements per SKU per year) that is negligible,
-- and it is deliberately the *same* expression v_stock_drift uses, so the
-- guard and the drift report cannot disagree about what the ledger says.
CREATE TRIGGER IF NOT EXISTS trg_products_qty_is_ledger_derived
BEFORE UPDATE OF qty_on_hand_base ON products
FOR EACH ROW
WHEN NEW.qty_on_hand_base <> COALESCE(
        (SELECT SUM(delta_base) FROM stock_movements WHERE product_id = NEW.id), 0)
BEGIN
    SELECT RAISE(ABORT,
      'products.qty_on_hand_base is derived; insert a stock_movements row instead');
END;

-- A product is born with zero stock. Without this, INSERT INTO products with a
-- non-zero qty_on_hand_base creates phantom stock: v_stock_drift shows it, the
-- read path reports it as sellable, and the oversell guard - which chains off
-- the ledger - says there is none. The brief's "new item:" capability makes
-- this reachable, so it is closed at the schema level.
CREATE TRIGGER IF NOT EXISTS trg_products_qty_starts_at_zero
BEFORE INSERT ON products
FOR EACH ROW
WHEN NEW.qty_on_hand_base <> 0
BEGIN
    SELECT RAISE(ABORT,
      'a new product starts at zero stock; post an opening or receipt stock_movements row');
END;

CREATE TRIGGER IF NOT EXISTS trg_stock_movements_no_update
BEFORE UPDATE ON stock_movements
BEGIN SELECT RAISE(ABORT, 'stock_movements is append-only'); END;

CREATE TRIGGER IF NOT EXISTS trg_stock_movements_no_delete
BEFORE DELETE ON stock_movements
BEGIN SELECT RAISE(ABORT, 'stock_movements is append-only; post a reversing movement'); END;

-- ---------------------------------------------------------------------------
-- customers
--
-- normalized_name is UNIQUE on purpose. A khata book has one page per name; two
-- pages headed "Ramesh" is how a real shop loses money. Forcing the owner to
-- disambiguate at creation ("Ramesh Tailor") makes "Ramesh's balance?" a
-- single-row answer instead of a guess.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS customers (
    id                 INTEGER PRIMARY KEY,
    name               TEXT NOT NULL,
    normalized_name    TEXT NOT NULL UNIQUE,
    phone              TEXT UNIQUE,
    credit_limit_paise INTEGER CHECK (credit_limit_paise IS NULL OR credit_limit_paise >= 0),
    note               TEXT,
    is_active          INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK (normalized_name = lower(normalized_name) AND normalized_name <> ''),
    CHECK (phone IS NULL OR phone GLOB '[0-9]*')
) STRICT;

-- ---------------------------------------------------------------------------
-- bills - draft and finalized are STRUCTURALLY different, not a boolean
--
-- The CHECK below makes the two states carry different column sets:
--     draft      -> invoice_no IS NULL, finalized_at IS NULL, every total NULL
--     finalized  -> invoice_no NOT NULL, finalized_at NOT NULL, totals NOT NULL
-- There is therefore no such thing as "the total of a draft bill". Code that
-- forgets to check status gets a NULL, not a plausible-looking number, and the
-- NOT NULL columns on an invoice cannot be populated without going through
-- finalise. A boolean `is_final` would have allowed a half-finalised row.
--
-- void is reachable only from finalized (a draft is simply deleted). Voiding
-- keeps the invoice number - GST requires the serial to remain accounted for.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bills (
    id                  INTEGER PRIMARY KEY,
    status              TEXT NOT NULL DEFAULT 'draft'
                        CHECK (status IN ('draft','finalized','void')),
    owner_id            TEXT NOT NULL DEFAULT '*',
    customer_id         INTEGER REFERENCES customers(id),
    customer_name_snapshot TEXT,

    -- place of supply drives CGST+SGST vs IGST; snapshotted so a later change
    -- to the shop's registration cannot rewrite a historical invoice
    supplier_state_code TEXT CHECK (supplier_state_code IS NULL
                                    OR supplier_state_code GLOB '[0-9][0-9]'),
    place_of_supply_state_code TEXT CHECK (place_of_supply_state_code IS NULL
                                    OR place_of_supply_state_code GLOB '[0-9][0-9]'),
    tax_treatment       TEXT CHECK (tax_treatment IS NULL
                                    OR tax_treatment IN ('intra_state','inter_state')),

    invoice_no          TEXT UNIQUE,
    fy                  TEXT,

    total_taxable_paise INTEGER CHECK (total_taxable_paise IS NULL OR total_taxable_paise >= 0),
    total_cgst_paise    INTEGER CHECK (total_cgst_paise IS NULL OR total_cgst_paise >= 0),
    total_sgst_paise    INTEGER CHECK (total_sgst_paise IS NULL OR total_sgst_paise >= 0),
    total_igst_paise    INTEGER CHECK (total_igst_paise IS NULL OR total_igst_paise >= 0),
    total_discount_paise INTEGER NOT NULL DEFAULT 0 CHECK (total_discount_paise >= 0),
    grand_total_paise   INTEGER CHECK (grand_total_paise IS NULL OR grand_total_paise >= 0),
    round_off_paise     INTEGER CHECK (round_off_paise IS NULL
                                       OR round_off_paise BETWEEN -49 AND 50),
    total_payable_paise INTEGER CHECK (total_payable_paise IS NULL OR total_payable_paise >= 0),

    note                TEXT,
    idempotency_key     TEXT UNIQUE,
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    finalized_at        TEXT,
    -- optional: who cut the invoice. Copied onto the sale movements by the
    -- finalise trigger so the ledger keeps an actor even though the caller no
    -- longer writes those rows. Falls back to owner_id.
    finalized_by        TEXT,
    voided_at           TEXT,
    void_reason         TEXT,

    -- IST calendar date of the sale. Derived, so "today's sales" can never be
    -- computed off a UTC date and lose the 00:00-05:30 IST window.
    business_date       TEXT GENERATED ALWAYS AS
                        (date(finalized_at, '+330 minutes')) STORED,

    -- the structural draft/final distinction. EVERY money column is listed on
    -- the draft side: an earlier revision omitted the CGST/SGST/IGST and
    -- discount totals, so a draft could sit there carrying bogus tax that no
    -- reader would question.
    CHECK (
        (status = 'draft'
            AND invoice_no IS NULL AND finalized_at IS NULL AND voided_at IS NULL
            AND fy IS NULL AND tax_treatment IS NULL
            AND total_payable_paise IS NULL AND grand_total_paise IS NULL
            AND total_taxable_paise IS NULL AND round_off_paise IS NULL
            AND total_cgst_paise IS NULL AND total_sgst_paise IS NULL
            AND total_igst_paise IS NULL AND total_discount_paise = 0)
        OR
        (status IN ('finalized','void')
            AND invoice_no IS NOT NULL AND finalized_at IS NOT NULL
            AND total_payable_paise IS NOT NULL AND grand_total_paise IS NOT NULL
            AND total_taxable_paise IS NOT NULL AND round_off_paise IS NOT NULL
            -- NOT NULL matters here for more than tidiness: the reconcile
            -- trigger below compares with <>, and NULL <> x is NULL, not true,
            -- so a NULL component total would slip past the whole check.
            AND total_cgst_paise IS NOT NULL AND total_sgst_paise IS NOT NULL
            AND total_igst_paise IS NOT NULL
            AND tax_treatment IS NOT NULL AND fy IS NOT NULL)
    ),
    -- intra-state means CGST+SGST only; inter-state means IGST only
    CHECK (
        tax_treatment IS NULL OR
        (tax_treatment = 'intra_state' AND COALESCE(total_igst_paise,0) = 0) OR
        (tax_treatment = 'inter_state' AND COALESCE(total_cgst_paise,0) = 0
                                       AND COALESCE(total_sgst_paise,0) = 0)
    ),
    CHECK (total_payable_paise IS NULL OR total_payable_paise % 100 = 0),
    CHECK ((status = 'void') = (voided_at IS NOT NULL))
) STRICT;

CREATE INDEX IF NOT EXISTS ix_bills_status        ON bills(status, created_at);
CREATE INDEX IF NOT EXISTS ix_bills_business_date ON bills(business_date, status);
CREATE INDEX IF NOT EXISTS ix_bills_customer      ON bills(customer_id);
CREATE INDEX IF NOT EXISTS ix_bills_owner_draft   ON bills(owner_id, status, created_at);

-- ---------------------------------------------------------------------------
-- bill_items - every commercially relevant field is SNAPSHOTTED
--
-- name, hsn, slab, unit price, pack size and cost are copied at bill time. When
-- the owner raises the price of atta tomorrow, yesterday's invoice must still
-- reprint identically - a PDF regenerated from live product rows would be a
-- different tax document, which is not allowed.
--
-- The below-cost guard: cogs_paise is the landed (tax-inclusive) cost of the
-- quantity sold. A line that realises less than that CANNOT be inserted unless
-- below_cost_ack = 1 is set explicitly. Refusal by constraint; the owner can
-- still clear old stock, but only by saying so. cogs_paise is *derived* by a
-- CHECK from the cost snapshot and the quantity, so the guard cannot be
-- defeated by passing cogs_paise = 0.
--
-- THE MONEY COLUMNS ARE ALL DERIVED BY CHECK. Given
--   (qty_base, unit_price_paise, price_basis_base_qty, discount_paise,
--    gst_rate_bp, price_is_tax_inclusive)
-- every one of line_value / gross / taxable / cgst / sgst / igst / cogs is
-- determined by an exact integer formula, and each is pinned here. The
-- formulae are the literal SQL transcription of kirana.gst.compute_line and
-- money.div_round_half_up (halves away from zero, all operands non-negative):
--
--     round_half_up(a, b)  ==  (2*a + b) / (2*b)      [integer division]
--
-- This matters because GST is the one rule in this system with an exact
-- integer answer. Before these CHECKs existed the schema only enforced the
-- *reconciliation identity* (taxable + tax = gross), which a 0%-slab line
-- carrying ₹9.46 of CGST and ₹9.46 of SGST satisfies perfectly well - and that
-- line would then propagate into the HSN summary, the invoice PDF and GSTR-1.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bill_items (
    id                   INTEGER PRIMARY KEY,
    bill_id              INTEGER NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
    line_no              INTEGER NOT NULL CHECK (line_no > 0),
    product_id           INTEGER NOT NULL REFERENCES products(id),

    -- snapshots
    sku_code             TEXT NOT NULL,
    name_snapshot        TEXT NOT NULL,
    hsn_code             TEXT NOT NULL,
    gst_rate_bp          INTEGER NOT NULL
                         CHECK (gst_rate_bp IN (0,25,300,500,1200,1800,2800)),
    dimension            TEXT NOT NULL CHECK (dimension IN ('mass','volume','count')),
    is_loose             INTEGER NOT NULL CHECK (is_loose IN (0,1)),
    pack_qty_base        INTEGER CHECK (pack_qty_base IS NULL OR pack_qty_base > 0),
    price_basis_base_qty INTEGER NOT NULL CHECK (price_basis_base_qty > 0),
    unit_price_paise     INTEGER NOT NULL CHECK (unit_price_paise >= 0),
    mrp_paise_snapshot   INTEGER NOT NULL CHECK (mrp_paise_snapshot > 0),
    cost_paise_snapshot  INTEGER NOT NULL CHECK (cost_paise_snapshot >= 0),
    price_is_tax_inclusive INTEGER NOT NULL DEFAULT 1
                         CHECK (price_is_tax_inclusive IN (0,1)),

    qty_base             INTEGER NOT NULL CHECK (qty_base > 0),
    qty_display          TEXT NOT NULL,

    -- computed by kirana.gst, stored so the invoice is reproducible byte for byte
    line_value_paise     INTEGER NOT NULL CHECK (line_value_paise >= 0),
    discount_paise       INTEGER NOT NULL DEFAULT 0 CHECK (discount_paise >= 0),
    gross_paise          INTEGER NOT NULL CHECK (gross_paise >= 0),
    taxable_paise        INTEGER NOT NULL CHECK (taxable_paise >= 0),
    cgst_paise           INTEGER NOT NULL DEFAULT 0 CHECK (cgst_paise >= 0),
    sgst_paise           INTEGER NOT NULL DEFAULT 0 CHECK (sgst_paise >= 0),
    igst_paise           INTEGER NOT NULL DEFAULT 0 CHECK (igst_paise >= 0),
    cogs_paise           INTEGER NOT NULL CHECK (cogs_paise >= 0),
    below_cost_ack       INTEGER NOT NULL DEFAULT 0 CHECK (below_cost_ack IN (0,1)),

    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),

    UNIQUE (bill_id, line_no),
    -- one line per product per bill: "make it 6 Maggi" must edit the line, not
    -- append a second one, otherwise the oversell check sees two half-quantities
    UNIQUE (bill_id, product_id),

    -- SELLING ABOVE MRP IS AN OFFENCE under the Legal Metrology (Packaged
    -- Commodities) Rules. products carries the same CHECK against the live
    -- price; this one stops a bill line overriding it. No acknowledgement flag:
    -- unlike a below-cost sale there is no lawful version of this.
    CHECK (unit_price_paise <= mrp_paise_snapshot),

    -- --- derived money, step by step (see the header comment) ---
    -- 1. line value = round_half_up(qty x unit_price / basis)
    CHECK (line_value_paise =
           (2 * qty_base * unit_price_paise + price_basis_base_qty)
           / (2 * price_basis_base_qty)),
    -- 2. discount comes off the rounded line value
    CHECK (gross_paise = line_value_paise - discount_paise),
    CHECK (discount_paise <= line_value_paise),
    -- 3. taxable value. Inclusive: back out of the gross. Exclusive: the gross
    --    IS the taxable value and tax is added on top.
    CHECK (taxable_paise =
           CASE WHEN price_is_tax_inclusive = 1
                THEN (2 * gross_paise * 10000 + (10000 + gst_rate_bp))
                     / (2 * (10000 + gst_rate_bp))
                ELSE gross_paise END),
    -- 4. total tax. Inclusive: by subtraction, so taxable + tax == gross
    --    exactly and the customer pays the printed MRP. Exclusive: one
    --    rounding of taxable x rate.
    CHECK (cgst_paise + sgst_paise + igst_paise =
           CASE WHEN price_is_tax_inclusive = 1
                THEN gross_paise - taxable_paise
                ELSE (2 * gross_paise * gst_rate_bp + 10000) / 20000 END),
    -- 5. exactly one side of the split is used
    CHECK ((igst_paise = 0) OR (cgst_paise = 0 AND sgst_paise = 0)),
    -- 6. the CGST/SGST halving, including the house convention that an odd
    --    paisa goes to CGST. Skipped on an IGST line, where both are zero.
    CHECK (igst_paise <> 0 OR cgst_paise = (cgst_paise + sgst_paise + 1) / 2),
    -- 7. cost of goods sold, on the same rounding rule as the line value.
    --    Derived, so cogs_paise = 0 can no longer be used to walk past the
    --    below-cost guard (and to hide the line from v_below_cost_sales, which
    --    compares the same two columns).
    CHECK (cogs_paise =
           (2 * qty_base * cost_paise_snapshot + price_basis_base_qty)
           / (2 * price_basis_base_qty)),

    -- packaged lines must be whole packs
    CHECK (is_loose = 1 OR (pack_qty_base IS NOT NULL AND qty_base % pack_qty_base = 0)),
    -- SELLING BELOW COST REQUIRES AN EXPLICIT ACKNOWLEDGEMENT
    CHECK (gross_paise >= cogs_paise OR below_cost_ack = 1)
) STRICT;

CREATE INDEX IF NOT EXISTS ix_bill_items_bill    ON bill_items(bill_id);
CREATE INDEX IF NOT EXISTS ix_bill_items_product ON bill_items(product_id);

-- ---------------------------------------------------------------------------
-- payments
--
-- A khata sale is a payment with mode='khata' against a bill; a settlement is a
-- payment with a customer and NO bill. The CHECKs make the impossible
-- combinations unrepresentable:
--   * khata mode without a customer  -> refused
--   * "settling khata with khata"    -> refused
--   * a payment attached to nothing  -> refused
-- Because customer_id is a real FK, settling the khata of a customer who does
-- not exist fails at the schema level, exactly as the brief demands.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS payments (
    id              INTEGER PRIMARY KEY,
    bill_id         INTEGER REFERENCES bills(id),
    customer_id     INTEGER REFERENCES customers(id),
    mode            TEXT NOT NULL CHECK (mode IN ('cash','upi','card','khata')),
    amount_paise    INTEGER NOT NULL CHECK (amount_paise > 0),
    reference       TEXT,
    note            TEXT,
    overpay_ack     INTEGER NOT NULL DEFAULT 0 CHECK (overpay_ack IN (0,1)),
    idempotency_key TEXT UNIQUE,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    business_date   TEXT GENERATED ALWAYS AS (date(created_at, '+330 minutes')) STORED,

    CHECK (bill_id IS NOT NULL OR customer_id IS NOT NULL),
    CHECK (mode <> 'khata' OR customer_id IS NOT NULL),
    CHECK (mode <> 'khata' OR bill_id IS NOT NULL)   -- khata is credit taken, not given
) STRICT;

CREATE INDEX IF NOT EXISTS ix_payments_bill     ON payments(bill_id);
CREATE INDEX IF NOT EXISTS ix_payments_customer ON payments(customer_id);
CREATE INDEX IF NOT EXISTS ix_payments_day      ON payments(business_date, mode);

-- ---------------------------------------------------------------------------
-- khata_entries - APPEND-ONLY CREDIT LEDGER
--
-- There is no balance column anywhere. A balance is SUM(delta_paise), exposed
-- by v_khata_balance, and a per-entry running balance by v_khata_running using
-- a window function. A stored balance drifts the moment one write path forgets
-- to update it; a derived one cannot.
--
-- Sign convention: delta_paise > 0 means the customer owes the shop more.
--     charge     +  (goods taken on credit)
--     payment    -  (customer settles)
--     adjustment +/- (written off, correction) - reason mandatory
--
-- The entries are created by triggers on payments, so a credit sale physically
-- cannot be recorded without the ledger moving.
--
-- THE FOUR WAYS A ROW GETS IN HERE, and nothing else is representable:
--
--   1. credit sale        entry_type='charge',  payment_id NOT NULL, bill_id
--                         NOT NULL. Written by trg_payment_khata_charge only.
--   2. settlement         entry_type='payment', payment_id NOT NULL. Written by
--                         trg_payment_khata_settlement only. A settlement
--                         therefore always has a tender row behind it, so the
--                         day's cash/UPI split can never miss money.
--   3. AD-HOC CHARGE      entry_type='charge',  payment_id NULL, bill_id NULL,
--                         reason mandatory, idempotency_key mandatory. This is
--                         the brief's literal "put ₹500 on Ramesh's credit":
--                         goods went out on the book with no invoice cut.
--   4. opening / adjustment  reason mandatory. Carrying the paper book forward,
--                         a write-off, or the reversal of a voided credit sale.
--
-- Ad-hoc charge (3) is the case the earlier revision had no sanctioned path
-- for: `payments` refuses mode='khata' without a bill_id, and the docs said
-- "never insert khata_entries directly" while the schema happily accepted it,
-- unconstrained and with no replay protection. It is now a first-class,
-- constrained event with its own idempotency key rather than a documented
-- prohibition that nothing enforced. Design note in docs/DECISIONS.md D16.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS khata_entries (
    id           INTEGER PRIMARY KEY,
    customer_id  INTEGER NOT NULL REFERENCES customers(id),
    entry_type   TEXT NOT NULL CHECK (entry_type IN ('opening','charge','payment','adjustment')),
    delta_paise  INTEGER NOT NULL CHECK (delta_paise <> 0),
    bill_id      INTEGER REFERENCES bills(id),
    payment_id   INTEGER REFERENCES payments(id),
    reason       TEXT,
    actor        TEXT,
    idempotency_key TEXT UNIQUE,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    business_date TEXT GENERATED ALWAYS AS (date(created_at, '+330 minutes')) STORED,

    CHECK (
        (entry_type IN ('opening','charge')  AND delta_paise > 0) OR
        (entry_type = 'payment'              AND delta_paise < 0) OR
        (entry_type = 'adjustment')
    ),
    -- an owner-asserted number always says why
    CHECK (entry_type NOT IN ('adjustment','opening')
           OR (reason IS NOT NULL AND reason <> '')),

    -- a settlement must have a tender row behind it. Otherwise money can leave
    -- the khata without appearing in the day's cash/UPI split.
    CHECK (entry_type <> 'payment' OR payment_id IS NOT NULL),

    -- an entry that names a bill came from that bill's payment, except for the
    -- reversing adjustment a void writes. A 'charge' cannot forge a bill link.
    CHECK (bill_id IS NULL OR payment_id IS NOT NULL OR entry_type = 'adjustment'),

    -- THE AD-HOC CHARGE. No payment, therefore no bill, and it must carry both
    -- a reason and an idempotency key - it is a mutating operation reachable
    -- straight from a Telegram message, so a redelivery has to collide here.
    CHECK (entry_type <> 'charge' OR payment_id IS NOT NULL
           OR (bill_id IS NULL
               AND reason IS NOT NULL AND reason <> ''
               AND idempotency_key IS NOT NULL))
) STRICT;

CREATE INDEX IF NOT EXISTS ix_khata_customer ON khata_entries(customer_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_khata_payment
    ON khata_entries(payment_id) WHERE payment_id IS NOT NULL;

-- A deactivated khata page means "no more credit", not "the debt is forgiven".
-- New charges are refused; settlements are always allowed, because a customer
-- must be able to pay off an account that has been closed to further credit.
CREATE TRIGGER IF NOT EXISTS trg_khata_no_charge_to_inactive
BEFORE INSERT ON khata_entries
FOR EACH ROW
WHEN NEW.entry_type IN ('charge','opening')
 AND (SELECT is_active FROM customers WHERE id = NEW.customer_id) = 0
BEGIN
    SELECT RAISE(ABORT,
      'that khata account is closed to new credit; reactivate the customer first');
END;

CREATE TRIGGER IF NOT EXISTS trg_khata_no_update
BEFORE UPDATE ON khata_entries
BEGIN SELECT RAISE(ABORT, 'khata_entries is append-only; post an adjustment'); END;

CREATE TRIGGER IF NOT EXISTS trg_khata_no_delete
BEFORE DELETE ON khata_entries
BEGIN SELECT RAISE(ABORT, 'khata_entries is append-only; post an adjustment'); END;

-- "don't settle a khata that doesn't exist": a payment against a customer with
-- nothing outstanding is refused by the database.
CREATE TRIGGER IF NOT EXISTS trg_khata_settlement_needs_balance
BEFORE INSERT ON khata_entries
FOR EACH ROW
WHEN NEW.entry_type = 'payment'
 AND COALESCE((SELECT SUM(delta_paise) FROM khata_entries
                WHERE customer_id = NEW.customer_id), 0) <= 0
BEGIN
    SELECT RAISE(ABORT, 'customer has no outstanding khata balance to settle');
END;

-- overpayment turns into an advance; allowed, but only when acknowledged on the
-- originating payment row.
CREATE TRIGGER IF NOT EXISTS trg_khata_no_silent_overpay
BEFORE INSERT ON khata_entries
FOR EACH ROW
WHEN NEW.entry_type = 'payment'
 -- a zero/negative balance is the "no khata to settle" case above; this trigger
 -- is only about paying MORE than is owed
 AND COALESCE((SELECT SUM(delta_paise) FROM khata_entries
                WHERE customer_id = NEW.customer_id), 0) > 0
 AND (-NEW.delta_paise) > COALESCE((SELECT SUM(delta_paise) FROM khata_entries
                                     WHERE customer_id = NEW.customer_id), 0)
 AND COALESCE((SELECT overpay_ack FROM payments WHERE id = NEW.payment_id), 0) = 0
BEGIN
    SELECT RAISE(ABORT,
      'payment exceeds the outstanding khata balance; confirm to record it as an advance');
END;

-- "Ramesh paid ₹300" when there is no Ramesh must not answer "Ramesh has nothing
-- outstanding". payments.customer_id IS a FOREIGN KEY, but SQLite runs the AFTER
-- INSERT triggers below - and therefore the settlement-needs-balance check on
-- khata_entries - before the FK violation surfaces, so the refusal the caller saw
-- was the wrong one. This BEFORE trigger runs first and says the true thing.
CREATE TRIGGER IF NOT EXISTS trg_payments_customer_must_exist
BEFORE INSERT ON payments
FOR EACH ROW
WHEN NEW.customer_id IS NOT NULL
 AND NOT EXISTS (SELECT 1 FROM customers WHERE id = NEW.customer_id)
BEGIN
    SELECT RAISE(ABORT, 'no such customer; open a khata page for them first');
END;

-- a credit sale automatically posts the charge - the ledger cannot be missed
CREATE TRIGGER IF NOT EXISTS trg_payment_khata_charge
AFTER INSERT ON payments
FOR EACH ROW
WHEN NEW.mode = 'khata'
BEGIN
    INSERT INTO khata_entries (customer_id, entry_type, delta_paise, bill_id, payment_id, reason)
    VALUES (NEW.customer_id, 'charge', NEW.amount_paise, NEW.bill_id, NEW.id,
            'credit sale on bill ' || NEW.bill_id);
END;

-- a bill-less payment from a named customer is a khata settlement
CREATE TRIGGER IF NOT EXISTS trg_payment_khata_settlement
AFTER INSERT ON payments
FOR EACH ROW
WHEN NEW.mode <> 'khata' AND NEW.bill_id IS NULL AND NEW.customer_id IS NOT NULL
BEGIN
    INSERT INTO khata_entries (customer_id, entry_type, delta_paise, payment_id, reason)
    VALUES (NEW.customer_id, 'payment', -NEW.amount_paise, NEW.id,
            'settlement by ' || NEW.mode);
END;

CREATE TRIGGER IF NOT EXISTS trg_payments_no_update
BEFORE UPDATE ON payments
BEGIN SELECT RAISE(ABORT, 'payments are immutable; reverse with a new entry'); END;

CREATE TRIGGER IF NOT EXISTS trg_payments_no_delete
BEFORE DELETE ON payments
BEGIN SELECT RAISE(ABORT, 'payments are immutable; reverse with a new entry'); END;

-- ---------------------------------------------------------------------------
-- bill lifecycle triggers
-- ---------------------------------------------------------------------------

-- items are editable only while the bill is a draft
CREATE TRIGGER IF NOT EXISTS trg_bill_items_insert_draft_only
BEFORE INSERT ON bill_items
FOR EACH ROW
WHEN (SELECT status FROM bills WHERE id = NEW.bill_id) <> 'draft'
BEGIN SELECT RAISE(ABORT, 'items can only be added to a draft bill'); END;

CREATE TRIGGER IF NOT EXISTS trg_bill_items_update_draft_only
BEFORE UPDATE ON bill_items
FOR EACH ROW
WHEN (SELECT status FROM bills WHERE id = OLD.bill_id) <> 'draft'
BEGIN SELECT RAISE(ABORT, 'a finalized bill cannot be edited; void it and re-issue'); END;

CREATE TRIGGER IF NOT EXISTS trg_bill_items_delete_draft_only
BEFORE DELETE ON bill_items
FOR EACH ROW
WHEN (SELECT status FROM bills WHERE id = OLD.bill_id) NOT IN ('draft')
BEGIN SELECT RAISE(ABORT, 'a finalized bill cannot be edited; void it and re-issue'); END;

-- legal status transitions only
CREATE TRIGGER IF NOT EXISTS trg_bills_status_transition
BEFORE UPDATE OF status ON bills
FOR EACH ROW
WHEN NOT (
      (OLD.status = 'draft'     AND NEW.status IN ('draft','finalized'))
   OR (OLD.status = 'finalized' AND NEW.status IN ('finalized','void'))
   OR (OLD.status = 'void'      AND NEW.status = 'void')
)
BEGIN SELECT RAISE(ABORT, 'illegal bill status transition'); END;

-- a finalized bill's money never changes again
CREATE TRIGGER IF NOT EXISTS trg_bills_finalized_immutable
BEFORE UPDATE ON bills
FOR EACH ROW
WHEN OLD.status IN ('finalized','void')
 AND (   NEW.invoice_no          IS NOT OLD.invoice_no
      OR NEW.total_payable_paise IS NOT OLD.total_payable_paise
      OR NEW.total_taxable_paise IS NOT OLD.total_taxable_paise
      OR NEW.total_cgst_paise    IS NOT OLD.total_cgst_paise
      OR NEW.total_sgst_paise    IS NOT OLD.total_sgst_paise
      OR NEW.total_igst_paise    IS NOT OLD.total_igst_paise
      OR NEW.round_off_paise     IS NOT OLD.round_off_paise
      OR NEW.finalized_at        IS NOT OLD.finalized_at)
BEGIN SELECT RAISE(ABORT, 'a finalized invoice is immutable'); END;

-- a draft with no lines is not a bill
CREATE TRIGGER IF NOT EXISTS trg_bills_finalize_needs_items
BEFORE UPDATE OF status ON bills
FOR EACH ROW
WHEN NEW.status = 'finalized' AND OLD.status = 'draft'
 AND (SELECT COUNT(*) FROM bill_items WHERE bill_id = NEW.id) = 0
BEGIN SELECT RAISE(ABORT, 'cannot finalize an empty bill'); END;

-- the totals written at finalise must equal the sum of the lines
CREATE TRIGGER IF NOT EXISTS trg_bills_finalize_totals_reconcile
BEFORE UPDATE OF status ON bills
FOR EACH ROW
WHEN NEW.status = 'finalized' AND OLD.status = 'draft'
 AND (
      NEW.total_taxable_paise <> (SELECT COALESCE(SUM(taxable_paise),0)
                                    FROM bill_items WHERE bill_id = NEW.id)
   OR NEW.total_cgst_paise    <> (SELECT COALESCE(SUM(cgst_paise),0)
                                    FROM bill_items WHERE bill_id = NEW.id)
   OR NEW.total_sgst_paise    <> (SELECT COALESCE(SUM(sgst_paise),0)
                                    FROM bill_items WHERE bill_id = NEW.id)
   OR NEW.total_igst_paise    <> (SELECT COALESCE(SUM(igst_paise),0)
                                    FROM bill_items WHERE bill_id = NEW.id)
   OR NEW.grand_total_paise   <> NEW.total_taxable_paise + NEW.total_cgst_paise
                                 + NEW.total_sgst_paise + NEW.total_igst_paise
   OR NEW.total_payable_paise <> NEW.grand_total_paise + NEW.round_off_paise
 )
BEGIN
    SELECT RAISE(ABORT, 'bill totals do not reconcile with its line items');
END;

-- money in must equal money owed
CREATE TRIGGER IF NOT EXISTS trg_bills_finalize_payments_reconcile
BEFORE UPDATE OF status ON bills
FOR EACH ROW
WHEN NEW.status = 'finalized' AND OLD.status = 'draft'
 AND NEW.total_payable_paise <> (SELECT COALESCE(SUM(amount_paise),0)
                                   FROM payments WHERE bill_id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'tendered payments do not add up to the bill total');
END;

-- ---------------------------------------------------------------------------
-- FINALISE MOVES THE STOCK. The caller does not.
--
-- This is the single most important trigger in the file. Previously the
-- finalise sequence was a four-step convention documented in DOMAIN.md, and
-- nothing tied bill_items to stock_movements. Three separate failures were
-- reachable by a caller that got the convention wrong:
--
--   (a) skip the stock step  -> a finalized tax invoice exists for goods that
--       never left the shelf. Undetectable: cache and ledger agree with each
--       other and are both wrong relative to the bill.
--   (b) run the stock step twice -> stock double-decrements.
--   (c) post the wrong quantity  -> accepted silently.
--
-- Now the stock step IS the status flip. Deriving the movements from
-- bill_items inside the same statement makes (a) and (c) unrepresentable, and
-- ux_stock_movement_bill_sale makes (b) collide.
--
-- The oversell guard still fires here: CHECK (balance_after_base >= 0) on the
-- inserted row aborts the UPDATE statement, which unwinds the whole trigger
-- program including the status flip, so the bill stays a draft. The caller's
-- db.transaction() then rolls back the invoice number and the payments too -
-- SQLite's default ON CONFLICT ABORT undoes the *statement*, and the
-- surrounding transaction is what undoes the rest. Both halves are required
-- and both are tested (TestFinalizeMovesStock).
--
-- UNIQUE (bill_id, product_id) on bill_items guarantees each product appears
-- at most once, so reading products.qty_on_hand_base inside the SELECT cannot
-- race the per-row AFTER INSERT trigger that updates it.
-- ---------------------------------------------------------------------------
CREATE TRIGGER IF NOT EXISTS trg_bills_finalize_moves_stock
AFTER UPDATE OF status ON bills
FOR EACH ROW
WHEN NEW.status = 'finalized' AND OLD.status = 'draft'
BEGIN
    INSERT INTO stock_movements (
        product_id, movement_type, delta_base, balance_after_base,
        unit_cost_paise, reason, ref_type, ref_id, actor
    )
    SELECT bi.product_id, 'sale', -bi.qty_base, p.qty_on_hand_base - bi.qty_base,
           bi.cost_paise_snapshot,
           'sale on ' || NEW.invoice_no,
           'bill', NEW.id,
           COALESCE(NEW.finalized_by, NEW.owner_id)
      FROM bill_items bi
      JOIN products p ON p.id = bi.product_id
     WHERE bi.bill_id = NEW.id
     ORDER BY bi.line_no;
END;

-- Voiding puts the goods back, by the same mechanism and for the same reason.
CREATE TRIGGER IF NOT EXISTS trg_bills_void_returns_stock
AFTER UPDATE OF status ON bills
FOR EACH ROW
WHEN NEW.status = 'void' AND OLD.status = 'finalized'
BEGIN
    INSERT INTO stock_movements (
        product_id, movement_type, delta_base, balance_after_base,
        unit_cost_paise, reason, ref_type, ref_id, actor
    )
    SELECT bi.product_id, 'sale_reversal', bi.qty_base, p.qty_on_hand_base + bi.qty_base,
           bi.cost_paise_snapshot,
           'void of ' || NEW.invoice_no || ': ' || COALESCE(NEW.void_reason, ''),
           'bill', NEW.id,
           COALESCE(NEW.finalized_by, NEW.owner_id)
      FROM bill_items bi
      JOIN products p ON p.id = bi.product_id
     WHERE bi.bill_id = NEW.id
     ORDER BY bi.line_no;
END;

-- stock may only be decremented by a bill that is finalized, and only returned
-- by one that is void. Together with trg_bill_items_*_draft_only this is what
-- makes "stock moves on finalise, and only on finalise" structural. The
-- companion CHECK on stock_movements forces ref_type='bill' on every sale, so
-- this trigger can no longer be skipped by leaving ref_type NULL.
CREATE TRIGGER IF NOT EXISTS trg_stock_movement_bill_must_be_final
BEFORE INSERT ON stock_movements
FOR EACH ROW
WHEN NEW.movement_type = 'sale'
 AND (SELECT status FROM bills WHERE id = NEW.ref_id) IS NOT 'finalized'
BEGIN
    SELECT RAISE(ABORT, 'stock can only be decremented by a finalized bill');
END;

CREATE TRIGGER IF NOT EXISTS trg_stock_movement_reversal_bill_must_be_void
BEFORE INSERT ON stock_movements
FOR EACH ROW
WHEN NEW.movement_type = 'sale_reversal'
 AND (SELECT status FROM bills WHERE id = NEW.ref_id) IS NOT 'void'
BEGIN
    SELECT RAISE(ABORT, 'stock is only returned to the shelf by voiding the invoice');
END;

-- ...and it must move exactly what the invoice says it moved. This is what
-- closes failure (c): a sale movement for a quantity the bill does not carry,
-- or for a product that is not on the bill at all, is refused.
CREATE TRIGGER IF NOT EXISTS trg_stock_movement_sale_matches_bill_line
BEFORE INSERT ON stock_movements
FOR EACH ROW
WHEN NEW.movement_type IN ('sale','sale_reversal')
 AND NOT EXISTS (
       SELECT 1 FROM bill_items
        WHERE bill_id = NEW.ref_id
          AND product_id = NEW.product_id
          AND qty_base = abs(NEW.delta_base))
BEGIN
    SELECT RAISE(ABORT,
      'a sale movement must match a line on its bill, quantity included');
END;

-- only drafts can be deleted; a finalized invoice is voided, never removed
CREATE TRIGGER IF NOT EXISTS trg_bills_delete_draft_only
BEFORE DELETE ON bills
FOR EACH ROW
WHEN OLD.status <> 'draft'
BEGIN SELECT RAISE(ABORT, 'a finalized invoice cannot be deleted; void it'); END;

-- ---------------------------------------------------------------------------
-- invoice_sequences - GST requires a consecutive serial per financial year
-- (rule 46(b) CGST Rules: unique, consecutive, <=16 characters, per FY series).
-- Allocated inside the finalise transaction, which is why writers use
-- BEGIN IMMEDIATE - two concurrent finalises must not draw the same number.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS invoice_sequences (
    fy        TEXT PRIMARY KEY,           -- Indian FY label, e.g. '2026-27'
    series    TEXT NOT NULL DEFAULT 'INV',
    next_seq  INTEGER NOT NULL DEFAULT 1 CHECK (next_seq >= 1),
    CHECK (fy GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]')
) STRICT;

-- ---------------------------------------------------------------------------
-- day_closures - "close the day" is a real event, not just a report
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS day_closures (
    business_date        TEXT PRIMARY KEY,
    closed_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    closed_by            TEXT,
    bill_count           INTEGER NOT NULL CHECK (bill_count >= 0),
    total_sales_paise    INTEGER NOT NULL CHECK (total_sales_paise >= 0),
    total_tax_paise      INTEGER NOT NULL CHECK (total_tax_paise >= 0),
    cash_paise           INTEGER NOT NULL DEFAULT 0 CHECK (cash_paise >= 0),
    upi_paise            INTEGER NOT NULL DEFAULT 0 CHECK (upi_paise >= 0),
    card_paise           INTEGER NOT NULL DEFAULT 0 CHECK (card_paise >= 0),
    khata_paise          INTEGER NOT NULL DEFAULT 0 CHECK (khata_paise >= 0),
    note                 TEXT,
    idempotency_key      TEXT UNIQUE,
    CHECK (business_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]')
) STRICT;

-- no back-dating a sale into a day that has already been closed off
CREATE TRIGGER IF NOT EXISTS trg_bills_no_finalize_into_closed_day
BEFORE UPDATE OF status ON bills
FOR EACH ROW
WHEN NEW.status = 'finalized' AND OLD.status = 'draft'
 AND EXISTS (SELECT 1 FROM day_closures
              WHERE business_date = date(NEW.finalized_at, '+330 minutes'))
BEGIN SELECT RAISE(ABORT, 'that business day is already closed'); END;

-- ---------------------------------------------------------------------------
-- idempotency_keys - Telegram redelivers; a replay must collide HERE
--
-- The tool layer does INSERT ... (key, tool_name, fingerprint, 'in_progress').
-- A redelivered update hits the PRIMARY KEY and raises IntegrityError; the
-- handler then SELECTs the stored result and returns it verbatim. The collision
-- happens in the database, inside the same transaction as the effect it
-- protects, so there is no window in which a retry can slip past.
--
-- request_fingerprint catches the nastier case: the same key with a *different*
-- payload, which means a client bug rather than a replay, and must be reported
-- rather than silently answered with the old result.
--
-- ON 'in_progress' AND WHY IT HAS A LEASE
-- Under the documented protocol an 'in_progress' row is never *committed*: it
-- is inserted and then updated to a terminal state inside one transaction, and
-- if that transaction rolls back the row goes with it. So a visible
-- 'in_progress' row means one of two things - a writer is holding the write
-- lock right now, or a process died mid-transaction and left debris.
--
-- The state was previously unrecoverable: every replay collided on the PK and
-- found nothing to return. Rather than delete the state (which would lose the
-- ability to say "an identical request is already running"), it now carries a
-- LEASE. Past lease_expires_at the row is reclaimable: DELETE it and re-insert.
-- v_idempotency_stale lists exactly the rows that rule applies to, so the
-- reclaim is a query, not a convention. Default lease is 300 seconds, which is
-- far longer than any transaction in this system.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key                 TEXT PRIMARY KEY,
    tool_name           TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'in_progress'
                        CHECK (status IN ('in_progress','succeeded','failed')),
    result_json         TEXT,
    error_json          TEXT,
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    lease_expires_at    TEXT NOT NULL
                        DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now','+300 seconds')),
    completed_at        TEXT,
    CHECK (status <> 'succeeded' OR result_json IS NOT NULL),
    CHECK (status <> 'failed'    OR error_json  IS NOT NULL),
    CHECK (status = 'in_progress' OR completed_at IS NOT NULL)
) STRICT;

CREATE INDEX IF NOT EXISTS ix_idempotency_created ON idempotency_keys(created_at);
CREATE INDEX IF NOT EXISTS ix_idempotency_tool    ON idempotency_keys(tool_name, created_at);

-- ---------------------------------------------------------------------------
-- artifacts - generated PDFs / PPTX, so "send me that bill again" is a lookup
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS artifacts (
    id              INTEGER PRIMARY KEY,
    kind            TEXT NOT NULL CHECK (kind IN ('invoice_pdf','analysis_pptx','report_pdf','csv')),
    path            TEXT NOT NULL,
    bill_id         INTEGER REFERENCES bills(id),
    period_start    TEXT,
    period_end      TEXT,
    sha256          TEXT,
    bytes           INTEGER CHECK (bytes IS NULL OR bytes >= 0),
    idempotency_key TEXT UNIQUE,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
) STRICT;

CREATE INDEX IF NOT EXISTS ix_artifacts_bill ON artifacts(bill_id, kind);

-- ===========================================================================
-- VIEWS - derived truth. Nothing below is stored.
-- ===========================================================================

-- Effective preferences: a per-user row shadows the shop-wide '*' default.
-- `for_owner` is the owner the row applies to; `is_default` says whether it came
-- from the shop-wide fallback. One row per (for_owner, pref_key).
CREATE VIEW IF NOT EXISTS v_owner_prefs_effective AS
SELECT o.owner_id AS for_owner, p.pref_key, p.pref_value, p.value_type,
       p.description, p.updated_at,
       CASE WHEN p.owner_id = '*' THEN 1 ELSE 0 END AS is_default
  FROM (SELECT DISTINCT owner_id FROM owner_prefs WHERE owner_id <> '*') o
  JOIN owner_prefs p
    ON p.owner_id = o.owner_id
    OR (p.owner_id = '*'
        AND NOT EXISTS (SELECT 1 FROM owner_prefs q
                         WHERE q.owner_id = o.owner_id AND q.pref_key = p.pref_key))
UNION ALL
SELECT '*', pref_key, pref_value, value_type, description, updated_at, 1
  FROM owner_prefs WHERE owner_id = '*';

-- stock, in display terms, with the reorder flag
CREATE VIEW IF NOT EXISTS v_stock_status AS
SELECT
    p.id, p.sku_code, p.name, p.brand, p.category,
    p.is_loose, p.dimension, p.base_unit, p.display_unit, p.pack_qty_base,
    p.qty_on_hand_base,
    CASE WHEN p.is_loose = 0 AND p.pack_qty_base IS NOT NULL
         THEN p.qty_on_hand_base / p.pack_qty_base END              AS packs_on_hand,
    p.reorder_level_base,
    CASE WHEN p.qty_on_hand_base <= 0                     THEN 'out'
         WHEN p.qty_on_hand_base <= p.reorder_level_base  THEN 'low'
         ELSE 'ok' END                                              AS stock_state,
    p.cost_paise, p.mrp_paise, p.sell_price_paise,
    p.sell_price_paise - p.cost_paise                               AS margin_paise,
    p.hsn_code, p.gst_rate_bp, p.is_active
  FROM products p;

-- the ledger's own answer, independent of the cached column
CREATE VIEW IF NOT EXISTS v_stock_ledger_balance AS
SELECT product_id, SUM(delta_base) AS ledger_qty_base, COUNT(*) AS movement_count
  FROM stock_movements
 GROUP BY product_id;

-- must always be empty. If it is not, the cache and the ledger disagree.
CREATE VIEW IF NOT EXISTS v_stock_drift AS
SELECT p.id AS product_id, p.sku_code, p.qty_on_hand_base,
       COALESCE(l.ledger_qty_base, 0) AS ledger_qty_base,
       p.qty_on_hand_base - COALESCE(l.ledger_qty_base, 0) AS drift_base
  FROM products p
  LEFT JOIN v_stock_ledger_balance l ON l.product_id = p.id
 WHERE p.qty_on_hand_base <> COALESCE(l.ledger_qty_base, 0);

-- The other half of the same audit. v_stock_drift compares the cache against
-- SUM(delta_base); this compares each row's balance_after_base against the
-- previous row's. trg_stock_movement_chain enforces the link at INSERT time,
-- but a writer that supplies an explicit rowid can insert *between* two
-- existing rows, where "the previous movement" is not the row the chain was
-- originally validated against. This view finds that; it must always be empty.
CREATE VIEW IF NOT EXISTS v_stock_chain_break AS
SELECT id, product_id, movement_type, delta_base, balance_after_base,
       prev_balance_base,
       prev_balance_base + delta_base AS expected_balance_after_base,
       balance_after_base - (prev_balance_base + delta_base) AS break_base,
       ref_type, ref_id, created_at
  FROM (
        SELECT m.*,
               COALESCE(LAG(m.balance_after_base)
                        OVER (PARTITION BY m.product_id ORDER BY m.id), 0)
                   AS prev_balance_base
          FROM stock_movements m
       )
 WHERE balance_after_base <> prev_balance_base + delta_base;

-- khata: running balance per entry, and the outstanding total per customer
CREATE VIEW IF NOT EXISTS v_khata_running AS
SELECT
    k.id, k.customer_id, c.name AS customer_name, k.entry_type, k.delta_paise,
    SUM(k.delta_paise) OVER (PARTITION BY k.customer_id ORDER BY k.id
                             ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
        AS balance_after_paise,
    k.bill_id, k.payment_id, k.reason, k.created_at, k.business_date
  FROM khata_entries k
  JOIN customers c ON c.id = k.customer_id;

CREATE VIEW IF NOT EXISTS v_khata_balance AS
SELECT
    c.id AS customer_id, c.name, c.phone, c.credit_limit_paise,
    COALESCE(SUM(k.delta_paise), 0)                AS balance_paise,
    COUNT(k.id)                                    AS entry_count,
    MAX(k.created_at)                              AS last_activity_at
  FROM customers c
  LEFT JOIN khata_entries k ON k.customer_id = c.id
 GROUP BY c.id, c.name, c.phone, c.credit_limit_paise;

-- HSN-wise tax table for the invoice (rule 46 requires it)
CREATE VIEW IF NOT EXISTS v_bill_hsn_summary AS
SELECT
    bi.bill_id, bi.hsn_code, bi.gst_rate_bp,
    SUM(bi.qty_base)      AS qty_base,
    SUM(bi.taxable_paise) AS taxable_paise,
    SUM(bi.cgst_paise)    AS cgst_paise,
    SUM(bi.sgst_paise)    AS sgst_paise,
    SUM(bi.igst_paise)    AS igst_paise
  FROM bill_items bi
 GROUP BY bi.bill_id, bi.hsn_code, bi.gst_rate_bp;

-- draft-bill working total. Named 'provisional' so nobody mistakes it for the
-- invoice total, which does not exist until finalise.
CREATE VIEW IF NOT EXISTS v_draft_bill_totals AS
SELECT
    b.id AS bill_id, b.owner_id, b.customer_id, b.created_at,
    COUNT(bi.id)                                  AS line_count,
    COALESCE(SUM(bi.taxable_paise), 0)            AS provisional_taxable_paise,
    COALESCE(SUM(bi.cgst_paise), 0)               AS provisional_cgst_paise,
    COALESCE(SUM(bi.sgst_paise), 0)               AS provisional_sgst_paise,
    COALESCE(SUM(bi.igst_paise), 0)               AS provisional_igst_paise,
    COALESCE(SUM(bi.taxable_paise + bi.cgst_paise + bi.sgst_paise + bi.igst_paise), 0)
                                                  AS provisional_grand_total_paise
  FROM bills b
  LEFT JOIN bill_items bi ON bi.bill_id = b.id
 WHERE b.status = 'draft'
 GROUP BY b.id, b.owner_id, b.customer_id, b.created_at;

-- Abandoned drafts. A draft holds NO stock reservation - the goods are still
-- sellable to whoever walks in next - so an abandoned one costs nothing and is
-- deliberately not auto-expired. This view exists so the owner can be told
-- "you have a bill open from Tuesday" and discard it, rather than having the
-- system quietly delete work in progress. `age_hours` is real hours.
CREATE VIEW IF NOT EXISTS v_stale_drafts AS
SELECT b.id AS bill_id, b.owner_id, b.customer_id, b.customer_name_snapshot,
       b.created_at,
       (julianday('now') - julianday(b.created_at)) * 24.0 AS age_hours,
       COUNT(bi.id) AS line_count,
       COALESCE(SUM(bi.taxable_paise + bi.cgst_paise + bi.sgst_paise + bi.igst_paise), 0)
           AS provisional_grand_total_paise
  FROM bills b
  LEFT JOIN bill_items bi ON bi.bill_id = b.id
 WHERE b.status = 'draft'
 GROUP BY b.id, b.owner_id, b.customer_id, b.customer_name_snapshot, b.created_at;

-- Reclaimable idempotency leases. An 'in_progress' row past its lease is the
-- debris of a crashed process: DELETE it and re-insert to retry. Anything in
-- here that is NOT stale means a writer is working right now.
CREATE VIEW IF NOT EXISTS v_idempotency_stale AS
SELECT key, tool_name, request_fingerprint, created_at, lease_expires_at,
       (julianday('now') - julianday(lease_expires_at)) * 86400.0 AS expired_seconds_ago
  FROM idempotency_keys
 WHERE status = 'in_progress'
   AND lease_expires_at < strftime('%Y-%m-%dT%H:%M:%fZ','now');

-- day close: sales, tax and the tender split
CREATE VIEW IF NOT EXISTS v_daily_sales AS
SELECT
    b.business_date,
    COUNT(DISTINCT b.id)                 AS bill_count,
    SUM(b.total_taxable_paise)           AS taxable_paise,
    SUM(b.total_cgst_paise)              AS cgst_paise,
    SUM(b.total_sgst_paise)              AS sgst_paise,
    SUM(b.total_igst_paise)              AS igst_paise,
    SUM(b.total_cgst_paise + b.total_sgst_paise + b.total_igst_paise) AS tax_paise,
    SUM(b.total_payable_paise)           AS payable_paise
  FROM bills b
 WHERE b.status = 'finalized'
 GROUP BY b.business_date;

CREATE VIEW IF NOT EXISTS v_daily_tender AS
SELECT
    b.business_date,
    SUM(CASE WHEN p.mode = 'cash'  THEN p.amount_paise ELSE 0 END) AS cash_paise,
    SUM(CASE WHEN p.mode = 'upi'   THEN p.amount_paise ELSE 0 END) AS upi_paise,
    SUM(CASE WHEN p.mode = 'card'  THEN p.amount_paise ELSE 0 END) AS card_paise,
    SUM(CASE WHEN p.mode = 'khata' THEN p.amount_paise ELSE 0 END) AS khata_paise
  FROM payments p
  JOIN bills b ON b.id = p.bill_id
 WHERE b.status = 'finalized'
 GROUP BY b.business_date;

-- sold-below-cost, for the guardrail report
CREATE VIEW IF NOT EXISTS v_below_cost_sales AS
SELECT
    bi.bill_id, b.invoice_no, b.business_date, bi.sku_code, bi.name_snapshot,
    bi.qty_display, bi.gross_paise, bi.cogs_paise,
    bi.cogs_paise - bi.gross_paise AS loss_paise, bi.below_cost_ack
  FROM bill_items bi
  JOIN bills b ON b.id = bi.bill_id
 WHERE bi.gross_paise < bi.cogs_paise
   AND b.status = 'finalized';

-- catalogue-level version of the same guardrail: priced below cost right now
CREATE VIEW IF NOT EXISTS v_negative_margin_products AS
SELECT id, sku_code, name, cost_paise, sell_price_paise,
       cost_paise - sell_price_paise AS shortfall_paise
  FROM products
 WHERE is_active = 1 AND sell_price_paise < cost_paise;

-- reorder list, ordered by how deep the hole is
CREATE VIEW IF NOT EXISTS v_reorder_suggestions AS
SELECT
    p.id, p.sku_code, p.name, p.brand, p.qty_on_hand_base, p.reorder_level_base,
    p.reorder_level_base - p.qty_on_hand_base AS shortfall_base,
    p.dimension, p.base_unit, p.display_unit, p.pack_qty_base, p.is_loose,
    p.cost_paise
  FROM products p
 WHERE p.is_active = 1
   AND p.qty_on_hand_base <= p.reorder_level_base
 ORDER BY (p.reorder_level_base - p.qty_on_hand_base) DESC;

-- sales velocity by SKU, for the analysis deck and reorder suggestions
CREATE VIEW IF NOT EXISTS v_sku_sales AS
SELECT
    bi.product_id, bi.sku_code, bi.name_snapshot, b.business_date,
    SUM(bi.qty_base)      AS qty_base_sold,
    SUM(bi.gross_paise)   AS gross_paise,
    SUM(bi.taxable_paise) AS taxable_paise,
    SUM(bi.gross_paise - bi.cogs_paise) AS margin_paise,
    COUNT(DISTINCT bi.bill_id) AS bill_count
  FROM bill_items bi
  JOIN bills b ON b.id = bi.bill_id
 WHERE b.status = 'finalized'
 GROUP BY bi.product_id, bi.sku_code, bi.name_snapshot, b.business_date;
