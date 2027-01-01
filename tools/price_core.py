"""Shared parsing and statistics for the Hong Kong price-comparison site.

Data source: Consumer Council Online Price Watch via DATA.GOV.HK.
No retailer website is scraped by this project.
"""
from __future__ import annotations

import csv
import io
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

SOURCE_URL = "https://online-price-watch.consumer.org.hk/opw/opendata/pricewatch_zh-Hant.csv"
STORES = {
    "PARKNSHOP": "百佳",
    "WELLCOME": "惠康",
    "JASONS": "Market Place",
    "AEON": "AEON",
    "CITYSUPER": "city'super",
    "WATSONS": "屈臣氏",
    "MANNINGS": "萬寧",
    "LUNGFUNG": "龍豐",
    "DCHFOOD": "大昌食品",
    "SASA": "莎莎",
}
STORE_ORDER = list(STORES)

_FULLWIDTH = str.maketrans("０１２３４５６７８９．，（）", "0123456789.,()")
_CN_NUM = {"一": 1, "兩": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def normalize(text: str) -> str:
    return (text or "").translate(_FULLWIDTH).strip()


def cn_num(text: str) -> float | None:
    text = normalize(text)
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    if text in _CN_NUM:
        return float(_CN_NUM[text])
    if text.startswith("十") and len(text) == 2:
        return float(10 + _CN_NUM.get(text[1], 0))
    if text.endswith("十") and len(text) == 2:
        return float(_CN_NUM.get(text[0], 0) * 10)
    return None


@dataclass(frozen=True)
class Unit:
    quantity: float          # in base unit (g, ml, or one counted item)
    family: str              # g / ml / 片 / 隻 / 卷 / ...
    label: str               # display denominator, e.g. 每100克

    @property
    def divisor(self) -> float:
        return 100.0 if self.family in {"g", "ml"} else 1.0

    def unit_price(self, price: float) -> float:
        return price / self.quantity * self.divisor


_UNIT_FACTORS = {
    "公斤": ("g", 1000.0), "千克": ("g", 1000.0), "kg": ("g", 1000.0),
    "克": ("g", 1.0), "g": ("g", 1.0), "磅": ("g", 453.59237),
    "斤": ("g", 604.8), "安士": ("g", 28.3495),
    "公升": ("ml", 1000.0), "升": ("ml", 1000.0), "l": ("ml", 1000.0),
    "毫升": ("ml", 1.0), "ml": ("ml", 1.0),
}
_COUNT_UNITS = ["片", "隻", "個", "粒", "卷", "支", "包", "罐", "樽", "條", "對", "套", "盒", "袋", "塊", "枚", "張", "筒", "杯"]
_UNIT_RE = re.compile(
    r"(?P<qty>\d+(?:\.\d+)?)\s*(?P<unit>公斤|千克|kg|克|g|磅|斤|安士|公升|毫升|ml|升|l|"
    + "|".join(_COUNT_UNITS) + r")(?P<mult>\s*[x×]\s*(?P<n>\d+(?:\.\d+)?))?",
    re.I,
)


def parse_unit(name: str) -> Unit | None:
    """Parse pack size from a product name.

    Handles '330毫升 x 8' (multiply) and '175克 (35克 x 5)' (total first,
    do not multiply again). Returns None rather than guessing.
    """
    text = normalize(name).replace("Ｘ", "x").replace("×", "x")
    matches = list(_UNIT_RE.finditer(text))
    if not matches:
        return None
    # A total followed by a parenthetical breakdown: trust the total.
    first = matches[0]
    if "(" in text[first.end():first.end() + 3] and len(matches) > 1:
        chosen = first
        multiplier = 1.0
    else:
        # Prefer a measured unit over a count when both appear (e.g. 500毫升 x 6支裝
        # is ambiguous; the explicit xN on the measured unit wins).
        measured = [m for m in matches if m.group("unit").lower() in _UNIT_FACTORS]
        chosen = measured[0] if measured else first
        multiplier = float(chosen.group("n")) if chosen.group("n") else 1.0
        # '6片裝' style counts have no xN; quantity itself is the count.
    qty = float(chosen.group("qty")) * multiplier
    raw_unit = chosen.group("unit").lower()
    if qty <= 0:
        return None
    if raw_unit in _UNIT_FACTORS:
        family, factor = _UNIT_FACTORS[raw_unit]
        label = "每100克" if family == "g" else "每100毫升"
        return Unit(qty * factor, family, label)
    return Unit(qty, raw_unit, f"每{raw_unit}")


def parse_promo(price: float, promo: str) -> tuple[float | None, str]:
    """Return (effective per-item price, condition label).

    Cross-product offers (任揀/指定產品) return None: they must not be
    presented as a single-item price.
    """
    text = normalize(promo)
    if not text:
        return None, ""
    if any(k in text for k in ("任揀", "指定產品", "指定貨品", "換購", "贈品", "送贈品")):
        return None, text
    num = r"(\d+(?:\.\d+)?|[一兩二三四五六七八九十])"
    m = re.search(rf"買\s*{num}\s*件\s*(?:只需|只須)?\s*\$?\s*(\d+(?:\.\d+)?)", text)
    if m and cn_num(m.group(1)):
        return float(m.group(2)) / cn_num(m.group(1)), text
    m = re.search(rf"買\s*{num}\s*件\s*慳\s*\$?\s*(\d+(?:\.\d+)?)", text)
    if m and cn_num(m.group(1)):
        n = cn_num(m.group(1))
        return (n * price - float(m.group(2))) / n, text
    # 買N件送M件 / 買N送M (the 件 after the first number is common in source data)
    m = re.search(rf"買\s*{num}\s*件?\s*送\s*{num}\s*件?", text)
    if m and cn_num(m.group(1)) and cn_num(m.group(2)):
        n, free = cn_num(m.group(1)), cn_num(m.group(2))
        return price * n / (n + free), text
    if "第2件半價" in text or "第二件半價" in text:
        return price * 0.75, text
    m = re.search(r"第[2二]件\s*(\d+(?:\.\d+)?)\s*折", text)
    if m:
        return price * (1 + float(m.group(1)) / 10) / 2, text
    # 第二件50%折扣 = second item at half price; average per item is 75%.
    m = re.search(r"第[2二]件\s*(\d+(?:\.\d+)?)\s*%\s*折扣", text)
    if m and 0 < float(m.group(1)) < 100:
        return price * (1 + (100 - float(m.group(1))) / 100) / 2, text
    # +$1多1件 / 買第2件$1: pay list price plus a fixed amount for two items.
    m = re.search(r"\+\s*\$\s*(\d+(?:\.\d+)?)\s*多\s*1\s*件", text)
    if m:
        return (price + float(m.group(1))) / 2, text
    m = re.search(r"買第[2二]件\s*\$\s*(\d+(?:\.\d+)?)", text)
    if m:
        return (price + float(m.group(1))) / 2, text
    # Plain bundle price at the start, e.g. 6件$52.90 (cross-product 任揀
    # offers were already returned above and never reach here).
    m = re.match(rf"^{num}\s*件\s*\$\s*(\d+(?:\.\d+)?)$", text)
    if m and cn_num(m.group(1)):
        return float(m.group(2)) / cn_num(m.group(1)), text
    m = re.search(r"buy\s*(\d+)\s*to\s*save\s*\$\s*(\d+(?:\.\d+)?)", text, re.I)
    if m and int(m.group(1)) > 0:
        n = int(m.group(1))
        return (n * price - float(m.group(2))) / n, text
    m = re.search(rf"買\s*{num}\s*件或以上\s*(\d+(?:\.\d+)?)\s*%\s*off", text, re.I)
    if m and 0 < float(m.group(2)) < 100:
        return price * (1 - float(m.group(2)) / 100), text
    m = re.search(rf"{num}\s*件\s*(?:享)?\s*(\d+(?:\.\d+)?)\s*折", text)
    if m:
        return price * float(m.group(2)) / 10, text
    m = re.search(r"(\d+(?:\.\d+)?)\s*折", text)
    if m and float(m.group(1)) < 10:
        return price * float(m.group(1)) / 10, text
    return None, text


def load_rows(path: Path) -> list[dict]:
    text = Path(path).read_bytes().decode("utf-8-sig")
    rows = []
    for raw in csv.DictReader(io.StringIO(text)):
        price = float(raw["價格"])
        promo = normalize(raw.get("優惠", ""))
        effective, condition = parse_promo(price, promo)
        if effective is not None:
            effective = min(price, round(effective, 4))  # sanity guard
            if effective <= 0:
                effective = None
        unit = parse_unit(raw["貨品名稱"])
        rows.append({
            "cat1": normalize(raw["貨品分類1"]),
            "cat2": normalize(raw["貨品分類2"]),
            "cat3": normalize(raw["貨品分類3"]),
            "id": normalize(raw["貨品編號"]),
            "brand": normalize(raw["品牌"]),
            "name": normalize(raw["貨品名稱"]),
            "store": normalize(raw["超市代號"]),
            "store_name": STORES.get(normalize(raw["超市代號"]), normalize(raw["超市代號"])),
            "price": price,
            "promo": promo,
            "effective": effective,
            "promo_condition": condition,
            "unit": unit,
            "unit_price": unit.unit_price(price) if unit else None,
            "effective_unit_price": unit.unit_price(effective) if unit and effective else None,
        })
    return rows


def group_products(rows: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        grouped[row["id"]].append(row)
    return dict(grouped)


def median(values) -> float | None:
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def store_stats(rows: list[dict], stores: list[str] | None = None) -> list[dict]:
    """Coverage, cheapest-win share and a like-for-like price index per store.

    Price index: for products sold in >=2 stores, median(price / product
    median price). 100 = typical; below 100 = cheaper on like-for-like items.
    """
    grouped = group_products(rows)
    comparable = {pid: rs for pid, rs in grouped.items() if len(rs) >= 2}
    stats = {}
    for code in (stores or STORE_ORDER):
        own = [r for r in rows if r["store"] == code]
        if not own:
            continue
        wins = ties = contests = 0
        ratios = []
        for rs in comparable.values():
            mine = [r for r in rs if r["store"] == code]
            if not mine:
                continue
            contests += 1
            best = min(r["price"] for r in rs)
            winners = [r for r in rs if r["price"] == best]
            if mine[0]["price"] == best:
                if len(winners) == 1:
                    wins += 1
                else:
                    ties += 1
            ratios.append(mine[0]["price"] / statistics.median([r["price"] for r in rs]))
        stats[code] = {
            "code": code,
            "name": STORES.get(code, code),
            "rows": len(own),
            "products": len({r["id"] for r in own}),
            "promos": sum(1 for r in own if r["promo"]),
            "promo_share": sum(1 for r in own if r["promo"]) / len(own),
            "contests": contests,
            "wins": wins,
            "ties": ties,
            "win_share": (wins + ties / 2) / contests if contests else 0,
            "price_index": (statistics.median(ratios) * 100) if ratios else None,
        }
    return sorted(stats.values(), key=lambda s: (s["price_index"] is None, s["price_index"] or 999))


def category_summary(rows: list[dict]) -> dict:
    grouped = group_products(rows)
    comparable = {pid: rs for pid, rs in grouped.items() if len(rs) >= 2}
    spreads = []
    for rs in comparable.values():
        prices = [r["price"] for r in rs]
        if min(prices) > 0:
            spreads.append((max(prices) - min(prices)) / min(prices))
    units = Counter(r["unit"].family for r in rows if r["unit"])
    dominant = units.most_common(1)[0][0] if units else None
    unit_rows = sorted(
        [r for r in rows if r["unit"] and r["unit"].family == dominant],
        key=lambda r: r["unit_price"],
    )
    return {
        "rows": len(rows),
        "products": len(grouped),
        "stores": sorted({r["store"] for r in rows}, key=STORE_ORDER.index),
        "comparable": len(comparable),
        "median_spread": median(spreads),
        "promos": sum(1 for r in rows if r["promo"]),
        "dominant_unit": dominant,
        "unit_label": unit_rows[0]["unit"].label if unit_rows else "",
        "cheapest_unit": unit_rows[:15],
        "store_stats": store_stats(rows),
    }


def duel(rows: list[dict], a: str, b: str) -> dict:
    grouped = group_products(rows)
    common = []
    for rs in grouped.values():
        by_store = {r["store"]: r for r in rs}
        if a in by_store and b in by_store:
            common.append((by_store[a], by_store[b]))
    a_wins = sum(1 for x, y in common if x["price"] < y["price"])
    b_wins = sum(1 for x, y in common if y["price"] < x["price"])
    ties = len(common) - a_wins - b_wins
    diffs = [(x["price"] - y["price"]) / y["price"] for x, y in common if y["price"]]
    by_cat: dict[str, list] = defaultdict(list)
    for x, y in common:
        by_cat[x["cat1"]].append((x, y))
    cat_rows = []
    for cat, pairs in sorted(by_cat.items(), key=lambda kv: -len(kv[1])):
        cat_rows.append({
            "cat": cat,
            "n": len(pairs),
            "a_wins": sum(1 for x, y in pairs if x["price"] < y["price"]),
            "b_wins": sum(1 for x, y in pairs if y["price"] < x["price"]),
            "ties": sum(1 for x, y in pairs if x["price"] == y["price"]),
            "median_diff": median([(x["price"] - y["price"]) / y["price"] for x, y in pairs]),
        })
    biggest = sorted(common, key=lambda p: abs(p[0]["price"] - p[1]["price"]) / max(p[0]["price"], p[1]["price"]), reverse=True)[:12]
    return {
        "a": a, "b": b, "common": len(common), "a_wins": a_wins, "b_wins": b_wins,
        "ties": ties, "median_diff": median(diffs), "categories": cat_rows,
        "biggest": biggest, "pairs": common,
    }


def fixed_basket(rows: list[dict], stores: list[str], size: int = 24) -> dict:
    """Deterministic spread of products carried by every listed store."""
    grouped = group_products(rows)
    common = []
    for rs in grouped.values():
        by_store = {r["store"]: r for r in rs}
        if all(s in by_store for s in stores):
            med = statistics.median([by_store[s]["price"] for s in stores])
            if 5 <= med <= 90:
                common.append((rs[0]["cat1"], med, rs[0]["id"], by_store))
    by_cat: dict[str, list] = defaultdict(list)
    for item in sorted(common, key=lambda x: (x[0], x[1], x[2])):
        by_cat[item[0]].append(item)
    picked, round_no = [], 0
    cats = sorted(by_cat, key=lambda c: -len(by_cat[c]))
    while len(picked) < size and any(round_no < len(by_cat[c]) for c in cats):
        for cat in cats:
            if round_no < len(by_cat[cat]) and len(picked) < size:
                # stride through the category for price variety
                idx = min(len(by_cat[cat]) - 1, round_no * max(1, len(by_cat[cat]) // 4))
                candidate = by_cat[cat][idx]
                if candidate not in picked:
                    picked.append(candidate)
        round_no += 1
    totals = {s: sum(item[3][s]["price"] for item in picked) for s in stores}
    split_total = sum(min(item[3][s]["price"] for s in stores) for item in picked)
    return {"items": picked, "totals": totals, "split_total": split_total, "stores": stores}
