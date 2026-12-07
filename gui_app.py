import os
import sys
from collections import Counter

import pypdfium2 as pdfium
from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QMenu, QMessageBox, QProgressBar, QPushButton,
    QScrollArea, QSplitter, QTabWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from extract_info import collect_pdfs, extract_info
from planner import build_plans

COLUMNS = ["파일명", "법원", "사건번호", "사건명", "선고일", "유형", "예정 폴더", "예정 파일명", "상태"]
COLUMN_WIDTHS = [160, 130, 110, 160, 90, 50, 130, 240]   # 마지막(상태) 열은 남는 공간을 채움
EDITABLE = {1, 2, 3, 4, 5}
PLAN_FOLDER_COL = 6
PLAN_NAME_COL = 7
STATUS_COL = 8


def make_item(text, editable=False):
    item = QTableWidgetItem(text)
    item.setToolTip(text)
    if not editable:
        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
    return item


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


class Worker(QObject):
    progress = Signal(int, int, dict)
    finished = Signal()

    def __init__(self, files):
        super().__init__()
        self.files = files
        self._stop = False

    def stop(self):
        self._stop = True

    def work(self):
        total = len(self.files)
        for i, path in enumerate(self.files, start=1):
            if self._stop:
                break
            try:
                info = extract_info(path)
            except Exception as e:
                info = {"파일": path, "상태": "오류: " + type(e).__name__}
            self.progress.emit(i, total, info)
        self.finished.emit()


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


class SettingsTab(QWidget):
    """정리 규칙 설정 화면. 바뀔 때마다 changed 신호를 보내 표의 예정 열을 갱신한다."""

    changed = Signal()
    FOLDER_OPTIONS = ["사건 유형 → 연도", "연도 → 사건 유형", "사건 유형 → 법원 → 연도"]
    SEPARATORS = {"밑줄 ( _ )": "_", "하이픈 ( - )": "-", "공백": " ", "붙여 쓰기": ""}

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)

        note = QLabel("※ 이 설정은 '정리' 탭의 예정 폴더·예정 파일명에 바로 반영됩니다. "
                      "실제 파일 복사는 아직 연결되지 않았습니다.")
        note.setStyleSheet("color: #a05a00;")
        layout.addWidget(note)

        box = QGroupBox("정리할 사건 유형")
        row = QHBoxLayout(box)
        self.type_checks = {}
        for name in ["민사", "형사", "가사", "행정"]:
            cb = QCheckBox(name)
            cb.setChecked(True)
            self.type_checks[name] = cb
            row.addWidget(cb)
        row.addWidget(QLabel("(분류하지 못한 파일은 아래 '분류 실패 시' 설정에 따라 처리)"))
        row.addStretch()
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

        for cb in list(self.type_checks.values()) + list(self.name_checks.values()):
            cb.stateChanged.connect(self.refresh)
        for combo in (self.folder_combo, self.year_combo, self.sep_combo, self.fail_combo):
            combo.currentIndexChanged.connect(self.refresh)
        self.refresh()

    def get_settings(self):
        return {
            "types": {n for n, cb in self.type_checks.items() if cb.isChecked()},
            "folder_mode": self.folder_combo.currentIndex(),
            "year_mode": self.year_combo.currentIndex(),
            "name_parts": [n for n, cb in self.name_checks.items() if cb.isChecked()],
            "sep": self.SEPARATORS[self.sep_combo.currentText()],
            "fail_mode": self.fail_combo.currentIndex(),
        }

    def refresh(self, *_):
        t, y, c = "민사", "2024", "서울중앙지방법원"
        option = self.folder_combo.currentText()
        if option == self.FOLDER_OPTIONS[0]:
            path = f"{t}/{y}/"
        elif option == self.FOLDER_OPTIONS[1]:
            path = f"{y}/{t}/"
        else:
            path = f"{t}/{c}/{y}/"
        self.folder_example.setText("판결문 정리/" + path + "  (가상 예시)")

        sample = {"연도": y, "법원": c, "사건번호": "2024가합12345", "사건명": "대여금"}
        sep = self.SEPARATORS[self.sep_combo.currentText()]
        parts = [sample[k] for k in ["연도", "법원", "사건번호", "사건명"]
                 if self.name_checks[k].isChecked()]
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
        self.thread = None
        self.worker = None
        self._loading = False
        self.edit_stats = Counter()

        # 이 탭 어디에 끌어다 놓아도 파일이 추가된다
        self.setAcceptDrops(True)

        layout = QVBoxLayout(self)
        hint = QLabel("PDF 파일이나 폴더를 이 화면 어디에든 끌어다 놓으세요  |  "
                      "예정 폴더·파일명은 '설정' 탭의 선택을 따릅니다 (아직 복사하지 않습니다)")
        hint.setStyleSheet("color: #666;")
        layout.addWidget(hint)
        self.count_label = QLabel("불러온 PDF: 0개")
        layout.addWidget(self.count_label)

        splitter = QSplitter(Qt.Horizontal)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(True)   # 왼쪽 자동 순번
        self.table.setEditTriggers(QTableWidget.DoubleClicked | QTableWidget.EditKeyPressed)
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
        splitter.addWidget(self.table)

        self.preview = PreviewPanel()
        splitter.addWidget(self.preview)
        splitter.setSizes([800, 400])
        layout.addWidget(splitter, 1)

        self.edit_label = QLabel("수정 통계(값은 저장하지 않음): 없음")
        layout.addWidget(self.edit_label)

        self.progress_bar = QProgressBar()
        layout.addWidget(self.progress_bar)

        buttons = QHBoxLayout()
        self.run_button = QPushButton("실행")
        self.run_button.clicked.connect(self.run)
        self.exit_button = QPushButton("종료")
        self.exit_button.clicked.connect(lambda: self.window().close())
        buttons.addWidget(self.run_button, 1)
        buttons.addWidget(self.exit_button)
        layout.addLayout(buttons)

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
            return
        keys = ["법원", "사건번호", "사건명", "선고일", "유형"]
        rows = []
        for r in range(count):
            data = {k: self.cell(r, 1 + i) for i, k in enumerate(keys)}
            data["상태"] = self.cell(r, STATUS_COL)
            rows.append(data)
        names = [os.path.basename(p) for p in self.files]
        plans = build_plans(rows, names, self.settings_provider())
        was_loading = self._loading
        self._loading = True
        for r, plan in enumerate(plans):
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
    def add_paths(self, paths):
        if self.thread is not None:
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
        self._loading = False
        self.count_label.setText(f"불러온 PDF: {len(self.files)}개")
        self.refresh_plan()

    # ----- 목록에서 제거 (원본 파일은 건드리지 않음) -----
    def on_context_menu(self, pos):
        if self.thread is not None:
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
        self.refresh_plan()

    # ----- 미리보기 -----
    def on_row_selected(self, row, col, prev_row, prev_col):
        if self._loading or row < 0 or row >= len(self.files):
            return
        if self.thread is not None:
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

    # ----- 분석 (새로 불러온 '대기' 파일만) -----
    def run(self):
        pending = [p for row, p in enumerate(self.files)
                   if self.table.item(row, STATUS_COL).text() == "대기"]
        if not self.files:
            self.count_label.setText("먼저 PDF를 불러오세요.")
            return
        if not pending:
            self.count_label.setText("새로 분석할 파일이 없습니다 (이미 분석한 파일은 다시 분석하지 않습니다)")
            return
        self.run_button.setEnabled(False)
        self.progress_bar.setMaximum(len(pending))
        self.progress_bar.setValue(0)
        self.count_label.setText("분석 중... (처음 한 번은 OCR 준비로 20~30초 걸립니다)")
        self.thread = QThread()
        self.worker = Worker(pending)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.work)
        self.worker.progress.connect(self.on_progress)
        self.worker.finished.connect(self.on_finished)
        self.worker.finished.connect(self.thread.quit)
        self.thread.finished.connect(self.cleanup)
        self.thread.start()

    def on_progress(self, i, total, info):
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
        self.progress_bar.setValue(i)
        self.count_label.setText(f"분석 중... {i}/{total}")

    def on_finished(self):
        self.count_label.setText(
            f"분석 완료: 전체 {len(self.files)}개 (노랑=OCR 확인, 빨강=검토 필요, 초록=사용자확인)")

    def cleanup(self):
        self.thread.deleteLater()
        self.worker.deleteLater()
        self.thread = None
        self.worker = None
        self.run_button.setEnabled(True)

    # ----- 종료 -----
    def can_close(self):
        if self.thread is not None:
            answer = QMessageBox.question(
                self, "종료", "분석이 진행 중입니다. 중단하고 종료할까요?\n"
                "(현재 파일 처리가 끝날 때까지 몇 초 걸릴 수 있습니다)",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return False
            self.worker.stop()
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
        self.addTab(self.settings_tab, "설정")

    def closeEvent(self, event):
        if self.main_tab.can_close():
            event.accept()
        else:
            event.ignore()


app = QApplication(sys.argv)
window = MainWindow()
window.show()
sys.exit(app.exec())