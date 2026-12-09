import csv
import os
import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime

import pypdfium2 as pdfium

from case_codes import case_code, classify, classify_detail

# pdfium은 여러 스레드에서 동시에 쓰면 프로그램이 죽을 수 있다.
# 분석(작업 스레드)과 미리보기(화면 스레드)가 이 잠금을 함께 써서 한 번에 하나만 쓰게 한다.
PDFIUM_LOCK = threading.RLock()

os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

_ocr_engine = None
DET_MODEL = "PP-OCRv5_mobile_det"   # 글자 위치 찾기 모델. 'PP-OCRv5_server_det'는 더 정확하지만 느리다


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
        det, rec = DET_MODEL, "korean_PP-OCRv5_mobile_rec"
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
    with PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(pdf_path)
        try:
            pages = []
            for i in range(len(pdf)):
                page = pdf[i]
                textpage = page.get_textpage()
                pages.append(textpage.get_text_range())
                textpage.close()
                page.close()
        finally:
            pdf.close()
    return pages


class OcrText(str):
    """OCR 글자. 보통 문자열처럼 쓰고, 줄마다 OCR이 매긴 확신도(0~1)를 scores에 함께 담는다."""
    scores = ()


MIN_HANGUL = 30   # 한 페이지에서 한글이 이보다 적게 읽히면 뒤집힌 페이지일 수 있어 돌려서 다시 읽는다


def _run_ocr(image):
    import numpy as np
    texts, scores = [], []
    for r in get_ocr().predict(np.array(image)):
        texts += list(r["rec_texts"])
        scores += [float(x) for x in r["rec_scores"]]
    text = OcrText("\n".join(texts))
    text.scores = tuple(zip(texts, scores))
    return text


def _hangul_count(text):
    return len(re.findall(r"[가-힣]", text))


def ocr_page(pdf_path, index):
    """PDF의 index번째 페이지(0부터)를 그림으로 바꿔 OCR한다."""
    with PDFIUM_LOCK:                       # OCR 자체는 잠금 밖에서 해서 미리보기가 기다리지 않게
        pdf = pdfium.PdfDocument(pdf_path)
        try:
            page = pdf[index]
            image = page.render(scale=3).to_pil().convert("RGB")
            page.close()
        finally:
            pdf.close()
    text = _run_ocr(image)
    if _hangul_count(text) < MIN_HANGUL:
        # 거꾸로 스캔된 페이지는 거의 읽히지 않는다. 180도 돌려 한 번 더 읽고 더 많이 읽힌 쪽을 쓴다.
        turned = _run_ocr(image.rotate(180))
        if _hangul_count(turned) > _hangul_count(text):
            return turned
    return text


def squash(text):
    """모든 공백과 줄바꿈을 없앤다. '판 결 선 고'를 '판결선고'로 만들기 위해."""
    return re.sub(r"\s+", "", text)


# ---------- 법원명 ----------
REGIONS = ["서울중앙", "서울동부", "서울남부", "서울북부", "서울서부", "서울", "부산",
           "대구", "인천", "광주", "대전", "울산", "수원", "의정부", "춘천", "청주",
           "전주", "창원", "제주"]
COURT_RE = re.compile(
    "(?:(?:" + "|".join(REGIONS) + ")(?:지방법원|가정법원|고등법원|행정법원|회생법원)"
    "(?:[가-힣]{2,4}지원)?|특허법원|대법원|헌법재판소)"
)


COURT_KINDS = ["지방", "가정", "고등", "행정", "회생"]
# 지역 + 두 글자 + '법원'과 비슷한 두 글자. '대전고둥법원', '수원지밤법윈' 같은 OCR 오독을 잡는다
FUZZY_COURT_RE = re.compile("^(" + "|".join(REGIONS) + ")([가-힣]{2})([가-힣]{2})$")
HEADER_LINES = 6       # 법원명은 첫 페이지 맨 위 몇 줄 안에 있다


def _fuzzy_court(line):
    """한 줄 전체가 법원명처럼 생겼으면 가장 비슷한 정식 법원명으로 고친다."""
    s = squash(line).lstrip(":·.")
    if 2 <= len(s) <= 4 and s.startswith("대") and s.endswith("원") and ("법" in s or "범" in s):
        return "대법원"
    m = FUZZY_COURT_RE.match(s)
    if not m:
        return None
    region, kind, tail = m.groups()
    if sum(a == b for a, b in zip(tail, "법원")) < 1:
        return None
    # 두 글자 중 한 글자 이상 같은 법원 종류만 인정 (예: '고둥' -> '고등')
    scores = [(sum(a == b for a, b in zip(kind, k)), k) for k in COURT_KINDS]
    score, best = max(scores)
    if score < 1 or [s_ for s_, _ in scores].count(score) > 1:
        return None
    return region + best + "법원"


def find_court(text):
    # 1) 맨 위 몇 줄에서 정확히, 2) 맨 위에서 한 글자 틀린 것까지, 3) 문서 전체에서 정확히.
    # 본문에 인용된 원심 법원(예: '대전지방법원 2024.5.31. 선고')을 집지 않으려고 맨 위를 먼저 본다.
    header = [ln for ln in text.splitlines() if ln.strip()][:HEADER_LINES]
    for line in header:
        m = COURT_RE.search(squash(line))
        if m:
            return m.group(0)
    for line in header:
        court = _fuzzy_court(line)
        if court:
            return court
    m = COURT_RE.search(squash(text))
    return m.group(0) if m else None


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


# OCR은 '2026. 4. 22.'을 '2026 4.22', '2026,10 21'처럼 읽기도 한다
LOOSE_DATE_RE = re.compile(r"((?:19|20)\d{2})\s*[.,년]?\s*(\d{1,2})\s*[.,월]?\s*(\d{1,2})(?!\d)")
DATE_ONLY_LINE_RE = re.compile(r"^\W*((?:19|20)\d{2})\s*[.,년]?\s*(\d{1,2})\s*[.,월]?\s*(\d{1,2})\s*[.일]?\s*$")
# 판사 서명란. OCR이 자주 잘못 읽는 모양(관사, 탄사, 재관장 등)도 함께 본다
SIGNER_RE = re.compile(r"판사|관사|탄사|재판장|재관장|재단장|재판상|사법보좌관|대법관|재판관")
LABEL_WINDOW = 3       # '선고' 라벨 위아래 몇 줄까지 날짜를 찾을지
LABEL_MAX_LEN = 8      # 날짜를 뺀 라벨 줄의 최대 글자 수 ('판결선고', '선고일:' 등)
SIGNER_WINDOW = 6      # 날짜 아래 몇 줄 안에 판사 서명이 있어야 하는지


def _valid_date(y, mo, d):
    return 1950 <= y <= datetime.now().year + 1 and 1 <= mo <= 12 and 1 <= d <= 31


def _line_date(line, whole_line=False):
    m = (DATE_ONLY_LINE_RE if whole_line else LOOSE_DATE_RE).search(line)
    if not m:
        return None
    date = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return date if _valid_date(*date) else None


def find_judgment_date(text):
    """'선고' 라벨 바로 옆의 날짜를 찾는다."""
    s = squash(text)
    for m in DATE_RE.finditer(s):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if _valid_date(y, mo, d):
            return y, mo, d
    # 표 모양 첫 페이지는 OCR이 라벨과 날짜를 다른 줄로, 때로는 날짜를 먼저 읽는다.
    # 예) '2026.11.28' 다음 줄에 '관결선고'. 라벨에서 가장 가까운 줄의 날짜를 고르고,
    # 거리가 같으면 늦은 날짜(변론종결일보다 선고일이 늦다)를 고른다.
    lines = [ln.strip() for ln in text.splitlines()]
    best = None
    for i, line in enumerate(lines):
        # '판결선고'처럼 짧은 라벨 줄만 본다. '2025.3.12. 선고 2025고단1 판결' 같은
        # 본문 문장(원심 인용 등)의 '선고'는 이 판결의 선고일이 아니다.
        label = LOOSE_DATE_RE.sub("", squash(line))
        if "선고" not in label or len(label) > LABEL_MAX_LEN:
            continue
        for j in range(max(0, i - LABEL_WINDOW), min(len(lines), i + LABEL_WINDOW + 1)):
            date = _line_date(lines[j])
            rest = LOOSE_DATE_RE.sub("", squash(lines[j]))
            # 날짜만 있거나 라벨과 날짜만 있는 짧은 줄만 쓴다(본문 문장 속 날짜 제외).
            # '변론종결 2026.8.5'처럼 종결 라벨이 붙은 날짜도 뺀다.
            if len(rest) > LABEL_MAX_LEN or ("결" in rest and "선고" not in rest):
                continue
            if date:
                key = (abs(j - i), tuple(-x for x in date))
                if best is None or key < best[0]:
                    best = (key, date)
        if best:
            return best[1]
    return None


def find_signed_date(text):
    """결정문처럼 '선고' 라벨이 없을 때: 판사 서명 바로 위에 날짜만 있는 줄을 찾는다.
    여러 개면 문서에서 가장 뒤의 것을 쓴다."""
    lines = [ln.strip() for ln in text.splitlines()]
    found = None
    for i, line in enumerate(lines):
        date = _line_date(line, whole_line=True)
        if date and any(SIGNER_RE.search(squash(x)) for x in lines[i + 1:i + 1 + SIGNER_WINDOW]):
            found = date
    return found


# ---------- 당사자(원고 측·피고 측) ----------
# 호칭 -> 어느 쪽인지. '원고, 항소인'처럼 둘이 붙으면 앞의 것을 따른다.
PARTY_SIDES = {
    "원고": "원고측", "채권자": "원고측", "신청인": "원고측", "청구인": "원고측",
    "항고인": "원고측", "검사": "원고측",
    "피고": "피고측", "피고인": "피고측", "채무자": "피고측", "피신청인": "피고측",
    "피청구인": "피고측", "상대방": "피고측",
}
# OCR이 호칭을 자주 잘못 읽는 모양 -> 원래 호칭
LABEL_MISREADS = {"피고민": "피고인", "피고안": "피고인", "겁사": "검사", "검샤": "검사",
                  "원교": "원고", "뭔고": "원고", "윈고": "원고", "피교": "피고", "채권지": "채권자", "채무지": "채무자"}
_LABELS = sorted([lab + "들" for lab in PARTY_SIDES] + list(PARTY_SIDES) + list(LABEL_MISREADS),
                 key=len, reverse=True)
# 이름이 아닌 줄(주소, 대리인, 대표자, 항소인 같은 두 번째 호칭 등)
_NOT_NAME_RE = re.compile(
    r"^(?:주소|주거|등록기준지|본점|송달장소|최후주소|소송대|법정대리인|대표이사|대표자|"
    r"담당변호사|변호사|법무법인|변호인|사건본인|제3채무자|소유자|원고들소송|피고들소송|"
    r"피?항소인|피?상고인|소송수행자|[겸검]소유자|및)")
_STOP_ROLE_RE = re.compile(r"^(?:사건본인|소송대|법정대리인|변호인|제3채무자)")
# '광주광역시 동구청장'처럼 기관장이 당사자인 경우(주소처럼 보여도 이름으로 본다)
_OFFICIAL_RE = re.compile(r"(?:시장|구청장|군수|도지사|청장|장관|위원장|교육감|교육장|세무서장|지사장)$")
_ADDRESS_RE = re.compile(r"특별시|광역시|특별자치|[가-힣]+도[가-힣]+시|[가-힣]+시[가-힣]+구|[가-힣]{1,6}(?:로|길)\d")
_HEADER_END_RE = re.compile(r"^(?:주문|주분|변론종결|판결선고|이유|청구취지|신청취지)")
PARTY_SEARCH_LINES = 6   # 호칭 아래 몇 줄 안에서 이름을 찾을지


def _spaced(word):
    """'겸소유자' -> '겸 소 유 자'처럼 글자 사이에 공백이 있어도 맞는 정규식."""
    return r"\s*".join(word)


# 호칭 뒤에 붙는 두 번째 호칭. 이걸 떼어야 이름이 나온다
_SECOND_ROLES = ["피항소인", "항소인", "피상고인", "상고인", "피항고인", "항고인", "반소피고", "반소원고",
                 "겸소유자", "검소유자", "소유자"]
# '원고, 피항소인', '원고(반소피고)', '채무자 겸 소유자'처럼 쉼표·괄호·공백 뒤에 붙는 경우 모두
_SECOND_ROLE_RE = re.compile(r"^(?:[,\s:(（]*(?:" + "|".join(_spaced(w) for w in _SECOND_ROLES)
                             + r")[)）]?)+[\s,:]*")


def _label_at(s):
    for lab in _LABELS:
        if s.startswith(lab):
            return lab
    return None


def _is_label_prefix(s):
    """s가 어떤 호칭의 앞부분이면(예: '피', '채권', '피고'->'피고인') True."""
    return any(lab.startswith(s) and lab != s for lab in _LABELS)


def _clean_party(text):
    s = re.sub(r"^[\s:;·.,]+", "", text)
    s = re.sub(r"^\d+\s*[.)]\s*", "", s)               # '1.홍길동' -> '홍길동'
    s = re.split(r"[(,（{\[]", s)[0].strip()            # 주민번호·직업 등 뒤를 자른다
    s = re.sub(r"주식회사(?=\S)", "주식회사 ", s)
    s = re.sub(r"(?<=\S)주식회사", " 주식회사", s)
    return s.strip(" .:")


def _name_ok(line):
    s = squash(line).lstrip(":;·.")
    if re.fullmatch(r"[A-Z](?:\(.*)?", s):
        return True                                     # 'A', 'B (980622-…)'처럼 가린 이름
    name_part = re.split(r"[(,（{\[]", s)[0]
    if len(s) < 2 or _NOT_NAME_RE.match(s):
        return False
    if _ADDRESS_RE.search(s) and not _OFFICIAL_RE.search(name_part):
        return False
    if s in ("문서", "가상", "가생") or "시스템테스트" in s:
        return False
    if CASE_RE.search(s) or COURT_RE.search(s) or s in TITLES or s in ("사건", "판결", "결정"):
        return False                                    # 사건번호·법원명·제목 줄
    if len(name_part) > 25 or re.search(r"(?:한다|하라|이다)\.?$", name_part):
        return False                                    # 이름이 아니라 판결 문장
    # 한글이 있거나, 'A (980622-…)'처럼 영문 한 글자로 가린 이름
    return bool(re.search(r"[가-힣]", s) or re.match(r"[A-Z]\(", s))


def _bare(line):
    return squash(line).strip(":;'\"`.,·")


def _drop_chars(line, n):
    """줄 앞의 잡티를 떼고, 공백이 아닌 글자 n개(호칭 부분)를 지운 나머지를 돌려준다."""
    s = line.strip().lstrip(":;'\"`.,·")
    i = 0
    while n > 0 and i < len(s):
        if not s[i].isspace():
            n -= 1
        i += 1
    return s[i:].strip()


_PIECE_RE = re.compile(r"^[원고피인채권무자신청상대방구들]{1,2}$")


def _side_from_pieces(pieces):
    """한 글자씩 흩어진 호칭 조각들로 어느 쪽인지 정한다. 모르면 None."""
    chars = set("".join(pieces))
    if "피" in chars:
        return "피고측"
    if chars & set("원권신청"):
        return "원고측"
    if "무" in chars:
        return "피고측"
    return None


def _fill_from_pieces(lines, result):
    """'권 / 자 / 홍길동 / 채'처럼 호칭 조각이 이름 위아래에 흩어진 경우를 위한 두 번째 확인."""
    used = set(result.values())
    for k, line in enumerate(lines):
        if len(result) == 2:
            break
        if _PIECE_RE.match(_bare(line)) or not _name_ok(line):
            continue
        name = _clean_party(line)
        if not name or name in used:
            continue
        pieces = [_bare(lines[x]) for x in range(max(0, k - 2), min(len(lines), k + 2))
                  if x != k and _PIECE_RE.match(_bare(lines[x]))]
        side = _side_from_pieces(pieces)
        if side and side not in result:
            result[side] = name
            used.add(name)


def find_parties(text):
    """첫 페이지 머리 부분에서 {'원고측': '홍길동 외 1명', '피고측': ...}을 찾는다."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    end = next((i for i, ln in enumerate(lines) if _HEADER_END_RE.match(squash(ln))), min(len(lines), 40))
    lines = lines[:end]
    result = {}
    i = 0
    while i < len(lines):
        # OCR은 '원 / 고', '피 / 고 / 인'처럼 호칭을 한 글자씩 나눠 읽기도 해서, 앞부분이면 다음 줄과 붙여 본다
        combined, j = _bare(lines[i]), i
        while j + 1 < len(lines) and _is_label_prefix(combined):
            nxt = combined + _bare(lines[j + 1])
            if not (_label_at(nxt) or _is_label_prefix(nxt)):
                break
            combined, j = nxt, j + 1
        label = _label_at(combined)
        if not label:
            i += 1
            continue
        base = LABEL_MISREADS.get(label, label)
        side = PARTY_SIDES.get(base) or PARTY_SIDES[base[:-1]]      # '원고들' -> '원고'
        if side in result:
            i = j + 1
            continue
        if base == "검사":
            result[side] = "검사"
            i = j + 1
            continue
        names = []
        # 이름 부분은 원래 줄에서 잘라 띄어쓰기를 살린다('울산광역시 남구청장')
        last = _bare(lines[j])
        rest = _drop_chars(lines[j], len(label) - (len(combined) - len(last))).lstrip(",:; ")
        rest = _SECOND_ROLE_RE.sub("", rest)   # '원고, 피항소인 홍길동', '채무자 겸 소유자 홍길동'
        if rest and not _label_at(rest) and _name_ok(rest):
            names.append(_clean_party(rest))
        k = j + 1
        while k < len(lines) and k <= j + PARTY_SEARCH_LINES:
            s = squash(lines[k])
            if _label_at(s.lstrip(":")) or (len(s) <= 2 and _is_label_prefix(s)):
                break                                  # 다음 당사자 호칭
            if names and _STOP_ROLE_RE.match(s.lstrip(":")):
                break                                  # 사건본인·대리인은 당사자가 아니다
            if _name_ok(lines[k]):
                numbered = re.match(r"^:?\d+\s*[.)]", s)
                if not names or numbered:
                    names.append(_clean_party(lines[k]))
                elif names:
                    break
            k += 1
        if not names and i > 0 and _name_ok(lines[i - 1]) and not _label_at(squash(lines[i - 1])):
            # '홍길동(990828-…)' 다음 줄에 '피고인'처럼 이름이 호칭보다 먼저 읽힌 경우
            names.append(_clean_party(lines[i - 1]))
        names = [n for n in names if n]
        if names:
            result[side] = names[0] + (f" 외 {len(names) - 1}명" if len(names) > 1 else "")
        i = j + 1
    if len(result) < 2:
        _fill_from_pieces(lines, result)
    return result


# ---------- 서류 종류 ----------
TITLES = ["항소이유서", "상고이유서", "준비서면", "답변서", "소장", "청구취지",
          "변론조서", "지급명령", "약식명령", "이행권고결정", "보정명령", "판결", "결정", "심판"]
# 지급명령·약식명령·이행권고결정은 확정되면 판결과 같은 효력이 있어 함께 정리한다
JUDGMENT_KINDS = {"판결", "결정", "심판", "지급명령", "약식명령", "이행권고결정"}


def doc_kind(text):
    """첫 페이지 맨 앞쪽에서 가장 먼저 나오는 서류 제목을 찾는다."""
    s = squash(text)[:600]
    best = None
    for t in TITLES:
        pos = s.find(t)
        if pos != -1 and (best is None or pos < best[0]):
            best = (pos, t)
    return best[1] if best else None


def merge_fields(info, text, first_page):
    """text에서 아직 못 찾은 항목만 채운다."""
    if not info.get("법원"):
        info["법원"] = find_court(text)
        # 고쳐 읽은 법원명이 글자 그대로 문서에 없으면 추정한 것이다(예: '대전고둥법원' -> '대전고등법원')
        if info["법원"] and info["법원"] not in squash(text):
            info["_법원추정"] = True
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
    info.update(find_parties(first))     # 원고측·피고측 (못 찾아도 '검토 필요'로 보내지 않는다)
    merge_fields(info, first, True)

    page_no = 1
    while page_no < max_pages and not (info.get("법원") and info.get("사건번호") and info.get("선고일")):
        merge_fields(info, get_page(page_no), False)
        page_no += 1
    if not info.get("선고일"):
        # 결정문 등은 날짜가 끝의 판사 서명 위에만 있다. 마지막 페이지까지 이어서 본다.
        read = [get_page(i) for i in range(page_no)]
        last = len(pages) - 1
        if last >= page_no:
            read.append(get_page(last))
        date = find_signed_date("\n".join(read))
        if date:
            info["선고일"] = "%d-%02d-%02d" % date
            info["연도"] = date[0]
            info["선고일근거"] = "서명란"
    info["읽은페이지"] = page_no
    info["유형"] = classify(info.get("사건번호"))
    if info["유형"] == "형사" and not info.get("원고측"):
        info["원고측"] = "검사"          # 형사 사건의 상대편은 언제나 검사
    detail = classify_detail(info.get("사건번호")) or {}
    info["세분류"] = detail.get("세분류")
    info["심급"] = detail.get("심급")

    notes = []
    for m in missing_fields(info):
        if m == "유형":
            if info.get("사건번호"):
                notes.append("기타 분류(분류표에 없는 사건)")
            # 사건번호가 없어서 유형도 없는 경우는 '사건번호 없음'으로 충분하다
        else:
            notes.append(m + " 없음")
    notes += sanity_problems(info)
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
        # OCR은 한 글자 오인식이 가능하다. 아래 교차 확인을 모두 통과해야 '정상'으로 본다.
        doubts = ocr_doubts(info, [cache[i] for i in sorted(cache)])
        info["상태"] = "OCR확인필요 (" + ", ".join(doubts) + ")" if doubts else "정상"
    else:
        info["상태"] = "정상"
    return info


OCR_SCORE_MIN = 0.90   # 사건번호·선고일 줄의 OCR 확신도가 이보다 낮으면 사람이 확인
SUPREME_LEVELS = ("상고심", "재항고심", "특별항고")   # 대법원이 맡는 심급


def court_level_mismatch(info):
    """법원과 사건부호의 심급이 어긋나면 True. 예) 대법원인데 항소심 부호('누'), 상고심 부호인데 지방법원."""
    court, level = info.get("법원") or "", info.get("심급") or ""
    if court == "대법원":
        return level == "항소심"
    return level.startswith(SUPREME_LEVELS) and court != "헌법재판소"


def field_scores(info, texts):
    """사건번호와 선고일이 적힌 줄의 OCR 확신도 중 가장 낮은 값. 줄을 못 찾으면 None."""
    number = info.get("사건번호") or ""
    serial = re.search(r"\d+$", number)
    date = tuple(int(x) for x in (info.get("선고일") or "").split("-")) if info.get("선고일") else None
    found = []
    for text in texts:
        for line, score in getattr(text, "scores", ()):
            s = squash(line)
            if number and (number in s or (serial and len(serial.group()) >= 3 and serial.group() in s
                                           and number[:4] in s)):
                found.append(score)
            elif date and _line_date(line) == date:
                found.append(score)
    return min(found) if found else None


def ocr_doubts(info, texts):
    doubts = []
    if info.get("_법원추정"):
        doubts.append("법원명 추정")
    if court_level_mismatch(info):
        doubts.append("법원과 사건부호 불일치")
    score = field_scores(info, texts)
    info["인식점수"] = None if score is None else round(score, 3)
    if score is not None and score < OCR_SCORE_MIN:
        doubts.append("글자 인식 불확실")
    return doubts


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
              "추가사건", "사건수", "선고일", "연도", "유형", "세분류", "심급", "서류",
              "원고측", "피고측", "상태"]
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