#!/usr/bin/env python3
"""Tkinter desktop interface for selecting, fetching, and uploading products."""

from __future__ import annotations

import argparse
import io
import json
import re
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, SimpleQueue
from typing import Any, Callable

from PIL import Image, ImageTk
import ttkbootstrap as ttk

import field_mapping
import sku_matrix
import worker_ui


DEFAULT_BASE_URL = "https://skybuybd.com"
DEFAULT_UPLOAD_URL = "https://cn2bd.com/owner"
MAX_PRODUCTS = 40
POLL_INTERVAL_MS = 250
POLL_IDLE_MS = 750
MAX_THUMBNAIL_CACHE = 160
THUMBNAIL_SIZE = (52, 52)
MAX_DESKTOP_LOG_LINES = 5000
UI_PREFS_PATH = Path.home() / ".config" / "cn2bd-worker" / "ui_prefs.json"

_THEMES: dict[str, dict[str, str]] = {
    "light": {
        "ttk": "flatly",
        "zebra_even": "#f6f8fb",
        "zebra_odd": "#ffffff",
        "row_fg": "#111827",
        "failed_bg": "#fef2f2",
        "failed_fg": "#991b1b",
        "created_bg": "#ecfdf5",
        "created_fg": "#065f46",
        "skipped_bg": "#f1f5f9",
        "skipped_fg": "#334155",
        "running_bg": "#eff6ff",
        "running_fg": "#1e40af",
        "uploaded_bg": "#f0fdf4",
        "uploaded_fg": "#14532d",
        "log_bg": "#f8fafc",
        "log_fg": "#111827",
        "log_err": "#991b1b",
        "log_warn": "#78350f",
        "log_ok": "#065f46",
        "log_info": "#1e40af",
        "log_skip": "#475569",
        "muted": "#3f4a5a",
        "border": "#d8dee6",
        "hairline": "#d8dee6",
        "input_border": "#8893a2",
        "focus_ring": "#1d4ed8",
        "win_bg": "#f3f5f8",
        "panel_bg": "#ebeff4",
        "card_bg": "#ffffff",
        "btn_bg": "#f1f4f8",
        "btn_fg": "#111827",
        "btn_hover": "#e2e8f0",
        "btn_pressed": "#cbd5e1",
        "sel_bg": "#dbeafe",
        "sel_fg": "#0f172a",
        "heading_bg": "#eef2f6",
        "heading_fg": "#1f2937",
        "disabled_bg": "#e5e9f0",
        "disabled_fg": "#596575",
        "metric_primary": "#1e3a8a",
        "metric_success": "#065f46",
        "metric_secondary": "#334155",
        "metric_danger": "#991b1b",
        "metric_info": "#0c4a6e",
        "badge_idle_bg": "#e5e9f0",
        "badge_idle_fg": "#1f2937",
        "badge_info_bg": "#dbeafe",
        "badge_info_fg": "#1e3a8a",
        "badge_success_bg": "#d1fae5",
        "badge_success_fg": "#064e3b",
        "badge_warning_bg": "#fef3c7",
        "badge_warning_fg": "#78350f",
        "badge_danger_bg": "#fee2e2",
        "badge_danger_fg": "#7f1d1d",
        "brand_bg": "#1e293b",
        "brand_fg": "#f8fafc",
        "danger_out_fg": "#991b1b",
        "danger_out_border": "#b91c1c",
        "danger_out_hover": "#fef2f2",
        "pbar_info": "#0b5f96",
        "pbar_success": "#166534",
        "pbar_warning": "#92400e",
        "pbar_danger": "#9f1239",
        "pbar_trough": "#dce3ec",
    },
    "dark": {
        "ttk": "darkly",
        "zebra_even": "#242931",
        "zebra_odd": "#1f2329",
        "row_fg": "#e6edf3",
        "failed_bg": "#36191b",
        "failed_fg": "#fecaca",
        "created_bg": "#102d22",
        "created_fg": "#a7f3d0",
        "skipped_bg": "#262b33",
        "skipped_fg": "#cbd5e1",
        "running_bg": "#162544",
        "running_fg": "#bfdbfe",
        "uploaded_bg": "#132c1f",
        "uploaded_fg": "#bbf7d0",
        "log_bg": "#0f1115",
        "log_fg": "#e6edf3",
        "log_err": "#fecaca",
        "log_warn": "#fde68a",
        "log_ok": "#a7f3d0",
        "log_info": "#bfdbfe",
        "log_skip": "#cbd5e1",
        "muted": "#a8b3c2",
        "border": "#2e343e",
        "hairline": "#2e343e",
        "input_border": "#667282",
        "focus_ring": "#60a5fa",
        "win_bg": "#121417",
        "panel_bg": "#191c21",
        "card_bg": "#1f2329",
        "btn_bg": "#272c35",
        "btn_fg": "#e6edf3",
        "btn_hover": "#343b46",
        "btn_pressed": "#0c4a6e",
        "sel_bg": "#164e78",
        "sel_fg": "#ffffff",
        "heading_bg": "#262b33",
        "heading_fg": "#f0f4f8",
        "disabled_bg": "#252930",
        "disabled_fg": "#7a8594",
        "metric_primary": "#93c5fd",
        "metric_success": "#6ee7b7",
        "metric_secondary": "#cbd5e1",
        "metric_danger": "#fca5a5",
        "metric_info": "#7dd3fc",
        "badge_idle_bg": "#2c323c",
        "badge_idle_fg": "#e6edf3",
        "badge_info_bg": "#172b4d",
        "badge_info_fg": "#bfdbfe",
        "badge_success_bg": "#0f3326",
        "badge_success_fg": "#a7f3d0",
        "badge_warning_bg": "#3d2808",
        "badge_warning_fg": "#fde68a",
        "badge_danger_bg": "#451418",
        "badge_danger_fg": "#fecaca",
        "brand_bg": "#e6edf3",
        "brand_fg": "#0f172a",
        "danger_out_fg": "#fca5a5",
        "danger_out_border": "#f87171",
        "danger_out_hover": "#36191b",
        "pbar_info": "#60a5fa",
        "pbar_success": "#34d399",
        "pbar_warning": "#fbbf24",
        "pbar_danger": "#fb7185",
        "pbar_trough": "#2c323c",
    },
}


def _load_theme_pref() -> str:
    try:
        data = json.loads(UI_PREFS_PATH.read_text(encoding="utf-8"))
        theme = str(data.get("theme", "light")).casefold()
        return theme if theme in _THEMES else "light"
    except (OSError, json.JSONDecodeError, ValueError):
        return "light"


def _save_theme_pref(theme: str) -> None:
    try:
        UI_PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
        UI_PREFS_PATH.write_text(
            json.dumps({"theme": theme}), encoding="utf-8"
        )
    except OSError:
        pass


# (short_label, stall_hint)
PIPELINE_STEPS: tuple[tuple[str, str], ...] = (
    ("Dup", "waiting for CN2BD /owner/products search response or Livewire table render"),
    ("Shop", "waiting for CN2BD /owner/shops lookup or shop creation submit"),
    ("Cat", "waiting for CN2BD /owner/categories table search or create submit"),
    ("Form", "waiting for /owner/products/create form load or Filament dropdown options"),
    ("Spec", "waiting for CN2BD specifications repeater rows to render"),
    ("Price", "waiting for CN2BD wholesale/bundle price tier repeater rows"),
    ("Var", "waiting for Livewire data.variants bulk $wire.$refresh() (large 200+ variant sets can take 10–30s)"),
    ("Img", "waiting for SkyBuy image download or CN2BD multipart image upload"),
    ("Save", "waiting for TipTap description sync or CN2BD form submit confirmation/redirect"),
)
STEP_COUNT = len(PIPELINE_STEPS)
STALL_THRESHOLDS_SEC: tuple[int, ...] = (15, 35, 65)


def format_duration(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    if secs >= 3600:
        return f"{secs // 3600}:{(secs % 3600) // 60:02d}:{secs % 60:02d}"
    return f"{secs // 60:02d}:{secs % 60:02d}"


def _parse_step_event(message: str) -> tuple[int | None, str | None, str | None]:
    """Return (step_index, sub_task_label, outcome_override) for a log/progress line."""
    low = message.casefold()
    if low.startswith("checking cn2bd sku:"):
        return 0, "Dup check", None
    if "duplicate slug" in low or "duplicate title" in low or "skipping existing product" in low or "skipping duplicate" in low:
        return 0, "Duplicate", "skipped"
    if "cn2bd shop" in low:
        return 1, "Shop", None
    if "cn2bd category" in low:
        return 2, "Category", None
    if low.startswith("creating product:") or "opening the product form" in low:
        return 3, "Form", None
    if "filling specifications" in low or "specification" in low:
        return 4, "Specs", None
    if "bundle price" in low or "wholesale price" in low:
        return 5, "Prices", None
    match_var = re.search(r"sync(?:ing|ed)\s+(\d+)\s+variant", low)
    if match_var:
        return 6, f"Var ({match_var.group(1)})", None
    if "variant" in low:
        return 6, "Variants", None
    match_img = re.search(r"uploaded product image\s+(\d+)\s*/\s*(\d+)", low)
    if match_img:
        return 7, f"Img {match_img.group(1)}/{match_img.group(2)}", None
    match_img_start = re.search(r"uploading product images?\s*\((\d+)", low)
    if match_img_start:
        return 7, f"Img 0/{match_img_start.group(1)}", None
    if "description" in low or "submitt" in low:
        return 8, "Saving", None
    if low.startswith("created product:"):
        return STEP_COUNT - 1, "Saved", "created"
    if low.startswith("product outcome:"):
        if "| failed" in low:
            return None, "Failed", "failed"
        if "| skipped" in low:
            return None, "Skipped", "skipped"
        if "| created" in low:
            return STEP_COUNT - 1, "Saved", "created"
    return None, None, None


def _estimate_product_fraction(message: str) -> float:
    """Estimate 0.0–1.0 progress inside the currently uploading product."""
    low = message.casefold()
    if low.startswith("checking cn2bd sku:"):
        return 0.06
    if "cn2bd shop" in low:
        return 0.14
    if low.startswith("checking cn2bd category:") or "existing cn2bd category" in low or "created cn2bd category" in low:
        return 0.22
    if low.startswith("creating product:") or "opening the product form" in low:
        return 0.30
    if "filling specifications" in low or "specification" in low:
        return 0.36
    if "bundle price" in low or "wholesale price" in low:
        return 0.42
    if "synced " in low and "variant" in low:
        return 0.54
    if "variant" in low:
        return 0.48
    match_img = re.search(r"uploaded product image\s+(\d+)\s*/\s*(\d+)", low)
    if match_img:
        done = int(match_img.group(1))
        total = max(1, int(match_img.group(2)))
        return min(0.88, 0.55 + 0.33 * (done / total))
    if "uploading product image" in low:
        return 0.56
    if "description" in low:
        return 0.92
    if "submitt" in low:
        return 0.96
    if low.startswith("created product:") or "product outcome:" in low:
        return 1.0
    return 0.0


def format_stall_diagnostic(
    state: str,
    step_index: int | None,
    sku: str,
    wait_seconds: float,
    last_line: str,
) -> str:
    """Return a developer-detailed diagnostic explaining where and why work appears stalled."""
    waited = int(round(wait_seconds))
    target = sku or "(current item)"
    if state == "searching":
        return (
            f"[STALL {waited}s] SkyBuy search has not responded for {waited}s — "
            "likely slow HTTP response, rate limit, or network stall. "
            f"Last event: {last_line or 'Searching...'}"
        )
    if state == "fetching":
        return (
            f"[STALL {waited}s] SkyBuy detail fetch has not progressed for {waited}s — "
            "likely waiting on product detail API/CDN timeout. "
            f"Last event: {last_line or 'Fetching...'}"
        )
    if step_index is not None and 0 <= step_index < STEP_COUNT:
        label, hint = PIPELINE_STEPS[step_index]
        return (
            f"[STALL {waited}s] {target} stuck at Step {step_index + 1}/{STEP_COUNT} ({label}) — "
            f"{hint}. Last event: {last_line or 'n/a'}"
        )
    return (
        f"[STALL {waited}s] {target} has emitted no progress for {waited}s — "
        f"waiting on browser/network response. Last event: {last_line or 'n/a'}"
    )


APP_NAME = "Scrapy - the scrapper"
APP_VERSION = "1.0.6"
APP_PUBLISHER = "Fintech Point"
APP_COPYRIGHT = "© 2026 Fintech Point"
APP_RELEASE_DATE = "30 December 2026"
ASSETS_DIR = Path(__file__).resolve().parent / "assets"


class WorkerDesktopWindow(ttk.Window):
    def __init__(self, controller: worker_ui.WorkerController | None = None) -> None:
        self._theme_name = _load_theme_pref()
        super().__init__(
            themename=_THEMES[self._theme_name]["ttk"],
            iconphoto=None,
            className="scrapy",
        )
        self.title(f"{APP_NAME} · v{APP_VERSION}")
        self.geometry("1440x920")
        self.minsize(1080, 720)
        self._app_icon_photo: ImageTk.PhotoImage | None = None
        self._app_icon_photos: list[ImageTk.PhotoImage] = []
        self._logo_mark_photo: ImageTk.PhotoImage | None = None
        try:
            for size in (256, 128, 64, 48, 32, 16):
                sized = ASSETS_DIR / f"icon_{size}.png"
                if sized.exists():
                    with Image.open(sized) as icon_img:
                        self._app_icon_photos.append(ImageTk.PhotoImage(icon_img.convert("RGBA")))
            if not self._app_icon_photos:
                icon_path = ASSETS_DIR / "app_icon.png"
                if icon_path.exists():
                    with Image.open(icon_path) as icon_img:
                        self._app_icon_photos.append(
                            ImageTk.PhotoImage(
                                icon_img.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
                            )
                        )
            if self._app_icon_photos:
                self._app_icon_photo = self._app_icon_photos[0]
                self.iconphoto(True, *self._app_icon_photos)
        except Exception:
            pass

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
        self._thumbnail_cache: OrderedDict[str, ImageTk.PhotoImage] = OrderedDict()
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

        self.sku_mode = tk.StringVar(
            value=self._sku_settings.get("sku_mode", "generate")
        )
        self.sku_shop_code = tk.StringVar(
            value=self._sku_settings["shop_code"]
        )
        self.sku_start_values = {
            key: tk.IntVar(value=value)
            for key, value in self._sku_settings["starts"].items()
        }
        self._sku_start_spinboxes: dict[str, ttk.Spinbox] = {}
        self._matrix_controls: list[Any] = []
        self._matrix_tables: dict[str, ttk.Treeview] = {}
        self._message_text = tk.StringVar(value="Ready")
        self._state_text = tk.StringVar(value="Idle")
        self._progress_text = tk.StringVar(value="Ready")
        self._progress_percent = tk.StringVar(value="0%")
        self._processed_text = tk.StringVar(value="0")
        self._uploaded_text = tk.StringVar(value="0")
        self._skipped_text = tk.StringVar(value="0")
        self._failed_text = tk.StringVar(value="0")
        self._queued_text = tk.StringVar(value="0")
        self._elapsed_text = tk.StringVar(value="")
        self._status_text = tk.StringVar(value="")
        self._hide_uploaded = tk.BooleanVar(value=False)
        self._connection_expanded = tk.BooleanVar(value=True)
        self._sidebar_visible = tk.BooleanVar(value=True)
        self._tips_expanded = tk.BooleanVar(value=False)
        self._sidebar_frame: ttk.Frame | None = None
        self._sidebar_toggle_btn: ttk.Button | None = None
        self._topbar_search_btn: ttk.Button | None = None
        self._tips_toggle_btn: ttk.Button | None = None
        self._tips_body: ttk.Frame | None = None
        self._history_filter = tk.StringVar(value="")
        self._uploaded_history: dict[str, dict[str, Any]] = worker_ui.load_uploaded_history()
        self._history_signature = ""
        self._outcome_signature = ""
        self._page_frames: dict[str, ttk.Frame] = {}
        self._connection_body: ttk.Frame | None = None
        self._connection_toggle_btn: ttk.Button | None = None
        self._outcome_table: ttk.Treeview | None = None
        self._history_table: ttk.Treeview | None = None
        self._history_count_label: ttk.Label | None = None
        self._run_started_at: float | None = None
        self._sub_progress_text = tk.StringVar(value="Idle")
        self._sub_progress_percent = tk.StringVar(value="0%")
        self._sub_step_label = tk.StringVar(value=f"Step 0/{STEP_COUNT}")
        self._sub_task_text = tk.StringVar(value="Idle")
        self._eta_text = tk.StringVar(value="ETA --:--")
        self._cube_states: list[str] = ["pending"] * STEP_COUNT
        self._step_cube_canvas: tk.Canvas | None = None
        self._current_product_fraction = 0.0
        self._current_product_has_warning = False
        self._current_step_index: int | None = None
        self._current_step_started_at: float = time.monotonic()
        self._current_sku = ""
        self._last_activity_at: float = time.monotonic()
        self._last_verbose_line = ""
        self._stall_warned_level = 0
        self._last_progress_message = ""
        self._log_line_count = 0
        self._theme_button: ttk.Button | None = None
        self.sub_progress_bar: ttk.Progressbar | None = None
        self._init_field_mapping_state()

        self._configure_theme()
        self._build_shell()
        self._apply_theme_colors()
        self._display_sku_settings()
        self._display_field_mapping()
        self._load_env_config(show_message=False)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._poll_job = self.after(POLL_INTERVAL_MS, self._refresh)

    def _configure_theme(self) -> None:
        self.style.master = self
        p = _THEMES[self._theme_name]
        hair = p["hairline"]
        in_border = p["input_border"]
        focus = p["focus_ring"]
        disabled_bg = p["disabled_bg"]
        disabled_fg = p["disabled_fg"]
        try:
            self.configure(background=p["win_bg"])
        except tk.TclError:
            pass

        # Tonal frame hierarchy: NO nested solid borders.
        self.style.configure("TFrame", background=p["win_bg"], borderwidth=0, relief="flat")
        self.style.configure(
            "Surface.TFrame",
            background=p["panel_bg"],
            borderwidth=1,
            relief="solid",
            bordercolor=hair,
            lightcolor=hair,
            darkcolor=hair,
        )
        self.style.configure(
            "SurfaceInner.TFrame",
            background=p["panel_bg"],
            borderwidth=0,
            relief="flat",
        )
        self.style.configure(
            "Card.TFrame",
            background=p["card_bg"],
            borderwidth=1,
            relief="solid",
            bordercolor=hair,
            lightcolor=hair,
            darkcolor=hair,
        )
        self.style.configure(
            "CardInner.TFrame",
            background=p["card_bg"],
            borderwidth=0,
            relief="flat",
        )
        self.style.configure(
            "CardTab.TFrame",
            background=p["card_bg"],
            borderwidth=0,
            relief="flat",
        )
        self.style.configure("HairDivider.TFrame", background=hair, borderwidth=0, relief="flat")

        # Labels matched to their parent surface (zero mismatched patches).
        self.style.configure("TLabel", background=p["win_bg"], foreground=p["row_fg"])
        self.style.configure("AppTitle.TLabel", font=("TkDefaultFont", 14, "bold"), background=p["win_bg"], foreground=p["row_fg"])
        self.style.configure("SectionTitle.TLabel", font=("TkDefaultFont", 11, "bold"), background=p["win_bg"], foreground=p["row_fg"])
        self.style.configure("Muted.TLabel", background=p["win_bg"], foreground=p["muted"], font=("TkDefaultFont", 9))

        self.style.configure("Surface.TLabel", background=p["panel_bg"], foreground=p["row_fg"])
        self.style.configure("SurfaceMuted.TLabel", background=p["panel_bg"], foreground=p["muted"], font=("TkDefaultFont", 9))
        self.style.configure("SurfaceMicro.TLabel", background=p["panel_bg"], foreground=p["muted"], font=("TkDefaultFont", 8, "bold"))

        self.style.configure("Card.TLabel", background=p["card_bg"], foreground=p["row_fg"])
        self.style.configure("CardBold.TLabel", background=p["card_bg"], foreground=p["row_fg"], font=("TkDefaultFont", 9, "bold"))
        self.style.configure("CardTitle.TLabel", background=p["card_bg"], foreground=p["row_fg"], font=("TkDefaultFont", 11, "bold"))
        self.style.configure("CardMuted.TLabel", background=p["card_bg"], foreground=p["muted"], font=("TkDefaultFont", 9))
        self.style.configure("CardMicro.TLabel", background=p["card_bg"], foreground=p["muted"], font=("TkDefaultFont", 8, "bold"))

        # Brand & semantic state badges (AAA >= 7:1 contrast in Light & Dark).
        self.style.configure(
            "BrandBadge.TLabel",
            background=p["brand_bg"],
            foreground=p["brand_fg"],
            font=("TkDefaultFont", 8, "bold"),
            padding=(8, 3),
        )
        for badge_key, bg_key, fg_key in (
            ("BadgeIdle.TLabel", "badge_idle_bg", "badge_idle_fg"),
            ("BadgeInfo.TLabel", "badge_info_bg", "badge_info_fg"),
            ("BadgeSuccess.TLabel", "badge_success_bg", "badge_success_fg"),
            ("BadgeWarning.TLabel", "badge_warning_bg", "badge_warning_fg"),
            ("BadgeDanger.TLabel", "badge_danger_bg", "badge_danger_fg"),
        ):
            self.style.configure(
                badge_key,
                background=p[bg_key],
                foreground=p[fg_key],
                font=("TkDefaultFont", 9, "bold"),
                padding=(10, 4),
            )

        # Summary KPI metric values on card_bg (AAA >= 7:1).
        for m_style, color_key in (
            ("MetricPrimary.TLabel", "metric_primary"),
            ("MetricSuccess.TLabel", "metric_success"),
            ("MetricSecondary.TLabel", "metric_secondary"),
            ("MetricDanger.TLabel", "metric_danger"),
            ("MetricInfo.TLabel", "metric_info"),
        ):
            self.style.configure(
                m_style,
                font=("TkDefaultFont", 16, "bold"),
                background=p["card_bg"],
                foreground=p[color_key],
            )

        # Checkbutton / Radiobutton with visible focus ring & accessible border.
        for base in ("TCheckbutton", "TRadiobutton"):
            self.style.configure(
                base,
                background=p["win_bg"],
                foreground=p["row_fg"],
                focuscolor=focus,
                indicatorbackground=p["card_bg"],
                indicatorforeground=focus,
                upperbordercolor=in_border,
                lowerbordercolor=in_border,
                padding=(4, 4),
            )
            self.style.map(
                base,
                background=[("active", p["win_bg"])],
                indicatorbackground=[("selected", p["sel_bg"]), ("disabled", disabled_bg)],
                upperbordercolor=[("focus", focus), ("active", p["row_fg"])],
                lowerbordercolor=[("focus", focus), ("active", p["row_fg"])],
            )
            card_variant = f"Card.{base}"
            self.style.configure(
                card_variant,
                background=p["card_bg"],
                foreground=p["row_fg"],
                focuscolor=focus,
                indicatorbackground=p["card_bg"],
                indicatorforeground=focus,
                upperbordercolor=in_border,
                lowerbordercolor=in_border,
                padding=(4, 4),
            )
            self.style.map(
                card_variant,
                background=[("active", p["card_bg"])],
                indicatorbackground=[("selected", p["sel_bg"]), ("disabled", disabled_bg)],
                upperbordercolor=[("focus", focus), ("active", p["row_fg"])],
                lowerbordercolor=[("focus", focus), ("active", p["row_fg"])],
            )

        # Flat hairline Labelframes (zero harsh bevels).
        for lf_style, bg_key in (("TLabelframe", "win_bg"), ("Card.TLabelframe", "card_bg")):
            self.style.configure(
                lf_style,
                background=p[bg_key],
                borderwidth=1,
                relief="solid",
                bordercolor=hair,
                lightcolor=hair,
                darkcolor=hair,
            )
            self.style.configure(
                f"{lf_style}.Label",
                font=("TkDefaultFont", 8, "bold"),
                background=p[bg_key],
                foreground=p["muted"],
                padding=(4, 0),
            )

        # Tables: clean hairline outer border, flat bevel-free headings, focus ring.
        for tv_style, row_h, hpad in (("Treeview", 60, (8, 7)), ("Compact.Treeview", 30, (8, 6))):
            self.style.configure(
                tv_style,
                rowheight=row_h,
                font=("TkDefaultFont", 9),
                background=p["card_bg"],
                fieldbackground=p["card_bg"],
                foreground=p["row_fg"],
                bordercolor=hair,
                lightcolor=hair,
                darkcolor=hair,
                borderwidth=1,
                relief="solid",
            )
            self.style.map(
                tv_style,
                background=[("selected", p["sel_bg"])],
                foreground=[("selected", p["sel_fg"])],
                bordercolor=[("focus", focus)],
                lightcolor=[("focus", focus)],
                darkcolor=[("focus", focus)],
            )
            self.style.configure(
                f"{tv_style}.Heading",
                font=("TkDefaultFont", 9, "bold"),
                padding=hpad,
                background=p["heading_bg"],
                foreground=p["heading_fg"],
                bordercolor=hair,
                lightcolor=p["heading_bg"],
                darkcolor=hair,
                relief="flat",
                borderwidth=0,
            )
            self.style.map(
                f"{tv_style}.Heading",
                background=[("active", p["btn_hover"])],
                foreground=[("active", p["row_fg"])],
            )

        # Notebook & tabs: seamless card sheet, crisp active indicator, focus ring.
        self.style.configure(
            "TNotebook",
            background=p["win_bg"],
            bordercolor=hair,
            lightcolor=hair,
            darkcolor=hair,
            borderwidth=0,
            tabmargins=(0, 0, 0, 0),
        )
        self.style.configure(
            "TNotebook.Tab",
            padding=(14, 7),
            font=("TkDefaultFont", 9, "bold"),
            background=p["panel_bg"],
            foreground=p["muted"],
            bordercolor=hair,
            lightcolor=hair,
            darkcolor=hair,
            focuscolor=focus,
            borderwidth=1,
        )
        self.style.map(
            "TNotebook.Tab",
            background=[("selected", p["card_bg"]), ("active", p["btn_hover"])],
            foreground=[("selected", p["row_fg"]), ("active", p["row_fg"])],
            lightcolor=[("selected", p["card_bg"]), ("focus", focus)],
            bordercolor=[("selected", hair), ("focus", focus)],
            darkcolor=[("selected", p["card_bg"]), ("focus", focus)],
        )

        # Inputs: WCAG 1.4.11 >= 3:1 control border + crisp focus ring.
        for inp_style in ("TEntry", "TSpinbox", "TCombobox"):
            self.style.configure(
                inp_style,
                fieldbackground=p["card_bg"],
                background=p["card_bg"],
                foreground=p["row_fg"],
                bordercolor=in_border,
                lightcolor=p["card_bg"],
                darkcolor=in_border,
                insertcolor=p["row_fg"],
                arrowcolor=p["muted"],
                padding=(7, 4),
            )
            self.style.map(
                inp_style,
                bordercolor=[("focus", focus), ("disabled", hair), ("active", p["row_fg"])],
                lightcolor=[("focus", focus)],
                darkcolor=[("focus", focus)],
                fieldbackground=[("readonly", p["card_bg"]), ("disabled", p["panel_bg"])],
                background=[("readonly", p["btn_bg"]), ("active", p["btn_hover"]), ("disabled", p["panel_bg"])],
                foreground=[("readonly", p["row_fg"]), ("disabled", p["muted"])],
                selectbackground=[("readonly", p["card_bg"])],
                selectforeground=[("readonly", p["row_fg"])],
            )
        try:
            self.option_add("*TCombobox*Listbox.background", p["card_bg"])
            self.option_add("*TCombobox*Listbox.foreground", p["row_fg"])
            self.option_add("*TCombobox*Listbox.selectBackground", p["sel_bg"])
            self.option_add("*TCombobox*Listbox.selectForeground", p["sel_fg"])
            self.option_add("*TCombobox*Listbox.highlightThickness", 0)
        except tk.TclError:
            pass
        self.style.configure(
            "Invalid.TSpinbox",
            fieldbackground=p["failed_bg"],
            foreground=p["failed_fg"],
            bordercolor=p["metric_danger"],
            lightcolor=p["metric_danger"],
            darkcolor=p["metric_danger"],
            arrowcolor=p["failed_fg"],
            padding=(7, 4),
        )

        # Subtle flat hairline Scrollbars.
        for sb_style in ("Vertical.TScrollbar", "Horizontal.TScrollbar", "round.Vertical.TScrollbar", "round.Horizontal.TScrollbar"):
            try:
                self.style.configure(
                    sb_style,
                    background=hair,
                    troughcolor=p["card_bg"],
                    bordercolor=p["card_bg"],
                    lightcolor=hair,
                    darkcolor=hair,
                    arrowcolor=p["muted"],
                    relief="flat",
                )
                self.style.map(
                    sb_style,
                    background=[("active", in_border), ("pressed", p["muted"])],
                )
            except tk.TclError:
                pass

        # Progressbars: flat clean trough, WCAG high-contrast semantic fills.
        for bar_key, color_key in (
            ("info", "pbar_info"),
            ("success", "pbar_success"),
            ("warning", "pbar_warning"),
            ("danger", "pbar_danger"),
        ):
            self.style.configure(
                f"{bar_key}.Horizontal.TProgressbar",
                background=p[color_key],
                troughcolor=p["pbar_trough"],
                bordercolor=p["pbar_trough"],
                lightcolor=p[color_key],
                darkcolor=p[color_key],
                thickness=8,
            )

        # Subtle secondary buttons (flat 1px control border, crisp focus ring).
        self.style.configure(
            "Subtle.TButton",
            background=p["btn_bg"],
            foreground=p["btn_fg"],
            borderwidth=1,
            relief="solid",
            bordercolor=in_border,
            lightcolor=p["btn_bg"],
            darkcolor=p["btn_bg"],
            focuscolor=focus,
            padding=(10, 5),
            font=("TkDefaultFont", 9),
        )
        self.style.map(
            "Subtle.TButton",
            background=[
                ("disabled", disabled_bg),
                ("pressed", p["btn_pressed"]),
                ("active", p["btn_hover"]),
            ],
            foreground=[
                ("disabled", disabled_fg),
                ("pressed", "#ffffff" if self._theme_name == "dark" else p["btn_fg"]),
                ("active", p["btn_fg"]),
            ],
            bordercolor=[
                ("disabled", hair),
                ("focus", focus),
                ("active", in_border),
            ],
            lightcolor=[("focus", focus)],
            darkcolor=[("focus", focus)],
        )

        # Danger outline button (AAA >= 7:1 text, theme-aligned border).
        self.style.configure(
            "DangerOutline.TButton",
            background=p["card_bg"],
            foreground=p["danger_out_fg"],
            borderwidth=1,
            relief="solid",
            bordercolor=p["danger_out_border"],
            lightcolor=p["card_bg"],
            darkcolor=p["card_bg"],
            focuscolor=focus,
            padding=(10, 5),
            font=("TkDefaultFont", 9),
        )
        self.style.map(
            "DangerOutline.TButton",
            background=[
                ("disabled", disabled_bg),
                ("pressed", p["danger_out_hover"]),
                ("active", p["danger_out_hover"]),
            ],
            foreground=[
                ("disabled", disabled_fg),
                ("active", p["danger_out_fg"]),
            ],
            bordercolor=[
                ("disabled", hair),
                ("focus", focus),
                ("active", p["danger_out_border"]),
            ],
            lightcolor=[("focus", focus)],
            darkcolor=[("focus", focus)],
        )

        # Sidebar navigation (flat Linear/VS Code style).
        self.style.configure(
            "Nav.TButton",
            background=p["panel_bg"],
            foreground=p["row_fg"],
            borderwidth=0,
            relief="flat",
            focuscolor=focus,
            anchor="w",
            padding=(12, 7),
            font=("TkDefaultFont", 9),
        )
        self.style.map(
            "Nav.TButton",
            background=[("active", p["btn_hover"]), ("pressed", p["btn_pressed"])],
            foreground=[("active", p["row_fg"])],
        )
        self.style.configure(
            "NavActive.TButton",
            background=p["sel_bg"],
            foreground=p["sel_fg"],
            borderwidth=1,
            relief="solid",
            bordercolor=focus,
            lightcolor=p["sel_bg"],
            darkcolor=p["sel_bg"],
            focuscolor=focus,
            anchor="w",
            padding=(11, 6),
            font=("TkDefaultFont", 9, "bold"),
        )
        self.style.map(
            "NavActive.TButton",
            background=[("active", p["sel_bg"])],
            foreground=[("active", p["sel_fg"])],
        )

        # Step action buttons: ALL normal/hover/pressed states >= 7.0:1 AAA with #ffffff.
        for style_name, bg, hover, pressed in (
            ("StepSearch.TButton", "#09568a", "#08446e", "#053252"),
            ("StepFetch.TButton", "#334155", "#1e293b", "#0f172a"),
            ("StepQueue.TButton", "#115e59", "#134e4a", "#0d3b38"),
            ("StepUpload.TButton", "#166534", "#14532d", "#0f3f22"),
            ("StepRetry.TButton", "#92400e", "#78350f", "#5e2809"),
            ("StepStop.TButton", "#9f1239", "#881337", "#6b0e2a"),
        ):
            self.style.configure(
                style_name,
                background=bg,
                foreground="#ffffff",
                borderwidth=1,
                relief="solid",
                bordercolor=bg,
                lightcolor=bg,
                darkcolor=bg,
                focuscolor="#ffffff",
                padding=(11, 6),
                font=("TkDefaultFont", 9, "bold"),
            )
            self.style.map(
                style_name,
                background=[
                    ("disabled", disabled_bg),
                    ("pressed", pressed),
                    ("active", hover),
                ],
                foreground=[
                    ("disabled", disabled_fg),
                    ("pressed", "#ffffff"),
                    ("active", "#ffffff"),
                ],
                bordercolor=[
                    ("disabled", hair),
                    ("focus", focus),
                    ("pressed", pressed),
                    ("active", hover),
                ],
                lightcolor=[("disabled", disabled_bg), ("focus", focus), ("active", hover)],
                darkcolor=[("disabled", disabled_bg), ("focus", focus), ("active", hover)],
            )

    def _apply_theme_colors(self) -> None:
        p = _THEMES[self._theme_name]
        all_trees = (
            list(self._tables.values())
            + list(self._matrix_tables.values())
            + ([self._outcome_table] if self._outcome_table is not None else [])
            + ([self._history_table] if self._history_table is not None else [])
            + ([self._mapping_table] if getattr(self, "_mapping_table", None) is not None else [])
        )
        for tree in all_trees:
            try:
                tree.tag_configure("even", background=p["zebra_even"], foreground=p["row_fg"])
                tree.tag_configure("odd", background=p["zebra_odd"], foreground=p["row_fg"])
                tree.tag_configure("failed", foreground=p["failed_fg"], background=p["failed_bg"])
                tree.tag_configure("created", foreground=p["created_fg"], background=p["created_bg"])
                tree.tag_configure("skipped", foreground=p["skipped_fg"], background=p["skipped_bg"])
                tree.tag_configure("running", foreground=p["running_fg"], background=p["running_bg"])
                tree.tag_configure("uploaded_before", foreground=p["uploaded_fg"], background=p["uploaded_bg"])
            except tk.TclError:
                pass
        if hasattr(self, "logs"):
            try:
                self.logs.configure(
                    background=p["log_bg"],
                    foreground=p["log_fg"],
                    insertbackground=p["log_fg"],
                    selectbackground=p["sel_bg"],
                    selectforeground=p["sel_fg"],
                    highlightbackground=p["hairline"],
                    highlightcolor=p["focus_ring"],
                )
                self.logs.tag_configure("error", foreground=p["log_err"])
                self.logs.tag_configure("warning", foreground=p["log_warn"])
                self.logs.tag_configure("success", foreground=p["log_ok"])
                self.logs.tag_configure("info", foreground=p["log_info"])
                self.logs.tag_configure("skipped", foreground=p["log_skip"])
            except tk.TclError:
                pass
        if self._theme_button is not None:
            self._theme_button.configure(
                text="☀ Light" if self._theme_name == "dark" else "🌙 Dark"
            )
        self._draw_step_cubes()
        self._style_mapping_widgets()

    def _draw_step_cubes(self) -> None:
        canvas = getattr(self, "_step_cube_canvas", None)
        if canvas is None:
            return
        p = _THEMES[self._theme_name]
        if self._theme_name == "dark":
            palette = {
                "pending": (p["pbar_trough"], p["input_border"]),
                "running": (p["pbar_info"], "#93c5fd"),
                "success": (p["pbar_success"], "#6ee7b7"),
                "warning": (p["pbar_warning"], "#fde68a"),
                "failed": (p["pbar_danger"], "#fca5a5"),
                "skipped": ("#94a3b8", "#cbd5e1"),
            }
        else:
            palette = {
                "pending": (p["pbar_trough"], p["input_border"]),
                "running": (p["pbar_info"], "#08446e"),
                "success": (p["pbar_success"], "#0f3f22"),
                "warning": (p["pbar_warning"], "#5e2809"),
                "failed": (p["pbar_danger"], "#6b0e2a"),
                "skipped": ("#475569", "#334155"),
            }
        try:
            canvas.configure(background=p["panel_bg"])
            canvas.delete("all")
            for idx, state in enumerate(getattr(self, "_cube_states", ())):
                fill, outline = palette.get(state, palette["pending"])
                x0 = 2 + idx * 17
                canvas.create_rectangle(x0, 2, x0 + 13, 15, fill=fill, outline=outline, width=1)
        except tk.TclError:
            pass

    def _toggle_theme(self) -> None:
        self._theme_name = "light" if self._theme_name == "dark" else "dark"
        _save_theme_pref(self._theme_name)
        try:
            self.style.theme_use(_THEMES[self._theme_name]["ttk"])
        except tk.TclError:
            pass
        self._configure_theme()
        self._apply_theme_colors()
        self._refresh_tables()
        self._render_history_table()
        self._outcome_signature = ""
        self._render_outcomes_table(self.controller.status())
        self._show_message(f"Switched to {self._theme_name.title()} mode.")

    def _build_shell(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Row 0: Slim VS Code-style Top Bar with Command/Search input
        header = ttk.Frame(self, padding=(10, 5, 12, 5), style="Surface.TFrame")
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(1, weight=1)

        branding = ttk.Frame(header, style="SurfaceInner.TFrame")
        branding.grid(row=0, column=0, sticky="w")
        self._sidebar_toggle_btn = ttk.Button(
            branding,
            text="☰",
            style="Subtle.TButton",
            width=3,
            command=self._toggle_sidebar,
        )
        self._sidebar_toggle_btn.pack(side="left", padx=(0, 8))
        try:
            mark_path = ASSETS_DIR / "logo_mark.png"
            if mark_path.exists():
                with Image.open(mark_path) as mark_img:
                    self._logo_mark_photo = ImageTk.PhotoImage(
                        mark_img.convert("RGBA").resize((24, 24), Image.Resampling.LANCZOS)
                    )
                ttk.Label(branding, image=self._logo_mark_photo, style="Surface.TLabel").pack(side="left", padx=(0, 6))
        except Exception:
            pass
        ttk.Label(
            branding, text=f"v{APP_VERSION}", style="BrandBadge.TLabel"
        ).pack(side="left", padx=(0, 6))
        ttk.Label(
            branding, text=APP_NAME, style="Surface.TLabel", font=("TkDefaultFont", 11, "bold")
        ).pack(side="left")

        cmd_wrap = ttk.Frame(header, style="SurfaceInner.TFrame")
        cmd_wrap.grid(row=0, column=1, sticky="ew", padx=18)
        cmd_wrap.grid_columnconfigure(0, weight=1)
        cmd_inner = ttk.Frame(cmd_wrap, style="SurfaceInner.TFrame")
        cmd_inner.grid(row=0, column=0)
        ttk.Label(cmd_inner, text="⌕", style="SurfaceMuted.TLabel").pack(side="left", padx=(0, 5))
        kw_entry = ttk.Entry(cmd_inner, textvariable=self.keyword, width=32)
        kw_entry.pack(side="left", padx=(0, 6))
        kw_entry.bind("<Return>", lambda _event: self._search())
        self._topbar_search_btn = ttk.Button(
            cmd_inner, text="Search", style="StepSearch.TButton", command=self._search
        )
        self._topbar_search_btn.pack(side="left")

        right_badges = ttk.Frame(header, style="SurfaceInner.TFrame")
        right_badges.grid(row=0, column=2, sticky="e")
        ttk.Label(
            right_badges, textvariable=self._elapsed_text, style="SurfaceMuted.TLabel"
        ).pack(side="left", padx=(0, 8))
        self._theme_button = ttk.Button(
            right_badges,
            text="☀ Light" if self._theme_name == "dark" else "🌙 Dark",
            style="Subtle.TButton",
            command=self._toggle_theme,
        )
        self._theme_button.pack(side="left", padx=(0, 8))
        self.state_badge = ttk.Label(
            right_badges, textvariable=self._state_text, style="BadgeIdle.TLabel",
        )
        self.state_badge.pack(side="left")

        self._build_main_area()
        self._build_status_panel()

    def _toggle_sidebar(self) -> None:
        if self._sidebar_frame is None:
            return
        opened = not self._sidebar_visible.get()
        self._sidebar_visible.set(opened)
        if opened:
            self._sidebar_frame.grid(row=0, column=0, sticky="nsw", padx=(0, 8))
        else:
            self._sidebar_frame.grid_remove()

    def _build_connection_drawer(self, sidebar: ttk.Frame) -> None:
        self._connection_toggle_btn = ttk.Button(
            sidebar,
            text="▾  CONNECTION",
            style="Nav.TButton",
            command=self._toggle_connection_panel,
        )
        self._connection_toggle_btn.pack(fill="x", pady=(2, 2))

        body = ttk.Frame(sidebar, padding=(6, 4, 6, 6), style="SurfaceInner.TFrame")
        body.pack(fill="x")
        body.grid_columnconfigure(0, weight=1)
        self._entry_field(body, "Source URL", self.base_url, 0, 0)
        self._entry_field(body, "Destination URL", self.upload_url, 1, 0)
        self._entry_field(body, "Email", self.username, 2, 0)
        self._entry_field(body, "Password", self.password, 3, 0, show="•")

        btn_row = ttk.Frame(body, style="SurfaceInner.TFrame")
        btn_row.grid(row=4, column=0, sticky="ew", pady=(6, 0), padx=4)
        btn_row.grid_columnconfigure(0, weight=1)
        btn_row.grid_columnconfigure(1, weight=1)
        ttk.Button(
            btn_row,
            text="Load saved",
            style="Subtle.TButton",
            command=lambda: self._load_env_config(show_message=True),
        ).grid(row=0, column=0, sticky="ew", padx=(0, 3))
        ttk.Button(
            btn_row,
            text="Save settings",
            style="StepSearch.TButton",
            command=self._save_env_config,
        ).grid(row=0, column=1, sticky="ew", padx=(3, 0))
        self._connection_body = body

    def _toggle_connection_panel(self) -> None:
        if self._connection_body is None or self._connection_toggle_btn is None:
            return
        expanded = not self._connection_expanded.get()
        self._connection_expanded.set(expanded)
        if expanded:
            self._connection_body.pack(fill="x", after=self._connection_toggle_btn)
            self._connection_toggle_btn.configure(text="▾  CONNECTION")
        else:
            self._connection_body.pack_forget()
            self._connection_toggle_btn.configure(text="▸  CONNECTION")

    def _toggle_tips_drawer(self) -> None:
        if self._tips_body is None or self._tips_toggle_btn is None:
            return
        expanded = not self._tips_expanded.get()
        self._tips_expanded.set(expanded)
        if expanded:
            self._tips_body.pack(fill="x", after=self._tips_toggle_btn)
            self._tips_toggle_btn.configure(text="▾  TIPS")
        else:
            self._tips_body.pack_forget()
            self._tips_toggle_btn.configure(text="▸  TIPS")

    def _load_env_config(self, show_message: bool = True) -> None:
        try:
            config = worker_ui.load_env_config()
        except (OSError, ValueError) as error:
            if show_message:
                self._show_message(f"Could not load saved settings: {error}")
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
                self._show_message("Loaded saved connection settings.")
            else:
                self._show_message("No saved connection settings found; fields cleared.")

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
            self._show_message(f"Could not save connection settings: {error}")
            return
        self._show_message("Connection settings saved.")

    @staticmethod
    def _entry_field(
        parent: ttk.Frame | ttk.Labelframe,
        label: str,
        variable: tk.StringVar,
        row: int,
        column: int,
        show: str | None = None,
    ) -> ttk.Entry:
        cell = ttk.Frame(parent, style="SurfaceInner.TFrame")
        cell.grid(row=row, column=column, sticky="ew", padx=4)
        cell.grid_columnconfigure(0, weight=1)
        ttk.Label(cell, text=label, style="SurfaceMuted.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 2)
        )
        entry = ttk.Entry(cell, textvariable=variable, show=show)
        entry.grid(row=1, column=0, sticky="ew")
        return entry

    def _build_action_bar(self, parent: ttk.Frame | None = None) -> None:
        host = parent if parent is not None else self
        bar = ttk.Frame(host, padding=(0, 0, 0, 6))
        bar.grid(row=0, column=0, sticky="ew")
        for column, weight in enumerate((1, 1, 2, 1)):
            bar.grid_columnconfigure(column, weight=weight)

        search_group = ttk.Labelframe(bar, text="  1 · Find & fetch  ", padding=6)
        search_group.grid(row=0, column=0, sticky="ew", padx=(0, 5))
        self.search_button = ttk.Button(
            search_group, text="⌕  Search SkyBuy", style="StepSearch.TButton",
            command=self._search,
        )
        self.search_button.pack(side="left", padx=(0, 5))
        self.fetch_button = ttk.Button(
            search_group, text="↓  Fetch selected", style="StepFetch.TButton",
            command=self._fetch_selected,
        )
        self.fetch_button.pack(side="left")

        review_group = ttk.Labelframe(bar, text="  2 · Review & queue  ", padding=6)
        review_group.grid(row=0, column=1, sticky="ew", padx=5)
        self.add_queue_button = ttk.Button(
            review_group, text="+  Add to queue", style="StepQueue.TButton",
            command=self._add_selected_to_queue,
        )
        self.add_queue_button.pack(side="left")
        self.remove_queue_button = ttk.Button(
            review_group, text="−  Remove selected", style="Subtle.TButton",
            command=self._remove_selected_from_queue,
        )
        self.remove_queue_button.pack(side="left", padx=(5, 0))

        upload_group = ttk.Labelframe(bar, text="  3 · Publish to CN2BD  ", padding=6)
        upload_group.grid(row=0, column=2, sticky="ew", padx=5)
        self.upload_button = ttk.Button(
            upload_group, text="▲  Upload selected", style="StepUpload.TButton",
            command=self._upload_selected,
        )
        self.upload_button.pack(side="left", padx=(0, 5))
        self.retry_button = ttk.Button(
            upload_group, text="↻  Retry remaining", style="StepRetry.TButton",
            command=self._retry_failed,
        )
        self.retry_button.pack(side="left", padx=(0, 5))
        self.stop_button = ttk.Button(
            upload_group, text="■  Cancel after current", style="StepStop.TButton",
            command=self._stop_upload,
        )
        self.stop_button.pack(side="left")

        general_group = ttk.Labelframe(bar, text="  Run controls  ", padding=6)
        general_group.grid(row=0, column=3, sticky="ew", padx=(5, 0))
        self.reset_button = ttk.Button(
            general_group, text="Reset tables", style="Subtle.TButton",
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
        shell = ttk.Frame(self, padding=(8, 6, 10, 6))
        shell.grid(row=1, column=0, sticky="nsew")
        shell.grid_rowconfigure(0, weight=1)
        shell.grid_columnconfigure(1, weight=1)

        sidebar = ttk.Frame(shell, padding=(6, 8), style="Surface.TFrame")
        sidebar.grid(row=0, column=0, sticky="nsw", padx=(0, 8))
        sidebar.configure(width=232)
        sidebar.grid_propagate(False)
        self._sidebar_frame = sidebar

        ttk.Label(
            sidebar, text="▾  WORKSPACE", style="SurfaceMicro.TLabel"
        ).pack(anchor="w", padx=8, pady=(0, 6))
        self.nav_buttons: dict[str, ttk.Button] = {}
        for page, title, icon in (
            ("workflow", "Workflow", "⇄"),
            ("mapping", "Field mapping", "⊞"),
            ("settings", "Settings", "⚙"),
            ("activity", "Activity & errors", "≡"),
        ):
            button = ttk.Button(
                sidebar,
                text=f"{icon}   {title}",
                style="NavActive.TButton" if page == "workflow" else "Nav.TButton",
                command=lambda selected=page: self._show_page(selected),
            )
            button.pack(fill="x", pady=1)
            self.nav_buttons[page] = button

        ttk.Frame(sidebar, height=1, style="HairDivider.TFrame").pack(fill="x", pady=8)
        self._build_connection_drawer(sidebar)

        ttk.Frame(sidebar, height=1, style="HairDivider.TFrame").pack(fill="x", pady=8)
        self._tips_toggle_btn = ttk.Button(
            sidebar, text="▸  TIPS", style="Nav.TButton", command=self._toggle_tips_drawer
        )
        self._tips_toggle_btn.pack(fill="x")
        tips_body = ttk.Frame(sidebar, style="SurfaceInner.TFrame", padding=(8, 4))
        ttk.Label(
            tips_body,
            text="Failed items stay queued. Cancel stops safely after the current product. Use Field mapping to link custom sites.",
            wraplength=200,
            justify="left",
            style="SurfaceMuted.TLabel",
        ).pack(anchor="w")
        self._tips_body = tips_body

        work_area = ttk.Frame(shell)
        work_area.grid(row=0, column=1, sticky="nsew")
        work_area.grid_rowconfigure(1, weight=1)
        work_area.grid_columnconfigure(0, weight=1)
        self._build_action_bar(work_area)

        self.content = ttk.Frame(work_area)
        self.content.grid(row=1, column=0, sticky="nsew")
        self.content.grid_rowconfigure(0, weight=1)
        self.content.grid_columnconfigure(0, weight=1)

        workflow = ttk.Frame(self.content)
        mapping = ttk.Frame(self.content)
        settings = ttk.Frame(self.content)
        activity = ttk.Frame(self.content)
        for frame in (workflow, mapping, settings, activity):
            frame.grid(row=0, column=0, sticky="nsew")
        self._page_frames = {
            "workflow": workflow,
            "mapping": mapping,
            "settings": settings,
            "activity": activity,
        }
        self._build_workflow_page(workflow)
        self._build_mapping_page(mapping)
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
            tab = ttk.Frame(notebook, padding=10, style="CardTab.TFrame")
            notebook.add(tab, text=title)
            self._build_table_page(tab, key)

        history_tab = ttk.Frame(notebook, padding=10, style="CardTab.TFrame")
        notebook.add(history_tab, text="④  Uploaded history")
        self._build_history_page(history_tab)

        summary = ttk.Frame(parent, padding=(0, 8, 0, 0))
        summary.grid(row=1, column=0, sticky="ew")
        for column in range(5):
            summary.grid_columnconfigure(column, weight=1, uniform="summary")
        for column, (title, variable, m_style) in enumerate(
            (
                ("PROCESSED", self._processed_text, "MetricPrimary.TLabel"),
                ("UPLOADED", self._uploaded_text, "MetricSuccess.TLabel"),
                ("SKIPPED", self._skipped_text, "MetricSecondary.TLabel"),
                ("FAILED", self._failed_text, "MetricDanger.TLabel"),
                ("REMAINING", self._queued_text, "MetricInfo.TLabel"),
            )
        ):
            card = ttk.Frame(summary, padding=(12, 7), style="Card.TFrame")
            card.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 6, 0))
            ttk.Label(card, text=title, style="CardMicro.TLabel").pack(anchor="w")
            ttk.Label(card, textvariable=variable, style=m_style).pack(anchor="w", pady=(1, 0))

    def _bind_smooth_scroll(self, widget: Any) -> None:
        def on_mousewheel(event: Any) -> str:
            delta = getattr(event, "delta", 0)
            if delta:
                direction = -1 if delta > 0 else 1
                widget.yview_scroll(direction, "units")
            elif getattr(event, "num", None) == 4:
                widget.yview_scroll(-1, "units")
            elif getattr(event, "num", None) == 5:
                widget.yview_scroll(1, "units")
            return "break"

        widget.bind("<MouseWheel>", on_mousewheel, add="+")
        widget.bind("<Button-4>", on_mousewheel, add="+")
        widget.bind("<Button-5>", on_mousewheel, add="+")

    def _build_history_page(self, parent: ttk.Frame) -> None:
        parent.grid_rowconfigure(1, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        toolbar = ttk.Frame(parent, style="CardInner.TFrame")
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        toolbar.grid_columnconfigure(1, weight=1)
        ttk.Label(toolbar, text="Uploaded products record", style="CardTitle.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 10)
        )
        search = ttk.Entry(toolbar, textvariable=self._history_filter)
        search.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self._history_filter.trace_add("write", lambda *_args: self._render_history_table())
        ttk.Button(
            toolbar, text="Refresh", style="Subtle.TButton",
            command=self._reload_uploaded_history,
        ).grid(row=0, column=2, padx=(0, 6))
        ttk.Button(
            toolbar, text="Clear history", style="DangerOutline.TButton",
            command=self._clear_uploaded_history,
        ).grid(row=0, column=3)

        table_frame = ttk.Frame(parent, style="CardInner.TFrame")
        table_frame.grid(row=1, column=0, sticky="nsew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)
        cols = ("sl", "sku", "original_sku", "title", "category", "status", "uploaded_at")
        tree = ttk.Treeview(
            table_frame, columns=cols, show="headings", style="Compact.Treeview"
        )
        headers = {
            "sl": ("SL", 44, False, "center"),
            "sku": ("Uploaded SKU", 150, False, "w"),
            "original_sku": ("Original SKU", 130, False, "w"),
            "title": ("Product", 320, True, "w"),
            "category": ("Category", 140, False, "w"),
            "status": ("Result", 95, False, "center"),
            "uploaded_at": ("Saved At", 140, False, "center"),
        }
        for col in cols:
            label, width, stretch, anchor = headers[col]
            tree.heading(col, text=label)
            tree.column(col, width=width, minwidth=44, stretch=stretch, anchor=anchor)
        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        self._bind_smooth_scroll(tree)
        self._history_table = tree
        self._history_count_label = ttk.Label(parent, text="0 uploaded records", style="CardMuted.TLabel")
        self._history_count_label.grid(row=2, column=0, sticky="e", pady=(6, 0))
        self._render_history_table()

    def _reload_uploaded_history(self) -> None:
        self._uploaded_history = worker_ui.load_uploaded_history()
        self._history_signature = ""
        self._render_history_table()
        self._refresh_tables()

    def _clear_uploaded_history(self) -> None:
        if not self._uploaded_history or not messagebox.askyesno(
            "Clear uploaded history",
            "Remove the local uploaded-product record? This does NOT delete products from CN2BD.",
            parent=self,
        ):
            return
        self._uploaded_history = {}
        try:
            worker_ui.save_uploaded_history(self._uploaded_history)
        except OSError as error:
            self._show_message(f"Could not clear uploaded history: {error}")
            return
        self._history_signature = ""
        self._render_history_table()
        self._refresh_tables()
        self._show_message("Local uploaded history cleared.")

    def _render_history_table(self) -> None:
        if self._history_table is None:
            return
        query = self._history_filter.get().strip().casefold()
        entries = list(self._uploaded_history.values())
        entries.sort(key=lambda item: str(item.get("uploaded_at", "")), reverse=True)
        matching = [
            item for item in entries
            if not query
            or query in f"{item.get('title','')} {item.get('sku','')} {item.get('original_sku','')} {item.get('category','')}".casefold()
        ]
        y_pos = self._history_table.yview()
        self._history_table.delete(*self._history_table.get_children())
        for idx, item in enumerate(matching, start=1):
            st = str(item.get("status", "created"))
            self._history_table.insert(
                "",
                "end",
                values=(
                    idx,
                    str(item.get("sku", "")),
                    str(item.get("original_sku", "")),
                    str(item.get("title", "")),
                    str(item.get("category", "")),
                    "Uploaded ✓" if st == "created" else "Exists",
                    str(item.get("uploaded_at", "")),
                ),
                tags=(
                    "even" if idx % 2 == 1 else "odd",
                    st if st in {"created", "skipped"} else "created",
                ),
            )
        if y_pos:
            self._history_table.yview_moveto(y_pos[0])
        if self._history_count_label is not None:
            self._history_count_label.configure(
                text=f"{len(matching)} shown · {len(self._uploaded_history)} total uploaded"
            )

    def _build_table_page(self, parent: ttk.Frame, key: str) -> None:
        parent.grid_rowconfigure(1, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        toolbar = ttk.Frame(parent, style="CardInner.TFrame")
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        toolbar.grid_columnconfigure(1, weight=1)
        titles = {
            "results": ("Results", "Filter by title or code"),
            "fetched": ("Fetched", "Filter fetched"),
            "queue": ("Queue", "Filter queue"),
        }
        ttk.Label(toolbar, text=titles[key][0], style="CardTitle.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 10)
        )
        filter_var = tk.StringVar()
        self._filters[key] = filter_var
        search = ttk.Entry(toolbar, textvariable=filter_var)
        search.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        filter_var.trace_add(
            "write", lambda *_args, table_key=key: self._render_table(table_key)
        )
        bulk_col = 2
        if key == "results":
            ttk.Checkbutton(
                toolbar,
                text="Hide uploaded",
                variable=self._hide_uploaded,
                style="Card.TCheckbutton",
                command=lambda: self._render_table("results"),
            ).grid(row=0, column=bulk_col, padx=(0, 8))
            bulk_col += 1
        select_text = {
            "results": "Select up to limit",
            "fetched": "Select available",
            "queue": "Select all",
        }[key]
        ttk.Button(
            toolbar, text=select_text, style="Subtle.TButton",
            command=lambda table_key=key: self._select_available(table_key),
        ).grid(row=0, column=bulk_col, padx=(0, 4))
        bulk_col += 1
        if key == "queue":
            ttk.Button(
                toolbar, text="Select failed", style="StepRetry.TButton",
                command=self._select_failed_in_queue,
            ).grid(row=0, column=bulk_col, padx=(0, 4))
            bulk_col += 1
        ttk.Button(
            toolbar, text="Invert", style="Subtle.TButton",
            command=lambda table_key=key: self._invert_selection(table_key),
        ).grid(row=0, column=bulk_col, padx=(0, 4))
        bulk_col += 1
        ttk.Button(
            toolbar, text="Clear sel.", style="Subtle.TButton",
            command=lambda table_key=key: self._clear_selection(table_key),
        ).grid(row=0, column=bulk_col)
        bulk_col += 1
        if key == "queue":
            ttk.Button(
                toolbar, text="Remove failed", style="Subtle.TButton",
                command=self._remove_failed_from_queue,
            ).grid(row=0, column=bulk_col, padx=(4, 0))
            bulk_col += 1
            ttk.Button(
                toolbar, text="Remove done", style="Subtle.TButton",
                command=self._remove_done_from_queue,
            ).grid(row=0, column=bulk_col, padx=(4, 0))
            bulk_col += 1
            self.clear_queue_button = ttk.Button(
                toolbar, text="Clear queue", style="DangerOutline.TButton",
                command=self._clear_queue,
            )
            self.clear_queue_button.grid(row=0, column=bulk_col, padx=(6, 0))

        table_frame = ttk.Frame(parent, style="CardInner.TFrame")
        table_frame.grid(row=1, column=0, sticky="nsew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)
        columns = ("sl", "title", "code", "price", "moq")
        if key != "results":
            columns += ("details",)
        if key == "results":
            columns += ("history",)
        if key == "queue":
            columns += ("status", "reason")
        table = ttk.Treeview(
            table_frame,
            columns=columns,
            show=("tree", "headings"),
            selectmode="extended",
        )
        table.heading("#0", text="IMG")
        table.column("#0", width=68, minwidth=68, stretch=False, anchor="center")
        headers = {
            "sl": ("SL", 42, False, "center"),
            "title": ("Product", 330, True, "w"),
            "code": ("Source SKU", 130, False, "w"),
            "price": ("Price", 90, False, "e"),
            "moq": ("MOQ", 55, False, "center"),
            "details": ("Img / Spec / Var", 115, False, "center"),
            "history": ("CN2BD", 95, False, "center"),
            "status": ("Status", 120, False, "center"),
            "reason": ("Reason / Outcome", 250, True, "w"),
        }
        for column in columns:
            label, width, stretch, anchor = headers[column]
            table.heading(column, text=label)
            table.column(column, width=width, minwidth=42, stretch=stretch, anchor=anchor)
        vertical = ttk.Scrollbar(
            table_frame, orient="vertical", command=table.yview
        )
        horizontal = ttk.Scrollbar(
            table_frame, orient="horizontal", command=table.xview
        )
        table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        table.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        table.bind("<<TreeviewSelect>>", lambda _event, table_key=key: self._selection_changed(table_key))
        table.bind("<Double-1>", lambda event, table_key=key: self._show_row_detail(event, table_key))
        table.bind("<Return>", lambda event, table_key=key: self._show_row_detail(event, table_key))
        self._bind_smooth_scroll(table)
        self._tables[key] = table
        count = ttk.Label(parent, text="0 items · 0 selected", style="CardMuted.TLabel")
        count.grid(row=2, column=0, sticky="e", pady=(6, 0))
        self._selection_labels[key] = count

    def _build_settings_page(self, parent: ttk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        # Card 1: SKU strategy & live preview (Run limits live in main Run controls bar)
        mode_card = ttk.Labelframe(
            parent, text="  1  ·  SKU mode & preview  ", padding=(14, 10), style="Card.TLabelframe"
        )
        mode_card.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        mode_card.grid_columnconfigure(0, weight=3)
        mode_card.grid_columnconfigure(1, weight=2)

        mode_left = ttk.Frame(mode_card, style="CardInner.TFrame")
        mode_left.grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(
            mode_left,
            text="Generate new SKU  (SHOP-CCCBBBPPPVVV)",
            variable=self.sku_mode,
            value="generate",
            style="Card.TRadiobutton",
            command=self._update_sku_mode_ui,
        ).pack(anchor="w")
        ttk.Label(
            mode_left,
            text="Deterministic, stable IDs per category, brand, product & variant.",
            style="CardMuted.TLabel",
        ).pack(anchor="w", padx=(24, 0), pady=(0, 6))
        ttk.Radiobutton(
            mode_left,
            text="Keep original scraped SKU",
            variable=self.sku_mode,
            value="original",
            style="Card.TRadiobutton",
            command=self._update_sku_mode_ui,
        ).pack(anchor="w")
        ttk.Label(
            mode_left,
            text="Uploads SkyBuy SKUs as-is without reserving matrix IDs.",
            style="CardMuted.TLabel",
        ).pack(anchor="w", padx=(24, 0))

        preview_box = ttk.Frame(mode_card, padding=(12, 10), style="Surface.TFrame")
        preview_box.grid(row=0, column=1, sticky="ew", padx=(14, 0))
        ttk.Label(
            preview_box,
            text="EXAMPLE OUTPUT SKU",
            style="SurfaceMicro.TLabel",
        ).pack(anchor="w")
        self._sku_preview_text = tk.StringVar(value="")
        ttk.Label(
            preview_box,
            textvariable=self._sku_preview_text,
            font=("TkFixedFont", 12, "bold"),
            style="Surface.TLabel",
        ).pack(anchor="w", pady=(3, 2))
        ttk.Label(
            preview_box,
            text="Run Fetch / Create limits are set in the top Run controls bar.",
            style="SurfaceMuted.TLabel",
        ).pack(anchor="w")

        # Card 2: SKU matrix mappings
        matrix = ttk.Labelframe(
            parent,
            text="  2  ·  SKU generation matrix  ",
            padding=(14, 10),
            style="Card.TLabelframe",
        )
        matrix.grid(row=1, column=0, sticky="nsew", pady=(0, 8))
        matrix.grid_columnconfigure(0, weight=1, uniform="matrix")
        matrix.grid_columnconfigure(1, weight=1, uniform="matrix")
        matrix.grid_rowconfigure(1, weight=1)

        top_strip = ttk.Frame(matrix, style="CardInner.TFrame")
        top_strip.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        shop_cell = ttk.Frame(top_strip, style="CardInner.TFrame")
        shop_cell.pack(side="left", padx=(0, 18))
        ttk.Label(shop_cell, text="Shop code (3 letters)", style="CardBold.TLabel").pack(anchor="w")
        self.shop_code_entry = ttk.Entry(
            shop_cell, textvariable=self.sku_shop_code, width=8, font=("TkFixedFont", 10)
        )
        self.shop_code_entry.pack(anchor="w", pady=(3, 0))
        self._matrix_controls.append(self.shop_code_entry)
        self.sku_shop_code.trace_add("write", lambda *_args: self._update_sku_preview())

        starts = ttk.Frame(top_strip, style="CardInner.TFrame")
        starts.pack(side="left")
        for key in ("category", "brand", "product", "variation"):
            cell = ttk.Frame(starts, style="CardInner.TFrame")
            cell.pack(side="left", padx=(0, 12))
            ttk.Label(cell, text=f"{key.title()} start", style="CardBold.TLabel").pack(anchor="w")
            spinbox = ttk.Spinbox(
                cell,
                from_=1,
                to=999,
                width=5,
                textvariable=self.sku_start_values[key],
            )
            spinbox.pack(anchor="w", pady=(3, 0))
            self._sku_start_spinboxes[key] = spinbox
            self._matrix_controls.append(spinbox)
            self.sku_start_values[key].trace_add("write", lambda *_args: self._update_sku_preview())

        for column, group in enumerate(("categories", "brands")):
            self._build_matrix_table(matrix, group, column)

        matrix_actions = ttk.Frame(matrix, style="CardInner.TFrame")
        matrix_actions.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        ttk.Button(
            matrix_actions,
            text="Save SKU settings",
            style="StepSearch.TButton",
            command=self._save_sku_settings,
        ).pack(side="left")
        ttk.Button(
            matrix_actions,
            text="Reload saved",
            style="Subtle.TButton",
            command=self._reload_sku_settings,
        ).pack(side="left", padx=(6, 0))
        self.sku_matrix_status = ttk.Label(
            matrix_actions, textvariable=self._status_text, style="CardMuted.TLabel"
        )
        self.sku_matrix_status.pack(side="left", padx=12)

        # Card 3: About & storage summary
        files_bar = ttk.Labelframe(
            parent, text="  About & local config files  ", padding=(14, 7), style="Card.TLabelframe"
        )
        files_bar.grid(row=2, column=0, sticky="ew")
        ttk.Label(
            files_bar,
            text=(
                f"{APP_NAME} · v{APP_VERSION} · Released {APP_RELEASE_DATE} · {APP_COPYRIGHT}"
            ),
            style="CardBold.TLabel",
        ).pack(anchor="w", pady=(0, 2))
        ttk.Label(
            files_bar,
            text=(
                f"Connection settings: saved locally    ·    "
                f"SKU matrix: {sku_matrix.DEFAULT_SETTINGS_PATH}    ·    "
                f"Uploaded log: {worker_ui.UPLOADED_HISTORY_PATH}"
            ),
            style="CardMuted.TLabel",
            wraplength=980,
        ).pack(anchor="w")

    def _update_sku_preview(self) -> None:
        if not hasattr(self, "_sku_preview_text"):
            return
        if self.sku_mode.get() == "original":
            self._sku_preview_text.set("PRD-946456112072  (unchanged)")
            return
        raw_shop = self.sku_shop_code.get().strip().upper()[:3] or "SKY"
        shop = raw_shop.ljust(3, "X")
        try:
            c = max(0, min(999, int(self.sku_start_values["category"].get())))
            b = max(0, min(999, int(self.sku_start_values["brand"].get())))
            p = max(0, min(999, int(self.sku_start_values["product"].get())))
            v = max(0, min(999, int(self.sku_start_values["variation"].get())))
        except (ValueError, tk.TclError):
            self._sku_preview_text.set(f"{shop}-001001001000")
            return
        self._sku_preview_text.set(f"{shop}-{c:03d}{b:03d}{p:03d}000  (var: {v:03d})")

    def _reload_sku_settings(self) -> None:
        try:
            self._sku_settings = sku_matrix.load_settings()
            self._sku_settings_error = ""
        except (OSError, ValueError) as error:
            self._sku_settings_error = str(error)
        self._display_sku_settings()
        self._show_message(
            self._sku_settings_error or "Reloaded saved SKU settings from disk."
        )

    @staticmethod
    def _setting_spinbox(
        parent: ttk.Frame | ttk.Labelframe,
        label: str,
        hint: str,
        variable: tk.IntVar,
        row: int,
        column: int,
        maximum: int,
    ) -> None:
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=column, sticky="w", padx=(0, 16), pady=2)
        ttk.Label(frame, text=label, font=("TkDefaultFont", 9, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Spinbox(
            frame, from_=1, to=maximum, width=6, textvariable=variable
        ).grid(row=0, column=1, sticky="w", padx=(10, 0))
        ttk.Label(frame, text=hint, style="Muted.TLabel").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(2, 0)
        )

    def _build_matrix_table(
        self, parent: ttk.Labelframe, group: str, column: int
    ) -> None:
        panel = ttk.Frame(parent, style="CardInner.TFrame")
        panel.grid(
            row=1,
            column=column,
            sticky="nsew",
            padx=(0 if column == 0 else 8, 8 if column == 0 else 0),
        )
        panel.grid_rowconfigure(1, weight=1)
        panel.grid_columnconfigure(0, weight=1)
        title = "Categories" if group == "categories" else "Brands"
        head = ttk.Frame(panel, style="CardInner.TFrame")
        head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(head, text=title, style="CardBold.TLabel").pack(side="left")
        ttk.Label(head, text="  ·  double-click or press F2 to edit", style="CardMuted.TLabel").pack(side="left")
        table = ttk.Treeview(
            panel,
            columns=("name", "id"),
            show=("tree", "headings"),
            selectmode="extended",
            height=6,
            style="Compact.Treeview",
        )
        table.heading("#0", text="SL")
        table.column("#0", width=44, minwidth=44, stretch=False, anchor="center")
        table.heading("name", text=f"{title[:-1]} name")
        table.heading("id", text="ID (1–999)")
        table.column("name", width=260, minwidth=120, stretch=True)
        table.column("id", width=85, minwidth=70, stretch=False, anchor="center")
        table.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(panel, orient="vertical", command=table.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        table.configure(yscrollcommand=scroll.set)
        table.bind(
            "<Double-1>",
            lambda event, table_key=group: self._edit_matrix_cell(event, table_key),
        )
        table.bind(
            "<F2>",
            lambda _event, table_key=group: self._edit_matrix_cell(
                None,
                table_key,
                item_id=(self._matrix_tables[table_key].focus() or None),
                column="#1",
            ),
        )
        table.bind(
            "<Return>",
            lambda _event, table_key=group: self._edit_matrix_cell(
                None,
                table_key,
                item_id=(self._matrix_tables[table_key].focus() or None),
                column="#1",
            ),
        )
        self._bind_smooth_scroll(table)
        actions = ttk.Frame(panel, style="CardInner.TFrame")
        actions.grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Button(
            actions,
            text=f"+ Add {title[:-1].lower()}",
            style="Subtle.TButton",
            command=lambda table_key=group: self._add_matrix_row(table_key),
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            actions,
            text="Remove selected",
            style="Subtle.TButton",
            command=lambda table_key=group: self._remove_matrix_rows(table_key),
        ).pack(side="left")
        self._matrix_tables[group] = table

    def _build_activity_page(self, parent: ttk.Frame) -> None:
        parent.grid_rowconfigure(1, weight=2)
        parent.grid_rowconfigure(3, weight=3)
        parent.grid_columnconfigure(0, weight=1)

        out_head = ttk.Frame(parent)
        out_head.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        ttk.Label(out_head, text="Per-product outcomes (double-click or Enter for full reason)", style="SectionTitle.TLabel").pack(side="left")

        out_frame = ttk.Frame(parent)
        out_frame.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        out_frame.grid_rowconfigure(0, weight=1)
        out_frame.grid_columnconfigure(0, weight=1)
        ocols = ("sl", "code", "title", "status", "reason")
        otree = ttk.Treeview(out_frame, columns=ocols, show="headings", style="Compact.Treeview")
        for col, (label, width, stretch, anchor) in {
            "sl": ("SL", 42, False, "center"),
            "code": ("Source SKU", 130, False, "w"),
            "title": ("Product", 260, False, "w"),
            "status": ("Status", 105, False, "center"),
            "reason": ("Reason / Outcome", 380, True, "w"),
        }.items():
            otree.heading(col, text=label)
            otree.column(col, width=width, minwidth=42, stretch=stretch, anchor=anchor)
        ovsb = ttk.Scrollbar(out_frame, orient="vertical", command=otree.yview)
        otree.configure(yscrollcommand=ovsb.set)
        otree.grid(row=0, column=0, sticky="nsew")
        ovsb.grid(row=0, column=1, sticky="ns")
        otree.bind("<Double-1>", lambda event: self._show_outcome_detail(event))
        otree.bind("<Return>", lambda event: self._show_outcome_detail(event))
        self._bind_smooth_scroll(otree)
        self._outcome_table = otree

        head = ttk.Frame(parent)
        head.grid(row=2, column=0, sticky="ew", pady=(0, 5))
        ttk.Label(head, text="Live output & errors", style="SectionTitle.TLabel").pack(
            side="left"
        )
        ttk.Button(
            head, text="Copy log", style="Subtle.TButton",
            command=self._copy_logs,
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            head, text="Clear visible output", style="Subtle.TButton",
            command=self._clear_visible_logs,
        ).pack(side="right")

        log_frame = ttk.Frame(parent)
        log_frame.grid(row=3, column=0, sticky="nsew")
        log_frame.grid_rowconfigure(0, weight=1)
        log_frame.grid_columnconfigure(0, weight=1)
        p = _THEMES[self._theme_name]
        self.logs = tk.Text(
            log_frame,
            wrap="word",
            state="disabled",
            background=p["log_bg"],
            foreground=p["log_fg"],
            insertbackground=p["log_fg"],
            selectbackground=p["sel_bg"],
            selectforeground=p["sel_fg"],
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=p["hairline"],
            highlightcolor=p["focus_ring"],
            takefocus=True,
            padx=12,
            pady=8,
            font=("TkFixedFont", 9),
            spacing1=2,
            spacing3=2,
        )
        self.logs.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.logs.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.logs.configure(yscrollcommand=scroll.set)
        self._bind_smooth_scroll(self.logs)

    def _copy_logs(self) -> None:
        text = self.logs.get("1.0", "end").strip()
        if not text:
            self._show_message("No log output to copy.")
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self._show_message("Copied visible log output to clipboard.")

    def _show_row_detail(self, _event: Any, key: str) -> None:
        table = self._tables.get(key)
        if table is None:
            return
        sel = table.selection()
        if not sel:
            return
        code = sel[0]
        item = next((i for i in self._items.get(key, []) if str(i.get("code")) == code), None)
        if item is None:
            return
        status = self.controller.status()
        outcome = status["upload_outcomes"].get(code, item.get("upload_status", ""))
        reason = status.get("upload_reasons", {}).get(code, "")
        lines = [
            f"Product: {item.get('title', '')}",
            f"Source Code / SKU: {code}",
            f"Price: {item.get('price', '')}   MOQ: {item.get('moq', '')}",
        ]
        if code in self._uploaded_history:
            rec = self._uploaded_history[code]
            lines.append(f"Uploaded Record: {rec.get('sku','')} ({rec.get('status','')}) at {rec.get('uploaded_at','')}")
        if outcome:
            lines.append(f"Run Status: {self._status_label(str(outcome))}")
        if reason:
            lines.append(f"\nDetails / Reason:\n{reason}")
        messagebox.showinfo("Product details", "\n".join(lines), parent=self)

    def _show_outcome_detail(self, _event: Any) -> None:
        if self._outcome_table is None:
            return
        sel = self._outcome_table.selection()
        if not sel:
            return
        code = sel[0]
        status = self.controller.status()
        reason = status.get("upload_reasons", {}).get(code, "")
        outcome = status["upload_outcomes"].get(code, "")
        item = self._upload_queue.get(code, {})
        messagebox.showinfo(
            f"Outcome · {code}",
            f"Product: {item.get('title', code)}\nStatus: {self._status_label(str(outcome))}\n\n{reason or 'No additional detail recorded.'}",
            parent=self,
        )

    def _build_status_panel(self) -> None:
        panel = ttk.Frame(self, padding=(14, 6, 14, 8), style="Surface.TFrame")
        panel.grid(row=2, column=0, sticky="ew")
        panel.grid_columnconfigure(1, weight=1)

        # Row 0: Main progressbar — overall product upload progress + ETA
        ttk.Label(panel, text="Overall", width=10, anchor="w", style="SurfaceMicro.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self.progress_bar = ttk.Progressbar(
            panel, mode="determinate", maximum=1, value=0, style="info.Horizontal.TProgressbar"
        )
        self.progress_bar.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(0, 8))
        ttk.Label(panel, textvariable=self._progress_percent, width=5, anchor="e", style="Surface.TLabel").grid(
            row=0, column=3, sticky="e"
        )
        ttk.Label(panel, textvariable=self._eta_text, width=11, anchor="e", style="SurfaceMuted.TLabel").grid(
            row=0, column=4, sticky="e", padx=(6, 0)
        )

        # Row 1: Sub progressbar + single-row Git-style step cube strip
        ttk.Label(panel, textvariable=self._sub_step_label, width=10, anchor="w", style="SurfaceMicro.TLabel").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=(4, 0)
        )
        self.sub_progress_bar = ttk.Progressbar(
            panel, mode="determinate", maximum=100, value=0, style="info.Horizontal.TProgressbar"
        )
        self.sub_progress_bar.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=(4, 0))
        cube_count = len(self._cube_states)
        canvas_w = cube_count * 17 + 4
        self._step_cube_canvas = tk.Canvas(
            panel,
            width=canvas_w,
            height=18,
            highlightthickness=0,
            bd=0,
        )
        self._step_cube_canvas.grid(row=1, column=2, sticky="e", padx=(0, 8), pady=(4, 0))
        ttk.Label(panel, textvariable=self._sub_progress_percent, width=5, anchor="e", style="Surface.TLabel").grid(
            row=1, column=3, sticky="e", pady=(4, 0)
        )
        ttk.Label(panel, textvariable=self._sub_task_text, width=11, anchor="e", style="SurfaceMuted.TLabel").grid(
            row=1, column=4, sticky="e", padx=(6, 0), pady=(4, 0)
        )

        # Row 2: Compact readable status & step legend / stall warning
        ttk.Label(panel, textvariable=self._message_text, style="SurfaceMuted.TLabel").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=(3, 0)
        )
        ttk.Label(panel, textvariable=self._sub_progress_text, style="SurfaceMuted.TLabel").grid(
            row=2, column=1, sticky="w", pady=(3, 0)
        )
        ttk.Label(panel, textvariable=self._progress_text, style="SurfaceMuted.TLabel").grid(
            row=2, column=2, columnspan=3, sticky="e", pady=(3, 0)
        )
        self._draw_step_cubes()

    def _show_page(self, page: str) -> None:
        if page == "settings":
            self._reload_sku_settings_if_changed()
        self._page_frames[page].tkraise()
        for key, button in self.nav_buttons.items():
            button.configure(
                style="NavActive.TButton" if key == page else "Nav.TButton"
            )

    def _update_sku_mode_ui(self) -> None:
        generating = self.sku_mode.get() == "generate"
        state = "normal" if generating else "disabled"
        for widget in self._matrix_controls:
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass
        if not self._sku_settings_error:
            self._status_text.set(
                "New category and brand IDs are assigned automatically and saved."
                if generating
                else "Keeping original scraped SKU (matrix IDs will not be assigned)."
            )
        self._update_sku_preview()

    def _display_sku_settings(self) -> None:
        self.sku_mode.set(self._sku_settings.get("sku_mode", "generate"))
        self.sku_shop_code.set(self._sku_settings["shop_code"])
        for key, value in self._sku_settings["starts"].items():
            self.sku_start_values[key].set(value)
        for group, table in self._matrix_tables.items():
            table.delete(*table.get_children())
            for index, entry in enumerate(self._sku_settings[group], start=1):
                table.insert(
                    "",
                    "end",
                    text=str(index),
                    values=(entry["name"], entry["id"]),
                    tags=("even" if index % 2 == 1 else "odd",),
                )
        self._update_sku_mode_ui()
        try:
            st = sku_matrix.DEFAULT_SETTINGS_PATH.stat()
            self._sku_settings_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._sku_settings_sig = None
        if self._sku_settings_error:
            self._status_text.set(self._sku_settings_error)

    def _reload_sku_settings_if_changed(self) -> None:
        try:
            st = sku_matrix.DEFAULT_SETTINGS_PATH.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return
        if getattr(self, "_sku_settings_sig", None) == sig:
            return
        try:
            self._sku_settings = sku_matrix.load_settings()
            self._sku_settings_error = ""
            self._display_sku_settings()
        except ValueError as error:
            self._sku_settings_error = str(error)

    def _collect_sku_settings(self) -> dict[str, Any]:
        settings = dict(self._sku_settings)
        mode = self.sku_mode.get().strip().casefold() or "generate"
        settings["sku_mode"] = mode
        if mode == "original":
            try:
                saved = sku_matrix.load_settings()
                return sku_matrix.merge_with_saved(
                    settings, saved, preserve_unlisted_groups=True
                )
            except (OSError, ValueError):
                return sku_matrix.validate_settings(settings)
        settings["shop_code"] = self.sku_shop_code.get()
        settings["starts"] = {
            key: value.get() for key, value in self.sku_start_values.items()
        }
        for group, table in self._matrix_tables.items():
            entries = []
            for item_id in table.get_children():
                row_values = table.item(item_id, "values")
                if not isinstance(row_values, tuple) or len(row_values) < 2:
                    continue
                name = str(row_values[0]).strip()
                id_text = str(row_values[1]).strip()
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
        sl = len(table.get_children()) + 1
        item_id = table.insert(
            "", "end", text=str(sl), values=("", number),
            tags=("even" if sl % 2 == 1 else "odd",),
        )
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
        for index, row_id in enumerate(table.get_children(), start=1):
            table.item(row_id, text=str(index), tags=("even" if index % 2 == 1 else "odd",))

    def _save_sku_settings(self) -> None:
        try:
            collected = self._collect_sku_settings()
            try:
                saved = sku_matrix.load_settings()
                collected = sku_matrix.merge_with_saved(
                    collected,
                    saved,
                    preserve_unlisted_groups=(collected.get("sku_mode") == "original"),
                )
            except (OSError, ValueError):
                pass
            self._sku_settings = sku_matrix.save_settings(collected)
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
            self.fetch_limit.configure(style="TSpinbox" if valid_fetch else "Invalid.TSpinbox")
        if hasattr(self, "create_limit"):
            self.create_limit.configure(style="TSpinbox" if valid_create else "Invalid.TSpinbox")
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

    def _format_product_label(
        self, code: str, items_by_code: dict[str, dict[str, Any]] | None = None
    ) -> str:
        rec = self._uploaded_history.get(code, {})
        item = (items_by_code or {}).get(code) or self._upload_queue.get(code) or {}
        sku = str(rec.get("sku") or item.get("sku") or f"PRD-{code}").strip()
        raw_title = str(item.get("title") or rec.get("title") or "").strip()
        short_title = " ".join(raw_title.split())
        if len(short_title) > 46:
            short_title = short_title[:45].rstrip() + "…"
        return f"{sku} — {short_title}" if short_title else sku

    def _format_history_product_list(
        self,
        codes: list[str],
        items_by_code: dict[str, dict[str, Any]] | None = None,
        *,
        limit: int = 8,
    ) -> str:
        lines: list[str] = []
        for idx, code in enumerate(codes[:limit], start=1):
            rec = self._uploaded_history.get(code, {})
            st = str(rec.get("status", "created"))
            tag = "Uploaded" if st == "created" else "Exists on CN2BD"
            when = str(rec.get("uploaded_at", ""))[:16]
            label = self._format_product_label(code, items_by_code)
            suffix = f" ({when})" if when else ""
            lines.append(f"  {idx}. [{tag}] {label}{suffix}")
        remaining = len(codes) - limit
        if remaining > 0:
            lines.append(f"  … and {remaining} more product(s)")
        return "\n".join(lines)

    def _add_selected_to_queue(self) -> None:
        selected = self._selected_codes("fetched")
        preview_by_code = {
            str(item["code"]): item for item in self.controller.fetched_previews()
        }
        already_queued = [c for c in selected if c in self._upload_queue]
        new_selected = [c for c in selected if c not in self._upload_queue]
        if not new_selected:
            if already_queued:
                summary = self._format_product_label(already_queued[0], preview_by_code)
                extra = f" (+{len(already_queued) - 1} more)" if len(already_queued) > 1 else ""
                self._show_message(f"Already in queue: {summary}{extra}")
            else:
                self._show_message("Select fetched products to add to the queue.")
            self._update_buttons()
            return
        already_in_history = [c for c in new_selected if c in self._uploaded_history]
        if already_in_history:
            listing = self._format_history_product_list(already_in_history, preview_by_code)
            header = (
                "This new product is already in your local history:\n\n"
                if len(already_in_history) == 1
                else f"These {len(already_in_history)} new products are already in your local history:\n\n"
            )
            if not messagebox.askyesno(
                "Previously processed product(s)",
                f"{header}{listing}\n\n"
                "Click Yes to add them to the queue anyway (e.g. if removed from CN2BD).\n"
                "Click No to add only the remaining fresh product(s).",
                parent=self,
            ):
                new_selected = [c for c in new_selected if c not in self._uploaded_history]
        added = []
        for code in new_selected:
            item = preview_by_code.get(code)
            if item is not None:
                self._upload_queue[code] = item
                added.append(code)
        self._selected["queue"] = set(added)
        self._signatures.pop("queue", None)
        self.workspace_tabs.select(2)
        self._render_table("queue")
        if added:
            note = f" (skipped {len(already_queued)} already queued)" if already_queued else ""
            self._show_message(
                f"Added {len(added)} product(s) to the upload queue pipeline{note}."
            )
        elif already_in_history:
            first_label = self._format_product_label(already_in_history[0], preview_by_code)
            extra = f" (+{len(already_in_history) - 1} more)" if len(already_in_history) > 1 else ""
            self._show_message(f"Skipped history item(s): {first_label}{extra}")
        else:
            self._show_message("Select fetched products not already in the queue.")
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
        already_in_history = [c for c in codes if c in self._uploaded_history]
        if already_in_history:
            preview_by_code = {
                str(item["code"]): item for item in self.controller.fetched_previews()
            }
            listing = self._format_history_product_list(already_in_history, preview_by_code)
            header = (
                "This product was processed earlier:\n\n"
                if len(already_in_history) == 1
                else f"These {len(already_in_history)} products were processed earlier:\n\n"
            )
            if not messagebox.askyesno(
                "Previously processed product(s)",
                f"{header}{listing}\n\n"
                "If deleted from CN2BD, click Yes to continue.\n"
                "Scrapy will check CN2BD live by slug, then title, before filling any form.\n\n"
                "Click No to skip them.",
                parent=self,
            ):
                codes = [c for c in codes if c not in self._uploaded_history]
                if not codes:
                    first_label = self._format_product_label(already_in_history[0], preview_by_code)
                    extra = f" (+{len(already_in_history) - 1} more)" if len(already_in_history) > 1 else ""
                    self._show_message(f"Upload cancelled — skipped: {first_label}{extra}")
                    return
        try:
            create_limit = self._read_limit(self.create_number, "Create number")
            if self._sku_settings_error and self.sku_mode.get() == "generate":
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
                field_mapping=self._collect_field_mapping(),
            )
        except (ValueError, OSError) as error:
            self._show_message(str(error))
            return
        self._sku_settings_error = ""
        try:
            self._sku_settings = sku_matrix.load_settings()
            self._display_sku_settings()
        except (OSError, ValueError):
            pass
        self._current_product_fraction = 0.0
        self._current_product_has_warning = False
        self._last_progress_message = ""
        self._outcome_signature = ""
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
                eligible = [
                    item for item in items
                    if str(item["code"]) not in self._upload_queue
                ]
                maximum = len(eligible)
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

    def _select_failed_in_queue(self) -> None:
        outcomes = self.controller.status()["upload_outcomes"]
        self._selected["queue"] = {
            str(item["code"])
            for item in self._items["queue"]
            if outcomes.get(str(item["code"])) == "failed"
        }
        self._render_table("queue")
        self._update_buttons()

    def _invert_selection(self, key: str) -> None:
        visible = {
            str(item["code"])
            for item in self._items[key]
            if self._matches_filter(key, item)
        }
        current = self._selected[key]
        self._selected[key] = (current - visible) | (visible - current)
        self._render_table(key)
        self._update_buttons()

    def _remove_failed_from_queue(self) -> None:
        outcomes = self.controller.status()["upload_outcomes"]
        codes = [
            code for code in list(self._upload_queue)
            if outcomes.get(code) == "failed"
        ]
        for code in codes:
            self._upload_queue.pop(code, None)
        self._selected["queue"].difference_update(codes)
        self._signatures.pop("queue", None)
        self._render_table("queue")
        self._show_message(f"Removed {len(codes)} failed product(s) from the queue.")
        self._update_buttons()

    def _remove_done_from_queue(self) -> None:
        outcomes = self.controller.status()["upload_outcomes"]
        codes = [
            code for code in list(self._upload_queue)
            if outcomes.get(code) in {"created", "skipped"}
        ]
        for code in codes:
            self._upload_queue.pop(code, None)
        self._selected["queue"].difference_update(codes)
        self._signatures.pop("queue", None)
        self._render_table("queue")
        self._show_message(f"Cleared {len(codes)} completed/skipped product(s) from the queue.")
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
        code = str(item.get("code") or "")
        if key == "results" and self._hide_uploaded.get() and code in self._uploaded_history:
            return False
        query = self._filters[key].get().strip().casefold()
        searchable = f"{item.get('title', '')} {code}".casefold()
        return not query or query in searchable

    def _render_table(self, key: str) -> None:
        table = self._tables[key]
        status = self.controller.status()
        reasons = status.get("upload_reasons", {})
        scroll_pos = table.yview()
        self._rendering = True
        try:
            table.delete(*table.get_children())
            matching = [
                item for item in self._items[key] if self._matches_filter(key, item)
            ]
            uploaded_count = 0
            for index, item in enumerate(matching, start=1):
                code = str(item.get("code") or "")
                in_history = code in self._uploaded_history
                if in_history:
                    uploaded_count += 1
                values: list[Any] = [
                    index,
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
                tags = ["even" if index % 2 == 1 else "odd"]
                if key == "results":
                    values.append("Uploaded ✓" if in_history else "—")
                    if in_history:
                        tags = ["uploaded_before"]
                elif key == "fetched" and in_history:
                    tags = ["uploaded_before"]
                if key == "queue":
                    outcome = str(item.get("upload_status", "pending"))
                    values.append(self._status_label(outcome))
                    raw_reason = reasons.get(code, "")
                    if raw_reason:
                        short_reason = worker_ui.short_outcome_reason(raw_reason)
                    elif outcome == "created":
                        short_reason = "Uploaded successfully"
                    elif outcome == "skipped":
                        short_reason = "Duplicate — already on CN2BD"
                    elif outcome == "running":
                        short_reason = "Uploading now…"
                    elif in_history:
                        short_reason = "Previously uploaded"
                    else:
                        short_reason = "Waiting in queue"
                    values.append(short_reason)
                    if outcome in {"failed", "created", "skipped"}:
                        tags = [outcome]
                    elif in_history:
                        tags = ["uploaded_before"]
                image = self._thumbnail_cache.get(str(item.get("image") or ""))
                options = {"values": values, "tags": tuple(tags)}
                if image is not None:
                    options["image"] = image
                table.insert("", "end", iid=code, **options)
                if code in self._selected[key]:
                    table.selection_add(code)
                if image is None:
                    self._request_thumbnail(str(item.get("image") or ""))
            if scroll_pos:
                table.yview_moveto(scroll_pos[0])
            extra = f" · {uploaded_count} uploaded" if uploaded_count else ""
            self._selection_labels[key].configure(
                text=f"{len(matching)}/{len(self._items[key])} shown · {len(self._selected_codes(key))} selected{extra}"
            )
        finally:
            self._rendering = False

    def _render_outcomes_table(self, status: dict[str, Any]) -> None:
        if self._outcome_table is None:
            return
        outcomes = status.get("upload_outcomes", {})
        reasons = status.get("upload_reasons", {})
        sig = (
            tuple(sorted(outcomes.items())),
            tuple(sorted(reasons.items())),
            tuple(self._upload_queue.keys()),
        )
        if sig == self._outcome_signature:
            return
        self._outcome_signature = sig
        y_pos = self._outcome_table.yview()
        self._outcome_table.delete(*self._outcome_table.get_children())
        idx = 1
        for code, outcome in outcomes.items():
            title = str(self._upload_queue.get(code, {}).get("title") or code)
            raw_reason = reasons.get(code, "")
            reason = (
                worker_ui.short_outcome_reason(raw_reason, 120)
                if raw_reason
                else ("Uploaded successfully" if outcome == "created" else "—")
            )
            tag = outcome if outcome in {"created", "skipped", "failed", "running"} else ""
            self._outcome_table.insert(
                "",
                "end",
                iid=code,
                values=(idx, code, title, self._status_label(str(outcome)), reason),
                tags=(tag,) if tag else (),
            )
            idx += 1
        if y_pos:
            self._outcome_table.yview_moveto(y_pos[0])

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
        self._thumbnail_cache.move_to_end(url)
        while len(self._thumbnail_cache) > MAX_THUMBNAIL_CACHE:
            self._thumbnail_cache.popitem(last=False)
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

            # Always drain live logs BEFORE table renders so Retry Remaining never stalls logs!
            now_mono = time.monotonic()
            saw_new_log = False
            try:
                logs = self.controller.logs_after(self._log_cursor)
                for entry in logs:
                    line = str(entry["line"])
                    saw_new_log = True
                    self._last_activity_at = now_mono
                    self._last_verbose_line = line
                    self._stall_warned_level = 0
                    self._append_log(line)
                    self._log_cursor = max(self._log_cursor, int(entry["id"]))
                    low_line = line.casefold()
                    if low_line.startswith("checking cn2bd sku:"):
                        self._current_sku = line.split(":", 1)[1].strip()
                        self._current_product_has_warning = False
                        self._cube_states = ["pending"] * STEP_COUNT
                        self._current_step_index = None
                        self._current_step_started_at = now_mono
                    elif low_line.startswith("warning:"):
                        self._current_product_has_warning = True
                        if self._current_step_index is not None:
                            self._cube_states[self._current_step_index] = "warning"
                    elif low_line.startswith(("error:", "failed")):
                        if self._current_step_index is not None:
                            self._cube_states[self._current_step_index] = "failed"
                    step_idx, sub_label, override = _parse_step_event(line)
                    if sub_label:
                        self._sub_task_text.set(sub_label)
                    if step_idx is not None:
                        prev_idx = self._current_step_index
                        if prev_idx is not None and step_idx > prev_idx:
                            elapsed_step = now_mono - self._current_step_started_at
                            for i in range(prev_idx, step_idx):
                                if self._cube_states[i] == "running":
                                    self._cube_states[i] = "warning" if self._current_product_has_warning and i == prev_idx else "success"
                                elif self._cube_states[i] == "pending":
                                    self._cube_states[i] = "skipped"
                            prev_name = PIPELINE_STEPS[prev_idx][0]
                            cur_name = PIPELINE_STEPS[step_idx][0]
                            self._append_log(
                                f"Info: [{self._current_sku or 'item'}] Step {step_idx + 1}/{STEP_COUNT} {cur_name} "
                                f"(prev '{prev_name}' took {elapsed_step:.1f}s)"
                            )
                            self._current_step_started_at = now_mono
                        elif prev_idx is None:
                            self._current_step_started_at = now_mono
                        self._current_step_index = step_idx
                        if override == "created":
                            for i in range(STEP_COUNT):
                                if self._cube_states[i] in {"pending", "running"}:
                                    self._cube_states[i] = "success"
                        elif override == "skipped":
                            self._cube_states[step_idx] = "skipped"
                        elif override == "failed":
                            self._cube_states[step_idx] = "failed"
                        else:
                            self._cube_states[step_idx] = "warning" if self._current_product_has_warning else "running"
                    elif override == "failed" and self._current_step_index is not None:
                        self._cube_states[self._current_step_index] = "failed"
                    elif override == "skipped" and self._current_step_index is not None:
                        self._cube_states[self._current_step_index] = "skipped"
                    step_frac = _estimate_product_fraction(line)
                    if step_frac > 0:
                        self._current_product_fraction = step_frac
            except Exception as log_error:
                self._show_message(f"Log update error: {log_error}")

            msg = str(progress.get("message", "Ready"))
            self._progress_text.set(msg)
            msg_frac = _estimate_product_fraction(msg)
            if msg != self._last_progress_message:
                self._last_progress_message = msg
                self._last_activity_at = now_mono
                self._stall_warned_level = 0
                if msg_frac > 0:
                    self._current_product_fraction = msg_frac
            current = int(progress.get("current", 0) or 0)
            total = int(progress.get("total", 0) or 0)
            outcomes = status["upload_outcomes"]
            has_failure = any(v == "failed" for v in outcomes.values()) or state == "failed"

            if state in {"running", "fetching", "searching"}:
                started = status.get("started_at") or self._run_started_at or time.time()
                if self._run_started_at is None:
                    self._run_started_at = started
                    if not saw_new_log:
                        self._last_activity_at = now_mono
                elapsed_run = max(0.0, time.time() - started)
                self._elapsed_text.set(f"⏱ {format_duration(elapsed_run)}")
                wait_sec = now_mono - self._last_activity_at
                while (
                    self._stall_warned_level < len(STALL_THRESHOLDS_SEC)
                    and wait_sec >= STALL_THRESHOLDS_SEC[self._stall_warned_level]
                ):
                    self._stall_warned_level += 1
                    self._append_log(
                        "Warning: "
                        + format_stall_diagnostic(
                            state,
                            self._current_step_index,
                            self._current_sku,
                            wait_sec,
                            self._last_verbose_line or msg,
                        )
                    )
            else:
                elapsed_run = max(0.0, time.time() - self._run_started_at) if self._run_started_at else 0.0
                self._run_started_at = None
                self._stall_warned_level = 0
                wait_sec = 0.0

            if state == "running" and progress.get("phase") == "upload" and total > 0:
                continuous_value = min(float(total), current + (0.0 if current >= total else self._current_product_fraction))
                sub_val = int(round(self._current_product_fraction * 100))
                step_num = (self._current_step_index + 1) if self._current_step_index is not None else 0
                step_name = PIPELINE_STEPS[self._current_step_index][0] if self._current_step_index is not None else "Starting"
                self._sub_step_label.set(f"Step {step_num}/{STEP_COUNT}")
                if continuous_value >= 0.15 and elapsed_run > 0:
                    eta_sec = (elapsed_run / continuous_value) * max(0.0, total - continuous_value)
                    self._eta_text.set(f"ETA {format_duration(eta_sec)}")
                else:
                    self._eta_text.set("ETA --:--")
                legend = " · ".join(name for name, _ in PIPELINE_STEPS)
                if wait_sec >= STALL_THRESHOLDS_SEC[0]:
                    self._sub_progress_text.set(
                        f"⚠ Waiting {int(wait_sec)}s on {step_name} ({self._current_sku or f'Item {min(current + 1, total)}/{total}'})"
                    )
                else:
                    self._sub_progress_text.set(
                        f"Item {min(current + 1, total)}/{total} · {step_name}   [{legend}]"
                    )
                bar_style = (
                    "warning"
                    if self._current_product_has_warning or wait_sec >= STALL_THRESHOLDS_SEC[0]
                    else "info"
                )
            elif state == "completed":
                continuous_value = float(total)
                sub_val = 100 if total else 0
                self._sub_step_label.set(f"Step {STEP_COUNT}/{STEP_COUNT}" if total else f"Step 0/{STEP_COUNT}")
                self._sub_task_text.set("Done" if total else "Idle")
                self._eta_text.set(f"Done {format_duration(elapsed_run)}" if elapsed_run > 0 else "Done")
                self._sub_progress_text.set("All items processed" if total else "Idle")
                bar_style = "warning" if has_failure else "success"
            elif state == "failed":
                continuous_value = min(float(total), float(current))
                sub_val = 100 if total and current >= total else int(round(self._current_product_fraction * 100))
                if self._current_step_index is not None:
                    self._cube_states[self._current_step_index] = "failed"
                self._sub_task_text.set("Failed")
                self._eta_text.set("ETA --:--")
                self._sub_progress_text.set("Failed — see Activity & errors log")
                bar_style = "danger"
            elif state == "stopped":
                continuous_value = min(float(total), float(current))
                sub_val = int(round(self._current_product_fraction * 100))
                self._sub_task_text.set("Stopped")
                self._eta_text.set("ETA --:--")
                self._sub_progress_text.set("Stopped safely after current product")
                bar_style = "warning"
            else:
                continuous_value = min(float(total), float(current))
                sub_val = 100 if total and current >= total else 0
                self._sub_step_label.set(state.replace("_", " ").title())
                self._sub_task_text.set(state.replace("_", " ").title())
                self._eta_text.set("ETA --:--")
                self._sub_progress_text.set(state.replace("_", " ").title())
                bar_style = "info" if state in {"searching", "fetching"} else "success"

            main_style = (
                "danger" if has_failure and state in {"failed", "completed"} else bar_style
            )
            try:
                self.progress_bar.configure(
                    maximum=max(1, total),
                    value=continuous_value,
                    style=f"{main_style}.Horizontal.TProgressbar",
                )
            except tk.TclError:
                self.progress_bar.configure(
                    maximum=max(1, total), value=continuous_value
                )
            percent = int((continuous_value / total) * 100) if total else 0
            self._progress_percent.set(f"{percent}%")
            if self.sub_progress_bar is not None:
                try:
                    self.sub_progress_bar.configure(
                        value=sub_val,
                        style=f"{bar_style}.Horizontal.TProgressbar",
                    )
                except tk.TclError:
                    self.sub_progress_bar.configure(value=sub_val)
            self._sub_progress_percent.set(f"{sub_val}%")
            self._draw_step_cubes()

            badge_style = {
                "completed": "BadgeSuccess.TLabel",
                "running": "BadgeInfo.TLabel",
                "fetching": "BadgeInfo.TLabel",
                "searching": "BadgeInfo.TLabel",
                "failed": "BadgeDanger.TLabel",
                "stopped": "BadgeWarning.TLabel",
            }.get(state, "BadgeIdle.TLabel")
            self.state_badge.configure(style=badge_style)

            reasons = status.get("upload_reasons", {})
            history_dirty = False
            for code, item in self._upload_queue.items():
                new_status = outcomes.get(code, item.get("upload_status", "pending"))
                item["upload_status"] = new_status
                item["upload_reason"] = reasons.get(code, "")
                if new_status in {"created", "skipped"} and code not in self._uploaded_history:
                    history_dirty = True
            if history_dirty:
                self._uploaded_history = worker_ui.load_uploaded_history()
                self._render_history_table()
                self._signatures.pop("results", None)
                self._signatures.pop("fetched", None)

            datasets = {
                "results": self.controller.results(),
                "fetched": self.controller.fetched_previews(),
                "queue": list(self._upload_queue.values()),
            }
            for key, items in datasets.items():
                signature = tuple(
                    (
                        str(it.get("code", "")),
                        str(it.get("title", "")),
                        str(it.get("price", "")),
                        str(it.get("moq", "")),
                        str(it.get("image", "")),
                        it.get("image_count", 0),
                        it.get("specification_count", 0),
                        it.get("variant_count", 0),
                        str(it.get("upload_status", "")),
                        str(it.get("upload_reason", "")),
                    )
                    for it in items
                )
                if signature != self._signatures.get(key):
                    self._signatures[key] = signature
                    self._items[key] = items
                    valid_codes = {str(item.get("code")) for item in items}
                    self._selected[key].intersection_update(valid_codes)
                    self._render_table(key)
            self._render_outcomes_table(status)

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
                    delay = (
                        POLL_INTERVAL_MS
                        if (self._searching or self._last_state in {"searching", "fetching", "starting", "running", "stopping"})
                        else POLL_IDLE_MS
                    )
                    self._poll_job = self.after(delay, self._refresh)
                except tk.TclError:
                    pass

    def _update_summary(
        self, status: dict[str, Any], progress: dict[str, Any]
    ) -> None:
        outcomes = status["upload_outcomes"]
        uploaded = sum(value == "created" for value in outcomes.values())
        skipped = sum(value == "skipped" for value in outcomes.values())
        failed = sum(value == "failed" for value in outcomes.values())
        processed = uploaded + skipped + failed
        remaining = sum(
            1
            for code in self._upload_queue
            if outcomes.get(code, "pending") not in {"created", "skipped", "failed"}
        )
        self._processed_text.set(str(processed))
        self._uploaded_text.set(str(uploaded))
        self._skipped_text.set(str(skipped))
        self._failed_text.set(str(failed))
        self._queued_text.set(str(remaining))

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
            if (
                not busy
                and limits_valid
                and bool(self._items["results"])
                and 0 < len(selected_results) <= fetch_limit
            )
            else "disabled"
        )
        self.search_button.configure(state="disabled" if busy else "normal")
        self.add_queue_button.configure(
            state="normal"
            if (
                bool(self._items["fetched"])
                and bool(selected_fetched)
            )
            else "disabled"
        )
        running_selected = any(
            status["upload_outcomes"].get(code) == "running"
            for code in selected_queue
        )
        self.remove_queue_button.configure(
            state="normal"
            if selected_queue and not (state == "running" and running_selected)
            else "disabled"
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
                and state in {"failed", "stopped", "completed"}
                and bool(retryable)
            )
            else "disabled"
        )
        self.retry_button.configure(text=f"Retry remaining ({len(retryable)})")
        self.stop_button.configure(state="normal" if state == "running" else "disabled")
        has_tables = any(self._items[key] for key in self._items)
        self.reset_button.configure(state="normal" if not busy and has_tables else "disabled")

    def _init_field_mapping_state(self) -> None:
        self._field_mapping = field_mapping.load_mapping()
        self.map_profile_name = tk.StringVar(
            value=self._field_mapping.get("profile_name", field_mapping.DEFAULT_PROFILE_NAME)
        )
        src_cfg = self._field_mapping.get("source_config") or {}
        dst_cfg = self._field_mapping.get("destination_config") or {}
        self.map_src_base = tk.StringVar(value=str(src_cfg.get("base_url", "https://skybuybd.com")))
        self.map_src_route = tk.StringVar(value=str(src_cfg.get("route", "/product/{id}")))
        self.map_src_id = tk.StringVar(value=str(src_cfg.get("sample_id", "")))
        self.map_dst_base = tk.StringVar(value=str(dst_cfg.get("base_url", "https://cn2bd.com/owner")))
        self.map_dst_route = tk.StringVar(value=str(dst_cfg.get("route", "/products/create")))
        self.map_dst_id = tk.StringVar(value=str(dst_cfg.get("sample_id", "")))

        self.map_src_filter = tk.StringVar(value="")
        self.map_dst_filter = tk.StringVar(value="")
        self.map_shop_name = tk.StringVar(value=self._field_mapping.get("shop_name", "China"))
        self.map_shop_code = tk.StringVar(value=self._field_mapping.get("shop_code", "SKY"))
        self.map_auto_create_shop = tk.BooleanVar(
            value=bool(self._field_mapping.get("auto_create_shop", True))
        )
        self.map_exclude_internal_specs = tk.BooleanVar(
            value=bool(self._field_mapping.get("exclude_internal_specs", True))
        )
        self.map_include_seller_specs = tk.BooleanVar(
            value=bool(self._field_mapping.get("include_seller_in_specs", False))
        )
        self.map_include_seller_ratings = tk.BooleanVar(
            value=bool(self._field_mapping.get("include_seller_ratings_in_specs", False))
        )

        self._map_pending_source: str | None = None
        self._map_fetching = False
        self._map_drawer_open = tk.BooleanVar(value=False)
        self._map_drawer_body: ttk.Frame | None = None
        self._map_drawer_btn: ttk.Button | None = None

        self._mapping_selected_key = tk.StringVar(value="")
        self._mapping_selected_label = tk.StringVar(
            value="Click a Source field (left), then a Destination field (right) to connect"
        )
        self._mapping_row_enabled = tk.BooleanVar(value=True)
        self._mapping_row_source = tk.StringVar(value="(auto)")
        self._mapping_row_transform = tk.StringVar(value="auto")
        self._mapping_status = tk.StringVar(value="")

        self._mapping_table: ttk.Treeview | None = None
        self._map_src_list: tk.Listbox | None = None
        self._map_dst_list: tk.Listbox | None = None
        self._map_canvas: tk.Canvas | None = None
        self._map_profile_combo: ttk.Combobox | None = None
        self._map_visible_src: list[dict[str, str]] = []
        self._map_visible_dst: list[dict[str, Any]] = []

    def _build_mapping_page(self, parent: ttk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(2, weight=3)
        parent.grid_rowconfigure(3, weight=2)

        # Row 0: Profile bar (selector, New, Save, Delete, Export JSON, Import JSON)
        pbar = ttk.Frame(parent, padding=(10, 6), style="Surface.TFrame")
        pbar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(pbar, text="PROFILE", style="SurfaceMicro.TLabel").pack(side="left", padx=(0, 8))
        self._map_profile_combo = ttk.Combobox(
            pbar,
            textvariable=self.map_profile_name,
            values=field_mapping.list_profiles(),
            state="readonly",
            width=22,
        )
        self._map_profile_combo.pack(side="left", padx=(0, 6))
        self._map_profile_combo.bind("<<ComboboxSelected>>", self._on_profile_selected)
        ttk.Button(pbar, text="+ New", style="Subtle.TButton", command=self._new_mapping_profile).pack(side="left", padx=(0, 4))
        ttk.Button(pbar, text="Save profile", style="StepSearch.TButton", command=self._save_field_mapping).pack(side="left", padx=(0, 4))
        ttk.Button(pbar, text="Delete", style="DangerOutline.TButton", command=self._delete_mapping_profile).pack(side="left", padx=(0, 10))
        ttk.Button(pbar, text="↑ Export JSON", style="Subtle.TButton", command=self._export_mapping_profile).pack(side="left", padx=(0, 4))
        ttk.Button(pbar, text="↓ Import JSON", style="Subtle.TButton", command=self._import_mapping_profile).pack(side="left", padx=(0, 10))
        self._map_drawer_btn = ttk.Button(
            pbar, text="▸ Shop & spec rules", style="Subtle.TButton", command=self._toggle_map_drawer
        )
        self._map_drawer_btn.pack(side="right")

        # Row 1: Collapsible Shop & Spec Hygiene drawer + Source/Dest route cards
        top_stack = ttk.Frame(parent)
        top_stack.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        top_stack.grid_columnconfigure(0, weight=1)
        top_stack.grid_columnconfigure(1, weight=1)

        drawer = ttk.Frame(top_stack, padding=(12, 8), style="Card.TFrame")
        self._map_drawer_body = drawer
        drawer.grid_columnconfigure(0, weight=1)
        drawer.grid_columnconfigure(1, weight=1)
        shop_col = ttk.Frame(drawer, style="CardInner.TFrame")
        shop_col.grid(row=0, column=0, sticky="nw", padx=(0, 12))
        s_row = ttk.Frame(shop_col, style="CardInner.TFrame")
        s_row.pack(anchor="w")
        ttk.Label(s_row, text="Shop name", style="CardBold.TLabel").pack(side="left", padx=(0, 4))
        ttk.Entry(s_row, textvariable=self.map_shop_name, width=16).pack(side="left", padx=(0, 10))
        ttk.Label(s_row, text="Code", style="CardBold.TLabel").pack(side="left", padx=(0, 4))
        ttk.Entry(s_row, textvariable=self.map_shop_code, width=8).pack(side="left")
        ttk.Checkbutton(
            shop_col, text="Auto-check & create missing shop on destination",
            variable=self.map_auto_create_shop, style="Card.TCheckbutton",
        ).pack(anchor="w", pady=(4, 0))

        spec_col = ttk.Frame(drawer, style="CardInner.TFrame")
        spec_col.grid(row=0, column=1, sticky="nw")
        ttk.Checkbutton(
            spec_col, text="Exclude internal IDs from Specifications (SKU, Shop/Vendor/Product ID)",
            variable=self.map_exclude_internal_specs, style="Card.TCheckbutton",
        ).pack(anchor="w")
        ttk.Checkbutton(
            spec_col, text="Include Seller ID / Store token in Specifications",
            variable=self.map_include_seller_specs, style="Card.TCheckbutton",
        ).pack(anchor="w")
        ttk.Checkbutton(
            spec_col, text="Include Seller ratings in Specifications",
            variable=self.map_include_seller_ratings, style="Card.TCheckbutton",
        ).pack(anchor="w")

        # Source Endpoint Card (Left)
        src_card = ttk.Labelframe(top_stack, text="  Source website (fetch fields by ID)  ", padding=(10, 6), style="Card.TLabelframe")
        src_card.grid(row=1, column=0, sticky="ew", padx=(0, 4))
        src_card.grid_columnconfigure(1, weight=1)
        ttk.Label(src_card, text="Base URL", style="CardMuted.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(src_card, textvariable=self.map_src_base).grid(row=0, column=1, columnspan=3, sticky="ew", pady=(0, 3))
        ttk.Label(src_card, text="Route", style="CardMuted.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(src_card, textvariable=self.map_src_route, width=22).grid(row=1, column=1, sticky="ew", padx=(0, 6))
        ttk.Entry(src_card, textvariable=self.map_src_id, width=14).grid(row=1, column=2, sticky="ew", padx=(0, 6))
        ttk.Button(
            src_card, text="Fetch fields", style="StepFetch.TButton", command=self._fetch_source_fields_clicked
        ).grid(row=1, column=3, sticky="e")

        # Destination Endpoint Card (Right)
        dst_card = ttk.Labelframe(top_stack, text="  Destination website (fetch form fields)  ", padding=(10, 6), style="Card.TLabelframe")
        dst_card.grid(row=1, column=1, sticky="ew", padx=(4, 0))
        dst_card.grid_columnconfigure(1, weight=1)
        ttk.Label(dst_card, text="Base URL", style="CardMuted.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(dst_card, textvariable=self.map_dst_base).grid(row=0, column=1, columnspan=3, sticky="ew", pady=(0, 3))
        ttk.Label(dst_card, text="Route", style="CardMuted.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(dst_card, textvariable=self.map_dst_route, width=22).grid(row=1, column=1, sticky="ew", padx=(0, 6))
        ttk.Entry(dst_card, textvariable=self.map_dst_id, width=14).grid(row=1, column=2, sticky="ew", padx=(0, 6))
        ttk.Button(
            dst_card, text="Fetch fields", style="StepFetch.TButton", command=self._fetch_dest_fields_clicked
        ).grid(row=1, column=3, sticky="e")

        # Row 2: Interactive Side-by-Side Mapper (Source List | Bezier Connector Canvas | Dest List)
        mapper = ttk.Labelframe(
            parent,
            text="  Side-by-side field connector (click Source → click Destination to link)  ",
            padding=(10, 6),
            style="Card.TLabelframe",
        )
        mapper.grid(row=2, column=0, sticky="nsew", pady=(0, 6))
        mapper.grid_columnconfigure(0, weight=5)
        mapper.grid_columnconfigure(1, weight=3)
        mapper.grid_columnconfigure(2, weight=5)
        mapper.grid_rowconfigure(1, weight=1)

        src_hdr = ttk.Frame(mapper, style="CardInner.TFrame")
        src_hdr.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        src_hdr.grid_columnconfigure(1, weight=1)
        ttk.Label(src_hdr, text="SOURCE FIELDS", style="CardMicro.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        src_search = ttk.Entry(src_hdr, textvariable=self.map_src_filter)
        src_search.grid(row=0, column=1, sticky="ew")
        self.map_src_filter.trace_add("write", lambda *_: self._render_mapping_side_lists())

        ttk.Label(mapper, text="LIVE LINKS", style="CardMicro.TLabel", anchor="center").grid(row=0, column=1, pady=(0, 4))

        dst_hdr = ttk.Frame(mapper, style="CardInner.TFrame")
        dst_hdr.grid(row=0, column=2, sticky="ew", pady=(0, 4))
        dst_hdr.grid_columnconfigure(1, weight=1)
        ttk.Label(dst_hdr, text="DESTINATION FIELDS", style="CardMicro.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        dst_search = ttk.Entry(dst_hdr, textvariable=self.map_dst_filter)
        dst_search.grid(row=0, column=1, sticky="ew")
        self.map_dst_filter.trace_add("write", lambda *_: self._render_mapping_side_lists())

        # Left listbox + scrollbar
        src_wrap = ttk.Frame(mapper, style="CardInner.TFrame")
        src_wrap.grid(row=1, column=0, sticky="nsew")
        src_wrap.grid_rowconfigure(0, weight=1)
        src_wrap.grid_columnconfigure(0, weight=1)
        self._map_src_list = tk.Listbox(src_wrap, exportselection=False, activestyle="none", highlightthickness=1, bd=0, font=("TkDefaultFont", 9))
        src_sb = ttk.Scrollbar(src_wrap, orient="vertical", command=self._map_src_list.yview)
        self._map_src_list.configure(yscrollcommand=lambda a, b: (src_sb.set(a, b), self._draw_connection_lines()))
        self._map_src_list.grid(row=0, column=0, sticky="nsew")
        src_sb.grid(row=0, column=1, sticky="ns")
        self._map_src_list.bind("<<ListboxSelect>>", self._on_src_field_pick)
        self._map_src_list.bind("<MouseWheel>", lambda _e: self.after_idle(self._draw_connection_lines))

        # Center live connector canvas
        self._map_canvas = tk.Canvas(mapper, width=180, highlightthickness=0, bd=0)
        self._map_canvas.grid(row=1, column=1, sticky="nsew", padx=2)
        self._map_canvas.bind("<Configure>", lambda _e: self._draw_connection_lines())

        # Right listbox + scrollbar
        dst_wrap = ttk.Frame(mapper, style="CardInner.TFrame")
        dst_wrap.grid(row=1, column=2, sticky="nsew")
        dst_wrap.grid_rowconfigure(0, weight=1)
        dst_wrap.grid_columnconfigure(0, weight=1)
        self._map_dst_list = tk.Listbox(dst_wrap, exportselection=False, activestyle="none", highlightthickness=1, bd=0, font=("TkDefaultFont", 9))
        dst_sb = ttk.Scrollbar(dst_wrap, orient="vertical", command=self._map_dst_list.yview)
        self._map_dst_list.configure(yscrollcommand=lambda a, b: (dst_sb.set(a, b), self._draw_connection_lines()))
        self._map_dst_list.grid(row=0, column=0, sticky="nsew")
        dst_sb.grid(row=0, column=1, sticky="ns")
        self._map_dst_list.bind("<<ListboxSelect>>", self._on_dst_field_pick)
        self._map_dst_list.bind("<MouseWheel>", lambda _e: self.after_idle(self._draw_connection_lines))

        # Row 3: Active connections table + rule editor
        card = ttk.Labelframe(
            parent, text="  Active connections (double-click to toggle · Delete to unlink)  ", padding=(10, 6), style="Card.TLabelframe"
        )
        card.grid(row=3, column=0, sticky="nsew")
        card.grid_rowconfigure(0, weight=1)
        card.grid_columnconfigure(0, weight=1)

        tw = ttk.Frame(card, style="CardInner.TFrame")
        tw.grid(row=0, column=0, sticky="nsew")
        tw.grid_rowconfigure(0, weight=1)
        tw.grid_columnconfigure(0, weight=1)
        cols = ("sl", "enabled", "source", "arrow", "destination", "transform")
        tree = ttk.Treeview(tw, columns=cols, show="headings", style="Compact.Treeview")
        for col, lbl, w, stretch, anchor in (
            ("sl", "SL", 40, False, "center"),
            ("enabled", "On", 64, False, "center"),
            ("source", "Source Field", 210, True, "w"),
            ("arrow", "→", 34, False, "center"),
            ("destination", "Destination Field", 210, True, "w"),
            ("transform", "Transform", 100, False, "center"),
        ):
            tree.heading(col, text=lbl)
            tree.column(col, width=w, minwidth=32, stretch=stretch, anchor=anchor)
        vsb = ttk.Scrollbar(tw, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        tree.bind("<<TreeviewSelect>>", self._on_mapping_row_selected)
        tree.bind("<Double-1>", self._toggle_mapping_row)
        tree.bind("<Delete>", lambda _e: self._remove_mapping_connection())
        self._bind_smooth_scroll(tree)
        self._mapping_table = tree

        ed = ttk.Frame(card, style="CardInner.TFrame")
        ed.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(ed, textvariable=self._mapping_selected_label, style="CardBold.TLabel").pack(side="left", padx=(0, 10))
        ttk.Checkbutton(ed, text="Enabled", variable=self._mapping_row_enabled, style="Card.TCheckbutton").pack(side="left", padx=(0, 8))
        ttk.Label(ed, text="Transform:", style="CardMuted.TLabel").pack(side="left", padx=(0, 4))
        ttk.Combobox(
            ed, textvariable=self._mapping_row_transform, values=field_mapping.TRANSFORMS, state="readonly", width=11
        ).pack(side="left", padx=(0, 6))
        ttk.Button(ed, text="Apply rule", style="Subtle.TButton", command=self._apply_mapping_row).pack(side="left", padx=(0, 4))
        ttk.Button(ed, text="Unlink", style="DangerOutline.TButton", command=self._remove_mapping_connection).pack(side="left", padx=(0, 8))
        ttk.Button(ed, text="Reset defaults", style="Subtle.TButton", command=self._reset_field_mapping).pack(side="left", padx=(0, 8))
        ttk.Label(ed, textvariable=self._mapping_status, style="CardMuted.TLabel").pack(side="left")

    def _toggle_map_drawer(self) -> None:
        if self._map_drawer_body is None or self._map_drawer_btn is None:
            return
        opened = not self._map_drawer_open.get()
        self._map_drawer_open.set(opened)
        if opened:
            self._map_drawer_body.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
            self._map_drawer_btn.configure(text="▾ Shop & spec rules")
        else:
            self._map_drawer_body.grid_remove()
            self._map_drawer_btn.configure(text="▸ Shop & spec rules")

    def _display_field_mapping(self) -> None:
        self.map_profile_name.set(self._field_mapping.get("profile_name", field_mapping.DEFAULT_PROFILE_NAME))
        if self._map_profile_combo is not None:
            self._map_profile_combo.configure(values=field_mapping.list_profiles())
        src_cfg = self._field_mapping.get("source_config") or {}
        dst_cfg = self._field_mapping.get("destination_config") or {}
        self.map_src_base.set(str(src_cfg.get("base_url", "https://skybuybd.com")))
        self.map_src_route.set(str(src_cfg.get("route", "/product/{id}")))
        self.map_src_id.set(str(src_cfg.get("sample_id", "")))
        self.map_dst_base.set(str(dst_cfg.get("base_url", "https://cn2bd.com/owner")))
        self.map_dst_route.set(str(dst_cfg.get("route", "/products/create")))
        self.map_dst_id.set(str(dst_cfg.get("sample_id", "")))
        self.map_shop_name.set(self._field_mapping.get("shop_name", "China"))
        self.map_shop_code.set(self._field_mapping.get("shop_code", "SKY"))
        self.map_auto_create_shop.set(bool(self._field_mapping.get("auto_create_shop", True)))
        self.map_exclude_internal_specs.set(bool(self._field_mapping.get("exclude_internal_specs", True)))
        self.map_include_seller_specs.set(bool(self._field_mapping.get("include_seller_in_specs", False)))
        self.map_include_seller_ratings.set(bool(self._field_mapping.get("include_seller_ratings_in_specs", False)))
        self._render_mapping_side_lists()
        self._render_connections_table()
        self._style_mapping_widgets()

    def _style_mapping_widgets(self) -> None:
        p = _THEMES[self._theme_name]
        for lb in (self._map_src_list, self._map_dst_list):
            if lb is None:
                continue
            try:
                lb.configure(
                    background=p["card_bg"],
                    foreground=p["row_fg"],
                    selectbackground=p["sel_bg"],
                    selectforeground=p["sel_fg"],
                    highlightbackground=p["hairline"],
                    highlightcolor=p["focus_ring"],
                )
            except tk.TclError:
                pass
        if self._map_canvas is not None:
            try:
                self._map_canvas.configure(background=p["card_bg"])
            except tk.TclError:
                pass
        self._draw_connection_lines()

    def _render_mapping_side_lists(self) -> None:
        q_src = self.map_src_filter.get().strip().casefold()
        q_dst = self.map_dst_filter.get().strip().casefold()
        conns = self._field_mapping.get("connections") or []
        linked_src = {str(c.get("source")) for c in conns if isinstance(c, dict) and c.get("enabled", True)}
        linked_dst = {str(c.get("destination")) for c in conns if isinstance(c, dict) and c.get("enabled", True)}

        self._map_visible_src = [
            f for f in (self._field_mapping.get("source_fields") or [])
            if not q_src or q_src in str(f.get("path", "")).casefold() or q_src in str(f.get("sample", "")).casefold()
        ]
        self._map_visible_dst = [
            f for f in (self._field_mapping.get("destination_fields") or [])
            if not q_dst or q_dst in str(f.get("id", "")).casefold() or q_dst in str(f.get("label", "")).casefold()
        ]
        if self._map_src_list is not None:
            self._map_src_list.delete(0, "end")
            for item in self._map_visible_src:
                path = str(item.get("path", ""))
                dot = "●" if path in linked_src else "○"
                sample = str(item.get("sample", ""))
                suffix = f"  ({sample[:28]})" if sample else ""
                self._map_src_list.insert("end", f" {dot} {path}{suffix}")
        if self._map_dst_list is not None:
            self._map_dst_list.delete(0, "end")
            for item in self._map_visible_dst:
                fid = str(item.get("id", ""))
                lbl = str(item.get("label", fid))
                req = " *" if item.get("required") else ""
                dot = "●" if fid in linked_dst else "○"
                self._map_dst_list.insert("end", f" {dot} {lbl}{req}  [{fid}]")
        self._draw_connection_lines()

    def _draw_connection_lines(self) -> None:
        canvas = self._map_canvas
        if canvas is None or self._map_src_list is None or self._map_dst_list is None:
            return
        try:
            canvas.delete("all")
            w = max(80, canvas.winfo_width())
            h = max(80, canvas.winfo_height())
        except tk.TclError:
            return
        p = _THEMES[self._theme_name]
        src_index = {str(item.get("path")): i for i, item in enumerate(self._map_visible_src)}
        dst_index = {str(item.get("id")): i for i, item in enumerate(self._map_visible_dst)}
        selected_key = self._mapping_selected_key.get()
        for conn in (self._field_mapping.get("connections") or []):
            if not isinstance(conn, dict):
                continue
            src = str(conn.get("source", ""))
            dst = str(conn.get("destination", ""))
            if src not in src_index or dst not in dst_index:
                continue
            sb = self._map_src_list.bbox(src_index[src])
            db = self._map_dst_list.bbox(dst_index[dst])
            if not sb or not db:
                continue
            y1 = sb[1] + sb[3] / 2
            y2 = db[1] + db[3] / 2
            if not (0 <= y1 <= h or 0 <= y2 <= h):
                continue
            enabled = bool(conn.get("enabled", True))
            is_sel = f"{src}=>{dst}" == selected_key
            color = p["focus_ring"] if is_sel else (p["pbar_info"] if enabled else p["disabled_fg"])
            width = 3 if is_sel else (2 if enabled else 1)
            dash = () if enabled else (4, 3)
            canvas.create_line(
                2, y1, w * 0.42, y1, w * 0.58, y2, w - 2, y2,
                smooth=True, fill=color, width=width, dash=dash,
            )
            canvas.create_oval(0, y1 - 3, 6, y1 + 3, fill=color, outline=color)
            canvas.create_oval(w - 6, y2 - 3, w, y2 + 3, fill=color, outline=color)

    def _on_src_field_pick(self, _event: Any = None) -> None:
        if self._map_src_list is None:
            return
        sel = self._map_src_list.curselection()
        if not sel or sel[0] >= len(self._map_visible_src):
            return
        path = str(self._map_visible_src[sel[0]].get("path", ""))
        self._map_pending_source = path
        self._mapping_selected_label.set(f"Source selected: {path} — now click a Destination field →")

    def _on_dst_field_pick(self, _event: Any = None) -> None:
        if self._map_dst_list is None or not self._map_pending_source:
            return
        sel = self._map_dst_list.curselection()
        if not sel or sel[0] >= len(self._map_visible_dst):
            return
        dst_id = str(self._map_visible_dst[sel[0]].get("id", ""))
        self.add_field_connection(self._map_pending_source, dst_id)
        self._map_pending_source = None

    def add_field_connection(self, source: str, destination: str, transform: str = "auto") -> None:
        conns = self._field_mapping.setdefault("connections", [])
        key = f"{source}=>{destination}"
        for existing in conns:
            if existing.get("source") == source and existing.get("destination") == destination:
                existing["enabled"] = True
                self._mapping_status.set(f"Connection already exists: {source} → {destination}")
                break
        else:
            conns.append({"source": source, "destination": destination, "transform": transform, "enabled": True})
            self._mapping_status.set(f"Linked {source} → {destination} (unsaved)")
        self._mapping_selected_key.set(key)
        field_mapping._sync_fields_from_connections(self._field_mapping)
        self._render_mapping_side_lists()
        self._render_connections_table()
        if self._mapping_table is not None and self._mapping_table.exists(key):
            self._mapping_table.selection_set(key)

    def _render_connections_table(self) -> None:
        if self._mapping_table is None:
            return
        self._mapping_table.delete(*self._mapping_table.get_children())
        conns = self._field_mapping.get("connections") or []
        for idx, conn in enumerate(conns, start=1):
            src = str(conn.get("source", ""))
            dst = str(conn.get("destination", ""))
            enabled = bool(conn.get("enabled", True))
            key = f"{src}=>{dst}"
            self._mapping_table.insert(
                "", "end", iid=key,
                values=(idx, "Yes ✓" if enabled else "Off", src, "→", dst, str(conn.get("transform", "auto"))),
                tags=("even" if idx % 2 == 1 else "odd",) if enabled else ("skipped",),
            )

    def _find_conn(self, key: str) -> dict[str, Any] | None:
        for conn in (self._field_mapping.get("connections") or []):
            if f"{conn.get('source')}=>{conn.get('destination')}" == key:
                return conn
            if str(conn.get("destination")) == key:
                return conn
        return None

    def _on_mapping_row_selected(self, _event: Any = None) -> None:
        if self._mapping_table is None:
            return
        sel = self._mapping_table.selection()
        if not sel:
            return
        key = sel[0]
        conn = self._find_conn(key)
        if conn is None:
            return
        self._mapping_selected_key.set(f"{conn.get('source')}=>{conn.get('destination')}")
        self._mapping_selected_label.set(f"{conn.get('source')} → {conn.get('destination')}")
        self._mapping_row_enabled.set(bool(conn.get("enabled", True)))
        self._mapping_row_source.set(str(conn.get("source", "(auto)")))
        self._mapping_row_transform.set(str(conn.get("transform", "auto")))
        self._draw_connection_lines()

    def _toggle_mapping_row(self, _event: Any = None) -> None:
        if self._mapping_table is None:
            return
        sel = self._mapping_table.selection()
        if not sel:
            return
        conn = self._find_conn(sel[0])
        if conn is None:
            return
        conn["enabled"] = not bool(conn.get("enabled", True))
        field_mapping._sync_fields_from_connections(self._field_mapping)
        self._render_mapping_side_lists()
        self._render_connections_table()
        self._mapping_status.set("Unsaved changes — click Save profile.")

    def _apply_mapping_row(self) -> None:
        key = self._mapping_selected_key.get()
        if not key:
            return
        conn = self._find_conn(key)
        if conn is None:
            return
        conn["enabled"] = bool(self._mapping_row_enabled.get())
        conn["transform"] = str(self._mapping_row_transform.get() or "auto")
        field_mapping._sync_fields_from_connections(self._field_mapping)
        self._render_mapping_side_lists()
        self._render_connections_table()
        self._mapping_status.set(f"Updated {conn.get('source')} → {conn.get('destination')} (unsaved)")

    def _remove_mapping_connection(self) -> None:
        key = self._mapping_selected_key.get()
        if not key:
            return
        conns = self._field_mapping.get("connections") or []
        self._field_mapping["connections"] = [
            c for c in conns if f"{c.get('source')}=>{c.get('destination')}" != key
        ]
        self._mapping_selected_key.set("")
        self._mapping_selected_label.set("Click a Source field (left), then a Destination field (right) to connect")
        field_mapping._sync_fields_from_connections(self._field_mapping)
        self._render_mapping_side_lists()
        self._render_connections_table()
        self._mapping_status.set("Unlinked — click Save profile to persist.")

    def _collect_field_mapping(self) -> dict[str, Any]:
        payload = {
            "profile_name": self.map_profile_name.get().strip() or field_mapping.DEFAULT_PROFILE_NAME,
            "source_config": {
                "base_url": self.map_src_base.get().strip(),
                "route": self.map_src_route.get().strip(),
                "sample_id": self.map_src_id.get().strip(),
            },
            "destination_config": {
                "base_url": self.map_dst_base.get().strip(),
                "route": self.map_dst_route.get().strip(),
                "sample_id": self.map_dst_id.get().strip(),
            },
            "shop_name": self.map_shop_name.get().strip(),
            "shop_code": self.map_shop_code.get().strip().upper(),
            "auto_create_shop": bool(self.map_auto_create_shop.get()),
            "exclude_internal_specs": bool(self.map_exclude_internal_specs.get()),
            "include_seller_in_specs": bool(self.map_include_seller_specs.get()),
            "include_seller_ratings_in_specs": bool(self.map_include_seller_ratings.get()),
            "source_fields": list(self._field_mapping.get("source_fields") or []),
            "destination_fields": list(self._field_mapping.get("destination_fields") or []),
            "connections": list(self._field_mapping.get("connections") or []),
            "fields": dict(self._field_mapping.get("fields") or {}),
        }
        return field_mapping.validate_mapping(payload)

    def _on_profile_selected(self, _event: Any = None) -> None:
        name = self.map_profile_name.get().strip()
        if not name:
            return
        self._field_mapping = field_mapping.load_profile(name)
        self._display_field_mapping()
        self._mapping_status.set(f"Loaded profile '{name}'.")

    def _new_mapping_profile(self) -> None:
        name = simpledialog.askstring("New mapping profile", "Enter profile name (e.g. alibaba-to-shopify):", parent=self)
        if not name:
            return
        slug = field_mapping.slugify_profile_name(name)
        data = field_mapping.default_mapping()
        data["profile_name"] = slug
        data["connections"] = []
        self._field_mapping = field_mapping.save_profile(data)
        self._display_field_mapping()
        self._mapping_status.set(f"Created profile '{slug}'.")

    def _delete_mapping_profile(self) -> None:
        name = self.map_profile_name.get().strip()
        if name == field_mapping.DEFAULT_PROFILE_NAME:
            self._show_message(f"Cannot delete default profile '{name}'.")
            return
        if not messagebox.askyesno("Delete profile", f"Delete mapping profile '{name}'?", parent=self):
            return
        field_mapping.delete_profile(name)
        self._field_mapping = field_mapping.load_profile(field_mapping.DEFAULT_PROFILE_NAME)
        self._display_field_mapping()
        self._mapping_status.set(f"Deleted profile '{name}'.")

    def _save_field_mapping(self) -> None:
        try:
            self._field_mapping = field_mapping.save_profile(self._collect_field_mapping())
        except (OSError, ValueError) as error:
            self._mapping_status.set(str(error))
            self._show_message(f"Could not save profile: {error}")
            return
        self._display_field_mapping()
        self._mapping_status.set(f"Saved profile '{self._field_mapping['profile_name']}'.")
        self._show_message(f"Mapping profile '{self._field_mapping['profile_name']}' saved.")

    def _export_mapping_profile(self) -> None:
        name = self.map_profile_name.get().strip() or "mapping"
        path = filedialog.asksaveasfilename(
            parent=self,
            title="Export field mapping profile",
            defaultextension=".json",
            initialfile=f"{name}.json",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            field_mapping.export_profile(self._collect_field_mapping(), Path(path))
        except (OSError, ValueError) as error:
            self._mapping_status.set(f"Export failed: {error}")
            return
        self._mapping_status.set(f"Exported to {Path(path).name}.")
        self._show_message(f"Exported mapping profile to {path}.")

    def _import_mapping_profile(self) -> None:
        path = filedialog.askopenfilename(
            parent=self,
            title="Import field mapping profile",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            self._field_mapping = field_mapping.import_profile(Path(path))
        except (OSError, ValueError) as error:
            self._mapping_status.set(f"Import failed: {error}")
            self._show_message(f"Could not import mapping: {error}")
            return
        self._display_field_mapping()
        self._mapping_status.set(f"Imported profile '{self._field_mapping['profile_name']}'.")
        self._show_message(f"Imported mapping profile '{self._field_mapping['profile_name']}'.")

    def _fetch_source_fields_clicked(self) -> None:
        if self._map_fetching:
            return
        self._map_fetching = True
        cfg = {
            "base_url": self.map_src_base.get().strip(),
            "route": self.map_src_route.get().strip(),
            "sample_id": self.map_src_id.get().strip(),
        }
        self._mapping_status.set("Fetching source fields...")

        def _worker() -> None:
            try:
                fields = field_mapping.fetch_source_fields(cfg)
            except Exception as exc:
                self._ui_callbacks.put(lambda e=exc: self._finish_fetch_source(None, str(e)))
                return
            self._ui_callbacks.put(lambda f=fields: self._finish_fetch_source(f, ""))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_fetch_source(self, fields: list[dict[str, str]] | None, error: str) -> None:
        self._map_fetching = False
        if error or not fields:
            self._mapping_status.set(f"Source fetch failed: {error or 'no fields found'}")
            return
        self._field_mapping["source_fields"] = fields
        self._render_mapping_side_lists()
        self._mapping_status.set(f"Fetched {len(fields)} source field(s).")

    def _fetch_dest_fields_clicked(self) -> None:
        if self._map_fetching:
            return
        self._map_fetching = True
        cfg = {
            "base_url": self.map_dst_base.get().strip(),
            "route": self.map_dst_route.get().strip(),
            "sample_id": self.map_dst_id.get().strip(),
        }
        user = self.username.get().strip() or None
        pw = self.password.get() or None
        self._mapping_status.set("Fetching destination fields...")

        def _worker() -> None:
            try:
                fields = field_mapping.fetch_destination_fields(cfg, username=user, password=pw)
            except Exception as exc:
                self._ui_callbacks.put(lambda e=exc: self._finish_fetch_dest(None, str(e)))
                return
            self._ui_callbacks.put(lambda f=fields: self._finish_fetch_dest(f, ""))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_fetch_dest(self, fields: list[dict[str, Any]] | None, error: str) -> None:
        self._map_fetching = False
        if error or not fields:
            self._mapping_status.set(f"Destination fetch failed: {error or 'no fields found'}")
            return
        self._field_mapping["destination_fields"] = fields
        self._render_mapping_side_lists()
        self._mapping_status.set(f"Fetched {len(fields)} destination field(s).")

    def _reset_field_mapping(self) -> None:
        name = self.map_profile_name.get().strip() or field_mapping.DEFAULT_PROFILE_NAME
        self._field_mapping = field_mapping.default_mapping()
        self._field_mapping["profile_name"] = name
        self._display_field_mapping()
        self._mapping_status.set("Defaults restored — click Save profile to persist.")

    @staticmethod
    def _safe_limit(variable: tk.IntVar, default: int) -> int:
        try:
            return worker_ui.parse_limit(variable.get(), "Limit", MAX_PRODUCTS)
        except (ValueError, tk.TclError):
            return default

    def _append_log(self, line: str) -> None:
        normalized = line.rstrip()
        lower = normalized.casefold()
        if lower.startswith(("error:", "failed", "exception", "traceback")):
            tag = "error"
        elif lower.startswith("warning:"):
            tag = "warning"
        elif lower.startswith(("created product:", "sync complete:", "product outcome:")) and "| failed" not in lower:
            tag = "skipped" if "| skipped" in lower else "success"
        elif "| failed" in lower:
            tag = "error"
        elif lower.startswith(("checking cn2bd", "uploaded product image", "info:")):
            tag = "info"
        else:
            tag = ""
        self.logs.configure(state="normal")
        self.logs.insert("end", normalized + "\n", tag)
        self._log_line_count += 1
        if self._log_line_count > MAX_DESKTOP_LOG_LINES:
            overflow = self._log_line_count - MAX_DESKTOP_LOG_LINES
            self.logs.delete("1.0", f"{overflow + 1}.0")
            self._log_line_count -= overflow
        self.logs.configure(state="disabled")
        self.logs.see("end")

    def _clear_visible_logs(self) -> None:
        entries = self.controller.logs_after(self._log_cursor)
        if entries:
            self._log_cursor = max(int(entry["id"]) for entry in entries)
        self.logs.configure(state="normal")
        self.logs.delete("1.0", "end")
        self.logs.configure(state="disabled")
        self._log_line_count = 0
        self._show_message("Cleared visible output only; persistent error logs were retained.")

    def _show_message(self, message: str) -> None:
        self._message_text.set(message)

    def _close(self) -> None:
        self._closing = True
        if self._poll_job is not None:
            try:
                self.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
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
