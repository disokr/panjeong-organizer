"""exe 만들기. 프로젝트 폴더에서:  python build_exe.py   (창 없는 버전: python build_exe.py --windowed)"""
import importlib.metadata as md
import os
import subprocess
import sys

NAME = "PanjeongOrganizer"
ENTRY = "gui_app.py"
MODELS = ("PP-OCRv5_mobile_det", "korean_PP-OCRv5_mobile_rec")


def installed(name):
    try:
        md.version(name)
        return True
    except md.PackageNotFoundError:
        return False


def base_dep_names():
    """PaddleX가 기본으로 요구하는 패키지 이름 목록(공식 포장 방법과 같은 기준)."""
    try:
        from paddlex.utils.deps import BASE_DEP_SPECS
        return list(BASE_DEP_SPECS.keys())
    except Exception as e:
        print("경고: PaddleX 의존성 목록을 읽지 못했습니다:", type(e).__name__, e)
        return []


def main():
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    missing = [m for m in MODELS if not os.path.isdir(os.path.join("models", m))]
    if missing:
        print("models 폴더에 OCR 모델이 없습니다:", ", ".join(missing))
        print("안내의 '모델 복사' 단계를 먼저 하세요.")
        sys.exit(1)

    names = [n for n in base_dep_names() if installed(n)]
    for extra in ("paddleocr", "paddlex", "paddlepaddle"):
        if installed(extra) and extra not in names:
            names.append(extra)

    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
           "--name", NAME,
           "--collect-data", "paddlex",
           "--collect-binaries", "paddle",
           "--collect-all", "pypdfium2",
           "--add-data", "models;models"]
    if "--windowed" in sys.argv:
        cmd.append("--windowed")
    for n in names:
        cmd += ["--copy-metadata", n]
    cmd.append(ENTRY)

    print("메타데이터를 포함할 패키지:", len(names), "개")
    print("PyInstaller를 실행합니다. 몇 분 걸릴 수 있습니다...")
    result = subprocess.run(cmd)
    if result.returncode != 0:
        print("\n실패했습니다. 위쪽의 오류 메시지를 확인하세요.")
        sys.exit(result.returncode)
    print("\n완료: dist\\" + NAME + "\\" + NAME + ".exe")


if __name__ == "__main__":
    main()