#!/usr/bin/env python3
"""Read-only Carrier DIM-Weight Adjustment & Cross-Border DDP Reconciliation CLI.

Modes:
  - dim: Compares Shopify checkout shipping collected & quoted label cost against
         actual carrier billed weight/charges, computing exact ceil(L*W*H/divisor)
         DIM weight and generating a per-order Markdown Dispute Evidence Checklist.
  - ddp: Reconciles checkout duties collected vs carrier DDP duty/brokerage billed,
         flags CETA (CA<->EU27), CUSMA (US<->CA/MX), and UK-TCA (GB<->EU27/CA)
         corridors billed at MFN instead of preferential basis, and counts distinct
         (HS6, COO) tariff lines per EU parcel for indicative EUR 3 levy exposure.
  - all: Runs both dim and ddp reconciliations.

Disclaimer:
  Diagnostic & dispute evidence preparation ONLY. Does NOT submit carrier claims,
  guarantee refunds, or constitute customs/tax advice.
  Python 3 stdlib only. Zero network calls. Zero PII required.
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional, Set, Tuple

EU27_COUNTRIES: Set[str] = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR",
    "DE", "GR", "HU", "IE", "IT", "LV", "LT", "LU", "MT", "NL",
    "PL", "PT", "RO", "SK", "SI", "ES", "SE",
}

HS_RE = re.compile(r"(\d{6,13})")


def to_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    text = re.sub(r"[^0-9.\-]", "", text)
    if not text or text in ("-", "."):
        return default
    try:
        return float(text)
    except ValueError:
        return default


def normalize_country(value: Any) -> str:
    return str(value or "").strip().upper()[:2]


def normalize_hs6(value: Any) -> str:
    digits = re.sub(r"[^0-9]", "", str(value or ""))
    if len(digits) < 6:
        return ""
    return digits[:6]


def calc_dim_weight(length_in: float, width_in: float, height_in: float, dim_divisor: float = 139.0) -> int:
    """Compute rounded-up dimensional weight: ceil(L * W * H / divisor)."""
    if dim_divisor <= 0:
        raise ValueError("dim_divisor must be positive")
    if length_in <= 0 or width_in <= 0 or height_in <= 0:
        return 0
    return int(math.ceil((length_in * width_in * height_in) / dim_divisor))


def detect_treaty_candidate(origin: str, destination: str, coo: str = "") -> str:
    """Return preferential trade treaty candidate label for origin->destination pair."""
    o = normalize_country(origin)
    d = normalize_country(destination)
    c = normalize_country(coo) or o

    cusma_set = {"US", "CA", "MX"}
    if o in cusma_set and d in cusma_set and o != d:
        return "CUSMA" if c in cusma_set else "CUSMA_CHECK_COO"
    if (o == "CA" and d in EU27_COUNTRIES) or (o in EU27_COUNTRIES and d == "CA"):
        return "CETA" if (c == "CA" or c in EU27_COUNTRIES) else "CETA_CHECK_COO"
    if (o == "GB" and d in EU27_COUNTRIES) or (o in EU27_COUNTRIES and d == "GB"):
        return "UK-TCA" if (c == "GB" or c in EU27_COUNTRIES) else "UK-TCA_CHECK_COO"
    if (o == "GB" and d == "CA") or (o == "CA" and d == "GB"):
        return "UK-TCA" if c in ("GB", "CA") else "UK-TCA_CHECK_COO"
    return "NONE"


def pick_col(row: Dict[str, str], candidates: List[str], default: str = "") -> str:
    lower_map = {k.strip().lower(): v for k, v in row.items() if k is not None}
    for cand in candidates:
        if cand.lower() in lower_map and str(lower_map[cand.lower()]).strip() != "":
            return str(lower_map[cand.lower()]).strip()
    return default


def load_csv_rows(path: str) -> List[Dict[str, str]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def index_orders(orders_rows: List[Dict[str, str]]) -> Dict[str, Dict[str, str]]:
    indexed: Dict[str, Dict[str, str]] = {}
    for row in orders_rows:
        oid = pick_col(row, ["order_id", "name", "order_number", "order"]).lstrip("#")
        if oid:
            indexed[oid] = row
    return indexed


@dataclass
class DimFinding:
    order_id: str
    carrier: str
    tracking_number: str
    actual_weight_lb: float
    length_in: float
    width_in: float
    height_in: float
    expected_dim_weight_lb: int
    expected_billable_lb: float
    carrier_billed_lb: float
    weight_variance_lb: float
    checkout_shipping_collected: float
    label_quoted_cost: float
    carrier_total_billed: float
    carrier_adj_variance: float
    checkout_shipping_gap: float
    loss_pct_of_label: float
    flagged: bool
    flags: str


@dataclass
class DdpFinding:
    order_id: str
    parcel_id: str
    origin_country: str
    destination_country: str
    distinct_hs_coo_lines: int
    hs_coo_pairs: str
    order_value: float
    checkout_duties_collected: float
    carrier_ddp_duty_billed: float
    carrier_brokerage_billed: float
    carrier_total_ddp_billed: float
    ddp_shortfall: float
    loss_pct_of_order: float
    billed_duty_basis: str
    treaty_candidate: str
    eu_3eur_levy_eur: int
    flagged: bool
    flags: str


def reconcile_dim(
    orders_rows: List[Dict[str, str]],
    carrier_rows: List[Dict[str, str]],
    dim_divisor: float = 139.0,
    threshold: float = 10.0,
) -> Tuple[List[DimFinding], Dict[str, Any]]:
    orders_map = index_orders(orders_rows)
    findings: List[DimFinding] = []
    total_adj = 0.0
    total_gap = 0.0
    flagged_count = 0

    for row in carrier_rows:
        oid = pick_col(row, ["order_id", "name", "order_number", "order"]).lstrip("#")
        order = orders_map.get(oid, {})
        carrier = pick_col(row, ["carrier", "shipping_carrier"], "UNKNOWN")
        tracking = pick_col(row, ["tracking_number", "tracking", "awb"])

        actual_lb = to_float(pick_col(row, ["actual_weight_lb", "measured_weight_lb", "weight_lb"]) or pick_col(order, ["actual_weight_lb", "weight_lb"]))
        length_in = to_float(pick_col(row, ["length_in", "length", "l_in"]) or pick_col(order, ["length_in", "length"]))
        width_in = to_float(pick_col(row, ["width_in", "width", "w_in"]) or pick_col(order, ["width_in", "width"]))
        height_in = to_float(pick_col(row, ["height_in", "height", "h_in"]) or pick_col(order, ["height_in", "height"]))

        exp_dim_lb = calc_dim_weight(length_in, width_in, height_in, dim_divisor)
        exp_billable_lb = round(max(actual_lb, float(exp_dim_lb)), 2)
        billed_lb = to_float(pick_col(row, ["carrier_billed_lb", "billed_weight_lb", "billed_lb"]))
        wt_var = round(billed_lb - exp_billable_lb, 2)

        checkout_ship = to_float(pick_col(order, ["checkout_shipping_collected", "shipping", "shipping_collected"]) or pick_col(row, ["checkout_shipping_collected"]))
        label_quoted = to_float(pick_col(row, ["label_quoted_cost", "quoted_cost", "label_cost"]) or pick_col(order, ["label_quoted_cost"]))
        carrier_billed = to_float(pick_col(row, ["carrier_total_billed", "carrier_billed", "billed_amount", "actual_charge"]))

        adj_var = round(carrier_billed - label_quoted, 2)
        gap = round(carrier_billed - checkout_ship, 2)
        loss_pct = round((adj_var / label_quoted) * 100.0, 1) if label_quoted > 0 else 0.0

        flags: List[str] = []
        if adj_var >= threshold:
            flags.append("POST_LABEL_ADJ")
        if gap >= threshold:
            flags.append("CHECKOUT_UNDERCHARGE")
        if wt_var >= 1.0:
            flags.append("DIM_WEIGHT_OVERBILL")
        if exp_dim_lb > actual_lb and billed_lb >= exp_dim_lb and actual_lb > 0:
            flags.append("DIM_FACTOR_APPLIED")

        is_flagged = any(f in ("POST_LABEL_ADJ", "CHECKOUT_UNDERCHARGE", "DIM_WEIGHT_OVERBILL") for f in flags)
        if is_flagged:
            flagged_count += 1
        if adj_var > 0:
            total_adj += adj_var
        if gap > 0:
            total_gap += gap

        findings.append(
            DimFinding(
                order_id=oid,
                carrier=carrier,
                tracking_number=tracking,
                actual_weight_lb=actual_lb,
                length_in=length_in,
                width_in=width_in,
                height_in=height_in,
                expected_dim_weight_lb=exp_dim_lb,
                expected_billable_lb=exp_billable_lb,
                carrier_billed_lb=billed_lb,
                weight_variance_lb=wt_var,
                checkout_shipping_collected=checkout_ship,
                label_quoted_cost=label_quoted,
                carrier_total_billed=carrier_billed,
                carrier_adj_variance=adj_var,
                checkout_shipping_gap=gap,
                loss_pct_of_label=loss_pct,
                flagged=is_flagged,
                flags="|".join(flags) if flags else "OK",
            )
        )

    summary = {
        "rows_checked": len(findings),
        "flagged_orders": flagged_count,
        "total_positive_adj_usd": round(total_adj, 2),
        "total_positive_checkout_gap_usd": round(total_gap, 2),
        "dim_divisor": dim_divisor,
        "threshold_usd": threshold,
    }
    return findings, summary


def reconcile_ddp(
    orders_rows: List[Dict[str, str]],
    carrier_rows: List[Dict[str, str]],
    threshold: float = 10.0,
) -> Tuple[List[DdpFinding], Dict[str, Any]]:
    orders_map = index_orders(orders_rows)
    grouped: Dict[Tuple[str, str], List[Dict[str, str]]] = defaultdict(list)
    for row in carrier_rows:
        oid = pick_col(row, ["order_id", "name", "order_number", "order"]).lstrip("#")
        pid = pick_col(row, ["parcel_id", "tracking_number", "awb"], oid)
        grouped[(oid, pid)].append(row)

    findings: List[DdpFinding] = []
    total_shortfall = 0.0
    total_eu_levy_eur = 0
    flagged_count = 0

    for (oid, pid), rows in grouped.items():
        order = orders_map.get(oid, {})
        first = rows[0]
        origin = normalize_country(pick_col(first, ["origin_country", "origin"]) or pick_col(order, ["origin_country", "origin"]))
        dest = normalize_country(pick_col(first, ["destination_country", "dest_country", "shipping_country"]) or pick_col(order, ["destination_country", "shipping_country"]))
        order_val = to_float(pick_col(order, ["order_value", "subtotal", "total"]) or pick_col(first, ["order_value", "parcel_value_usd"]))
        duties_collected = to_float(pick_col(order, ["checkout_duties_collected", "duties_collected", "duties"]) or pick_col(first, ["checkout_duties_collected"]))

        ddp_duty = sum(to_float(pick_col(r, ["carrier_ddp_duty_billed", "ddp_duty_billed", "duty_billed"])) for r in rows)
        brokerage = sum(to_float(pick_col(r, ["carrier_brokerage_billed", "brokerage_fee", "clearance_fee"])) for r in rows)
        total_billed = round(ddp_duty + brokerage, 2)
        shortfall = round(total_billed - duties_collected, 2)
        loss_pct = round((shortfall / order_val) * 100.0, 1) if order_val > 0 else 0.0

        bases = sorted({pick_col(r, ["billed_duty_basis", "duty_basis"], "UNKNOWN").upper() for r in rows})
        basis_str = "/".join(bases)

        hs_coo_set: Set[Tuple[str, str]] = set()
        missing_hs_coo = False
        treaty_labels: Set[str] = set()
        for r in rows:
            hs6 = normalize_hs6(pick_col(r, ["hs6_code", "hs_code", "harmonized_code"]))
            coo = normalize_country(pick_col(r, ["coo_country", "coo", "country_of_origin"]) or pick_col(order, ["coo_country"]))
            if not hs6 or not coo:
                missing_hs_coo = True
            else:
                hs_coo_set.add((hs6, coo))
            t = detect_treaty_candidate(origin, dest, coo)
            if t != "NONE":
                treaty_labels.add(t)

        treaty_str = ",".join(sorted(treaty_labels)) if treaty_labels else "NONE"
        distinct_lines = len(hs_coo_set)
        is_eu = dest in EU27_COUNTRIES
        parcel_val_eur = to_float(pick_col(first, ["parcel_value_eur"]), order_val)
        eu_levy = distinct_lines * 3 if (is_eu and distinct_lines > 0 and parcel_val_eur <= 150.0) else 0

        flags: List[str] = []
        if shortfall >= threshold:
            flags.append("DDP_SHORTFALL")
        if treaty_labels and any(b in ("MFN", "STANDARD", "NON_PREFERENTIAL") for b in bases):
            flags.append("TREATY_MFN_MISMATCH")
        elif treaty_labels and shortfall >= threshold:
            flags.append("TREATY_CORRIDOR_SHORTFALL")
        if eu_levy > 0:
            flags.append("EU_3EUR_LINE_EXPOSURE")
        if missing_hs_coo:
            flags.append("MISSING_HS_OR_COO")

        is_flagged = any(
            f in ("DDP_SHORTFALL", "TREATY_MFN_MISMATCH", "MISSING_HS_OR_COO")
            for f in flags
        )
        if is_flagged:
            flagged_count += 1
        if shortfall > 0:
            total_shortfall += shortfall
        total_eu_levy_eur += eu_levy

        findings.append(
            DdpFinding(
                order_id=oid,
                parcel_id=pid,
                origin_country=origin,
                destination_country=dest,
                distinct_hs_coo_lines=distinct_lines,
                hs_coo_pairs=";".join(f"{h}_{c}" for h, c in sorted(hs_coo_set)),
                order_value=order_val,
                checkout_duties_collected=duties_collected,
                carrier_ddp_duty_billed=round(ddp_duty, 2),
                carrier_brokerage_billed=round(brokerage, 2),
                carrier_total_ddp_billed=total_billed,
                ddp_shortfall=shortfall,
                loss_pct_of_order=loss_pct,
                billed_duty_basis=basis_str,
                treaty_candidate=treaty_str,
                eu_3eur_levy_eur=eu_levy,
                flagged=is_flagged,
                flags="|".join(flags) if flags else "OK",
            )
        )

    summary = {
        "parcels_checked": len(findings),
        "flagged_parcels": flagged_count,
        "total_positive_shortfall_usd": round(total_shortfall, 2),
        "indicative_eu_3eur_levy_eur": total_eu_levy_eur,
        "threshold_usd": threshold,
    }
    return findings, summary


def write_dataclasses_csv(rows: List[Any], path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if not rows:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("")
        return
    fieldnames = list(rows[0].__dataclass_fields__.keys())
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow(asdict(r))


def render_dim_checklist(findings: List[DimFinding], summary: Dict[str, Any]) -> str:
    lines = [
        "# Carrier DIM-Weight & Rate Variance — Dispute Evidence Packet Checklist",
        "",
        "> **Scope notice**: Evidence preparation checklist only. Carrier billing adjustments depend on each carrier's contract, tariff, and dispute deadline; this tool does **not** guarantee refunds or submit claims automatically.",
        "",
        f"- Orders/shipments checked: **{summary['rows_checked']}**",
        f"- Flagged orders: **{summary['flagged_orders']}** (threshold >= `${summary['threshold_usd']:.2f}` or weight variance >= `1 lb`)",
        f"- Total positive post-label adjustments: **`${summary['total_positive_adj_usd']:,.2f}`**",
        f"- Total positive checkout-vs-carrier gaps: **`${summary['total_positive_checkout_gap_usd']:,.2f}`**",
        f"- DIM divisor applied: **`{summary['dim_divisor']:g}`** (`ceil(L * W * H / divisor)`)",
        "",
    ]
    flagged = [f for f in findings if f.flagged]
    if not flagged:
        lines.append("No flagged DIM-weight or rate-variance orders found.")
        return "\n".join(lines) + "\n"

    for f in flagged:
        lines.extend([
            f"## Order `#{f.order_id}` — {f.carrier} (`{f.tracking_number or 'N/A'}`)",
            f"- **Flags**: `{f.flags}`",
            f"- **Weight check**: Actual `{f.actual_weight_lb:g} lb` | Box `{f.length_in:g} x {f.width_in:g} x {f.height_in:g} in` → Expected DIM `{f.expected_dim_weight_lb} lb` | Expected billable `{f.expected_billable_lb:g} lb` vs Carrier billed **`{f.carrier_billed_lb:g} lb`** (variance `{f.weight_variance_lb:+g} lb`)",
            f"- **Cost check**: Checkout collected `${f.checkout_shipping_collected:,.2f}` | Label quote `${f.label_quoted_cost:,.2f}` | Carrier billed **`${f.carrier_total_billed:,.2f}`** (post-label adj **`${f.carrier_adj_variance:+,.2f}`** / `{f.loss_pct_of_label:+.1f}%` of label; checkout gap **`${f.checkout_shipping_gap:+,.2f}`**)",
            "- **Evidence checklist**:",
            "  - [ ] Original carrier invoice PDF / adjustment line item screenshot (capture adjustment reason code & scan timestamp)",
            "  - [ ] Original purchased label PDF showing declared dimensions & weight",
            "  - [ ] Packed carton photo with visible tape measure on all 3 sides (L, W, H) + shipping label visible",
            "  - [ ] Certified/calibrated scale photo showing packed weight",
            "  - [ ] Shopify order shipping charge & packaging profile snapshot (confirm whether item was in General Profile)",
            "  - [ ] Carrier dispute window check (submit within carrier's contractual adjustment deadline)",
            "",
        ])
    return "\n".join(lines)


def render_ddp_checklist(findings: List[DdpFinding], summary: Dict[str, Any]) -> str:
    lines = [
        "# Cross-Border DDP Treaty-Rate & EU EUR 3 — Reconciliation Evidence Checklist",
        "",
        "> **Scope notice**: Reconciliation & documentation checklist only. Does **not** constitute legal, customs, or tax advice, and does **not** guarantee preferential tariff qualification. Confirm product-specific Rules of Origin with a licensed customs broker.",
        "",
        f"- Parcels checked: **{summary['parcels_checked']}**",
        f"- Flagged parcels: **{summary['flagged_parcels']}** (threshold >= `${summary['threshold_usd']:.2f}` or MFN mismatch / missing HS or COO)",
        f"- Total positive DDP shortfall: **`${summary['total_positive_shortfall_usd']:,.2f}`**",
        f"- Indicative EU `EUR 3` small-parcel levy exposure (<= EUR 150 parcels): **`EUR {summary['indicative_eu_3eur_levy_eur']}`**",
        "",
    ]
    flagged = [f for f in findings if f.flagged]
    if not flagged:
        lines.append("No flagged DDP or treaty-rate anomalies found.")
        return "\n".join(lines) + "\n"

    for f in flagged:
        lines.extend([
            f"## Order `#{f.order_id}` / Parcel `{f.parcel_id}` ({f.origin_country} -> {f.destination_country})",
            f"- **Flags**: `{f.flags}` | **Treaty candidate**: `{f.treaty_candidate}` | **Billed basis**: `{f.billed_duty_basis}`",
            f"- **Amounts**: Order value `${f.order_value:,.2f}` | Checkout duties collected `${f.checkout_duties_collected:,.2f}` | Carrier DDP duty `${f.carrier_ddp_duty_billed:,.2f}` + brokerage `${f.carrier_brokerage_billed:,.2f}` = **`${f.carrier_total_ddp_billed:,.2f}`** (shortfall **`${f.ddp_shortfall:+,.2f}`** / `{f.loss_pct_of_order:+.1f}%` of order)",
            f"- **EU EUR 3 tariff lines**: `{f.distinct_hs_coo_lines}` distinct `(HS6, COO)` pairs (`{f.hs_coo_pairs or 'MISSING'}`) → indicative **`EUR {f.eu_3eur_levy_eur}`**",
            "- **Evidence checklist**:",
            "  - [ ] Export commercial invoice PDF — check whether mandatory Statement of Origin text (CETA/CUSMA/UK-TCA) was printed & transmitted electronically",
            "  - [ ] Carrier customs entry summary (verify declared HS6, COO, tariff treatment code, and duty basis)",
            "  - [ ] Verify whether product qualifies under treaty Rules of Origin (non-qualifying goods must stay MFN)",
            "  - [ ] Confirm checkout duty estimate vs paperless trade/DDP label handoff (brokerage + disbursement fees separated)",
            "  - [ ] For EU destinations <= EUR 150, verify distinct `(HS6, COO)` count matches customs declaration",
            "",
        ])
    return "\n".join(lines)


def write_demo_fixtures(target_dir: str) -> Tuple[str, str, str, str]:
    os.makedirs(target_dir, exist_ok=True)
    dim_orders = os.path.join(target_dir, "demo_dim_orders.csv")
    dim_carrier = os.path.join(target_dir, "demo_dim_carrier.csv")
    ddp_orders = os.path.join(target_dir, "demo_ddp_orders.csv")
    ddp_carrier = os.path.join(target_dir, "demo_ddp_carrier.csv")

    with open(dim_orders, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["order_id", "checkout_shipping_collected", "label_quoted_cost"])
        w.writerow(["10042", "88.84", "88.84"])
        w.writerow(["10043", "13.43", "13.43"])
        w.writerow(["10044", "18.50", "17.20"])

    with open(dim_carrier, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow([
            "order_id", "carrier", "tracking_number", "actual_weight_lb",
            "length_in", "width_in", "height_in", "carrier_billed_lb",
            "label_quoted_cost", "carrier_total_billed",
        ])
        # Realistic FedEx oversized dim-weight adjustment (ceil(35*32*20.5/139) = 166 lb vs 25 lb actual)
        w.writerow(["10042", "FedEx", "774901234567", "25", "35", "32", "20.5", "166", "88.84", "540.98"])
        # Realistic UPS checkout undercharge ($13.43 collected vs $33.96 billed)
        w.writerow(["10043", "UPS", "1Z999AA10123456784", "8", "18", "14", "10", "19", "13.43", "33.96"])
        # Clean control order
        w.writerow(["10044", "UPS", "1Z999AA10123456799", "4", "10", "8", "6", "4", "17.20", "17.20"])

    with open(ddp_orders, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["order_id", "origin_country", "destination_country", "order_value", "checkout_duties_collected"])
        w.writerow(["32040", "CA", "DE", "420.00", "18.00"])
        w.writerow(["32041", "US", "CA", "240.00", "0.00"])
        w.writerow(["32042", "GB", "FR", "120.00", "6.00"])
        w.writerow(["32043", "US", "CA", "150.00", "12.00"])

    with open(ddp_carrier, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow([
            "order_id", "parcel_id", "origin_country", "destination_country",
            "coo_country", "hs6_code", "parcel_value_eur",
            "carrier_ddp_duty_billed", "carrier_brokerage_billed", "billed_duty_basis",
        ])
        # CA -> DE (CETA candidate) billed MFN across 2 distinct HS+COO lines
        w.writerow(["32040", "P-DE-1", "CA", "DE", "CA", "630492", "380", "46.20", "18.50", "MFN"])
        w.writerow(["32040", "P-DE-1", "CA", "DE", "CA", "940529", "380", "12.40", "0.00", "MFN"])
        # US -> CA (CUSMA candidate) billed MFN duty + brokerage
        w.writerow(["32041", "P-CA-1", "US", "CA", "US", "610910", "210", "24.52", "10.50", "MFN"])
        # GB -> FR small parcel <= EUR 150 with 3 line rows -> 2 distinct (HS6, COO) pairs = EUR 6 indicative
        w.writerow(["32042", "P-FR-1", "GB", "FR", "GB", "611020", "110", "0.00", "4.00", "PREFERENTIAL"])
        w.writerow(["32042", "P-FR-1", "GB", "FR", "GB", "611020", "110", "0.00", "0.00", "PREFERENTIAL"])
        w.writerow(["32042", "P-FR-1", "GB", "FR", "PT", "640399", "110", "0.00", "0.00", "PREFERENTIAL"])
        # Clean preferential US -> CA control
        w.writerow(["32043", "P-CA-2", "US", "CA", "US", "420292", "130", "10.00", "2.00", "PREFERENTIAL"])

    return dim_orders, dim_carrier, ddp_orders, ddp_carrier


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Carrier DIM-weight & Cross-Border DDP reconciliation tool.")
    parser.add_argument("--mode", choices=["dim", "ddp", "all"], default="all", help="Audit mode (default: all).")
    parser.add_argument("--orders", help="Path to Shopify Orders CSV (required unless --demo).")
    parser.add_argument("--carrier", help="Path to Carrier Invoice/Adjustment CSV (required unless --demo).")
    parser.add_argument("--dim-divisor", type=float, default=139.0, help="DIM divisor in in^3/lb (default: 139).")
    parser.add_argument("--threshold", type=float, default=10.0, help="Dollar variance threshold to flag (default: 10).")
    parser.add_argument("--out-dir", help="Optional directory to write CSV reports and Markdown checklists.")
    parser.add_argument("--demo", action="store_true", help="Run offline with realistic synthetic CSV fixtures.")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    if args.demo:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="shopify_reconcile_demo_")
        fixture_dir = tmp_ctx.name
        dim_orders_p, dim_carrier_p, ddp_orders_p, ddp_carrier_p = write_demo_fixtures(fixture_dir)
    else:
        if not args.orders or not args.carrier:
            print("Error: Provide --orders and --carrier CSV paths, or use --demo.", file=sys.stderr)
            return 2
        if args.mode == "all":
            dim_orders_p = ddp_orders_p = args.orders
            dim_carrier_p = ddp_carrier_p = args.carrier
        else:
            dim_orders_p = ddp_orders_p = args.orders
            dim_carrier_p = ddp_carrier_p = args.carrier
        tmp_ctx = None

    try:
        out_dir = args.out_dir
        if args.mode in ("dim", "all"):
            dim_findings, dim_summary = reconcile_dim(
                load_csv_rows(dim_orders_p),
                load_csv_rows(dim_carrier_p),
                dim_divisor=args.dim_divisor,
                threshold=args.threshold,
            )
            print("=== DIM-Weight & Carrier Adjustment Reconciliation ===")
            print(
                f"Rows: {dim_summary['rows_checked']} | Flagged: {dim_summary['flagged_orders']} | "
                f"Post-label adj: ${dim_summary['total_positive_adj_usd']:,.2f} | "
                f"Checkout gap: ${dim_summary['total_positive_checkout_gap_usd']:,.2f}"
            )
            for f in dim_findings:
                print(
                    f"  #{f.order_id:<6} {f.carrier:<6} exp={f.expected_dim_weight_lb:>3}lb "
                    f"billed={f.carrier_billed_lb:>5g}lb adj=${f.carrier_adj_variance:>+7.2f} "
                    f"gap=${f.checkout_shipping_gap:>+7.2f} [{f.flags}]"
                )
            if out_dir:
                write_dataclasses_csv(dim_findings, os.path.join(out_dir, "dim_audit_findings.csv"))
                with open(os.path.join(out_dir, "dispute_evidence_checklist.md"), "w", encoding="utf-8") as fh:
                    fh.write(render_dim_checklist(dim_findings, dim_summary))

        if args.mode in ("ddp", "all"):
            if args.mode == "all":
                print()
            ddp_findings, ddp_summary = reconcile_ddp(
                load_csv_rows(ddp_orders_p),
                load_csv_rows(ddp_carrier_p),
                threshold=args.threshold,
            )
            print("=== Cross-Border DDP Treaty-Rate & EU EUR 3 Reconciliation ===")
            print(
                f"Parcels: {ddp_summary['parcels_checked']} | Flagged: {ddp_summary['flagged_parcels']} | "
                f"Shortfall: ${ddp_summary['total_positive_shortfall_usd']:,.2f} | "
                f"Indicative EU EUR 3: EUR {ddp_summary['indicative_eu_3eur_levy_eur']}"
            )
            for f in ddp_findings:
                print(
                    f"  #{f.order_id:<6} {f.origin_country}->{f.destination_country:<2} "
                    f"treaty={f.treaty_candidate:<12} basis={f.billed_duty_basis:<12} "
                    f"short=${f.ddp_shortfall:>+6.2f} euLines={f.distinct_hs_coo_lines} (EUR {f.eu_3eur_levy_eur}) [{f.flags}]"
                )
            if out_dir:
                write_dataclasses_csv(ddp_findings, os.path.join(out_dir, "ddp_reconciliation_findings.csv"))
                with open(os.path.join(out_dir, "ddp_evidence_checklist.md"), "w", encoding="utf-8") as fh:
                    fh.write(render_ddp_checklist(ddp_findings, ddp_summary))

        if out_dir:
            print(f"\nOutputs written to: {out_dir}")
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
