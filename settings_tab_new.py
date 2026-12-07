class SettingsTab(QWidget):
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


