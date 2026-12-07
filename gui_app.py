import csv
import filecmp
import os
import shutil
import sys
import threading
import time
from collections import Counter
from datetime import datetime

import pypdfium2 as pdfium
from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPixmap, QPalette, QColor
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QMenu, QMessageBox, QProgressBar,
    QListWidget, QListWidgetItem, QPushButton, QScrollArea, QSplitter, QTabWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from extract_info import collect_pdfs, extract_info
from planner import (FOLDER_ITEMS, FOLDER_ORDERS, NAME_ITEMS, NAME_ORDER, SPECIAL_TYPES,
                     build_plans, folder_keys)
from settings_tab import SettingsTab

COLUMNS = ["파일명", "법원", "사건번호", "사건명", "선고일", "유형",
           "예정 폴더", "예정 파일명", "상태", "복사결과"]
COLUMN_WIDTHS = [160, 130, 110, 160, 90, 50, 130, 240, 150]   # 마지막(복사결과) 열은 남는 공간을 채움
EDITABLE = {1, 2, 3, 4, 5}
PLAN_FOLDER_COL = 6
PLAN_NAME_COL = 7
STATUS_COL = 8
RESULT_COL = 9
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
    return f"{hours}시간 {minutes:02d}분"


def render_page(path, index, scale=2):
    """PDF의 index번째 페이지(0부터)를 그림으로 만든다. 메모리에서만 쓰고 저장하지 않는다."""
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

    def __init__(self, jobs, root):
        super().__init__()
        self.jobs = jobs
        self.root = root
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
            writer.writerow(["원본", "복사된 위치", "결과"])
            for i, job in enumerate(self.jobs, start=1):
                if not self.checkpoint():
                    stopped = True
                    break
                t0 = time.monotonic()
                try:
                    result, dest = copy_one(job["src"], self.root, job["folder"], job["name"])
                except Exception as e:
                    result, dest = "실패: " + type(e).__name__, ""
                writer.writerow([job["src"], dest, result])
                log.flush()
                self.progress.emit(i, total, job["row"], result, dest, time.monotonic() - t0)
        except Exception as e:
            error = type(e).__name__ + ": " + str(e)
        finally:
            if log:
                log.close()
        self.finished.emit(stopped, error)


class ImageView(QScrollArea):
    """이미지를 보여 주는 영역. Ctrl+휠로 확대/축소."""

    def __init__(self):
        super().__init__()
        self.label = QLabel()
        self.label.setAlignment(Qt.AlignCenter)
        self.setWidget(self.label)
        self.setWidgetResizable(False)
        self.base = None
        self.zoom = 1.0
        self.set_message("표에서 파일을 선택하면 미리보기가 보입니다")

    def set_message(self, text):
        self.base = None
        self.label.setPixmap(QPixmap())
        self.label.setText(text)
        self.label.adjustSize()

    def set_pixmap(self, pm):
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
        else:
            super().wheelEvent(event)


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
        self.prev_button.clicked.connect(lambda: self.go(-1))
        self.next_button.clicked.connect(lambda: self.go(1))
        nav.addWidget(self.prev_button)
        nav.addWidget(self.page_label, 1)
        nav.addWidget(self.next_button)
        layout.addLayout(nav)
        self.view = ImageView()
        layout.addWidget(self.view, 1)
        self.set_message("표에서 파일을 선택하면 미리보기가 보입니다")

    def set_message(self, text):
        self.path = None
        self.total = 0
        self.page_label.setText("")
        self.prev_button.setEnabled(False)
        self.next_button.setEnabled(False)
        self.view.set_message(text)

    def show_file(self, path):
        self.path = path
        self.index = 0
        self.show_page()

    def go(self, step):
        if self.path:
            self.index += step
            self.show_page()

    def show_page(self):
        try:
            pm, self.index, self.total = render_page(self.path, self.index)
        except Exception as e:
            self.set_message("미리보기 실패: " + type(e).__name__)
            return
        self.view.set_pixmap(pm)
        self.page_label.setText(f"{self.index + 1} / {self.total} 페이지")
        self.prev_button.setEnabled(self.index > 0)
        self.next_button.setEnabled(self.index < self.total - 1)


class OldSettingsTab(QWidget):
    """정리 규칙 설정 화면. 바뀔 때마다 changed 신호를 보내 표의 예정 열을 갱신한다."""

    changed = Signal()
    FOLDER_OPTIONS = ["사건 유형 → 연도", "연도 → 사건 유형", "사건 유형 → 법원 → 연도"]
    SEPARATORS = {"밑줄 ( _ )": "_", "하이픈 ( - )": "-", "공백": " ", "붙여 쓰기": ""}

    def __init__(self):
        super().__init__()
        self._filling = False
        self._custom_ready = False
        layout = QVBoxLayout(self)

        note = QLabel("※ 이 설정은 '정리' 탭의 예정 폴더·예정 파일명에 바로 반영되고, "
                      "[정리 실행]을 누를 때 적용됩니다.")
        note.setStyleSheet("color: #a05a00;")
        layout.addWidget(note)

        box = QGroupBox("정리할 사건 유형")
        outer = QVBoxLayout(box)
        row = QHBoxLayout()
        self.type_checks = {}
        for name in ["민사", "형사", "가사", "행정", "특허", "헌법재판", "감치"]:
            cb = QCheckBox(name)
            cb.setChecked(True)
            self.type_checks[name] = cb
            row.addWidget(cb)
        row.addStretch()
        outer.addLayout(row)
        row = QHBoxLayout()
        for name in ["집행·경매", "회생·파산"]:
            cb = QCheckBox(name)
            cb.setChecked(True)
            self.type_checks[name] = cb
            row.addWidget(cb)
        row.addWidget(QLabel("← 아래 '따로 분리'를 켰을 때만 적용됩니다 (끄면 민사에 포함)"))
        row.addStretch()
        outer.addLayout(row)
        outer.addWidget(QLabel("(분류표에 없는 사건은 아래 '분류 실패 시' 설정에 따라 처리)"))
        layout.addWidget(box)

        box = QGroupBox("세분화 (선택 사항 - 쓰지 않으면 그대로 두세요)")
        col = QVBoxLayout(box)
        self.split_check = QCheckBox("집행·경매, 회생·파산을 민사에서 따로 분리")
        self.sub_check = QCheckBox("세부 종류 폴더 추가 (본안·신청·항고 등 / 가사는 소송·비송·신청 등)")
        self.level_check = QCheckBox("심급 폴더 추가 (1심·항소심·상고심 등)")
        self.title_check = QCheckBox("사건명 폴더 추가 (맨 마지막 단계, 예: 이혼 / 대여금)")
        for cb in (self.split_check, self.sub_check, self.level_check, self.title_check):
            col.addWidget(cb)
        layout.addWidget(box)

        box = QGroupBox("폴더 정리 기준")
        form = QFormLayout(box)
        self.folder_combo = QComboBox()
        self.folder_combo.addItems(self.FOLDER_OPTIONS)
        form.addRow("폴더 구조", self.folder_combo)
        self.year_combo = QComboBox()
        self.year_combo.addItems(["선고일 기준 (권장)", "사건번호의 연도 기준"])
        form.addRow("연도 기준", self.year_combo)
        self.folder_example = QLabel()
        form.addRow("예시", self.folder_example)
        layout.addWidget(box)

        box = QGroupBox("파일명 규칙")
        form = QFormLayout(box)
        self.keep_name_check = QCheckBox("원래 파일명 그대로 사용 (폴더만 정리)")
        form.addRow(self.keep_name_check)
        row = QHBoxLayout()
        self.name_checks = {}
        for name in ["연도", "법원", "사건번호", "사건명"]:
            cb = QCheckBox(name)
            cb.setChecked(name != "법원")
            self.name_checks[name] = cb
            row.addWidget(cb)
        row.addStretch()
        form.addRow("포함할 항목", row)
        self.sep_combo = QComboBox()
        self.sep_combo.addItems(list(self.SEPARATORS.keys()))
        form.addRow("항목 구분", self.sep_combo)
        self.name_example = QLabel()
        form.addRow("예시", self.name_example)
        layout.addWidget(box)

        box = QGroupBox("세부 설정 (고급) - 끌어서 순서 정하기")
        col = QVBoxLayout(box)
        self.custom_check = QCheckBox(
            "세부 설정 사용 (켜면 위의 '폴더 구조'·'세분화'·'포함할 항목' 대신 아래 목록이 적용됩니다)")
        col.addWidget(self.custom_check)
        row = QHBoxLayout()
        self.folder_list = self.make_list()
        self.name_list = self.make_list()
        left = QVBoxLayout()
        left.addWidget(QLabel("폴더 단계  (위 = 바깥 폴더, 아래 = 안쪽 폴더)"))
        left.addWidget(self.folder_list)
        right = QVBoxLayout()
        right.addWidget(QLabel("파일명 항목  (위 = 앞, 아래 = 뒤)"))
        right.addWidget(self.name_list)
        row.addLayout(left)
        row.addLayout(right)
        col.addLayout(row)
        col.addWidget(QLabel("체크한 항목만 쓰이고, 항목을 끌어서 위아래로 옮기면 순서가 바뀝니다."))
        layout.addWidget(box)

        box = QGroupBox("예외 처리")
        form = QFormLayout(box)
        self.fail_combo = QComboBox()
        self.fail_combo.addItems(["'검토 필요' 폴더로 보냄 (권장)", "옮기지 않고 목록에만 표시"])
        form.addRow("분류 실패 시", self.fail_combo)
        self.copy_combo = QComboBox()
        self.copy_combo.addItems(["복사 (원본 유지, 권장)"])
        form.addRow("파일 처리", self.copy_combo)
        layout.addWidget(box)

        layout.addStretch()

        bottom = QHBoxLayout()
        bottom.addStretch()
        exit_button = QPushButton("종료")
        exit_button.clicked.connect(lambda: self.window().close())
        bottom.addWidget(exit_button)
        layout.addLayout(bottom)

        checks = (list(self.type_checks.values()) + list(self.name_checks.values())
                  + [self.split_check, self.sub_check, self.level_check, self.title_check])
        for cb in checks + [self.keep_name_check]:
            cb.stateChanged.connect(self.refresh)
        for combo in (self.folder_combo, self.year_combo, self.sep_combo, self.fail_combo):
            combo.currentIndexChanged.connect(self.refresh)
        self.custom_check.toggled.connect(self.on_custom_toggled)
        for lw in (self.folder_list, self.name_list):
            lw.itemChanged.connect(self.refresh)
            model = lw.model()
            for signal in (model.rowsMoved, model.rowsInserted, model.rowsRemoved):
                signal.connect(lambda *_: QTimer.singleShot(0, self.refresh))
        self.refresh()

    # ----- 끌어서 순서 정하는 목록 -----
    def make_list(self):
        lw = QListWidget()
        lw.setDragDropMode(QListWidget.InternalMove)
        lw.setDefaultDropAction(Qt.MoveAction)
        lw.setFixedHeight(190)
        return lw

    def fill_list(self, lw, items, checked):
        self._filling = True
        lw.clear()
        for key in items:
            item = QListWidgetItem(key)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if key in checked else Qt.Unchecked)
            lw.addItem(item)
        self._filling = False

    def checked_keys(self, lw):
        keys = []
        for i in range(lw.count()):
            item = lw.item(i)
            if item.checkState() == Qt.Checked:
                keys.append(item.text())
        return keys

    def on_custom_toggled(self, on):
        if on and not self._custom_ready:
            # 처음 켤 때는 지금의 간단 설정을 목록에 옮겨 담는다
            order = FOLDER_ORDERS[self.folder_combo.currentIndex()]
            keys = folder_keys(order, self.sub_check.isChecked(), self.level_check.isChecked(),
                               self.title_check.isChecked())
            self.fill_list(self.folder_list, keys + [k for k in FOLDER_ITEMS if k not in keys], set(keys))
            names = [k for k in NAME_ORDER if self.name_checks[k].isChecked()]
            self.fill_list(self.name_list, names + [k for k in NAME_ITEMS if k not in names], set(names))
            self._custom_ready = True
        self.refresh()

    def get_settings(self):
        custom = self.custom_check.isChecked()
        return {
            "types": {n for n, cb in self.type_checks.items() if cb.isChecked()},
            "folder_mode": self.folder_combo.currentIndex(),
            "year_mode": self.year_combo.currentIndex(),
            "name_parts": [n for n, cb in self.name_checks.items() if cb.isChecked()],
            "sep": self.SEPARATORS[self.sep_combo.currentText()],
            "fail_mode": self.fail_combo.currentIndex(),
            "keep_name": self.keep_name_check.isChecked(),
            "split_special": self.split_check.isChecked(),
            "use_sub": self.sub_check.isChecked(),
            "use_level": self.level_check.isChecked(),
            "use_title": self.title_check.isChecked(),
            "custom_folder": self.checked_keys(self.folder_list) if custom else None,
            "custom_name": self.checked_keys(self.name_list) if custom else None,
        }

    def refresh(self, *_):
        if self._filling:
            return
        custom = self.custom_check.isChecked()
        keep = self.keep_name_check.isChecked()

        t, y, c = "가사", "2024", "서울가정법원"
        fsample = {"유형": t, "세분류": "소송", "심급": "1심", "연도": y, "법원": c, "사건명": "이혼"}
        if custom:
            keys = self.checked_keys(self.folder_list)
        else:
            order = FOLDER_ORDERS[self.folder_combo.currentIndex()]
            keys = folder_keys(order, self.sub_check.isChecked(), self.level_check.isChecked(),
                               self.title_check.isChecked())
        if keys:
            path = "/".join(fsample[k] for k in keys) + "/"
        else:
            path = "(폴더 없이 바로 저장)"
        self.folder_example.setText("판결문 정리/" + path + "  (가상 예시)")

        for name in SPECIAL_TYPES:
            self.type_checks[name].setEnabled(self.split_check.isChecked())
        # 세부 설정을 켜면 간단 설정은 잠그고, 목록을 활성화한다
        for widget in (self.folder_combo, self.sub_check, self.level_check, self.title_check):
            widget.setEnabled(not custom)
        for cb in self.name_checks.values():
            cb.setEnabled(not keep and not custom)
        self.sep_combo.setEnabled(not keep)
        self.folder_list.setEnabled(custom)
        self.name_list.setEnabled(custom and not keep)

        if keep:
            self.name_example.setText("(원래 파일명 그대로)")
        else:
            sample = {"연도": y, "법원": c, "사건번호": "2024드단12345", "사건명": "이혼",
                      "선고일": "2024-05-03", "유형": t, "세분류": "소송", "심급": "1심"}
            sep = self.SEPARATORS[self.sep_combo.currentText()]
            if custom:
                names = self.checked_keys(self.name_list)
            else:
                names = [k for k in NAME_ORDER if self.name_checks[k].isChecked()]
            parts = [sample[k] for k in names]
            if parts:
                self.name_example.setText(sep.join(parts) + ".pdf")
            else:
                self.name_example.setText("(항목을 하나 이상 선택하세요 - 선택이 없으면 원래 파일명 유지)")
        self.changed.emit()


class MainTab(QWidget):
    def __init__(self, settings_provider):
        super().__init__()
        self.settings_provider = settings_provider
        self.files = []
        self.plans = []
        self.thread = None
        self.worker = None
        self.mode = None            # None / "analysis" / "copy" (작업 중일 때만)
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
                      "② [분석]  →  ③ 표를 확인·수정  →  ④ [정리 실행]으로 복사 (원본은 그대로)")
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
        layout.addLayout(add_row)
        self.count_label = QLabel("불러온 PDF: 0개")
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

        self.state_label = QLabel("")
        layout.addWidget(self.state_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setFormat("")
        layout.addWidget(self.progress_bar)

        buttons = QHBoxLayout()
        self.analyze_button = QPushButton("분석")
        self.pause_button = QPushButton("일시중지")
        self.stop_button = QPushButton("중지")
        self.copy_button = QPushButton("정리 실행")
        self.exit_button = QPushButton("종료")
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
        layout.addLayout(buttons)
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
        self.table.verticalHeader().setSectionsMovable(not busy)
        self.pause_button.setEnabled(busy)
        self.stop_button.setEnabled(busy)
        self.pause_button.setText("일시중지")
        self.progress_bar.setStyleSheet("")
        if not busy:
            self.state_label.setText("")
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
        noun = "분석" if self.mode == "analysis" else "복사"
        if self.stopping:
            text = f"⏹ 중지 요청됨 - 지금 처리 중인 파일이 끝나면 멈춥니다 ({i}/{total} {noun} 완료)"
            color = "#b00020"
        elif self.pause_state == "requested":
            text = (f"⏳ 일시중지 요청됨 - 지금 처리 중인 파일이 끝나면 멈춥니다 ({i}/{total} {noun} 완료)"
                    + self.time_text())
            color = "#c06000"
        elif self.pause_state == "paused":
            text = (f"⏸ 일시중지됨 - {i}/{total} {noun} 완료, 남은 {total - i}개"
                    + self.time_text() + "  ([재개]를 누르면 이어서 진행합니다)")
            color = "#c06000"
        elif i == 0 and self.mode == "analysis":
            text = ("▶ 분석 시작 중... (처음 한 번은 OCR 준비로 20~30초 걸립니다)"
                    " · 경과 " + fmt_duration(self.active))
            color = "#1a6b1a"
        else:
            text = f"▶ {noun} 중 {i}/{total}" + self.time_text()
            color = "#1a6b1a"
        self.state_label.setStyleSheet(f"color: {color}; font-weight: bold; font-size: 14px;")
        self.state_label.setText(text)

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
        keys = ["법원", "사건번호", "사건명", "선고일", "유형"]
        rows = []
        for r in range(count):
            data = {k: self.cell(r, 1 + i) for i, k in enumerate(keys)}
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
                for col in range(1, 6):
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
        self.preview.set_message("표에서 파일을 선택하면 미리보기가 보입니다")
        self.count_label.setText(f"불러온 PDF: {len(self.files)}개")
        self.renumber()
        self.refresh_plan()

    # ----- 미리보기 -----
    def on_row_selected(self, row, col, prev_row, prev_col):
        if self._loading or row < 0 or row >= len(self.files):
            return
        if self.mode == "analysis":
            self.preview.set_message("분석이 끝난 뒤 미리보기가 가능합니다")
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
            self.progress_bar.setStyleSheet("")
        self.refresh_state()

    def on_paused_now(self):
        if self.pause_state == "requested" and not self.stopping:
            self.pause_state = "paused"
            self.pause_button.setText("재개")
            self.pause_button.setEnabled(True)
            self.progress_bar.setStyleSheet("QProgressBar::chunk { background-color: #e08a00; }")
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
                self.count_label.setText(
                    f"분석 중지됨 ({self.done_count}개 분석, 소요 {elapsed}): 남은 {waiting}개는 "
                    "'대기' 상태입니다. [분석]을 누르면 이어서 분석합니다")
            else:
                self.count_label.setText(
                    f"분석 완료: 전체 {len(self.files)}개, 소요 {elapsed} "
                    "(노랑=OCR 확인, 빨강=검토 필요, 초록=사용자확인)")
            return

        counts = self.copy_counts
        done = sum(counts.values())
        remaining = self.total_count - done
        summary = (f"새로 복사 {counts['복사']}개, 이미 있음(건너뜀) {counts['건너뜀']}개, "
                   f"실패 {counts['실패']}개")
        if error:
            self.count_label.setText("복사 중 오류가 났습니다")
            QMessageBox.critical(self, "정리 실행", "복사를 시작하거나 진행하지 못했습니다.\n" + error)
            return
        if stopped:
            self.count_label.setText(f"복사 중지됨: {summary}, 남은 {remaining}개 (소요 {elapsed})")
            text = f"중지했습니다.\n{summary}\n복사하지 않은 파일: {remaining}개"
        else:
            self.count_label.setText(f"정리 완료: {summary} (소요 {elapsed})")
            text = f"정리를 마쳤습니다.\n{summary}\n소요 시간: {elapsed}"
        text += f"\n\n저장 위치: {self.copy_root}\n기록 파일: {os.path.basename(self.copy_log)}"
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
        values = [info.get("법원") or "", info.get("사건번호") or "", info.get("사건명") or "",
                  info.get("선고일") or "", info.get("유형") or ""]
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
            QMessageBox.information(self, "정리 실행", "복사할 파일이 없습니다. 먼저 [분석]을 실행하세요.")
            return

        base = QFileDialog.getExistingDirectory(self, "정리한 파일을 저장할 위치를 선택하세요")
        if not base:
            return
        root = os.path.join(base, "판결문 정리")

        groups = Counter((job["folder"].split("/")[0] or "(저장 위치 바로 아래)") for job in jobs)
        lines = [f"복사할 파일: {len(jobs)}개"]
        lines += [f"    {name}: {n}개" for name, n in groups.most_common()]
        if excluded:
            lines.append("")
            lines.append("복사하지 않는 파일:")
            lines += [f"    {reason}: {n}개" for reason, n in excluded.most_common()]
        if ocr_count:
            lines.append("")
            lines.append(f"※ OCR로 읽은 {ocr_count}개가 포함되어 있습니다. "
                         "미리보기로 확인하지 않았다면 취소하고 확인하세요.")
        lines.append("")
        lines.append("저장 위치: " + root)
        lines.append("원본은 그대로 두고 복사만 합니다. 같은 이름이 이미 있으면 덮어쓰지 않고 "
                     "번호를 붙입니다(내용이 같으면 건너뜁니다).")
        box = QMessageBox(self)
        box.setWindowTitle("정리 실행 확인")
        box.setText("\n".join(lines))
        start_button = box.addButton("복사 시작", QMessageBox.AcceptRole)
        box.addButton("취소", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() != start_button:
            return

        self._loading = True
        for r in range(self.table.rowCount()):
            self.table.setItem(r, RESULT_COL, make_item(""))
        self._loading = False

        self.copy_counts = Counter()
        self.copy_root = root
        self.set_mode("copy")
        self.begin_progress(len(jobs))
        worker = CopyWorker(jobs, root)
        self.copy_log = worker.log_path
        worker.progress.connect(self.on_copy_progress)
        self.start_thread(worker, "copy")
        self.refresh_state()

    def on_copy_progress(self, i, total, row, result, dest, seconds):
        item = make_item(result)
        item.setToolTip(dest or result)
        if result.startswith("복사 완료"):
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
        self.setWindowTitle("판결문 자동정리기")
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