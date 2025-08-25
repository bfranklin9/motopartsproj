# ebay_moto_core.py
import os, time, base64, math, re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

import requests
import pandas as pd


def _bike_aliases(make: str, model: str) -> list[str]:
    base = [model, model.replace("-", " "), model.replace("-", "")]
    more = {
        ("Yamaha","YZF-R6"): ["R6"],
        ("Yamaha","YZF-R1"): ["R1"],
        ("Kawasaki","ZX-6R"): ["ZX6R","Ninja 636"],
        ("Suzuki","GSX-R600"): ["GSXR 600","GSXR600"],
        ("Suzuki","GSX-R750"): ["GSXR 750","GSXR750"],
        ("Suzuki","GSX-R1000"): ["GSXR 1000","GSXR1000"],
        ("Yamaha","MT-07"): ["FZ-07","FZ07"],
        ("Yamaha","MT-09"): ["FZ-09","FZ09"],
        ("Honda","CBR600RR"): ["CBR 600 RR"],
        ("Honda","CBR1000RR"): ["CBR 1000 RR"],
        ("BMW","S1000RR"): ["S 1000 RR"],
    }.get((make, model), [])
    # de‑dupe
    seen, out = set(), []
    for t in base + more:
        if t and t not in seen:
            out.append(t); seen.add(t)
    return out[:3]  # keep q under 100 chars total



def _model_variants(m: str) -> list[str]:
    m = (m or "").strip()
    if not m:
        return []
    cand = [m]
    cand.append(m.replace("-", " "))
    cand.append(m.replace("-", ""))
    cand.append(m.replace(" ", "-"))
    cand.append(m.replace(" ", ""))
    # de-dupe, keep order
    out = []
    seen = set()
    for v in cand:
        if v and v not in seen:
            out.append(v)
            seen.add(v)
    return out


# Which eBay environment? "PROD" (default) or "SANDBOX"
EBAY_ENV = (os.getenv("EBAY_ENV", "PROD") or "PROD").upper()
EBAY_BASE = "https://api.ebay.com" if EBAY_ENV == "PROD" else "https://api.sandbox.ebay.com"

EBAY_OAUTH_URL       = f"{EBAY_BASE}/identity/v1/oauth2/token"
BROWSE_SEARCH_URL    = f"{EBAY_BASE}/buy/browse/v1/item_summary/search"
TAXONOMY_SUGGEST_URL = f"{EBAY_BASE}/commerce/taxonomy/v1/category_tree/100/get_category_suggestions"


# --- ADD THIS helper near the top of the file (or inline where you build params) ---
def _build_browse_filter(conditions=None, price=None):
    """
    conditions: iterable of 'NEW'|'USED'|'UNSPECIFIED' (Browse supports only these)
    price: tuple (min_price, max_price) in USD
    """
    parts = []

    if conditions:
        allowed = {"NEW", "USED", "UNSPECIFIED"}
        cond = [c for c in conditions if c in allowed]
        if cond:
            parts.append(f"conditions:{{{'|'.join(cond)}}}")

    if price:
        lo, hi = price
        if lo is None and hi is not None:
            parts.append(f"price:[..{hi}]")
        elif hi is None and lo is not None:
            parts.append(f"price:[{lo}]")
        elif lo is not None and hi is not None:
            parts.append(f"price:[{lo}..{hi}]")
        # priceCurrency must only be sent if a price filter is present
        if any(p.startswith("price:[") for p in parts):
            parts.append("priceCurrency:USD")

    return ",".join(parts) if parts else None




# ---------- ENV + ENDPOINTS ----------
EBAY_MARKETPLACE   = os.getenv("EBAY_MARKETPLACE", "EBAY_US")
EBAY_BUYER_ZIP     = os.getenv("EBAY_BUYER_ZIP", "")  # optional, improves shipping/totals
EBAY_CLIENT_ID     = os.getenv("EBAY_CLIENT_ID")
EBAY_CLIENT_SECRET = os.getenv("EBAY_CLIENT_SECRET")


# ---------- OAUTH (App Token) ----------
_SESSION_TOKEN = None
_SESSION_EXP   = 0

def get_app_token() -> str:
    global _SESSION_TOKEN, _SESSION_EXP
    now = time.time()
    if _SESSION_TOKEN and now < _SESSION_EXP - 60:
        return _SESSION_TOKEN

    if not EBAY_CLIENT_ID or not EBAY_CLIENT_SECRET:
        raise RuntimeError("Set EBAY_CLIENT_ID and EBAY_CLIENT_SECRET (env vars or Streamlit secrets).")

    auth = base64.b64encode(f"{EBAY_CLIENT_ID}:{EBAY_CLIENT_SECRET}".encode()).decode()
    data = {
        "grant_type": "client_credentials",
        # Browse search accepts the base api_scope with client-credentials flow
        # (If you add user-level APIs, you'll need user tokens with their own scopes.)
        "scope": "https://api.ebay.com/oauth/api_scope",
    }
    headers = {
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    r = requests.post(EBAY_OAUTH_URL, data=data, headers=headers, timeout=30)

    # Be loud and clear if Identity rejects us
    if r.status_code >= 400:
        raise RuntimeError(
            f"OAuth error {r.status_code} from {EBAY_OAUTH_URL} (ENV={EBAY_ENV}). "
            f"Details: {r.text}"
        )

    j = r.json()
    _SESSION_TOKEN = j["access_token"]
    _SESSION_EXP   = time.time() + int(j["expires_in"])
    return _SESSION_TOKEN


def _headers(extra=None):
    h = {
        "Authorization": f"Bearer {get_app_token()}",
        "X-EBAY-C-MARKETPLACE-ID": EBAY_MARKETPLACE,
    }
    if EBAY_BUYER_ZIP:
        h["X-EBAY-C-ENDUSERCTX"] = f"contextualLocation=country=US,zip={EBAY_BUYER_ZIP}"
    if extra:
        h.update(extra)
    return h

# ---------- POPULAR BIKES (quick picks) ----------
POPULAR_BIKES = [
    # Sportbikes
    ("Yamaha",  "YZF-R6"),
    ("Yamaha",  "YZF-R1"),
    ("Kawasaki","Ninja 400"),
    ("Kawasaki","ZX-6R"),
    ("Kawasaki","ZX-10R"),
    ("Suzuki",  "GSX-R600"),
    ("Suzuki",  "GSX-R750"),
    ("Suzuki",  "GSX-R1000"),
    ("Honda",   "CBR600RR"),
    ("Honda",   "CBR1000RR"),
    ("BMW",     "S1000RR"),
    # Naked / Twins
    ("Yamaha",  "MT-07"),
    ("Yamaha",  "MT-09"),
    ("KTM",     "390 Duke"),
    # Harley (cruisers)
    ("Harley-Davidson", "Sportster 883"),
    ("Harley-Davidson", "Sportster 1200"),
    ("Harley-Davidson", "Dyna Super Glide"),
    ("Harley-Davidson", "Softail"),
    # Dirt / MX
    ("Honda",   "CRF450R"),
    ("Yamaha",  "YZ450F"),
    ("KTM",     "450 EXC-F"),
]

# ---------- COMPONENT MAP ----------
# For each component:
#  - "include": list of inclusion keywords (we query each separately)
#  - "exclude": global negatives (always minus in q)
#  - "service_exclude": removed when service parts are OFF (pads/seals/filters/etc.)
#  - "category_fallbacks": known leaf-ish category IDs to try if taxonomy suggestion fails
# Notes:
#  - We focus on high-value assemblies first; you can expand or add subcomponents anytime.
COMPONENT_TO_CATEGORY = {
    # ...
    # Front fork assemblies
    "front fork": 178038,           # Complete Forks (best for assemblies)
    "fork assembly": 178038,
    # Fork internals & miscellaneous
    "fork tubes": 263032,           # Fork Suspension & Parts
    "fork legs": 263032,
    "forks": 178038,         # Complete Forks
    "upper triple": 263032,  # Fork Suspension & Parts
    "lower triple": 263032,
    "triple tree": 263032,
    # ...
    
}

COMPONENTS = {

    "engine_assembly": {
        "include": ["engine", "motor", "complete engine", "long block"],
        "exclude": ["cover", "case cover", "stator cover", "guard", "mount", "toy", "model", "gasket", "bolt", "decal"],
        "service_exclude": ["gasket", "seal", "o-ring", "stud", "bolt"],
        "category_fallbacks": ["171107"],  # Engines & Engine Parts
    },
    "transmission_clutch": {
        "include": ["transmission", "gearbox", "clutch basket", "clutch hub", "clutch assembly"],
        "exclude": ["gasket", "cover", "bolt", "spring kit"],
        "service_exclude": ["friction plates", "steel plates", "gasket", "springs"],
        "category_fallbacks": ["171107"],
    },
    "frame_subframe_swingarm": {
        "include": ["frame", "main frame", "subframe", "swingarm"],
        "exclude": ["bolt", "bushing", "pivot bolt", "slider"],
        "service_exclude": [],
        "category_fallbacks": ["35559"],  # Body & Frame
    },
    "front_end_forks_triples": {
        "include": ["front fork", "forks", "fork assembly", "triple tree", "upper triple", "lower triple"],
        "exclude": ["seal", "dust seal", "fork oil", "cap kit", "wrap"],
        "service_exclude": ["seal", "dust seal", "bushing"],
        "category_fallbacks": ["178038", "263032"],  # ✅ Complete Forks, Fork Suspension & Parts
    },
    "rear_shock": {
        "include": ["rear shock", "shock absorber"],
        "exclude": ["rebuild kit", "spring only"],
        "service_exclude": ["seal", "bushing", "rebuild kit"],
        "category_fallbacks": ["178996"],
    },
    "wheels_hubs": {
        "include": ["front wheel", "rear wheel", "rim", "hub"],
        "exclude": ["spoke set", "spokes", "valve stem", "tire only", "tube only"],
        "service_exclude": ["bearings", "spoke", "tube", "valve"],
        "category_fallbacks": ["180035"],  # Wheels, Tires & Parts
    },
    "brakes_core": {
        "include": ["front brake caliper", "rear brake caliper", "master cylinder", "brake rotor", "brake disc"],
        "exclude": ["pad set", "pads", "line kit", "hose", "banjo bolt", "reservoir cap"],
        "service_exclude": ["pads", "line", "hose", "banjo"],
        "category_fallbacks": ["49790"],   # Brakes & Brake Parts
    },
    "controls_bars_rearsets": {
        "include": ["clip ons", "clip-ons", "handlebar", "rearsets", "rear sets", "foot pegs", "footpegs", "throttle tube", "switchgear", "left switch", "right switch"],
        "exclude": ["grip", "grips only", "bar end only", "peg slider only"],
        "service_exclude": [],
        "category_fallbacks": ["35558","178994"],  # Controls, Handlebars/Levers/Footpegs (varies)
    },
    "exhaust_system": {
        "include": ["exhaust", "header", "mid pipe", "muffler", "silencer", "catalytic converter"],
        "exclude": ["heat shield", "gasket", "spring kit", "hanger", "wrap"],
        "service_exclude": ["gasket", "spring", "wrap"],
        "category_fallbacks": ["180027"],  # Exhaust & Emission Systems
    },
    "intake_airbox": {
        "include": ["airbox", "air box", "intake snorkel"],
        "exclude": ["filter only", "filter"],
        "service_exclude": ["filter"],
        "category_fallbacks": ["33590","35578"],  # Air Intake / Body subcats (fallbacks)
    },
    "fuel_system": {
        "include": ["fuel tank", "gas tank", "fuel pump", "injector", "injectors", "throttle body", "throttle bodies", "carburetor", "carb"],
        "exclude": ["gas cap only", "seal kit", "o-ring", "gasket", "sticker"],
        "service_exclude": ["gasket", "o-ring", "seal", "filter"],
        "category_fallbacks": ["33550","33573","182175"],  # Tanks / Fuel Delivery / Carbs (fallbacks)
    },
    "cooling_system": {
        "include": ["radiator", "cooling fan", "radiator fan", "thermostat"],
        "exclude": ["cap only", "hose clamp", "coolant"],
        "service_exclude": ["hose", "clamp"],
        "category_fallbacks": ["33556"],
    },
    "electrical_major": {
        "include": ["ECU", "ECM", "CDI", "igniter", "stator", "regulator rectifier", "rectifier", "wiring harness", "main harness"],
        "exclude": ["connector kit", "plug only", "relay only", "fuse"],
        "service_exclude": ["relay", "fuse", "connector"],
        "category_fallbacks": ["179853"],  # Electrical & Ignition
    },
    "lighting": {
        "include": ["headlight", "head lamp", "taillight", "tail light", "turn signal", "indicator"],
        "exclude": ["bulb only", "lens only", "sticker", "smoked film"],
        "service_exclude": ["bulb", "lens"],
        "category_fallbacks": ["35574","169234"],  # Lighting subcats (fallbacks)
    },
    "body_panels_fairings": {
        "include": ["fairing", "side panel", "cowl", "tail section", "front fender", "rear fender", "nose fairing", "upper fairing", "lower fairing", "belly pan", "tank cover", "fairing stay"],
        "exclude": ["bolt kit", "fasteners", "sticker", "decal", "wrap"],
        "service_exclude": ["bolt", "fastener", "decal", "sticker"],
        "category_fallbacks": ["35559"],  # Body & Frame
    },
    "seat_seat_cowl": {
        "include": ["seat", "rider seat", "passenger seat", "pillion", "seat cowl"],
        "exclude": ["seat cover only"],
        "service_exclude": ["cover"],
        "category_fallbacks": ["35560","179748"],
    },
    "instruments_cluster": {
        "include": ["instrument cluster", "gauge cluster", "speedometer", "tachometer", "dash", "meter"],
        "exclude": ["sticker", "faceplate only"],
        "service_exclude": ["sticker", "faceplate"],
        "category_fallbacks": ["35577","35578"],
    },
    "stands_kickstands": {
        "include": ["kickstand", "side stand", "center stand", "rear stand"],
        "exclude": ["paddock stand generic"],  # keep OE bike-specific
        "service_exclude": [],
        "category_fallbacks": ["35559","180950"],
    },
}

# ---------- UTILITIES ----------
def normalize_text(s: str) -> str:
    return (s or "").lower()


def build_query(includes, excludes, phrase=False):
    inc = []
    for k in includes:
        k = (k or "").strip()
        if not k:
            continue
        if phrase:
            inc.append(f'"{k}"')
        else:
            inc.append(k)
            if k.endswith(("fork","caliper","rotor","wheel","pipe","snorkel")):
                inc.append(k + "s")
    exc = []
    for k in excludes:
        k = (k or "").strip()
        if not k:
            continue
        exc.append(f'-"{k}"' if " " in k else f'-{k}')
    inc = list(dict.fromkeys(inc))
    return inc, " ".join(exc)



def suggest_category_id(keyword: str, top=3) -> list[str]:
    try:
        params = {"q": keyword}
        r = requests.get(TAXONOMY_SUGGEST_URL, headers=_headers(), params=params, timeout=20)
        if r.status_code >= 400:
            return []
        data = r.json()
        out = []
        for s in (data.get("categorySuggestions") or []):
            cat = s.get("category", {})
            anc = " ".join(a.get("categoryName","").lower() for a in s.get("categoryTreeNodeAncestors", []))
            # prefer motorcycle parts nodes
            if "motorcycle" in anc:
                out.append(cat.get("categoryId"))
        # fallback to any suggestions if none mention "motorcycle"
        if not out:
            out = [s.get("category", {}).get("categoryId") for s in (data.get("categorySuggestions") or [])]
        # unique, keep order
        u, seen = [], set()
        for c in out:
            if c and c not in seen:
                u.append(c); seen.add(c)
        return u[:top]
    except Exception:
        return []

def suggest_category_ids(keyword: str, top=3) -> list[str]:
    try:
        r = requests.get(TAXONOMY_SUGGEST_URL, headers=_headers(), params={"q": keyword}, timeout=20)
        if r.status_code >= 400:
            return []
        data = r.json()
        cands = []
        for s in (data.get("categorySuggestions") or []):
            cat = s.get("category", {})
            anc = " ".join(a.get("categoryName","").lower() for a in s.get("categoryTreeNodeAncestors", []))
            if "motorcycle" in anc:
                cands.append(cat.get("categoryId"))
        if not cands:
            cands = [s.get("category", {}).get("categoryId") for s in (data.get("categorySuggestions") or [])]
        out, seen = [], set()
        for c in cands:
            if c and c not in seen:
                out.append(c); seen.add(c)
        return out[:top]
    except Exception:
        return []

def _bike_aliases(make: str, model: str) -> list[str]:
    base = [model, model.replace("-", " "), model.replace("-", "")]
    more = {
        ("Yamaha","YZF-R6"): ["R6"],
        ("Yamaha","YZF-R1"): ["R1"],
        ("Kawasaki","ZX-6R"): ["ZX6R","Ninja 636"],
        ("Suzuki","GSX-R600"): ["GSXR 600","GSXR600"],
        ("Suzuki","GSX-R750"): ["GSXR 750","GSXR750"],
        ("Suzuki","GSX-R1000"): ["GSXR 1000","GSXR1000"],
        ("Yamaha","MT-07"): ["FZ-07","FZ07"],
        ("Yamaha","MT-09"): ["FZ-09","FZ09"],
        ("Honda","CBR600RR"): ["CBR 600 RR"],
        ("Honda","CBR1000RR"): ["CBR 1000 RR"],
        ("BMW","S1000RR"): ["S 1000 RR"],
    }.get((make, model), [])
    seen, out = set(), []
    for t in base + more:
        if t and t not in seen:
            out.append(t); seen.add(t)
    return out[:3]


def search_items(category_id, y, make, model, include_kw, exclude_q_tail,
                 conditions=("USED",), limit=200, pages=1, sort="newlyListed",
                 search_in_description=True, use_autocorrect=True, condition_ids=None):
    base_q = include_kw if not exclude_q_tail else f"{include_kw} {exclude_q_tail}"

    def fetch_one(model_text: str, use_fitment: bool, keyword_alias=False):
        params = {
            "q": base_q,
            "category_ids": str(category_id),
            "fieldgroups": "EXTENDED,CONDITION_REFINEMENTS",
            "limit": str(limit),
            "sort": sort,
        }
        if use_autocorrect:
            params["auto_correct"] = "KEYWORD"

        # Build filters
        parts = []
        flt = _build_browse_filter(conditions=list(conditions) if conditions else None, price=None)
        if flt: parts.append(flt)
        if search_in_description:
            parts.append("searchInDescription:true")
        if condition_ids:
            parts.append(f"conditionIds:{{{'|'.join(map(str, condition_ids))}}}")
        if parts:
            params["filter"] = ",".join(parts)

        # Fitment or keyword alias fallback
        if use_fitment:
            params["compatibility_filter"] = f"Year:{y};Make:{make};Model:{model_text}"
        elif keyword_alias:
            aliases = _bike_aliases(make, model)
            alias_or = "(" + ",".join(aliases) + ")"
            params["q"] = f'{base_q} "{y} {make}" {alias_or}'
        else:
            params.pop("compatibility_filter", None)

        items, offset = [], 0
        for _ in range(pages):
            p = dict(params); p["offset"] = str(offset)
            r = requests.get(BROWSE_SEARCH_URL, headers=_headers(), params=p, timeout=30)
            if r.status_code == 400 and "filter" in p:
                p2 = dict(p); p2.pop("filter", None)
                r = requests.get(BROWSE_SEARCH_URL, headers=_headers(), params=p2, timeout=30)
            r.raise_for_status()
            j = r.json()
            batch = j.get("itemSummaries", []) or []
            items.extend(batch)
            if len(batch) < limit:
                break
            offset += limit
        return items

    # 1) Fitment with exact model
    items = fetch_one(model, use_fitment=True)

    # 2) If empty, fitment with model variants
    if not items:
        for mv in _model_variants(model):
            if mv == model: continue
            items = fetch_one(mv, use_fitment=True)
            if items: break

    # 3) If still empty, keyword fallback using bike aliases (no fitment)
    if not items:
        items = fetch_one(model, use_fitment=False, keyword_alias=True)

    return items



def items_to_frame(items: list[dict]) -> pd.DataFrame:
    rows = []
    for it in items:
        price_obj = it.get("price") or it.get("currentBidPrice") or {}
        price = price_obj.get("value")
        ship = None
        if it.get("shippingOptions"):
            ship = it["shippingOptions"][0].get("shippingCost", {}).get("value")
        loc  = it.get("itemLocation") or {}
        rows.append({
            "itemId": it.get("itemId"),
            "title": it.get("title"),
            "price": float(price) if price else None,
            "ship": float(ship) if ship else 0.0,
            "total_price": (float(price) if price else 0.0) + (float(ship) if ship else 0.0),
            "condition": it.get("condition"),
            "seller": (it.get("seller") or {}).get("username"),
            "seller_city": loc.get("city"),
            "seller_state": loc.get("stateOrProvince"),
            "itemCreationDate": it.get("itemCreationDate"),
            "itemEndDate": it.get("itemEndDate"),
            "url": it.get("itemWebUrl"),
            "categoryId": it.get("categoryId"),
        })
    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.drop_duplicates(subset=["itemId"])
    return df

def summarize(df: pd.DataFrame) -> dict:
    if df is None or df.empty:
        return {"count": 0}
    dfp = df[df["total_price"].notna() & (df["total_price"] > 0)].copy()
    if dfp.empty:
        return {"count": 0}
    # Listing age
    ages = None
    if dfp["itemCreationDate"].notna().any():
        now = pd.Timestamp.utcnow()
        ages = (now - pd.to_datetime(dfp["itemCreationDate"], errors="coerce", utc=True)).dt.days
    def q(x, val): return float(x.quantile(val)) if not x.empty else None
    out = {
        "count": int(dfp.shape[0]),
        "min": float(dfp["total_price"].min()),
        "p25": q(dfp["total_price"], 0.25),
        "median": q(dfp["total_price"], 0.50),
        "p75": q(dfp["total_price"], 0.75),
        "max": float(dfp["total_price"].max()),
        "median_listing_age_days": float(ages.median()) if ages is not None and ages.notna().any() else None,
    }
    # Condition shares
    cond_counts = dfp["condition"].value_counts(dropna=True).to_dict()
    out["condition_mix"] = {str(k): int(v) for k,v in cond_counts.items()}
    # Seller location hotspots (state/city)
    state_counts = dfp["seller_state"].fillna("N/A").value_counts().head(10).to_dict()
    city_counts  = dfp["seller_city"].fillna("N/A").value_counts().head(10).to_dict()
    out["seller_state_top10"] = state_counts
    out["seller_city_top10"]  = city_counts
    return out

def filter_out_titles(df: pd.DataFrame, negatives: list[str]) -> pd.DataFrame:
    if df.empty or not negatives:
        return df
    pat = re.compile("|".join([re.escape(n.lower()) for n in negatives if n]), re.IGNORECASE)
    return df[~df["title"].fillna("").str.lower().str.contains(pat)]

def value_components(year: int, make: str, model: str,
                     components: list[str] | None = None,
                     conditions=("USED",), per_kw_pages=1, limit_per_page=200,
                     exclude_service_parts=True, sort="newlyListed",
                     max_workers=8) -> tuple[float, dict]:
    """
    Returns (sum_of_parts_using_medians, {component: {"stats":..., "df": DataFrame}})
    """
    if components is None:
        components = list(COMPONENTS.keys())

    results = {}

    def work_one(comp_key: str):
        cfg = COMPONENTS[comp_key]
        includes = cfg["include"]
        excludes = list(cfg.get("exclude", []))
        if exclude_service_parts:
            excludes += cfg.get("service_exclude", [])
        inc_terms, exc_tail = build_query(includes, excludes)

        frames = []

        for term in inc_terms:
            # For each include keyword, prefer our curated category map, then taxonomy, then fallbacks
            tried = set()

            # 1) curated map
            cat_id = COMPONENT_TO_CATEGORY.get(term.strip('"').lower())
            if cat_id:
                tried.add(str(cat_id))
                ...

            # 2) taxonomy top suggestions
            for cand in suggest_category_ids(term, top=3):
                if str(cand) in tried: 
                    continue
                tried.add(str(cand))
                try:
                    items = search_items(cand, year, make, model, term, exc_tail,
                                        conditions=conditions, pages=per_kw_pages, limit=limit_per_page, sort=sort)
                    if items:
                        frames.append(items_to_frame(items))
                except requests.HTTPError:
                    pass

            # 3) component-specific fallbacks
            for fb in cfg.get("category_fallbacks", []):
                if str(fb) in tried:
                    continue

        df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        # Title-based filtering
        df = filter_out_titles(df, cfg.get("exclude", []))
        if exclude_service_parts:
            df = filter_out_titles(df, cfg.get("service_exclude", []))
        stats = summarize(df) if not df.empty else {"count": 0}
        return comp_key, {"stats": stats, "df": df}


    # fan out
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(work_one, ck) for ck in components]
        for f in as_completed(futs):
            comp_key, res = f.result()
            results[comp_key] = res

    sop = sum((res["stats"].get("median") or 0.0) for res in results.values())
    return sop, results

def format_bike_key(year:int, make:str, model:str):
    return f"{year}:{make}:{model}"

# Optional calibration hook: set a dict like {"engine_assembly": 0.9, "exhaust_system": 0.85}
def apply_calibration(results: dict, calibration: dict[str, float]) -> tuple[float, dict]:
    adj_results = {}
    for comp, res in results.items():
        s = dict(res["stats"])
        factor = calibration.get(comp, 1.0)
        if s.get("median") is not None:
            s["median_calibrated"] = round(s["median"] * factor, 2)
        adj_results[comp] = {"stats": s, "df": res["df"]}
    sop = sum((v["stats"].get("median_calibrated") or v["stats"].get("median") or 0.0) for v in adj_results.values())
    return sop, adj_results
