from collections import defaultdict
from datetime import datetime
from itertools import combinations
import json
import os
import re
import time
import requests

CONFIG_FILE = "config.json"
TOKEN_CACHE_FILE = ".token_cache.json"

NO_OFFER_IF_ENDS_WITH_C_PREFIXES = ("USTSHT", "UDJEN")
NO_OFFER_STYLE_CONTAINS = ("USSHT",)
NO_OFFER_RATES_ANY_STYLE = {3499.0}
NO_OFFER_STYLE_AND_RATE = {"USTRO160T": {2599.0, 3499.0}}

_RE_FREE = re.compile(r"buy\s*(\d+)\s*get\s*(\d+)\s*free", re.IGNORECASE)
_RE_BG = re.compile(r"\bb\s*(\d+)\s*g\s*(\d+)\b(?!\s*%)", re.IGNORECASE)
_RE_BGP = re.compile(r"\bb\s*(\d+)\s*g\s*(\d+(?:\.\d+)?)\s*%", re.IGNORECASE)
_RE_PCT = re.compile(r"buy\s*(\d+)\s*get\s*(\d+(?:\.\d+)?)\s*%", re.IGNORECASE)


def load_config():
    if not os.path.exists(CONFIG_FILE):
        raise FileNotFoundError(f"Configuration file '{CONFIG_FILE}' not found. Please create it.")
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def get_zoho_access_token(config):
    if os.path.exists(TOKEN_CACHE_FILE):
        try:
            with open(TOKEN_CACHE_FILE, "r", encoding="utf-8") as f:
                cached = json.load(f)
                if cached.get("expires_at", 0) > time.time() + 300 and cached.get("access_token"):
                    return cached["access_token"]
        except Exception:
            pass

    auth = config["zoho"]["auth"]
    response = requests.post(
        f"{auth['accounts_server']}/oauth/v2/token",
        data={
            "refresh_token": auth["refresh_token"],
            "client_id": auth["client_id"],
            "client_secret": auth["client_secret"],
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()

    if "error" in data:
        raise RuntimeError(
            f"Zoho OAuth failed: {data.get('error')} ({data.get('error_description', '')})"
        )

    access_token = data.get("access_token")
    if not access_token:
        raise ValueError(f"No access token returned by Zoho: {data}")

    try:
        with open(TOKEN_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "access_token": access_token,
                    "expires_at": time.time() + int(data.get("expires_in", 3600)),
                },
                f,
            )
    except Exception:
        pass

    return access_token


def fetch_analytics_data(view_id, config, access_token):
    analytics = config["zoho"]["analytics"]
    url = (
        f"https://analyticsapi.zoho.in/restapi/v2/workspaces/"
        f"{analytics['workspace_id']}/views/{view_id}/data"
    )
    headers = {
        "Authorization": f"Zoho-oauthtoken {access_token}",
        "ZANALYTICS-ORGID": str(analytics["org_id"]),
    }
    response = requests.get(
        url,
        headers=headers,
        params={"CONFIG": json.dumps({"responseFormat": "json"})},
        timeout=60,
    )
    if not response.ok:
        print(f"Zoho Analytics {response.status_code} for view {view_id}: {response.text[:500]}")
    response.raise_for_status()

    data = response.json().get("data", [])
    if isinstance(data, list):
        return data
    return [dict(zip(data.get("columns", []), row)) for row in data.get("rows", [])]


def fetch_creator_data(report_link_name, config, access_token, page_size=200):
    creator = config["zoho"]["creator"]
    url = (
        f"https://creator.zoho.in/api/v2/{creator['account_owner_name']}/"
        f"{creator['app_link_name']}/report/{report_link_name}"
    )
    headers = {"Authorization": f"Zoho-oauthtoken {access_token}"}

    records, start = [], 1
    while True:
        response = requests.get(
            url, headers=headers, params={"from": start, "limit": page_size}, timeout=60
        )
        if not response.ok:
            print(
                f"Zoho Creator {response.status_code} for report '{report_link_name}': "
                f"{response.text[:500]}"
            )
        response.raise_for_status()
        page = response.json().get("data", []) or []
        records.extend(page)
        if len(page) < page_size:
            return records
        start += page_size


def fetch_latest_creator_record(report_link_name, config, access_token):
    """Fetches the most recent record from a Zoho Creator v2 report."""
    creator = config["zoho"]["creator"]
    url = (
        f"https://creator.zoho.in/api/v2/{creator['account_owner_name']}/"
        f"{creator['app_link_name']}/report/{report_link_name}"
    )
    headers = {"Authorization": f"Zoho-oauthtoken {access_token}"}
    res = requests.get(url, headers=headers, params={"from": 1, "limit": 1}, timeout=60)
    if res.status_code == 204:
        return None
    res.raise_for_status()
    rows = res.json().get("data", []) or []
    return rows[0] if rows else None


def _norm_key(k):
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


def _get(row, *names):
    idx = {_norm_key(k): v for k, v in row.items()}
    for n in names:
        v = idx.get(_norm_key(n))
        if v is not None and str(v).strip() != "":
            return v
    return None


def _find(row, *token_sets):
    for tokens in token_sets:
        for k, v in row.items():
            nk = _norm_key(k)
            if all(t in nk for t in tokens) and v is not None and str(v).strip() != "":
                return v
    return None


def _field(row, names, *token_sets):
    v = _get(row, *names)
    return v if v is not None else _find(row, *token_sets)


def _has_field(row, *names):
    keys = {_norm_key(k) for k in row.keys()}
    return any(_norm_key(n) in keys for n in names)


def _text(v):
    if v is None:
        return ""
    if isinstance(v, dict):
        return str(v.get("display_value") or v.get("value") or "").strip()
    if isinstance(v, (list, tuple)):
        return ", ".join(_text(x) for x in v)
    return str(v).strip()


def _to_float(val):
    if val is None or isinstance(val, (dict, list)):
        return None
    cleaned = re.sub(r"[^0-9.\-]", "", str(val).replace(",", ""))
    try:
        return float(cleaned)
    except ValueError:
        return None


def _cat_key(text):
    k = re.sub(r"[^A-Z0-9]", "", str(text).upper())
    return k[:-1] if len(k) > 3 and k.endswith("S") else k


def extract_item_rate(item):
    for key in ("Per Piece Cost", "MRP", "Rate", "Cost", "Price"):
        rate = _to_float(_get(item, key))
        if rate is not None and rate > 0:
            return rate
    return 0.0


def extract_item_qty(item):
    names = ("Stock in Hand", "Stock_in_Hand", "Closing SOH", "Closing_SOH", "Quantity", "Qty")
    if not _has_field(item, *names):
        return 1
    qty = _to_float(_get(item, *names))
    return int(qty) if qty is not None and qty > 0 else 0


def _style_of(item):
    return str(_get(item, "Style Code", "Style_Code", "SKU") or "").strip().upper()


def _name_of(item):
    return str(_get(item, "Item_Name", "Item Name", "Name") or "").strip().upper()


def _is_total_row(item):
    """Grand-total / blank rows in exports have no style code and no item name."""
    return not (_style_of(item) or _name_of(item))


def no_offer_reason(item):
    style = _style_of(item) or _name_of(item)
    rate = round(extract_item_rate(item), 2)

    for prefix in NO_OFFER_IF_ENDS_WITH_C_PREFIXES:
        if style.startswith(prefix) and style.endswith("C"):
            return f"{prefix}* ending with C"
    for token in NO_OFFER_STYLE_CONTAINS:
        if token in style:
            return f"{token} (premium)"
    for token, rates in NO_OFFER_STYLE_AND_RATE.items():
        if token in style and rate in rates:
            return f"{token} at {rate:g}"
    if rate in NO_OFFER_RATES_ANY_STYLE:
        return f"premium article at {rate:g}"
    return None


def _offer_name(row):
    name = _field(row, ("Offer_Name", "Offer Name", "Offer", "name"), ("offer", "name"))
    if name is None:
        for v in row.values():
            if isinstance(v, str) and re.search(r"buy\s*\d+|\bb\d+g\d+\b", v, re.IGNORECASE):
                name = v
                break
    return _text(name)


def _categories(value):
    if value is None:
        return []
    parts = (
        [_text(v) for v in value]
        if isinstance(value, (list, tuple))
        else re.split(r"[\n,;|]+", _text(value))
    )
    return [p.strip() for p in parts if p.strip()]


def _priority_rank(offer):
    if offer["kind"] == "free" and offer["buy_qty"] == 2 and offer["free_qty"] == 2:
        return (0, 0, 0.0)
    if offer["kind"] == "pct" and offer["buy_qty"] == 3 and round(offer["disc_pct"]) == 40:
        return (1, 0, 0.0)
    if offer["kind"] == "pct" and offer["buy_qty"] == 2 and round(offer["disc_pct"]) == 30:
        return (2, 0, 0.0)
    if offer["kind"] == "pct" and offer["buy_qty"] == 1 and round(offer["disc_pct"]) == 20:
        return (3, 0, 0.0)
    return (4, -offer["buy_qty"], -offer["disc_pct"])


def parse_offers(rows):
    offers, skipped, seen = [], [], set()

    for row in rows:
        name = _offer_name(row)
        min_qty = _to_float(
            _field(
                row,
                ("min_quantity", "Minimum Quantity", "Min Quantity", "Buy_Qty"),
                ("min", "quantity"),
                ("min", "qty"),
            )
        )
        default_pct = _to_float(
            _field(
                row,
                ("Default Item Discount %", "Default_Item_Discount", "value", "Discount_Value"),
                ("default", "discount"),
            )
        )
        free_field = _to_float(_find(row, ("free", "qty"), ("free", "quantity"), ("free", "units")))
        disc_type = _text(_field(row, ("Discount Type", "Discount_Type", "Type"), ("type",))).upper()
        categories = _categories(
            _field(row, ("Applicable Categories", "Applicable_Categories", "Categories"), ("categor",))
        )

        m_free = _RE_FREE.search(name) or _RE_BG.search(name)
        m_pct = _RE_PCT.search(name) or _RE_BGP.search(name)
        offer = None

        if "FREE" in disc_type or m_free:
            if m_free:
                buy, free = int(m_free.group(1)), int(m_free.group(2))
            else:
                buy = int(min_qty) if min_qty else 0
                free = int(free_field) if free_field else 0
            if buy > 0 and free > 0:
                offer = {
                    "kind": "free",
                    "buy_qty": buy,
                    "free_qty": free,
                    "group_size": buy + free,
                    "disc_pct": free / (buy + free) * 100.0,
                    "label": f"Buy {buy} get {free} free",
                }
        else:
            buy, pct = 0, 0.0
            if min_qty and default_pct and min_qty > 0 and default_pct > 0:
                buy, pct = int(min_qty), default_pct
            elif m_pct:
                buy, pct = int(m_pct.group(1)), float(m_pct.group(2))
            else:
                equiv = _to_float(_get(row, "Bundle Equivalent Discount %"))
                m_buy = re.search(r"buy\s*(\d+)", name, re.IGNORECASE)
                if equiv and equiv > 0:
                    buy, pct = (int(m_buy.group(1)) if m_buy else 1), equiv
            if buy > 0 and pct > 0:
                offer = {
                    "kind": "pct",
                    "buy_qty": buy,
                    "free_qty": 0,
                    "group_size": buy,
                    "disc_pct": pct,
                    "label": f"Buy {buy} get {pct:g}%",
                }

        if offer is None:
            skipped.append(name or str(row))
            continue

        offer["name"] = name or offer["label"]
        offer["categories"] = categories
        offer["cat_keys"] = frozenset(_cat_key(c) for c in categories) if categories else None
        key = (
            offer["kind"],
            offer["buy_qty"],
            offer["free_qty"],
            round(offer["disc_pct"], 6),
            offer["cat_keys"],
        )
        if key not in seen:
            seen.add(key)
            offers.append(offer)

    offers.sort(key=_priority_rank)
    return offers, skipped


EXACT_LIMIT = 10


def _step(offer):
    return offer["group_size"] if offer["kind"] == "free" else offer["buy_qty"]


def _eligible(unit, offer):
    return offer["cat_keys"] is None or unit["cat"] is None or unit["cat"] in offer["cat_keys"]


def _group_discount(rates_desc, offer):
    if offer["kind"] == "free":
        return sum(rates_desc[len(rates_desc) - offer["free_qty"]:])
    return sum(rates_desc) * offer["disc_pct"] / 100.0


def _best_plan(units, offers, mode):
    n = len(units)
    full = (1 << n) - 1
    memo = {}

    def key(unc, disc):
        return (unc, disc) if mode == "min" else (-disc, unc)

    def solve(mask):
        if mask == full:
            return (0, 0.0, ())
        if mask in memo:
            return memo[mask]

        i = (~mask & (mask + 1)).bit_length() - 1
        unc, disc, groups = solve(mask | (1 << i))
        best = (unc + 1, disc, groups)

        for oi, offer in enumerate(offers):
            s = _step(offer)
            if s <= 0 or not _eligible(units[i], offer):
                continue
            pool = [
                j for j in range(i + 1, n)
                if not (mask >> j) & 1 and _eligible(units[j], offer)
            ]
            if len(pool) < s - 1:
                continue
            for combo in combinations(pool, s - 1):
                members = (i,) + combo
                m2 = mask
                for j in members:
                    m2 |= 1 << j
                u2, d2, g2 = solve(m2)
                gd = _group_discount([units[j]["rate"] for j in members], offer)
                cand = (u2, d2 + gd, g2 + ((oi, members),))
                if key(cand[0], cand[1]) < key(best[0], best[1]):
                    best = cand

        memo[mask] = best
        return best

    return solve(0)


def _fast_plan(units, offers, mode):
    classes = {}
    for pos, u in enumerate(units):
        sig = tuple(oi for oi, o in enumerate(offers) if _step(o) > 0 and _eligible(u, o))
        classes.setdefault(sig, []).append(pos)

    groups = []
    for sig, positions in classes.items():
        m = len(positions)
        rates = [units[p]["rate"] for p in positions]
        pref = [0.0]
        for r in rates:
            pref.append(pref[-1] + r)

        dp = [(0, 0.0)] * (m + 1)
        choice = [None] * (m + 1)
        for i in range(1, m + 1):
            best, best_choice = (dp[i - 1][0] + 1, dp[i - 1][1]), None
            for oi in sig:
                offer = offers[oi]
                s = _step(offer)
                if s > i:
                    continue
                if offer["kind"] == "free":
                    gd = pref[i] - pref[i - offer["free_qty"]]
                else:
                    gd = (pref[i] - pref[i - s]) * offer["disc_pct"] / 100.0
                cand = (dp[i - s][0], dp[i - s][1] + gd)
                ck = cand if mode == "min" else (-cand[1], cand[0])
                bk = best if mode == "min" else (-best[1], best[0])
                if ck < bk:
                    best, best_choice = cand, (oi, s)
            dp[i], choice[i] = best, best_choice

        i = m
        while i > 0:
            if choice[i] is None:
                i -= 1
            else:
                oi, s = choice[i]
                groups.append((oi, tuple(positions[i - s:i])))
                i -= s
    return groups


def _plan_units(units, offers, mode):
    steps = [_step(o) for o in offers if _step(o) > 0]
    if len(units) <= EXACT_LIMIT and (not steps or max(steps) <= 5):
        _, _, g = _best_plan(units, offers, mode)
        return [(oi, list(members)) for oi, members in g]
    return _fast_plan(units, offers, mode)


def _allocate(units, offers, base, groups):
    breakdown = {
        idx: {**d, "discount": 0.0, "offer_counts": defaultdict(int)} for idx, d in base.items()
    }
    usage = defaultdict(int)
    total = 0.0
    for oi, members in groups:
        offer = offers[oi]
        usage[offer["name"]] += len(members)
        for j in members:
            breakdown[units[j]["item_idx"]]["offer_counts"][offer["name"]] += 1
        if offer["kind"] == "free":
            discounted = [(j, units[j]["rate"]) for j in members[len(members) - offer["free_qty"]:]]
        else:
            discounted = [(j, units[j]["rate"] * offer["disc_pct"] / 100.0) for j in members]
        for j, disc in discounted:
            total += disc
            breakdown[units[j]["item_idx"]]["discount"] += disc
    return total, dict(usage), breakdown


def _per_item_summary(breakdown):
    out = []
    for data in breakdown.values():
        disc_val = round(data["discount"], 2)
        out.append(
            {
                "item_name": data["item_name"],
                "style": data["style"],
                "rate": data["rate"],
                "qty": data["qty"],
                "gross_amount": data["gross_amount"],
                "discount": disc_val,
                "net_amount": round(data["gross_amount"] - disc_val, 2),
                "offers_applied": dict(data["offer_counts"]),
            }
        )
    return out


def optimize_discounts(inventory, offers):
    inventory = [item for item in inventory if not _is_total_row(item)]
    gross_total = 0.0
    has_category = any(_has_field(item, "Category", "Item Category") for item in inventory)

    units, base = [], {}
    for idx, item in enumerate(inventory):
        rate, qty = extract_item_rate(item), extract_item_qty(item)
        if rate <= 0 or qty <= 0:
            continue
        item_gross = round(rate * qty, 2)
        gross_total += item_gross
        base[idx] = {
            "item_name": _name_of(item) or _style_of(item) or f"Item_{idx + 1}",
            "style": _style_of(item),
            "rate": rate,
            "qty": qty,
            "gross_amount": item_gross,
        }
        if no_offer_reason(item):
            continue
        cat = _cat_key(_text(_get(item, "Category", "Item Category"))) if has_category else None
        units.extend({"item_idx": idx, "rate": rate, "cat": cat} for _ in range(qty))

    units.sort(key=lambda u: u["rate"], reverse=True)

    min_total, min_usage, min_bd = _allocate(units, offers, base, _plan_units(units, offers, "min"))
    max_total, max_usage, max_bd = _allocate(units, offers, base, _plan_units(units, offers, "max"))

    def pct(x):
        return round(x / gross_total * 100.0) if gross_total else 0

    return {
        "gross_total": round(gross_total, 2),
        "total_discount": round(min_total, 2),
        "net_payable": round(gross_total - min_total, 2),
        "effective_discount_pct": pct(min_total),
        "offer_usage_qty": min_usage,
        "per_item": _per_item_summary(min_bd),
        "min_brand_discount": pct(min_total),
        "max_brand_discount": pct(max_total),
        "max_total_discount": round(max_total, 2),
        "max_net_payable": round(gross_total - max_total, 2),
        "max_offer_usage_qty": max_usage,
        "max_per_item": _per_item_summary(max_bd),
        "offer_min_pct": round(min((o["disc_pct"] for o in offers), default=0.0)),
        "offer_max_pct": round(max((o["disc_pct"] for o in offers), default=0.0)),
    }


def inventory_diagnostics(inventory):
    inventory = [item for item in inventory if not _is_total_row(item)]
    rows = len(inventory)
    cols = sorted({str(k) for r in inventory[:50] for k in r.keys()})
    with_rate = [r for r in inventory if extract_item_rate(r) > 0]
    with_qty = [r for r in with_rate if extract_item_qty(r) > 0]
    excluded = [r for r in with_qty if no_offer_reason(r)]
    units = sum(extract_item_qty(r) for r in with_qty) - sum(extract_item_qty(r) for r in excluded)
    return {
        "rows_fetched": rows,
        "rows_with_rate": len(with_rate),
        "rows_with_stock": len(with_qty),
        "rows_excluded_no_offer_rules": len(excluded),
        "discountable_units": units,
        "columns_seen": cols,
    }


def _patch_creator_record(report_link_name, record_id, patch_data, config, access_token, max_retries=3, timeout_sec=90):
    creator = config["zoho"]["creator"]
    url = (
        f"https://creator.zoho.in/api/v2/{creator['account_owner_name']}/"
        f"{creator['app_link_name']}/report/{report_link_name}/{record_id}"
    )
    headers = {
        "Authorization": f"Zoho-oauthtoken {access_token}",
        "Content-Type": "application/json",
    }

    for attempt in range(1, max_retries + 1):
        try:
            res = requests.patch(
                url, headers=headers, json={"data": patch_data}, timeout=timeout_sec
            )
            if not res.ok:
                raise RuntimeError(
                    f"Creator PATCH failed ({res.status_code}) on '{report_link_name}/{record_id}': {res.text}"
                )
            return res.json()
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
            if attempt == max_retries:
                raise
            time.sleep(attempt * 3)


def _format_pct_label(val):
    num = _to_float(val)
    if num is None:
        return "N/A"
    return f"{round(num)}%"


def update_single_record_and_audit(results, config, access_token):
    creator = config["zoho"]["creator"]
    target_report = (
        creator.get("target_form_or_report_link_name")
        or creator.get("target_report_link_name")
        or creator.get("recommendation_report_link_name")
        or "All_Us_Polo_Recommendations"
    )
    record_id = str(creator.get("target_record_id") or "").strip()

    existing = fetch_latest_creator_record(target_report, config, access_token)
    if not record_id:
        if not existing or not existing.get("ID"):
            raise RuntimeError(f"No existing record found in '{target_report}' to update.")
        record_id = str(existing["ID"])

    last_min_raw = _field(existing or {}, ("minimum_brand_discount", "min_brand_discount", "Min_Discount"))
    last_max_raw = _field(existing or {}, ("maximum_brand_discount", "max_brand_discount", "Max_Discount"))
    last_date_raw = (
        _text(_field(existing or {}, ("last_update_date", "Last_Update_Date", "calculation_date", "Date")))
        or "N/A"
    )

    now_dd_mm_yyyy = datetime.now().strftime("%d/%m/%Y")
    now_calc_stamp = datetime.now().strftime("%d-%b-%Y %H:%M:%S")

    min_field = creator.get("min_field_link_name", "minimum_brand_discount")
    max_field = creator.get("max_field_link_name", "maximum_brand_discount")
    date_field = creator.get("update_date_field_link_name", "last_update_date")
    calc_date_field = creator.get("calculation_date_field_link_name", "calculation_date")
    audit_field = creator.get("audit_logs_field_link_name", "Audit_Logs")

    audit_summary = (
        f"Last Min was {_format_pct_label(last_min_raw)} and "
        f"Max- {_format_pct_label(last_max_raw)} | "
        f"Last Update Date: {last_date_raw} -> Updated on {now_dd_mm_yyyy}"
    )

    patch_payload = {
        min_field: round(float(results.get("min_brand_discount", 0.0))),
        max_field: round(float(results.get("max_brand_discount", 0.0))),
        date_field: now_dd_mm_yyyy,
        calc_date_field: now_calc_stamp,
        audit_field: audit_summary,
    }

    patch_res = _patch_creator_record(target_report, record_id, patch_payload, config, access_token)
    print(f"Updated record {record_id} ({patch_payload}).")
    return {"updated": patch_res}


def main():
    config = load_config()
    access_token = get_zoho_access_token(config)

    inventory = fetch_analytics_data(
        config["zoho"]["analytics"]["inventory_view_id"], config, access_token
    )
    diag = inventory_diagnostics(inventory)
    print("Inventory check:", {k: v for k, v in diag.items() if k != "columns_seen"})
    print("Inventory columns:", diag["columns_seen"])
    report_name = config["zoho"]["creator"].get("offer_report_link_name", "Offer_Report")
    offers, skipped = parse_offers(fetch_creator_data(report_name, config, access_token))

    print("Offers (in priority order):")
    for o in offers:
        print(f"  {o['name']} | {o['label']} | {', '.join(o['categories']) or 'All categories'}")
    for name in skipped:
        print(f"  {name} | IGNORED (could not read)")

    if not offers:
        raise RuntimeError("No readable offers were found in the offer report. Nothing was pushed.")
    if diag["discountable_units"] == 0:
        raise RuntimeError(
            "Inventory has no discountable units, so min/max would be 0. Nothing was pushed. "
            f"Details: {{k: v for k, v in diag.items() if k != 'columns_seen'}}. "
            "Check the rate column (needs Per Piece Cost / Rate / Cost / Price), the stock column "
            "(Stock in Hand / Quantity) and the no-offer rules."
        )

    results = optimize_discounts(inventory, offers)
    print(
        f"Total Discount: ₹{results['total_discount']} "
        f"({round(results['effective_discount_pct'])}% of ₹{results['gross_total']})"
    )
    print("Units consumed by offer:", results["offer_usage_qty"])
    print(
        f"Maximum possible discount: Rs {results['max_total_discount']} "
        f"({round(results['max_brand_discount'])}%) | Recommended (minimum): {round(results['min_brand_discount'])}%"
    )

    for row in results["per_item"]:
        if row["discount"] > 0:
            print(
                f"  {row['item_name']} (Rate ₹{row['rate']}, Qty {row['qty']}): "
                f"Disc ₹{row['discount']} | Offers={row['offers_applied']}"
            )

    update_single_record_and_audit(results, config, access_token)


if __name__ == "__main__":
    main()