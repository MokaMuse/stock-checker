#!/usr/bin/env python3
"""全上場銘柄の財務数字を data/fin/{code}.json に用意する。

2段階で動く。どちらも中断・再開でき、1回の実行で処理する量を
環境変数で絞れる（GitHub Actionsの時間制限とEDINETへの負荷配慮）。

  MODE=index : 過去の書類一覧を日付で走査し、有価証券報告書
               （docTypeCode 120/130、CSVあり）の索引
               data/edinet_index.json を作る。走査済みの日付範囲を
               記録するので、再実行で続きから進む。
               CHUNK_DAYS 日分だけ進める（既定400）。
  MODE=fin   : 索引にある銘柄のうち data/fin/{code}.json が無い、
               または古い銘柄を LIMIT 社だけ処理する。
               最新の報告書で5期分の主要数字を取り、営業利益の
               古い期は2年前・4年前の報告書から補う。
  MODE=daily : 直近3日分の書類一覧だけを見て索引を更新し、
               新しい報告書が出た銘柄の財務数字を更新する。

出典: 金融庁 EDINET（公共データ利用規約 PDL 1.0 に基づき加工して利用）。
"""
import json
import os
import pathlib
import sys
import time
import urllib.request
from datetime import date, timedelta

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from fetch_edinet import BASE, KEY, parse_csv_zip  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
INDEX_PATH = ROOT / "data" / "edinet_index.json"
FIN_DIR = ROOT / "data" / "fin"
START = date(2021, 6, 1)  # 5期分の営業利益補完に要る最古の報告書


def get_json(path):
    req = urllib.request.Request(f"{BASE}{path}&Subscription-Key={KEY}")
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.load(res)


def load_index():
    if INDEX_PATH.exists():
        return json.loads(INDEX_PATH.read_text())
    return {"scanned_from": None, "scanned_to": None, "companies": {}}


def save_index(idx):
    tmp = INDEX_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(idx, ensure_ascii=False, separators=(",", ":")))
    os.replace(tmp, INDEX_PATH)


def scan_day(idx, day):
    data = get_json(f"/documents.json?date={day.isoformat()}&type=2")
    for doc in data.get("results") or []:
        if doc.get("docTypeCode") not in ("120", "130"):
            continue
        if doc.get("csvFlag") != "1" or doc.get("withdrawalStatus") == "1":
            continue
        sec = (doc.get("secCode") or "").strip()
        if len(sec) < 4:
            continue
        code = sec[:4]
        entry = {
            "docID": doc.get("docID"),
            "periodEnd": (doc.get("periodEnd") or "")[:10],
            "submit": (doc.get("submitDateTime") or "")[:10],
            "docType": doc.get("docTypeCode"),
            "name": doc.get("filerName") or "",
        }
        lst = idx["companies"].setdefault(code, [])
        # 同じ期末日は新しい提出（訂正含む）を優先
        lst[:] = [e for e in lst if e["periodEnd"] != entry["periodEnd"]]
        lst.append(entry)
        lst.sort(key=lambda e: e["periodEnd"])


def mode_index():
    idx = load_index()
    chunk = int(os.environ.get("CHUNK_DAYS", "400"))
    today = date.today()
    if idx["scanned_to"] is None:
        cur = today
        # 新しい方から遡る。最新の報告書が先にそろう
        done = 0
        while cur >= START and done < chunk:
            scan_day(idx, cur)
            idx["scanned_from"] = cur.isoformat()
            idx["scanned_to"] = today.isoformat()
            cur -= timedelta(days=1)
            done += 1
            if done % 50 == 0:
                save_index(idx)
                print(f"index: {done} days, {len(idx['companies'])} companies", flush=True)
            time.sleep(0.2)
    else:
        cur = date.fromisoformat(idx["scanned_from"]) - timedelta(days=1)
        done = 0
        while cur >= START and done < chunk:
            scan_day(idx, cur)
            idx["scanned_from"] = cur.isoformat()
            cur -= timedelta(days=1)
            done += 1
            if done % 50 == 0:
                save_index(idx)
                print(f"index: {done} days, {len(idx['companies'])} companies", flush=True)
            time.sleep(0.2)
    save_index(idx)
    print(f"index done: {idx['scanned_from']}..{idx['scanned_to']} "
          f"{len(idx['companies'])} companies")


def download(doc_id):
    req = urllib.request.Request(
        f"{BASE}/documents/{doc_id}?type=5&Subscription-Key={KEY}")
    with urllib.request.urlopen(req, timeout=60) as res:
        return res.read()


def to_fin_list(values):
    """parse_csv_zip の戻り値 {項目: {期の添字: 値}} を、
    アプリが使う5期分のリスト [{項目: 値}, ...] へ変換する。"""
    fin = [{}, {}, {}, {}, {}]
    for field, periods in values.items():
        for idx, num in periods.items():
            if 0 <= idx < 5:
                fin[idx][field] = num
    return fin


def build_company(code, reports):
    """reports は期末日の古い順。最新を基準に5期分を組み立てる。"""
    reports = [r for r in reports if r["periodEnd"]]
    if not reports:
        return None
    latest = reports[-1]
    fin = to_fin_list(parse_csv_zip(download(latest["docID"])))
    # 営業利益の古い期を、2年前・4年前の報告書から補う
    # fin添字: 0=5期前 1=4期前 2=3期前 3=2期前 4=直近
    # 2年前の報告書: 当期=2、5期前側は前期=1。4年前: 当期=0
    by_year = {}
    for r in reports:
        by_year[int(r["periodEnd"][:4])] = r
    latest_year = int(latest["periodEnd"][:4])
    for years_back, cur_idx in ((2, 2), (4, 0)):
        if all("op" in fin[i] for i in range(5)):
            break
        rep = by_year.get(latest_year - years_back)
        if not rep:
            continue
        try:
            older = to_fin_list(parse_csv_zip(download(rep["docID"])))
        except Exception as e:
            print(f"{code}: older report failed {e}")
            continue
        for src_idx, dst_idx in ((4, cur_idx), (3, cur_idx - 1)):
            if dst_idx < 0:
                continue
            for field, num in older[src_idx].items():
                fin[dst_idx].setdefault(field, num)
        time.sleep(0.2)
    return {
        "code": code,
        "name": latest.get("name") or "",
        "periodEnd": latest["periodEnd"],
        "fin": fin,
    }


def mode_fin(limit=None, only=None):
    idx = load_index()
    FIN_DIR.mkdir(parents=True, exist_ok=True)
    if limit is None:
        limit = int(os.environ.get("LIMIT", "300"))
    # 対象銘柄（tickers.json）を先に処理する
    priority = []
    tickers_path = ROOT / "data" / "tickers.json"
    if tickers_path.exists():
        priority = json.loads(tickers_path.read_text()).get("tickers", [])
    codes = [c for c in priority if c in idx["companies"]]
    codes += sorted(c for c in idx["companies"] if c not in set(priority))
    if only is not None:
        codes = [c for c in codes if c in only]
    done = skipped = failed = 0
    for code in codes:
        if done >= limit:
            break
        reports = idx["companies"][code]
        latest_end = max((r["periodEnd"] for r in reports), default="")
        out_path = FIN_DIR / f"{code}.json"
        if out_path.exists():
            try:
                old = json.loads(out_path.read_text())
                if old.get("periodEnd") == latest_end and old.get("complete"):
                    skipped += 1
                    continue
            except Exception:
                pass
        try:
            entry = build_company(code, reports)
        except Exception as e:
            print(f"{code}: {e}")
            failed += 1
            continue
        if not entry:
            failed += 1
            continue
        # 索引が最古まで走査済みなら完成扱い。途中なら後で作り直す
        entry["complete"] = (idx.get("scanned_from") or "9999") <= START.isoformat()
        tmp = out_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
        os.replace(tmp, out_path)
        done += 1
        if done % 50 == 0:
            print(f"fin: {done} done, {skipped} skipped, {failed} failed", flush=True)
        time.sleep(0.2)
    print(f"fin done: {done} built, {skipped} skipped, {failed} failed, "
          f"index {len(idx['companies'])} companies")


def mode_daily():
    idx = load_index()
    before = {c: max((r["periodEnd"] for r in v), default="")
              for c, v in idx["companies"].items()}
    for back in range(3):
        scan_day(idx, date.today() - timedelta(days=back))
        time.sleep(0.2)
    idx["scanned_to"] = date.today().isoformat()
    save_index(idx)
    changed = {c for c, v in idx["companies"].items()
               if max((r["periodEnd"] for r in v), default="") != before.get(c, "")}
    print(f"daily: {len(changed)} companies with new reports")
    if changed:
        mode_fin(limit=10000, only=changed)


def main():
    if not KEY:
        print("EDINET_API_KEY not set; skipping")
        return
    mode = os.environ.get("MODE", "index")
    if mode == "index":
        mode_index()
    elif mode == "fin":
        mode_fin()
    elif mode == "daily":
        mode_daily()
    else:
        raise SystemExit(f"unknown MODE {mode}")


if __name__ == "__main__":
    main()
