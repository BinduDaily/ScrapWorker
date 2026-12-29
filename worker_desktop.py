#!/usr/bin/env python3
"""Tkinter desktop interface for selecting, fetching, and uploading products."""

from __future__ import annotations

import argparse
import io
import json
import threading
import tkinter as tk
from tkinter import messagebox
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, SimpleQueue
from typing import Any, Callable

from PIL import Image, ImageTk
import ttkbootstrap as ttk

import sku_matrix
import worker_ui


DEFAULT_BASE_URL = "https://skybuybd.com"
DEFAULT_UPLOAD_URL = "https://cn2bd.com/owner"
MAX_PRODUCTS = 40
POLL_INTERVAL_MS = 350
THUMBNAIL_SIZE = (52, 52)


class WorkerDesktopWindow(ttk.Window):
    def __init__(self, controller: worker_ui.WorkerController | None = None) -> None:
        super().__init__(themename="flatly")
        self.title("SkyCast · CN2BD Worker")
        self.geometry("1440x920")
        self.minsize(1080, 720)

        self.controller = controller or worker_ui.WorkerController()
        self.base_url = tk.StringVar(value=DEFAULT_BASE_URL)
        self.upload_url = tk.StringVar(value=DEFAULT_UPLOAD_URL)
        self.keyword = tk.StringVar(value="sneakers")
        self.username = tk.StringVar(value="")
        self.password = tk.StringVar(value="")
        self.fetch_number = tk.IntVar(value=3)
        self.create_number = tk.IntVar(value=3)
        self._selected: dict[str, set[str]] = {
            "results": set(),
            "fetched": set(),
            "queue": set(),
        }
        self._items: dict[str, list[dict[str, Any]]] = {
            "results": [],
            "fetched": [],
            "queue": [],
        }
        self._signatures: dict[str, str] = {}
        self._tables: dict[str, ttk.Treeview] = {}
        self._filters: dict[str, tk.StringVar] = {}
        self._selection_labels: dict[str, ttk.Label] = {}
        self.clear_queue_button: ttk.Button | None = None
        self._thumbnail_cache: dict[str, ImageTk.PhotoImage] = {}
        self._thumbnail_requests: set[str] = set()
        self._thumbnail_failures: set[str] = set()
        self._thumbnail_pool = ThreadPoolExecutor(max_workers=4)
        self._rendering = False
        self._closing = False
        self._searching = False
        self._poll_job: str | None = None
        self._ui_callbacks: SimpleQueue[Callable[[], None]] = SimpleQueue()
        self._log_cursor = 0
        self._last_state = ""
        self._upload_queue: dict[str, dict[str, Any]] = {}
        self._sku_settings_error = ""
        try:
            self._sku_settings = sku_matrix.load_settings()
        except ValueError as error:
            self._sku_settings = sku_matrix.default_settings()
            self._sku_settings_error = str(error)

        self.sku_shop_code = tk.StringVar(
            value=self._sku_settings["shop_code"]
        )
        self.sku_start_values = {
            key: tk.IntVar(value=value)
            for key, value in self._sku_settings["starts"].items()
        }
        self._matrix_tables: dict[str, ttk.Treeview] = {}
        self._message_text = tk.StringVar(value="Ready")
        self._state_text = tk.StringVar(value="Idle")
        self._progress_text = tk.StringVar(value="Ready")
        self._progress_percent = tk.StringVar(value="0%")
        self._processed_text = tk.StringVar(value="0")
        self._uploaded_text = tk.StringVar(value="0")
        self._failed_text = tk.StringVar(value="0")
        self._queued_text = tk.StringVar(value="0")
        self._status_text = tk.StringVar(value="")
        self._page_frames: dict[str, ttk.Frame] = {}

        self._configure_theme()
        self._build_shell()
        self._display_sku_settings()
        self._load_env_config(show_message=False)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._poll_job = self.after(POLL_INTERVAL_MS, self._refresh)

    def _configure_theme(self) -> None:
        self.style.configure("Treeview", rowheight=60, font=("TkDefaultFont", 10))
        self.style.configure(
            "Treeview.Heading", font=("TkDefaultFont", 10, "bold"), padding=(8, 8)
        )
        self.style.configure("TNotebook.Tab", padding=(14, 9), font=("TkDefaultFont", 10, "bold"))
        self.style.configure("AppTitle.TLabel", font=("TkDefaultFont", 18, "bold"))
        self.style.configure("SectionTitle.TLabel", font=("TkDefaultFont", 12, "bold"))
        self.style.configure("MetricValue.TLabel", font=("TkDefaultFont", 20, "bold"))
        self.style.configure("Muted.TLabel", foreground="#5f6b7a")

    def _build_shell(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        header = ttk.Frame(self, padding=(22, 14, 22, 10))
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        branding = ttk.Frame(header)
        branding.grid(row=0, column=0, sticky="w")
        ttk.Label(branding, text="SKYCAST", bootstyle="primary", font=("TkDefaultFont", 10, "bold")).pack(anchor="w")
        ttk.Label(branding, text="CN2BD Worker Manager", style="AppTitle.TLabel").pack(anchor="w", pady=(1, 0))
        ttk.Label(
            branding,
            text="Search · review · queue · upload",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(3, 0))
        self.state_badge = ttk.Label(
            header, textvariable=self._state_text, bootstyle="success",
            font=("TkDefaultFont", 10, "bold"), padding=(13, 7),
        )
        self.state_badge.grid(row=0, column=1, sticky="e", padx=(12, 0))

        self._build_connection_panel()
        self._build_action_bar()
        self._build_main_area()
        self._build_status_panel()

    def _build_connection_panel(self) -> None:
        panel = ttk.Labelframe(
            self, text="  Connection & run inputs  ", padding=(14, 10)
        )
        panel.grid(row=1, column=0, sticky="ew", padx=22, pady=(0, 9))
        for column, weight in enumerate((2, 2, 1, 1, 1)):
            panel.grid_columnconfigure(column, weight=weight, uniform="connection")

        self._entry_field(panel, "FROM · SkyBuy URL", self.base_url, 0, 0)
        self._entry_field(panel, "TO · CN2BD owner URL", self.upload_url, 0, 1)
        self._entry_field(panel, "Search keyword", self.keyword, 0, 2)
        self._entry_field(panel, "CN2BD email", self.username, 0, 3)
        self._entry_field(
            panel, "CN2BD password", self.password, 0, 4, show="•"
        )
        env_bar = ttk.Frame(panel)
        env_bar.grid(row=1, column=0, columnspan=5, sticky="e", padx=5, pady=(8, 0))
        ttk.Button(
            env_bar,
            text="Load from .env",
            bootstyle="secondary-outline",
            command=lambda: self._load_env_config(show_message=True),
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            env_bar,
            text="Save to .env",
            bootstyle="primary-outline",
            command=self._save_env_config,
        ).pack(side="left")

    def _load_env_config(self, show_message: bool = True) -> None:
        try:
            config = worker_ui.load_env_config()
        except (OSError, ValueError) as error:
            if show_message:
                self._show_message(f"Could not read .env: {error}")
            return
        if config["base_url"]:
            self.base_url.set(config["base_url"])
        if config["upload_url"]:
            self.upload_url.set(config["upload_url"])
        if config["keyword"]:
            self.keyword.set(config["keyword"])
        self.username.set(config["username"])
        self.password.set(config["password"])
        if show_message:
            if any(config.values()):
                self._show_message("Loaded configuration from .env.")
            else:
                self._show_message("No saved values found in .env; fields cleared.")

    def _save_env_config(self) -> None:
        try:
            worker_ui.save_env_config(
                {
                    "base_url": self.base_url.get().strip(),
                    "upload_url": self.upload_url.get().strip(),
                    "keyword": self.keyword.get().strip(),
                    "username": self.username.get().strip(),
                    "password": self.password.get(),
                }
            )
        except (OSError, ValueError) as error:
            self._show_message(f"Could not save .env: {error}")
            return
        self._show_message("Saved configuration to .env.")

    @staticmethod
    def _entry_field(
        parent: ttk.Frame | ttk.Labelframe,
        label: str,
        variable: tk.StringVar,
        row: int,
        column: int,
        show: str | None = None,
    ) -> ttk.Entry:
        cell = ttk.Frame(parent)
        cell.grid(row=row, column=column, sticky="ew", padx=5)
        cell.grid_columnconfigure(0, weight=1)
        ttk.Label(cell, text=label, font=("TkDefaultFont", 9, "bold")).grid(
            row=0, column=0, sticky="w", pady=(0, 4)
        )
        entry = ttk.Entry(cell, textvariable=variable, show=show)
        entry.grid(row=1, column=0, sticky="ew")
        return entry

    def _build_action_bar(self) -> None:
        bar = ttk.Frame(self, padding=(22, 0, 22, 10))
        bar.grid(row=2, column=0, sticky="ew")
        for column, weight in enumerate((1, 1, 2, 1)):
            bar.grid_columnconfigure(column, weight=weight)

        search_group = ttk.Labelframe(bar, text="1  ·  Find & fetch", padding=8)
        search_group.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.search_button = ttk.Button(
            search_group, text="Search SkyBuy", bootstyle="primary",
            command=self._search,
        )
        self.search_button.pack(side="left", padx=(0, 6))
        self.fetch_button = ttk.Button(
            search_group, text="Fetch selected", bootstyle="secondary",
            command=self._fetch_selected,
        )
        self.fetch_button.pack(side="left")

        review_group = ttk.Labelframe(bar, text="2  ·  Review & queue", padding=8)
        review_group.grid(row=0, column=1, sticky="ew", padx=6)
        self.add_queue_button = ttk.Button(
            review_group, text="Add to queue", bootstyle="info",
            command=self._add_selected_to_queue,
        )
        self.add_queue_button.pack(side="left")
        self.remove_queue_button = ttk.Button(
            review_group, text="Remove selected", bootstyle="light",
            command=self._remove_selected_from_queue,
        )
        self.remove_queue_button.pack(side="left", padx=(6, 0))

        upload_group = ttk.Labelframe(bar, text="3  ·  Publish to CN2BD", padding=8)
        upload_group.grid(row=0, column=2, sticky="ew", padx=6)
        self.upload_button = ttk.Button(
            upload_group, text="Upload selected", bootstyle="success",
            command=self._upload_selected,
        )
        self.upload_button.pack(side="left", padx=(0, 6))
        self.retry_button = ttk.Button(
            upload_group, text="Retry remaining", bootstyle="warning",
            command=self._retry_failed,
        )
        self.retry_button.pack(side="left", padx=(0, 6))
        self.stop_button = ttk.Button(
            upload_group, text="Cancel after current", bootstyle="danger",
            command=self._stop_upload,
        )
        self.stop_button.pack(side="left")

        general_group = ttk.Labelframe(bar, text="Run controls", padding=8)
        general_group.grid(row=0, column=3, sticky="ew", padx=(6, 0))
        self.reset_button = ttk.Button(
            general_group, text="Reset tables", bootstyle="light",
            command=self._reset_tables,
        )
        self.reset_button.pack(side="left")
        ttk.Label(general_group, text="Fetch", style="Muted.TLabel").pack(
            side="left", padx=(12, 4)
        )
        self.fetch_limit = ttk.Spinbox(
            general_group, from_=1, to=MAX_PRODUCTS, width=4,
            textvariable=self.fetch_number, command=self._limit_changed,
        )
        self.fetch_limit.pack(side="left")
        ttk.Label(general_group, text="Create", style="Muted.TLabel").pack(
            side="left", padx=(8, 4)
        )
        self.create_limit = ttk.Spinbox(
            general_group, from_=1, to=MAX_PRODUCTS, width=4,
            textvariable=self.create_number, command=self._limit_changed,
        )
        self.create_limit.pack(side="left")
        self.fetch_number.trace_add("write", self._limit_changed)
        self.create_number.trace_add("write", self._limit_changed)

    def _build_main_area(self) -> None:
        shell = ttk.Frame(self, padding=(22, 0, 22, 10))
        shell.grid(row=3, column=0, sticky="nsew")
        shell.grid_rowconfigure(0, weight=1)
        shell.grid_columnconfigure(1, weight=1)

        sidebar = ttk.Frame(shell, padding=(8, 10), bootstyle="light")
        sidebar.grid(row=0, column=0, sticky="nsw", padx=(0, 10))
        sidebar.configure(width=205)
        sidebar.grid_propagate(False)
        ttk.Label(sidebar, text="WORKSPACE", bootstyle="secondary", font=("TkDefaultFont", 9, "bold")).pack(
            anchor="w", padx=7, pady=(2, 10)
        )
        self.nav_buttons: dict[str, ttk.Button] = {}
        for page, title, icon in (
            ("workflow", "Workflow", "⇄"),
            ("settings", "Settings", "⚙"),
            ("activity", "Activity & errors", "≡"),
        ):
            button = ttk.Button(
                sidebar,
                text=f"{icon}   {title}",
                bootstyle="primary" if page == "workflow" else "light",
                command=lambda selected=page: self._show_page(selected),
            )
            button.pack(fill="x", pady=3)
            self.nav_buttons[page] = button
        ttk.Separator(sidebar).pack(fill="x", pady=12)
        ttk.Label(
            sidebar,
            text="Failed items stay in the queue. Cancel stops safely after the current product.",
            wraplength=175,
            justify="left",
            style="Muted.TLabel",
        ).pack(anchor="w", padx=7, pady=4)

        self.content = ttk.Frame(shell)
        self.content.grid(row=0, column=1, sticky="nsew")
        self.content.grid_rowconfigure(0, weight=1)
        self.content.grid_columnconfigure(0, weight=1)

        workflow = ttk.Frame(self.content)
        settings = ttk.Frame(self.content)
        activity = ttk.Frame(self.content)
        for frame in (workflow, settings, activity):
            frame.grid(row=0, column=0, sticky="nsew")
        self._page_frames = {
            "workflow": workflow,
            "settings": settings,
            "activity": activity,
        }
        self._build_workflow_page(workflow)
        self._build_settings_page(settings)
        self._build_activity_page(activity)
        self._show_page("workflow")

    def _build_workflow_page(self, parent: ttk.Frame) -> None:
        parent.grid_rowconfigure(0, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        notebook = ttk.Notebook(parent)
        notebook.grid(row=0, column=0, sticky="nsew")
        self.workspace_tabs = notebook
        for key, title in (
            ("results", "①  SkyBuy results"),
            ("fetched", "②  Fetched details"),
            ("queue", "③  Upload queue"),
        ):
            tab = ttk.Frame(notebook, padding=10)
            notebook.add(tab, text=title)
            self._build_table_page(tab, key)

        summary = ttk.Frame(parent, padding=(0, 10, 0, 0))
        summary.grid(row=1, column=0, sticky="ew")
        for column in range(4):
            summary.grid_columnconfigure(column, weight=1, uniform="summary")
        for column, (title, variable, style) in enumerate(
            (
                ("PROCESSED", self._processed_text, "primary"),
                ("UPLOADED", self._uploaded_text, "success"),
                ("FAILED", self._failed_text, "danger"),
                ("IN QUEUE", self._queued_text, "info"),
            )
        ):
            card = ttk.Labelframe(summary, text=title, padding=(12, 5))
            card.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 6, 0))
            ttk.Label(card, textvariable=variable, style="MetricValue.TLabel", bootstyle=style).pack(
                anchor="w"
            )

    def _build_table_page(self, parent: ttk.Frame, key: str) -> None:
        parent.grid_rowconfigure(1, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        toolbar = ttk.Frame(parent)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        toolbar.grid_columnconfigure(1, weight=1)
        titles = {
            "results": ("Search results", "Filter by title or product code"),
            "fetched": ("Fetched products", "Filter fetched products"),
            "queue": ("Ready to upload", "Filter queue by title or product code"),
        }
        ttk.Label(toolbar, text=titles[key][0], style="SectionTitle.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 12)
        )
        filter_var = tk.StringVar()
        self._filters[key] = filter_var
        search = ttk.Entry(toolbar, textvariable=filter_var)
        search.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        search.configure(bootstyle="secondary")
        filter_var.trace_add(
            "write", lambda *_args, table_key=key: self._render_table(table_key)
        )
        select_text = {
            "results": "Select up to fetch limit",
            "fetched": "Select available",
            "queue": "Select retryable",
        }[key]
        ttk.Button(
            toolbar, text=select_text, bootstyle="light",
            command=lambda table_key=key: self._select_available(table_key),
        ).grid(row=0, column=2, padx=(0, 6))
        ttk.Button(
            toolbar, text="Clear selection", bootstyle="light",
            command=lambda table_key=key: self._clear_selection(table_key),
        ).grid(row=0, column=3)
        if key == "queue":
            self.clear_queue_button = ttk.Button(
                toolbar, text="Clear queue", bootstyle="danger-outline",
                command=self._clear_queue,
            )
            self.clear_queue_button.grid(row=0, column=4, padx=(6, 0))

        table_frame = ttk.Frame(parent)
        table_frame.grid(row=1, column=0, sticky="nsew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)
        columns = ("title", "code", "price", "moq")
        if key != "results":
            columns += ("details",)
        if key == "queue":
            columns += ("status",)
        table = ttk.Treeview(
            table_frame,
            columns=columns,
            show=("tree", "headings"),
            selectmode="extended",
        )
        table.heading("#0", text="IMAGE")
        table.column("#0", width=76, minwidth=76, stretch=False, anchor="center")
        headers = {
            "title": ("Product", 420, True),
            "code": ("Source SKU", 150, False),
            "price": ("Price", 100, False),
            "moq": ("MOQ", 70, False),
            "details": ("Images / Specs / Variants", 150, False),
            "status": ("Upload status", 170, False),
        }
        for column in columns:
            label, width, stretch = headers[column]
            table.heading(column, text=label)
            table.column(column, width=width, minwidth=75, stretch=stretch)
        vertical = ttk.Scrollbar(
            table_frame, orient="vertical", command=table.yview, bootstyle="round"
        )
        horizontal = ttk.Scrollbar(
            table_frame, orient="horizontal", command=table.xview, bootstyle="round"
        )
        table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        table.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        table.bind("<<TreeviewSelect>>", lambda _event, table_key=key: self._selection_changed(table_key))
        table.tag_configure("even", background="#f7f9fc")
        table.tag_configure("odd", background="#ffffff")
        table.tag_configure("failed", foreground="#b42318")
        self._tables[key] = table
        count = ttk.Label(parent, text="0 items · 0 selected", style="Muted.TLabel")
        count.grid(row=2, column=0, sticky="e", pady=(6, 0))
        self._selection_labels[key] = count

    def _build_settings_page(self, parent: ttk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(2, weight=1)
        heading = ttk.Frame(parent, padding=(0, 0, 0, 8))
        heading.grid(row=0, column=0, sticky="ew")
        ttk.Label(heading, text="Worker limits", style="SectionTitle.TLabel").pack(anchor="w")
        ttk.Label(
            heading,
            text="Control how many items can be fetched and published in a run.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(3, 0))
        limits = ttk.Frame(parent, padding=12, bootstyle="light")
        limits.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        for column in (0, 1):
            limits.grid_columnconfigure(column, weight=1)
        self._setting_spinbox(limits, "Fetch number", self.fetch_number, 0, 0, MAX_PRODUCTS)
        self._setting_spinbox(
            limits, "Create number", self.create_number, 0, 1, MAX_PRODUCTS
        )

        matrix = ttk.Labelframe(
            parent,
            text="  SKU generation matrix  ",
            padding=12,
        )
        matrix.grid(row=2, column=0, sticky="nsew")
        matrix.grid_columnconfigure(0, weight=1, uniform="matrix")
        matrix.grid_columnconfigure(1, weight=1, uniform="matrix")
        matrix.grid_rowconfigure(2, weight=1)
        ttk.Label(matrix, text="Shop code").grid(row=0, column=0, sticky="w")
        self.shop_code_entry = ttk.Entry(
            matrix, textvariable=self.sku_shop_code, width=8
        )
        self.shop_code_entry.grid(row=1, column=0, sticky="w", pady=(4, 12))
        starts = ttk.Frame(matrix)
        starts.grid(row=0, column=1, rowspan=2, sticky="e", pady=(0, 12))
        for index, key in enumerate(("category", "brand", "product", "variation")):
            cell = ttk.Frame(starts)
            cell.grid(row=0, column=index, padx=(8, 0))
            ttk.Label(cell, text=f"{key.title()} starts").pack(anchor="w")
            ttk.Spinbox(
                cell,
                from_=1,
                to=999,
                width=5,
                textvariable=self.sku_start_values[key],
            ).pack(anchor="w", pady=(4, 0))

        for column, group in enumerate(("categories", "brands")):
            self._build_matrix_table(matrix, group, column)
        matrix_actions = ttk.Frame(matrix)
        matrix_actions.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        ttk.Button(
            matrix_actions, text="Save SKU settings", bootstyle="primary",
            command=self._save_sku_settings,
        ).pack(side="left")
        self.sku_matrix_status = ttk.Label(
            matrix_actions, textvariable=self._status_text, style="Muted.TLabel"
        )
        self.sku_matrix_status.pack(side="left", padx=12)
        ttk.Label(
            matrix,
            text="Format: SHOP-CCCBBBPPPVVV. Double-click a matrix cell to edit it; IDs remain reserved after assignment.",
            wraplength=850,
            style="Muted.TLabel",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 0))

    @staticmethod
    def _setting_spinbox(
        parent: ttk.Frame,
        label: str,
        variable: tk.IntVar,
        row: int,
        column: int,
        maximum: int,
    ) -> None:
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=column, sticky="w", padx=8, pady=4)
        ttk.Label(frame, text=label, font=("TkDefaultFont", 10, "bold")).pack(
            side="left", padx=(0, 10)
        )
        ttk.Spinbox(
            frame, from_=1, to=maximum, width=7, textvariable=variable
        ).pack(side="left")

    def _build_matrix_table(
        self, parent: ttk.Labelframe, group: str, column: int
    ) -> None:
        panel = ttk.Frame(parent)
        panel.grid(row=2, column=column, sticky="nsew", padx=(0 if column == 0 else 10, 0))
        panel.grid_rowconfigure(1, weight=1)
        panel.grid_columnconfigure(0, weight=1)
        title = "Categories" if group == "categories" else "Brands"
        ttk.Label(panel, text=f"{title} (double-click cell to edit)", style="SectionTitle.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 6)
        )
        table = ttk.Treeview(
            panel, columns=("name", "id"), show="headings", selectmode="extended",
            height=7,
        )
        table.heading("name", text=f"{title[:-1]} name")
        table.heading("id", text="ID")
        table.column("name", width=280, minwidth=120, stretch=True)
        table.column("id", width=90, minwidth=70, stretch=False, anchor="center")
        table.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(panel, orient="vertical", command=table.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        table.configure(yscrollcommand=scroll.set)
        table.bind(
            "<Double-1>",
            lambda event, table_key=group: self._edit_matrix_cell(event, table_key),
        )
        actions = ttk.Frame(panel)
        actions.grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Button(
            actions,
            text=f"Add {title[:-1].lower()}",
            bootstyle="light",
            command=lambda table_key=group: self._add_matrix_row(table_key),
        ).pack(side="left", padx=(0, 5))
        ttk.Button(
            actions,
            text="Remove selected",
            bootstyle="light",
            command=lambda table_key=group: self._remove_matrix_rows(table_key),
        ).pack(side="left")
        self._matrix_tables[group] = table

    def _build_activity_page(self, parent: ttk.Frame) -> None:
        parent.grid_rowconfigure(1, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        head = ttk.Frame(parent)
        head.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(head, text="Live output & errors", style="SectionTitle.TLabel").pack(
            side="left"
        )
        ttk.Button(
            head, text="Clear visible output", bootstyle="light",
            command=self._clear_visible_logs,
        ).pack(side="right")
        self.logs = tk.Text(
            parent,
            wrap="word",
            state="disabled",
            background="#f7f9fc",
            foreground="#233044",
            relief="flat",
            padx=12,
            pady=10,
            font=("TkFixedFont", 9),
            spacing1=2,
            spacing3=2,
        )
        self.logs.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(parent, orient="vertical", command=self.logs.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.logs.configure(yscrollcommand=scroll.set)
        self.logs.tag_configure("error", foreground="#b42318")
        self.logs.tag_configure("warning", foreground="#8a5a00")
        self.logs.tag_configure("success", foreground="#138251")

    def _build_status_panel(self) -> None:
        panel = ttk.Frame(self, padding=(22, 8, 22, 12), bootstyle="light")
        panel.grid(row=4, column=0, sticky="ew")
        panel.grid_columnconfigure(1, weight=1)
        ttk.Label(panel, textvariable=self._message_text, style="Muted.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 16)
        )
        self.progress_bar = ttk.Progressbar(
            panel, mode="determinate", maximum=1, value=0, bootstyle="success-striped"
        )
        self.progress_bar.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        ttk.Label(panel, textvariable=self._progress_percent, width=5).grid(
            row=0, column=2, sticky="e"
        )
        ttk.Label(panel, textvariable=self._progress_text, style="Muted.TLabel").grid(
            row=1, column=1, columnspan=2, sticky="w", pady=(4, 0)
        )

    def _show_page(self, page: str) -> None:
        self._page_frames[page].tkraise()
        for key, button in self.nav_buttons.items():
            button.configure(bootstyle="primary" if key == page else "light")

    def _display_sku_settings(self) -> None:
        self.sku_shop_code.set(self._sku_settings["shop_code"])
        for key, value in self._sku_settings["starts"].items():
            self.sku_start_values[key].set(value)
        for group, table in self._matrix_tables.items():
            table.delete(*table.get_children())
            for entry in self._sku_settings[group]:
                table.insert("", "end", values=(entry["name"], entry["id"]))
        self._status_text.set(
            self._sku_settings_error
            or "New category and brand IDs are assigned automatically and saved."
        )

    def _collect_sku_settings(self) -> dict[str, Any]:
        settings = dict(self._sku_settings)
        settings["shop_code"] = self.sku_shop_code.get()
        settings["starts"] = {
            key: value.get() for key, value in self.sku_start_values.items()
        }
        for group, table in self._matrix_tables.items():
            entries = []
            for item_id in table.get_children():
                name, id_text = table.item(item_id, "values")
                name = str(name).strip()
                id_text = str(id_text).strip()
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

    def _add_matrix_row(self, group: str) -> None:
        table = self._matrix_tables[group]
        used: set[int] = set()
        for item_id in table.get_children():
            try:
                used.add(int(table.item(item_id, "values")[1]))
            except (TypeError, ValueError, IndexError):
                continue
        start = self.sku_start_values[group].get()
        number = next((value for value in range(start, 1000) if value not in used), None)
        if number is None:
            self._show_message(f"No {group} IDs remain in the 3-digit range.")
            return
        item_id = table.insert("", "end", values=("", number))
        table.selection_set(item_id)
        table.focus(item_id)
        self._edit_matrix_cell(None, group, item_id=item_id, column="#1")

    def _edit_matrix_cell(
        self,
        event: tk.Event | None,
        group: str,
        *,
        item_id: str | None = None,
        column: str | None = None,
    ) -> None:
        table = self._matrix_tables[group]
        if event is not None:
            item_id = table.identify_row(event.y)
            column = table.identify_column(event.x)
        if not item_id or column not in {"#1", "#2"}:
            return
        box = table.bbox(item_id, column)
        if not box:
            return
        x, y, width, height = box
        values = list(table.item(item_id, "values"))
        index = 0 if column == "#1" else 1
        editor = ttk.Entry(table)
        editor.insert(0, str(values[index]))
        editor.place(x=x, y=y, width=width, height=height)
        editor.focus_set()

        def finish(_event: tk.Event | None = None) -> None:
            if not editor.winfo_exists():
                return
            raw_value = editor.get().strip()
            if index == 1:
                try:
                    parsed = int(raw_value)
                except ValueError:
                    self._status_text.set(
                        f"{group.title()} ID must be an integer from 1 to 999."
                    )
                    self._show_message(
                        f"Invalid {group[:-1]} ID {raw_value!r}: enter an integer from 1 to 999."
                    )
                    editor.destroy()
                    return
                if not 1 <= parsed <= 999:
                    self._status_text.set(
                        f"{group.title()} ID must be between 1 and 999."
                    )
                    self._show_message(
                        f"Invalid {group[:-1]} ID {parsed}: must be between 1 and 999."
                    )
                    editor.destroy()
                    return
                values[index] = str(parsed)
            else:
                values[index] = raw_value
            table.item(item_id, values=values)
            editor.destroy()

        editor.bind("<Return>", finish)
        editor.bind("<FocusOut>", finish)
        editor.bind("<Escape>", lambda _event: editor.destroy())

    def _remove_matrix_rows(self, group: str) -> None:
        table = self._matrix_tables[group]
        selected = table.selection()
        if not selected:
            self._show_message(f"Select one or more {group} rows to remove.")
            return
        for item_id in selected:
            table.delete(item_id)

    def _save_sku_settings(self) -> None:
        try:
            self._sku_settings = sku_matrix.save_settings(
                self._collect_sku_settings()
            )
        except (OSError, ValueError) as error:
            self._status_text.set(str(error))
            self._show_message(f"Could not save SKU settings: {error}")
            return
        self._sku_settings_error = ""
        self._display_sku_settings()
        self._show_message("SKU matrix settings saved.")

    def _read_limit(self, variable: tk.IntVar, label: str) -> int:
        try:
            raw = variable.get()
        except tk.TclError as error:
            raise ValueError(f"{label} must be a whole number from 1 to {MAX_PRODUCTS}.") from error
        return worker_ui.parse_limit(raw, label, MAX_PRODUCTS)

    def _limit_changed(self, *_args: Any) -> None:
        valid_fetch = True
        valid_create = True
        fetch_limit = 0
        create_limit = 0
        try:
            fetch_limit = self._read_limit(self.fetch_number, "Fetch number")
        except ValueError as error:
            valid_fetch = False
            self._show_message(str(error))
        try:
            create_limit = self._read_limit(self.create_number, "Create number")
        except ValueError as error:
            valid_create = False
            self._show_message(str(error))
        if hasattr(self, "fetch_limit"):
            self.fetch_limit.configure(bootstyle="default" if valid_fetch else "danger")
        if hasattr(self, "create_limit"):
            self.create_limit.configure(bootstyle="default" if valid_create else "danger")
        if not (valid_fetch and valid_create):
            self._update_buttons()
            return
        if create_limit > fetch_limit:
            self.create_number.set(fetch_limit)
        self._update_buttons()

    def _search(self) -> None:
        if self._searching:
            return
        try:
            if not self.keyword.get().strip():
                raise ValueError("Enter a search keyword.")
            worker_ui.validate_base_url(self.base_url.get())
        except ValueError as error:
            self._show_message(str(error))
            return
        base_url = self.base_url.get()
        keyword = self.keyword.get()
        self._searching = True
        self._show_message("Searching SkyBuy…")
        self._refresh()

        def search() -> None:
            error: str | None = None
            try:
                self.controller.search(base_url, keyword)
            except Exception as search_error:
                error = str(search_error) or search_error.__class__.__name__
            finally:
                self._ui_callbacks.put(lambda: self._search_finished(error))

        threading.Thread(target=search, daemon=True).start()

    def _search_finished(self, error: str | None) -> None:
        self._searching = False
        if error:
            self._show_message(f"Search failed: {error}")
        else:
            self._selected = {"results": set(), "fetched": set(), "queue": set()}
            self._upload_queue.clear()
            self._signatures.clear()
            self.workspace_tabs.select(0)
            self._show_page("workflow")
            self._show_message(
                f"Search completed with {len(self.controller.results())} product(s)."
            )
        self._update_buttons()

    def _fetch_selected(self) -> None:
        codes = self._selected_codes("results")
        try:
            fetch_limit = self._read_limit(self.fetch_number, "Fetch number")
            self.controller.fetch_selected(
                codes,
                fetch_limit,
                self.upload_url.get(),
            )
        except ValueError as error:
            self._show_message(str(error))
            return
        self._selected["fetched"].clear()
        self._signatures.pop("fetched", None)
        self.workspace_tabs.select(1)
        self._show_message(f"Fetching details for {len(codes)} selected product(s)…")
        self._refresh()

    def _add_selected_to_queue(self) -> None:
        selected = self._selected_codes("fetched")
        try:
            create_limit = self._read_limit(self.create_number, "Create number")
        except ValueError as error:
            self._show_message(str(error))
            return
        preview_by_code = {
            str(item["code"]): item for item in self.controller.fetched_previews()
        }
        available = max(0, create_limit - len(self._upload_queue))
        added = []
        for code in selected:
            if code in self._upload_queue or available <= 0:
                continue
            item = preview_by_code.get(code)
            if item is not None:
                self._upload_queue[code] = item
                added.append(code)
                available -= 1
        self._selected["queue"] = set(added)
        self._signatures.pop("queue", None)
        self.workspace_tabs.select(2)
        self._render_table("queue")
        if added:
            self._show_message(f"Added {len(added)} product(s) to the upload queue.")
        else:
            self._show_message("Select fetched products; the queue may be full.")
        self._update_buttons()

    def _remove_selected_from_queue(self) -> None:
        codes = self._selected_codes("queue")
        for code in codes:
            self._upload_queue.pop(code, None)
        self._selected["queue"].difference_update(codes)
        self._signatures.pop("queue", None)
        self._render_table("queue")
        self._show_message(f"Removed {len(codes)} product(s) from the queue.")
        self._update_buttons()

    def _clear_queue(self) -> None:
        if self._upload_queue and not messagebox.askyesno(
            "Clear upload queue",
            "Remove all queued products? This does not undo products already uploaded.",
            parent=self,
        ):
            return
        self._upload_queue.clear()
        self._selected["queue"].clear()
        self._signatures.pop("queue", None)
        self._render_table("queue")
        self._show_message("Upload queue cleared.")
        self._update_buttons()

    def _upload_selected(self) -> None:
        self._start_upload(self._selected_codes("queue"))

    def _retry_failed(self) -> None:
        try:
            create_limit = self._read_limit(self.create_number, "Create number")
        except ValueError as error:
            self._show_message(str(error))
            return
        outcomes = self.controller.status()["upload_outcomes"]
        codes = [
            code
            for code in self._upload_queue
            if outcomes.get(code, "pending") not in {"created", "skipped"}
        ][:create_limit]
        if not codes:
            self._show_message("There are no remaining products available to retry.")
            return
        self._selected["queue"] = set(codes)
        self._render_table("queue")
        self._start_upload(codes)

    def _start_upload(self, codes: list[str]) -> None:
        username = self.username.get().strip()
        password = self.password.get()
        if bool(username) != bool(password):
            self._show_message("Enter both CN2BD username and password, or leave both blank.")
            return
        try:
            create_limit = self._read_limit(self.create_number, "Create number")
            if self._sku_settings_error:
                raise ValueError(
                    "Review and save a valid SKU matrix before uploading: "
                    f"{self._sku_settings_error}"
                )
            self.controller.start_upload(
                codes,
                create_limit,
                username=username or None,
                password=password or None,
                sku_settings=self._collect_sku_settings(),
            )
        except (ValueError, OSError) as error:
            self._show_message(str(error))
            return
        self._sku_settings_error = ""
        for code in codes:
            if code in self._upload_queue:
                self._upload_queue[code]["upload_status"] = "pending"
        self._signatures.pop("queue", None)
        self._render_table("queue")
        self._show_page("workflow")
        self.workspace_tabs.select(2)
        self._show_message("Upload started. Cancellation finishes the current product.")
        self._refresh()

    def _stop_upload(self) -> None:
        self._show_message(self.controller.stop())
        self._refresh()

    def _reset_tables(self) -> None:
        if not messagebox.askyesno(
            "Reset workflow tables",
            "Clear search results, fetched products, and the upload queue?",
            parent=self,
        ):
            return
        try:
            self.controller.reset_tables()
        except ValueError as error:
            self._show_message(str(error))
            return
        self._upload_queue.clear()
        self._selected = {"results": set(), "fetched": set(), "queue": set()}
        self._signatures.clear()
        self._show_message("Workflow tables reset. Existing logs were retained.")
        self._refresh()

    def _select_available(self, key: str) -> None:
        items = self._items[key]
        try:
            if key == "results":
                maximum = self._read_limit(self.fetch_number, "Fetch number")
                eligible = items
            elif key == "fetched":
                create_limit = self._read_limit(self.create_number, "Create number")
                maximum = max(0, create_limit - len(self._upload_queue))
                eligible = items
            else:
                outcomes = self.controller.status()["upload_outcomes"]
                eligible = [
                    item for item in items
                    if outcomes.get(str(item["code"]), "pending") not in {"created", "skipped"}
                ]
                maximum = self._read_limit(self.create_number, "Create number")
        except ValueError as error:
            self._show_message(str(error))
            return
        self._selected[key] = {
            str(item["code"]) for item in eligible[:maximum]
        }
        self._render_table(key)
        self._update_buttons()

    def _clear_selection(self, key: str) -> None:
        self._selected[key].clear()
        self._render_table(key)
        self._update_buttons()

    def _selected_codes(self, key: str) -> list[str]:
        selected = self._selected[key]
        return [
            str(item["code"])
            for item in self._items[key]
            if str(item["code"]) in selected
        ]

    def _selection_changed(self, key: str) -> None:
        if self._rendering:
            return
        visible_selection = set(self._tables[key].selection())
        visible_items = {
            str(item["code"])
            for item in self._items[key]
            if self._matches_filter(key, item)
        }
        self._selected[key].difference_update(visible_items)
        self._selected[key].update(visible_selection)
        self._update_buttons()

    def _matches_filter(self, key: str, item: dict[str, Any]) -> bool:
        query = self._filters[key].get().strip().casefold()
        searchable = f"{item.get('title', '')} {item.get('code', '')}".casefold()
        return not query or query in searchable

    def _render_table(self, key: str) -> None:
        table = self._tables[key]
        self._rendering = True
        try:
            table.delete(*table.get_children())
            matching = [
                item for item in self._items[key] if self._matches_filter(key, item)
            ]
            for index, item in enumerate(matching):
                code = str(item.get("code") or "")
                values: list[Any] = [
                    str(item.get("title") or "Untitled product"),
                    code,
                    str(item.get("price") or ""),
                    str(item.get("moq") or ""),
                ]
                if key != "results":
                    values.append(
                        f"{item.get('image_count', 0)} / "
                        f"{item.get('specification_count', 0)} / "
                        f"{item.get('variant_count', 0)}"
                    )
                tags = ["even" if index % 2 == 0 else "odd"]
                if key == "queue":
                    outcome = item.get("upload_status", "pending")
                    values.append(self._status_label(str(outcome)))
                    if outcome == "failed":
                        tags.append("failed")
                image = self._thumbnail_cache.get(str(item.get("image") or ""))
                options = {"values": values, "tags": tuple(tags)}
                if image is not None:
                    options["image"] = image
                table.insert("", "end", iid=code, **options)
                if code in self._selected[key]:
                    table.selection_add(code)
                if image is None:
                    self._request_thumbnail(str(item.get("image") or ""))
            self._selection_labels[key].configure(
                text=f"{len(self._items[key])} items · {len(self._selected_codes(key))} selected"
            )
        finally:
            self._rendering = False

    @staticmethod
    def _status_label(status: str) -> str:
        return {
            "created": "Uploaded",
            "skipped": "Skipped · exists",
            "failed": "Failed · retry available",
            "running": "Uploading",
            "pending": "Pending",
        }.get(status, status.title())

    def _request_thumbnail(self, url: str) -> None:
        if not url or url in self._thumbnail_requests or url in self._thumbnail_failures:
            return
        try:
            worker_ui.validate_thumbnail_url(url)
        except ValueError:
            self._thumbnail_failures.add(url)
            return
        self._thumbnail_requests.add(url)

        def fetch() -> None:
            try:
                _content_type, data = worker_ui.fetch_thumbnail(url)
            except (OSError, ValueError):
                self._ui_callbacks.put(lambda: self._thumbnail_failed(url))
            else:
                self._ui_callbacks.put(lambda: self._thumbnail_loaded(url, data))

        if not self._closing:
            self._thumbnail_pool.submit(fetch)

    def _thumbnail_loaded(self, url: str, data: bytes) -> None:
        try:
            with Image.open(io.BytesIO(data)) as source:
                image = source.convert("RGB")
                image.thumbnail(THUMBNAIL_SIZE)
                thumbnail = ImageTk.PhotoImage(image)
        except (OSError, ValueError):
            self._thumbnail_failed(url)
            return
        self._thumbnail_cache[url] = thumbnail
        for key, table in self._tables.items():
            for item in self._items.get(key, []):
                if str(item.get("image") or "") == url:
                    code = str(item.get("code") or "")
                    if code and table.exists(code):
                        table.item(code, image=thumbnail)

    def _thumbnail_failed(self, url: str) -> None:
        self._thumbnail_requests.discard(url)
        self._thumbnail_failures.add(url)

    @staticmethod
    def _is_allowed_image_url(url: str) -> bool:
        try:
            worker_ui.validate_thumbnail_url(url)
        except ValueError:
            return False
        return True

    def _refresh_tables(self) -> None:
        for key in ("results", "fetched", "queue"):
            self._render_table(key)

    def _refresh(self) -> None:
        if self._closing:
            return
        if self._poll_job is not None:
            try:
                self.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
        try:
            while True:
                try:
                    callback = self._ui_callbacks.get_nowait()
                except Empty:
                    break
                try:
                    callback()
                except Exception as error:
                    self._show_message(f"UI callback error: {error}")
            status = self.controller.status()
            state = status["state"]
            progress = status["progress"]
            self._state_text.set(state.replace("_", " ").title())
            self._progress_text.set(str(progress.get("message", "Ready")))
            current = int(progress.get("current", 0) or 0)
            total = int(progress.get("total", 0) or 0)
            self.progress_bar.configure(maximum=max(1, total), value=min(current, max(1, total)))
            percent = int((current / total) * 100) if total else 0
            self._progress_percent.set(f"{percent}%")

            outcomes = status["upload_outcomes"]
            for code, item in self._upload_queue.items():
                item["upload_status"] = outcomes.get(code, item.get("upload_status", "pending"))
            datasets = {
                "results": self.controller.results(),
                "fetched": self.controller.fetched_previews(),
                "queue": list(self._upload_queue.values()),
            }
            for key, items in datasets.items():
                signature = json.dumps(items, sort_keys=True, ensure_ascii=False, default=str)
                if signature != self._signatures.get(key):
                    self._signatures[key] = signature
                    self._items[key] = items
                    valid_codes = {str(item.get("code")) for item in items}
                    self._selected[key].intersection_update(valid_codes)
                    self._render_table(key)

            logs = self.controller.logs_after(self._log_cursor)
            for entry in logs:
                self._append_log(str(entry["line"]))
                self._log_cursor = max(self._log_cursor, int(entry["id"]))

            self._update_summary(status, progress)
            self._update_buttons()
            if (
                state in {"failed", "stopped"}
                and progress.get("phase") == "upload"
                and self._last_state not in {"failed", "stopped"}
            ):
                self._show_message(
                    "Some products did not finish. Failed and pending items remain queued for retry."
                )
            elif state == "failed" and self._last_state != "failed":
                self._show_message(str(progress.get("message", "Operation failed. See activity.")))
            elif state == "completed" and self._last_state != "completed":
                self._show_message("Upload run finished. Review each product outcome in the queue.")
            self._last_state = state
        except Exception as error:
            self._show_message(f"Refresh error: {error}")
        finally:
            if not self._closing:
                try:
                    self._poll_job = self.after(POLL_INTERVAL_MS, self._refresh)
                except tk.TclError:
                    pass

    def _update_summary(
        self, status: dict[str, Any], progress: dict[str, Any]
    ) -> None:
        outcomes = status["upload_outcomes"]
        processed = sum(value in {"created", "skipped", "failed"} for value in outcomes.values())
        processed = max(processed, int(progress.get("current", 0) or 0))
        uploaded = sum(value == "created" for value in outcomes.values())
        failed = sum(value == "failed" for value in outcomes.values())
        self._processed_text.set(str(processed))
        self._uploaded_text.set(str(uploaded))
        self._failed_text.set(str(failed))
        self._queued_text.set(str(len(self._upload_queue)))

    def _update_buttons(self) -> None:
        status = self.controller.status()
        state = status["state"]
        busy = (
            self._searching
            or state in {"searching", "fetching", "running", "stopping"}
        )
        selected_results = self._selected_codes("results")
        selected_fetched = self._selected_codes("fetched")
        selected_queue = self._selected_codes("queue")
        fetch_limit = self._safe_limit(self.fetch_number, 0)
        create_limit = self._safe_limit(self.create_number, 0)
        limits_valid = fetch_limit > 0 and create_limit > 0
        self.fetch_button.configure(
            state="normal"
            if not busy and limits_valid and state == "results" and 0 < len(selected_results) <= fetch_limit
            else "disabled"
        )
        self.search_button.configure(state="disabled" if busy else "normal")
        self.add_queue_button.configure(
            state="normal"
            if (
                not busy
                and limits_valid
                and state == "fetched"
                and selected_fetched
                and len(self._upload_queue) < create_limit
            )
            else "disabled"
        )
        self.remove_queue_button.configure(
            state="normal" if not busy and selected_queue else "disabled"
        )
        if self.clear_queue_button is not None:
            self.clear_queue_button.configure(
                state="normal"
                if not busy and self._upload_queue
                else "disabled"
            )
        processed_selected = any(
            status["upload_outcomes"].get(code) in {"created", "skipped"}
            for code in selected_queue
        )
        self.upload_button.configure(
            state="normal"
            if (
                not busy
                and limits_valid
                and state in {"fetched", "failed", "stopped", "completed"}
                and 0 < len(selected_queue) <= create_limit
                and create_limit <= fetch_limit
                and not processed_selected
            )
            else "disabled"
        )
        retryable = [
            code
            for code in self._upload_queue
            if status["upload_outcomes"].get(code, "pending") not in {"created", "skipped"}
        ]
        self.retry_button.configure(
            state="normal"
            if (
                not busy
                and limits_valid
                and state in {"failed", "stopped"}
                and retryable
                and len(retryable) <= create_limit
            )
            else "disabled"
        )
        self.retry_button.configure(text=f"Retry remaining ({len(retryable)})")
        self.stop_button.configure(state="normal" if state == "running" else "disabled")
        has_tables = any(self._items[key] for key in self._items)
        self.reset_button.configure(state="normal" if not busy and has_tables else "disabled")
        if state == "fetched":
            self.fetch_button.configure(
                state="disabled"
            )

    @staticmethod
    def _safe_limit(variable: tk.IntVar, default: int) -> int:
        try:
            return worker_ui.parse_limit(variable.get(), "Limit", MAX_PRODUCTS)
        except (ValueError, tk.TclError):
            return default

    def _append_log(self, line: str) -> None:
        normalized = line.rstrip()
        tag = (
            "error" if normalized.casefold().startswith(("error:", "failed", "exception"))
            else "warning" if normalized.casefold().startswith("warning:")
            else "success" if normalized.casefold().startswith(("created product:", "sync complete:"))
            else ""
        )
        self.logs.configure(state="normal")
        self.logs.insert("end", normalized + "\n", tag)
        self.logs.configure(state="disabled")
        self.logs.see("end")

    def _clear_visible_logs(self) -> None:
        entries = self.controller.logs_after(self._log_cursor)
        if entries:
            self._log_cursor = max(int(entry["id"]) for entry in entries)
        self.logs.configure(state="normal")
        self.logs.delete("1.0", "end")
        self.logs.configure(state="disabled")
        self._show_message("Cleared visible output only; persistent error logs were retained.")

    def _show_message(self, message: str) -> None:
        self._message_text.set(message)

    def _close(self) -> None:
        self._closing = True
        self._thumbnail_pool.shutdown(wait=False, cancel_futures=True)
        if self.controller.status()["state"] == "running":
            self.controller.stop()
        self.destroy()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Open the Tkinter desktop interface for the CN2BD worker."
    )
    parser.parse_args()
    try:
        window = WorkerDesktopWindow()
    except tk.TclError as error:
        print(f"Could not start desktop UI: {error}")
        return 1
    window.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
