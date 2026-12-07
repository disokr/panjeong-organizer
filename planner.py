"""분석 결과 + 설정 -> 예정 폴더·예정 파일명을 계산한다. 파일은 건드리지 않는다."""
import os
import re

REVIEW_FOLDER = "검토 필요"
ALL_TYPES = ("민사", "형사", "가사", "행정")
FOLDER_ORDERS = [("유형", "연도"), ("연도", "유형"), ("유형", "법원", "연도")]
NAME_ORDER = ("연도", "법원", "사건번호", "사건명")
_INVALID = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def clean(text, max_len=None):
    """Windows 파일명에 쓸 수 없는 글자를 없애고 공백을 정리한다."""
    text = _INVALID.sub(" ", text or "")
    text = re.sub(r"\s+", " ", text).strip(" .")
    if max_len and len(text) > max_len:
        text = text[:max_len].rstrip(" .")
    return text


def find_year(text):
    m = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", text or "")
    return m.group(1) if m else ""


def _result(action, folder="", name="", reason=""):
    return {"action": action, "folder": folder, "name": name, "reason": reason}


def _fail(s, original_name, reason):
    if s["fail_mode"] == 0:
        return _result("review", REVIEW_FOLDER, original_name, reason)
    return _result("skip", "(옮기지 않음)", "", reason)


def plan_one(row, s, original_name):
    status = (row.get("상태") or "").strip()
    if status in ("", "대기"):
        return _result("none")
    if status.startswith("오류"):
        return _result("skip", "(옮기지 않음)", "", "분석 중 오류가 났음")

    type_ = (row.get("유형") or "").strip()
    court = clean(row.get("법원"))
    number = clean(row.get("사건번호"))
    title = clean(row.get("사건명"), 60)
    year_source = row.get("선고일") if s["year_mode"] == 0 else row.get("사건번호")
    year = find_year(year_source)

    if status.startswith("검토"):
        return _fail(s, original_name, "분석 결과가 불확실함(검토 필요 상태)")
    if type_ not in ALL_TYPES:
        return _fail(s, original_name, "사건 유형을 알 수 없음")
    if not year:
        return _fail(s, original_name, "연도를 알 수 없음")
    if type_ not in s["types"]:
        return _result("skip", "(옮기지 않음: 유형 미선택)", "", type_ + " 유형이 선택되지 않음")

    values = {"유형": type_, "연도": year, "법원": court}
    folder_parts = []
    for key in FOLDER_ORDERS[s["folder_mode"]]:
        if not values[key]:
            return _fail(s, original_name, key + " 항목이 비어 있음")
        folder_parts.append(values[key])
    folder = "/".join(folder_parts)

    name_values = {"연도": year, "법원": court, "사건번호": number, "사건명": title}
    pieces = []
    for key in NAME_ORDER:
        if key in s["name_parts"]:
            if not name_values[key]:
                return _fail(s, original_name, "파일명에 넣을 " + key + " 항목이 비어 있음")
            pieces.append(name_values[key])
    if not pieces:
        return _result("move", folder, original_name, "파일명 항목이 선택되지 않아 원래 이름 유지")
    stem = clean(s["sep"].join(pieces), 120)
    if not stem:
        return _fail(s, original_name, "만들 파일명이 비어 있음")
    return _result("move", folder, stem + ".pdf", "")


def build_plans(rows, original_names, s):
    """모든 줄의 계획을 만들고, 같은 폴더 안에서 이름이 겹치면 번호를 붙인다."""
    plans = [plan_one(r, s, n) for r, n in zip(rows, original_names)]
    used = set()
    for p in plans:
        if p["action"] not in ("move", "review") or not p["name"]:
            continue
        stem, ext = os.path.splitext(p["name"])
        candidate = p["name"]
        n = 1
        while (p["folder"].lower(), candidate.lower()) in used:
            n += 1
            candidate = f"{stem} ({n}){ext}"
        used.add((p["folder"].lower(), candidate.lower()))
        if candidate != p["name"]:
            p["name"] = candidate
            p["reason"] = (p["reason"] + " / " if p["reason"] else "") + "같은 이름이 있어 번호를 붙임"
    return plans