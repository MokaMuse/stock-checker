#!/usr/bin/env python3
"""EDINET API v2 から有価証券報告書の財務数字を取り data/financials.json に書く。

APIキーは環境変数 EDINET_API_KEY（GitHub Secrets）から読む。キー未設定なら
何もせず正常終了するので、手入力・CSV取り込みだけでアプリは動く。

仕組み: 直近400日の書類一覧から、対象銘柄（data/tickers.json）の
有価証券報告書（docTypeCode=120）を探し、CSV（type=5）をダウンロードして
主要な勘定科目を抜き出す。勘定科目のタグは会社で揺れるため、
取れた項目だけを入れ、欠けた項目は手入力で補う前提の補助機能。
出典: 金融庁 EDINET（公共データ利用規約 PDL 1.0 に基づき加工して利用）。
"""
import csv
import io
import json
import os
import pathlib
import sys
import urllib.request
import zipfile
from datetime import date, timedelta

ROOT = pathlib.Path(__file__).resolve().parent.parent
KEY = os.environ.get("EDINET_API_KEY", "").strip()
BASE = "https://api.edinet-fsa.go.jp/api/v2"

# 勘定科目IDの候補（会社・業種で揺れるため複数持つ）
ELEMENTS = {
    "sales": ["jppfs_cor:NetSales", "jpigp_cor:RevenueIFRS", "jpcrp_cor:RevenueIFRS",
              "jppfs_cor:OperatingRevenue1", "jppfs_cor:GrossOperatingRevenue",
              "jpcrp_cor:NetSalesSummaryOfBusinessResults",
              "jpcrp_cor:RevenueIFRSSummaryOfBusinessResults",
              "jpcrp_cor:OperatingRevenuesSummaryOfBusinessResults"],
    "op": ["jppfs_cor:OperatingIncome", "jpigp_cor:OperatingProfitLossIFRS", "jpcrp_cor:OperatingProfitLossIFRS",
           "jpcrp_cor:OperatingProfitLossIFRSSummaryOfBusinessResults",
           "jpcrp_cor:OperatingIncomeLossSummaryOfBusinessResults",
           "jpcrp_cor:OperatingIncomeSummaryOfBusinessResults",
           "jpcrp_cor:OperatingProfitLossSummaryOfBusinessResults"],
    "net": ["jppfs_cor:ProfitLoss", "jpigp_cor:ProfitLossIFRS", "jpcrp_cor:ProfitLossIFRS",
            "jpcrp_cor:ProfitLossAttributableToOwnersOfParentSummaryOfBusinessResults",
            "jpcrp_cor:ProfitLossSummaryOfBusinessResults"],
    "equity": ["jppfs_cor:NetAssets", "jpigp_cor:EquityIFRS", "jpcrp_cor:EquityIFRS",
               "jpcrp_cor:NetAssetsSummaryOfBusinessResults",
               "jpcrp_cor:EquityIFRSSummaryOfBusinessResults"],
    "assets": ["jppfs_cor:Assets", "jpigp_cor:AssetsIFRS", "jpcrp_cor:AssetsIFRS",
               "jpcrp_cor:TotalAssetsSummaryOfBusinessResults",
               "jpcrp_cor:AssetsIFRSSummaryOfBusinessResults"],
    "ocf": ["jppfs_cor:NetCashProvidedByUsedInOperatingActivities",
            "jpigp_cor:CashFlowsFromUsedInOperatingActivitiesIFRS", "jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesIFRS",
            "jpcrp_cor:CashFlowsFromOperatingActivitiesSummaryOfBusinessResults",
            "jpcrp_cor:NetCashProvidedByUsedInOperatingActivitiesSummaryOfBusinessResults"],
}


def get_json(path):
    req = urllib.request.Request(f"{BASE}{path}&Subscription-Key={KEY}")
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.load(res)


def find_reports(codes):
    """直近400日の書類一覧から対象銘柄の有価証券報告書を探す。"""
    found = {}
    today = date.today()
    for back in range(400):
        d = today - timedelta(days=back)
        try:
            data = get_json(f"/documents.json?date={d.isoformat()}&type=2")
        except Exception as e:
            print(f"{d}: {e}", file=sys.stderr)
            continue
        for doc in data.get("results", []):
            sec = (doc.get("secCode") or "")[:4]
            if sec in codes and doc.get("docTypeCode") == "120" and sec not in found:
                found[sec] = doc
        if len(found) == len(codes):
            break
    return found


def find_older_reports(targets):
    """targets: {code: around(date)}。日付ごとに1回の問い合わせで全銘柄分を探す。

    銘柄ごとに日付を走査すると対象数×日数ぶんの問い合わせになり、
    何時間もかかる。探す日付の集合を先に作り、1日1回の問い合わせで
    その日に提出された対象銘柄の有価証券報告書をまとめて拾う。
    """
    dates = set()
    for around in targets.values():
        for delta in range(-60, 61):
            dates.add(around + timedelta(days=delta))
    found = {}
    for d in sorted(dates):
        if len(found) == len(targets):
            break
        try:
            data = get_json(f"/documents.json?date={d.isoformat()}&type=2")
        except Exception:
            continue
        for doc in data.get("results", []):
            sec = (doc.get("secCode") or "")[:4]
            if sec in targets and sec not in found and doc.get("docTypeCode") == "120":
                # 目的の年の前後60日に入っているものだけ採用する
                if abs((d - targets[sec]).days) <= 60:
                    found[sec] = doc
    return found


def parse_csv_zip(raw):
    """EDINETのCSV zipから主要科目の5期分の値を抜く。単位は円→百万円。

    財務諸表本表は当期・前期のみ、主要な経営指標等の推移
    （*SummaryOfBusinessResults）は5期分ある。同じ期に両方ある場合は
    ELEMENTS の候補順（本表が先）を優先し、ファイルの並び順に左右されない。
    なお日本基準の経営指標の推移には営業利益の項目がないため、
    op は当期・前期のみになることがある（経常利益で代用しない）。
    """
    values = {}
    priority = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for name in z.namelist():
            if not name.lower().endswith(".csv"):
                continue
            text = z.read(name).decode("utf-16", errors="ignore")
            for row in csv.DictReader(io.StringIO(text), delimiter="\t"):
                eid = row.get("要素ID", "")
                ctx = row.get("コンテキストID", "")
                val = row.get("値", "").replace(",", "")
                for field, candidates in ELEMENTS.items():
                    if eid not in candidates:
                        continue
                    # 連結・当期を優先し、単体や内訳は避ける
                    if "NonConsolidated" in ctx or "Member" in ctx:
                        continue
                    # fin配列の添字: 0=5期前 … 3=2期前、4=直近。
                    # 財務諸表は当期・前期のみ、主要経営指標の推移は5期分ある。
                    period = 4 if "CurrentYear" in ctx else \
                        3 if "Prior1Year" in ctx else \
                        2 if "Prior2Year" in ctx else \
                        1 if "Prior3Year" in ctx else \
                        0 if "Prior4Year" in ctx else None
                    if period is None:
                        continue
                    try:
                        num = float(val) / 1_000_000
                    except ValueError:
                        continue
                    rank = candidates.index(eid)
                    key = (field, period)
                    if key not in priority or rank < priority[key]:
                        priority[key] = rank
                        values.setdefault(field, {})[period] = round(num)
    return values


def main():
    if not KEY:
        print("EDINET_API_KEY not set; skipping (manual input still works)")
        return
    codes = json.loads((ROOT / "data/tickers.json").read_text())["tickers"]
    out_path = ROOT / "data/financials.json"
    old = {}
    if out_path.exists():
        old = json.loads(out_path.read_text()).get("companies", {})
    companies = dict(old)
    reports = find_reports(set(codes))
    print(f"found reports for {len(reports)}/{len(codes)} tickers")
    fins = {}
    submitted_dates = {}
    for code, doc in reports.items():
        try:
            url = f"{BASE}/documents/{doc['docID']}?type=5&Subscription-Key={KEY}"
            with urllib.request.urlopen(url, timeout=60) as res:
                values = parse_csv_zip(res.read())
        except Exception as e:
            print(f"{code}: {e}", file=sys.stderr)
            continue
        if not values:
            continue
        fin = [{}, {}, {}, {}, {}]
        for field, periods in values.items():
            for idx, num in periods.items():
                fin[idx][field] = num
        # 既存データで埋まっている項目は、今回取れなくても消さない。
        # ただし決算期が進んでいると配列全体がずれるため、期末日の年の差
        # だけ古い配列を左へずらしてから突き合わせる（agyレビュー指摘）。
        old_entry = companies.get(code) or {}
        old_fin = old_entry.get("fin") or []
        shift = 0
        try:
            shift = (date.fromisoformat((doc.get("periodEnd") or "")[:10]).year
                     - date.fromisoformat((old_entry.get("periodEnd") or "")[:10]).year)
        except ValueError:
            shift = 0
        if 0 <= shift <= 4:
            for idx in range(5):
                src = idx + shift
                if src >= len(old_fin):
                    break
                for field, num in (old_fin[src] or {}).items():
                    if num is not None:
                        fin[idx].setdefault(field, num)
        fins[code] = fin
        try:
            submitted_dates[code] = date.fromisoformat((doc.get("submitDateTime") or "")[:10])
        except ValueError:
            pass
    # 営業利益の古い期が欠けている銘柄は、過去の報告書から補う。
    # fin配列は0=5期前…3=2期前、4=直近。1年前の報告書の当期=2期前(3)・
    # 前期=3期前(2)、2年前は3期前(2)・4期前(1)、3年前は4期前(1)・
    # 5期前(0)に対応する。日付の走査は全銘柄で共有する。
    for years_back, cur_idx in ((1, 3), (2, 2), (3, 1)):
        targets = {}
        for code, fin in fins.items():
            if code not in submitted_dates:
                continue
            if "op" in fin[cur_idx] and (cur_idx == 0 or "op" in fin[cur_idx - 1]):
                continue
            submitted = submitted_dates[code]
            try:
                targets[code] = submitted.replace(year=submitted.year - years_back)
            except ValueError:  # 2月29日など
                targets[code] = submitted - timedelta(days=365 * years_back)
        if not targets:
            continue
        older_reports = find_older_reports(targets)
        print(f"backfill {years_back}y: found {len(older_reports)}/{len(targets)}")
        for code, older in older_reports.items():
            try:
                url = f"{BASE}/documents/{older['docID']}?type=5&Subscription-Key={KEY}"
                with urllib.request.urlopen(url, timeout=60) as res:
                    old_values = parse_csv_zip(res.read())
            except Exception as e:
                print(f"{code} backfill {years_back}y: {e}", file=sys.stderr)
                continue
            op = old_values.get("op", {})
            if 4 in op:
                fins[code][cur_idx].setdefault("op", op[4])
            if 3 in op and cur_idx >= 1:
                fins[code][cur_idx - 1].setdefault("op", op[3])
    for code, fin in fins.items():
        doc = reports[code]
        entry = companies.get(code, {"code": code, "name": doc.get("filerName", ""),
                                      "sector": "", "fin": fin})
        entry["fin"] = fin
        if doc.get("periodEnd"):
            entry["periodEnd"] = doc["periodEnd"][:10]
        companies[code] = entry
    out = {"updated": date.today().isoformat(), "companies": companies,
           "source": "金融庁 EDINET の有価証券報告書を加工して作成"}
    tmp_path = out_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    os.replace(tmp_path, out_path)
    print(f"wrote {len(companies)} companies")


if __name__ == "__main__":
    main()
