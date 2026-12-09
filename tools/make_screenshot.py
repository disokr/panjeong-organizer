"""README용 화면 캡처를 만든다. 가상 판결문만 쓴다(실제 판결문 금지).

사용 (C:\\dev\\panjeong 에서):
    .\\.venv\\Scripts\\python.exe tools\\make_screenshot.py
결과: docs/screenshot.png

화면을 띄우지 않고(offscreen) 그리므로, 실행해도 창이 나타나지 않는다.
"""
import glob
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "test_data", "테스트용판결문")
OUT = os.path.join(ROOT, "docs", "screenshot.png")
# 표에 보여 줄 가상 문서: (묶음 폴더 안 '원본' 또는 '스캔본', 파일 번호)
SAMPLES = [("원본", "016"), ("원본", "101"), ("스캔본", "007"), ("원본", "104"),
           ("원본", "153"), ("원본", "160"), ("스캔본", "111"), ("원본", "174")]
PREVIEW = ("원본", "016")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")
sys.path.insert(0, ROOT)
os.chdir(ROOT)


def find(kind, number):
    hits = glob.glob(os.path.join(DATA, "*", kind, number + "_*.pdf"))
    if not hits:
        sys.exit(f"가상 문서를 찾지 못했습니다: {kind}/{number}")
    return hits[0]


def main():
    # gui_app.py는 마지막에 창을 띄우고 기다리므로, 그 부분만 빼고 불러온다
    src = open(os.path.join(ROOT, "gui_app.py"), encoding="utf-8").read()
    src = src.replace("window.show()\nsys.exit(app.exec())", "")
    ns = {"__name__": "screenshot"}
    exec(compile(src, "gui_app.py", "exec"), ns)
    app, window = ns["app"], ns["window"]
    tab = window.main_tab

    paths = [find(kind, number) for kind, number in SAMPLES]
    tab.add_paths(paths)                     # [파일 추가] 버튼과 같은 동작
    for i, path in enumerate(paths, 1):
        info = ns["extract_info"](path)
        tab.on_progress(i, len(paths), info, 0.0)
    tab.refresh_plan()
    statuses = [tab.cell(r, ns["STATUS_COL"]) for r in range(tab.table.rowCount())]
    badges = [("정리 가능", sum(s.startswith("정상") for s in statuses), "ok"),
              ("노랑", sum(s.startswith("OCR") for s in statuses), "ocr"),
              ("빨강", sum(s.startswith("검토") for s in statuses), "review")]
    tab.count_label.show_box("done", f"분석 완료 · 전체 {len(statuses)}개 · 총 걸린 시간 1분 12초",
                             badges=badges)

    tab.progress_bar.setRange(0, 1)          # 분석이 끝난 모습: 진행 막대를 가득 채운다
    tab.progress_bar.setValue(1)
    window.resize(1500, 760)
    window.show()
    app.processEvents()
    tab.table.selectRow(0)
    tab.preview.show_file(find(*PREVIEW))
    app.processEvents()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    window.grab().save(OUT)
    print("저장:", os.path.relpath(OUT, ROOT))


if __name__ == "__main__":
    main()
