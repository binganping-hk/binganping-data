# 邊間平 BinGanPing 數據

[binganping.com](https://binganping.com) 嘅每日價格數據。GitHub Actions 每日香港時間約 12:30 下載消費者委員會「格價資訊通」開放數據（經 DATA.GOV.HK），QA 檢查通過先更新 JSON；失敗保留舊版並老實顯示日期。

## 數據檔

- `data/latest.json` — 核心聚合：九店價格指數/勝率、對決、個人護理指數、24件買餸籃、精選6件、指數歷史狀態
- `data/categories.json` — 18分類代表物品前3平店、單位價、優惠折實（唔合理標待核）、搜索物品清單
- `data/history-index.json` — 每日原始 CSV 存檔索引
- `data/raw/YYYY-MM-DD.csv` — 不可變原始存檔（88折/真半價指數歷史靠佢累積）

經 GitHub Pages 公開：`https://bingaping.github.io/bingaping-data/data/latest.json`

## 來源同聲明

價格數據來源：消費者委員會「格價資訊通」，經 DATA.GOV.HK 取得。本站與消委會及各零售商無關，亦不代表其背書。所示為觀察日網店價，可能與門市不同，最終以店內標價為準。唔會掃描任何零售商網站。

## 手動跑

```bash
python3 tools/etl.py                 # 下載今日數據
python3 tools/etl.py --input FILE    # 用現有 CSV 測試
```
