"""파일 복사·이동·되돌리기. 화면과 상관없는 부분만 모아 둔 파일.

원칙: 원본은 확인이 끝나기 전에는 절대 지우지 않는다. 덮어쓰지 않는다.
"""
import csv
import filecmp
import os
import shutil

LOG_HEADER = ["원본", "저장된 위치", "결과", "방식"]


def copy_one(src, root, folder, name):
    """원본을 복사한다. 절대 덮어쓰지 않는다. (결과 문구, 대상 경로)를 돌려준다."""
    dest_dir = os.path.join(root, *folder.split("/"))
    os.makedirs(dest_dir, exist_ok=True)
    stem, ext = os.path.splitext(name)
    n = 1
    while True:
        candidate = name if n == 1 else f"{stem} ({n}){ext}"
        target = os.path.join(dest_dir, candidate)
        if not os.path.exists(target):
            break
        if os.path.getsize(target) == os.path.getsize(src) and \
                filecmp.cmp(src, target, shallow=False):
            return "이미 있음(건너뜀)", target
        n += 1
    part = target + ".part"
    try:
        shutil.copy2(src, part)
        if os.path.getsize(part) != os.path.getsize(src):
            raise OSError("복사본 크기가 다릅니다")
        os.rename(part, target)
    finally:
        if os.path.exists(part):
            os.remove(part)
    return ("복사 완료" if n == 1 else "복사 완료(번호 붙임)"), target


def move_one(src, root, folder, name):
    """복사해서 내용까지 똑같은지 확인한 뒤에만 원본을 지운다. (결과 문구, 대상 경로)."""
    result, target = copy_one(src, root, folder, name)
    if result.startswith("이미 있음"):
        return "이미 있음(원본 유지)", target
    if not filecmp.cmp(src, target, shallow=False):
        return "실패: 복사본 내용이 달라 원본을 지우지 않음", target
    try:
        os.remove(src)
    except OSError as e:
        return "복사 완료(원본 삭제 실패: " + type(e).__name__ + ")", target
    return result.replace("복사 완료", "이동 완료"), target


def undo_moves(log_path, progress=None):
    """정리기록 CSV에서 '이동 완료'인 줄을 원래 자리로 되돌린다.
    progress(i, total, 문구)가 있으면 한 줄마다 부른다. 돌려주는 값: {결과 문구: 개수}."""
    with open(log_path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))[1:]
    targets = [r for r in rows if len(r) >= 4 and r[3] == "이동" and r[2].startswith("이동 완료")]
    counts = {}
    for i, r in enumerate(targets, start=1):
        src, dest = r[0], r[1]
        result = _undo_one(src, dest)
        counts[result] = counts.get(result, 0) + 1
        if progress:
            if progress(i, len(targets), result) is False:
                break
    return counts, len(targets)


def _undo_one(src, dest):
    if not os.path.exists(dest):
        return "복구 못 함: 정리된 파일이 없음"
    if os.path.exists(src):
        return "복구 안 함: 원래 자리에 이미 파일이 있음"
    part = src + ".part"
    try:
        os.makedirs(os.path.dirname(src), exist_ok=True)
        shutil.copy2(dest, part)
        if os.path.getsize(part) != os.path.getsize(dest) or not filecmp.cmp(dest, part, shallow=False):
            raise OSError("복원본이 다릅니다")
        os.rename(part, src)
        os.remove(dest)
    except OSError as e:
        return "복구 실패: " + type(e).__name__
    finally:
        if os.path.exists(part):
            os.remove(part)
    return "복구 완료"
