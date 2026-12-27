#!/usr/bin/env python3
"""Yahoo Finance chart API から日本株の終値を取り data/prices.json に書く。

対象銘柄は data/tickers.json の一覧。取得に失敗した銘柄は前回値を残す。
非公式経路のため、仕様変更で止まることがある。その場合は手入力で補う。
"""
import json
import pathlib
import time
import urllib.request
from datetime import datetime, timezone, timedelta

ROOT = pathlib.Path(__file__).resolve().parent.parent
JST = timezone(timedelta(hours=9))


def fetch_close(code):
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.T"
        "?range=5d&interval=1d"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as res:
        data = json.load(res)
    result = data["chart"]["result"][0]
    closes = [c for c in result["indicators"]["quote"][0]["close"] if c]
    stamps = result["timestamp"]
    if not closes:
        raise ValueError("no close")
    date = datetime.fromtimestamp(stamps[-1], JST).strftime("%Y-%m-%d")
    return {"price": round(closes[-1], 1), "date": date}


def main():
    tickers = json.loads((ROOT / "data/tickers.json").read_text())["tickers"]
    out_path = ROOT / "data/prices.json"
    old = {}
    if out_path.exists():
        old = json.loads(out_path.read_text()).get("prices", {})
    prices = dict(old)
    ok = 0
    for code in tickers:
        try:
            prices[code] = fetch_close(code)
            ok += 1
        except Exception as e:  # 失敗した銘柄は前回値を残す
            print(f"{code}: {e}")
        time.sleep(0.5)
    out = {
        "updated": datetime.now(JST).strftime("%Y-%m-%d %H:%M JST"),
        "prices": prices,
    }
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"updated {ok}/{len(tickers)} tickers")


if __name__ == "__main__":
    main()
