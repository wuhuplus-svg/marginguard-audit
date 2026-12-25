# Shopify Shipping & DDP Free Read-Only Audit Kit

Two zero-dependency Python 3 CLIs and two Google Sheets / Excel-compatible CSV templates for auditing shipping leaks **without** Shopify Plus, Carrier-Calculated Shipping (CCS), or third-party app installs.

> **Scope & Safety Notice**: Everything here is **read-only** diagnostic and evidence preparation. It makes zero API mutations, collects zero customer PII, does **not** submit carrier claims or guarantee refunds, and does **not** constitute legal, customs, or tax advice.

---

## 1. Quick-Start (Offline Demo — Zero Credentials)

Requires Python 3.8+ (stdlib only — no `pip install`).

```bash
# Track A: Shipping Profile Leak & HS/COO Readiness
python3 tools/shopify_profile_leak_audit.py --demo --out /tmp/profile_leaks.csv

# Track A + B: Carrier DIM-Weight & Cross-Border DDP Reconciliation
python3 tools/carrier_ddp_reconcile.py --demo --mode all --out-dir /tmp/reconcile_demo
```

Run the unit test suite:

```bash
python3 -m unittest tools/test_validation_tools.py
```

---

## 2. Live Read-Only Run for Track A (`shopify_profile_leak_audit.py`)

Create a **read-only** custom app token in Shopify Admin (**Settings → Apps and sales channels → Develop apps**):

1. Grant **only** these two read-only Admin API scopes:
   - `read_shipping`
   - `read_products`
   *(Do **not** grant any `write_*` scopes.)*
2. Install the custom app and copy the Admin API access token into your shell environment (never commit or paste it into files/emails):

```bash
export SHOPIFY_SHOP="your-store.myshopify.com"
export SHOPIFY_ADMIN_TOKEN="shpat_your_readonly_token"

python3 tools/shopify_profile_leak_audit.py \
  --weight-lb 15 \
  --price 200 \
  --oversized-tags "oversized,freight,ltl,heavy,bulky,pallet,white-glove" \
  --out ./profile_leak_report.csv
```

- Uses Shopify Admin GraphQL **`2026-10`** (`deliveryProfiles(merchantOwnedOnly: true)` and `inventoryItem.measurement.weight`, since `ProductVariant.weight` is removed in `2026-10`).
- Automatically paginates `deliveryProfiles` and `profileItems`. Warns to `stderr` if any product exceeds 100 variants.
- If your store uses Shopify's **market-driven shipping** (rolling out Oct 2026 – Jul 2027), checkout ignores zones/rates on merchant-managed profiles, so verify Market delivery configurations alongside these findings.
- Revoke/uninstall the custom app token once your audit is complete.

---

## 3. Running Track A/B CSV Reconciliation (`carrier_ddp_reconcile.py`)

This script is 100% offline. Strip all customer names, emails, phones, and street addresses before running.

**Expected columns (case-insensitive, flexible aliases):**

- **Orders CSV** (`--orders`): `order_id` (or `name`), `checkout_shipping_collected` (or `shipping`), `label_quoted_cost`, `origin_country`, `destination_country`, `order_value`, `checkout_duties_collected`
- **Carrier DIM CSV** (`--carrier --mode dim`): `order_id`, `carrier`, `tracking_number`, `actual_weight_lb`, `length_in`, `width_in`, `height_in`, `carrier_billed_lb`, `label_quoted_cost`, `carrier_total_billed`
- **Carrier DDP CSV** (`--carrier --mode ddp`): `order_id`, `parcel_id`, `origin_country`, `destination_country`, `coo_country`, `hs6_code`, `parcel_value_eur` (optional), `carrier_ddp_duty_billed`, `carrier_brokerage_billed`, `billed_duty_basis` (`MFN` / `PREFERENTIAL`)

```bash
# DIM-weight & post-label adjustment audit
python3 tools/carrier_ddp_reconcile.py \
  --mode dim \
  --orders orders_anon.csv \
  --carrier carrier_invoice.csv \
  --dim-divisor 139 \
  --threshold 10 \
  --out-dir ./dim_audit_out

# DDP treaty-rate (CETA / CUSMA / UK-TCA) & EU EUR 3 line audit
python3 tools/carrier_ddp_reconcile.py \
  --mode ddp \
  --orders orders_anon.csv \
  --carrier ddp_invoice.csv \
  --threshold 10 \
  --out-dir ./ddp_audit_out
```

Outputs written to `--out-dir`:
- `dim_audit_findings.csv` + `dispute_evidence_checklist.md`
- `ddp_reconciliation_findings.csv` + `ddp_evidence_checklist.md`

---

## 4. Importing the Spreadsheet Templates into Google Sheets / Excel

1. Open Google Sheets → **File → Import → Upload** and select:
   - `templates/dim_weight_adjustment_audit_template.csv`
   - `templates/ddp_treaty_eu_reconciliation_template.csv`
2. Choose **Replace spreadsheet** and ensure **Convert text to numbers, dates, and formulas** is **checked**.
3. Insert new rows **above** the `TOTAL` row and drag/copy the formula columns down so `SUM(...)` and `COUNTIF(...)` auto-expand.
4. Notes on `ddp_treaty_eu_reconciliation_template.csv`:
   - `treaty_candidate` (`N`) flags corridor pairs (`CUSMA`, `CETA`, `UK-TCA`, all 27 EU ISO-2 codes). **Legal caveat**: preferential treaty eligibility depends on **`coo_country` (column `E`)** and product-specific Rules of Origin / Statement of Origin — **not** merely the ship-from `origin_country` (column `C`). Confirm qualification with a licensed customs broker before claiming preferential rates.
   - `is_distinct_eu_line` (`R`) counts unique `parcel_id|hs6_code|coo_country` combinations per EU parcel using Excel & Google Sheets compatible `COUNTIF`. `eu_3eur_exposure_eur` (`S`) applies `=IF(AND(R2=1,G2<=175),3,0)`, using `175` USD as an **editable FX approximation** for the `EUR 150` small-parcel cap (update `175` to the current FX equivalent or compare against EUR parcel value directly). Row 2 (`#32040`, `$420`) therefore evaluates to `EUR 0`, matching `carrier_ddp_reconcile.py`.
