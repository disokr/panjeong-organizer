import csv
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime

import pypdfium2 as pdfium

os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

_ocr_engine = None


def model_dir(name):
    """OCR 모델 폴더 위치를 찾는다. exe로 실행 중이면 프로그램에 포함된 models 폴더를 쓴다."""
    candidates = []
    base = getattr(sys, "_MEIPASS", None)
    if base:
        candidates.append(os.path.join(base, "models", name))
    if not getattr(sys, "frozen", False):
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", name))
        candidates.append(os.path.join(os.path.expanduser("~"), ".paddlex", "official_models", name))
    for path in candidates:
        if os.path.isdir(path):
            return path
    return None


def get_ocr():
    global _ocr_engine
    if _ocr_engine is None:
        from paddleocr import PaddleOCR
        det, rec = "PP-OCRv5_mobile_det", "korean_PP-OCRv5_mobile_rec"
        det_dir, rec_dir = model_dir(det), model_dir(rec)
        if getattr(sys, "frozen", False) and not (det_dir and rec_dir):
            raise RuntimeError("프로그램에 포함된 OCR 모델 폴더를 찾지 못했습니다")
        kwargs = dict(
            text_detection_model_name=det,
            text_recognition_model_name=rec,
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
        )
        if det_dir:
            kwargs["text_detection_model_dir"] = det_dir
        if rec_dir:
            kwargs["text_recognition_model_dir"] = rec_dir
        _ocr_engine = PaddleOCR(**kwargs)
    return _ocr_engine


def extract_pages(pdf_path):
    """PDF의 글자(텍스트층)를 페이지별로 꺼낸다. 스캔본이면 빈 글자가 나온다."""
    pdf = pdfium.PdfDocument(pdf_path)
    pages = []
    for i in range(len(pdf)):
        page = pdf[i]
        textpage = page.get_textpage()
        pages.append(textpage.get_text_range())
        textpage.close()
        page.close()
    pdf.close()
    return pages


def ocr_page(pdf_path, index):
    """PDF의 index번째 페이지(0부터)를 그림으로 바꿔 OCR한다."""
    import numpy as np
    pdf = pdfium.PdfDocument(pdf_path)
    page = pdf[index]
    image = page.render(scale=3).to_pil().convert("RGB")
    page.close()
    pdf.close()
    result = get_ocr().predict(np.array(image))
    lines = []
    for r in result:
        lines += list(r["rec_texts"])
    return "\n".join(lines)


def squash(text):
    """모든 공백과 줄바꿈을 없앤다. '판 결 선 고'를 '판결선고'로 만들기 위해."""
    return re.sub(r"\s+", "", text)


# ---------- 법원명 ----------
REGIONS = ["서울중앙", "서울동부", "서울남부", "서울북부", "서울서부", "서울", "부산",
           "대구", "인천", "광주", "대전", "울산", "수원", "의정부", "춘천", "청주",
           "전주", "창원", "제주"]
COURT_RE = re.compile(
    "(?:(?:" + "|".join(REGIONS) + ")(?:지방법원|가정법원|고등법원|행정법원|회생법원)"
    "(?:[가-힣]{2,4}지원)?|특허법원|대법원)"
)


def find_court(text):
    m = COURT_RE.search(squash(text))
    return m.group(0) if m else None


def court_context(text):
    """진단용: '법원'이라는 글자 주변을 보여 준다(이 PC의 CSV에만 저장)."""
    s = squash(text)
    out = []
    for m in re.finditer("법원", s):
        out.append(s[max(0, m.start() - 8): m.end() + 2])
        if len(out) >= 3:
            break
    return " | ".join(out)


# ---------- 사건번호·사건명 ----------
CASE_RE = re.compile(r"\d{4}[가-힣]{1,4}\d{1,7}")
PARTY = r"(?:원고|피고|청구인|신청인|항소인|상고인|채권자|채무자|검사|피청구인|사건본인|피항소인)"


def find_case_name(text, case_number):
    if not case_number:
        return None
    m = re.search(re.escape(case_number) + r"[ \t]*([^\r\n]+)", text)
    if not m:
        return None
    name = m.group(1).strip()
    return name if name else None


def find_cases(text, allow_fallback=True):
    """'사건' 란에서 (사건번호, 사건명) 목록을 뽑는다. 본소·반소·병합이면 여러 개."""
    s = squash(text)
    m = re.search(r"사건(\d{4}[가-힣]{1,4}\d.*?)" + PARTY, s)
    if m:
        seg = m.group(1)
        found = list(CASE_RE.finditer(seg))
        cases = []
        seen = set()
        for i, mm in enumerate(found):
            end = found[i + 1].start() if i + 1 < len(found) else len(seg)
            name = seg[mm.end():end].strip(" ,.:;·-")
            if mm.group(0) not in seen:
                seen.add(mm.group(0))
                cases.append((mm.group(0), name))
        if cases:
            return cases
    if allow_fallback:
        m = CASE_RE.search(s)
        if m:
            return [(m.group(0), find_case_name(text, m.group(0)) or "")]
    return []


# ---------- 선고일 ----------
DATE_RE = re.compile(r"(?:판결)?선고(?:일|기일)?[:：]?(\d{4})[.,년]?(\d{1,2})[.,월]?(\d{1,2})[.,일]?")


def find_judgment_date(text):
    s = squash(text)
    for m in DATE_RE.finditer(s):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return y, mo, d
    return None


# ---------- 서류 종류 ----------
TITLES = ["항소이유서", "상고이유서", "준비서면", "답변서", "소장", "청구취지",
          "변론조서", "판결", "결정", "심판"]
JUDGMENT_KINDS = {"판결", "결정", "심판"}


def doc_kind(text):
    """첫 페이지 맨 앞쪽에서 가장 먼저 나오는 서류 제목을 찾는다."""
    s = squash(text)[:600]
    best = None
    for t in TITLES:
        pos = s.find(t)
        if pos != -1 and (best is None or pos < best[0]):
            best = (pos, t)
    return best[1] if best else None


# ---------- 사건 유형 ----------
CIVIL = {"가합", "가단", "가소", "나", "다", "머", "차", "카", "라", "마"}
CRIMINAL = {"고합", "고단", "고정", "고약", "노", "도", "초", "감고", "감노"}
FAMILY = {"드단", "드합", "느단", "느합", "르", "므", "즈"}
ADMIN = {"구합", "구단", "누", "두"}


def case_code(number):
    if not number:
        return ""
    m = re.search(r"\d{4}([가-힣]{1,4})", number)
    return m.group(1) if m else ""


def classify(case_number):
    code = case_code(case_number)
    if code in CIVIL:
        return "민사"
    if code in CRIMINAL:
        return "형사"
    if code in FAMILY:
        return "가사"
    if code in ADMIN:
        return "행정"
    return None


def merge_fields(info, text, first_page):
    """text에서 아직 못 찾은 항목만 채운다."""
    if not info.get("법원"):
        info["법원"] = find_court(text)
    if not info.get("사건번호"):
        cases = find_cases(text, allow_fallback=first_page)
        if cases:
            info["사건번호"] = cases[0][0]
            info["사건명"] = cases[0][1] or None
            info["추가사건"] = " / ".join((n + " " + nm).strip() for n, nm in cases[1:])
            info["사건수"] = len(cases)
            info["_cases"] = [n for n, _ in cases]
    if not info.get("선고일"):
        date = find_judgment_date(text)
        if date:
            info["선고일"] = "%d-%02d-%02d" % date
            info["연도"] = date[0]


def missing_fields(info):
    return [k for k in ("법원", "사건번호", "선고일", "유형") if not info.get(k)]


def sanity_problems(info):
    problems = []
    year = info.get("연도")
    if year and not (1950 <= year <= datetime.now().year + 1):
        problems.append("선고연도 이상")
    number = info.get("사건번호")
    if year and number:
        if int(number[:4]) > year:
            problems.append("사건연도가 선고연도보다 늦음")
    return problems


def extract_info(pdf_path):
    pages = extract_pages(pdf_path)
    if not pages:
        return {"파일": pdf_path, "상태": "오류: 빈 PDF"}
    total_chars = sum(len(p) for p in pages)
    info = {"파일": pdf_path, "글자수": total_chars, "페이지수": len(pages)}

    if total_chars >= 50:
        info["방식"] = "텍스트"
        max_pages = min(3, len(pages))

        def get_page(i):
            return pages[i]
    else:
        info["방식"] = "OCR"
        max_pages = min(2, len(pages))
        cache = {}

        def get_page(i):
            if i not in cache:
                cache[i] = ocr_page(pdf_path, i)
            return cache[i]

    first = get_page(0)
    info["서류"] = doc_kind(first)
    info["법원주변"] = court_context(first)
    merge_fields(info, first, True)

    page_no = 1
    while page_no < max_pages and not (info.get("법원") and info.get("사건번호") and info.get("선고일")):
        merge_fields(info, get_page(page_no), False)
        page_no += 1
    info["읽은페이지"] = page_no
    info["유형"] = classify(info.get("사건번호"))

    notes = [m + " 없음" for m in missing_fields(info)] + sanity_problems(info)
    kind = info.get("서류")
    if kind is None:
        notes.append("서류종류 불명")
    elif kind not in JUDGMENT_KINDS:
        notes.append("판결문 아님 의심(" + kind + ")")
    types = {classify(n) for n in info.get("_cases", [])}
    if len(types) > 1:
        notes.append("사건유형 혼재")

    if notes:
        info["상태"] = "검토 필요 (" + ", ".join(notes) + ")"
    elif info["방식"] == "OCR":
        info["상태"] = "OCR확인필요"   # OCR은 한 글자 오인식이 가능하므로 사람이 확인
    else:
        info["상태"] = "정상"
    return info


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def collect_pdfs(args):
    targets = []
    for arg in args:
        if os.path.isdir(arg):
            for root, _, files in os.walk(arg):
                for name in sorted(files):
                    if name.lower().endswith(".pdf"):
                        targets.append(os.path.join(root, name))
        elif arg.lower().endswith(".pdf"):
            targets.append(arg)
    return targets


def main():
    if len(sys.argv) < 2:
        print("사용법: PDF가 든 폴더(또는 PDF 파일)를 이 프로그램 위로 끌어다 놓으세요.")
        return

    targets = collect_pdfs(sys.argv[1:])
    if not targets:
        print("PDF 파일을 찾지 못했습니다.")
        return

    print(f"PDF {len(targets)}개를 분석합니다. (스캔본은 파일당 몇 초 걸립니다)")
    rows = []
    started = time.time()
    for index, path in enumerate(targets, start=1):
        t0 = time.time()
        try:
            info = extract_info(path)
        except Exception as e:
            info = {"파일": path, "상태": "오류: " + type(e).__name__}
        rows.append(info)
        print(f"  {index}/{len(targets)} 처리 ({time.time() - t0:.1f}초)")
    total_sec = time.time() - started

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = app_dir()

    detail_path = os.path.join(out_dir, f"분석결과_{stamp}.csv")
    fields = ["파일", "방식", "페이지수", "읽은페이지", "글자수", "법원", "사건번호", "사건명",
              "추가사건", "사건수", "선고일", "연도", "유형", "서류", "상태", "법원주변"]
    with open(detail_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore", restval="")
        writer.writeheader()
        writer.writerows(rows)

    status_count = Counter(r.get("상태", "").split(" (")[0] for r in rows)
    type_count = Counter(r.get("유형") or "미분류" for r in rows)
    method_count = Counter(r.get("방식", "-") for r in rows)
    summary_path = os.path.join(out_dir, f"공유용요약_{stamp}.txt")
    with open(summary_path, "w", encoding="utf-8") as f:
        f.write(f"전체 {len(rows)}개, 총 {total_sec:.0f}초\n\n[상태별]\n")
        for key, value in status_count.most_common():
            f.write(f"  {key}: {value}\n")
        f.write("\n[방식별]\n")
        for key, value in method_count.most_common():
            f.write(f"  {key}: {value}\n")
        f.write("\n[유형별]\n")
        for key, value in type_count.most_common():
            f.write(f"  {key}: {value}\n")
        f.write("\n[개별: 번호 | 상태 | 방식 | 법원 | 부호 | 사건수 | 서류 | 읽은페이지 | 글자수]\n")
        for n, r in enumerate(rows, start=1):
            f.write(
                f"  {n} | {r.get('상태', '')} | {r.get('방식', '-')} | "
                f"{r.get('법원') or '-'} | {case_code(r.get('사건번호')) or '-'} | "
                f"{r.get('사건수', '-')} | {r.get('서류') or '-'} | "
                f"{r.get('읽은페이지', '-')} | {r.get('글자수', '-')}\n"
            )

    print()
    print(f"완료 (총 {total_sec:.0f}초)")
    print("상세 결과:", detail_path)
    print("공유용 요약:", summary_path)


if __name__ == "__main__":
    main()
    input("\n엔터를 누르면 종료됩니다.")