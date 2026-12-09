"""정답데이터가 있는 가상 판결문으로 추출 정확도를 잰다.

사용 (C:\\dev\\panjeong 에서):
    .\\.venv\\Scripts\\python.exe tools\\measure_accuracy.py            # 스캔본(OCR), 약 20분
    .\\.venv\\Scripts\\python.exe tools\\measure_accuracy.py 원본       # 텍스트 PDF, 약 10초
    .\\.venv\\Scripts\\python.exe tools\\measure_accuracy.py 스캔본 20  # 앞의 20건만 빠르게

폴더 구조 (test_data 는 GitHub에 올라가지 않는다):
    test_data/테스트용판결문/<묶음 폴더>/스캔본/*.pdf
                                      /원본/*.pdf
                                      /정답데이터*.xlsx

결과: 화면에 짧은 요약, test_data/정확도결과_<종류>_<날짜>.csv 에 파일별 상세.
실제 판결문은 이 스크립트로 재지 않는다(정답데이터가 없고, 개인정보가 결과 파일에 남는다).
"""
import csv
import os
import re
import sys
import time
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import extract_info as ei  # noqa: E402

DATA_DIR = os.path.join(ROOT, "test_data", "테스트용판결문")
LOW_DPI = 100          # 이보다 낮은 해상도의 스캔본은 '저화질'로 따로 센다
SIDES = (("원고측", "원고·채권자·신청인"), ("피고측", "피고·피고인·채무자"))


# ---------- 정답 엑셀 읽기 (openpyxl 없이 표준 라이브러리만) ----------
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _col_index(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(path):
    """첫 시트를 [헤더, 줄, 줄, ...] 목록으로 돌려준다."""
    z = zipfile.ZipFile(path)
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS):
            shared.append("".join(t.text or "" for t in si.iter("{%s}t" % _NS["m"])))
    rows = []
    for r in ET.fromstring(z.read("xl/worksheets/sheet1.xml")).iter("{%s}row" % _NS["m"]):
        row = []
        for c in r.findall("m:c", _NS):
            i = _col_index(c.get("r"))
            row += [None] * (i - len(row))
            v = c.find("m:v", _NS)
            if c.get("t") == "s" and v is not None:
                row.append(shared[int(v.text)])
            elif c.get("t") == "inlineStr":
                row.append("".join(x.text or "" for x in c.iter("{%s}t" % _NS["m"])))
            else:
                row.append(v.text if v is not None else None)
        rows.append(row)
    return rows


def load_answers(kind):
    """모든 묶음 폴더의 정답을 모아 [{정답 칸..., '_path': PDF 경로}] 로 돌려준다."""
    file_col = "스캔본 파일" if kind == "스캔본" else "원본 파일"
    records = []
    for sub in sorted(os.listdir(DATA_DIR)):
        d = os.path.join(DATA_DIR, sub)
        xlsx = [f for f in os.listdir(d) if f.endswith(".xlsx")] if os.path.isdir(d) else []
        if not xlsx:
            continue
        table = read_xlsx(os.path.join(d, xlsx[0]))
        head = table[0]
        for row in table[1:]:
            rec = dict(zip(head, row + [None] * (len(head) - len(row))))
            if rec.get("번호"):
                rec["_path"] = os.path.join(d, kind, rec[file_col])
                records.append(rec)
    return records


# ---------- 정답 비교 ----------
def squash(text):
    return re.sub(r"\s+", "", text or "")


def norm_date(text):
    m = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", text or "")
    return "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3))) if m else None


def _party_key(text):
    """첫 사람 이름과 인원수. 가린 글자(○, O, 0, ㅇ, □, △)는 몇 개든 하나로 본다."""
    text = (text or "").strip()
    if not text:
        return "", 0
    m = re.match(r"(.*?)\s*외\s*(\d+)\s*명$", text)
    if m:
        first, count = m.group(1), int(m.group(2)) + 1
    else:
        parts = [p for p in re.split(r"\s*,\s*", text) if p]
        first, count = parts[0], len(parts)
    return re.sub(r"[○O0oㅇ□△Q]+", "○", squash(first)), count


def same_party(got, want):
    """가상 문서는 이름을 '김○○'처럼 가려 두었고 OCR은 ○를 O·0·이 등으로 읽는다.
    사람 이름이 가려진 경우엔 성(첫 글자)과 인원수만 맞으면 정답으로 본다."""
    g, w = _party_key(got), _party_key(want)
    if re.fullmatch(r"[가-힣]○", w[0]):
        return g[1] == w[1] and g[0][:1] == w[0][:1] and len(g[0]) >= 2
    return g == w


def pct(n, total):
    return f"{100 * n / total:.1f}%" if total else "-"


# ---------- 실행 ----------
def main():
    args = sys.argv[1:]
    kind = args[0] if args and args[0] in ("스캔본", "원본") else "스캔본"
    limit = int(args[-1]) if args and args[-1].isdigit() else None
    if not os.path.isdir(DATA_DIR):
        print("테스트 폴더가 없습니다:", DATA_DIR)
        return
    records = load_answers(kind)[:limit]
    print(f"가상 판결문 {len(records)}건 ({kind}) 분석을 시작합니다.")

    rows = []
    started = time.time()
    for n, rec in enumerate(records, 1):
        t0 = time.time()
        try:
            info = ei.extract_info(rec["_path"])
        except Exception as e:                      # 한 파일 오류로 전체가 멈추지 않게
            info = {"상태": "오류: " + type(e).__name__}
        row = {
            "번호": rec["번호"], "파일": os.path.basename(rec["_path"]),
            "상태": info.get("상태", ""), "방식": info.get("방식"),
            "법원_정답": rec["법원"], "법원_결과": info.get("법원"),
            "사건번호_정답": rec["사건번호"], "사건번호_결과": info.get("사건번호"),
            "선고일_정답": norm_date(rec["선고·결정일"]), "선고일_결과": info.get("선고일"),
            "원고측_정답": rec.get(SIDES[0][1]), "원고측_결과": info.get("원고측"),
            "피고측_정답": rec.get(SIDES[1][1]), "피고측_결과": info.get("피고측"),
            "인식점수": info.get("인식점수"), "해상도(dpi)": rec.get("해상도(dpi)"),
            "초": round(time.time() - t0, 1),
        }
        row["법원OK"] = squash(row["법원_결과"]) == squash(row["법원_정답"])
        row["사건번호OK"] = squash(row["사건번호_결과"]) == squash(row["사건번호_정답"])
        row["선고일OK"] = row["선고일_결과"] == row["선고일_정답"]
        for side, _ in SIDES:
            want = row[side + "_정답"]
            row[side + "OK"] = same_party(row[side + "_결과"], want) if (want or "").strip() else None
        rows.append(row)
        print(f"\r  {n}/{len(records)} 처리 중... ({row['초']}초)    ", end="", flush=True)
    print()
    elapsed = time.time() - started

    out = os.path.join(ROOT, "test_data",
                       f"정확도결과_{kind}_{datetime.now().strftime('%Y%m%d_%H%M')}.csv")
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    print_summary(rows, kind, elapsed, out)


def print_summary(rows, kind, elapsed, out):
    total = len(rows)
    minutes, seconds = divmod(int(elapsed), 60)
    print()
    print(f"[가상 판결문 {total}건 · {kind} · {minutes}분 {seconds:02d}초]")
    fields = [(k, sum(r[k + "OK"] for r in rows), total) for k in ("법원", "사건번호", "선고일")]
    for side, _ in SIDES:
        judged = [r for r in rows if r[side + "OK"] is not None]
        fields.append((side, sum(r[side + "OK"] for r in judged), len(judged)))
    print(" · ".join(f"{name} {pct(ok, n)}" for name, ok, n in fields))

    all_ok = [r for r in rows if r["법원OK"] and r["사건번호OK"] and r["선고일OK"]]
    print(f"법원·사건번호·선고일 모두 정답: {len(all_ok)}건 ({pct(len(all_ok), total)})")
    if kind == "스캔본":
        good = [r for r in rows if float(r["해상도(dpi)"] or 0) >= LOW_DPI]
        good_ok = [r for r in good if r in all_ok]
        print(f"  └ {LOW_DPI}dpi 이상 스캔본만: {len(good_ok)}/{len(good)}건 ({pct(len(good_ok), len(good))})")

    status = Counter(r["상태"].split(" (")[0] for r in rows)
    normal = [r for r in rows if r["상태"] == "정상"]
    normal_wrong = [r for r in normal if r not in all_ok]
    print(f"상태: 정상 {status['정상']} (그중 틀림 {len(normal_wrong)}) · "
          f"노랑 {status['OCR확인필요']} · 빨강 {status['검토 필요']}"
          + (f" · 오류 {sum(v for k, v in status.items() if k.startswith('오류'))}"
             if any(k.startswith("오류") for k in status) else ""))
    # '검토 필요 (선고일 없음, 판결문 아님 의심(보정명령))' -> 바깥 괄호 안쪽만 떼어 이유별로 센다
    reasons = Counter(x.strip() for r in rows if r["상태"].startswith("검토")
                      for x in r["상태"][r["상태"].index("(") + 1:r["상태"].rindex(")")].split(", "))
    if reasons:
        print("빨강 이유: " + ", ".join(f"{k} {v}" for k, v in reasons.most_common(5)))
    if normal_wrong:
        print("※ 정상인데 틀린 파일: " + ", ".join(r["번호"] for r in normal_wrong)
              + "  ← 정상 판정 기준을 점검하세요")
    print("자세한 결과:", os.path.relpath(out, ROOT))


if __name__ == "__main__":
    main()
