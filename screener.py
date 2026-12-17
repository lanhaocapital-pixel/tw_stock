"""台股選股：抓上市櫃股票 → 計算指標 → 篩選 → 累加到 Markdown"""
import time
from pathlib import Path
import pandas as pd, requests

# ===== 篩選條件（由範例清單反推，請依實際需求修改）=====
MIN_PRICE_TO_MA20 = 0.98    # 股價 >= MA20 * 0.98
MIN_PRICE_TO_HIGH = 0.77    # 股價 >= 52週最高收盤 * 0.77
MIN_VOLUME_LOTS = 200       # 成交量(張)
REQUIRE_MA20_ABOVE_MA60 = True
# =====================================================

SOURCES = [
    ("上市", ".TW", "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", "Code", "Name"),
    ("上櫃", ".TWO", "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
     "SecuritiesCompanyCode", "CompanyName"),
]

def stock_list():
    out = {}
    for market, suffix, url, code_key, name_key in SOURCES:
        r = requests.get(url, timeout=60, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        for x in r.json():
            code = str(x[code_key]).strip()
            if len(code) == 4 and code.isdigit() and not code.startswith("0"):  # 排除ETF、權證
                out[code + suffix] = (code, x[name_key].strip(), market)
    return out

def drop_info(df, hit):
    """近40天最近一次下跌逾7%，以及之後是否收復前高"""
    recent = hit.tail(40)
    if not recent.any():
        return "無", ""
    day = recent[recent].index[-1]
    i = df.index.get_loc(day)
    change = hit.attrs["ret"].iloc[i]
    target = df["Close"].iloc[max(0, i - 251):i].max()
    after = df["Close"].iloc[i + 1:]
    over = after[after > target]
    text = f"{day:%Y-%m-%d} ({change:.2%}, {len(df) - 1 - i}天前)"
    if len(over):
        return text, f"是 ({over.index[0]:%Y-%m-%d})"
    return text, f"否 (還差 {target / df['Close'].iloc[-1] - 1:.2%})"

def analyze(df):
    """回傳指標 dict；不符合條件回傳 None"""
    df = df.dropna(subset=["Close", "High", "Low", "Volume"])
    if len(df) < 60:
        return None
    c, h, l = df["Close"], df["High"], df["Low"]
    price, ma20, ma60 = c.iloc[-1], c.tail(20).mean(), c.tail(60).mean()
    year = c.tail(252)
    high = year.max()
    lots = df["Volume"].iloc[-1] / 1000
    if (price < ma20 * MIN_PRICE_TO_MA20 or price < high * MIN_PRICE_TO_HIGH
            or lots < MIN_VOLUME_LOTS or (REQUIRE_MA20_ABOVE_MA60 and ma20 <= ma60)):
        return None
    prev = c.shift()
    tr = pd.concat([h - l, (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
    atr = tr.tail(14).mean()
    row = {
        "資料日期": f"{df.index[-1]:%Y-%m-%d}",
        "股價": round(price, 2),
        "漲跌幅%": round((price / c.iloc[-2] - 1) * 100, 2),
        "一週漲跌%": round((price / c.iloc[-6] - 1) * 100, 2),
        "MA20月線": round(ma20, 2), "MA60季線": round(ma60, 2),
        "52週新高價": round(high, 2),
        "創高後第幾天": len(year) - 1 - year.index.get_loc(year[year == high].index[-1]),
        "距5MA%": round((price / c.tail(5).mean() - 1) * 100, 2),
        "ATR": round(atr, 2), "ATR佔股價%": round(atr / price * 100, 2),
        "成交量(張)": int(lots),
    }
    for label, series in (("收盤", c), ("盤中", l)):
        ret = series / prev - 1
        hit = ret <= -0.07
        hit.attrs["ret"] = ret
        date, again = drop_info(df, hit)
        row[f"前次單日{label}跌7%日期(近40天)"] = date
        row[f"之後是否重新創新高({label}跌)"] = again
    return row

REPORT = Path("results/screen.md")
TITLE = "# 台股選股結果\n\n"

def save_report(rows, data_date, path=REPORT):
    """新結果插在最前面，舊資料原封不動；同一資料日期只寫一次"""
    old = path.read_text(encoding="utf-8") if path.exists() else TITLE
    head = f"## {data_date}（"
    if "\n" + head in old:
        print(f"{data_date} 已有紀錄，略過")
        return
    section = f"{head}{len(rows)} 檔）\n\n"
    if rows:
        rows = sorted(rows, key=lambda r: r["創高後第幾天"], reverse=True)
        cols = [k for k in rows[0] if k != "資料日期"]
        lines = [cols, ["---"] * len(cols)] + [[str(r[k]) for k in cols] for r in rows]
        section += "".join("| " + " | ".join(x) + " |\n" for x in lines)
    else:
        section += "沒有符合條件的股票\n"
    path.parent.mkdir(exist_ok=True)
    body = old.removeprefix(TITLE)
    path.write_text(TITLE + section + "\n" + body, encoding="utf-8")
    print(f"符合 {len(rows)} 檔 → {path}")

def main():
    import yfinance as yf
    stocks = stock_list()
    tickers, rows, got = list(stocks), [], 0
    dates = []
    for i in range(0, len(tickers), 100):
        batch = tickers[i:i + 100]
        data = yf.download(batch, period="2y", auto_adjust=False,
                           group_by="ticker", progress=False, threads=True)
        for t in batch:
            if t not in data.columns.get_level_values(0):
                continue
            df = data[t].dropna(subset=["Close"])
            if df.empty:
                continue
            got += 1
            dates.append(df.index[-1])
            row = analyze(df)
            if row:
                code, name, market = stocks[t]
                rows.append({"代號": code, "名稱": name, "市場": market, **row})
        time.sleep(1)
    if got < len(tickers) * 0.8:
        raise SystemExit(f"只抓到 {got}/{len(tickers)} 檔股價，資料不完整，停止輸出")
    save_report(rows, f"{max(dates):%Y-%m-%d}")

if __name__ == "__main__":
    main()
