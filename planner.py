"""분석 결과 + 설정 -> 예정 폴더·예정 파일명을 계산한다. 파일은 건드리지 않는다."""
import os
import re

from case_codes import classify_detail

REVIEW_FOLDER = "검토 필요"
# 집행·경매, 회생·파산은 '따로 분리'를 켜지 않으면 민사 폴더에 포함된다
SPECIAL_TYPES = ("집행·경매", "회생·파산")
BASE_TYPES = ("민사", "형사", "가사", "행정", "특허", "헌법재판", "감치")
ALL_TYPES = BASE_TYPES + SPECIAL_TYPES
FOLDER_ORDERS = [("유형", "연도"), ("연도", "유형"), ("유형", "법원", "연도")]
NAME_ORDER = ("연도", "법원", "사건번호", "사건명")
# 세부 설정(끌어서 순서 정하기)에서 고를 수 있는 항목
FOLDER_ITEMS = ("유형", "세분류", "심급", "법원", "연도", "사건명")
NAME_ITEMS = ("연도", "법원", "사건번호", "사건명", "선고일", "유형", "세분류", "심급", "원고측", "피고측")
OTHER_REASON = "기타 분류(분류표에 없는 사건)"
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


def title_folder(text):
    """사건명을 폴더 이름으로 쓰기 좋게 정리한다. 공백 제거, 끝의 '등' 제거, 30자까지."""
    t = re.sub(r"\s+", "", clean(text))
    if len(t) > 1:
        t = re.sub(r"등$", "", t)
    return t.strip(" .,·-")[:30].rstrip(" .")


def folder_keys(order, use_sub=False, use_level=False, use_title=False):
    """폴더 단계 목록. 세부 종류·심급은 '유형' 바로 뒤에, 사건명은 맨 마지막에 넣는다."""
    keys = []
    for key in order:
        keys.append(key)
        if key == "유형":
            if use_sub:
                keys.append("세분류")
            if use_level:
                keys.append("심급")
    if use_title:
        keys.append("사건명")
    return keys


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
        return _fail(s, original_name, OTHER_REASON)
    if not year:
        return _fail(s, original_name, "연도를 알 수 없음")

    detail = classify_detail(row.get("사건번호")) or {}
    sub = detail.get("세분류") or ""
    level = detail.get("심급") or ""
    folder_type = type_
    if type_ in SPECIAL_TYPES and not s.get("split_special"):
        folder_type = "민사"            # 민사 폴더에 포함
        sub = (type_ + " - " + sub) if sub else type_
    if folder_type not in s["types"]:
        return _result("skip", "(옮기지 않음: 유형 미선택)", "", folder_type + " 유형이 선택되지 않음")

    values = {"유형": folder_type, "세분류": clean(sub), "심급": clean(level),
              "연도": year, "법원": court, "사건명": title_folder(row.get("사건명"))}
    if s.get("custom_folder") is not None:       # 세부 설정: 끌어서 정한 순서
        keys = list(s["custom_folder"])
    else:
        keys = folder_keys(FOLDER_ORDERS[s["folder_mode"]],
                           s.get("use_sub", False), s.get("use_level", False),
                           s.get("use_title", False))
    folder_parts = []
    for key in keys:
        value = values[key]
        if key in ("세분류", "심급") and value in ("", "-"):
            continue                      # 해당 없는 단계는 건너뜀
        if not value:
            return _fail(s, original_name, key + " 항목이 비어 있음")
        folder_parts.append(value)
    folder = "/".join(folder_parts)

    if s.get("keep_name"):
        return _result("move", folder, original_name, "원래 파일명 유지")

    name_values = {"연도": year, "법원": court, "사건번호": number, "사건명": title,
                   "선고일": clean(row.get("선고일")), "유형": folder_type,
                   "세분류": clean(sub), "심급": clean(level),
                   "원고측": clean(row.get("원고측"), 40), "피고측": clean(row.get("피고측"), 40)}
    if s.get("custom_name") is not None:         # 세부 설정: 끌어서 정한 순서
        order = list(s["custom_name"])
    else:
        order = [k for k in NAME_ORDER if k in s["name_parts"]]
    pieces = []
    for key in order:
        value = name_values[key]
        if key in ("세분류", "심급") and value in ("", "-"):
            continue
        if not value:
            return _fail(s, original_name, "파일명에 넣을 " + key + " 항목이 비어 있음")
        pieces.append(value)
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
