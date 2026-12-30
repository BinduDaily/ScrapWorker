#!/usr/bin/env python3
"""Local web interface for selecting, fetching, and uploading SkyBuy products."""

import argparse
import json
import os
import posixpath
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import scraper
import sku_matrix
import sync_cn2bd


ROOT = Path(__file__).resolve().parent
LOG_LIMIT = 5000
BODY_LIMIT = 16 * 1024
SEARCH_RESULTS_LIMIT = 40
FETCH_WORKERS = 4
REQUEST_TIMEOUT = 20
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024
THUMBNAIL_CONCURRENCY = 4
_THUMBNAIL_SEMAPHORE = threading.BoundedSemaphore(THUMBNAIL_CONCURRENCY)
HANDLER_SOCKET_TIMEOUT = 30
MAX_UI_LOG_LINES = 5000
UPLOADED_HISTORY_PATH = (
    Path.home() / ".config" / "cn2bd-worker" / "uploaded_history.json"
)


def short_outcome_reason(reason: str, limit: int = 90) -> str:
    """Turn verbose worker error lines into a concise, readable summary."""
    text = " ".join(str(reason or "").split())
    for prefix in ("Error:", "SyncError:", "ValueError:"):
        if text.casefold().startswith(prefix.casefold()):
            text = text[len(prefix):].strip()
    if text.startswith("Product SKU ") and " failed:" in text:
        text = text.split(" failed:", 1)[1].strip()
        for prefix in ("SyncError:", "ValueError:"):
            if text.casefold().startswith(prefix.casefold()):
                text = text[len(prefix):].strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


_HISTORY_CACHE: dict[Path, tuple[int, int, dict[str, dict[str, Any]]]] = {}


def load_uploaded_history(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load persistently recorded uploaded/skipped products keyed by SkyBuy code."""
    history_path = (Path(path) if path is not None else UPLOADED_HISTORY_PATH).resolve()
    try:
        st = history_path.stat()
    except OSError:
        _HISTORY_CACHE.pop(history_path, None)
        return {}
    cached = _HISTORY_CACHE.get(history_path)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return {k: dict(v) for k, v in cached[2].items()}
    try:
        data = json.loads(history_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    parsed = {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}
    _HISTORY_CACHE[history_path] = (st.st_mtime_ns, st.st_size, parsed)
    return {k: dict(v) for k, v in parsed.items()}


def save_uploaded_history(
    history: dict[str, dict[str, Any]], path: Path | None = None
) -> Path:
    """Atomically save uploaded product history with mode 0o600."""
    history_path = Path(path) if path is not None else UPLOADED_HISTORY_PATH
    history_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(history, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=".uploaded_history.", dir=str(history_path.parent)
    )
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, history_path)
        os.chmod(history_path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return history_path

ENV_PATH = ROOT / ".env"
USER_ENV_PATH = Path.home() / ".config" / "cn2bd-worker" / ".env"
_ENV_FIELD_TO_KEY = {
    "base_url": "skybuy_base_url",
    "upload_url": "cn2bd_admin_url",
    "keyword": "skybuy_keyword",
    "username": "cn2bd_user_email",
    "password": "cn2bd_user_password",
}


def _unquote_env_value(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        inner = value[1:-1]
        if value[0] == '"':
            return (
                inner.replace('\\"', '"')
                .replace("\\\\", "\\")
            )
        return inner
    return value


def _format_env_value(value: str) -> str:
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        raise ValueError("Settings values cannot contain newlines or null bytes.")
    if value == "":
        return ""
    if any(ch.isspace() for ch in value) or any(ch in value for ch in ('#', '"', "'", "\\", "=")):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _atomic_write_env(target: Path, payload: bytes) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".env.", dir=str(target.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def load_env_config(path: Path | None = None) -> dict[str, str]:
    """Read supported connection fields from saved config; missing entries return ''."""
    if path is not None:
        env_path = Path(path)
    elif ENV_PATH.exists():
        env_path = ENV_PATH
    elif USER_ENV_PATH.exists():
        env_path = USER_ENV_PATH
    else:
        env_path = ENV_PATH
    raw_values: dict[str, str] = {}
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            raw_values[key.strip()] = _unquote_env_value(value)
    return {
        field: raw_values.get(env_key, "")
        for field, env_key in _ENV_FIELD_TO_KEY.items()
    }


def save_env_config(values: dict[str, str], path: Path | None = None) -> Path:
    """Create or atomically update saved connection settings (mode 0o600)."""
    env_path = Path(path) if path is not None else ENV_PATH
    updates: dict[str, str] = {}
    for field, env_key in _ENV_FIELD_TO_KEY.items():
        if field in values:
            raw = values[field]
            if not isinstance(raw, str):
                raise ValueError(f"{field} must be text.")
            updates[env_key] = _format_env_value(raw)
    if not updates:
        raise ValueError("No configuration values supplied.")

    read_source = env_path if env_path.exists() else (
        USER_ENV_PATH if path is None and USER_ENV_PATH.exists() else None
    )
    existing_lines: list[str] = (
        read_source.read_text(encoding="utf-8").splitlines()
        if read_source is not None
        else []
    )

    written_keys: set[str] = set()
    new_lines: list[str] = []
    for raw_line in existing_lines:
        stripped = raw_line.strip()
        candidate = stripped[7:].strip() if stripped.startswith("export ") else stripped
        if stripped and not stripped.startswith("#") and "=" in candidate:
            key = candidate.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key}={updates[key]}")
                written_keys.add(key)
                continue
        new_lines.append(raw_line)
    for key, formatted in updates.items():
        if key not in written_keys:
            new_lines.append(f"{key}={formatted}")

    payload = ("\n".join(new_lines) + "\n").encode("utf-8")
    try:
        return _atomic_write_env(env_path, payload)
    except PermissionError:
        if path is not None:
            raise
        return _atomic_write_env(USER_ENV_PATH, payload)


PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>CN2BD Worker Manager</title>
  <style>
    :root { color-scheme: light; font: 14px/1.45 system-ui, sans-serif; color: #172b4d; }
    * { box-sizing: border-box; }
    body { margin: 0; background: #f3f6fb; }
    main { max-width: 1700px; margin: 0 auto; padding: 10px 14px 18px; }
    h1, h2, h3, p { margin: 0; }
    h1 { font-size: 1.25rem; line-height: 1.2; }
    h2 { font-size: 1rem; }
    h3 { font-size: .78rem; color: #64748b; font-weight: 650; }
    .app-header { display: flex; justify-content: space-between; align-items: center;
      gap: 16px; padding: 2px 2px 10px; }
    .brand { display: flex; align-items: center; gap: 10px; }
    .brand-icon { display: grid; place-items: center; width: 34px; height: 34px;
      background: #e8efff; border-radius: 10px; color: #2456ce; font-size: 1.2rem; }
    .brand-copy p, .subtle, label small { color: #64748b; font-size: .78rem; }
    .version { display: inline-block; margin-left: 5px; padding: 1px 5px;
      border-radius: 6px; background: #eef2ff; color: #5264a4; font-size: .62rem; }
    .panel { margin: 8px 0; padding: 10px 12px; background: #fff;
      border: 1px solid #dfe6f0; border-radius: 9px; }
    details.panel > summary { cursor: pointer; font-weight: 700; list-style: none; }
    details.panel > summary::-webkit-details-marker { display: none; }
    .settings-summary { margin-left: 10px; color: #64748b; font-size: .75rem; font-weight: 450; }
    .config-bar { position: sticky; top: 0; z-index: 4; display: grid;
      grid-template-columns: 1.15fr 1.15fr .9fr 1fr 1fr; gap: 8px;
      padding: 9px 10px; background: #fff; border: 1px solid #dfe6f0;
      border-radius: 9px; box-shadow: 0 2px 8px #172b4d0b; }
    .settings-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px 12px; }
    .shell-body { display: grid; grid-template-columns: 190px minmax(0, 1fr);
      align-items: start; gap: 10px; }
    .sidebar { position: sticky; top: calc(var(--config-height, 82px) + 10px); display: grid; gap: 5px;
      padding: 8px; background: #fff; border: 1px solid #dfe6f0;
      border-radius: 9px; }
    .nav-badge { display: inline-block; margin-left: 6px; padding: 0 6px;
      border-radius: 9px; background: #dc3545; color: #fff;
      font-size: .65rem; font-weight: 700; line-height: 1.4; }
    .nav-badge[hidden] { display: none; }
    .sidebar-title { margin: 4px 6px; color: #64748b; font-size: .68rem;
      font-weight: 750; text-transform: uppercase; }
    .side-link { width: 100%; text-align: left; background: transparent;
      color: #40526b; border: 1px solid transparent; }
    .side-link[aria-current="page"] { color: #2456ce; background: #eaf0ff;
      border-color: #d7e2ff; }
    .main-view { min-width: 0; }
    .main-view[hidden] { display: none; }
    .view-heading { display: flex; align-items: center; justify-content: space-between;
      gap: 10px; margin: 8px 0; }
    label { display: block; min-width: 0; font-size: .76rem; font-weight: 650; }
    label small { display: block; min-height: 16px; font-weight: 400; }
    input, select { font: inherit; }
    .settings-grid input { width: 100%; height: 32px; margin-top: 3px; padding: 5px 8px;
      border: 1px solid #cbd5e1; border-radius: 5px; background: #fff; color: #172b4d; }
    .toolbar { display: grid; grid-template-columns: 1.2fr .8fr 1.3fr .8fr;
      gap: 8px; }
    .action-group { min-width: 0; padding: 7px 8px; border: 1px solid #e3e9f2;
      border-radius: 7px; }
    .action-group > small { display: block; margin-bottom: 5px; color: #64748b;
      font-size: .67rem; font-weight: 700; text-transform: uppercase; }
    .action-buttons { display: flex; flex-wrap: wrap; gap: 6px; }
    button { min-height: 30px; border: 0; border-radius: 5px; padding: 6px 9px;
      color: white; font: 650 .76rem/1.2 system-ui, sans-serif; cursor: pointer; }
    button:hover:not(:disabled) { filter: brightness(1.08); }
    button:disabled { opacity: .45; cursor: not-allowed; }
    .primary { background: #2857d5; }
    .secondary { background: #64748b; }
    .accent { background: #6841c6; }
    .success { background: #169b69; }
    .danger { background: #dc3545; }
    .quiet { background: #edf1f7; color: #334155; border: 1px solid #d7dfeb; }
    .status-grid { display: grid; grid-template-columns: .8fr 1.4fr 2fr;
      align-items: center; gap: 12px; }
    .status-cell { min-width: 0; }
    .status-cell small { display: block; color: #64748b; font-size: .68rem; font-weight: 650; }
    #state { display: inline-block; margin-top: 2px; padding: 2px 8px;
      border-radius: 12px; background: #eef2f7; color: #475569; font-weight: 700; }
    #state.state-idle { background: #eef2f7; color: #475569; }
    #state.state-results, #state.state-fetched { background: #e8efff; color: #2456ce; }
    #state.state-searching, #state.state-fetching, #state.state-running { background: #dbeafe; color: #1d4ed8; }
    #state.state-stopping, #state.state-stopped { background: #fff4d6; color: #8a5a00; }
    #state.state-completed { background: #e8f7ef; color: #138251; }
    #state.state-failed, #state.state-fetch_failed { background: #fde8e8; color: #b42318; }
    #current-product { display: block; overflow: hidden; white-space: nowrap;
      text-overflow: ellipsis; font-weight: 650; }
    .progress-wrap { display: grid; grid-template-columns: 1fr auto; align-items: center; gap: 8px; }
    progress { width: 100%; height: 12px; accent-color: #2857d5; }
    #progress-percent { min-width: 36px; text-align: right; font-size: .75rem; font-weight: 700; }
    #progress-label { display: block; overflow: hidden; text-overflow: ellipsis;
      white-space: nowrap; color: #64748b; font-size: .72rem; }
    #message { min-height: 16px; margin-top: 6px; color: #8a5a00; font-size: .75rem; }
    .workspace { padding: 0; overflow: hidden; }
    .workspace-tabs { display: flex; gap: 4px; padding: 5px 8px 0; border-bottom: 1px solid #dfe6f0; }
    .tab-button { min-height: 36px; border-radius: 6px 6px 0 0; background: transparent;
      color: #5d6b82; border-bottom: 2px solid transparent; }
    .tab-button[aria-selected="true"] { color: #2857d5; border-bottom-color: #2857d5; }
    .tab-panel { padding: 9px 10px 10px; }
    .tab-panel[hidden] { display: none; }
    .table-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 7px;
      margin-bottom: 7px; }
    .table-title { margin-right: auto; }
    .table-title h2 { display: inline; }
    .counter { margin-left: 6px; color: #64748b; font-size: .73rem; }
    .table-filter { width: min(230px, 100%); height: 30px; padding: 4px 8px;
      border: 1px solid #cbd5e1; border-radius: 5px; }
    .table-scroll { height: min(50vh, 550px); min-height: 280px; overflow: auto;
      border: 1px solid #e3e9f2; border-radius: 6px; }
    table { width: 100%; min-width: 640px; border-collapse: collapse; table-layout: fixed; }
    thead { position: sticky; top: 0; z-index: 1; background: #f2f5fa; }
    th, td { padding: 6px 8px; text-align: left; vertical-align: middle;
      border-bottom: 1px solid #e8edf4; }
    th { color: #5b6b82; font-size: .69rem; font-weight: 700; }
    td { font-size: .75rem; }
    tbody tr:nth-child(even) { background: #fafbfd; }
    tbody tr:hover { background: #eef4ff; }
    td.title { overflow: hidden; }
    .product-title { display: -webkit-box; overflow: hidden; -webkit-box-orient: vertical;
      -webkit-line-clamp: 2; line-height: 1.3; }
    td img { display: block; width: 50px; height: 50px; object-fit: contain;
      background: #fff; border: 1px solid #e7ebf1; border-radius: 5px; }
    input[type="checkbox"] { width: 15px; height: 15px; margin: 0; accent-color: #2857d5; }
    .pagination { display: flex; align-items: center; justify-content: flex-end; gap: 7px;
      padding-top: 7px; color: #64748b; font-size: .72rem; }
    .pagination select { height: 27px; border: 1px solid #cbd5e1; border-radius: 4px;
      background: #fff; color: #334155; }
    .pagination button { min-height: 26px; padding: 4px 8px; }
    .summary-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; }
    .status-badge { display: inline-block; margin-top: 3px; padding: 1px 6px;
      border-radius: 9px; background: #eef2f7; color: #64748b;
      font-size: .65rem; font-weight: 700; }
    .status-badge.created { background: #e8f7ef; color: #138251; }
    .status-badge.skipped { background: #fff4d6; color: #8a5a00; }
    .status-badge.failed { background: #fde8e8; color: #b42318; }
    .status-badge.pending { background: #eef2f7; color: #64748b; }
    .status-badge.running { background: #dbeafe; color: #1d4ed8; }
    .stat-card { padding: 8px 10px; border: 1px solid #e3e9f2; border-radius: 7px; }
    .stat-card strong { display: block; margin-top: 2px; color: #172b4d; font-size: 1.15rem; }
    .stat-card.success-stat strong { color: #139b67; }
    .stat-card.error-stat strong { color: #dc3545; }
    details.logs-panel { margin-top: 8px; }
    details.logs-panel > summary { cursor: pointer; font-weight: 700; }
    .logs-toolbar { display: flex; justify-content: flex-end; padding: 6px 0; }
    #logs { max-height: 24vh; min-height: 80px; overflow: auto; padding: 8px;
      border: 1px solid #e3e9f2; border-radius: 6px; background: #f8fafc;
      font: .72rem/1.45 ui-monospace, SFMono-Regular, monospace; }
    .log-line { padding: 1px 4px; white-space: pre-wrap; overflow-wrap: anywhere; }
    .log-time { color: #64748b; font-size: .68rem; }
    .log-line::before { content: "•"; margin-right: 7px; color: #64748b; }
    .log-line.success-log::before { color: #159666; }
    .log-line.warning-log::before { color: #d78a11; }
    .log-line.error-log::before { color: #dc3545; }
    @media (max-width: 980px) {
      .config-bar { grid-template-columns: repeat(3, minmax(0, 1fr)); }
      .toolbar { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .status-grid { grid-template-columns: .8fr 1.2fr; }
      .status-grid .progress-cell { grid-column: 1 / -1; }
    }
    @media (max-width: 620px) {
      main { padding: 8px; }
      .config-bar, .settings-grid, .toolbar, .summary-grid, .status-grid { grid-template-columns: 1fr; }
      .status-grid .progress-cell { grid-column: auto; }
      .shell-body { grid-template-columns: 1fr; }
      .sidebar { position: static; grid-template-columns: repeat(3, minmax(0, 1fr)); }
      .sidebar-title { grid-column: 1 / -1; }
      .side-link { text-align: center; }
      .tab-button { padding: 5px; font-size: .68rem; }
      .table-filter { width: 100%; }
      .table-toolbar { align-items: stretch; }
      .table-title { width: 100%; }
      .table-scroll { height: 45vh; min-height: 220px; }
    }
  </style>
</head>
<body>
<main>
  <header class="app-header">
    <div class="brand">
      <span class="brand-icon" aria-hidden="true">▣</span>
      <div class="brand-copy">
        <h1>CN2BD Worker Manager <span class="version">v1.0</span></h1>
        <p>Search → select → fetch → queue → upload. Credentials are only used for this run.</p>
      </div>
    </div>
    <span id="state">Idle</span>
  </header>
  <form id="search-form" class="config-bar" aria-label="Connection parameters">
    <label>From · SkyBuy URL
      <small>Supported source</small>
      <input id="base-url" type="url" required value="https://skybuybd.com">
    </label>
    <label>To · CN2BD upload URL
      <small>Owner products area</small>
      <input id="upload-url" type="url" required value="https://cn2bd.com/owner">
    </label>
    <label>Search keyword
      <small>Product phrase</small>
      <input id="keyword" type="text" required value="sneakers">
    </label>
    <label>CN2BD email
      <small>Saved locally when set</small>
      <input id="username" type="text" autocomplete="off">
    </label>
    <label>CN2BD password
      <small>Saved locally when set</small>
      <input id="password" type="password" autocomplete="off">
    </label>
    <div class="action-buttons" style="grid-column: 1 / -1; justify-content: flex-end; margin-top: 2px;">
      <button id="load-env" class="secondary" type="button">Load saved</button>
      <button id="save-env" class="secondary" type="button">Save settings</button>
    </div>
  </form>
  <section class="panel toolbar" aria-label="Workflow controls">
    <div class="action-group">
      <small>SkyBuy · Search &amp; fetch</small>
      <div class="action-buttons">
        <button id="search" class="primary" type="submit" form="search-form">Search Products</button>
        <button id="fetch" class="secondary" type="button" disabled>Fetch Selected Details</button>
      </div>
    </div>
    <div class="action-group">
      <small>Quick actions</small>
      <div class="action-buttons">
        <button id="add-queue" class="accent" type="button" disabled>Add Selected to Queue</button>
      </div>
    </div>
    <div class="action-group">
      <small>CN2BD · Upload</small>
      <div class="action-buttons">
        <button id="upload" class="success" type="button" disabled>Upload Queue</button>
        <button id="retry-failed" class="quiet" type="button" disabled>Retry Remaining</button>
        <button id="stop" class="danger" type="button" disabled>Cancel after current</button>
      </div>
    </div>
    <div class="action-group">
      <small>General · Limits: <span id="limit-readout">3 fetch / 3 create</span></small>
      <div class="action-buttons">
        <button id="reset-tables" class="quiet" type="button" disabled>Reset Tables</button>
      </div>
    </div>
  </section>
  <section class="panel" aria-label="Worker status and progress">
    <div class="status-grid">
      <div class="status-cell"><small>Worker Status</small><span id="status-description">Ready</span></div>
      <div class="status-cell"><small>Current Product / Operation</small>
        <span id="current-product" title="Ready">Ready</span>
      </div>
      <div class="status-cell progress-cell">
        <div class="progress-wrap">
          <progress id="progress-bar" max="1" value="0"></progress>
          <span id="progress-percent">0%</span>
        </div>
        <span id="progress-label">Ready</span>
      </div>
    </div>
    <p id="message" role="status"></p>
  </section>
  <div class="shell-body">
    <aside class="sidebar" aria-label="Main navigation">
      <p class="sidebar-title">Manager</p>
      <button class="side-link" type="button" data-page="workspace" aria-current="page">Workflow</button>
      <button class="side-link" type="button" data-page="settings">Settings</button>
      <button class="side-link" type="button" data-page="activity">Activity &amp; errors <span id="error-badge" class="nav-badge" hidden>0</span></button>
    </aside>
    <div class="main-view">
    <section id="view-workspace" class="main-view panel workspace" aria-label="Product workspace">
    <nav class="workspace-tabs" role="tablist" aria-label="Product workflow">
      <button id="tab-results" class="tab-button" role="tab" aria-selected="true"
        aria-controls="panel-results" data-tab="results">① SkyBuy Results <span id="result-count">0 Results</span></button>
      <button id="tab-fetched" class="tab-button" role="tab" aria-selected="false"
        aria-controls="panel-fetched" data-tab="fetched">② Fetched Products <span id="fetched-count">0 Fetched</span></button>
      <button id="tab-queue" class="tab-button" role="tab" aria-selected="false"
        aria-controls="panel-queue" data-tab="queue">③ Ready to Upload <span id="queue-count">0 Queued</span></button>
    </nav>
    <section id="panel-results" class="tab-panel" role="tabpanel" aria-labelledby="tab-results">
      <div class="table-toolbar">
        <div class="table-title"><h2>SkyBuy Results</h2><span id="results-selected" class="counter">0 selected</span></div>
        <input id="filter-results" class="table-filter" type="search" placeholder="Filter results…" aria-label="Filter search results">
        <button id="select-results" class="quiet" type="button" disabled>Select up to fetch number</button>
        <button id="clear-results" class="quiet" type="button" disabled>Clear selection</button>
      </div>
      <div class="table-scroll"><table>
        <thead><tr><th style="width:48px">Select</th><th style="width:68px">Image</th><th>Search results</th><th style="width:90px">Price</th><th style="width:62px">MOQ</th></tr></thead>
        <tbody id="results-body"><tr><td colspan="5" class="subtle">Search to see products.</td></tr></tbody>
      </table></div>
      <div class="pagination"><span>Rows per page</span><select id="size-results" aria-label="Search rows per page"><option>10</option><option>25</option><option>50</option></select><span id="page-results">0–0 of 0</span><button id="prev-results" class="quiet" type="button" aria-label="Previous results page">‹</button><button id="next-results" class="quiet" type="button" aria-label="Next results page">›</button></div>
    </section>
    <section id="panel-fetched" class="tab-panel" role="tabpanel" aria-labelledby="tab-fetched" hidden>
      <div class="table-toolbar">
        <div class="table-title"><h2>Fetched Products</h2><span id="fetched-selected" class="counter">0 selected</span></div>
        <input id="filter-fetched" class="table-filter" type="search" placeholder="Filter fetched products…" aria-label="Filter fetched products">
        <button id="select-fetched" class="quiet" type="button" disabled>Select up to create number</button>
        <button id="clear-fetched" class="quiet" type="button" disabled>Clear selection</button>
      </div>
      <div class="table-scroll"><table>
        <thead><tr><th style="width:48px">Select</th><th style="width:68px">Image</th><th>Fetched details</th><th style="width:90px">Price</th><th style="width:62px">MOQ</th><th style="width:118px">Img / Spec / Var</th></tr></thead>
        <tbody id="fetched-body"><tr><td colspan="6" class="subtle">Fetch details for selected search results.</td></tr></tbody>
      </table></div>
      <div class="pagination"><span>Rows per page</span><select id="size-fetched" aria-label="Fetched rows per page"><option>10</option><option>25</option><option>50</option></select><span id="page-fetched">0–0 of 0</span><button id="prev-fetched" class="quiet" type="button" aria-label="Previous fetched page">‹</button><button id="next-fetched" class="quiet" type="button" aria-label="Next fetched page">›</button></div>
    </section>
    <section id="panel-queue" class="tab-panel" role="tabpanel" aria-labelledby="tab-queue" hidden>
      <div class="table-toolbar">
        <div class="table-title"><h2>Ready to Upload (Queue)</h2><span id="queue-selected" class="counter">0 selected</span></div>
        <input id="filter-queue" class="table-filter" type="search" placeholder="Filter upload queue…" aria-label="Filter upload queue">
        <button id="select-queue" class="quiet" type="button" disabled>Select up to create number</button>
        <button id="clear-queue" class="quiet" type="button" disabled>Clear selection</button>
        <button id="remove-queue" class="quiet" type="button" disabled>Remove selected</button>
        <button id="select-failed" class="quiet" type="button" disabled>Select failed / pending</button>
        <button id="empty-queue" class="quiet" type="button" disabled>Clear queue</button>
      </div>
      <div class="table-scroll"><table>
        <thead><tr><th style="width:48px">Select</th><th style="width:68px">Image</th><th>Upload queue</th><th style="width:90px">Price</th><th style="width:62px">MOQ</th><th style="width:118px">Img / Spec / Var</th></tr></thead>
        <tbody id="queue-body"><tr><td colspan="6" class="subtle">Add fetched products to the upload queue.</td></tr></tbody>
      </table></div>
      <div class="pagination"><span>Rows per page</span><select id="size-queue" aria-label="Queue rows per page"><option>10</option><option>25</option><option>50</option></select><span id="page-queue">0–0 of 0</span><button id="prev-queue" class="quiet" type="button" aria-label="Previous upload queue page">‹</button><button id="next-queue" class="quiet" type="button" aria-label="Next upload queue page">›</button></div>
    </section>
  <section class="panel">
    <h3>Processing Summary</h3>
    <div class="summary-grid">
      <div class="stat-card"><h3>Processed</h3><strong id="summary-processed">0</strong></div>
      <div class="stat-card success-stat"><h3>Uploaded</h3><strong id="summary-uploaded">0</strong></div>
      <div class="stat-card error-stat"><h3>Failed</h3><strong id="summary-failed">0</strong></div>
      <div class="stat-card"><h3>In Queue</h3><strong id="summary-queue">0</strong></div>
    </div>
  </section>
    </section>
    <section id="view-settings" class="main-view panel" hidden>
      <div class="view-heading">
        <h2>Settings &amp; limits</h2>
        <span class="subtle">Limits apply to the current run.</span>
      </div>
      <div class="settings-grid">
        <label>Fetch number
          <small>Maximum selected search results to fetch.</small>
          <input id="fetch-number" type="number" min="1" max="40" value="3" required>
        </label>
        <label>Create number
          <small>Maximum number selected for one upload run (cannot exceed fetch number).</small>
          <input id="create-number" type="number" min="1" max="40" value="3" required>
        </label>
        <label>SKU mode
          <small>Shared with desktop manager (saved in sku_matrix.json).</small>
          <select id="sku-mode">
            <option value="generate">Generate new SKU (SHOP-CCCBBBPPPVVV)</option>
            <option value="original">Keep original scraped SKU</option>
          </select>
        </label>
      </div>
      <div class="action-buttons" style="margin-top:10px">
        <button id="save-sku-mode" class="secondary" type="button">Save SKU mode</button>
      </div>
      <p class="subtle" style="margin-top:12px">
        Existing CN2BD SKUs are skipped. Original scraped SKUs are always retained in source data.
        Failed products remain in the queue and can be retried;
        cancellation finishes the current product before stopping.
      </p>
      <p class="subtle" style="margin-top:8px">
        <strong>Note:</strong> Detailed category/brand ID matrix editing is in the desktop manager;
        the mode above applies to both managers.
      </p>
    </section>
    <section id="view-activity" class="main-view" hidden>
    <details id="logs-panel" class="panel logs-panel" open>
    <summary>Live Output / Error Log</summary>
    <div class="logs-toolbar"><button id="clear-logs" class="quiet" type="button">Clear visible log</button></div>
    <div id="logs" aria-live="polite"></div>
    </details>
    </section>
    </div>
  </div>
</main>
<script>
const TOKEN = __TOKEN__;
const logs = document.querySelector("#logs");
let cursor = 0;
let results = [];
let fetched = [];
let uploadQueue = [];
const MAX_LOG_LINES = 5000;
let allLogLines = [];
let unreadErrors = 0;
let activePage = "workspace";
let lastCreateLimit = Number(document.getElementById("create-number")?.value || 3);
let currentState = "idle";
let fetchedSignature = "";
let queueSignature = null;
let uploadOutcomes = {};
let refreshInProgress = false;
let tableGeneration = 0;
let lastClearedUpload = null;
let currentProgress = {phase: "idle", current: 0, total: 0, message: "Ready"};
const views = {
  results: {body: "results-body", filter: "filter-results", size: "size-results",
    page: "page-results", previous: "prev-results", next: "next-results"},
  fetched: {body: "fetched-body", filter: "filter-fetched", size: "size-fetched",
    page: "page-fetched", previous: "prev-fetched", next: "next-fetched"},
  queue: {body: "queue-body", filter: "filter-queue", size: "size-queue",
    page: "page-queue", previous: "prev-queue", next: "next-queue"}
};
const pageIndexes = {results: 0, fetched: 0, queue: 0};
const byId = id => document.getElementById(id);
function checkedCodes(selector) {
  return [...document.querySelectorAll(selector + ":checked")].map(box => box.value);
}
function setMessage(text) { byId("message").textContent = text; }
function selectedCount(type) {
  return checkedCodes("#" + views[type].body + " input").length;
}
function setActiveTab(type) {
  for (const name of Object.keys(views)) {
    const active = name === type;
    byId("tab-" + name).setAttribute("aria-selected", String(active));
    byId("panel-" + name).hidden = !active;
  }
}
function setActivePage(name) {
  activePage = name;
  for (const page of ["workspace", "settings", "activity"]) {
    byId("view-" + page).hidden = page !== name;
  }
  if (name === "activity") {
    unreadErrors = 0;
    const badge = byId("error-badge");
    badge.textContent = "0";
    badge.hidden = true;
  }
  document.querySelectorAll(".side-link").forEach(button => {
    if (button.dataset.page === name) {
      button.setAttribute("aria-current", "page");
    } else {
      button.removeAttribute("aria-current");
    }
  });
}
function updateTableView(type) {
  const view = views[type];
  const body = byId(view.body);
  const rows = [...body.querySelectorAll("tr[data-code]")];
  const query = byId(view.filter).value.trim().toLocaleLowerCase();
  const matching = rows.filter(row => row.dataset.search.includes(query));
  const pageSize = Number(byId(view.size).value || 10);
  const pageCount = Math.max(1, Math.ceil(matching.length / pageSize));
  pageIndexes[type] = Math.min(pageIndexes[type], pageCount - 1);
  const start = pageIndexes[type] * pageSize;
  const end = Math.min(start + pageSize, matching.length);
  const visible = new Set(matching.slice(start, end));
  for (const row of rows) row.hidden = !visible.has(row);
  byId(view.page).textContent = matching.length
    ? (start + 1) + "–" + end + " of " + matching.length
    : "0–0 of 0";
  byId(view.previous).disabled = pageIndexes[type] === 0;
  byId(view.next).disabled = pageIndexes[type] >= pageCount - 1;
}
function updateSummary(progress = {}) {
  let startIndex = -1;
  allLogLines.forEach((line, index) => {
    if (/^Uploading \\d+ selected product/.test(line)) startIndex = index;
  });
  const runLines = allLogLines.slice(startIndex < 0 ? 0 : startIndex);
  const loggedProcessed = runLines.filter(line => line.startsWith("Checking CN2BD SKU:")).length;
  const outcomeProcessed = Object.values(uploadOutcomes).filter(
    value => ["created", "skipped", "failed"].includes(value)
  ).length;
  const processed = progress.phase === "upload"
    ? Math.max(loggedProcessed, outcomeProcessed, Number(progress.current || 0))
    : 0;
  const uploaded = Object.keys(uploadOutcomes).length
    ? Object.values(uploadOutcomes).filter(value => value === "created").length
    : runLines.filter(line => line.startsWith("Created product:")).length;
  const loggedFailures = runLines.filter(line => /^Error:|^Fetch failed|^Search failed/.test(line)).length;
  const outcomeFailures = Object.values(uploadOutcomes).filter(value => value === "failed").length;
  const failed = Object.keys(uploadOutcomes).length ? outcomeFailures : loggedFailures;
  byId("summary-processed").textContent = String(processed);
  byId("summary-uploaded").textContent = String(uploaded);
  byId("summary-failed").textContent = String(failed);
  byId("summary-queue").textContent = String(uploadQueue.length);
}
function buttonState() {
  const fetchLimit = Number(byId("fetch-number").value || 0);
  const createLimit = Number(byId("create-number").value || 0);
  const selectedResults = selectedCount("results");
  const selectedFetched = selectedCount("fetched");
  const selectedQueue = selectedCount("queue");
  const busy = ["searching", "fetching", "running", "stopping"].includes(currentState);
  const hasTables = results.length || fetched.length || uploadQueue.length;
  byId("search").disabled = busy;
  byId("fetch").disabled = busy || currentState !== "results" ||
    selectedResults === 0 || selectedResults > fetchLimit;
  const canUpload = ["fetched", "failed", "stopped"].includes(currentState);
  const selectedAlreadyProcessed = checkedCodes("#queue-body input").some(code =>
    ["created", "skipped"].includes(
      uploadQueue.find(item => String(item.code) === code)?.uploadStatus
    )
  );
  const retryable = uploadQueue.filter(item =>
    !["created", "skipped"].includes(item.uploadStatus)
  );
  byId("upload").disabled = busy || !canUpload ||
    selectedQueue === 0 || selectedQueue > createLimit ||
    createLimit > fetchLimit || selectedAlreadyProcessed;
  byId("retry-failed").disabled = busy || !["failed", "stopped"].includes(currentState) ||
    !retryable.length || retryable.length > createLimit;
  byId("retry-failed").textContent = "Retry Remaining (" + retryable.length + ")";
  byId("stop").disabled = currentState !== "running";
  byId("select-results").disabled = busy || !results.length;
  byId("clear-results").disabled = busy || selectedResults === 0;
  byId("select-fetched").disabled =
    busy || !fetched.length || uploadQueue.length >= createLimit;
  byId("clear-fetched").disabled = busy || selectedFetched === 0;
  byId("add-queue").disabled = busy || currentState !== "fetched" ||
    selectedFetched === 0 || uploadQueue.length >= createLimit;
  byId("select-queue").disabled = busy || !uploadQueue.length;
  byId("clear-queue").disabled = busy || selectedQueue === 0;
  byId("remove-queue").disabled = busy || selectedQueue === 0;
  byId("empty-queue").disabled = busy || !uploadQueue.length;
  byId("select-failed").disabled = busy || !retryable.length;
  byId("reset-tables").disabled = busy || !hasTables;
  byId("limit-readout").textContent = fetchLimit + " fetch / " + createLimit + " create";
  byId("fetch").textContent =
    "Fetch Selected Details (" + selectedResults + "/" + fetchLimit + ")";
  const uploadLabel =
    currentState === "failed" || currentState === "stopped"
      ? "Upload / Retry"
      : "Upload Queue";
  byId("upload").textContent =
    uploadLabel + " (" + selectedQueue + "/" + createLimit + ")";
  byId("result-count").textContent = results.length + " Results";
  byId("results-selected").textContent = selectedResults + " selected";
  byId("fetched-count").textContent = fetched.length + " Fetched";
  byId("fetched-selected").textContent = selectedFetched + " selected";
  byId("queue-count").textContent = uploadQueue.length + " Queued";
  byId("queue-selected").textContent = selectedQueue + " selected";
  updateSummary(currentProgress);
}
function renderTable(items, target, type, selectedCodes = []) {
  const body = byId(target);
  body.textContent = "";
  if (!items.length) {
    const row = body.insertRow();
    const cell = row.insertCell();
    cell.colSpan = type === "results" ? 5 : 6;
    cell.className = "subtle";
    cell.textContent = type === "results" ? "Search to see products." :
      type === "queue" ? "Add fetched products to the upload queue." : "No fetched products yet.";
    updateTableView(type);
    buttonState();
    return;
  }
  items.forEach(item => {
    const row = body.insertRow();
    row.dataset.code = String(item.code);
    row.dataset.search = [
      item.title || "", item.code || "", item.price || "", item.moq || ""
    ].join(" ").toLocaleLowerCase();
    const check = document.createElement("input");
    check.type = "checkbox";
    check.value = item.code;
    check.checked = selectedCodes.includes(item.code);
    check.setAttribute("aria-label", "Select " + (item.title || item.code));
    row.insertCell().append(check);
    check.addEventListener("change", () => {
      let currentMax = Number(byId("create-number").value || 0);
      if (type === "results") currentMax = Number(byId("fetch-number").value || 0);
      if (type === "fetched") {
        currentMax = Math.max(0, Number(byId("create-number").value || 0) - uploadQueue.length);
      }
      if (checkedCodes("#" + target + " input").length > currentMax) {
        check.checked = false;
        setMessage("Selection cannot exceed the limit of " + currentMax + " item(s).");
      }
      buttonState();
    });
    row.addEventListener("click", event => {
      if (event.target === check) return;
      check.checked = !check.checked;
      check.dispatchEvent(new Event("change", {bubbles: true}));
    });
    const imageCell = row.insertCell();
    if (item.image) {
      const image = document.createElement("img");
      image.src = "/api/image?url=" + encodeURIComponent(item.image);
      image.alt = "";
      image.loading = "lazy";
      imageCell.append(image);
    }
    const title = row.insertCell();
    title.className = "title";
    title.title = item.title || "Untitled product";
    const titleText = document.createElement("div");
    titleText.className = "product-title";
    titleText.textContent = item.title || "Untitled product";
    title.append(titleText);
    if (type === "queue" && item.uploadStatus) {
      const badge = document.createElement("span");
      badge.className = "status-badge " + item.uploadStatus;
      badge.textContent =
        item.uploadStatus === "failed" ? "Failed · retry available"
        : item.uploadStatus === "created" ? "Created"
        : item.uploadStatus === "running" ? "Uploading now"
        : item.uploadStatus === "pending" ? "Pending"
        : "Skipped · already exists";
      title.append(badge);
    }
    row.insertCell().textContent = item.price || "";
    row.insertCell().textContent = item.moq || "";
    if (type === "fetched") {
      row.insertCell().textContent =
        item.image_count + " / " + item.specification_count + " / " + item.variant_count;
    } else if (type === "queue") {
      row.insertCell().textContent =
        item.image_count + " / " + item.specification_count + " / " + item.variant_count;
    }
  });
  updateTableView(type);
  buttonState();
}
function renderQueue(selectedCodes = []) {
  const signature = uploadQueue.map(item =>
    String(item.code) + ":" + String(item.uploadStatus || "")
  ).join(",");
  if (signature !== queueSignature) {
    queueSignature = signature;
    renderTable(uploadQueue, "queue-body", "queue", selectedCodes);
  } else {
    buttonState();
  }
}
function clearTables() {
  results = [];
  fetched = [];
  uploadQueue = [];
  for (const type of Object.keys(views)) {
    pageIndexes[type] = 0;
    byId(views[type].filter).value = "";
  }
  fetchedSignature = "";
  queueSignature = null;
  uploadOutcomes = {};
  renderTable(results, "results-body", "results");
  renderTable(fetched, "fetched-body", "fetched");
  renderQueue();
}
async function requestJson(url, options = {}) {
  const response = await fetch(url, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Request failed.");
  return result;
}
async function refresh() {
  if (refreshInProgress) return;
  refreshInProgress = true;
  try {
    const status = await requestJson("/api/status");
    currentState = status.state;
    uploadOutcomes = status.upload_outcomes || {};
    if (uploadQueue.length && Object.keys(uploadOutcomes).length) {
      const nextQueue = uploadQueue.map(item => ({
        ...item,
        uploadStatus: uploadOutcomes[String(item.code)] || item.uploadStatus || ""
      }));
      const queueChanged = nextQueue.some((item, index) =>
        item.uploadStatus !== uploadQueue[index]?.uploadStatus
      );
      if (queueChanged) {
        uploadQueue = nextQueue;
        queueSignature = null;
        renderQueue();
      }
    }
    const progress = status.progress || currentProgress;
    currentProgress = progress;
    const stateLabel = currentState.replaceAll("_", " ");
    const stateEl = byId("state");
    stateEl.textContent = stateLabel;
    stateEl.className = "state-" + currentState;
    byId("status-description").textContent =
      currentState === "running" ? "Worker is processing products" :
      currentState === "failed" ? "Worker stopped with an error" :
      currentState === "completed" ? "Upload completed" :
      currentState === "stopped" ? "Upload stopped" : stateLabel;
    const progressMessage = progress.message || "Ready";
    byId("progress-label").textContent = progressMessage;
    const productMatch = progressMessage.match(/(?:SKU:|product:)\\s*(PRD-[\\w-]+)/i);
    const candidates = [...uploadQueue, ...fetched, ...results];
    const currentProduct = productMatch
      ? candidates.find(item =>
          String(item.code) === productMatch[1].replace(/^PRD-/i, "") ||
          String(item.code) === productMatch[1]
        )
      : null;
    byId("current-product").textContent =
      currentProduct?.title || progressMessage;
    byId("current-product").title =
      currentProduct?.title || progressMessage;
    const progressBar = byId("progress-bar");
    if (progress.total > 0) {
      progressBar.max = progress.total;
      progressBar.value = Math.min(progress.current || 0, progress.total);
      byId("progress-percent").textContent =
        Math.round(Math.min(progress.current || 0, progress.total) / progress.total * 100) + "%";
    } else if (["searching", "fetching", "running", "stopping"].includes(currentState)) {
      progressBar.max = 1;
      progressBar.removeAttribute("value");
      byId("progress-percent").textContent = "…";
    } else {
      progressBar.max = 1;
      progressBar.value = 0;
      byId("progress-percent").textContent = "0%";
    }
    const terminalUpload =
      progress.phase === "upload" &&
      ["completed", "failed", "stopped"].includes(currentState) &&
      status.return_code !== null &&
      status.started_at !== null &&
      status.started_at !== lastClearedUpload;
    if (terminalUpload) {
      lastClearedUpload = status.started_at;
      uploadQueue = uploadQueue.map(item => ({
        ...item,
        uploadStatus: uploadOutcomes[String(item.code)] || item.uploadStatus || ""
      }));
      queueSignature = null;
      renderQueue();
      const failures = Object.values(uploadOutcomes).filter(
        outcome => outcome === "failed"
      ).length;
      setMessage(
        failures
          ? `${failures} product(s) failed. They remain queued; retry them or review Activity & errors.`
          : currentState === "completed"
            ? "Upload complete. Product outcomes are retained in the queue."
            : "Upload cancelled after the current product. Unfinished products remain queued."
      );
      if (uploadQueue.length) setActiveTab("queue");
    }
    const generation = tableGeneration;
    const output = await requestJson("/api/logs?after=" + cursor);
    let newErrors = 0;
    let lastErrorLine = "";
    for (const entry of output.logs) {
      const line = entry.line.replace(/\\r?\\n$/, "");
      allLogLines.push(line);
      if (allLogLines.length > MAX_LOG_LINES) {
        allLogLines.splice(0, allLogLines.length - MAX_LOG_LINES);
      }
      const row = document.createElement("div");
      row.className = "log-line";
      if (/^(Created product:|Sync complete:|All selected products)/.test(line)) {
        row.classList.add("success-log");
      } else if (/^Warning:/.test(line)) {
        row.classList.add("warning-log");
      } else if (/^(Error:|.*failed; exit code [1-9]|Search failed:|Fetch failed)/.test(line)) {
        row.classList.add("error-log");
        newErrors += 1;
        lastErrorLine = line;
      }
      const timestamp = document.createElement("span");
      timestamp.className = "log-time";
      timestamp.textContent = new Date().toLocaleTimeString() + "  ";
      row.append(timestamp, document.createTextNode(line));
      logs.append(row);
      while (logs.childElementCount > MAX_LOG_LINES) {
        logs.firstElementChild.remove();
      }
      cursor = entry.id;
    }
    if (newErrors > 0 && activePage !== "activity") {
      unreadErrors += newErrors;
      const badge = byId("error-badge");
      badge.textContent = String(unreadErrors);
      badge.hidden = false;
      setMessage(lastErrorLine + " (See Activity & errors)");
    }
    if (output.logs.length) {
      logs.scrollTop = logs.scrollHeight;
      if (["searching", "fetching", "running", "stopping"].includes(currentState)) {
        byId("logs-panel").open = true;
      }
    }
    const fetchedOutput = await requestJson("/api/fetched");
    if (generation !== tableGeneration) return;
    fetched = fetchedOutput.products;
    const signature = fetched.map(item => item.code).join(",");
    if (signature !== fetchedSignature) {
      fetchedSignature = signature;
      renderTable(fetched, "fetched-body", "fetched");
    } else {
      buttonState();
    }
    renderQueue();
    updateSummary(currentProgress);
  } catch (error) {
    setMessage("Cannot connect to the local manager: " + error.message);
  } finally {
    refreshInProgress = false;
  }
}
document.querySelector("#search-form").addEventListener("submit", async event => {
  event.preventDefault();
  setMessage("Searching SkyBuy…");
  buttonState();
  try {
    const result = await requestJson("/api/search", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Worker-Token": TOKEN},
      body: JSON.stringify({
        base_url: byId("base-url").value,
        keyword: byId("keyword").value
      })
    });
    tableGeneration += 1;
    clearTables();
    results = result.products;
    pageIndexes.results = 0;
    renderTable(results, "results-body", "results");
    setActivePage("workspace");
    setActiveTab("results");
    byId("logs-panel").open = true;
    setMessage("Select the products you want to fetch. Search is limited to 40 results.");
    await refresh();
  } catch (error) { setMessage(error.message); }
});
byId("fetch").addEventListener("click", async () => {
  try {
    await requestJson("/api/fetch", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Worker-Token": TOKEN},
      body: JSON.stringify({
        codes: checkedCodes("#results-body input"),
        fetch_number: byId("fetch-number").value,
        upload_url: byId("upload-url").value
      })
    });
    tableGeneration += 1;
    fetched = [];
    fetchedSignature = "";
    uploadQueue = [];
    renderTable(fetched, "fetched-body", "fetched");
    renderQueue();
    setActivePage("workspace");
    setActiveTab("fetched");
    byId("logs-panel").open = true;
    setMessage("Fetching selected product details. Progress appears in Live output.");
    await refresh();
  } catch (error) { setMessage(error.message); }
});
async function beginUpload(codes) {
  await requestJson("/api/start", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Worker-Token": TOKEN},
      body: JSON.stringify({
        codes,
        create_number: byId("create-number").value,
        username: byId("username").value,
        password: byId("password").value
      })
    });
  setActivePage("workspace");
  setActiveTab("queue");
  byId("logs-panel").open = true;
  setMessage("Upload started. The current product will finish before cancellation takes effect.");
  await refresh();
}
byId("upload").addEventListener("click", async () => {
  try {
    await beginUpload(checkedCodes("#queue-body input"));
  } catch (error) { setMessage(error.message); }
});
byId("retry-failed").addEventListener("click", async () => {
  try {
    const codes = uploadQueue
      .filter(item => !["created", "skipped"].includes(item.uploadStatus))
      .slice(0, Number(byId("create-number").value || 0))
      .map(item => String(item.code));
    if (!codes.length) {
      setMessage("There are no failed products available to retry.");
      return;
    }
    await beginUpload(codes);
  } catch (error) { setMessage(error.message); }
});
byId("stop").addEventListener("click", async () => {
  try {
    const result = await requestJson("/api/stop", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Worker-Token": TOKEN},
      body: JSON.stringify({})
    });
    byId("logs-panel").open = true;
    setMessage(result.message);
    await refresh();
  } catch (error) { setMessage(error.message); }
});
byId("reset-tables").addEventListener("click", async () => {
  if (!confirm("Clear search results, fetched products, and the upload queue? Live output will be kept.")) return;
  try {
    await requestJson("/api/reset", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Worker-Token": TOKEN},
      body: JSON.stringify({})
    });
    tableGeneration += 1;
    allLogLines = [];
    clearTables();
    setActiveTab("results");
    setMessage("Tables cleared. Live output was kept.");
    await refresh();
  } catch (error) { setMessage(error.message); }
});
byId("select-results").addEventListener("click", () => {
  const max = Number(byId("fetch-number").value || 0);
  const rows = [...byId("results-body").querySelectorAll("tr[data-code]")]
    .filter(row => row.dataset.search.includes(
      byId("filter-results").value.trim().toLocaleLowerCase()
    ));
  document.querySelectorAll("#results-body input").forEach(box => box.checked = false);
  rows.slice(0, max).forEach(row => row.querySelector("input").checked = true);
  buttonState();
});
byId("clear-results").addEventListener("click", () => {
  document.querySelectorAll("#results-body input").forEach(box => box.checked = false);
  buttonState();
});
byId("select-fetched").addEventListener("click", () => {
  const max = Math.max(0, Number(byId("create-number").value || 0) - uploadQueue.length);
  const rows = [...byId("fetched-body").querySelectorAll("tr[data-code]")]
    .filter(row => row.dataset.search.includes(
      byId("filter-fetched").value.trim().toLocaleLowerCase()
    ));
  document.querySelectorAll("#fetched-body input").forEach(box => box.checked = false);
  rows.slice(0, max).forEach(row => row.querySelector("input").checked = true);
  buttonState();
});
byId("clear-fetched").addEventListener("click", () => {
  document.querySelectorAll("#fetched-body input").forEach(box => box.checked = false);
  buttonState();
});
byId("add-queue").addEventListener("click", () => {
  const selected = checkedCodes("#fetched-body input");
  const alreadyQueued = new Set(uploadQueue.map(item => item.code));
  const available = Math.max(0, Number(byId("create-number").value || 0) - uploadQueue.length);
  const added = [];
  for (const code of selected) {
    if (alreadyQueued.has(code) || added.length >= available) continue;
    const product = fetched.find(item => item.code === code);
    if (product) {
      uploadQueue.push(product);
      added.push(code);
    }
  }
  renderQueue(added);
  if (added.length) setActiveTab("queue");
  setMessage(added.length
    ? "Moved " + added.length + " product(s) into the upload queue."
    : "Select new fetched products; the queue may already be full.");
});
byId("select-queue").addEventListener("click", () => {
  const max = Number(byId("create-number").value || 0);
  const rows = [...byId("queue-body").querySelectorAll("tr[data-code]")]
    .filter(row => row.dataset.search.includes(
      byId("filter-queue").value.trim().toLocaleLowerCase()
    ));
  document.querySelectorAll("#queue-body input").forEach(box => box.checked = false);
  rows.slice(0, max).forEach(row => row.querySelector("input").checked = true);
  buttonState();
});
byId("select-failed").addEventListener("click", () => {
  const failed = new Set(
    uploadQueue
      .filter(item => !["created", "skipped"].includes(item.uploadStatus))
      .map(item => String(item.code))
  );
  document.querySelectorAll("#queue-body input").forEach(box => {
    box.checked = failed.has(box.value);
  });
  buttonState();
});
byId("clear-queue").addEventListener("click", () => {
  document.querySelectorAll("#queue-body input").forEach(box => box.checked = false);
  buttonState();
});
byId("remove-queue").addEventListener("click", () => {
  const selected = new Set(checkedCodes("#queue-body input"));
  uploadQueue = uploadQueue.filter(item => !selected.has(item.code));
  renderQueue();
  setMessage("Removed " + selected.size + " product(s) from the upload queue.");
});
byId("empty-queue").addEventListener("click", () => {
  uploadQueue = [];
  renderQueue();
  setMessage("Upload queue cleared.");
});
byId("fetch-number").addEventListener("change", () => {
  const max = Number(byId("fetch-number").value || 1);
  byId("create-number").max = max;
  if (Number(byId("create-number").value) > max) byId("create-number").value = max;
  enforceQueueLimit();
  buttonState();
});
for (const name of Object.keys(views)) {
  const view = views[name];
  byId(view.filter).addEventListener("input", () => {
    pageIndexes[name] = 0;
    updateTableView(name);
  });
  byId(view.size).addEventListener("change", () => {
    pageIndexes[name] = 0;
    updateTableView(name);
  });
  byId(view.previous).addEventListener("click", () => {
    pageIndexes[name] = Math.max(0, pageIndexes[name] - 1);
    updateTableView(name);
  });
  byId(view.next).addEventListener("click", () => {
    pageIndexes[name] += 1;
    updateTableView(name);
  });
  byId("tab-" + name).addEventListener("click", () => setActiveTab(name));
}
document.querySelectorAll(".side-link").forEach(button => {
  button.addEventListener("click", () => setActivePage(button.dataset.page));
});
byId("clear-logs").addEventListener("click", () => {
  logs.replaceChildren();
  allLogLines = [];
  updateSummary(currentProgress);
});
function enforceQueueLimit() {
  const fetchMax = Math.max(1, Number(byId("fetch-number").value || 1));
  const createInput = byId("create-number");
  let maximum = Math.max(1, Math.min(Number(createInput.value || 1), fetchMax));
  if (Number(createInput.value) !== maximum) createInput.value = String(maximum);
  if (uploadQueue.length > maximum) {
    const dropCount = uploadQueue.length - maximum;
    if (!confirm("Lowering create number removes " + dropCount + " queued product(s). Continue?")) {
      createInput.value = String(Math.min(uploadQueue.length, fetchMax));
      lastCreateLimit = Number(createInput.value);
      return;
    }
    uploadQueue = uploadQueue.slice(0, maximum);
    queueSignature = null;
    renderQueue();
    setMessage("Upload queue trimmed to the updated create number.");
  }
  lastCreateLimit = maximum;
}
byId("create-number").addEventListener("change", () => {
  enforceQueueLimit();
  buttonState();
});
const configBar = document.querySelector(".config-bar");
if (configBar && typeof ResizeObserver === "function") {
  new ResizeObserver(entries => {
    for (const entry of entries) {
      document.documentElement.style.setProperty(
        "--config-height", Math.ceil(entry.contentRect.height + 18) + "px"
      );
    }
  }).observe(configBar);
}
async function loadEnvConfig(showStatus = false) {
  try {
    const data = await requestJson("/api/env", {
      headers: {"X-Worker-Token": TOKEN}
    });
    if (data.base_url) byId("base-url").value = data.base_url;
    if (data.upload_url) byId("upload-url").value = data.upload_url;
    if (data.keyword) byId("keyword").value = data.keyword;
    byId("username").value = data.username || "";
    byId("password").value = data.password || "";
    if (showStatus) setMessage("Loaded saved connection settings.");
  } catch (error) {
    if (showStatus) setMessage(error.message);
  }
}
async function saveEnvConfig() {
  try {
    await requestJson("/api/env", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Worker-Token": TOKEN},
      body: JSON.stringify({
        base_url: byId("base-url").value.trim(),
        upload_url: byId("upload-url").value.trim(),
        keyword: byId("keyword").value.trim(),
        username: byId("username").value.trim(),
        password: byId("password").value
      })
    });
    setMessage("Connection settings saved.");
  } catch (error) { setMessage(error.message); }
}
byId("load-env").addEventListener("click", () => loadEnvConfig(true));
byId("save-env").addEventListener("click", saveEnvConfig);
async function loadSkuMode() {
  try {
    const data = await requestJson("/api/sku-settings", {
      headers: {"X-Worker-Token": TOKEN}
    });
    if (data.sku_mode === "original" || data.sku_mode === "generate") {
      byId("sku-mode").value = data.sku_mode;
    }
  } catch (_error) {}
}
async function saveSkuMode() {
  try {
    const data = await requestJson("/api/sku-settings", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Worker-Token": TOKEN},
      body: JSON.stringify({sku_mode: byId("sku-mode").value})
    });
    byId("sku-mode").value = data.sku_mode;
    setMessage("Saved SKU mode: " + (data.sku_mode === "original" ? "Keep original scraped SKU." : "Generate new SKU."));
  } catch (error) { setMessage(error.message); }
}
byId("save-sku-mode").addEventListener("click", saveSkuMode);
for (const type of Object.keys(views)) updateTableView(type);
buttonState();
loadEnvConfig(false);
loadSkuMode();
setInterval(refresh, 1000);
refresh();
</script>
</body>
</html>"""


def validate_base_url(value: str) -> str:
    parsed = urlsplit(value.strip())
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("Base URL must use a valid HTTPS port.") from error
    if (
        parsed.scheme != "https"
        or parsed.hostname != "skybuybd.com"
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Base URL must be https://skybuybd.com.")
    return "https://skybuybd.com"


def validate_thumbnail_url(value: str) -> str:
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("Thumbnail URL must use a valid HTTPS port.") from error
    normalized_path = posixpath.normpath(parsed.path) if parsed.path else ""
    if (
        parsed.scheme != "https"
        or parsed.hostname != "cbu01.alicdn.com"
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or "\\" in parsed.path
        or ".." in parsed.path.split("/")
        or not normalized_path.startswith("/img/")
        or parsed.fragment
    ):
        raise ValueError("Thumbnail URL must be an HTTPS product image on cbu01.alicdn.com.")
    return value


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def fetch_thumbnail(value: str) -> tuple[str, bytes]:
    image_url = validate_thumbnail_url(value)
    if not _THUMBNAIL_SEMAPHORE.acquire(timeout=REQUEST_TIMEOUT):
        raise ValueError("Too many concurrent thumbnail requests.")
    try:
        request = urllib.request.Request(
            image_url,
            headers={
                "Accept": "image/*",
                "User-Agent": "SkyBuyCN2BDWorker/1.0",
            },
        )
        opener = urllib.request.build_opener(_NoRedirectHandler)
        with opener.open(request, timeout=REQUEST_TIMEOUT) as response:
            validate_thumbnail_url(response.geturl())
            content_type = response.headers.get_content_type()
            if content_type not in {
                "image/avif",
                "image/gif",
                "image/jpeg",
                "image/png",
                "image/webp",
            }:
                raise ValueError("Thumbnail source did not return an image.")
            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    parsed_length = int(content_length)
                except ValueError as error:
                    raise ValueError("Thumbnail source returned an invalid Content-Length.") from error
                if parsed_length > MAX_THUMBNAIL_BYTES:
                    raise ValueError("Thumbnail is larger than the 2 MiB limit.")
            image_data = response.read(MAX_THUMBNAIL_BYTES + 1)
        if len(image_data) > MAX_THUMBNAIL_BYTES:
            raise ValueError("Thumbnail is larger than the 2 MiB limit.")
        return content_type, image_data
    finally:
        _THUMBNAIL_SEMAPHORE.release()


def parse_limit(value: Any, label: str, maximum: int | None = None) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} must be a positive whole number.") from error
    if number < 1:
        raise ValueError(f"{label} must be a positive whole number.")
    if maximum is not None and number > maximum:
        raise ValueError(f"{label} cannot exceed {maximum}.")
    return number


def preview_product(product: dict[str, Any]) -> dict[str, str]:
    return {
        "code": str(product.get("code") or ""),
        "title": str(product.get("title") or ""),
        "image": str(product.get("image") or ""),
        "price": str(product.get("price") or ""),
        "moq": str(product.get("moq") or product.get("MOQ") or ""),
    }


def preview_row(row: dict[str, str], product: dict[str, Any]) -> dict[str, str | int]:
    images = json.loads(row["Images"] or "[]")
    specifications = json.loads(row["Specifications"] or "{}")
    variants = json.loads(row["Variants"] or "[]")
    return {
        **preview_product(product),
        "image": str(images[0]) if images else str(product.get("image") or ""),
        "image_count": len(images),
        "specification_count": len(specifications) if isinstance(specifications, dict) else 0,
        "variant_count": len(variants) if isinstance(variants, list) else 0,
    }


class WorkerController:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._process: subprocess.Popen[str] | None = None
        self._state = "idle"
        self._return_code: int | None = None
        self._started_at: float | None = None
        self._progress: dict[str, Any] = {
            "phase": "idle",
            "current": 0,
            "total": 0,
            "message": "Ready",
        }
        self._stop_requested = False
        self._logs: deque[dict[str, Any]] = deque(maxlen=LOG_LIMIT)
        self._next_log_id = 1
        self._results: list[dict[str, Any]] = []
        self._fetched_rows: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
        self._upload_outcomes: dict[str, str] = {}
        self._upload_reasons: dict[str, str] = {}
        self._upload_sku_to_code: dict[str, str] = {}
        self._keyword = ""
        self._upload_url = sync_cn2bd.OWNER_URL
        self._fetch_number = 0
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._reader_thread: threading.Thread | None = None

    def _append_log(self, line: str) -> None:
        with self._lock:
            self._logs.append({"id": self._next_log_id, "line": line.rstrip("\r\n")})
            self._next_log_id += 1

    def _record_failure(self, context: str, details: list[str]) -> None:
        try:
            log_path = sync_cn2bd.append_error_log(context, details)
        except OSError as error:
            self._append_log(
                f"Could not persist error details to "
                f"{sync_cn2bd.ERROR_LOG_PATH}: {error}"
            )
        else:
            self._append_log(f"Error details saved to {log_path}")

    def _set_progress(
        self, phase: str, current: int, total: int, message: str
    ) -> None:
        with self._lock:
            self._progress = {
                "phase": phase,
                "current": current,
                "total": total,
                "message": message,
            }

    def search(self, base_url: str, keyword: str) -> list[dict[str, str]]:
        validate_base_url(base_url)
        keyword = keyword.strip()
        if not keyword:
            raise ValueError("Enter a search keyword.")
        with self._lock:
            if self._state in {"searching", "fetching", "running", "stopping"}:
                raise ValueError("Wait for the current worker operation to finish.")
            self._state = "searching"
            self._keyword = keyword
            self._results = []
            self._fetched_rows = {}
            self._upload_outcomes = {}
            self._upload_reasons = {}
            self._upload_sku_to_code = {}
            self._return_code = None
            self._progress = {
                "phase": "search",
                "current": 0,
                "total": 0,
                "message": f"Searching SkyBuy for {keyword!r}",
            }
        self._append_log(f"Searching SkyBuy for {keyword!r} (up to {SEARCH_RESULTS_LIMIT} results).")
        try:
            products = scraper.fetch_products(
                keyword, SEARCH_RESULTS_LIMIT, FETCH_WORKERS, REQUEST_TIMEOUT
            )
        except (scraper.ScrapeError, OSError, ValueError) as error:
            with self._lock:
                self._state = "failed"
                self._progress["message"] = f"Search failed: {error}"
            self._record_failure("SkyBuy search failed", [f"Search failed: {error}"])
            self._append_log(f"Search failed: {error}")
            raise ValueError(str(error)) from error
        with self._lock:
            self._results = products
            self._state = "results"
            self._progress = {
                "phase": "search",
                "current": len(products),
                "total": len(products),
                "message": f"Search complete: {len(products)} result(s)",
            }
        self._append_log(f"Search complete: {len(products)} result(s).")
        return [preview_product(item) for item in products]

    def fetch_selected(
        self, codes: list[str], fetch_number: int, upload_url: str
    ) -> None:
        try:
            normalized_upload_url = sync_cn2bd.owner_base_url(upload_url)
        except argparse.ArgumentTypeError as error:
            raise ValueError(str(error)) from error
        fetch_number = parse_limit(
            fetch_number, "Fetch number", SEARCH_RESULTS_LIMIT
        )
        if not codes or len(set(codes)) != len(codes):
            raise ValueError("Select one or more unique search results.")
        if len(codes) > fetch_number:
            raise ValueError("Selected products cannot exceed the fetch number.")
        with self._lock:
            if self._state in {"searching", "fetching", "starting", "running", "stopping"}:
                raise ValueError("Wait for the current search, fetch, or upload step to finish.")
            if not self._results:
                raise ValueError("Search for products before fetching details.")
            by_code = {str(item.get("code")): item for item in self._results}
            if any(code not in by_code for code in codes):
                raise ValueError("Selection contains a product outside the search results.")
            selected = [by_code[code] for code in codes]
            self._upload_url = normalized_upload_url
            self._fetch_number = max(self._fetch_number, fetch_number)
            self._state = "fetching"
            self._progress = {
                "phase": "fetch",
                "current": 0,
                "total": len(selected),
                "message": f"Fetching details for {len(selected)} product(s)",
            }
            keyword = self._keyword
        threading.Thread(
            target=self._fetch_thread, args=(selected, keyword), daemon=True
        ).start()

    def _fetch_thread(
        self, products: list[dict[str, Any]], keyword: str
    ) -> None:
        self._append_log(f"Fetching full details for {len(products)} selected product(s).")
        completed: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
        failures: list[str] = []
        failure_details: list[str] = []
        completed_count = 0
        with ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, len(products))) as pool:
            future_products = {
                pool.submit(scraper.fetch_product_details, product, REQUEST_TIMEOUT): product
                for product in products
            }
            for future in as_completed(future_products):
                product = future_products[future]
                code = str(product.get("code") or "")
                try:
                    details = future.result()
                    if details is None:
                        raise sync_cn2bd.SyncError(
                            f"SkyBuy detail page unavailable for product {code}."
                        )
                    rows = sync_cn2bd.build_rows_from_products(
                        [product], [details], keyword
                    )
                    completed[code] = (product, rows[0])
                    self._append_log(
                        f"Fetched {rows[0]['SKU']}: {len(json.loads(rows[0]['Images']))} images, "
                        f"{len(json.loads(rows[0]['Specifications']))} specifications, "
                        f"{len(json.loads(rows[0]['Variants']))} variants."
                    )
                except Exception as error:
                    failures.append(code)
                    detail = f"Fetch failed for {code}: {type(error).__name__}: {error}"
                    failure_details.append(detail)
                    self._append_log(detail)
                completed_count += 1
                self._set_progress(
                    "fetch",
                    completed_count,
                    len(products),
                    f"Fetched details for {completed_count}/{len(products)} product(s)",
                )
        with self._lock:
            merged = dict(self._fetched_rows)
            for product in products:
                code = str(product.get("code"))
                if code in completed:
                    merged[code] = completed[code]
            self._fetched_rows = merged
            self._fetch_number = max(self._fetch_number, len(merged), len(products))
            if failures:
                self._state = "fetched" if self._fetched_rows else "fetch_failed"
                self._progress["message"] = (
                    f"Fetched {len(self._fetched_rows)}/{len(products)}; "
                    f"{len(failures)} detail fetch(es) failed"
                )
                summary = (
                    "Detail fetch failed for selected product(s): "
                    + ", ".join(failures)
                    + ". Successfully fetched products remain available."
                )
                self._record_failure(
                    "SkyBuy product detail fetch failed",
                    [*failure_details, summary],
                )
                self._append_log(summary)
            else:
                self._state = "fetched"
                self._progress["message"] = (
                    f"All {len(products)} product detail(s) are ready"
                )
                self._append_log("All selected products are ready for review/upload.")

    def fetched_previews(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                preview_row(row, product)
                for product, row in self._fetched_rows.values()
            ]

    def start_upload(
        self,
        codes: list[str],
        create_number: int,
        username: str | None = None,
        password: str | None = None,
        sku_settings: dict[str, Any] | None = None,
        field_mapping: dict[str, Any] | None = None,
    ) -> int:
        create_number = parse_limit(create_number, "Create number")
        username = username.strip() if username is not None else ""
        if bool(username) != bool(password):
            raise ValueError("Provide both CN2BD username and password, or leave both blank.")
        with self._lock:
            if self._state not in {"fetched", "failed", "stopped", "completed"}:
                raise ValueError("Fetch and review products before uploading.")
            if not codes or len(set(codes)) != len(codes):
                raise ValueError("Select one or more fetched products to upload.")
            if len(codes) > create_number:
                raise ValueError("Upload selection cannot exceed the create number.")
            if any(code not in self._fetched_rows for code in codes):
                raise ValueError("Upload selection contains an unfetched product.")
            if any(
                self._upload_outcomes.get(code) in {"created", "skipped"}
                for code in codes
            ):
                raise ValueError("Successfully processed products cannot be uploaded again.")
            prev_state = self._state
            products = [dict(self._fetched_rows[code][1]) for code in codes]
            keyword = self._keyword
            owner_url = self._upload_url
            self._state = "starting"

        upload_sku_to_code: dict[str, str] = {}
        updated_settings: dict[str, Any] | None = None
        sku_logs: list[str] = []
        if sku_settings is not None:
            try:
                effective_settings = sku_settings
                try:
                    saved_on_disk = sku_matrix.load_settings()
                    effective_settings = sku_matrix.merge_with_saved(
                        sku_settings, saved_on_disk, preserve_unlisted_groups=True
                    )
                except (OSError, ValueError):
                    pass
                products, updated_settings = sku_matrix.apply_sku_matrix(
                    products, effective_settings
                )
            except Exception:
                with self._lock:
                    self._state = prev_state
                raise
            sku_errors = [
                f"{code}: {row['SKU Generation Error']}"
                for code, row in zip(codes, products)
                if row.get("SKU Generation Error")
            ]
            if sku_errors:
                with self._lock:
                    self._state = prev_state
                raise ValueError(
                    "SKU generation failed; fix the matrix before uploading: "
                    + "; ".join(sku_errors)
                )
            upload_sku_to_code = {
                row["SKU"]: code for code, row in zip(codes, products)
            }
            sku_logs = [
                f"CN2BD SKU assigned for SkyBuy product {code}: {row['SKU']}"
                for code, row in zip(codes, products)
            ]

        temp_dir = tempfile.TemporaryDirectory(prefix="cn2bd-selected-")
        try:
            rows_path = Path(temp_dir.name) / "selected_rows.json"
            rows_path.write_text(
                json.dumps(products, ensure_ascii=False), encoding="utf-8"
            )
            command = [
                sys.executable,
                "-u",
                str(ROOT / "sync_cn2bd.py"),
                "--keyword",
                keyword,
                "--max-products",
                str(create_number),
                "--owner-url",
                owner_url,
                "--input-rows",
                str(rows_path),
                "--managed-worker",
            ]
            if username and password:
                command.append("--credentials-stdin")
            if field_mapping is not None:
                mapping_path = Path(temp_dir.name) / "field_mapping.json"
                mapping_path.write_text(
                    json.dumps(field_mapping, ensure_ascii=False), encoding="utf-8"
                )
                command.extend(["--field-mapping", str(mapping_path)])
            try:
                process = subprocess.Popen(
                    command,
                    cwd=ROOT,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.PIPE if username and password else None,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    start_new_session=(os.name == "posix"),
                )
            except OSError as error:
                temp_dir.cleanup()
                with self._lock:
                    self._state = "failed"
                self._record_failure(
                    "Could not start upload worker", [f"Could not start worker: {error}"]
                )
                self._append_log(f"Could not start worker: {error}")
                raise ValueError(f"Could not start worker: {error}") from error
            if username and password:
                try:
                    if process.stdin is None:
                        raise OSError("Worker input pipe was not created.")
                    process.stdin.write(
                        json.dumps(
                            {"username": username, "password": password},
                            ensure_ascii=False,
                        )
                    )
                    process.stdin.close()
                except (BrokenPipeError, OSError) as error:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                    temp_dir.cleanup()
                    with self._lock:
                        self._state = "failed"
                    self._record_failure(
                        "Could not pass sign-in details to upload worker",
                        ["Could not securely pass sign-in details to the worker."],
                    )
                    self._append_log("Could not securely pass sign-in details to the worker.")
                    raise ValueError(
                        "Could not pass sign-in details to the worker."
                    ) from error
        except Exception:
            try:
                temp_dir.cleanup()
            except OSError:
                pass
            raise

        if updated_settings is not None:
            try:
                sku_matrix.save_settings(updated_settings)
            except OSError as error:
                self._append_log(
                    f"Warning: could not persist updated SKU settings: {error}"
                )

        for message in sku_logs:
            self._append_log(message)
        with self._lock:
            self._stop_requested = False
            self._return_code = None
            self._upload_sku_to_code = upload_sku_to_code
            self._upload_batch_codes = set(codes)
            for code in codes:
                self._upload_outcomes[code] = "pending"
            self._state = "running"
            self._started_at = time.time()
            self._progress = {
                "phase": "upload",
                "current": 0,
                "total": len(products),
                "message": "Starting upload worker",
            }
            self._process = process
            self._temp_dir = temp_dir
            reader = threading.Thread(
                target=self._read_output, args=(process,), daemon=True
            )
            self._reader_thread = reader
            reader.start()
        self._append_log(
            f"Uploading {len(products)} selected product(s) to {owner_url}."
        )
        return process.pid

    def _read_output(self, process: subprocess.Popen[str]) -> None:
        output_lines: list[str] = []
        if process.stdout is not None:
            for line in process.stdout:
                output_lines.append(line.rstrip("\r\n"))
                self._append_log(line)
                stripped = line.strip()
                if stripped:
                    history_record: dict[str, Any] | None = None
                    with self._lock:
                        if self._progress["phase"] == "upload":
                            if stripped.startswith("Checking CN2BD SKU:"):
                                checking_sku = stripped.removeprefix(
                                    "Checking CN2BD SKU:"
                                ).strip()
                                code = self._upload_sku_to_code.get(checking_sku)
                                if code is not None:
                                    self._upload_outcomes[code] = "running"
                                    self._upload_reasons.pop(code, None)
                            elif stripped.startswith("Sync complete:"):
                                self._progress["current"] = self._progress["total"]
                            elif stripped.startswith("Product outcome:"):
                                fields = stripped.split(" | ", 2)
                                if len(fields) >= 2:
                                    sku = fields[0].removeprefix(
                                        "Product outcome:"
                                    ).strip()
                                    outcome_status = fields[1].strip()
                                    reason = fields[2].strip() if len(fields) >= 3 else ""
                                    code = self._upload_sku_to_code.get(sku)
                                    if code is None:
                                        code = next(
                                            (
                                                key
                                                for key, (_product, row) in self._fetched_rows.items()
                                                if row.get("SKU", "").strip() == sku
                                            ),
                                            None,
                                        )
                                    if code is not None:
                                        self._upload_outcomes[code] = outcome_status
                                        if reason:
                                            self._upload_reasons[code] = reason
                                        elif outcome_status == "created":
                                            self._upload_reasons[code] = "Uploaded successfully"
                                        elif outcome_status == "skipped":
                                            self._upload_reasons[code] = "Already exists on CN2BD"
                                        batch_codes = getattr(self, "_upload_batch_codes", None) or set(self._upload_outcomes)
                                        done_count = sum(
                                            1
                                            for item_code in batch_codes
                                            if self._upload_outcomes.get(item_code) in {"created", "skipped", "failed"}
                                        )
                                        self._progress["current"] = min(
                                            self._progress["total"], done_count
                                        )
                                        if outcome_status in {"created", "skipped"}:
                                            row_data = (
                                                self._fetched_rows.get(code, ({}, {}))[1]
                                            )
                                            history_record = {
                                                "code": code,
                                                "sku": sku,
                                                "original_sku": str(
                                                    row_data.get("Original SKU")
                                                    or row_data.get("SKU")
                                                    or f"PRD-{code}"
                                                ),
                                                "title": str(
                                                    row_data.get("Product Name")
                                                    or row_data.get("Product")
                                                    or ""
                                                ),
                                                "category": str(row_data.get("Category") or ""),
                                                "status": outcome_status,
                                                "owner_url": self._upload_url,
                                                "uploaded_at": time.strftime(
                                                    "%Y-%m-%d %H:%M:%S"
                                                ),
                                            }
                            self._progress["message"] = stripped
                    if history_record is not None:
                        try:
                            history = load_uploaded_history()
                            history[history_record["code"]] = history_record
                            save_uploaded_history(history)
                        except OSError:
                            pass
        return_code = process.wait()
        with self._lock:
            self._return_code = return_code
            if self._stop_requested:
                self._state = "stopped"
            elif return_code == 0:
                self._state = "completed"
            else:
                self._state = "failed"
            if return_code == 0:
                self._progress["current"] = self._progress["total"]
                self._progress["message"] = "Upload complete. Review per-product outcomes."
            elif self._stop_requested:
                self._progress["message"] = (
                    "Cancellation complete; completed products are retained."
                )
            else:
                self._progress["message"] = "Upload finished with errors. Retry failed products or review logs."
            self._append_log(f"Worker {self._state}; exit code {return_code}.")
            temp_dir = self._temp_dir
            self._temp_dir = None
            failure_context = (
                f"Upload worker {self._state}; exit code {return_code}."
                if return_code != 0
                else None
            )
        if failure_context is not None:
            self._record_failure(failure_context, output_lines)
        if temp_dir is not None:
            try:
                temp_dir.cleanup()
            except OSError as error:
                self._append_log(f"Could not remove temporary selected rows: {error}")

    def stop(self) -> str:
        with self._lock:
            process = self._process
            if process is None or process.poll() is not None:
                return "No upload is currently running."
            self._stop_requested = True
            self._state = "stopping"
            self._progress["message"] = "Stopping upload worker"
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
            else:
                process.terminate()
            return "Cancellation requested; the current product will finish first."

    def shutdown(self, timeout: float = 5.0) -> None:
        self.stop()
        with self._lock:
            reader = self._reader_thread
            temp_dir = self._temp_dir
        if reader is not None and reader.is_alive():
            reader.join(timeout=timeout)
        with self._lock:
            temp_dir = self._temp_dir
            self._temp_dir = None
        if temp_dir is not None:
            try:
                temp_dir.cleanup()
            except OSError:
                pass

    def reset_tables(self) -> None:
        with self._lock:
            if self._state in {"searching", "fetching", "running", "stopping"}:
                raise ValueError("Wait for the current worker operation to finish.")
            self._state = "idle"
            self._return_code = None
            self._started_at = None
            self._results = []
            self._fetched_rows = {}
            self._upload_outcomes = {}
            self._upload_reasons = {}
            self._upload_sku_to_code = {}
            self._keyword = ""
            self._fetch_number = 0
            self._process = None
            self._progress = {
                "phase": "idle",
                "current": 0,
                "total": 0,
                "message": "Ready",
            }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state": self._state,
                "return_code": self._return_code,
                "pid": self._process.pid if self._process is not None else None,
                "started_at": self._started_at,
                "result_count": len(self._results),
                "fetched_count": len(self._fetched_rows),
                "upload_outcomes": dict(self._upload_outcomes),
                "upload_reasons": dict(self._upload_reasons),
                "progress": dict(self._progress),
            }

    def results(self) -> list[dict[str, str]]:
        with self._lock:
            return [preview_product(item) for item in self._results]

    def logs_after(self, cursor: int) -> list[dict[str, Any]]:
        with self._lock:
            return [entry for entry in self._logs if entry["id"] > cursor]


def make_handler(controller: WorkerController, token: str):
    class Handler(BaseHTTPRequestHandler):
        timeout = HANDLER_SOCKET_TIMEOUT

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")

        def _allowed_hosts(self) -> set[str]:
            port = self.server.server_port
            return {
                f"127.0.0.1:{port}",
                f"localhost:{port}",
                f"[::1]:{port}",
            }

        def _check_host(self) -> bool:
            host = self.headers.get("Host", "").strip().lower()
            if host not in self._allowed_hosts():
                self._json({"error": "Invalid Host header."}, 403)
                return False
            return True

        def _check_origin(self) -> bool:
            sec_fetch_site = self.headers.get("Sec-Fetch-Site", "").strip().lower()
            if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
                self._json({"error": "Cross-site request rejected."}, 403)
                return False
            origin = self.headers.get("Origin", "").strip()
            if origin:
                parsed = urlsplit(origin)
                if (
                    parsed.scheme != "http"
                    or parsed.netloc.lower() not in self._allowed_hosts()
                    or parsed.path not in ("", "/")
                ):
                    self._json({"error": "Invalid Origin header."}, 403)
                    return False
            return True

        def _json(self, value: dict[str, Any], status: int = 200) -> None:
            data = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(data)

        def _payload(self, allow_empty: bool = False) -> dict[str, Any]:
            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                if allow_empty:
                    return {}
                raise ValueError("Request body must be between 1 byte and 16 KiB.")
            try:
                length = int(raw_length)
            except ValueError as error:
                raise ValueError("Invalid Content-Length header.") from error
            if length == 0 and allow_empty:
                return {}
            if length < 1 or length > BODY_LIMIT:
                raise ValueError("Request body must be between 1 byte and 16 KiB.")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("Request body must be a JSON object.")
            return payload

        def do_GET(self) -> None:
            if not self._check_host():
                return
            path = urlsplit(self.path)
            if path.path == "/":
                html = PAGE.replace("__TOKEN__", json.dumps(token)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.send_header("Cache-Control", "no-store")
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(html)
            elif path.path == "/api/image":
                image_urls = parse_qs(path.query, keep_blank_values=True).get(
                    "url", []
                )
                if len(image_urls) != 1:
                    self._json({"error": "Provide one product image URL."}, 400)
                    return
                try:
                    content_type, image_data = fetch_thumbnail(image_urls[0])
                except ValueError as error:
                    self._json({"error": str(error)}, 400)
                    return
                except (urllib.error.URLError, OSError) as error:
                    self._json({"error": f"Could not load product image: {error}"}, 502)
                    return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(image_data)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(image_data)
            elif path.path == "/api/status":
                self._json(controller.status())
            elif path.path == "/api/results":
                self._json({"products": controller.results()})
            elif path.path == "/api/fetched":
                self._json({"products": controller.fetched_previews()})
            elif path.path == "/api/logs":
                try:
                    after = int(parse_qs(path.query).get("after", ["0"])[0])
                except ValueError:
                    self._json({"error": "Invalid log cursor."}, 400)
                    return
                self._json({"logs": controller.logs_after(max(0, after))})
            elif path.path == "/api/env":
                if self.headers.get("X-Worker-Token") != token:
                    self._json({"error": "Request token is missing or invalid."}, 403)
                    return
                try:
                    self._json(load_env_config())
                except (OSError, ValueError) as error:
                    self._json({"error": str(error)}, 500)
            elif path.path == "/api/sku-settings":
                if self.headers.get("X-Worker-Token") != token:
                    self._json({"error": "Request token is missing or invalid."}, 403)
                    return
                try:
                    settings = sku_matrix.load_settings()
                    self._json(
                        {
                            "sku_mode": settings.get("sku_mode", "generate"),
                            "shop_code": settings.get("shop_code", "SKY"),
                        }
                    )
                except (OSError, ValueError) as error:
                    self._json({"error": str(error)}, 500)
            else:
                self._json({"error": "Not found."}, 404)

        def do_POST(self) -> None:
            if not self._check_host() or not self._check_origin():
                return
            if self.headers.get("X-Worker-Token") != token:
                self._json({"error": "Request token is missing or invalid."}, 403)
                return
            try:
                allow_empty = self.path in {"/api/stop", "/api/reset"}
                payload = self._payload(allow_empty=allow_empty)
                if self.path == "/api/search":
                    products = controller.search(
                        str(payload.get("base_url", "")),
                        str(payload.get("keyword", "")),
                    )
                    self._json({"products": products})
                elif self.path == "/api/fetch":
                    codes = payload.get("codes")
                    if not isinstance(codes, list) or not all(
                        isinstance(code, str) for code in codes
                    ):
                        raise ValueError("Selected product codes must be a list.")
                    fetch_number = parse_limit(
                        payload.get("fetch_number"),
                        "Fetch number",
                        SEARCH_RESULTS_LIMIT,
                    )
                    controller.fetch_selected(
                        codes,
                        fetch_number,
                        str(payload.get("upload_url", "")),
                    )
                    self._json({"state": "fetching"}, 202)
                elif self.path == "/api/start":
                    codes = payload.get("codes")
                    if not isinstance(codes, list) or not all(
                        isinstance(code, str) for code in codes
                    ):
                        raise ValueError("Upload product codes must be a list.")
                    create_number = parse_limit(
                        payload.get("create_number"), "Create number"
                    )
                    username = payload.get("username", "")
                    password = payload.get("password", "")
                    if not isinstance(username, str) or not isinstance(password, str):
                        raise ValueError("CN2BD sign-in fields must be text.")
                    web_sku_settings = sku_matrix.load_settings()
                    pid = controller.start_upload(
                        codes,
                        create_number,
                        username=username or None,
                        password=password or None,
                        sku_settings=web_sku_settings,
                    )
                    self._json({"pid": pid, "state": "running"}, 202)
                elif self.path == "/api/sku-settings":
                    mode = str(payload.get("sku_mode", "")).strip().casefold()
                    if mode not in sku_matrix.SKU_MODES:
                        raise ValueError("SKU mode must be 'generate' or 'original'.")
                    settings = sku_matrix.load_settings()
                    settings["sku_mode"] = mode
                    saved = sku_matrix.save_settings(settings)
                    self._json(
                        {
                            "saved": True,
                            "sku_mode": saved["sku_mode"],
                            "shop_code": saved["shop_code"],
                        }
                    )
                elif self.path == "/api/env":
                    values = {}
                    for field in _ENV_FIELD_TO_KEY:
                        if field in payload:
                            val = payload[field]
                            if not isinstance(val, str):
                                raise ValueError(f"{field} must be text.")
                            values[field] = val
                    save_env_config(values)
                    self._json({"saved": True, "config": load_env_config()})
                elif self.path == "/api/stop":
                    self._json({"message": controller.stop()})
                elif self.path == "/api/reset":
                    controller.reset_tables()
                    self._json({"state": "idle"})
                else:
                    self._json({"error": "Not found."}, 404)
            except (ValueError, json.JSONDecodeError) as error:
                self._json({"error": str(error)}, 400)
            except (scraper.ScrapeError, sync_cn2bd.SyncError, OSError) as error:
                self._json({"error": str(error)}, 502)

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    return Handler


def positive_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a port number") from error
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return port


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Start a localhost web interface for the CN2BD worker."
    )
    parser.add_argument("--port", type=positive_port, default=8765)
    args = parser.parse_args()
    controller = WorkerController()
    token = secrets.token_urlsafe(32)
    try:
        server = ThreadingHTTPServer(
            ("127.0.0.1", args.port), make_handler(controller, token)
        )
    except OSError as error:
        print(f"Could not start worker interface: {error}", file=sys.stderr)
        return 1
    print(f"CN2BD Worker Manager: http://127.0.0.1:{args.port}")
    print("Open that address in VS Code's Simple Browser or your preferred browser.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping worker manager.")
        controller.shutdown()
    finally:
        controller.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
