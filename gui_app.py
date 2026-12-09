import csv
from html import escape
import os
import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime

import pypdfium2 as pdfium
from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPalette, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QMenu,
    QMessageBox, QProgressBar, QProgressDialog, QPushButton, QScrollArea, QSplitter,
    QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from case_codes import classify
from extract_info import PDFIUM_LOCK, collect_pdfs, extract_info
from fileops import LOG_HEADER, copy_one, move_one, undo_moves
from planner import build_plans
from settings_tab import NoWheelTabBar, SettingsTab
from version import __version__

# 분석으로 채우고 사용자가 고칠 수 있는 칸. 표에서는 '파일명' 바로 뒤에 이 순서로 놓인다.
INFO_KEYS = ["법원", "사건번호", "사건명", "선고일", "유형", "원고측", "피고측"]
COLUMNS = ["파일명"] + INFO_KEYS + ["예정 폴더", "예정 파일명", "상태", "복사결과"]
COLUMN_WIDTHS = [160, 130, 110, 160, 90, 50, 110, 110, 130, 240, 150]   # 마지막(복사결과) 열은 남는 공간을 채움
EDITABLE = set(range(1, 1 + len(INFO_KEYS)))
CASE_COL = 1 + INFO_KEYS.index("사건번호")
DATE_COL = 1 + INFO_KEYS.index("선고일")
TYPE_COL = 1 + INFO_KEYS.index("유형")
COURT_COL_CHARS = 8     # 법원 칸 기본 너비: 한글 몇 자
CELL_PADDING = 14       # 칸 안쪽 좌우 여백(픽셀)
PLAN_FOLDER_COL = 1 + len(INFO_KEYS)
PLAN_NAME_COL = PLAN_FOLDER_COL + 1
STATUS_COL = PLAN_FOLDER_COL + 2
RESULT_COL = PLAN_FOLDER_COL + 3


def normalize_date(text):
    """손으로 적은 선고일을 '2026-04-02' 모양으로 바꾼다. 실제로 없는 날짜면 None(그대로 둠).
    '20260402'처럼 숫자 8개만 적어도 되고, '2026.4.2', '2026 4 2', '2026년 4월 2일'도 된다."""
    text = text.strip()
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", text)
    if not m:
        m = re.fullmatch(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})\D*", text)
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d")
    except ValueError:
        return None


EDIT_TRIGGERS = QTableWidget.DoubleClicked | QTableWidget.EditKeyPressed


def make_item(text, editable=False):
    item = QTableWidgetItem(text)
    item.setToolTip(text)
    if not editable:
        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
    return item


def fmt_duration(sec):
    """초를 '3분 05초' 같은 글자로 바꾼다."""
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}초"
    minutes, seconds = divmod(sec, 60)
    if minutes < 60:
        return f"{minutes}분 {seconds:02d}초"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}시간 {minutes:02d}분 {seconds:02d}초"


def render_page(path, index, scale=2):
    """PDF의 index번째 페이지(0부터)를 그림으로 만든다. 메모리에서만 쓰고 저장하지 않는다."""
    with PDFIUM_LOCK:                      # 분석 중에도 안전하게 미리보기
        pdf = pdfium.PdfDocument(path)
        try:
            total = len(pdf)
            index = max(0, min(index, total - 1))
            page = pdf[index]
            img = page.render(scale=scale).to_pil().convert("RGB")
            page.close()
        finally:
            pdf.close()
    qimg = QImage(img.tobytes(), img.width, img.height, img.width * 3,
                  QImage.Format_RGB888).copy()
    return QPixmap.fromImage(qimg), index, total


class ControlledWorker(QObject):
    """일시중지·중지를 지원하는 작업자. 파일 하나를 시작하기 전에만 멈춘다."""
    paused_now = Signal()
    finished = Signal(bool, str)   # 중지되었는지, 오류 메시지

    def __init__(self):
        super().__init__()
        self._run = threading.Event()
        self._run.set()
        self._stop = False

    def pause(self):
        self._run.clear()

    def resume(self):
        self._run.set()

    def stop(self):
        self._stop = True
        self._run.set()

    def checkpoint(self):
        """계속해도 되면 True, 중지가 요청되었으면 False."""
        if not self._run.is_set():
            self.paused_now.emit()
            self._run.wait()
        return not self._stop


class AnalysisWorker(ControlledWorker):
    progress = Signal(int, int, dict, float)   # 번호, 전체, 결과, 걸린 초

    def __init__(self, files):
        super().__init__()
        self.files = files

    def work(self):
        total = len(self.files)
        stopped = False
        for i, path in enumerate(self.files, start=1):
            if not self.checkpoint():
                stopped = True
                break
            t0 = time.monotonic()
            try:
                info = extract_info(path)
            except Exception as e:
                info = {"파일": path, "상태": "오류: " + type(e).__name__}
            self.progress.emit(i, total, info, time.monotonic() - t0)
        self.finished.emit(stopped, "")


class CopyWorker(ControlledWorker):
    progress = Signal(int, int, int, str, str, float)   # 번호, 전체, 표의 줄, 결과, 대상 경로, 걸린 초

    def __init__(self, jobs, root, move=False):
        super().__init__()
        self.jobs = jobs
        self.root = root
        self.move = move
        self.log_path = os.path.join(
            root, "정리기록_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".csv")

    def work(self):
        total = len(self.jobs)
        stopped = False
        error = ""
        log = None
        try:
            os.makedirs(self.root, exist_ok=True)
            log = open(self.log_path, "w", newline="", encoding="utf-8-sig")
            writer = csv.writer(log)
            writer.writerow(LOG_HEADER)
            for i, job in enumerate(self.jobs, start=1):
                if not self.checkpoint():
                    stopped = True
                    break
                t0 = time.monotonic()
                try:
                    do = move_one if self.move else copy_one
                    result, dest = do(job["src"], self.root, job["folder"], job["name"])
                except Exception as e:
                    result, dest = "실패: " + type(e).__name__, ""
                writer.writerow([job["src"], dest, result, "이동" if self.move else "복사"])
                log.flush()
                self.progress.emit(i, total, job["row"], result, dest, time.monotonic() - t0)
        except Exception as e:
            error = type(e).__name__ + ": " + str(e)
        finally:
            if log:
                log.close()
        self.finished.emit(stopped, error)


UI_FONT = "Malgun Gothic"     # 맑은 고딕 (윈도우 기본 한글 글꼴)
UI_FONT_SIZE = 10

ACTION_PANEL_STYLE = """
QFrame#actionPanel { background: #ffffff; border: 1px solid #dddddd; border-radius: 8px; }
QFrame#actionPanel QLabel { border: none; background: transparent; }
QPushButton#primary {
    background: #2f6fb3; color: #ffffff; border: 1px solid #2a64a2; border-radius: 6px;
    padding: 6px 14px; font-weight: 600;
}
QPushButton#primary:hover { background: #3a7cc2; }
QPushButton#primary:pressed { background: #265d97; }
QPushButton#primary:disabled { background: #b9cde3; border-color: #b9cde3; color: #f2f6fa; }
QPushButton#secondary, QPushButton#danger {
    background: #ffffff; color: #333333; border: 1px solid #c8c8c8; border-radius: 6px;
    padding: 6px 14px;
}
QPushButton#danger { color: #b3261e; }
QPushButton#secondary:hover, QPushButton#danger:hover { background: #f4f4f4; }
QPushButton#secondary:pressed, QPushButton#danger:pressed { background: #e9e9e9; }
QPushButton#secondary:disabled, QPushButton#danger:disabled {
    color: #b0b0b0; border-color: #e0e0e0; background: #fafafa;
}
"""
_PROGRESS_BASE = ("QProgressBar { background: #eceff3; border: none; border-radius: 4px; }"
                  " QProgressBar::chunk { border-radius: 4px; background: %s; }")
PROGRESS_STYLE = _PROGRESS_BASE % "#2f6fb3"
PROGRESS_PAUSED_STYLE = _PROGRESS_BASE % "#e0a000"


PREVIEW_HINT = ("미리보기", "왼쪽 표에서 파일을 고르면 이곳에 표시됩니다")
PREVIEW_BG = "#f7f8fa"
NAV_BUTTON_STYLE = """
QPushButton {
    background: #ffffff; color: #333333; border: 1px solid #c8c8c8; border-radius: 6px;
    padding: 4px 12px;
}
QPushButton:hover { background: #f4f4f4; }
QPushButton:pressed { background: #e9e9e9; }
QPushButton:disabled { color: #b8b8b8; border-color: #e2e2e2; background: #fafafa; }
"""


class StatusLabel(QLabel):
    """표 위의 상태 줄. 평소엔 보통 글씨, 작업이 끝나거나 멈추면 흰 카드로 눈에 띄게 보여 준다.
    글자는 차분한 회색으로 두고, 왼쪽의 얇은 색 띠와 개수 배지에만 색을 쓴다."""

    PLAIN = "padding: 4px 2px; color: #444444;"
    ACCENTS = {   # 종류: 왼쪽 띠 색
        "done": "#3a9a52",
        "stopped": "#d99a00",
        "error": "#d0473c",
    }
    BADGES = {  # 개수 배지: (배경, 글자색) — 표의 줄 색과 맞춘다
        "ok": ("#e6f4e9", "#256b35"),
        "ocr": ("#fff3c4", "#6b5200"),
        "review": ("#fde0de", "#8a1f17"),
    }

    def __init__(self, text=""):
        super().__init__()
        self.setWordWrap(True)
        self.setText(text)

    def setText(self, text):
        """보통 안내(예: '불러온 PDF: 3개')는 예전처럼 평범하게 보여 준다."""
        self.setTextFormat(Qt.PlainText)
        self.setStyleSheet(self.PLAIN)
        super().setText(text)

    def show_box(self, kind, title, detail="", badges=()):
        accent = self.ACCENTS[kind]
        parts = [f"<span style='font-size:11pt; font-weight:600; color:#222222;'>{escape(title)}</span>"]
        for name, count, style in badges:
            b_bg, b_fg = self.BADGES[style]
            parts.append(f"&nbsp;&nbsp;&nbsp;<span style='background-color:{b_bg}; color:{b_fg};'>"
                         f"&nbsp;{escape(name)} <b>{count}</b>&nbsp;</span>")
        html = "".join(parts)
        if detail:
            html += f"<br><span style='color:#666666;'>{escape(detail)}</span>"
        self.setTextFormat(Qt.RichText)
        self.setStyleSheet("background-color: #ffffff; border: 1px solid #dddddd;"
                           f" border-left: 4px solid {accent}; border-radius: 4px; padding: 8px 12px;")
        super().setText(html)


class ImageView(QScrollArea):
    """이미지를 보여 주는 영역. 휠로 스크롤, 끝에서 한 번 더 굴리면 페이지 넘김. Ctrl+휠로 확대/축소."""

    page_turn = Signal(int)          # +1: 다음 페이지, -1: 이전 페이지
    PAGE_TURN_COOLDOWN = 0.4         # 초. 한 번 굴림에 여러 장 넘어가지 않게

    def __init__(self):
        super().__init__()
        self.label = QLabel()
        self.label.setAlignment(Qt.AlignCenter)
        self.label.setStyleSheet("background: transparent;")
        self.setWidget(self.label)
        self.setWidgetResizable(False)
        self.setStyleSheet(f"QScrollArea {{ background: {PREVIEW_BG}; border: 1px solid #dddddd;"
                           " border-radius: 6px; }")
        self.viewport().setStyleSheet(f"background: {PREVIEW_BG};")
        self.base = None
        self.zoom = 1.0
        self.last_turn = 0.0
        self.set_message(*PREVIEW_HINT)

    def set_message(self, title, detail=""):
        """미리보기 대신 안내를 영역 정가운데에 보여 준다(굵은 제목 + 작은 회색 설명)."""
        self.base = None
        self.label.setPixmap(QPixmap())
        self.setWidgetResizable(True)            # 글자 칸이 영역 전체를 채워야 가운데 정렬이 된다
        html = f"<div style='font-size:13pt; font-weight:600; color:#555555;'>{escape(title)}</div>"
        if detail:
            html += f"<div style='font-size:10pt; color:#8a8a8a; margin-top:6px;'>{escape(detail)}</div>"
        self.label.setTextFormat(Qt.RichText)
        self.label.setText(html)

    def set_pixmap(self, pm):
        self.setWidgetResizable(False)           # 그림은 실제 크기로(확대·축소, 스크롤)
        self.base = pm
        view_w = max(self.viewport().width() - 20, 200)
        self.zoom = min(1.0, view_w / pm.width())
        self.apply_zoom()

    def apply_zoom(self):
        if self.base is None:
            return
        w = int(self.base.width() * self.zoom)
        h = int(self.base.height() * self.zoom)
        scaled = self.base.scaled(w, h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.label.setText("")
        self.label.setPixmap(scaled)
        self.label.resize(scaled.size())

    def wheelEvent(self, event):
        if event.modifiers() & Qt.ControlModifier and self.base is not None:
            factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
            self.zoom = max(0.1, min(2.0, self.zoom * factor))
            self.apply_zoom()
            event.accept()
            return
        delta = event.angleDelta().y()
        bar = self.verticalScrollBar()
        # 굴리기 전에 이미 끝에 닿아 있었을 때만 페이지를 넘긴다
        at_bottom = bar.value() >= bar.maximum()
        at_top = bar.value() <= bar.minimum()
        step = 1 if delta < 0 and at_bottom else -1 if delta > 0 and at_top else 0
        if self.base is not None and step:
            now = time.monotonic()
            if now - self.last_turn >= self.PAGE_TURN_COOLDOWN:
                self.page_turn.emit(step)
            # 연속으로 굴리는 동안에는 쿨다운을 계속 연장해서 여러 장이 넘어가지 않게
            self.last_turn = now
            event.accept()
            return
        super().wheelEvent(event)
        if bar.value() >= bar.maximum() or bar.value() <= bar.minimum():
            self.last_turn = time.monotonic()   # 끝에 막 닿은 직후 바로 넘어가지 않게

    def scroll_to(self, top):
        bar = self.verticalScrollBar()
        bar.setValue(bar.minimum() if top else bar.maximum())


class PreviewPanel(QWidget):
    """페이지 넘김 버튼이 있는 미리보기."""

    def __init__(self):
        super().__init__()
        self.path = None
        self.index = 0
        self.total = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        nav = QHBoxLayout()
        self.prev_button = QPushButton("◀ 이전")
        self.next_button = QPushButton("다음 ▶")
        self.page_label = QLabel("")
        self.page_label.setAlignment(Qt.AlignCenter)
        self.page_label.setStyleSheet("color: #555555;")
        for button in (self.prev_button, self.next_button):
            button.setStyleSheet(NAV_BUTTON_STYLE)
            button.setMinimumHeight(28)
            button.setCursor(Qt.PointingHandCursor)
        self.prev_button.clicked.connect(lambda: self.go(-1))
        self.next_button.clicked.connect(lambda: self.go(1))
        nav.addWidget(self.prev_button)
        nav.addWidget(self.page_label, 1)
        nav.addWidget(self.next_button)
        layout.addLayout(nav)
        self.view = ImageView()
        self.view.page_turn.connect(self.wheel_turn)
        layout.addWidget(self.view, 1)
        self.set_message(*PREVIEW_HINT)

    def set_message(self, title, detail=""):
        self.path = None
        self.total = 0
        self.page_label.setText("")
        self.prev_button.setEnabled(False)
        self.next_button.setEnabled(False)
        self.view.set_message(title, detail)

    def show_file(self, path):
        self.path = path
        self.index = 0
        self.show_page()
        self.view.scroll_to(top=True)

    def go(self, step):
        if self.path:
            self.index += step
            self.show_page()
            self.view.scroll_to(top=True)

    def wheel_turn(self, step):
        """휠로 페이지 넘김. 다음 장은 맨 위부터, 이전 장은 맨 아래부터 보여 준다."""
        if not self.path or not 0 <= self.index + step < self.total:
            return
        self.index += step
        self.show_page()
        self.view.scroll_to(top=step > 0)

    def show_page(self):
        try:
            pm, self.index, self.total = render_page(self.path, self.index)
        except Exception as e:
            self.set_message("미리보기를 열 수 없습니다",
                             "파일이 손상되었거나 열 수 없는 형식입니다 (" + type(e).__name__ + ")")
            return
        self.view.set_pixmap(pm)
        self.page_label.setText(f"{self.index + 1} / {self.total} 페이지")
        self.prev_button.setEnabled(self.index > 0)
        self.next_button.setEnabled(self.index < self.total - 1)


class MainTab(QWidget):
    def __init__(self, settings_provider):
        super().__init__()
        self.settings_provider = settings_provider
        self.files = []
        self.plans = []
        self.thread = None
        self.worker = None
        self.mode = None            # None / "analysis" / "copy" (작업 중일 때만)
        self.copy_move = False      # 마지막 정리가 이동이었는지
        self.last_kind = None       # 마지막으로 시작한 작업 종류
        self.pause_state = "running"   # running / requested / paused
        self.stopping = False
        self.durations = []         # 파일별로 걸린 시간(초)
        self.done_count = 0
        self.total_count = 0
        self.copy_counts = Counter()
        self.copy_root = ""
        self.copy_log = ""
        self._loading = False
        self.edit_stats = Counter()
        self.active = 0.0              # 일시중지 시간을 뺀 실제 작업 시간(초)
        self.last_tick = time.monotonic()
        self.last_done_active = 0.0
        self.seen_done = 0
        self.clock = QTimer(self)
        self.clock.setInterval(250)
        self.clock.timeout.connect(self.refresh_state)

        # 이 탭 어디에 끌어다 놓아도 파일이 추가된다
        self.setAcceptDrops(True)

        layout = QVBoxLayout(self)
        hint = QLabel("① [파일 추가] 또는 [폴더 추가]로 PDF를 불러오세요 (끌어다 놓아도 됩니다)  →  "
                      "② [분석]  →  ③ 표를 확인·수정  →  ④ [정리 실행] (기본은 복사, 원본은 그대로)")
        hint.setStyleSheet("color: #666;")
        layout.addWidget(hint)

        add_row = QHBoxLayout()
        self.add_file_button = QPushButton("파일 추가")
        self.add_folder_button = QPushButton("폴더 추가")
        self.add_file_button.clicked.connect(self.choose_files)
        self.add_folder_button.clicked.connect(self.choose_folder)
        add_row.addWidget(self.add_file_button)
        add_row.addWidget(self.add_folder_button)
        add_row.addStretch()
        self.undo_button = QPushButton("이동 되돌리기")
        self.undo_button.setToolTip("'이동'으로 정리한 파일을 정리 기록을 보고 원래 자리로 돌려놓습니다")
        self.undo_button.clicked.connect(self.undo_clicked)
        add_row.addWidget(self.undo_button)
        layout.addLayout(add_row)
        self.count_label = StatusLabel("불러온 PDF: 0개")
        layout.addWidget(self.count_label)

        splitter = QSplitter(Qt.Horizontal)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        vheader = self.table.verticalHeader()
        vheader.setVisible(True)                 # 왼쪽 순번
        vheader.setSectionsMovable(True)         # 순번 칸을 끌어서 줄 순서 바꾸기
        vheader.setToolTip("순번을 끌어서 분석 순서를 바꿀 수 있습니다 (작업 중에는 불가)")
        vheader.sectionMoved.connect(lambda *_: self.renumber())
        self.table.setEditTriggers(EDIT_TRIGGERS)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideRight)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(True)
        for col, width in enumerate(COLUMN_WIDTHS):
            self.table.setColumnWidth(col, width)
        # 법원 칸은 한글 8자('서울중앙지방법원')에 딱 맞게. 글꼴마다 폭이 달라 실제 글꼴로 잰다.
        court_text = self.table.fontMetrics().horizontalAdvance("가" * COURT_COL_CHARS)
        self.table.setColumnWidth(1 + INFO_KEYS.index("법원"), court_text + CELL_PADDING)
        self.table.currentCellChanged.connect(self.on_row_selected)
        self.table.itemChanged.connect(self.on_item_changed)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.on_context_menu)
        corner = self.table.findChild(QAbstractButton)   # 표 왼쪽 위 모서리 버튼
        if corner is not None:
            corner.setToolTip("클릭하면 열 너비를 내용에 맞게 조절합니다")
            corner.clicked.connect(self.fit_columns)
        splitter.addWidget(self.table)

        self.preview = PreviewPanel()
        splitter.addWidget(self.preview)
        splitter.setSizes([800, 400])
        layout.addWidget(splitter, 1)

        self.edit_label = QLabel("수정 통계(값은 저장하지 않음): 없음")
        layout.addWidget(self.edit_label)

        # 아래쪽 작업 영역: 진행 글자 + 진행 막대 + 버튼을 흰 카드 하나로 묶는다
        panel = QFrame()
        panel.setObjectName("actionPanel")
        panel.setStyleSheet(ACTION_PANEL_STYLE)
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(14, 10, 14, 12)
        panel_layout.setSpacing(8)
        layout.addWidget(panel)

        self.state_label = QLabel("")
        self.state_label.setTextFormat(Qt.RichText)
        panel_layout.addWidget(self.state_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setFormat("")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(8)
        self.progress_bar.setStyleSheet(PROGRESS_STYLE)
        panel_layout.addWidget(self.progress_bar)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.analyze_button = QPushButton("분석")
        self.pause_button = QPushButton("일시중지")
        self.stop_button = QPushButton("중지")
        self.copy_button = QPushButton("정리 실행")
        self.exit_button = QPushButton("종료")
        for button, role in ((self.analyze_button, "primary"), (self.copy_button, "primary"),
                             (self.pause_button, "secondary"), (self.stop_button, "danger"),
                             (self.exit_button, "secondary")):
            button.setObjectName(role)          # 모양은 ACTION_PANEL_STYLE에서 정한다
            button.setMinimumHeight(34)
            button.setCursor(Qt.PointingHandCursor)
        self.analyze_button.clicked.connect(self.start_analysis)
        self.pause_button.clicked.connect(self.on_pause_clicked)
        self.stop_button.clicked.connect(self.on_stop_clicked)
        self.copy_button.clicked.connect(self.start_copy)
        self.exit_button.clicked.connect(lambda: self.window().close())
        buttons.addWidget(self.analyze_button, 2)
        buttons.addWidget(self.pause_button, 1)
        buttons.addWidget(self.stop_button, 1)
        buttons.addWidget(self.copy_button, 2)
        buttons.addWidget(self.exit_button, 1)
        panel_layout.addLayout(buttons)
        self.set_mode(None)

    # ----- 작업 상태에 따라 버튼·표 잠그기 -----
    def set_mode(self, mode):
        busy = mode is not None
        self.mode = mode
        self.pause_state = "running"
        self.stopping = False
        self.analyze_button.setEnabled(not busy)
        self.copy_button.setEnabled(not busy)
        self.add_file_button.setEnabled(not busy)
        self.add_folder_button.setEnabled(not busy)
        self.undo_button.setEnabled(not busy)
        self.table.verticalHeader().setSectionsMovable(not busy)
        self.pause_button.setEnabled(busy)
        self.stop_button.setEnabled(busy)
        self.pause_button.setText("일시중지")
        self.progress_bar.setStyleSheet(PROGRESS_STYLE)
        if not busy:
            self.state_label.setText("")
            self.state_label.hide()             # 작업이 없을 땐 빈 줄을 남기지 않는다
            self.clock.stop()
        self.table.setEditTriggers(QTableWidget.NoEditTriggers if busy else EDIT_TRIGGERS)

    # ----- 진행 상태 표시 -----
    def time_text(self):
        d = self.durations
        text = " · 경과 " + fmt_duration(self.active)
        samples = (d[1:] if self.mode == "analysis" else d)[-20:]   # 분석은 첫 파일(OCR 준비) 제외
        if len(samples) >= 2:
            avg = sum(samples) / len(samples)
            remaining = self.total_count - self.done_count
            partial = min(self.active - self.last_done_active, avg)   # 지금 파일에 이미 쓴 시간
            eta = max(0.0, avg * remaining - partial)
            text += " · 남은 시간 약 " + fmt_duration(eta) + " (예상)"
        else:
            need = 3 if self.mode == "analysis" else 2
            left = max(1, need - self.done_count)
            text += f" · 남은 시간: {left}개 처리 후 표시됩니다"
        return text

    def refresh_state(self):
        if self.mode is None:
            return
        # 실제 작업 시간 누적 (일시중지 중에는 더하지 않는다)
        now = time.monotonic()
        if self.pause_state != "paused":
            self.active += now - self.last_tick
        self.last_tick = now
        if self.done_count != self.seen_done:
            self.seen_done = self.done_count
            self.last_done_active = self.active

        i, total = self.done_count, self.total_count
        noun = "분석" if self.mode == "analysis" else ("이동" if self.copy_move else "복사")
        if self.stopping:
            text = f"중지 요청됨 - 지금 처리 중인 파일이 끝나면 멈춥니다 ({i}/{total} {noun} 완료)"
            color = "#b00020"
        elif self.pause_state == "requested":
            text = (f"일시중지 요청됨 - 지금 처리 중인 파일이 끝나면 멈춥니다 ({i}/{total} {noun} 완료)"
                    + self.time_text())
            color = "#c06000"
        elif self.pause_state == "paused":
            text = (f"일시중지됨 - {i}/{total} {noun} 완료, 남은 {total - i}개"
                    + self.time_text() + "  ([재개]를 누르면 이어서 진행합니다)")
            color = "#c06000"
        elif i == 0 and self.mode == "analysis":
            text = ("분석 시작 중... (처음 한 번은 OCR 준비로 20~30초 걸립니다)"
                    " · 경과 " + fmt_duration(self.active))
            color = "#1a6b1a"
        else:
            text = f"{noun} 중 {i}/{total}" + self.time_text()
            color = "#1a6b1a"
        # 글자는 진한 회색, 상태 색은 앞의 점(●)에만 준다
        self.state_label.show()
        self.state_label.setText(f"<span style='color:{color}; font-size:12pt;'>●</span>&nbsp;"
                                 f"<span style='color:#333333; font-size:10.5pt;'>{escape(text)}</span>")

    def begin_progress(self, total):
        self.durations = []
        self.done_count = 0
        self.total_count = total
        self.active = 0.0
        self.last_tick = time.monotonic()
        self.last_done_active = 0.0
        self.seen_done = 0
        self.progress_bar.setMaximum(total)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%v / %m  (%p%)")
        self.count_label.setText(f"불러온 PDF: {len(self.files)}개")
        self.clock.start()

    # ----- 열 너비 -----
    def renumber(self):
        """줄을 끌어 옮긴 뒤에도 순번이 위에서부터 1, 2, 3...으로 보이게 한다."""
        vheader = self.table.verticalHeader()
        count = self.table.rowCount()
        self.table.setVerticalHeaderLabels(
            [str(vheader.visualIndex(r) + 1) for r in range(count)])

    def fit_columns(self):
        for col in range(len(COLUMNS) - 1):
            self.table.resizeColumnToContents(col)
            self.table.setColumnWidth(col, max(50, min(self.table.columnWidth(col), 320)))
        self.table.clearSelection()

    # ----- 끌어다 놓기 (탭 전체) -----
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.add_paths([u.toLocalFile() for u in event.mimeData().urls()])
        event.acceptProposedAction()

    # ----- 예정 폴더·파일명 계산 -----
    def cell(self, row, col):
        item = self.table.item(row, col)
        return item.text() if item else ""

    def refresh_plan(self):
        count = self.table.rowCount()
        if count == 0:
            self.plans = []
            return
        rows = []
        for r in range(count):
            data = {k: self.cell(r, 1 + i) for i, k in enumerate(INFO_KEYS)}
            data["상태"] = self.cell(r, STATUS_COL)
            rows.append(data)
        names = [os.path.basename(p) for p in self.files]
        self.plans = build_plans(rows, names, self.settings_provider())
        was_loading = self._loading
        self._loading = True
        for r, plan in enumerate(self.plans):
            for col, text in ((PLAN_FOLDER_COL, plan["folder"]), (PLAN_NAME_COL, plan["name"])):
                item = self.table.item(r, col)
                if item is None:
                    continue
                item.setText(text)
                tip = text
                if plan["reason"]:
                    tip += "\n" + plan["reason"]
                item.setToolTip(tip)
            # 사용자가 고친 줄인데도 정리할 수 없으면, 그 이유를 상태 칸에 바로 보여 준다
            status = self.table.item(r, STATUS_COL)
            if status is not None and status.text().startswith("사용자확인"):
                text = "사용자확인"
                if plan["action"] in ("review", "skip") and plan["reason"]:
                    text += " (" + plan["reason"] + ")"
                status.setText(text)
                status.setToolTip(text)
        self._loading = was_loading

    # ----- 파일 불러오기 -----
    def choose_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "분석할 PDF 파일을 선택하세요 (여러 개 선택 가능)", "",
            "PDF 파일 (*.pdf);;모든 파일 (*)")
        if paths:
            self.add_paths(paths)

    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "PDF가 들어 있는 폴더를 선택하세요 (안쪽 폴더의 PDF도 모두 불러옵니다)")
        if folder:
            self.add_paths([folder])

    def add_paths(self, paths):
        if self.mode is not None:
            return
        self._loading = True
        for pdf in collect_pdfs(paths):
            if pdf not in self.files:
                self.files.append(pdf)
                row = self.table.rowCount()
                self.table.insertRow(row)
                self.table.setItem(row, 0, make_item(os.path.basename(pdf)))
                for col in range(1, 1 + len(INFO_KEYS)):
                    self.table.setItem(row, col, make_item("", True))
                self.table.setItem(row, PLAN_FOLDER_COL, make_item(""))
                self.table.setItem(row, PLAN_NAME_COL, make_item(""))
                self.table.setItem(row, STATUS_COL, make_item("대기"))
                self.table.setItem(row, RESULT_COL, make_item(""))
        self._loading = False
        self.count_label.setText(f"불러온 PDF: {len(self.files)}개")
        self.renumber()
        self.refresh_plan()

    # ----- 목록에서 제거 (원본 파일은 건드리지 않음) -----
    def on_context_menu(self, pos):
        if self.mode is not None:
            return
        rows = sorted({idx.row() for idx in self.table.selectedIndexes()})
        if not rows:
            return
        menu = QMenu(self)
        action = menu.addAction(f"목록에서 제거 ({len(rows)}개, 원본 파일은 그대로)")
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen == action:
            self.remove_rows(rows)

    def remove_rows(self, rows):
        self._loading = True
        for row in reversed(rows):
            self.table.removeRow(row)
            del self.files[row]
        self._loading = False
        self.preview.set_message(*PREVIEW_HINT)
        self.count_label.setText(f"불러온 PDF: {len(self.files)}개")
        self.renumber()
        self.refresh_plan()

    # ----- 미리보기 -----
    def on_row_selected(self, row, col, prev_row, prev_col):
        if self._loading or row < 0 or row >= len(self.files):
            return
        self.preview.show_file(self.files[row])

    # ----- 수정 -----
    def paint_row(self, row, color):
        for col in range(len(COLUMNS)):
            item = self.table.item(row, col)
            if item:
                item.setBackground(color)

    def on_item_changed(self, item):
        if self._loading or item.column() not in EDITABLE:
            return
        row = item.row()
        self._loading = True
        if item.column() == CASE_COL:
            # '2026 가합 12345'처럼 띄어 써도 분류되게 공백을 없애고, 유형 칸도 새 사건번호로 다시 채운다.
            # (예전에는 유형 칸이 비어 있는 채로 남아 정리 계획이 계속 '검토 필요'였다)
            number = re.sub(r"\s+", "", item.text())
            if number != item.text():
                item.setText(number)
            kind = classify(number)
            if kind:
                self.table.setItem(row, TYPE_COL, make_item(kind, editable=True))
        elif item.column() == DATE_COL:
            # '20260402', '2026.4.2', '2026 4 2' -> '2026-04-02'
            date = normalize_date(item.text())
            if date and date != item.text():
                item.setText(date)
        self.table.setItem(row, STATUS_COL, make_item("사용자확인"))
        self.paint_row(row, QColor(220, 245, 220))
        self._loading = False
        self.edit_stats[COLUMNS[item.column()]] += 1
        text = ", ".join(f"{k} {v}회" for k, v in self.edit_stats.items())
        self.edit_label.setText("수정 통계(값은 저장하지 않음): " + text)
        self.refresh_plan()

    # ----- 작업 공통 -----
    def start_thread(self, worker, kind):
        self.last_kind = kind
        self.thread = QThread()
        self.worker = worker
        worker.moveToThread(self.thread)
        self.thread.started.connect(worker.work)
        worker.paused_now.connect(self.on_paused_now)
        worker.finished.connect(lambda *_: self.thread.quit())
        worker.finished.connect(self.on_worker_finished)
        self.thread.finished.connect(self.cleanup)
        self.thread.start()

    def on_pause_clicked(self):
        if self.worker is None or self.stopping:
            return
        if self.pause_state == "running":
            # 눌렀다고 바로 멈추는 것이 아니므로, 실제로 멈출 때까지 버튼을 잠근다
            self.pause_state = "requested"
            self.worker.pause()
            self.pause_button.setText("일시중지 중...")
            self.pause_button.setEnabled(False)
        elif self.pause_state == "paused":
            self.pause_state = "running"
            self.worker.resume()
            self.pause_button.setText("일시중지")
            self.progress_bar.setStyleSheet(PROGRESS_STYLE)
        self.refresh_state()

    def on_paused_now(self):
        if self.pause_state == "requested" and not self.stopping:
            self.pause_state = "paused"
            self.pause_button.setText("재개")
            self.pause_button.setEnabled(True)
            self.progress_bar.setStyleSheet(PROGRESS_PAUSED_STYLE)
            self.refresh_state()

    def on_stop_clicked(self):
        if self.worker is None:
            return
        self.stopping = True
        self.stop_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        self.worker.stop()
        self.refresh_state()

    def cleanup(self):
        self.thread.deleteLater()
        self.worker.deleteLater()
        self.thread = None
        self.worker = None
        self.set_mode(None)

    def on_worker_finished(self, stopped, error):
        self.refresh_state()   # 마지막 시간까지 반영
        elapsed = fmt_duration(self.active)
        if self.last_kind == "analysis":
            waiting = sum(1 for r in range(self.table.rowCount())
                          if self.cell(r, STATUS_COL) == "대기")
            if stopped:
                self.count_label.show_box(
                    "stopped", f"분석 중지됨 · {self.done_count}개 분석 · 걸린 시간 {elapsed}",
                    f"남은 {waiting}개는 '대기' 상태입니다. [분석]을 누르면 이어서 분석합니다")
            else:
                statuses = [self.cell(r, STATUS_COL) for r in range(self.table.rowCount())]
                counts = [("바로 정리 가능", sum(s.startswith("정상") for s in statuses)),
                          ("OCR 확인 권장(노랑)", sum(s.startswith("OCR") for s in statuses)),
                          ("검토 필요(빨강)", sum(s.startswith("검토") for s in statuses)),
                          ("오류", sum(s.startswith("오류") for s in statuses))]
                badges = [("정리 가능", counts[0][1], "ok"), ("노랑", counts[1][1], "ocr"),
                          ("빨강", counts[2][1], "review")]
                if counts[3][1]:
                    badges.append(("오류", counts[3][1], "review"))
                self.count_label.show_box(
                    "done", f"분석 완료 · 전체 {len(statuses)}개 · 총 걸린 시간 {elapsed}", badges=badges)
                # 아이콘이 있는 알림창은 윈도우 알림음이 나서, 아이콘 없는 창으로 조용히 띄운다
                box = QMessageBox(self)
                box.setIcon(QMessageBox.NoIcon)
                box.setWindowTitle("분석 완료")
                box.setText(f"분석을 마쳤습니다.\n총 걸린 시간: {elapsed}\n\n전체 {len(statuses)}개\n"
                            + "\n".join(f"· {name}: {n}개" for name, n in counts))
                box.exec()
            return

        counts = self.copy_counts
        verb = "이동" if self.copy_move else "복사"
        done = sum(counts.values())
        remaining = self.total_count - done
        skipped = "이미 있음(원본 유지)" if self.copy_move else "이미 있음(건너뜀)"
        summary = f"새로 {verb} {counts['복사']}개, {skipped} {counts['건너뜀']}개, 실패 {counts['실패']}개"
        if counts["원본남음"]:
            summary += f"\n※ 복사는 됐지만 원본을 지우지 못한 파일 {counts['원본남음']}개 (원본이 그대로 있습니다)"
        if error:
            self.count_label.show_box("error", f"{verb} 중 오류가 났습니다")
            QMessageBox.critical(self, "정리 실행", "정리를 시작하거나 진행하지 못했습니다.\n" + error)
            return
        if stopped:
            self.count_label.show_box("stopped", f"{verb} 중지됨 · 걸린 시간 {elapsed}",
                                      summary.replace("\n", " ") + f", 남은 {remaining}개")
            text = f"중지했습니다.\n{summary}\n{verb}하지 않은 파일: {remaining}개"
        else:
            self.count_label.show_box("done", f"정리 완료 · 총 걸린 시간 {elapsed}",
                                      summary.replace("\n", " "))
            text = f"정리를 마쳤습니다.\n{summary}\n소요 시간: {elapsed}"
        text += f"\n\n저장 위치: {self.copy_root}\n기록 파일: {os.path.basename(self.copy_log)}"
        if self.copy_move:
            text += "\n(실수했다면 [이동 되돌리기]에서 이 기록 파일을 고르면 원래 자리로 돌아갑니다)"
        box = QMessageBox(self)
        box.setWindowTitle("정리 결과")
        box.setText(text)
        open_button = box.addButton("폴더 열기", QMessageBox.AcceptRole)
        box.addButton("닫기", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() == open_button and hasattr(os, "startfile") \
                and os.path.isdir(self.copy_root):
            os.startfile(self.copy_root)

    # ----- 분석 (새로 불러온 '대기' 파일만) -----
    def start_analysis(self):
        if self.mode is not None:
            return
        if not self.files:
            QMessageBox.information(self, "분석할 파일 없음",
                                    "분석할 파일이 없습니다.\n\n"
                                    "[파일 추가] 또는 [폴더 추가] 버튼을 누르거나,\n"
                                    "PDF 파일을 이 창에 끌어다 놓아 주세요.")
            return
        vheader = self.table.verticalHeader()
        order = sorted(range(len(self.files)), key=lambda r: vheader.visualIndex(r))
        pending = [self.files[r] for r in order if self.cell(r, STATUS_COL) == "대기"]
        if not pending:
            QMessageBox.information(self, "분석할 파일 없음",
                                    "새로 분석할 파일이 없습니다.\n\n"
                                    "이미 분석한 파일은 다시 분석하지 않습니다.\n"
                                    "새 PDF를 추가한 뒤 눌러 주세요.")            
            return
        self.set_mode("analysis")
        self.begin_progress(len(pending))
        worker = AnalysisWorker(pending)
        worker.progress.connect(self.on_progress)
        self.start_thread(worker, "analysis")
        self.refresh_state()

    def on_progress(self, i, total, info, seconds):
        path = info.get("파일")
        if path not in self.files:
            return
        row = self.files.index(path)
        values = [info.get(k) or "" for k in INFO_KEYS]
        self._loading = True
        for k, value in enumerate(values):
            self.table.setItem(row, 1 + k, make_item(value, True))
        status = info.get("상태", "")
        self.table.setItem(row, STATUS_COL, make_item(status))
        if status.startswith("검토") or status.startswith("오류"):
            self.paint_row(row, QColor(255, 220, 220))
        elif status.startswith("OCR"):
            self.paint_row(row, QColor(255, 245, 200))
        self._loading = False
        self.refresh_plan()
        self.durations.append(seconds)
        self.done_count = i
        self.progress_bar.setValue(i)
        self.refresh_state()

    # ----- 정리 실행 (복사) -----
    def start_copy(self):
        if self.mode is not None:
            return
        if not self.files:
            QMessageBox.information(self, "정리 실행",
                                    "정리할 파일이 없습니다.\n\n"
                                    "[파일 추가] 또는 [폴더 추가]로 PDF를 불러온 뒤\n"
                                    "[분석]을 먼저 실행하세요.")
            return
        self.refresh_plan()
        jobs = []
        excluded = Counter()
        ocr_count = 0
        for row, plan in enumerate(self.plans):
            if plan["action"] in ("move", "review") and plan["name"]:
                jobs.append({"row": row, "src": self.files[row],
                             "folder": plan["folder"], "name": plan["name"]})
                if self.cell(row, STATUS_COL).startswith("OCR"):
                    ocr_count += 1
            elif plan["action"] == "none":
                excluded["아직 분석하지 않음(대기)"] += 1
            else:
                excluded[plan["reason"] or "옮기지 않음"] += 1
        if not jobs:
            QMessageBox.information(self, "정리 실행", "정리할 파일이 없습니다. 먼저 [분석]을 실행하세요.")
            return

        base = QFileDialog.getExistingDirectory(self, "정리한 파일을 저장할 위치를 선택하세요")
        if not base:
            return
        root = os.path.join(base, "판결문 정리")

        move = self.settings_provider().get("file_mode", 0) == 1
        verb = "이동" if move else "복사"
        groups = Counter((job["folder"].split("/")[0] or "(저장 위치 바로 아래)") for job in jobs)
        lines = [f"{verb}할 파일: {len(jobs)}개"]
        lines += [f"    {name}: {n}개" for name, n in groups.most_common()]
        if excluded:
            lines.append("")
            lines.append(f"{verb}하지 않는 파일:")
            lines += [f"    {reason}: {n}개" for reason, n in excluded.most_common()]
        if ocr_count:
            lines.append("")
            lines.append(f"※ OCR로 읽은 {ocr_count}개가 포함되어 있습니다. "
                         "미리보기로 확인하지 않았다면 취소하고 확인하세요.")
        lines.append("")
        lines.append("저장 위치: " + root)
        if move:
            lines.append("※ 이동: 파일을 정리된 위치로 옮기고 원래 자리에서는 사라집니다.")
            lines.append("복사본이 원본과 똑같은지 확인한 뒤에만 원본을 지우며, 기록 파일이 저장되어")
            lines.append("[이동 되돌리기]로 원래 자리로 돌려놓을 수 있습니다.")
            lines.append("같은 이름이 이미 있으면 덮어쓰지 않고 번호를 붙입니다.")
        else:
            lines.append("원본은 그대로 두고 복사만 합니다. 같은 이름이 이미 있으면 덮어쓰지 않고 "
                         "번호를 붙입니다(내용이 같으면 건너뜁니다).")
        box = QMessageBox(self)
        box.setWindowTitle("정리 실행 확인")
        box.setText("\n".join(lines))
        start_button = box.addButton(f"{verb} 시작", QMessageBox.AcceptRole)
        cancel_button = box.addButton("취소", QMessageBox.RejectRole)
        if move:
            box.setDefaultButton(cancel_button)      # 이동은 실수로 엔터를 눌러도 시작되지 않게
        box.exec()
        if box.clickedButton() != start_button:
            return

        self._loading = True
        for r in range(self.table.rowCount()):
            self.table.setItem(r, RESULT_COL, make_item(""))
        self._loading = False

        self.copy_counts = Counter()
        self.copy_root = root
        self.copy_move = move
        self.set_mode("copy")
        self.begin_progress(len(jobs))
        worker = CopyWorker(jobs, root, move)
        self.copy_log = worker.log_path
        worker.progress.connect(self.on_copy_progress)
        self.start_thread(worker, "copy")
        self.refresh_state()

    def on_copy_progress(self, i, total, row, result, dest, seconds):
        item = make_item(result)
        item.setToolTip(dest or result)
        if "원본 삭제 실패" in result:
            item.setBackground(QColor(255, 230, 180))
            self.copy_counts["원본남음"] += 1
        elif result.startswith("복사 완료") or result.startswith("이동 완료"):
            item.setBackground(QColor(200, 235, 200))
            self.copy_counts["복사"] += 1
        elif result.startswith("이미 있음"):
            item.setBackground(QColor(225, 232, 245))
            self.copy_counts["건너뜀"] += 1
        else:
            item.setBackground(QColor(255, 200, 200))
            self.copy_counts["실패"] += 1
        self._loading = True
        self.table.setItem(row, RESULT_COL, item)
        self._loading = False
        self.durations.append(seconds)
        self.done_count = i
        self.progress_bar.setValue(i)
        self.refresh_state()

    # ----- 이동 되돌리기 -----
    def undo_clicked(self):
        if self.mode is not None:
            return
        start_dir = self.copy_root if self.copy_root and os.path.isdir(self.copy_root) else ""
        path, _ = QFileDialog.getOpenFileName(
            self, "되돌릴 정리 기록 파일을 선택하세요 (정리기록_날짜.csv)", start_dir,
            "정리 기록 (정리기록_*.csv);;CSV 파일 (*.csv)")
        if not path:
            return
        answer = QMessageBox.question(
            self, "이동 되돌리기",
            "이 기록에서 '이동 완료'된 파일을 원래 자리로 돌려놓습니다.\n\n"
            f"기록: {os.path.basename(path)}\n"
            "원래 자리에 같은 이름의 파일이 이미 있으면 덮어쓰지 않고 건너뜁니다.\n계속할까요?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        dialog = QProgressDialog("원래 자리로 되돌리는 중...", "중단", 0, 0, self)
        dialog.setWindowTitle("이동 되돌리기")
        dialog.setWindowModality(Qt.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.show()

        def progress(i, total, _result):
            dialog.setMaximum(total)
            dialog.setValue(i)
            QApplication.processEvents()
            return not dialog.wasCanceled()

        try:
            counts, total = undo_moves(path, progress)
        except Exception as e:
            dialog.close()
            QMessageBox.critical(self, "이동 되돌리기",
                                 "기록 파일을 읽지 못했습니다.\n" + type(e).__name__ + ": " + str(e))
            return
        dialog.close()
        if total == 0:
            QMessageBox.information(self, "이동 되돌리기",
                                    "되돌릴 '이동 완료' 기록이 없습니다.\n(복사로 정리한 기록이거나, 이미 되돌린 기록일 수 있습니다)")
            return
        lines = [f"{name}: {n}개" for name, n in counts.items()]
        QMessageBox.information(self, "이동 되돌리기", f"기록 {total}개를 처리했습니다.\n\n" + "\n".join(lines))

    # ----- 종료 -----
    def can_close(self):
        if self.mode is not None:
            answer = QMessageBox.question(
                self, "종료", "작업이 진행 중입니다. 중단하고 종료할까요?\n"
                "(지금 처리 중인 파일이 끝날 때까지 몇 초 걸릴 수 있습니다)",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return False
            if self.worker is not None:
                self.worker.stop()
            if self.thread is not None:
                self.thread.quit()
                self.thread.wait(60000)
            return True
        if self.edit_stats:
            answer = QMessageBox.question(
                self, "종료", "수정한 내용은 아직 저장되지 않습니다. 종료할까요?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            return answer == QMessageBox.Yes
        return True


class MainWindow(QTabWidget):
    def __init__(self):
        super().__init__()
        self.setTabBar(NoWheelTabBar())          # 휠로 '정리'/'설정' 탭이 바뀌지 않게
        self.setWindowTitle(f"판결문 자동정리기 v{__version__}")
        self.resize(1300, 700)
        self.settings_tab = SettingsTab()
        self.main_tab = MainTab(self.settings_tab.get_settings)
        self.settings_tab.changed.connect(self.main_tab.refresh_plan)
        self.addTab(self.main_tab, "정리")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.settings_tab)
        self.addTab(scroll, "설정")

    def closeEvent(self, event):
        if self.main_tab.can_close():
            event.accept()
        else:
            event.ignore()


app = QApplication(sys.argv)
app.setStyle("Fusion")
app.setFont(QFont(UI_FONT, UI_FONT_SIZE))
light = QPalette()
light.setColor(QPalette.Window, QColor(240, 240, 240))
light.setColor(QPalette.WindowText, QColor(0, 0, 0))
light.setColor(QPalette.Base, QColor(255, 255, 255))
light.setColor(QPalette.AlternateBase, QColor(245, 245, 245))
light.setColor(QPalette.ToolTipBase, QColor(255, 255, 255))
light.setColor(QPalette.ToolTipText, QColor(0, 0, 0))
light.setColor(QPalette.Text, QColor(0, 0, 0))
light.setColor(QPalette.Button, QColor(240, 240, 240))
light.setColor(QPalette.ButtonText, QColor(0, 0, 0))
light.setColor(QPalette.PlaceholderText, QColor(120, 120, 120))
light.setColor(QPalette.Highlight, QColor(48, 140, 198))
light.setColor(QPalette.HighlightedText, QColor(255, 255, 255))
light.setColor(QPalette.Disabled, QPalette.Text, QColor(130, 130, 130))
light.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(130, 130, 130))
light.setColor(QPalette.Disabled, QPalette.WindowText, QColor(130, 130, 130))
app.setPalette(light)
window = MainWindow()
window.show()
sys.exit(app.exec())