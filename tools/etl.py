#!/usr/bin/env python3
"""每日 ETL：邊間平 BinGanPing 數據 repo。

下載消費者委員會「格價資訊通」開放數據 CSV（經 DATA.GOV.HK），
QA 閘門通過先覆蓋 JSON；失敗保留舊版，永唔扮新鮮。
唔會掃描任何零售商網站。

用法：
    python3 tools/etl.py                  # 下載今日數據
    python3 tools/etl.py --input FILE     # 用現有 CSV（測試）
輸出：
    data/raw/YYYY-MM-DD.csv   不可變原始存檔
    data/latest.json          核心聚合（首頁/對決/指數/24件籃/精選6件）
    data/categories.json      18分類代表物品前3平（分類頁/搜索/購物籃）
    data/history-index.json   存檔索引
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from price_core import (  # noqa: E402
    SOURCE_URL, STORES, STORE_ORDER, category_summary, duel, fixed_basket,
    group_products, load_rows, store_stats,
)

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw"
DATA_DIR = ROOT / "data"
SCHEMA_VERSION = 1
SOURCE_LABEL = "消費者委員會「格價資訊通」經 DATA.GOV.HK 取得"

# slug, 標題, 群組, 篩選規格（同網站鎖定路徑一致，唔好改 slug）
CATEGORIES = [
    ("shower-gel", "沐浴露", "個人護理", ("cat3", "沐浴露")),
    ("toothpaste", "牙膏", "個人護理", ("cat3", "牙膏")),
    ("toilet-paper", "廁紙", "家居用品", ("cat3", "衛生紙 / 廁紙")),
    ("shampoo", "洗頭水", "個人護理", ("cat3_contains", "洗髮乳")),
    ("eggs", "雞蛋", "食品飲品", ("cat3", "雞蛋")),
    ("personal-care", "個人護理", "個人護理", ("cat1", "個人護理")),
    ("rice", "包裝白米", "食品飲品", ("cat3", "白米")),
    ("coffee", "即溶咖啡", "食品飲品", ("cat3", "即溶咖啡")),
    ("diapers", "紙尿片", "嬰兒用品", ("cat3", "紙尿片")),
    ("laundry-detergent", "洗衣液", "家居用品", ("cat3", "洗衣液")),
    ("beer", "啤酒", "食品飲品", ("cat2", "啤酒")),
    ("drinks", "飲品", "食品飲品", ("cat1", "飲品")),
    ("snacks", "零食餅乾", "食品飲品", ("cat1", "糖果 / 餅乾 / 小食")),
    ("cleaning", "清潔用品", "家居用品", ("cat2", "清潔用品")),
    ("vitamins", "維他命", "個人護理", ("cat3", "維他命 / 礦物質")),
    ("milk", "牛奶", "食品飲品",
     ("cat3_in", ("低溫冷藏鮮奶/牛奶飲品", "UHT常溫保鮮牛奶/牛奶飲品"))),
    ("cola", "可口可樂", "食品飲品", ("brand", "可口可樂")),
    ("cooking-oil", "食油", "食品飲品", ("cat2", "食用油 / 煮食油")),
]
BASKET_STORES = ["PARKNSHOP", "WELLCOME", "JASONS", "AEON"]


def filter_rows(rows, spec):
    kind, value = spec
    if kind == "cat3_in":
        return [r for r in rows if r["cat3"] in value]
    if kind == "cat3_contains":
        return [r for r in rows if value in r["cat3"]]
    return [r for r in rows if r[kind] == value]


def sorted_stores(rs):
    return sorted(rs, key=lambda r: (r["price"],
                  STORE_ORDER.index(r["store"]) if r["store"] in STORE_ORDER else 99))


def effective_out(r):
    """折實價合理性閘門：唔合理就標待核，唔顯示數字（同網站做法一致）。"""
    eff = r["effective"]
    if eff is None or not r["promo"]:
        return None, False
    if eff <= 0 or eff >= r["price"] or eff / r["price"] < 0.3:
        return None, True
    return round(eff, 2), False


def item_out(rs, category_slug=None, category_title=None):
    ordered = sorted_stores(rs)
    first = ordered[0]
    top3 = []
    for r in ordered[:3]:
        rank = 1 + sum(1 for x in ordered if x["price"] < r["price"])
        eff, pending = effective_out(r)
        top3.append({
            "rank": rank,
            "store_code": r["store"],
            "store": r["store_name"],
            "price": r["price"],
            "unit_price": round(r["unit_price"], 2) if r["unit_price"] else None,
            "unit_label": r["unit"].label if r["unit"] else None,
            "unit_pending": r["unit"] is None,
            "diff_pct_vs_cheapest": round(
                (r["price"] - first["price"]) / first["price"] * 100, 1)
            if first["price"] else None,
            "is_cheapest": r["price"] == first["price"],
            "promo": r["promo"] or None,
            "effective_price": eff,
            "effective_pending": pending,
        })
    tied_cutoff = []
    if len(ordered) > 3:
        cutoff = ordered[2]["price"]
        tied_cutoff = [r["store_name"] for r in ordered[3:] if r["price"] == cutoff]
    return {
        "id": first["id"], "brand": first["brand"], "name": first["name"],
        "category_slug": category_slug, "category_title": category_title,
        "stores_count": len(ordered), "top3": top3,
        "tied_cutoff_stores": tied_cutoff,
        "all_store_prices": {r["store"]: r["price"] for r in ordered},
    }


def select_top_items(cat_rows, limit=12, pin_id=None):
    grouped = group_products(cat_rows)
    comparable = [sorted_stores(rs) for rs in grouped.values() if len(rs) >= 2]
    comparable.sort(key=lambda rs: (
        -len(rs),
        -((rs[-1]["price"] - rs[0]["price"]) / rs[0]["price"] if rs[0]["price"] else 0),
        rs[0]["id"]))
    selected = []
    if pin_id:
        for rs in comparable:
            if rs[0]["id"] == pin_id:
                selected.append(rs)
                break
    brand_counts = Counter(rs[0]["brand"] for rs in selected)
    for rs in comparable:
        if len(selected) >= limit:
            break
        if rs in selected or brand_counts[rs[0]["brand"]] >= 2:
            continue
        selected.append(rs)
        brand_counts[rs[0]["brand"]] += 1
    for rs in comparable:
        if len(selected) >= limit:
            break
        if rs not in selected:
            selected.append(rs)
    return selected[:limit]


def representative_item(items):
    if not items:
        return None
    return max(items, key=lambda rs: (
        len(rs),
        (rs[-1]["price"] - rs[0]["price"]) / rs[0]["price"] if rs[0]["price"] else 0))


def duel_out(rows, a, b):
    d = duel(rows, a, b)
    return {
        "a_code": a, "a": STORES[a], "b_code": b, "b": STORES[b],
        "common": d["common"], "a_wins": d["a_wins"], "b_wins": d["b_wins"],
        "ties": d["ties"],
        "median_diff_pct": round(d["median_diff"] * 100, 1) if d["median_diff"] is not None else None,
        "categories": [{
            "cat": c["cat"], "n": c["n"], "a_wins": c["a_wins"],
            "b_wins": c["b_wins"], "ties": c["ties"],
            "median_diff_pct": round(c["median_diff"] * 100, 1)
            if c["median_diff"] is not None else None,
        } for c in d["categories"]],
    }


def validate(rows, prev_rows):
    problems = []
    if len(rows) < 1000:
        problems.append(f"行數異常低：{len(rows)}")
    if prev_rows and abs(len(rows) - len(prev_rows)) / len(prev_rows) > 0.20:
        problems.append(f"行數偏差超過20%：{len(prev_rows)} -> {len(rows)}")
    keys = Counter((r["id"], r["store"]) for r in rows)
    dupes = [k for k, v in keys.items() if v > 1]
    if dupes:
        problems.append(f"貨品/店舖主鍵重複：{len(dupes)}")
    if any(r["price"] <= 0 for r in rows):
        problems.append("有非正價格")
    missing = set(STORES) - {r["store"] for r in rows}
    if missing:
        problems.append(f"缺店：{sorted(missing)}")
    if prev_rows:
        prev = {(r["id"], r["store"]): r["price"] for r in prev_rows}
        matched = [(prev[k], r["price"]) for r in rows
                   for k in [(r["id"], r["store"])] if k in prev and prev[k] > 0]
        jumps = sum(1 for old, new in matched if abs(new - old) / old > 0.80)
        if matched and jumps / len(matched) > 0.05:
            problems.append(f"單日價格變動>80%嘅比例異常：{jumps}/{len(matched)}")
    return problems


def history_days():
    return sorted(p.stem for p in RAW_DIR.glob("*.csv")
                  if len(p.stem) == 10 and p.stem[4] == "-")


def discount88_events(reference_date):
    """讀 data/discount88-events.json（雷達核實後寫入），分今日/未來/過去30日。

    冇檔/壞檔/壞條目一律跳過，唔好令每日ETL崩。過期事件唔入 today。
    """
    empty = {"today": [], "upcoming": [], "recent_past": []}
    path = DATA_DIR / "discount88-events.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        ref = date.fromisoformat(reference_date)
    except Exception:
        return empty
    if not isinstance(raw, list):
        return empty
    out = {"today": [], "upcoming": [], "recent_past": []}
    for e in raw:
        try:
            start = date.fromisoformat(e["start_date"])
            end = date.fromisoformat(e["end_date"])
            if end < start or e.get("channel") not in ("store", "online", "both"):
                continue
            item = {k: e.get(k) for k in (
                "shop", "shop_name", "start_date", "end_date", "threshold_hkd",
                "channel", "terms", "source_url", "verified_date")}
        except Exception:
            continue
        if start <= ref <= end:
            out["today"].append(item)
        elif start > ref:
            out["upcoming"].append(item)
        elif end >= ref - timedelta(days=30):
            out["recent_past"].append(item)
    for key in out:
        out[key].sort(key=lambda x: (x["start_date"], x["shop"] or ""))
    return out


def build_outputs(rows, observed_date, source_file, sha256):
    grouped = group_products(rows)
    comparable = sum(1 for rs in grouped.values() if len(rs) >= 2)
    meta = {
        "schema_version": SCHEMA_VERSION,
        "observed_date": observed_date,
        "generated_at_hkt": datetime.now(ZoneInfo("Asia/Hong_Kong")).isoformat(timespec="seconds"),
        "source": SOURCE_LABEL,
        "source_url": SOURCE_URL,
        "source_file": source_file,
        "sha256": sha256,
        "rows": len(rows), "products": len(grouped),
        "comparable_products": comparable,
        "promo_rows": sum(1 for r in rows if r["promo"]),
        "note": "網店價可能與門市不同，以店內標價為準；本站非消委會或零售商官方網站。",
    }
    cat_summaries, top_items, categories = {}, {}, []
    for slug, title, group, spec in CATEGORIES:
        cat_rows = filter_rows(rows, spec)
        summary = category_summary(cat_rows)
        cat_summaries[slug] = summary
        cheapest_unit = summary["cheapest_unit"]
        items = select_top_items(
            cat_rows, limit=12,
            pin_id=cheapest_unit[0]["id"] if cheapest_unit else None)
        top_items[slug] = items
        rep = representative_item(items)
        categories.append({
            "slug": slug, "title": title, "group": group,
            "path": f"/category/{slug}/",
            "rows": summary["rows"], "products": summary["products"],
            "comparable": summary["comparable"],
            "median_spread_pct": round(summary["median_spread"] * 100, 1)
            if summary["median_spread"] is not None else None,
            "promos": summary["promos"],
            "store_stats": summary["store_stats"],
            "representative": item_out(rep, slug, title) if rep else None,
            "items": [item_out(rs, slug, title) for rs in items],
        })
    featured, seen = [], set()
    for slug, title, _, _ in sorted(
            CATEGORIES, key=lambda c: -(cat_summaries[c[0]]["median_spread"] or 0)):
        rs = representative_item(top_items[slug])
        if rs and len(rs) >= 3 and rs[0]["id"] not in seen:
            featured.append(item_out(rs, slug, title))
            seen.add(rs[0]["id"])
        if len(featured) >= 6:
            break
    basket = fixed_basket(rows, BASKET_STORES, 24)
    basket_items = []
    for cat1, _med, _pid, by_store in basket["items"]:
        first = next(iter(by_store.values()))
        basket_items.append({
            "id": first["id"], "brand": first["brand"], "name": first["name"],
            "cat1": cat1,
            "prices": {s: by_store[s]["price"] for s in BASKET_STORES},
            "store_names": {s: STORES[s] for s in BASKET_STORES},
        })
    days = history_days()
    if observed_date not in days:
        days = sorted(days + [observed_date])
    personal_rows = filter_rows(rows, ("cat1", "個人護理"))
    latest = dict(meta)
    latest.update({
        "stores": store_stats(rows),
        "store_names": STORES,
        "duels": {
            "parknshop_vs_wellcome": duel_out(rows, "PARKNSHOP", "WELLCOME"),
            "mannings_vs_watsons": duel_out(rows, "MANNINGS", "WATSONS"),
        },
        "personal_care_stores": store_stats(personal_rows),
        "basket24": {
            "stores": BASKET_STORES,
            "store_names": {s: STORES[s] for s in BASKET_STORES},
            "totals": {s: round(basket["totals"][s], 1) for s in BASKET_STORES},
            "split_total": round(basket["split_total"], 1),
            "items": basket_items,
        },
        "featured": featured,
        "discount88_events": discount88_events(max(
            observed_date,
            datetime.now(ZoneInfo("Asia/Hong_Kong")).date().isoformat())),
        "indexes": {
            "history_start": days[0] if days else observed_date,
            "history_days": len(days),
            "discount88": {"needed_days": 28, "ready": len(days) >= 28,
                           "status": "歷史累積中" if len(days) < 28 else "可計算"},
            "true_half_price": {"needed_days": 30, "ready": len(days) >= 30,
                                "status": "歷史累積中" if len(days) < 30 else "可計算"},
        },
    })
    search_items, seen_ids = [], set()
    for cat in categories:
        for item in cat["items"]:
            if item["id"] not in seen_ids:
                seen_ids.add(item["id"])
                search_items.append(item)
    categories_doc = dict(meta)
    categories_doc.update({"categories": categories, "search_items": search_items})
    return latest, categories_doc


def download():
    request = urllib.request.Request(
        SOURCE_URL,
        headers={"User-Agent": "BinGanPing/1.0 (price comparison; source attribution on site)"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="現有 CSV，唔下載（測試用）")
    parser.add_argument("--date", help="觀察日期 YYYY-MM-DD（預設今日香港時間）")
    args = parser.parse_args()
    today = args.date or datetime.now(ZoneInfo("Asia/Hong_Kong")).date().isoformat()
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = args.input.read_bytes() if args.input else download()
    sha256 = hashlib.sha256(payload).hexdigest()
    raw_path = RAW_DIR / f"{today}.csv"
    if raw_path.exists() and hashlib.sha256(raw_path.read_bytes()).hexdigest() != sha256:
        raw_path = RAW_DIR / f"{today}-{sha256[:8]}.csv"
        print(f"警告：同日存檔內容唔同，另存 {raw_path.name}", file=sys.stderr)
    if not raw_path.exists():
        raw_path.write_bytes(payload)
    rows = load_rows(raw_path)
    prev_files = [p for p in sorted(RAW_DIR.glob("*.csv")) if p.name < f"{today}.csv"]
    prev_rows = load_rows(prev_files[-1]) if prev_files else None
    problems = validate(rows, prev_rows)
    for problem in problems:
        print(f"QA: {problem}", file=sys.stderr)
    if problems:
        print("ETL 中止：QA 閘門唔過，舊 JSON 保留不變。", file=sys.stderr)
        return 1
    latest, categories_doc = build_outputs(rows, today, raw_path.name, sha256)
    for name, doc in (("latest.json", latest), ("categories.json", categories_doc)):
        (DATA_DIR / name).write_text(
            json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    history = []
    for day in history_days():
        path = RAW_DIR / f"{day}.csv"
        history.append({"observed_date": day, "file": path.name,
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    (DATA_DIR / "history-index.json").write_text(
        json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"ETL ok: {today} rows={latest['rows']} products={latest['products']} "
          f"comparable={latest['comparable_products']} archive={raw_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
