#!/usr/bin/env python3
"""Read-only Shopify Shipping Profile Leak & Customs Readiness Auditor (Admin GraphQL 2026-10).

Flags:
  1. Heavy, high-price, or oversized-tagged ACTIVE shippable variants sitting silently
     in the default (General) shipping profile (default: true / coversAllItems: true).
  2. ACTIVE shippable variants missing weight, HS code (6-13 digits), or country of
     origin (COO) — EU EUR 3 small-parcel & DDP readiness blind spots.

Security:
  - Strictly READ-ONLY. Required scopes: read_shipping, read_products.
  - Zero GraphQL mutations. Never logs or prints SHOPIFY_ADMIN_TOKEN.
  - Python 3 stdlib only.

Usage:
  python3 shopify_profile_leak_audit.py --demo
  python3 shopify_profile_leak_audit.py --demo --out /tmp/profile_audit.csv
  SHOPIFY_SHOP=mystore.myshopify.com SHOPIFY_ADMIN_TOKEN=shpat_xxx \
      python3 shopify_profile_leak_audit.py --weight-lb 15 --price 200 --out leaks.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_API_VERSION = "2026-10"
DEFAULT_OVERSIZED_TAGS = "oversized,freight,ltl,heavy,bulky,pallet,white-glove"

# Verified against Shopify Admin GraphQL 2026-10:
# ProductVariant no longer exposes weight/weightUnit; use inventoryItem.measurement.weight.
DELIVERY_PROFILES_QUERY = """
query DeliveryProfilesAudit($first: Int!, $after: String) {
  deliveryProfiles(first: $first, after: $after, merchantOwnedOnly: true) {
    pageInfo {
      hasNextPage
      endCursor
    }
    nodes {
      id
      name
      default
      coversAllItems
      activeMethodDefinitionsCount
      profileItems(first: 50) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          product {
            id
            title
            status
            productType
            tags
          }
          variants(first: 100) {
            pageInfo {
              hasNextPage
              endCursor
            }
            nodes {
              id
              title
              sku
              price
              inventoryItem {
                id
                requiresShipping
                countryCodeOfOrigin
                harmonizedSystemCode
                measurement {
                  weight {
                    value
                    unit
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""

DELIVERY_PROFILE_ITEMS_QUERY = """
query DeliveryProfileItemsPage($id: ID!, $after: String!) {
  deliveryProfile(id: $id) {
    id
    profileItems(first: 50, after: $after) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        id
        product {
          id
          title
          status
          productType
          tags
        }
        variants(first: 100) {
          pageInfo {
            hasNextPage
            endCursor
          }
          nodes {
            id
            title
            sku
            price
            inventoryItem {
              id
              requiresShipping
              countryCodeOfOrigin
              harmonizedSystemCode
              measurement {
                weight {
                  value
                  unit
                }
              }
            }
          }
        }
      }
    }
  }
}
"""

WEIGHT_TO_LB = {
    "POUNDS": 1.0,
    "OUNCES": 1.0 / 16.0,
    "KILOGRAMS": 2.20462262185,
    "GRAMS": 1.0 / 453.59237,
}

HS_DIGITS_RE = re.compile(r"^\d{6,13}$")
MUTATION_RE = re.compile(r"(?i)\bmutation\b")


@dataclass
class AuditFinding:
    profile_name: str
    is_default_profile: bool
    covers_all_items: bool
    product_id: str
    product_title: str
    product_status: str
    product_type: str
    tags: str
    variant_id: str
    variant_title: str
    sku: str
    price: float
    weight_lb: Optional[float]
    raw_weight: str
    hs_code: str
    coo: str
    flags: str
    severity: str
    reasons: str


def normalize_shop_domain(raw: str) -> str:
    shop = raw.strip().lower()
    shop = re.sub(r"^https?://", "", shop)
    shop = shop.split("/", 1)[0]
    if not shop or "." not in shop or any(ch.isspace() for ch in shop):
        raise ValueError(f"Invalid SHOPIFY_SHOP domain: {raw!r} (expected e.g. mystore.myshopify.com)")
    return shop


def convert_weight_to_lb(weight_obj: Optional[Dict[str, Any]]) -> Tuple[Optional[float], str]:
    if not weight_obj:
        return None, ""
    value = weight_obj.get("value")
    unit = str(weight_obj.get("unit") or "").upper()
    if value is None or unit not in WEIGHT_TO_LB:
        return None, f"{value} {unit}".strip()
    try:
        val_f = float(value)
    except (TypeError, ValueError):
        return None, f"{value} {unit}".strip()
    return round(val_f * WEIGHT_TO_LB[unit], 3), f"{val_f:g} {unit}"


def is_valid_hs_code(raw: Optional[str]) -> bool:
    if not raw:
        return False
    digits = re.sub(r"[\s.\-]", "", str(raw).strip())
    return bool(HS_DIGITS_RE.match(digits))


def graphql_query(
    shop: str,
    token: str,
    api_version: str,
    query: str,
    variables: Dict[str, Any],
    max_retries: int = 3,
) -> Dict[str, Any]:
    """Execute a strictly read-only Shopify Admin GraphQL query."""
    if MUTATION_RE.search(query):
        raise RuntimeError("Refusing to execute non-read-only GraphQL operation (mutation detected).")

    endpoint = f"https://{shop}/admin/api/{api_version}/graphql.json"
    body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": token,
        "User-Agent": "shopify-profile-leak-audit/1.0 (read-only)",
    }

    last_err: Optional[Exception] = None
    for attempt in range(max_retries):
        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 502, 503, 504) and attempt < max_retries - 1:
                retry_after = float(exc.headers.get("Retry-After") or (2 ** attempt))
                time.sleep(min(retry_after, 10.0))
                last_err = exc
                continue
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            # Never echo the admin token back in error messages.
            if token:
                detail = detail.replace(token, "[REDACTED]")
            raise RuntimeError(f"Shopify API HTTP {exc.code} on {shop}: {detail}") from None
        except urllib.error.URLError as exc:
            if attempt < max_retries - 1:
                time.sleep(2 ** attempt)
                last_err = exc
                continue
            raise RuntimeError(f"Network error contacting {shop}: {exc.reason}") from None

        errors = payload.get("errors")
        if errors:
            codes = [str((e.get("extensions") or {}).get("code") or "") for e in errors]
            if "THROTTLED" in codes and attempt < max_retries - 1:
                time.sleep(2 ** attempt)
                last_err = RuntimeError("THROTTLED")
                continue
            msgs = "; ".join(str(e.get("message") or e) for e in errors)
            if token:
                msgs = msgs.replace(token, "[REDACTED]")
            raise RuntimeError(f"Shopify GraphQL error: {msgs}")

        return payload.get("data") or {}

    raise RuntimeError(f"Shopify API request failed after {max_retries} attempts: {last_err}")


def fetch_delivery_profiles_live(shop: str, token: str, api_version: str) -> List[Dict[str, Any]]:
    profiles: List[Dict[str, Any]] = []
    after: Optional[str] = None
    while True:
        data = graphql_query(
            shop,
            token,
            api_version,
            DELIVERY_PROFILES_QUERY,
            {"first": 25, "after": after},
        )
        conn = data.get("deliveryProfiles") or {}
        nodes = conn.get("nodes") or []
        for prof in nodes:
            pi_conn = prof.get("profileItems") or {}
            items = list(pi_conn.get("nodes") or [])
            page_info = pi_conn.get("pageInfo") or {}
            item_after = page_info.get("endCursor")
            while page_info.get("hasNextPage") and item_after:
                page_data = graphql_query(
                    shop,
                    token,
                    api_version,
                    DELIVERY_PROFILE_ITEMS_QUERY,
                    {"id": prof["id"], "after": item_after},
                )
                sub_conn = ((page_data.get("deliveryProfile") or {}).get("profileItems")) or {}
                items.extend(sub_conn.get("nodes") or [])
                page_info = sub_conn.get("pageInfo") or {}
                item_after = page_info.get("endCursor")

            for item in items:
                var_pi = ((item.get("variants") or {}).get("pageInfo")) or {}
                if var_pi.get("hasNextPage"):
                    prod_title = (item.get("product") or {}).get("title") or item.get("id")
                    print(
                        f"[WARN] Product {prod_title!r} in profile {prof.get('name')!r} has >100 variants; "
                        "only the first 100 variants were audited.",
                        file=sys.stderr,
                    )
            prof["profileItems"] = {"nodes": items}
            profiles.append(prof)

        pinfo = conn.get("pageInfo") or {}
        if not pinfo.get("hasNextPage") or not pinfo.get("endCursor"):
            break
        after = pinfo["endCursor"]
    return profiles


def build_demo_profiles() -> List[Dict[str, Any]]:
    """Realistic synthetic fixture covering leaks, blind spots, and clean negative controls."""
    return [
        {
            "id": "gid://shopify/DeliveryProfile/1001",
            "name": "General Profile",
            "default": True,
            "coversAllItems": True,
            "activeMethodDefinitionsCount": 3,
            "profileItems": {
                "nodes": [
                    {
                        "id": "gid://shopify/DeliveryProfileItem/2001",
                        "product": {
                            "id": "gid://shopify/Product/3001",
                            "title": "Cast Iron Console Table",
                            "status": "ACTIVE",
                            "productType": "Furniture",
                            "tags": ["living-room", "oversized"],
                        },
                        "variants": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": "gid://shopify/ProductVariant/4001",
                                    "title": "Matte Black / 60in",
                                    "sku": "TBL-CI-60",
                                    "price": "499.00",
                                    "inventoryItem": {
                                        "id": "gid://shopify/InventoryItem/5001",
                                        "requiresShipping": True,
                                        "countryCodeOfOrigin": "CN",
                                        "harmonizedSystemCode": "940320",
                                        "measurement": {"weight": {"value": 68.0, "unit": "POUNDS"}},
                                    },
                                }
                            ],
                        },
                    },
                    {
                        "id": "gid://shopify/DeliveryProfileItem/2002",
                        "product": {
                            "id": "gid://shopify/Product/3002",
                            "title": "Handcrafted Ceramic Floor Lamp",
                            "status": "ACTIVE",
                            "productType": "Lighting",
                            "tags": ["fragile", "bulky"],
                        },
                        "variants": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": "gid://shopify/ProductVariant/4002",
                                    "title": "Sandstone",
                                    "sku": "LMP-CER-01",
                                    "price": "285.00",
                                    "inventoryItem": {
                                        "id": "gid://shopify/InventoryItem/5002",
                                        "requiresShipping": True,
                                        "countryCodeOfOrigin": "PT",
                                        "harmonizedSystemCode": "",
                                        "measurement": {"weight": {"value": 10.0, "unit": "KILOGRAMS"}},
                                    },
                                }
                            ],
                        },
                    },
                    {
                        "id": "gid://shopify/DeliveryProfileItem/2003",
                        "product": {
                            "id": "gid://shopify/Product/3003",
                            "title": "Vintage Wool Area Rug 8x10",
                            "status": "ACTIVE",
                            "productType": "Rugs",
                            "tags": ["vintage", "one-of-a-kind"],
                        },
                        "variants": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": "gid://shopify/ProductVariant/4003",
                                    "title": "Default Title",
                                    "sku": "RUG-810-VTG",
                                    "price": "340.00",
                                    "inventoryItem": {
                                        "id": "gid://shopify/InventoryItem/5003",
                                        "requiresShipping": True,
                                        "countryCodeOfOrigin": None,
                                        "harmonizedSystemCode": None,
                                        "measurement": {"weight": {"value": 25.0, "unit": "POUNDS"}},
                                    },
                                }
                            ],
                        },
                    },
                    {
                        "id": "gid://shopify/DeliveryProfileItem/2004",
                        "product": {
                            "id": "gid://shopify/Product/3004",
                            "title": "Brass Drawer Pull Set (4-pack)",
                            "status": "ACTIVE",
                            "productType": "Hardware",
                            "tags": ["small-parcel"],
                        },
                        "variants": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": "gid://shopify/ProductVariant/4004",
                                    "title": "Brushed Brass",
                                    "sku": "HDW-BP-04",
                                    "price": "42.00",
                                    "inventoryItem": {
                                        "id": "gid://shopify/InventoryItem/5004",
                                        "requiresShipping": True,
                                        "countryCodeOfOrigin": "",
                                        "harmonizedSystemCode": "830242",
                                        "measurement": {"weight": {"value": 0.0, "unit": "GRAMS"}},
                                    },
                                }
                            ],
                        },
                    },
                    {
                        "id": "gid://shopify/DeliveryProfileItem/2005",
                        "product": {
                            "id": "gid://shopify/Product/3005",
                            "title": "Linen Cushion Cover",
                            "status": "ACTIVE",
                            "productType": "Textiles",
                            "tags": ["small-parcel"],
                        },
                        "variants": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": "gid://shopify/ProductVariant/4005",
                                    "title": "Oatmeal 20x20",
                                    "sku": "CSH-LIN-20",
                                    "price": "48.00",
                                    "inventoryItem": {
                                        "id": "gid://shopify/InventoryItem/5005",
                                        "requiresShipping": True,
                                        "countryCodeOfOrigin": "CA",
                                        "harmonizedSystemCode": "630492",
                                        "measurement": {"weight": {"value": 340.0, "unit": "GRAMS"}},
                                    },
                                }
                            ],
                        },
                    },
                    {
                        "id": "gid://shopify/DeliveryProfileItem/2006",
                        "product": {
                            "id": "gid://shopify/Product/3006",
                            "title": "Digital Design Gift Card",
                            "status": "ACTIVE",
                            "productType": "Gift Card",
                            "tags": ["digital", "oversized"],
                        },
                        "variants": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": "gid://shopify/ProductVariant/4006",
                                    "title": "$250",
                                    "sku": "GC-250",
                                    "price": "250.00",
                                    "inventoryItem": {
                                        "id": "gid://shopify/InventoryItem/5006",
                                        "requiresShipping": False,
                                        "countryCodeOfOrigin": None,
                                        "harmonizedSystemCode": None,
                                        "measurement": {"weight": {"value": 0.0, "unit": "GRAMS"}},
                                    },
                                }
                            ],
                        },
                    },
                    {
                        "id": "gid://shopify/DeliveryProfileItem/2007",
                        "product": {
                            "id": "gid://shopify/Product/3007",
                            "title": "Solid Oak Dining Bench (Draft)",
                            "status": "DRAFT",
                            "productType": "Furniture",
                            "tags": ["freight"],
                        },
                        "variants": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": "gid://shopify/ProductVariant/4007",
                                    "title": "Natural Oak",
                                    "sku": "BNC-OAK-72",
                                    "price": "650.00",
                                    "inventoryItem": {
                                        "id": "gid://shopify/InventoryItem/5007",
                                        "requiresShipping": True,
                                        "countryCodeOfOrigin": None,
                                        "harmonizedSystemCode": None,
                                        "measurement": {"weight": {"value": 95.0, "unit": "POUNDS"}},
                                    },
                                }
                            ],
                        },
                    },
                ]
            },
        },
        {
            "id": "gid://shopify/DeliveryProfile/1002",
            "name": "Pallet Freight Profile",
            "default": False,
            "coversAllItems": False,
            "activeMethodDefinitionsCount": 2,
            "profileItems": {
                "nodes": [
                    {
                        "id": "gid://shopify/DeliveryProfileItem/2008",
                        "product": {
                            "id": "gid://shopify/Product/3008",
                            "title": "Marble Dining Table",
                            "status": "ACTIVE",
                            "productType": "Furniture",
                            "tags": ["freight", "pallet"],
                        },
                        "variants": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": "gid://shopify/ProductVariant/4008",
                                    "title": "Carrara 84in",
                                    "sku": "TBL-MRB-84",
                                    "price": "1890.00",
                                    "inventoryItem": {
                                        "id": "gid://shopify/InventoryItem/5008",
                                        "requiresShipping": True,
                                        "countryCodeOfOrigin": "IT",
                                        "harmonizedSystemCode": "940389",
                                        "measurement": {"weight": {"value": 210.0, "unit": "POUNDS"}},
                                    },
                                }
                            ],
                        },
                    }
                ]
            },
        },
    ]


def audit_profiles(
    profiles: List[Dict[str, Any]],
    weight_lb_threshold: float,
    price_threshold: float,
    oversized_tags: List[str],
    include_inactive: bool = False,
) -> Tuple[List[AuditFinding], Dict[str, int]]:
    normalized_tags = {t.strip().lower() for t in oversized_tags if t.strip()}
    findings: List[AuditFinding] = []
    stats = {
        "profiles_scanned": len(profiles),
        "variants_evaluated": 0,
        "skipped_non_shippable": 0,
        "skipped_inactive": 0,
        "flagged_variants": 0,
        "general_profile_leaks": 0,
        "missing_weight": 0,
        "missing_hs_code": 0,
        "missing_coo": 0,
    }

    for prof in profiles:
        prof_name = str(prof.get("name") or "")
        is_default = bool(prof.get("default"))
        covers_all = bool(prof.get("coversAllItems"))
        items = ((prof.get("profileItems") or {}).get("nodes")) or []

        for item in items:
            product = item.get("product") or {}
            status = str(product.get("status") or "").upper()
            if not include_inactive and status != "ACTIVE":
                var_nodes = ((item.get("variants") or {}).get("nodes")) or []
                stats["skipped_inactive"] += len(var_nodes)
                continue

            prod_id = str(product.get("id") or "")
            prod_title = str(product.get("title") or "")
            prod_type = str(product.get("productType") or "")
            tags_list = [str(t) for t in (product.get("tags") or [])]
            tags_lower = {t.lower() for t in tags_list}
            prod_type_tokens = set(re.findall(r"[a-z0-9\-]+", prod_type.lower()))
            matched_tags = sorted(
                t for t in normalized_tags
                if t in tags_lower or t in prod_type_tokens or any(t in tl for tl in tags_lower)
            )

            for var in ((item.get("variants") or {}).get("nodes")) or []:
                inv = var.get("inventoryItem") or {}
                if not inv.get("requiresShipping", True):
                    stats["skipped_non_shippable"] += 1
                    continue

                stats["variants_evaluated"] += 1
                try:
                    price = float(var.get("price") or 0.0)
                except (TypeError, ValueError):
                    price = 0.0

                weight_lb, raw_weight = convert_weight_to_lb(
                    ((inv.get("measurement") or {}).get("weight"))
                )
                hs_code = str(inv.get("harmonizedSystemCode") or "").strip()
                coo = str(inv.get("countryCodeOfOrigin") or "").strip().upper()

                flags: List[str] = []
                reasons: List[str] = []

                if is_default or covers_all:
                    leak_reasons: List[str] = []
                    if weight_lb is not None and weight_lb >= weight_lb_threshold:
                        leak_reasons.append(f"weight {weight_lb:g}lb >= {weight_lb_threshold:g}lb")
                    if price >= price_threshold:
                        leak_reasons.append(f"price ${price:,.2f} >= ${price_threshold:,.2f}")
                    if matched_tags:
                        leak_reasons.append(f"tag/type match [{', '.join(matched_tags)}]")
                    if leak_reasons:
                        flags.append("GENERAL_PROFILE_LEAK")
                        stats["general_profile_leaks"] += 1
                        reasons.append("In default/general profile: " + "; ".join(leak_reasons))

                if weight_lb is None or weight_lb <= 0:
                    flags.append("MISSING_WEIGHT")
                    stats["missing_weight"] += 1
                    reasons.append("Missing or zero inventoryItem.measurement.weight")

                if not is_valid_hs_code(hs_code):
                    flags.append("MISSING_HS_CODE")
                    stats["missing_hs_code"] += 1
                    reasons.append(
                        f"Invalid/missing HS code ({hs_code!r}; expected 6-13 digits for DDP/EU EUR 3 readiness)"
                    )

                if not coo:
                    flags.append("MISSING_COO")
                    stats["missing_coo"] += 1
                    reasons.append("Missing countryCodeOfOrigin (ISO-2 needed for treaty/DDP/EU EUR 3)")

                if flags:
                    stats["flagged_variants"] += 1
                    severity = "HIGH" if "GENERAL_PROFILE_LEAK" in flags else "MEDIUM"
                    findings.append(
                        AuditFinding(
                            profile_name=prof_name,
                            is_default_profile=is_default,
                            covers_all_items=covers_all,
                            product_id=prod_id,
                            product_title=prod_title,
                            product_status=status,
                            product_type=prod_type,
                            tags=",".join(tags_list),
                            variant_id=str(var.get("id") or ""),
                            variant_title=str(var.get("title") or ""),
                            sku=str(var.get("sku") or ""),
                            price=price,
                            weight_lb=weight_lb,
                            raw_weight=raw_weight,
                            hs_code=hs_code,
                            coo=coo,
                            flags="|".join(flags),
                            severity=severity,
                            reasons=" | ".join(reasons),
                        )
                    )

    findings.sort(key=lambda f: (0 if f.severity == "HIGH" else 1, -f.price, f.sku))
    return findings, stats


def write_csv(findings: List[AuditFinding], out_path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    fieldnames = list(AuditFinding.__dataclass_fields__.keys())
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in findings:
            writer.writerow(asdict(row))


def render_cli_report(findings: List[AuditFinding], stats: Dict[str, int], mode_label: str) -> str:
    lines = [
        f"=== Shopify Profile Leak & Customs Readiness Audit ({mode_label}) ===",
        f"Profiles scanned: {stats['profiles_scanned']} | Active shippable variants evaluated: {stats['variants_evaluated']}",
        f"Skipped: {stats['skipped_inactive']} inactive, {stats['skipped_non_shippable']} non-shippable",
        (
            f"Flagged variants: {stats['flagged_variants']} "
            f"(GENERAL_PROFILE_LEAK={stats['general_profile_leaks']}, "
            f"MISSING_WEIGHT={stats['missing_weight']}, "
            f"MISSING_HS_CODE={stats['missing_hs_code']}, "
            f"MISSING_COO={stats['missing_coo']})"
        ),
        "Note: Read-only diagnostic only. If Market-driven shipping is enabled, verify Market delivery rates too.",
        "",
    ]
    if not findings:
        lines.append("No anomalies found under current thresholds.")
        return "\n".join(lines)

    header = f"{'SEV':<6} {'SKU':<13} {'PROFILE':<16} {'WT(lb)':>7} {'PRICE':>9} {'HS':<8} {'COO':<4} {'FLAGS'}"
    lines.append(header)
    lines.append("-" * len(header))
    for f in findings:
        wt_str = f"{f.weight_lb:.1f}" if f.weight_lb is not None else "MISS"
        hs_str = f.hs_code[:8] if f.hs_code else "MISS"
        coo_str = f.coo if f.coo else "MISS"
        lines.append(
            f"{f.severity:<6} {f.sku[:13]:<13} {f.profile_name[:16]:<16} "
            f"{wt_str:>7} ${f.price:>8.2f} {hs_str:<8} {coo_str:<4} {f.flags}"
        )
    return "\n".join(lines)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read-only Shopify shipping profile & HS/COO auditor (GraphQL 2026-10).")
    parser.add_argument("--demo", action="store_true", help="Run offline with realistic synthetic fixture data.")
    parser.add_argument("--api-version", default=DEFAULT_API_VERSION, help=f"Shopify Admin API version (default: {DEFAULT_API_VERSION}).")
    parser.add_argument("--weight-lb", type=float, default=15.0, help="General-profile weight leak threshold in lb (default: 15).")
    parser.add_argument("--price", type=float, default=200.0, help="General-profile price leak threshold (default: 200).")
    parser.add_argument("--oversized-tags", default=DEFAULT_OVERSIZED_TAGS, help="Comma-separated oversized/freight tags or types.")
    parser.add_argument("--include-inactive", action="store_true", help="Also audit DRAFT/ARCHIVED/UNLISTED products.")
    parser.add_argument("--out", help="Optional output CSV path for flagged variants.")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    tags = [t.strip() for t in args.oversized_tags.split(",") if t.strip()]

    if args.demo:
        profiles = build_demo_profiles()
        mode_label = "DEMO OFFLINE"
    else:
        raw_shop = os.environ.get("SHOPIFY_SHOP", "")
        token = os.environ.get("SHOPIFY_ADMIN_TOKEN", "")
        if not raw_shop or not token:
            print(
                "Error: Set SHOPIFY_SHOP and SHOPIFY_ADMIN_TOKEN (read_shipping,read_products), or pass --demo.",
                file=sys.stderr,
            )
            return 2
        shop = normalize_shop_domain(raw_shop)
        profiles = fetch_delivery_profiles_live(shop, token, args.api_version)
        mode_label = f"LIVE {shop} @ {args.api_version}"

    findings, stats = audit_profiles(
        profiles=profiles,
        weight_lb_threshold=args.weight_lb,
        price_threshold=args.price,
        oversized_tags=tags,
        include_inactive=args.include_inactive,
    )
    print(render_cli_report(findings, stats, mode_label))
    if args.out:
        write_csv(findings, args.out)
        print(f"\nCSV written: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
