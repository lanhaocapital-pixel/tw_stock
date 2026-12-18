"""台股強勢股篩選 (GitHub Actions 版): 結果寫入 results.md / results.csv
- results.md 每次執行會把新結果插在最上面，保留舊紀錄
- 會和上一次入選名單比對，列出「上次入選、這次淘汰」的股票與淘汰原因
"""
import os
import re
import json
import math
NEW_HIGH_DAYS = int(os.getenv("NEW_HIGH_DAYS", 20))
BULL_DAYS = int(os.getenv("BULL_DAYS", 3))
MIN_LOTS = int(os.getenv("MIN_LOTS", 1000))
MIN_MCAP = float(os.getenv("MIN_MCAP", 0))  # 市值下限(億元)，0 = 不限制
GAIN_RATIO = float(os.getenv("GAIN_RATIO", 120))  # 今日價 >= 多頭排列第一天收盤價的 N%，0 = 不限制
ATR_N = int(os.getenv("ATR_N", 14))   # ATR 天數 (真實波幅的簡單平均)

import time
from collections import Counter
from io import StringIO
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timezone, timedelta, time as dtime

BATCH = 100
TW_NOW = datetime.now(timezone(timedelta(hours=8)))  # 台灣現在時間
T0 = time.time()
HEADERS = {"User-Agent": "Mozilla/5.0"}
stats = Counter()   # 記錄每個條件刷掉幾檔
market_stats = Counter()   # 全市場統計: 掃描檔數 / 5天內創52週新高 / 新低 (每檔只算一次)
reasons = {}        # ticker -> 淘汰原因 (含實際數字)
TITLE = "# 台股強勢股篩選結果"
STATE = "last_selected.json"   # 依日期記錄入選名單, 用來和前一天比對


def load_state():
    """{日期: {ticker: [代號, 名稱]}}, 每天保留最後一次執行的入選名單"""
    try:
        raw = json.load(open(STATE, encoding="utf-8"))
    except Exception:
        return {}
    if raw and all(isinstance(v, list) for v in raw.values()):   # 舊格式 {ticker: [代號, 名稱]}
        return {"0000-00-00": raw}
    return raw


def append_csv(res, stamp, path="results.csv"):
    """新結果放最上面, 舊資料全部保留"""
    new = res.copy()
    new.insert(0, "更新時間", stamp)
    if os.path.exists(path):
        try:
            old = pd.read_csv(path, encoding="utf-8-sig", dtype={"代號": str})
            new = pd.concat([new, old], ignore_index=True)
        except Exception as e:
            print(f"  ⚠ 舊的 {path} 讀取失敗 ({e}), 已改名備份, 從新檔開始", flush=True)
            os.replace(path, path + ".bak")
    new.to_csv(path, index=False, encoding="utf-8-sig")


def reject(tk, key, detail):
    stats[key] += 1
    reasons[tk] = f"{key}：{detail}"
    return None


# ===== 處置股 (上市 TWSE / 上櫃 TPEx) =====
DISP = {}   # 代號 -> {"round": "第2次", "period": "11/06~11/19", ...}
_DATE_RE = re.compile(r"(\d{2,4})\s*[/\-.年]\s*(\d{1,2})\s*[/\-.月]\s*(\d{1,2})")
_ROUND_RE = re.compile(r"第\s*([一二三四五六七八九十0-9]+)\s*次\s*處置")


def _clean(v):
    return re.sub(r"<[^>]+>", "", str(v)).strip()


def _dates_in(text):
    out = []
    for m in _DATE_RE.finditer(str(text)):
        y, mo, d = (int(x) for x in m.groups())
        if y < 1911:          # 民國年
            y += 1911
        try:
            out.append(datetime(y, mo, d).date())
        except ValueError:
            pass
    return out


def _rows_from_json(js):
    """同時支援 rwd(fields+data)、TPEx(tables) 與 OpenAPI(list of dict) 三種格式"""
    if isinstance(js, list):
        return [{str(k): _clean(v) for k, v in r.items()} for r in js if isinstance(r, dict)]
    out = []

    def walk(o):
        if isinstance(o, dict):
            f, d = o.get("fields"), o.get("data")
            if isinstance(f, list) and isinstance(d, list):
                for row in d:
                    if isinstance(row, list):
                        out.append({_clean(k): _clean(v) for k, v in zip(f, row)})
                    elif isinstance(row, dict):
                        out.append({str(k): _clean(v) for k, v in row.items()})
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(js)
    return out


def _parse_disp_row(row):
    """從一列處置公告取出 (代號, 第幾次, 起日, 迄日)"""
    code = None
    for k, v in row.items():
        if "代號" in k or k.lower().endswith("code"):
            code = v.strip()
            break
    if not code:
        for v in row.values():
            if re.fullmatch(r"\d{4}", v.strip()):
                code = v.strip()
                break
    if not code or not re.fullmatch(r"\d{4}", code):
        return None

    # 處置時段: 優先找欄名含 起迄/期間 的欄位, 否則找任一含兩個日期的欄位
    start = end = None
    cells = sorted(row.items(), key=lambda kv: 0 if re.search(r"起迄|起訖|期間|Period", kv[0]) else 1)
    for k, v in cells:
        ds = _dates_in(v)
        if len(ds) >= 2 and (re.search(r"起迄|起訖|期間|Period", k) or re.search(r"[～~至]|\s-\s", v)):
            start, end = ds[0], ds[1]
            break

    # 第幾次處置: 優先看欄名含 措施/次 的欄位, 再看整列文字
    rnd = ""
    for k, v in row.items():
        if re.search(r"措施|Measures|次", k):
            m = _ROUND_RE.search(v)
            if m:
                rnd = f"第{m.group(1)}次"
                break
    if not rnd:
        m = _ROUND_RE.search(" ".join(row.values()))
        if m:
            rnd = f"第{m.group(1)}次"
    return code, rnd, start, end


def load_disposition():
    """取得「處置中 / 即將處置」的股票。上市、上櫃各抓官方公告, 主來源失敗就用 OpenAPI 備援"""
    today = TW_NOW.date()
    until = today + timedelta(days=10)
    sources = [
        ("上市", [f"https://www.twse.com.tw/rwd/zh/announcement/punish?startDate={today:%Y%m%d}&endDate={until:%Y%m%d}&response=json",
                  "https://openapi.twse.com.tw/v1/announcement/punish"]),
        ("上櫃", [f"https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate={today:%Y/%m/%d}&endDate={until:%Y/%m/%d}&response=json",
                  "https://www.tpex.org.tw/openapi/v1/tpex_disposal_information"]),
    ]
    found = {}   # 代號 -> [(round, start, end), ...]
    for market, urls in sources:
        ok = False
        for url in urls:
            try:
                r = requests.get(url, headers=HEADERS, timeout=30)
                r.raise_for_status()
                rows = _rows_from_json(r.json())
            except Exception as e:
                print(f"  ⚠ {market}處置公告讀取失敗 ({url.split('?')[0]}): {e}", flush=True)
                continue
            n = 0
            for row in rows:
                p = _parse_disp_row(row)
                if not p:
                    continue
                code, rnd, start, end = p
                if end and end < today:      # 已經結束的不算
                    continue
                found.setdefault(code, []).append((rnd, start, end))
                n += 1
            if rows and n == 0:
                print(f"  ⚠ {market}處置公告格式可能改了, 欄位: {list(rows[0].keys())}", flush=True)
            ok = True
            if n:
                break        # 主來源有資料就不用備援
        if not ok:
            print(f"  ⚠ {market}處置公告全部來源失敗, 該市場的處置股不會被豁免成交量條件", flush=True)

    out = {}
    for code, lst in found.items():
        def key(x):
            _, st, en = x
            covers = bool(st and en and st <= today <= en)
            return (0 if covers else 1, st or today)
        rnd, st, en = sorted(lst, key=key)[0]
        if st and en:
            period = f"{st:%m/%d}~{en:%m/%d}" + ("" if st <= today <= en else " (尚未開始)")
        else:
            period = ""
        out[code] = {"round": rnd, "period": period}
    return out


def disp_cols(code):
    d = DISP.get(code)
    if not d:
        return "-", "-"
    return d["round"] or "次數不詳", d["period"] or "時段不詳"


def load_universe():
    """從證交所 ISIN 公告取得上市(.TW)、上櫃(.TWO)普通股清單 (含產業別)"""
    rows = []
    for mode, suffix in [(2, ".TW"), (4, ".TWO")]:
        url = f"https://isin.twse.com.tw/isin/C_public.jsp?strMode={mode}"
        html = requests.get(url, headers=HEADERS, timeout=30).content.decode("ms950", errors="ignore")
        df = pd.read_html(StringIO(html))[0]
        df.columns = df.iloc[0]
        df = df.iloc[1:]
        first = df.columns[0]
        ind_col = next((c for c in df.columns if "產業" in str(c)), None)
        df = df[df["CFICode"].astype(str).str.startswith("ES")]
        for _, row in df.iterrows():
            s = str(row[first])
            if "\u3000" not in s:
                continue
            code, name = s.split("\u3000", 1)
            code = code.strip()
            if code.isdigit() and len(code) == 4:
                industry = str(row[ind_col]).strip() if ind_col is not None else ""
                if industry in ("nan", "None"):
                    industry = ""
                rows.append((code + suffix, code, name.strip(), industry))
    return pd.DataFrame(rows, columns=["ticker", "代號", "名稱", "產業"]).drop_duplicates("ticker")


def limit_up_price(prev):
    """台股漲停價: 前收 x 1.1, 往下取到合法升降單位"""
    raw = prev * 1.1
    tick = 0.01 if raw < 10 else 0.05 if raw < 50 else 0.1 if raw < 100 else 0.5 if raw < 500 else 1 if raw < 1000 else 5
    return round(math.floor(raw / tick + 1e-9) * tick, 2)


def analyze(tk, df, disposed=False):
    df = df.dropna(subset=["Close", "High"])
    if len(df) < 130:
        return reject(tk, "資料不足", f"只有 {len(df)} 天資料 (<130)")
    c, h, v = df["Close"], df["High"], df["Volume"]
    lo = df["Low"] if "Low" in df else c

    # 全市場統計 (在任何條件篩選之前): 最近 5 個交易日內是否創 52 週新高 / 新低, 每檔股票只算一次
    hi_flag = (h >= h.rolling(252, min_periods=200).max()).values[-5:].any()
    lo_flag = (lo <= lo.rolling(252, min_periods=200).min()).values[-5:].any()
    market_stats["scanned"] += 1
    market_stats["high5"] += int(hi_flag)
    market_stats["low5"] += int(lo_flag)
    market_stats["both"] += int(hi_flag and lo_flag)

    # 成交量 (yfinance 單位是股, 1張=1000股)
    # 盤中 (台灣當天 14:00 前) 最後一根是還沒收完的半天量, 改用上一個完整交易日的成交量
    vi = -1
    if len(df) >= 2 and df.index[-1].date() == TW_NOW.date() and TW_NOW.time() < dtime(14, 0):
        vi = -2
    lots = v.iloc[vi] / 1000
    # 處置股、今日漲停(收盤鎖在漲停價)的股票, 成交量常被壓低, 不用成交量條件篩掉
    limit_up = len(c) >= 2 and c.iloc[-1] >= limit_up_price(c.iloc[-2]) - 0.001
    if lots <= MIN_LOTS and not disposed and not limit_up:
        return reject(tk, "成交量不足", f"{df.index[vi].strftime('%m/%d')} 成交量 {lots:,.0f} 張 ≤ {MIN_LOTS} 張")

    # 20天內創52週新高 (盤中最高價, 252個交易日)
    roll = h.rolling(252, min_periods=200).max()
    flag = (h >= roll).values
    if not flag[-NEW_HIGH_DAYS:].any():
        hit = flag.nonzero()[0]
        if len(hit):
            detail = f"最近一次52週新高在 {len(flag) - 1 - hit[-1]} 個交易日前 (>{NEW_HIGH_DAYS})"
        else:
            detail = "資料期間內沒有52週新高"
        return reject(tk, "
