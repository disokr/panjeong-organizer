"""설정 탭 화면. gui_app.py에서 가져다 쓴다. (이 파일만 바꾸면 설정 화면이 바뀐다)"""
from PySide6.QtCore import QPoint, QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QFrame, QGroupBox, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QTabBar, QVBoxLayout, QWidget,
)

from planner import (FOLDER_ITEMS, FOLDER_ORDERS, NAME_ITEMS, NAME_ORDER, SPECIAL_TYPES,
                     folder_keys)

BASIC_TYPES = ["민사", "형사", "가사", "행정"]
EXTRA_TYPES = ["특허", "헌법재판", "감치"]      # 기본 모드에서는 항상 포함된다

SECTION_STYLE = """
QGroupBox { border: 1px solid #c9ced6; border-radius: 8px; margin-top: 4px; padding: 6px 8px 8px 8px; }
"""
HEADING_STYLE = "color: #1f3a5f; font-size: 15px; font-weight: bold; padding: 2px 0 4px 0;"
EXAMPLE_STYLE = ("background-color: #eef6ee; border: 1px solid #cfe3cf; border-radius: 4px;"
                 " padding: 3px 8px; color: #1d4d2b;")


class NoWheelComboBox(QComboBox):
    """마우스 휠로 값이 바뀌지 않는 콤보박스(휠은 바깥 스크롤로 넘어간다)."""

    def wheelEvent(self, event):
        event.ignore()


class NoWheelTabBar(QTabBar):
    """마우스 휠로 탭이 바뀌지 않는 탭 막대."""

    def wheelEvent(self, event):
        event.ignore()


class TabArea(QWidget):
    """기본/고급 탭. 보이는 쪽 내용의 크기만큼만 자리를 차지한다."""
    changed = Signal()

    def __init__(self, basic, adv):
        super().__init__()
        self.basic, self.adv = basic, adv
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.bar = NoWheelTabBar()
        self.bar.addTab("기본 (간단)")
        self.bar.addTab("고급 (직접 구성)")
        self.bar.setTabTextColor(1, QColor("#b05a00"))        # 고급 탭 글자는 주황색
        self.bar.setExpanding(False)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.bar)
        row.addStretch()
        v.addLayout(row)
        frame = QFrame()
        frame.setFrameShape(QFrame.StyledPanel)
        fv = QVBoxLayout(frame)
        fv.addWidget(basic)
        fv.addWidget(adv)
        v.addWidget(frame)
        self.bar.currentChanged.connect(self._sync)
        self._sync()

    def _sync(self, *_):
        index = self.bar.currentIndex()
        self.basic.setVisible(index == 0)
        self.adv.setVisible(index == 1)
        self.changed.emit()

    def currentIndex(self):
        return self.bar.currentIndex()

    def setCurrentIndex(self, index):
        self.bar.setCurrentIndex(index)


class SettingsTab(QWidget):
    """정리 규칙 설정 화면. 바뀔 때마다 changed 신호를 보내 표의 예정 열을 갱신한다."""

    changed = Signal()
    FOLDER_OPTIONS = ["사건 유형 → 연도", "연도 → 사건 유형", "사건 유형 → 법원 → 연도"]
    SEPARATORS = {"밑줄 ( _ )": "_", "하이픈 ( - )": "-", "공백": " ", "붙여 쓰기": ""}

    def __init__(self):
        super().__init__()
        self._filling = False
        self._folder_ready = False
        self._name_ready = False
        layout = QVBoxLayout(self)
        self.setStyleSheet(SECTION_STYLE)

        note = QLabel("※ 이 설정은 '정리' 탭의 예정 폴더·예정 파일명에 바로 반영되고, "
                      "[정리 실행]을 누를 때 적용됩니다.\n※ 폴더·파일명 모두 '선택된 탭'의 설정이 적용됩니다.")
        note.setStyleSheet("color: #a05a00;")
        layout.addWidget(note)

        # ===== 폴더 정리 기준 =====
        box, v = self.section("폴더 정리 기준")

        row = QHBoxLayout()
        row.addWidget(QLabel("정리할 사건 유형:"))
        self.type_checks = {}
        for name in BASIC_TYPES:
            cb = QCheckBox(name)
            cb.setChecked(True)
            self.type_checks[name] = cb
            row.addWidget(cb)
        row.addStretch()
        v.addLayout(row)

        # 기본 탭
        self.folder_basic_panel = QWidget()
        form = QFormLayout(self.folder_basic_panel)
        self.folder_combo = NoWheelComboBox()
        self.folder_combo.addItems(self.FOLDER_OPTIONS)
        form.addRow("폴더 구조", self.folder_combo)
        # 고급 탭
        self.folder_adv_panel = QWidget()
        av = QVBoxLayout(self.folder_adv_panel)
        row = QHBoxLayout()
        row.addWidget(QLabel("그 밖의 유형:"))
        for name in EXTRA_TYPES:
            cb = QCheckBox(name)
            cb.setChecked(True)
            self.type_checks[name] = cb
            row.addWidget(cb)
        row.addStretch()
        av.addLayout(row)
        row = QHBoxLayout()
        self.split_check = QCheckBox("집행·경매, 회생·파산을 민사에서 따로 분리")
        row.addWidget(self.split_check)
        for name in SPECIAL_TYPES:
            cb = QCheckBox(name)
            cb.setChecked(True)
            self.type_checks[name] = cb
            row.addWidget(cb)
        row.addStretch()
        av.addLayout(row)
        av.addWidget(QLabel("폴더 단계  (끌어서 순서 변경, 체크한 것만 사용 / 위 = 바깥 폴더, 아래 = 안쪽 폴더)"))
        self.folder_list = self.make_list()
        av.addWidget(self.folder_list)
        self.style_adv(self.folder_adv_panel, av)
        self.folder_tabs = TabArea(self.folder_basic_panel, self.folder_adv_panel)
        self.folder_tabs.changed.connect(self.on_mode_changed)
        v.addWidget(self.folder_tabs)

        form = QFormLayout()
        self.year_combo = NoWheelComboBox()
        self.year_combo.addItems(["선고일 기준 (권장)", "사건번호의 연도 기준"])
        form.addRow("연도 기준", self.year_combo)
        self.folder_example = QLabel()
        self.folder_example.setStyleSheet(EXAMPLE_STYLE)
        form.addRow("예시", self.folder_example)
        v.addLayout(form)
        layout.addWidget(box)

        # ===== 파일명 규칙 =====
        box, v = self.section("파일 정리 기준")
        self.keep_name_check = QCheckBox("원래 파일명 그대로 사용 (폴더만 정리)")
        v.addWidget(self.keep_name_check)

        self.name_basic_panel = QWidget()
        form = QFormLayout(self.name_basic_panel)
        row = QHBoxLayout()
        self.name_checks = {}
        for nm in ["연도", "법원", "사건번호", "사건명"]:
            cb = QCheckBox(nm)
            cb.setChecked(nm != "법원")
            self.name_checks[nm] = cb
            row.addWidget(cb)
        row.addStretch()
        form.addRow("포함할 항목", row)

        self.name_adv_panel = QWidget()
        av = QVBoxLayout(self.name_adv_panel)
        av.addWidget(QLabel("파일명 항목  (끌어서 순서 변경, 체크한 것만 사용 / 위 = 앞, 아래 = 뒤)"))
        self.name_list = self.make_list()
        av.addWidget(self.name_list)
        self.style_adv(self.name_adv_panel, av)
        self.name_tabs = TabArea(self.name_basic_panel, self.name_adv_panel)
        self.name_tabs.changed.connect(self.on_mode_changed)
        v.addWidget(self.name_tabs)

        form = QFormLayout()
        self.sep_combo = NoWheelComboBox()
        self.sep_combo.addItems(list(self.SEPARATORS.keys()))
        form.addRow("항목 구분", self.sep_combo)
        self.name_example = QLabel()
        self.name_example.setStyleSheet(EXAMPLE_STYLE)
        form.addRow("예시", self.name_example)
        v.addLayout(form)
        layout.addWidget(box)

        # ===== 예외 처리 =====
        box, v = self.section("예외 처리")
        form = QFormLayout()
        self.fail_combo = NoWheelComboBox()
        self.fail_combo.addItems(["'검토 필요' 폴더로 보냄 (권장)", "옮기지 않고 목록에만 표시"])
        form.addRow("분류 실패 시", self.fail_combo)
        self.copy_combo = NoWheelComboBox()
        self.copy_combo.addItems(["복사 (원본 유지, 권장)", "이동 (원본이 정리된 위치로 옮겨짐)"])
        form.addRow("파일 처리", self.copy_combo)
        self.move_note = QLabel("※ 이동하면 원래 자리에서 파일이 사라집니다. 정리 후 기록 파일이 만들어지며, "
                                "정리 탭의 [이동 되돌리기]로 원래 자리로 돌려놓을 수 있습니다.")
        self.move_note.setStyleSheet("color: #b05a00;")
        form.addRow("", self.move_note)
        v.addLayout(form)
        layout.addWidget(box)

        layout.addStretch()

        bottom = QHBoxLayout()
        bottom.addStretch()
        exit_button = QPushButton("종료")
        exit_button.clicked.connect(lambda: self.window().close())
        bottom.addWidget(exit_button)
        layout.addLayout(bottom)

        checks = list(self.type_checks.values()) + list(self.name_checks.values())
        for cb in checks + [self.split_check, self.keep_name_check]:
            cb.stateChanged.connect(self.refresh)
        for combo in (self.folder_combo, self.year_combo, self.sep_combo, self.fail_combo, self.copy_combo):
            combo.currentIndexChanged.connect(self.refresh)
        for lw in (self.folder_list, self.name_list):
            lw.itemChanged.connect(self.refresh)
            model = lw.model()
            for signal in (model.rowsMoved, model.rowsInserted, model.rowsRemoved):
                signal.connect(lambda *_: QTimer.singleShot(0, self.refresh))
        self.refresh()

    # ----- 부품 -----
    def section(self, title):
        """굵은 소제목이 달린 구역 상자를 만든다. (상자, 안쪽 세로 배치)를 돌려준다."""
        box = QGroupBox()
        v = QVBoxLayout(box)
        heading = QLabel(title)
        heading.setStyleSheet(HEADING_STYLE)
        v.addWidget(heading)
        return box, v

    def style_adv(self, panel, layout):
        """고급 패널은 주황색 배경·테두리로 기본과 구분해 보여 준다."""
        panel.setObjectName("advPanel")
        panel.setAttribute(Qt.WA_StyledBackground, True)
        panel.setStyleSheet(
            "#advPanel { background-color: #fff1d6; border: 2px solid #e0902a; border-radius: 6px; }"
            "#advPanel QLabel { color: #5a3500; }")
        layout.setContentsMargins(10, 8, 10, 8)

    def folder_is_adv(self):
        return self.folder_tabs.currentIndex() == 1

    def name_is_adv(self):
        return self.name_tabs.currentIndex() == 1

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
        return [lw.item(i).text() for i in range(lw.count())
                if lw.item(i).checkState() == Qt.Checked]

    def on_mode_changed(self, *_):
        # 고급을 처음 켤 때는 지금의 기본 설정을 목록에 옮겨 담는다
        if self.folder_is_adv() and not self._folder_ready:
            keys = folder_keys(FOLDER_ORDERS[self.folder_combo.currentIndex()])
            self.fill_list(self.folder_list,
                           keys + [k for k in FOLDER_ITEMS if k not in keys], set(keys))
            self._folder_ready = True
        if self.name_is_adv() and not self._name_ready:
            names = [k for k in NAME_ORDER if self.name_checks[k].isChecked()]
            self.fill_list(self.name_list,
                           names + [k for k in NAME_ITEMS if k not in names], set(names))
            self._name_ready = True
        self.refresh()

    # ----- 설정 값 -----
    def get_settings(self):
        adv_f = self.folder_is_adv()
        adv_n = self.name_is_adv()
        types = {n for n, cb in self.type_checks.items() if cb.isChecked()}
        if not adv_f:
            types |= set(EXTRA_TYPES)     # 기본 모드에서는 그 밖의 유형도 모두 정리한다
        return {
            "types": types,
            "folder_mode": self.folder_combo.currentIndex(),
            "year_mode": self.year_combo.currentIndex(),
            "name_parts": [n for n, cb in self.name_checks.items() if cb.isChecked()],
            "sep": self.SEPARATORS[self.sep_combo.currentText()],
            "fail_mode": self.fail_combo.currentIndex(),
            "keep_name": self.keep_name_check.isChecked(),
            "file_mode": self.copy_combo.currentIndex(),      # 0 복사, 1 이동
            "split_special": adv_f and self.split_check.isChecked(),
            "use_sub": False,
            "use_level": False,
            "use_title": False,
            "custom_folder": self.checked_keys(self.folder_list) if adv_f else None,
            "custom_name": self.checked_keys(self.name_list) if adv_n else None,
        }

    def refresh(self, *_):
        if self._filling:
            return
        adv_f = self.folder_is_adv()
        adv_n = self.name_is_adv()
        keep = self.keep_name_check.isChecked()

        for name in SPECIAL_TYPES:
            self.type_checks[name].setEnabled(self.split_check.isChecked())
        for cb in self.name_checks.values():
            cb.setEnabled(not keep)
        self.name_list.setEnabled(not keep)
        self.sep_combo.setEnabled(not keep)

        t, y, c = "가사", "2024", "서울가정법원"
        fsample = {"유형": t, "세분류": "소송", "심급": "1심", "연도": y, "법원": c, "사건명": "이혼"}
        if adv_f:
            keys = self.checked_keys(self.folder_list)
        else:
            keys = folder_keys(FOLDER_ORDERS[self.folder_combo.currentIndex()])
        path = "/".join(fsample[k] for k in keys) + "/" if keys else "(폴더 없이 바로 저장)"
        self.folder_example.setText("판결문 정리/" + path + "  (가상 예시)")

        if keep:
            self.name_example.setText("(원래 파일명 그대로)")
        else:
            sample = {"연도": y, "법원": c, "사건번호": "2024드단12345", "사건명": "이혼",
                      "선고일": "2024-05-03", "유형": t, "세분류": "소송", "심급": "1심",
                      "원고측": "홍길동", "피고측": "김철수 외 1명"}
            sep = self.SEPARATORS[self.sep_combo.currentText()]
            if adv_n:
                names = self.checked_keys(self.name_list)
            else:
                names = [k for k in NAME_ORDER if self.name_checks[k].isChecked()]
            parts = [sample[k] for k in names]
            if parts:
                self.name_example.setText(sep.join(parts) + ".pdf")
            else:
                self.name_example.setText("(항목을 하나 이상 선택하세요 - 선택이 없으면 원래 파일명 유지)")
        self.changed.emit()
