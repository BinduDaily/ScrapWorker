#!/usr/bin/env python3
"""Native desktop interface for selecting, fetching, and uploading products."""

import argparse
import sys
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from PySide6.QtCore import (
    QObject,
    Qt,
    QThread,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import QCloseEvent, QIcon, QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QTableWidgetItem,
)

import sku_matrix
import worker_ui


THUMBNAIL_SIZE = 52


class SearchTask(QObject):
    completed = Signal()
    failed = Signal(str)

    def __init__(self, controller: worker_ui.WorkerController, base_url: str, keyword: str):
        super().__init__()
        self.controller = controller
        self.base_url = base_url
        self.keyword = keyword

    def run(self) -> None:
        try:
            self.controller.search(self.base_url, self.keyword)
        except ValueError as error:
            self.failed.emit(str(error))
        finally:
            self.completed.emit()


class WorkerDesktopWindow(QMainWindow):
    def __init__(self, controller: worker_ui.WorkerController | None = None):
        super().__init__()
        self.controller = controller or worker_ui.WorkerController()
        self._search_thread: QThread | None = None
        self._search_task: SearchTask | None = None
        self._log_cursor = 0
        self._results_signature: tuple[str, ...] = ()
        self._fetched_signature: tuple[str, ...] = ()
        self._queue_signature: tuple[str, ...] = ()
        self._last_cleared_upload: float | None = None
        self._upload_queue: dict[str, dict[str, object]] = {}
        self._table_views: dict[str, dict[str, object]] = {}
        self._log_lines: list[str] = []
        self._current_progress: dict[str, object] = {
            "phase": "idle",
            "current": 0,
            "total": 0,
            "message": "Ready",
        }
        self._image_replies: dict[object, tuple[str, str]] = {}
        self._image_cache: dict[str, QIcon] = {}
        self._network = QNetworkAccessManager(self)
        try:
            self._sku_settings = sku_matrix.load_settings()
            self._sku_settings_error = ""
        except ValueError as error:
            self._sku_settings = sku_matrix.default_settings()
            self._sku_settings_error = str(error)

        self.setWindowTitle("CN2BD Worker Manager")
        self.resize(1360, 900)
        self.setMinimumSize(980, 680)
        self._build_ui()
        self._display_sku_settings()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(350)
        self._refresh()

    def _build_ui(self) -> None:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(7)
        header = QHBoxLayout()
        title_block = QVBoxLayout()
        title = QLabel("CN2BD Worker Manager  ·  v1.0")
        title.setObjectName("appTitle")
        subtitle = QLabel(
            "Search → select → fetch → queue → upload. "
            "Credentials are used only for this run."
        )
        subtitle.setObjectName("subtitle")
        title_block.addWidget(title)
        title_block.addWidget(subtitle)
        header.addLayout(title_block, 1)
        self.header_state_label = QLabel("Idle")
        self.header_state_label.setObjectName("stateBadge")
        header.addWidget(self.header_state_label)
        layout.addLayout(header)

        connection_box = QGroupBox("Connection parameters")
        connection_form = QGridLayout(connection_box)
        connection_form.setHorizontalSpacing(10)
        connection_form.setVerticalSpacing(4)
        self.base_url = QLineEdit("https://skybuybd.com")
        self.keyword = QLineEdit("sneakers")
        self.upload_url = QLineEdit("https://cn2bd.com/owner")
        self.username = QLineEdit()
        self.username.setPlaceholderText("Email or phone (optional)")
        self.password = QLineEdit()
        self.password.setPlaceholderText("Leave blank for manual sign-in")
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.fetch_number = QSpinBox()
        self.fetch_number.setRange(1, worker_ui.SEARCH_RESULTS_LIMIT)
        self.fetch_number.setValue(3)
        self.create_number = QSpinBox()
        self.create_number.setRange(1, 3)
        self.create_number.setValue(3)
        connections = (
            ("SkyBuy base URL", self.base_url),
            ("CN2BD upload URL", self.upload_url),
            ("Search keyword", self.keyword),
            ("CN2BD username (optional)", self.username),
            ("CN2BD password", self.password),
        )
        for column, (label, field) in enumerate(connections):
            connection_form.addWidget(QLabel(label), 0, column)
            connection_form.addWidget(field, 1, column)
        layout.addWidget(connection_box)

        settings_box = QGroupBox("Settings & limits")
        settings_layout = QVBoxLayout(settings_box)
        settings_form = QGridLayout()
        settings_form.setHorizontalSpacing(12)
        settings_form.addWidget(QLabel("Fetch number"), 0, 0)
        settings_form.addWidget(self.fetch_number, 1, 0)
        settings_form.addWidget(QLabel("Create number"), 0, 1)
        settings_form.addWidget(self.create_number, 1, 1)
        settings_layout.addLayout(settings_form)
        settings_layout.addWidget(
            QLabel(
                "Failed products stay queued for retry. Cancellation finishes "
                "the current product before stopping."
            )
        )
        sku_group = QGroupBox("Automatic SKU generation")
        sku_layout = QVBoxLayout(sku_group)
        sku_form = QGridLayout()
        self.sku_shop_code = QLineEdit()
        self.sku_shop_code.setMaxLength(3)
        self.sku_start_values: dict[str, QSpinBox] = {}
        for column, (key, label) in enumerate(
            (
                ("category", "Category start"),
                ("brand", "Brand start"),
                ("product", "Product start"),
                ("variation", "Variation start"),
            )
        ):
            field = QSpinBox()
            field.setRange(1, 999)
            self.sku_start_values[key] = field
            sku_form.addWidget(QLabel(label), 0, column)
            sku_form.addWidget(field, 1, column)
        sku_form.addWidget(QLabel("3-letter shop code"), 2, 0)
        sku_form.addWidget(self.sku_shop_code, 3, 0)
        sku_layout.addLayout(sku_form)

        matrix_tables = QHBoxLayout()
        self.sku_category_table = QTableWidget(0, 2)
        self.sku_category_table.setHorizontalHeaderLabels(["Category", "ID"])
        self.sku_brand_table = QTableWidget(0, 2)
        self.sku_brand_table.setHorizontalHeaderLabels(["Brand", "ID"])
        for table in (self.sku_category_table, self.sku_brand_table):
            table.setMaximumHeight(150)
            table.setSelectionBehavior(
                QAbstractItemView.SelectionBehavior.SelectRows
            )
            table.horizontalHeader().setSectionResizeMode(
                0, QHeaderView.ResizeMode.Stretch
            )
            table.setColumnWidth(1, 65)
        category_panel = QVBoxLayout()
        category_panel.addWidget(QLabel("Category ID matrix"))
        category_panel.addWidget(self.sku_category_table)
        category_actions = QHBoxLayout()
        self.add_sku_category_button = QPushButton("Add category")
        self.remove_sku_category_button = QPushButton("Remove selected")
        category_actions.addWidget(self.add_sku_category_button)
        category_actions.addWidget(self.remove_sku_category_button)
        category_panel.addLayout(category_actions)
        brand_panel = QVBoxLayout()
        brand_panel.addWidget(QLabel("Brand ID matrix"))
        brand_panel.addWidget(self.sku_brand_table)
        brand_actions = QHBoxLayout()
        self.add_sku_brand_button = QPushButton("Add brand")
        self.remove_sku_brand_button = QPushButton("Remove selected")
        brand_actions.addWidget(self.add_sku_brand_button)
        brand_actions.addWidget(self.remove_sku_brand_button)
        brand_panel.addLayout(brand_actions)
        matrix_tables.addLayout(category_panel)
        matrix_tables.addLayout(brand_panel)
        sku_layout.addLayout(matrix_tables)
        self.sku_matrix_status = QLabel()
        sku_layout.addWidget(self.sku_matrix_status)
        self.save_sku_settings_button = QPushButton("Save SKU settings")
        sku_layout.addWidget(self.save_sku_settings_button)
        settings_layout.addWidget(sku_group)

        self.search_button = QPushButton("Search Products")
        self.select_results_button = QPushButton("Select up to fetch number")
        self.clear_results_button = QPushButton("Clear selection")
        self.fetch_button = QPushButton("Fetch Selected Details")
        self.add_to_queue_button = QPushButton("Add Selected to Queue")
        self.remove_from_queue_button = QPushButton("Remove selected")
        self.select_fetched_button = QPushButton("Select up to create number")
        self.clear_fetched_selection_button = QPushButton("Clear selection")
        self.select_queue_button = QPushButton("Select up to create number")
        self.clear_queue_selection_button = QPushButton("Clear selection")
        self.clear_queue_button = QPushButton("Clear queue")
        self.upload_button = QPushButton("Upload Queue")
        self.retry_button = QPushButton("Retry Remaining")
        self.stop_button = QPushButton("Cancel after current")
        self.reset_tables_button = QPushButton("Reset Tables")
        self.search_button.setObjectName("primary")
        self.fetch_button.setObjectName("primary")
        self.add_to_queue_button.setObjectName("accent")
        self.upload_button.setObjectName("success")
        self.stop_button.setObjectName("danger")

        action_row = QHBoxLayout()
        action_row.setSpacing(7)
        action_row.addWidget(
            self._button_group("SkyBuy · Search & Fetch", (
                self.search_button, self.fetch_button
            )),
            2,
        )
        action_row.addWidget(
            self._button_group("Quick Actions", (self.add_to_queue_button,)),
            1,
        )
        action_row.addWidget(
            self._button_group("CN2BD · Upload", (
                self.upload_button, self.retry_button, self.stop_button
            )),
            2,
        )
        action_row.addWidget(
            self._button_group("General", (self.reset_tables_button,)),
            1,
        )
        layout.addLayout(action_row)

        status_box = QGroupBox("Worker Status")
        status_layout = QGridLayout(status_box)
        status_layout.setContentsMargins(9, 5, 9, 7)
        self.state_label = QLabel("idle")
        self.state_label.setObjectName("stateBadge")
        self.message_label = QLabel()
        self.message_label.setWordWrap(True)
        self.current_product_label = QLabel("Ready")
        self.current_product_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.current_product_label.setToolTip("Current product or operation")
        self.progress_label = QLabel("Ready")
        self.progress_label.setWordWrap(True)
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        status_layout.addWidget(QLabel("State"), 0, 0)
        status_layout.addWidget(self.state_label, 0, 1)
        status_layout.addWidget(QLabel("Current product / operation"), 0, 2)
        status_layout.addWidget(self.current_product_label, 0, 3)
        status_layout.addWidget(QLabel("Progress"), 1, 0)
        status_layout.addWidget(self.progress_label, 1, 1, 1, 2)
        status_layout.addWidget(self.progress_bar, 1, 3)
        status_layout.addWidget(self.message_label, 2, 0, 1, 4)
        layout.addWidget(status_box)

        self.results_table = self._make_table(
            ["Select", "Image", "Search results", "Price", "MOQ"],
            [52, 70, 0, 92, 60],
        )
        self.fetched_table = self._make_table(
            ["Select", "Image", "Fetched details", "Price", "MOQ", "Img / Spec / Var"],
            [52, 70, 0, 92, 60, 110],
        )
        self.upload_queue_table = self._make_table(
            ["Select", "Image", "Upload queue", "Price", "MOQ", "Status / I-S-V"],
            [52, 70, 0, 92, 60, 110],
        )
        self.workspace_tabs = QTabWidget()
        self.workspace_tabs.addTab(
            self._table_panel(
                "results",
                "SkyBuy Results",
                self.results_table,
                (self.select_results_button, self.clear_results_button),
            ),
            "① SkyBuy Results",
        )
        self.workspace_tabs.addTab(
            self._table_panel(
                "fetched",
                "Fetched Products",
                self.fetched_table,
                (self.select_fetched_button, self.clear_fetched_selection_button),
            ),
            "② Fetched Products",
        )
        self.workspace_tabs.addTab(
            self._table_panel(
                "queue",
                "Ready to Upload",
                self.upload_queue_table,
                (
                    self.select_queue_button,
                    self.clear_queue_selection_button,
                    self.remove_from_queue_button,
                    self.clear_queue_button,
                ),
            ),
            "③ Ready to Upload",
        )
        summary_box = QGroupBox("Processing Summary")
        summary_layout = QHBoxLayout(summary_box)
        summary_layout.setContentsMargins(8, 6, 8, 7)
        self.summary_labels: dict[str, QLabel] = {}
        for key, title_text in (
            ("processed", "Processed"),
            ("uploaded", "Uploaded"),
            ("failed", "Failed"),
            ("queue", "In Queue"),
        ):
            card = QGroupBox(title_text)
            card_layout = QVBoxLayout(card)
            value = QLabel("0")
            value.setObjectName("summaryValue")
            card_layout.addWidget(value)
            summary_layout.addWidget(card)
            self.summary_labels[key] = value
        logs_box = QGroupBox()
        logs_layout = QVBoxLayout(logs_box)
        logs_layout.setContentsMargins(8, 5, 8, 7)
        logs_header = QHBoxLayout()
        logs_header.addWidget(QLabel("Live Output / Logs"), 1)
        self.clear_logs_button = QPushButton("Clear visible log")
        logs_header.addWidget(self.clear_logs_button)
        logs_layout.addLayout(logs_header)
        self.logs = QPlainTextEdit()
        self.logs.setReadOnly(True)
        self.logs.setMaximumBlockCount(worker_ui.LOG_LIMIT)
        self.logs.setPlaceholderText("Worker progress appears here.")
        self.logs.setMaximumHeight(150)
        self.logs.setVisible(False)
        logs_layout.addWidget(self.logs)
        self.clear_logs_button.clicked.connect(self._clear_visible_logs)

        self.sidebar = QListWidget()
        self.sidebar.addItems(["Workflow", "Settings", "Activity & errors"])
        self.sidebar.setFixedWidth(170)
        self.sidebar.setCurrentRow(0)
        self.main_pages = QStackedWidget()
        self.main_pages.addWidget(self.workspace_tabs)
        self.main_pages.addWidget(settings_box)
        self.main_pages.addWidget(logs_box)
        navigation = QHBoxLayout()
        navigation.setSpacing(8)
        navigation.addWidget(self.sidebar)
        navigation.addWidget(self.main_pages, 1)
        layout.addLayout(navigation, 1)
        layout.addWidget(summary_box)
        self.sidebar.currentRowChanged.connect(self._show_main_page)

        self.setCentralWidget(root)
        self.fetch_number.valueChanged.connect(self._fetch_limit_changed)
        self.create_number.valueChanged.connect(self._create_limit_changed)
        for table in (
            self.results_table,
            self.fetched_table,
            self.upload_queue_table,
        ):
            table.itemChanged.connect(self._update_buttons)
        self.search_button.clicked.connect(self._search)
        self.select_results_button.clicked.connect(self._select_search_results)
        self.clear_results_button.clicked.connect(
            lambda: self._clear_table_selection(self.results_table)
        )
        self.select_fetched_button.clicked.connect(self._select_fetched_products)
        self.clear_fetched_selection_button.clicked.connect(
            lambda: self._clear_table_selection(self.fetched_table)
        )
        self.fetch_button.clicked.connect(self._fetch_selected)
        self.add_to_queue_button.clicked.connect(self._add_selected_to_queue)
        self.remove_from_queue_button.clicked.connect(self._remove_selected_from_queue)
        self.select_queue_button.clicked.connect(self._select_upload_queue)
        self.clear_queue_selection_button.clicked.connect(
            lambda: self._clear_table_selection(self.upload_queue_table)
        )
        self.clear_queue_button.clicked.connect(self._clear_upload_queue)
        self.upload_button.clicked.connect(self._upload_selected)
        self.retry_button.clicked.connect(self._retry_failed)
        self.stop_button.clicked.connect(self._stop_upload)
        self.reset_tables_button.clicked.connect(self._reset_tables)
        self.add_sku_category_button.clicked.connect(
            lambda: self._add_sku_matrix_row(self.sku_category_table, "category")
        )
        self.remove_sku_category_button.clicked.connect(
            lambda: self._remove_sku_matrix_rows(self.sku_category_table)
        )
        self.add_sku_brand_button.clicked.connect(
            lambda: self._add_sku_matrix_row(self.sku_brand_table, "brand")
        )
        self.remove_sku_brand_button.clicked.connect(
            lambda: self._remove_sku_matrix_rows(self.sku_brand_table)
        )
        self.save_sku_settings_button.clicked.connect(self._save_sku_settings)
        self.setStyleSheet(
            """
            QMainWindow { background: #f3f6fb; }
            QGroupBox {
                background: #ffffff; border: 1px solid #dfe6f0;
                border-radius: 7px; margin-top: 6px; padding: 5px;
                font-weight: 650; color: #172b4d;
            }
            QGroupBox::title { subcontrol-origin: margin; left: 9px; padding: 0 4px; }
            QLineEdit, QSpinBox, QComboBox, QTableWidget, QPlainTextEdit, QProgressBar {
                background: #ffffff; border: 1px solid #cbd5e1;
                border-radius: 4px; padding: 4px; color: #182b3a;
            }
            QHeaderView::section {
                background: #f2f5fa; color: #5b6b82; padding: 5px;
                border: 0; border-bottom: 1px solid #dfe6f0; font-weight: 700;
            }
            QListWidget {
                background: #ffffff; border: 1px solid #dfe6f0;
                border-radius: 6px; padding: 5px;
            }
            QListWidget::item {
                min-height: 34px; padding: 5px 8px; color: #40526b;
                border-radius: 4px;
            }
            QListWidget::item:selected {
                background: #eaf0ff; color: #2456ce; font-weight: 700;
            }
            QTableWidget { alternate-background-color: #fafbfd; gridline-color: #edf0f5; }
            QProgressBar { min-height: 14px; text-align: center; color: #172b4d; }
            QProgressBar::chunk { background: #2857d5; border-radius: 3px; }
            QPushButton {
                background: #64748b; color: white; border: 0;
                border-radius: 4px; padding: 6px 8px; font-weight: 650;
            }
            QPushButton:hover { background: #475569; }
            QPushButton:disabled { background: #cbd5e1; color: #f8fafc; }
            QPushButton#primary { background: #2857d5; }
            QPushButton#accent { background: #6841c6; }
            QPushButton#success { background: #169b69; }
            QPushButton#danger { background: #dc3545; }
            QTabWidget::pane { border: 1px solid #dfe6f0; background: white; }
            QTabBar::tab { background: #e9eef6; padding: 8px 14px; color: #53627a; }
            QTabBar::tab:selected { background: white; color: #2857d5; font-weight: 700; }
            QLabel { color: #263b50; }
            QLabel#appTitle { color: #172b4d; font-size: 15px; font-weight: 750; }
            QLabel#subtitle { color: #64748b; font-size: 11px; }
            QLabel#stateBadge { background: #e8f7ef; color: #138251; padding: 3px 8px;
                border-radius: 9px; font-weight: 700; }
            QLabel#summaryValue { color: #172b4d; font-size: 18px; font-weight: 750; }
            """
        )
        self._update_buttons()

    @staticmethod
    def _button_group(title: str, buttons: tuple[QPushButton, ...]) -> QGroupBox:
        group = QGroupBox(title)
        row = QHBoxLayout(group)
        row.setContentsMargins(6, 5, 6, 5)
        for button in buttons:
            row.addWidget(button)
        return group

    def _table_panel(
        self,
        name: str,
        title: str,
        table: QTableWidget,
        controls: tuple[QPushButton, ...],
    ) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        header = QHBoxLayout()
        heading = QLabel(title)
        heading.setStyleSheet("font-weight: 700;")
        header.addWidget(heading)
        count_label = QLabel("0 items · 0 selected")
        count_label.setObjectName("tableCount")
        header.addWidget(count_label, 1)
        filter_input = QLineEdit()
        filter_input.setPlaceholderText("Filter by title or product code")
        filter_input.setClearButtonEnabled(True)
        filter_input.setMaximumWidth(300)
        header.addWidget(filter_input)
        for button in controls:
            header.addWidget(button)
        layout.addLayout(header)
        layout.addWidget(table, 1)
        footer = QHBoxLayout()
        footer.addWidget(QLabel("Rows per page"))
        page_size = QComboBox()
        page_size.addItems(["10", "25", "50", "100"])
        page_size.setCurrentText("10")
        footer.addWidget(page_size)
        page_label = QLabel("0–0 of 0")
        footer.addStretch(1)
        previous = QPushButton("‹")
        previous.setToolTip("Previous page")
        next_page = QPushButton("›")
        next_page.setToolTip("Next page")
        footer.addWidget(page_label)
        footer.addWidget(previous)
        footer.addWidget(next_page)
        layout.addLayout(footer)
        self._table_views[name] = {
            "table": table,
            "count": count_label,
            "filter": filter_input,
            "page_size": page_size,
            "page_label": page_label,
            "previous": previous,
            "next": next_page,
            "page": 0,
        }
        filter_input.textChanged.connect(
            lambda _text, table_name=name: self._update_table_view(
                table_name, reset_page=True
            )
        )
        page_size.currentTextChanged.connect(
            lambda _text, table_name=name: self._update_table_view(
                table_name, reset_page=True
            )
        )
        previous.clicked.connect(
            lambda _checked=False, table_name=name: self._change_page(table_name, -1)
        )
        next_page.clicked.connect(
            lambda _checked=False, table_name=name: self._change_page(table_name, 1)
        )
        return panel

    def _update_table_view(self, name: str, reset_page: bool = False) -> None:
        view = self._table_views[name]
        table = view["table"]
        filter_input = view["filter"]
        page_size = view["page_size"]
        page_label = view["page_label"]
        page = 0 if reset_page else int(view["page"])
        query = filter_input.text().strip().casefold()
        matches = []
        for row in range(table.rowCount()):
            title = table.item(row, 2)
            code = str(title.data(Qt.ItemDataRole.UserRole) or "") if title else ""
            matches_text = " ".join(
                (title.text() if title else "", code)
            ).casefold()
            if not query or query in matches_text:
                matches.append(row)
        size = int(page_size.currentText())
        page_count = max(1, (len(matches) + size - 1) // size)
        page = min(page, page_count - 1)
        start = page * size
        end = min(start + size, len(matches))
        visible = set(matches[start:end])
        for row in range(table.rowCount()):
            table.setRowHidden(row, row not in visible)
        view["page"] = page
        page_label.setText(
            f"{start + 1}–{end} of {len(matches)}" if matches else "0–0 of 0"
        )
        view["previous"].setEnabled(page > 0)
        view["next"].setEnabled(page < page_count - 1)
        selected = len(self._selected_codes(table))
        view["count"].setText(
            f"{table.rowCount()} items · {selected} selected"
        )

    def _change_page(self, name: str, offset: int) -> None:
        view = self._table_views[name]
        view["page"] = max(0, int(view["page"]) + offset)
        self._update_table_view(name)

    def _show_main_page(self, index: int) -> None:
        self.main_pages.setCurrentIndex(index)
        if index == 2:
            self.logs.setVisible(True)

    def _clear_visible_logs(self) -> None:
        entries = self.controller.logs_after(self._log_cursor)
        if entries:
            self._log_cursor = entries[-1]["id"]
        self.logs.clear()

    @staticmethod
    def _make_table(headers: list[str], widths: list[int]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.setWordWrap(True)
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(THUMBNAIL_SIZE + 10)
        table.setIconSize(QPixmap(THUMBNAIL_SIZE, THUMBNAIL_SIZE).size())
        table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Stretch
        )
        for index, width in enumerate(widths):
            if index != 2:
                table.setColumnWidth(index, width)
        return table

    def _fetch_limit_changed(self, value: int) -> None:
        self.create_number.setMaximum(value)
        self._update_buttons()

    def _create_limit_changed(self, value: int) -> None:
        while len(self._upload_queue) > value:
            self._upload_queue.pop(next(reversed(self._upload_queue)))
        self._render_upload_queue()
        self._update_buttons()

    def _update_buttons(self) -> None:
        status = self.controller.status()
        state = status["state"]
        busy = state in {"searching", "fetching", "running", "stopping"}
        selected_results = len(self._selected_codes(self.results_table))
        selected_fetched = len(self._selected_codes(self.fetched_table))
        selected_queue = len(self._selected_codes(self.upload_queue_table))
        fetch_limit = self.fetch_number.value()
        create_limit = self.create_number.value()
        has_results = self.results_table.rowCount() > 0
        has_fetched = self.fetched_table.rowCount() > 0
        has_queue = self.upload_queue_table.rowCount() > 0
        has_tables = has_results or has_fetched or has_queue
        outcomes = status["upload_outcomes"]
        queued_outcomes = {
            code: outcomes.get(code, "pending") for code in self._upload_queue
        }
        selected_already_processed = any(
            queued_outcomes.get(code) in {"created", "skipped"}
            for code in self._selected_codes(self.upload_queue_table)
        )
        retryable = [
            code
            for code, result in queued_outcomes.items()
            if result not in {"created", "skipped"}
        ]
        self.header_state_label.setText(state.replace("_", " ").title())
        self.state_label.setText(state.replace("_", " ").title())

        self.search_button.setEnabled(not busy)
        self.select_results_button.setEnabled(not busy and has_results)
        self.clear_results_button.setEnabled(not busy and bool(selected_results))
        self.fetch_button.setEnabled(
            not busy
            and state == "results"
            and 0 < selected_results <= fetch_limit
        )
        self.select_fetched_button.setEnabled(
            not busy
            and has_fetched
            and len(self._upload_queue) < create_limit
        )
        self.clear_fetched_selection_button.setEnabled(
            not busy and bool(selected_fetched)
        )
        self.add_to_queue_button.setEnabled(
            not busy
            and state == "fetched"
            and bool(selected_fetched)
            and len(self._upload_queue) < create_limit
        )
        self.remove_from_queue_button.setEnabled(
            not busy and bool(selected_queue)
        )
        self.select_queue_button.setEnabled(not busy and has_queue)
        self.clear_queue_selection_button.setEnabled(
            not busy and bool(selected_queue)
        )
        self.clear_queue_button.setEnabled(not busy and has_queue)
        self.upload_button.setEnabled(
            not busy
            and state in {"fetched", "failed", "stopped"}
            and 0 < selected_queue <= create_limit
            and create_limit <= fetch_limit
            and not selected_already_processed
        )
        self.retry_button.setEnabled(
            not busy
            and state in {"failed", "stopped"}
            and bool(retryable)
            and len(retryable) <= create_limit
        )
        self.retry_button.setText(f"Retry Remaining ({len(retryable)})")
        self.stop_button.setEnabled(state == "running")
        self.reset_tables_button.setEnabled(not busy and has_tables)
        self.fetch_button.setText(
            f"Fetch Selected Details ({selected_results}/{fetch_limit})"
        )
        self.upload_button.setText(
            "Upload / Retry Selected"
            if state in {"failed", "stopped"}
            else f"Upload Queue ({selected_queue}/{create_limit})"
        )
        for name in self._table_views:
            self._update_table_view(name)
        self._refresh_summary()

    def _search(self) -> None:
        if self._search_thread is not None and self._search_thread.isRunning():
            return
        try:
            worker_ui.validate_base_url(self.base_url.text())
            if not self.keyword.text().strip():
                raise ValueError("Enter a search keyword.")
        except ValueError as error:
            self._show_message(str(error))
            return

        self.results_table.setRowCount(0)
        self.fetched_table.setRowCount(0)
        for view in self._table_views.values():
            view["filter"].clear()
            view["page"] = 0
        self._upload_queue.clear()
        self._results_signature = ()
        self._fetched_signature = ()
        self._queue_signature = ()
        self._render_upload_queue()
        self.sidebar.setCurrentRow(0)
        self.workspace_tabs.setCurrentIndex(0)
        self._set_logs_visible(True)
        thread = QThread(self)
        task = SearchTask(self.controller, self.base_url.text(), self.keyword.text())
        task.moveToThread(thread)
        thread.started.connect(task.run)
        task.failed.connect(self._show_message)
        task.completed.connect(thread.quit)
        task.completed.connect(task.deleteLater)
        thread.finished.connect(self._search_finished)
        thread.finished.connect(thread.deleteLater)
        self._search_thread = thread
        self._search_task = task
        self._show_message("Searching SkyBuy…")
        thread.start()
        self._update_buttons()

    def _search_finished(self) -> None:
        self._search_thread = None
        self._search_task = None
        state = self.controller.status()["state"]
        if state == "results":
            self._show_message(
                f"Found {len(self.controller.results())} products. "
                "Select products, then fetch details."
            )
        elif state == "failed":
            self._show_message("Search failed. See live output for details.")
        self._refresh()

    def _fetch_selected(self) -> None:
        codes = self._selected_codes(self.results_table)
        try:
            self.controller.fetch_selected(
                codes,
                self.fetch_number.value(),
                self.upload_url.text(),
            )
        except (ValueError, argparse.ArgumentTypeError) as error:
            self._show_message(str(error))
            return
        self.fetched_table.setRowCount(0)
        self._table_views["fetched"]["filter"].clear()
        self._table_views["fetched"]["page"] = 0
        self._upload_queue.clear()
        self._fetched_signature = ()
        self._queue_signature = ()
        self._render_upload_queue()
        self.sidebar.setCurrentRow(0)
        self.workspace_tabs.setCurrentIndex(1)
        self._set_logs_visible(True)
        self._show_message("Fetching selected product details…")
        self._update_buttons()

    def _upload_selected(self) -> None:
        self._start_upload(self._selected_codes(self.upload_queue_table))

    def _retry_failed(self) -> None:
        codes = [
            code
            for code, item in self._upload_queue.items()
            if item.get("upload_status") not in {"created", "skipped"}
        ][: self.create_number.value()]
        if not codes:
            self._show_message("There are no remaining products available to retry.")
            return
        self._start_upload(codes)

    def _display_sku_settings(self) -> None:
        self.sku_shop_code.setText(self._sku_settings["shop_code"])
        for key, field in self.sku_start_values.items():
            field.setValue(self._sku_settings["starts"][key])
        for table, group in (
            (self.sku_category_table, "categories"),
            (self.sku_brand_table, "brands"),
        ):
            entries = self._sku_settings[group]
            table.setRowCount(len(entries))
            for row, entry in enumerate(entries):
                table.setItem(row, 0, QTableWidgetItem(entry["name"]))
                table.setItem(row, 1, QTableWidgetItem(str(entry["id"])))
        self.sku_matrix_status.setText(
            self._sku_settings_error
            or "New category and brand IDs are assigned automatically and saved."
        )

    def _collect_sku_settings(self) -> dict[str, Any]:
        settings = dict(self._sku_settings)
        settings["shop_code"] = self.sku_shop_code.text()
        settings["starts"] = {
            key: field.value() for key, field in self.sku_start_values.items()
        }
        for table, group in (
            (self.sku_category_table, "categories"),
            (self.sku_brand_table, "brands"),
        ):
            entries = []
            for row in range(table.rowCount()):
                name_item = table.item(row, 0)
                id_item = table.item(row, 1)
                name = name_item.text().strip() if name_item else ""
                id_text = id_item.text().strip() if id_item else ""
                if not name and not id_text:
                    continue
                if not name or not id_text:
                    raise ValueError(
                        f"Complete both the name and ID for every {group[:-1]} mapping."
                    )
                try:
                    number = int(id_text)
                except ValueError as error:
                    raise ValueError(
                        f"{group.title()} IDs must be integers from 1 to 999."
                    ) from error
                entries.append({"name": name, "id": number})
            settings[group] = entries
        return sku_matrix.validate_settings(settings)

    def _add_sku_matrix_row(self, table: QTableWidget, group: str) -> None:
        used = set()
        for row in range(table.rowCount()):
            item = table.item(row, 1)
            if item:
                try:
                    used.add(int(item.text()))
                except ValueError:
                    continue
        start = self.sku_start_values[group].value()
        number = next((value for value in range(start, 1000) if value not in used), None)
        if number is None:
            self._show_message(f"No {group} IDs remain in the 3-digit range.")
            return
        row = table.rowCount()
        table.insertRow(row)
        table.setItem(row, 0, QTableWidgetItem(""))
        table.setItem(row, 1, QTableWidgetItem(str(number)))
        table.setCurrentCell(row, 0)

    def _remove_sku_matrix_rows(self, table: QTableWidget) -> None:
        rows = sorted(
            {index.row() for index in table.selectionModel().selectedRows()},
            reverse=True,
        )
        for row in rows:
            table.removeRow(row)
        if not rows:
            self._show_message("Select one or more matrix rows to remove.")

    def _save_sku_settings(self) -> None:
        try:
            self._sku_settings = sku_matrix.save_settings(
                self._collect_sku_settings()
            )
        except (OSError, ValueError) as error:
            self.sku_matrix_status.setText(str(error))
            self._show_message(f"Could not save SKU settings: {error}")
            return
        self._sku_settings_error = ""
        self._display_sku_settings()
        self._show_message("SKU matrix settings saved.")

    def _start_upload(self, codes: list[str]) -> None:
        username = self.username.text().strip()
        password = self.password.text()
        if bool(username) != bool(password):
            self._show_message(
                "Enter both CN2BD username and password, or leave both blank."
            )
            return
        try:
            if self._sku_settings_error:
                raise ValueError(
                    "Review and save a valid SKU matrix before uploading: "
                    f"{self._sku_settings_error}"
                )
            self.controller.start_upload(
                codes,
                self.create_number.value(),
                username=username or None,
                password=password or None,
                sku_settings=self._collect_sku_settings(),
            )
        except (ValueError, OSError) as error:
            self._show_message(str(error))
            return
        self._sku_settings = sku_matrix.load_settings()
        self._display_sku_settings()
        self.username.clear()
        self.password.clear()
        self.sidebar.setCurrentRow(0)
        self.workspace_tabs.setCurrentIndex(2)
        self._set_logs_visible(True)
        self._show_message(
            "Upload started. Cancellation finishes the current product first."
        )
        self._update_buttons()

    def _stop_upload(self) -> None:
        self._set_logs_visible(True)
        self._show_message(self.controller.stop())

    def _select_search_results(self) -> None:
        self._select_first(self.results_table, self.fetch_number.value())

    def _select_fetched_products(self) -> None:
        available = max(0, self.create_number.value() - len(self._upload_queue))
        self._select_first(self.fetched_table, available)

    def _add_selected_to_queue(self) -> None:
        preview_by_code = {
            str(item["code"]): item for item in self.controller.fetched_previews()
        }
        selected_codes = self._selected_codes(self.fetched_table)
        slots = self.create_number.value() - len(self._upload_queue)
        added: list[str] = []
        for code in selected_codes:
            if code in self._upload_queue:
                continue
            if slots <= 0:
                break
            preview = preview_by_code.get(code)
            if preview is None:
                continue
            self._upload_queue[code] = preview
            added.append(code)
            slots -= 1
        self._render_upload_queue()
        self._select_codes(self.upload_queue_table, added)
        if not added:
            self._show_message(
                "The upload queue is full or no new fetched products were selected."
            )
        elif len(added) < len(selected_codes):
            self._show_message(
                f"Added {len(added)} product(s); the queue cannot exceed "
                f"the create number ({self.create_number.value()})."
            )
        else:
            self._show_message(f"Added {len(added)} product(s) to the upload queue.")
        if added:
            self.sidebar.setCurrentRow(0)
            self.workspace_tabs.setCurrentIndex(2)

    def _remove_selected_from_queue(self) -> None:
        codes = self._selected_codes(self.upload_queue_table)
        for code in codes:
            self._upload_queue.pop(code, None)
        self._render_upload_queue()
        self._show_message(f"Removed {len(codes)} product(s) from the upload queue.")

    def _select_upload_queue(self) -> None:
        self._select_first(self.upload_queue_table, self.create_number.value())

    def _clear_upload_queue(self) -> None:
        self._upload_queue.clear()
        self._render_upload_queue()
        self._show_message("Upload queue cleared.")

    def _reset_tables(self) -> None:
        answer = QMessageBox.question(
            self,
            "Reset tables",
            "Clear search results, fetched products, and the upload queue? "
            "Live output will be kept.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.controller.reset_tables()
        except ValueError as error:
            self._show_message(str(error))
            return
        self.results_table.setRowCount(0)
        self.fetched_table.setRowCount(0)
        self.upload_queue_table.setRowCount(0)
        for view in self._table_views.values():
            view["filter"].clear()
            view["page"] = 0
        self._upload_queue.clear()
        self._results_signature = ()
        self._fetched_signature = ()
        self._queue_signature = ()
        self.sidebar.setCurrentRow(0)
        self.workspace_tabs.setCurrentIndex(0)
        self._show_message("Tables cleared. Live output was kept.")
        self._refresh()

    def _render_upload_queue(self) -> None:
        queue_items = list(self._upload_queue.values())
        signature = tuple(
            f"{item.get('code', '')}:{item.get('upload_status', '')}"
            for item in queue_items
        )
        if signature != self._queue_signature:
            self._queue_signature = signature
            self._populate_table(self.upload_queue_table, queue_items, fetched=True)

    @staticmethod
    def _select_codes(table: QTableWidget, codes: list[str]) -> None:
        wanted = set(codes)
        for row in range(table.rowCount()):
            checkbox = table.item(row, 0)
            title = table.item(row, 2)
            if checkbox and title:
                code = str(title.data(Qt.ItemDataRole.UserRole))
                checkbox.setCheckState(
                    Qt.CheckState.Checked if code in wanted else Qt.CheckState.Unchecked
                )

    @staticmethod
    def _select_first(table: QTableWidget, maximum: int) -> None:
        for row in range(table.rowCount()):
            checkbox = table.item(row, 0)
            if checkbox:
                checkbox.setCheckState(
                    Qt.CheckState.Checked
                    if row < maximum
                    else Qt.CheckState.Unchecked
                )

    @staticmethod
    def _clear_table_selection(table: QTableWidget) -> None:
        WorkerDesktopWindow._select_codes(table, [])

    @staticmethod
    def _selected_codes(table: QTableWidget) -> list[str]:
        codes: list[str] = []
        for row in range(table.rowCount()):
            checkbox = table.item(row, 0)
            title = table.item(row, 2)
            if (
                checkbox
                and title
                and checkbox.checkState() == Qt.CheckState.Checked
            ):
                code = title.data(Qt.ItemDataRole.UserRole)
                if code is not None:
                    codes.append(str(code))
        return codes

    def _refresh(self) -> None:
        status = self.controller.status()
        progress = status["progress"]
        self._current_progress = progress
        message = str(progress["message"])
        self.progress_label.setText(message)
        self.current_product_label.setText(message)
        self.current_product_label.setToolTip(message)
        total = progress["total"]
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(progress["current"], total))
        elif status["state"] in {"searching", "fetching", "running", "stopping"}:
            self.progress_bar.setRange(0, 0)
        else:
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(0)
        self._append_new_logs()
        if status["state"] in {"searching", "fetching", "running", "stopping"}:
            self._set_logs_visible(True)

        terminal_upload = (
            progress["phase"] == "upload"
            and status["state"] in {"completed", "failed", "stopped"}
            and status["return_code"] is not None
            and status["started_at"] is not None
            and status["started_at"] != self._last_cleared_upload
        )
        if terminal_upload:
            self._last_cleared_upload = status["started_at"]
            outcomes = status["upload_outcomes"]
            for code, item in self._upload_queue.items():
                outcome = outcomes.get(code)
                if outcome:
                    item["upload_status"] = outcome
            self._queue_signature = ()
            self._render_upload_queue()
            self.sidebar.setCurrentRow(0)
            self.workspace_tabs.setCurrentIndex(2)
            failures = sum(
                item.get("upload_status") == "failed"
                for item in self._upload_queue.values()
            )
            self._show_message(
                f"{failures} product(s) failed and remain queued for retry."
                if failures
                else "Upload finished. Per-product outcomes are retained in the queue."
            )

        results = self.controller.results()
        result_signature = tuple(item["code"] for item in results)
        if result_signature != self._results_signature:
            self._results_signature = result_signature
            self._populate_table(self.results_table, results, fetched=False)

        fetched = self.controller.fetched_previews()
        fetched_signature = tuple(item["code"] for item in fetched)
        if fetched_signature != self._fetched_signature:
            self._fetched_signature = fetched_signature
            self._populate_table(self.fetched_table, fetched, fetched=True)

        self._render_upload_queue()
        if status["state"] == "fetch_failed":
            self._show_message("One or more detail fetches failed. See live output.")
        self._update_buttons()
        self._refresh_summary()

    def _populate_table(
        self,
        table: QTableWidget,
        products: list[dict[str, object]],
        *,
        fetched: bool,
    ) -> None:
        signals_were_blocked = table.blockSignals(True)
        try:
            table.setRowCount(0)
            table.setRowCount(len(products))
            for row, product in enumerate(products):
                selection_item = QTableWidgetItem()
                selection_item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable
                )
                selection_item.setCheckState(Qt.CheckState.Unchecked)
                selection_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                table.setItem(row, 0, selection_item)
                image_item = QTableWidgetItem()
                image_item.setData(
                    Qt.ItemDataRole.UserRole, str(product.get("image", ""))
                )
                table.setItem(row, 1, image_item)
                title_item = QTableWidgetItem(str(product.get("title", "")))
                title_item.setData(
                    Qt.ItemDataRole.UserRole, str(product.get("code", ""))
                )
                title_item.setToolTip(str(product.get("code", "")))
                table.setItem(row, 2, title_item)
                table.setItem(row, 3, QTableWidgetItem(str(product.get("price", ""))))
                table.setItem(row, 4, QTableWidgetItem(str(product.get("moq", ""))))
                table.setRowHeight(row, THUMBNAIL_SIZE + 10)
                if fetched:
                    summary = (
                        f"{product.get('image_count', 0)} / "
                        f"{product.get('specification_count', 0)} / "
                        f"{product.get('variant_count', 0)}"
                    )
                    if table is self.upload_queue_table and product.get("upload_status"):
                        summary = f"{product['upload_status']} · {summary}"
                    table.setItem(row, 5, QTableWidgetItem(summary))
                self._load_thumbnail(str(product.get("image", "")), title_item)
        finally:
            table.blockSignals(signals_were_blocked)
        name = next(
            (key for key, view in self._table_views.items() if view["table"] is table),
            None,
        )
        if name is not None:
            self._update_table_view(name, reset_page=True)
        self._update_buttons()

    def _load_thumbnail(self, image_url: str, title_item: QTableWidgetItem) -> None:
        if not self._is_allowed_image_url(image_url):
            return
        code = str(title_item.data(Qt.ItemDataRole.UserRole))
        if image_url in self._image_cache:
            for table in (
                self.results_table,
                self.fetched_table,
                self.upload_queue_table,
            ):
                for row in range(table.rowCount()):
                    title = table.item(row, 2)
                    if title and str(title.data(Qt.ItemDataRole.UserRole)) == code:
                        table.item(row, 1).setIcon(self._image_cache[image_url])
            return
        request = QNetworkRequest(QUrl(image_url))
        request.setRawHeader(b"User-Agent", b"SkyBuyCN2BDWorker/1.0")
        reply = self._network.get(request)
        self._image_replies[reply] = (image_url, code)
        reply.finished.connect(lambda current=reply: self._thumbnail_finished(current))

    def _thumbnail_finished(self, reply: QNetworkReply) -> None:
        image_url, code = self._image_replies.pop(reply, ("", ""))
        icon = QIcon()
        if reply.error() == QNetworkReply.NetworkError.NoError:
            pixmap = QPixmap()
            if pixmap.loadFromData(reply.readAll()):
                icon = QIcon(
                    pixmap.scaled(
                        THUMBNAIL_SIZE,
                        THUMBNAIL_SIZE,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
                self._image_cache[image_url] = icon
        if not icon.isNull():
            for table in (
                self.results_table,
                self.fetched_table,
                self.upload_queue_table,
            ):
                for row in range(table.rowCount()):
                    title = table.item(row, 2)
                    if title and str(title.data(Qt.ItemDataRole.UserRole)) == code:
                        image_item = table.item(row, 1)
                        if image_item:
                            image_item.setIcon(icon)
        reply.deleteLater()

    @staticmethod
    def _is_allowed_image_url(value: str) -> bool:
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower()
        try:
            port = parsed.port
        except ValueError:
            return False
        return (
            parsed.scheme == "https"
            and not parsed.username
            and not parsed.password
            and port in (None, 443)
            and (
                hostname in {"skybuybd.com", "api.skybuybd.com", "alicdn.com"}
                or hostname.endswith(".alicdn.com")
            )
        )

    def _append_new_logs(self) -> None:
        entries = self.controller.logs_after(self._log_cursor)
        for entry in entries:
            line = entry["line"]
            self._log_lines.append(line)
            level = (
                "ERROR"
                if line.startswith("Error:") or "failed; exit code" in line
                else "WARN"
                if line.startswith("Warning:")
                else "OK"
                if line.startswith(("Created product:", "Sync complete:", "All selected"))
                else "INFO"
            )
            timestamp = datetime.now().astimezone().strftime("%H:%M:%S")
            self.logs.appendPlainText(f"{timestamp}  {level:>5}  {line}")
            self._log_cursor = entry["id"]
        if entries:
            scrollbar = self.logs.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())
        self._refresh_summary()

    def _refresh_summary(self) -> None:
        start_index = -1
        for index, line in enumerate(self._log_lines):
            if line.startswith("Uploading ") and " selected product" in line:
                start_index = index
        run_lines = self._log_lines[start_index:] if start_index >= 0 else []
        progress = self._current_progress
        outcomes = self.controller.status()["upload_outcomes"]
        processed = sum(
            result in {"created", "skipped", "failed"}
            for result in outcomes.values()
        )
        if progress["phase"] == "upload":
            processed = max(processed, int(progress["current"]))
        uploaded = sum(result == "created" for result in outcomes.values())
        failed = sum(result == "failed" for result in outcomes.values())
        logged_failures = sum(
            line.startswith(("Error:", "Fetch failed", "Search failed"))
            for line in run_lines
        )
        if not outcomes:
            failed = logged_failures
        for key, value in (
            ("processed", processed),
            ("uploaded", uploaded),
            ("failed", failed),
            ("queue", len(self._upload_queue)),
        ):
            self.summary_labels[key].setText(str(value))

    def _set_logs_visible(self, visible: bool) -> None:
        self.logs.setVisible(visible)

    def _show_message(self, message: str) -> None:
        self.message_label.setText(message)

    def closeEvent(self, event: QCloseEvent) -> None:
        state = self.controller.status()["state"]
        if state in {"searching", "fetching", "running", "stopping"}:
            answer = QMessageBox.question(
                self,
                "Worker is active",
                "The worker is still active. Close the manager anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self._timer.stop()
        event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    window = WorkerDesktopWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
