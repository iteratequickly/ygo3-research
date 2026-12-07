"""GUI launcher, BP manager, Card IDs generator and LM Studio NPC AI manager for YGO3."""

from __future__ import annotations

import json
import os
import ctypes
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import eel

try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
except ImportError:
    requests = None
    HTTPAdapter = None
    Retry = None

try:
    import tkinter as tk
    from tkinter import filedialog
except ImportError:
    tk = None
    filedialog = None


# ============================================================
# PATHS AND CONSTANTS - PYINSTALLER COMPATIBLE
# ============================================================

if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(sys._MEIPASS)
else:
    APP_DIR = Path(__file__).resolve().parent
    RESOURCE_DIR = APP_DIR

WEB_DIR = RESOURCE_DIR / "web"
CONFIG_FILE = APP_DIR / "ygo3_launcher_config.json"

DEFAULT_SERVER = APP_DIR / "ygo3_server.py"
if not DEFAULT_SERVER.exists():
    DEFAULT_SERVER = RESOURCE_DIR / "ygo3_server.py"

DEFAULT_CARD_IDS_FILE = APP_DIR / "card-ids.json"

MAX_BP = 0xFFFFFFFF

LLM_RESPONSE_BEGIN = "[LLM_RESPONSE_BEGIN]"
LLM_RESPONSE_END = "[LLM_RESPONSE_END]"
LLM_RESPONSE_SINGLE = "[LLM_RESPONSE]"

YGOPRO_API_URL = "https://db.ygoprodeck.com/api/v7/cardinfo.php"
REQUEST_TIMEOUT = (15, 300)
PAGE_SIZE = 1000
USER_AGENT = "CardJsonGenerator/2.0"

FEATURE_ENDPOINTS = {
    "packs": "/api/features/packs",
    "replays": "/api/features/replays",
    "banlists": "/api/features/banlists",
    "players": "/api/features/leaderboard",
    "duellogs": "/api/features/duellogs",
}

DEFAULTS = {
    "server_script": str(DEFAULT_SERVER),
    "python_executable": "",
    "game_dir": "",
    "ocg_dll": "",
    "card_database": "",
    "script_dir": "",
    "data_dir": str(APP_DIR / "data"),
    "web_dir": str(APP_DIR / "www"),
    "card_ids_output": str(DEFAULT_CARD_IDS_FILE),
    "host": "",
    "front_address": "",
    "gate_port": "",
    "front_port": "",
    "duel_port": "",
    "http_port": "",
    "admin_host": "",
    "admin_port": "",
    "user_id": "1001",
    "npc_ai_enabled": "true",
    "lm_studio_url": "http://localhost:1234/v1",
    "lm_studio_model": "",
    "npc_ai_timeout": "30",
    "gui_theme": "dark",
    "gui_font_family": "Inter",
    "gui_font_size": "14",
    "magpie_game_exe": "",
    "magpie_exe": "",
    "magpie_model": "Anime4K",
    "magpie_hotkey": "Alt+Shift+A",
    "magpie_close_game_on_gui_exit": "false",
    "magpie_close_app_on_exit": "false",
}

config = DEFAULTS.copy()

server_process: subprocess.Popen | None = None
magpie_game_process: subprocess.Popen | None = None
magpie_process: subprocess.Popen | None = None
magpie_lock = threading.RLock()
magpie_hotkey_stop = threading.Event()
magpie_hotkey_thread: threading.Thread | None = None
server_lock = threading.RLock()
bp_lock = threading.Lock()
card_generator_lock = threading.Lock()
ai_models_lock = threading.Lock()
card_db_lock = threading.Lock()

# Discovered from the running server's actual startup output.
runtime_http_host: str | None = None
runtime_http_port: int | None = None

available_models: list[str] = []
loaded_model_instances: dict[str, list[str]] = {}

card_name_cache: dict[int, str] = {}
card_db: sqlite3.Connection | None = None
card_db_path: str | None = None


# ============================================================
# FRONTEND EVENTS
# ============================================================


def emit(event_name, *args):
    """Safely call a JavaScript function exposed to Eel."""
    try:
        getattr(eel, event_name)(*args)
    except Exception:
        pass


def server_log(message):
    emit("on_server_log", str(message))


def ai_log(message):
    emit("on_ai_log", str(message))


def card_log(message):
    emit("on_card_log", str(message))


def status_changed(running, message=""):
    emit("on_server_status", bool(running), str(message))


# ============================================================
# CONFIGURATION & FILE DIALOGS
# ============================================================


def load_config():
    global config

    config = DEFAULTS.copy()

    try:
        if CONFIG_FILE.exists():
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))

            if isinstance(loaded, dict):
                if isinstance(loaded.get("config"), dict):
                    loaded = loaded["config"]

                config.update(
                    {
                        key: str(value)
                        for key, value in loaded.items()
                        if key in DEFAULTS
                    }
                )

    except (OSError, json.JSONDecodeError) as exc:
        server_log(f"Could not read config; defaults loaded: {exc}")

    return config


def save_config_data(values=None):
    global config

    if values is not None:
        if not isinstance(values, dict):
            raise ValueError("Configuration must be an object.")

        for key, value in values.items():
            if key in DEFAULTS:
                config[key] = str(value)

    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(
        json.dumps(config, indent=2) + "\n",
        encoding="utf-8",
    )

    return config


def _normalize_filetypes(filetypes):
    if not filetypes:
        return [("All files", "*.*")]

    normalized = []

    for item in filetypes:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            normalized.append((str(item[0]), str(item[1])))

    return normalized or [("All files", "*.*")]


@eel.expose
def browse_file(title="Select File", filetypes=None):
    if tk is None or filedialog is None:
        return ""

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)

    try:
        selected = filedialog.askopenfilename(
            title=str(title or "Select File"),
            initialdir=str(APP_DIR),
            filetypes=_normalize_filetypes(filetypes),
        )
        return str(selected or "")
    finally:
        root.destroy()


@eel.expose
def browse_save_file(
    title="Save File As",
    filetypes=None,
    defaultextension=".json",
):
    if tk is None or filedialog is None:
        return ""

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)

    try:
        selected = filedialog.asksaveasfilename(
            title=str(title or "Save File As"),
            initialdir=str(APP_DIR),
            defaultextension=str(defaultextension or ""),
            filetypes=_normalize_filetypes(filetypes),
        )
        return str(selected or "")
    finally:
        root.destroy()


@eel.expose
def browse_directory(title="Select Directory"):
    if tk is None or filedialog is None:
        return ""

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)

    try:
        selected = filedialog.askdirectory(
            title=str(title or "Select Directory"),
            initialdir=str(APP_DIR),
        )
        return str(selected or "")
    finally:
        root.destroy()


@eel.expose
def get_local_runtime_file_path(file_name, create_if_missing=False):
    """Resolve a file path beside the launcher."""
    try:
        file_str = str(file_name).strip()
        target_path = APP_DIR / file_str

        if file_str == "ygo3_server.py":
            if not target_path.exists() and (RESOURCE_DIR / "ygo3_server.py").exists():
                target_path = RESOURCE_DIR / "ygo3_server.py"

        elif create_if_missing:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            target_path.touch(exist_ok=True)

        server_log(f"Resolved local file path: {target_path}")

        return {
            "success": True,
            "path": str(target_path),
        }

    except Exception as exc:
        server_log(f"Failed to resolve local file path '{file_name}': {exc}")
        return {
            "success": False,
            "error": str(exc),
        }


@eel.expose
def get_local_runtime_path(folder_name):
    """Resolve and create a directory beside the launcher."""
    try:
        target_path = APP_DIR / str(folder_name).strip()
        target_path.mkdir(parents=True, exist_ok=True)

        server_log(f"Created/Resolved local directory: {target_path}")

        return {
            "success": True,
            "path": str(target_path),
        }

    except Exception as exc:
        server_log(f"Failed to create local directory '{folder_name}': {exc}")
        return {
            "success": False,
            "error": str(exc),
        }


@eel.expose
def get_config():
    return dict(config)


@eel.expose
def ygo3_launcher_config():
    return get_config()


@eel.expose
def save_config(values):
    try:
        save_config_data(values)
        refreshed = load_config()

        server_log(f"Settings saved to {CONFIG_FILE}")

        return {
            "success": True,
            "config": dict(refreshed),
        }

    except Exception as exc:
        return {
            "success": False,
            "error": str(exc),
        }


@eel.expose
def import_launcher_config(text):
    try:
        if isinstance(text, dict):
            imported = text
        else:
            imported = json.loads(str(text))

        if not isinstance(imported, dict):
            raise ValueError("The imported configuration must be a JSON object.")

        if isinstance(imported.get("config"), dict):
            imported = imported["config"]

        allowed = {
            key: str(value) for key, value in imported.items() if key in DEFAULTS
        }

        if not allowed:
            raise ValueError("No recognised YGO3 configuration settings were found.")

        save_config_data(allowed)

        server_log(f"Imported {len(allowed)} configuration settings.")

        return {
            "success": True,
            "config": dict(config),
            "imported": len(allowed),
        }

    except json.JSONDecodeError as exc:
        return {
            "success": False,
            "error": f"Invalid JSON configuration: {exc}",
        }

    except Exception as exc:
        return {
            "success": False,
            "error": str(exc),
        }


# ============================================================
# MAGPIE GAME UPSCALING
# ============================================================


def _magpie_windows_api():
    if os.name != "nt":
        raise RuntimeError("Magpie integration is available on Windows 10/11 only.")
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.EnumWindows.argtypes = [
        ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM),
        wintypes.LPARAM,
    ]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetActiveWindow.argtypes = [wintypes.HWND]
    user32.SetActiveWindow.restype = wintypes.HWND
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.keybd_event.argtypes = [
        ctypes.c_byte,
        ctypes.c_byte,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    return ctypes, wintypes, user32, kernel32


def _magpie_find_game_window(pid):
    ctypes, wintypes, user32, _ = _magpie_windows_api()
    found = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, 4):
            return True
        owner_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if owner_pid.value == pid:
            title_len = user32.GetWindowTextLengthW(hwnd)
            if title_len >= 0:
                found.append(hwnd)
        return True

    callback_ref = callback_type(callback)
    user32.EnumWindows(callback_ref, 0)
    return found[0] if found else None


def _magpie_window_class(hwnd):
    ctypes, _, user32, _ = _magpie_windows_api()
    buf = ctypes.create_unicode_buffer(512)
    user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value


def _magpie_config_path(executable):
    exe = Path(executable)
    portable = exe.parent / "config" / "config.json"
    if portable.is_file():
        return portable
    root = (
        pathlib.Path(
            os.environ.get("LOCALAPPDATA", pathlib.Path.home() / "AppData/Local")
        )
        / "Magpie"
        / "config"
    )
    if root.is_dir():
        versions = []
        for child in root.iterdir():
            cfg = child / "config.json"
            if child.is_dir() and cfg.is_file():
                ver = (
                    int(child.name[1:])
                    if child.name.startswith("v") and child.name[1:].isdigit()
                    else 0
                )
                versions.append((ver, cfg))
        if versions:
            return max(versions, key=lambda item: item[0])[1]
    return None


def _magpie_modes(config_path):
    if not config_path or not config_path.is_file():
        return []
    try:
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        return [
            str(x.get("name", "")).strip()
            for x in data.get("scalingModes", [])
            if isinstance(x, dict) and str(x.get("name", "")).strip()
        ]
    except Exception:
        return []


def _magpie_prepare_profile(config_path, game_exe, window_class, model):
    data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    modes = data.get("scalingModes", [])
    profiles = data.get("profiles", [])
    index = next(
        (
            i
            for i, item in enumerate(modes)
            if isinstance(item, dict)
            and str(item.get("name", "")).casefold() == model.casefold()
        ),
        None,
    )
    if index is None:
        raise RuntimeError(
            f"Magpie scaling model '{model}' was not found in its configuration."
        )
    if not isinstance(profiles, list) or not profiles:
        raise RuntimeError("Magpie config has no profile template.")
    game_path = os.path.abspath(str(game_exe))
    normalized = os.path.normcase(game_path)
    profile = next(
        (
            p
            for p in profiles
            if isinstance(p, dict)
            and os.path.normcase(os.path.abspath(str(p.get("pathRule", ""))))
            == normalized
            and p.get("classNameRule") == window_class
        ),
        None,
    )
    if profile is None:
        profile = dict(profiles[0]) if isinstance(profiles[0], dict) else {}
        profiles.append(profile)
    profile.update(
        {
            "name": "YGO3",
            "packaged": False,
            "pathRule": game_path,
            "classNameRule": window_class,
            "autoScale": 0,
            "scalingMode": index,
            "3DGameMode": False,
        }
    )
    tmp = config_path.with_name(config_path.name + ".ygo3.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, config_path)
    return index


def _magpie_focus_game_window(hwnd, timeout=2.0):
    """Make the game—not the Eel browser window—the foreground target for Magpie."""
    ctypes, wintypes, user32, kernel32 = _magpie_windows_api()
    if not hwnd or not user32.IsWindow(hwnd):
        raise RuntimeError("The YGO3 game window is no longer available.")

    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    current_tid = kernel32.GetCurrentThreadId()
    game_tid = user32.GetWindowThreadProcessId(hwnd, None)
    foreground = user32.GetForegroundWindow()
    foreground_tid = (
        user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
    )
    attached = []
    try:
        for tid in {game_tid, foreground_tid}:
            if (
                tid
                and tid != current_tid
                and user32.AttachThreadInput(current_tid, tid, True)
            ):
                attached.append(tid)
        user32.BringWindowToTop(hwnd)
        user32.SetActiveWindow(hwnd)
        user32.SetForegroundWindow(hwnd)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if user32.GetForegroundWindow() == hwnd:
                return True
            time.sleep(0.05)
    finally:
        for tid in reversed(attached):
            user32.AttachThreadInput(current_tid, tid, False)

    raise RuntimeError(
        "Windows would not give the game focus. Click the YGO3 game window once, "
        "then use the Magpie toggle button again. The shortcut was not sent to the GUI."
    )


def _magpie_send_hotkey(shortcut):
    ctypes, _, user32, _ = _magpie_windows_api()
    modifiers = {"ALT": 0x12, "CTRL": 0x11, "CONTROL": 0x11, "SHIFT": 0x10}
    parts = [p.strip().upper() for p in shortcut.split("+") if p.strip()]
    if len(parts) == 1 and parts[0] == "F11":
        user32.keybd_event(0x7A, 0, 0, 0)
        time.sleep(0.04)
        user32.keybd_event(0x7A, 0, 0x0002, 0)
        return
    if len(parts) < 2 or any(p not in modifiers for p in parts[:-1]):
        raise ValueError(
            "Magpie hotkey must use modifiers plus a letter/digit, or F11."
        )
    key = parts[-1]
    if len(key) != 1 or not key.isalnum():
        raise ValueError("Magpie hotkey's final key must be one letter or digit.")
    pressed = []
    try:
        for part in parts[:-1]:
            vk = modifiers[part]
            user32.keybd_event(vk, 0, 0, 0)
            pressed.append(vk)
        time.sleep(0.04)
        vk = ord(key)
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.04)
        user32.keybd_event(vk, 0, 0x0002, 0)
    finally:
        for vk in reversed(pressed):
            user32.keybd_event(vk, 0, 0x0002, 0)


def _magpie_pids_for_executable(executable):
    """Find running processes whose full image path matches this executable."""
    if os.name != "nt" or not executable:
        return []
    ctypes, wintypes, _, kernel32 = _magpie_windows_api()

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESSENTRY32W),
    ]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESSENTRY32W),
    ]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    expected = os.path.normcase(os.path.abspath(str(executable)))
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if snapshot == ctypes.c_void_p(-1).value:
        return []
    matches = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            pid = int(entry.th32ProcessID)
            handle = kernel32.OpenProcess(
                0x1000, False, pid
            )  # PROCESS_QUERY_LIMITED_INFORMATION
            if handle:
                try:
                    buf = ctypes.create_unicode_buffer(32768)
                    size = wintypes.DWORD(len(buf))
                    if kernel32.QueryFullProcessImageNameW(
                        handle, 0, buf, ctypes.byref(size)
                    ):
                        actual = os.path.normcase(os.path.abspath(buf.value))
                        if actual == expected:
                            matches.append(pid)
                finally:
                    kernel32.CloseHandle(handle)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return matches


def _magpie_kill_pid_tree(pid, label):
    if not pid:
        return False
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=flags,
            )
            return True
        except Exception:
            pass
    return False


def _magpie_stop_all(close_game=True, close_magpie=True):
    """Stop selected tracked process trees; Magpie may be left running by user preference."""
    global magpie_game_process, magpie_process, magpie_hotkey_thread
    magpie_hotkey_stop.set()
    monitor = magpie_hotkey_thread
    if monitor is not None and monitor is not threading.current_thread():
        monitor.join(timeout=0.75)
    magpie_hotkey_thread = None
    with magpie_lock:
        game_proc, app_proc = magpie_game_process, magpie_process
        if close_game:
            magpie_game_process = None
        if close_magpie:
            magpie_process = None
        game_exe = config.get("magpie_game_exe", "") if close_game else ""
        magpie_exe = config.get("magpie_exe", "") if close_magpie else ""

    stopped = []
    # Include exact-path matches because Magpie can hand off to an existing tray instance
    # and the Popen process may exit even though the real tray process remains alive.
    targets = []
    for proc, enabled in ((game_proc, close_game), (app_proc, close_magpie)):
        if enabled and proc is not None:
            targets.append((proc.pid, "tracked"))
    for exe in (game_exe, magpie_exe):
        if exe and Path(exe).is_file():
            try:
                targets.extend(
                    (pid, "matched") for pid in _magpie_pids_for_executable(exe)
                )
            except Exception:
                pass

    seen = set()
    for pid, _kind in targets:
        if pid in seen:
            continue
        seen.add(pid)
        _magpie_kill_pid_tree(pid, "YGO3/Magpie")

    for proc, label, enabled in (
        (game_proc, "YGO3 game", close_game),
        (app_proc, "Magpie", close_magpie),
    ):
        if enabled and proc is not None:
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
            stopped.append(label)

    # Verify that exact executable instances have exited; make a final tree-kill pass.
    for exe in (game_exe, magpie_exe):
        if exe and Path(exe).is_file():
            try:
                for pid in _magpie_pids_for_executable(exe):
                    _magpie_kill_pid_tree(pid, "YGO3/Magpie")
            except Exception:
                pass
    selected = []
    if close_game:
        selected.append("YGO3")
    if close_magpie:
        selected.append("Magpie")
    return (
        (" and ".join(selected) + " shutdown requested (including child processes).")
        if selected
        else "Automatic process closing is disabled; both processes were left running."
    )


def _magpie_f11_monitor():
    """Use F11 only while the tracked YGO3 game window is foreground."""
    was_down = False
    try:
        ctypes, wintypes, user32, _ = _magpie_windows_api()
        while not magpie_hotkey_stop.is_set():
            with magpie_lock:
                proc = magpie_game_process
            if proc is None or proc.poll() is not None:
                # Game closed normally or crashed: optionally clean up the tray-resident Magpie.
                close_magpie = str(
                    config.get("magpie_close_app_on_exit", "false")
                ).lower() in ("true", "1", "yes", "on")
                if close_magpie:
                    _magpie_stop_all(close_game=False, close_magpie=True)
                else:
                    magpie_hotkey_stop.set()
                return
            down = bool(user32.GetAsyncKeyState(0x7A) & 0x8000)  # VK_F11
            if down and not was_down:
                with magpie_lock:
                    shortcut = str(config.get("magpie_hotkey", "Alt+Shift+A")).strip()
                hwnd = _magpie_find_game_window(proc.pid)
                foreground = user32.GetForegroundWindow()
                if hwnd and foreground:
                    owner = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(foreground, ctypes.byref(owner))
                    if owner.value == proc.pid:
                        try:
                            _magpie_send_hotkey(shortcut)
                        except Exception:
                            pass
            was_down = down
            magpie_hotkey_stop.wait(0.035)
    except Exception:
        return


def _magpie_start_f11_monitor():
    global magpie_hotkey_thread
    magpie_hotkey_stop.clear()
    if magpie_hotkey_thread is None or not magpie_hotkey_thread.is_alive():
        magpie_hotkey_thread = threading.Thread(
            target=_magpie_f11_monitor, name="YGO3-Magpie-F11", daemon=True
        )
        magpie_hotkey_thread.start()


@eel.expose
def magpie_get_status():
    with magpie_lock:
        game_proc, app_proc = magpie_game_process, magpie_process
    game_pids = (
        _magpie_pids_for_executable(config.get("magpie_game_exe", ""))
        if os.name == "nt"
        else []
    )
    app_pids = (
        _magpie_pids_for_executable(config.get("magpie_exe", ""))
        if os.name == "nt"
        else []
    )
    game_running = bool(game_pids) or (
        game_proc is not None and game_proc.poll() is None
    )
    magpie_running = bool(app_pids) or (
        app_proc is not None and app_proc.poll() is None
    )
    return {
        "game_running": game_running,
        "magpie_running": magpie_running,
        "game_pid": (
            game_pids[0]
            if game_pids
            else game_proc.pid if game_running and game_proc else None
        ),
        "magpie_pid": (
            app_pids[0]
            if app_pids
            else app_proc.pid if magpie_running and app_proc else None
        ),
    }


@eel.expose
def magpie_get_models(executable=""):
    exe = str(executable or config.get("magpie_exe", "")).strip()
    if not exe or not Path(exe).is_file():
        return {
            "success": False,
            "models": [],
            "error": "Select a valid Magpie.exe first.",
        }
    models = _magpie_modes(_magpie_config_path(exe))
    if not models:
        return {
            "success": False,
            "models": [],
            "error": "Magpie config not found. Open Magpie once, then refresh models.",
        }
    return {"success": True, "models": models}


@eel.expose
def magpie_launch_and_scale(values=None):
    global magpie_game_process, magpie_process
    try:
        if os.name != "nt":
            raise RuntimeError("Magpie integration requires Windows 10/11.")
        values = values if isinstance(values, dict) else {}
        game = str(
            values.get("magpie_game_exe", config.get("magpie_game_exe", ""))
        ).strip()
        magpie = str(values.get("magpie_exe", config.get("magpie_exe", ""))).strip()
        model = str(
            values.get("magpie_model", config.get("magpie_model", "Anime4K"))
        ).strip()
        hotkey = str(
            values.get("magpie_hotkey", config.get("magpie_hotkey", "Alt+Shift+A"))
        ).strip()
        if not Path(game).is_file():
            raise FileNotFoundError("Select the YGO3 game executable.")
        if not Path(magpie).is_file():
            raise FileNotFoundError("Select Magpie.exe.")
        with magpie_lock:
            if magpie_game_process is not None and magpie_game_process.poll() is None:
                raise RuntimeError("The game launched by this GUI is already running.")
            magpie_game_process = subprocess.Popen([game], cwd=str(Path(game).parent))
            game_proc = magpie_game_process
        # Start lifecycle monitoring immediately so early crashes are also observed.
        _magpie_start_f11_monitor()
        deadline = time.monotonic() + 35
        hwnd = None
        while time.monotonic() < deadline and game_proc.poll() is None:
            hwnd = _magpie_find_game_window(game_proc.pid)
            if hwnd:
                break
            time.sleep(0.25)
        if not hwnd:
            raise RuntimeError("Could not find the game's window within 35 seconds.")
        class_name = _magpie_window_class(hwnd)
        config_path = _magpie_config_path(magpie)
        if config_path is None:
            # First-run initialization: launch Magpie in tray mode so it creates its config.
            magpie_process = subprocess.Popen(
                [magpie, "-t"], cwd=str(Path(magpie).parent)
            )
            init_deadline = time.monotonic() + 12
            while time.monotonic() < init_deadline:
                config_path = _magpie_config_path(magpie)
                if config_path:
                    break
                time.sleep(0.25)
        if config_path is None:
            raise RuntimeError(
                "Magpie configuration was not found. Start Magpie manually once, then retry."
            )
        if model not in _magpie_modes(config_path):
            raise RuntimeError(
                f"Model '{model}' is not available in Magpie. Refresh the model list."
            )
        _magpie_prepare_profile(config_path, game, class_name, model)
        with magpie_lock:
            if magpie_process is None or magpie_process.poll() is not None:
                magpie_process = subprocess.Popen(
                    [magpie, "-t"], cwd=str(Path(magpie).parent)
                )
        _magpie_focus_game_window(hwnd)
        _magpie_start_f11_monitor()
        time.sleep(0.35)
        _magpie_send_hotkey(hotkey)
        save_config_data(
            {
                "magpie_game_exe": game,
                "magpie_exe": magpie,
                "magpie_model": model,
                "magpie_hotkey": hotkey,
            }
        )
        return {
            "success": True,
            "message": f"Game launched; Magpie scaling triggered with {model}.",
        }
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@eel.expose
def magpie_toggle_scaling(hotkey=None):
    try:
        shortcut = str(hotkey or config.get("magpie_hotkey", "Alt+Shift+A")).strip()
        with magpie_lock:
            proc = magpie_game_process
        if proc is None or proc.poll() is not None:
            raise RuntimeError(
                "Launch YGO3 using the Magpie launcher first; there is no tracked game window to target."
            )
        hwnd = _magpie_find_game_window(proc.pid)
        if not hwnd:
            raise RuntimeError(
                "Could not find the YGO3 game window. Make sure the game is running."
            )
        _magpie_focus_game_window(hwnd)
        time.sleep(0.15)
        _magpie_send_hotkey(shortcut)
        return {
            "success": True,
            "message": f"Sent Magpie toggle shortcut ({shortcut}) to the focused YGO3 window.",
        }
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def _magpie_close_tracked_process(process, label):
    if process is None or process.poll() is not None:
        return f"{label} was not running (or was not launched by this GUI)."
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)
    return f"{label} closed."


@eel.expose
def magpie_stop_game():
    try:
        return {"success": True, "message": _magpie_stop_all()}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@eel.expose
def magpie_close_app():
    try:
        return {"success": True, "message": _magpie_stop_all()}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


# ============================================================
# ENVIRONMENT
# ============================================================


def environment():
    """Build the exact YGO3 environment variables."""
    env = os.environ.copy()

    mappings = (
        ("game_dir", "YGO3_GAME_DIR"),
        ("ocg_dll", "YGO3_DLL_PATH"),
        ("card_database", "YGO3_CARD_DB"),
        ("script_dir", "YGO3_SCRIPT_DIR"),
        ("data_dir", "YGO3_DATA_DIR"),
        ("web_dir", "YGO3_WEB_DIR"),
        ("host", "YGO3_HOST"),
        ("front_address", "YGO3_FRONT_ADDRESS"),
        ("gate_port", "YGO3_GATE_PORT"),
        ("front_port", "YGO3_FRONT_PORT"),
        ("duel_port", "YGO3_DUEL_PORT"),
        ("http_port", "YGO3_HTTP_PORT"),
    )

    for config_key, env_key in mappings:
        value = config.get(config_key, "").strip()
        if value:
            env[env_key] = value

    env["YGO3_NPC_AI_ENABLED"] = (
        "1"
        if config.get(
            "npc_ai_enabled",
            "true",
        ).lower()
        in ("true", "1", "yes", "on")
        else "0"
    )

    env["YGO3_LM_STUDIO_URL"] = config.get(
        "lm_studio_url",
        "http://localhost:1234/v1",
    ).rstrip("/")

    env["YGO3_LM_STUDIO_MODEL"] = config.get(
        "lm_studio_model",
        "",
    )

    env["YGO3_NPC_AI_TIMEOUT"] = config.get(
        "npc_ai_timeout",
        "30",
    )

    return env


# ============================================================
# PYTHON DISCOVERY AND VALIDATION
# ============================================================


def python_info(executable):
    exe = str(Path(executable).expanduser())

    if not Path(exe).is_file():
        raise FileNotFoundError(f"Python executable not found: {exe}")

    code = (
        "import struct,sys;"
        "print(('32' if struct.calcsize('P')*8==32 else '64')+'|'+"
        "sys.version.split()[0]+'|'+sys.executable)"
    )

    result = subprocess.run(
        [exe, "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=getattr(
            subprocess,
            "CREATE_NO_WINDOW",
            0,
        ),
    )

    if result.returncode:
        raise RuntimeError(
            (result.stderr or result.stdout).strip() or "Could not run Python."
        )

    lines = result.stdout.strip().splitlines()

    if not lines:
        raise RuntimeError("Python returned no version information.")

    bits, version, actual_exe = lines[-1].split("|", 2)

    return bits == "32", version, actual_exe


def check_python_executable(executable):
    is_32, version, actual_exe = python_info(executable)

    if not is_32:
        raise RuntimeError(
            f"Selected Python is 64-bit (Python {version}). "
            "YGO3 requires 32-bit Python."
        )

    result = subprocess.run(
        [
            actual_exe,
            "-c",
            "from Crypto.Cipher import Blowfish; print('Crypto OK')",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=getattr(
            subprocess,
            "CREATE_NO_WINDOW",
            0,
        ),
    )

    if result.returncode != 0:
        error = (result.stderr or result.stdout).strip()

        raise RuntimeError(
            "Python is 32-bit, but PyCryptodome is missing "
            "or cannot be imported.\n\n"
            "Install it using:\n\n"
            f'"{actual_exe}" -m pip install pycryptodome'
            f"\n\nPython output:\n{error}"
        )

    return {
        "success": True,
        "version": version,
        "executable": actual_exe,
        "architecture": "32-bit",
        "blowfish": True,
    }


@eel.expose
def check_python():
    executable = config.get(
        "python_executable",
        "",
    ).strip()

    if not executable:
        return {
            "success": False,
            "error": ("Select or find a 32-bit Python executable first."),
        }

    try:
        result = check_python_executable(executable)

        server_log(
            f"Verified 32-bit Python {result['version']}: " f"{result['executable']}"
        )
        server_log("Verified Crypto.Cipher.Blowfish")

        return result

    except Exception as exc:
        server_log(f"Python check failed: {exc}")

        return {
            "success": False,
            "error": str(exc),
        }


def python_candidates():
    candidates = []
    seen = set()

    def add(path):
        if not path:
            return

        path = str(Path(os.path.expandvars(str(path))).expanduser())

        key = os.path.normcase(os.path.abspath(path))

        if key not in seen and Path(path).is_file():
            seen.add(key)
            candidates.append(path)

    if struct.calcsize("P") * 8 == 32:
        add(sys.executable)

    for name in ("python.exe", "python3.exe"):
        add(shutil.which(name))

    launcher = shutil.which("py.exe") or shutil.which("py")

    if launcher:
        try:
            result = subprocess.run(
                [launcher, "-0p"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=getattr(
                    subprocess,
                    "CREATE_NO_WINDOW",
                    0,
                ),
            )

            for line in (result.stdout + "\n" + result.stderr).splitlines():

                match = re.search(
                    r"([A-Za-z]:\\.*?python(?:w)?\.exe)\s*$",
                    line,
                    re.I,
                )

                if match and ("-32" in line or "32 bit" in line.lower()):
                    add(match.group(1))

        except (OSError, subprocess.SubprocessError):
            pass

    if os.name == "nt":
        try:
            import winreg

            roots = (
                winreg.HKEY_CURRENT_USER,
                winreg.HKEY_LOCAL_MACHINE,
            )

            views = [0]

            if hasattr(winreg, "KEY_WOW64_32KEY"):
                views.append(winreg.KEY_WOW64_32KEY)

            for root in roots:
                for view in views:
                    base = r"Software\Python\PythonCore"

                    try:
                        with winreg.OpenKey(
                            root,
                            base,
                            0,
                            winreg.KEY_READ | view,
                        ) as key:

                            index = 0

                            while True:
                                try:
                                    version = winreg.EnumKey(
                                        key,
                                        index,
                                    )
                                    index += 1

                                except OSError:
                                    break

                                try:
                                    with winreg.OpenKey(
                                        key,
                                        version + r"\InstallPath",
                                        0,
                                        winreg.KEY_READ | view,
                                    ) as install_key:

                                        install, _ = winreg.QueryValueEx(
                                            install_key,
                                            None,
                                        )

                                        add(Path(install) / "python.exe")

                                except OSError:
                                    continue

                    except OSError:
                        continue

        except ImportError:
            pass

    roots = []

    for env_name in (
        "LOCALAPPDATA",
        "ProgramFiles(x86)",
        "ProgramFiles",
    ):
        root = os.environ.get(env_name)

        if root:
            roots.extend(
                [
                    Path(root) / "Programs" / "Python",
                    Path(root) / "Python",
                ]
            )

    roots.extend(
        [
            Path("C:/Python"),
            Path("C:/"),
        ]
    )

    for root in roots:
        if root.is_dir():
            for pattern in (
                "Python*-32/python.exe",
                "Python3*/python.exe",
                "Python*/python.exe",
            ):
                try:
                    for path in root.glob(pattern):
                        add(path)
                except OSError:
                    pass

    verified = []

    for candidate in candidates:
        try:
            is_32, _, _ = python_info(candidate)

            if is_32:
                verified.append(candidate)

        except Exception:
            continue

    return verified


@eel.expose
def find_32bit_python():
    server_log("Searching for installed 32-bit Python interpreters...")

    candidates = python_candidates()
    preferred = []

    for candidate in candidates:
        normalised = candidate.replace("/", "\\").lower()

        if any(
            marker in normalised
            for marker in (
                "\\appdata\\local\\programs\\python\\",
                "\\program files\\",
                "\\program files (x86)\\",
                "\\python314-32\\",
                "\\python313-32\\",
                "\\python312-32\\",
            )
        ):
            preferred.append(candidate)

    ordered = preferred + [p for p in candidates if p not in preferred]

    if not ordered:
        return {
            "success": False,
            "error": (
                "No working 32-bit Python installation was found. "
                "Install 32-bit Python for Windows, then try again."
            ),
        }

    selected = ordered[0]

    config["python_executable"] = selected
    save_config_data()

    server_log(f"Selected preferred Python: {selected}")

    if len(ordered) > 1:
        server_log(
            "Other verified 32-bit interpreters found:\n  " + "\n  ".join(ordered[1:])
        )

    return {
        "success": True,
        "selected": selected,
        "candidates": ordered,
    }


def selected_python():
    executable = config.get(
        "python_executable",
        "",
    ).strip()

    if not executable:
        raise RuntimeError(
            "No Python interpreter selected. "
            "Use Find 32-bit or configure python.exe."
        )

    result = check_python_executable(executable)

    return result["executable"]


# ============================================================
# SERVER PATH AND STATUS
# ============================================================


def server_path():
    path = Path(config.get("server_script", "")).expanduser()

    if not path.is_file():
        raise FileNotFoundError(f"Server script not found: {path}")

    return path


def resolve_data_dir(script):
    configured = str(config.get("data_dir", "")).strip()

    if configured:
        return Path(configured).expanduser()

    return script.parent / "data"


def server_is_running():
    with server_lock:
        return server_process is not None and server_process.poll() is None


@eel.expose
def get_server_status():
    with server_lock:
        running = server_process is not None and server_process.poll() is None

        pid = server_process.pid if running else None

    return {
        "running": running,
        "pid": pid,
    }


# ============================================================
# GUI FEATURE DATA ACCESS
# ============================================================


def get_server_http_base():
    """
    Resolve the YGO3 HTTP address.

    Prefer the address reported by the running server.
    Fall back to explicitly configured host/http_port values.

    No default HTTP port is assumed.
    """
    host = runtime_http_host
    port = runtime_http_port

    if not host or not port:
        configured_host = str(config.get("host", "")).strip()

        configured_port = str(config.get("http_port", "")).strip()

        if not configured_port:
            raise RuntimeError(
                "The YGO3 HTTP address has not been discovered yet. "
                "Start the server and wait for its HTTP startup message, "
                "or configure host and http_port in launcher settings."
            )

        try:
            port = int(configured_port)

        except ValueError as exc:
            raise RuntimeError("http_port must be a valid integer.") from exc

        host = configured_host or "127.0.0.1"

    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise RuntimeError("The discovered HTTP port is invalid.")

    if host in ("0.0.0.0", "::", "*"):
        host = "127.0.0.1"

    if ":" in host and not host.startswith("["):
        host = f"[{host}]"

    return f"http://{host}:{port}"


def _extract_feature_list(payload, feature):
    """
    Normalize a decoded JSON payload into a list of records.
    Returns (True, items) or (False, error_message).
    """
    if isinstance(payload, list):
        return True, payload

    if isinstance(payload, dict):
        if payload.get("success") is False:
            err = (
                payload.get("error")
                or payload.get("message")
                or "The server reported an error."
            )

            return False, str(err)

        candidate_keys = (
            "data",
            "items",
            feature,
            "results",
            "list",
            "records",
        )

        for key in candidate_keys:
            val = payload.get(key)

            if isinstance(val, list):
                return True, val

        nested = payload.get("data")

        if isinstance(nested, dict):
            for key in candidate_keys:
                val = nested.get(key)

                if isinstance(val, list):
                    return True, val

        metadata_keys = {
            "success",
            "feature",
            "count",
            "total",
            "status",
            "message",
        }

        if not payload or set(payload.keys()).issubset(metadata_keys):
            return True, []

        return (
            False,
            "The server returned an invalid data format "
            f"(dict keys: {list(payload.keys())}).",
        )

    return (
        False,
        "The server returned an invalid data format "
        f"(expected list or object, got {type(payload).__name__}).",
    )


@eel.expose
def get_feature_data(feature):
    """
    Retrieve a feature's JSON data from the YGO3 server.

    These endpoints must be implemented by ygo3_server.py.
    """
    normalized_feature = str(feature or "").strip().lower()

    endpoint = FEATURE_ENDPOINTS.get(normalized_feature)

    if endpoint is None:
        return {
            "success": False,
            "feature": normalized_feature,
            "error": f"Unknown feature: {normalized_feature}",
            "items": [],
            "data": [],
        }

    try:
        base_url = get_server_http_base()
        url = base_url + endpoint

        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "YGO3-GUI/1.0",
            },
            method="GET",
        )

        with urllib.request.urlopen(
            request,
            timeout=10,
        ) as response:

            content_type = (response.headers.get("Content-Type") or "").lower()

            raw = (
                response.read()
                .decode(
                    "utf-8",
                    errors="replace",
                )
                .strip()
            )

        if not raw:
            return {
                "success": True,
                "feature": normalized_feature,
                "items": [],
                "data": [],
            }

        if raw.startswith("<") or (
            content_type
            and "json" not in content_type
            and "text/plain" not in content_type
        ):
            return {
                "success": False,
                "feature": normalized_feature,
                "error": (
                    "Server returned non-JSON response "
                    f"({content_type or 'HTML'}) for {endpoint}."
                ),
                "items": [],
                "data": [],
            }

        payload = json.loads(raw)

        # Some feature endpoints return a catalogue/list; others return a
        # structured object (player profile, debug status, or feature status).
        # Preserve the complete object instead of incorrectly rejecting it.
        if isinstance(payload, dict) and payload.get("error"):
            return {
                "success": False,
                "feature": normalized_feature,
                "error": str(payload["error"]),
                "items": [],
                "data": payload,
            }
        ok, items_or_err = _extract_feature_list(payload, normalized_feature)
        if ok:
            items = items_or_err
        elif isinstance(payload, dict):
            items = []
        else:
            return {
                "success": False,
                "feature": normalized_feature,
                "error": items_or_err,
                "items": [],
                "data": [],
            }
        return {
            "success": True,
            "feature": normalized_feature,
            "items": items,
            "data": payload,
            "payload": payload,
        }

    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            message = (
                f"The YGO3 server does not currently provide "
                f"{normalized_feature} data "
                f"({endpoint} returned HTTP 404)."
            )

        else:
            message = f"YGO3 server returned HTTP {exc.code}: " f"{exc.reason}"

        return {
            "success": False,
            "feature": normalized_feature,
            "error": message,
            "items": [],
            "data": [],
        }

    except urllib.error.URLError as exc:
        return {
            "success": False,
            "feature": normalized_feature,
            "error": "Start the server to view",
            "items": [],
            "data": [],
        }

    except json.JSONDecodeError as exc:
        return {
            "success": False,
            "feature": normalized_feature,
            "error": (f"The server returned invalid JSON: {exc}"),
            "items": [],
            "data": [],
        }

    except Exception as exc:
        return {
            "success": False,
            "feature": normalized_feature,
            "error": str(exc),
            "items": [],
            "data": [],
        }


@eel.expose
def get_community_feature(feature):
    return get_feature_data(feature)


@eel.expose
def set_host_default_banlist(regulation_id):
    """Set the host-wide login regulation through the authenticated admin interface."""
    raw = str(regulation_id or "").strip()
    if not raw.isdigit():
        return {"success": False, "error": "Select a valid banlist regulation ID."}
    args = [raw]
    try:
        script = server_path()
        if server_is_running():
            answer = admin_socket_call(script, "banlist", args)
            if answer is None:
                return {
                    "success": False,
                    "error": "The running server's authenticated admin control port did not respond.",
                }
        else:
            result = admin_cli_call(script, "banlist", args)
            answer = {
                "ok": result.returncode == 0,
                "message": result.stdout.strip() or result.stderr.strip(),
            }
        if not answer.get("ok"):
            return {
                "success": False,
                "error": str(
                    answer.get("message", "Could not change the host default banlist.")
                ),
            }
        return {
            "success": True,
            "message": str(answer.get("message", "Host default banlist updated.")),
        }
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@eel.expose
def get_community_replay(replay_id):
    replay_key = str(replay_id or "").strip()
    if not replay_key:
        return {
            "success": False,
            "error": "Missing replay ID.",
        }

    try:
        base_url = get_server_http_base()
        detail_url = (
            f"{base_url}/api/features/replays/" f"{urllib.parse.quote(replay_key)}"
        )

        try:
            req = urllib.request.Request(
                detail_url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "YGO3-GUI/1.0",
                },
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if raw:
                    payload = json.loads(raw)
                    item = (
                        payload.get("item")
                        if isinstance(payload, dict)
                        and isinstance(payload.get("item"), dict)
                        else (
                            payload.get("data")
                            if isinstance(payload, dict)
                            and isinstance(payload.get("data"), dict)
                            else payload if isinstance(payload, dict) else None
                        )
                    )
                    if isinstance(item, dict) and item:
                        return {
                            "success": True,
                            "item": item,
                        }
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise

        list_res = get_feature_data("replays")
        if not list_res.get("success"):
            return {
                "success": False,
                "error": list_res.get("error") or "Could not load recordings.",
            }

        for row in list_res.get("items") or []:
            if isinstance(row, dict) and str(row.get("id", "")) == replay_key:
                return {
                    "success": True,
                    "item": row,
                }

        return {
            "success": False,
            "error": f"Recording '{replay_key}' was not found.",
        }

    except Exception as exc:
        return {
            "success": False,
            "error": str(exc),
        }


@eel.expose
def get_players_leaderboard():
    return get_feature_data("players")


@eel.expose
def get_replay_steps(replay_id):
    """A recording narrated by the server: both players, the life points after every step, the turns."""
    replay_key = str(replay_id or "").strip()

    if not replay_key:
        return {"success": False, "error": "Missing replay ID."}

    try:
        url = (
            f"{get_server_http_base()}/api/features/replays/"
            f"{urllib.parse.quote(replay_key)}/steps"
        )
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "YGO3-GUI/1.0"},
            method="GET",
        )

        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))

        item = payload.get("item") if isinstance(payload, dict) else None

        if not isinstance(item, dict):
            error = payload.get("error") if isinstance(payload, dict) else None
            return {
                "success": False,
                "error": str(error or "No narration for this recording."),
            }

        return {"success": True, "item": item}

    except urllib.error.HTTPError as exc:
        return {
            "success": False,
            "error": (
                "The running server does not narrate recordings; use the updated server script."
                if exc.code == 404
                else f"The server answered {exc.code}."
            ),
        }

    except Exception as exc:
        return {"success": False, "error": str(exc)}


@eel.expose
def get_web_url(path):
    """An address on the running server's web port, for the page to open in a browser."""
    path = "/" + str(path or "").lstrip("/")

    try:
        return {"success": True, "url": get_server_http_base() + path}

    except Exception as exc:
        return {"success": False, "error": str(exc)}


@eel.expose
def get_teams_leaderboard():
    return get_feature_data("teams")


@eel.expose
def get_booster_packs():
    return get_feature_data("packs")


@eel.expose
def get_duel_replays():
    return get_feature_data("replays")


# ============================================================
# SERVER OUTPUT READER
# ============================================================


def read_server_output(proc):
    global runtime_http_host, runtime_http_port

    capturing = False
    response_lines = []

    try:
        if proc.stdout:
            for line in proc.stdout:
                stripped = line.rstrip("\r\n")
                server_log(stripped)

                # Discover the HTTP listener from actual server output.
                http_match = re.search(
                    r"\bHTTP:\s+(\[[^\]]+\]|[^:\s]+):(\d+)",
                    stripped,
                    re.IGNORECASE,
                )

                if http_match:
                    discovered_host = http_match.group(1).strip()

                    discovered_port = int(http_match.group(2))

                    if discovered_host.startswith("[") and discovered_host.endswith(
                        "]"
                    ):
                        discovered_host = discovered_host[1:-1]

                    if 1 <= discovered_port <= 65535:
                        with server_lock:
                            runtime_http_host = discovered_host
                            runtime_http_port = discovered_port

                        server_log(
                            "Discovered YGO3 HTTP address: "
                            f"{runtime_http_host}:{runtime_http_port}"
                        )

                remaining = stripped

                while remaining:
                    if not capturing:
                        begin_pos = remaining.find(LLM_RESPONSE_BEGIN)

                        single_pos = remaining.find(LLM_RESPONSE_SINGLE)

                        if begin_pos == -1 and single_pos == -1:
                            break

                        if single_pos != -1 and (
                            begin_pos == -1 or single_pos < begin_pos
                        ):
                            content = remaining[
                                single_pos + len(LLM_RESPONSE_SINGLE) :
                            ].strip()

                            if content:
                                ai_log(content + "\n\n" + "-" * 60 + "\n\n")

                            break

                        capturing = True
                        response_lines = []

                        remaining = remaining[begin_pos + len(LLM_RESPONSE_BEGIN) :]

                    else:
                        end_pos = remaining.find(LLM_RESPONSE_END)

                        if end_pos == -1:
                            if remaining:
                                response_lines.append(remaining)

                            break

                        content = remaining[:end_pos]

                        if content:
                            response_lines.append(content)

                        response = "\n".join(response_lines).strip()

                        if response:
                            ai_log(response + "\n\n" + "-" * 60 + "\n\n")

                        capturing = False
                        response_lines = []

                        remaining = remaining[end_pos + len(LLM_RESPONSE_END) :]

    except (OSError, ValueError) as exc:
        server_log(f"Output reader error: {exc}")

    finally:
        if capturing and response_lines:
            response = "\n".join(response_lines).strip()

            if response:
                ai_log(response + "\n\n" + "-" * 60 + "\n\n")

        code = proc.wait()

        with server_lock:
            if server_process is proc:
                status_changed(
                    False,
                    f"Server stopped (exit {code}).",
                )

        server_log(f"Server process exited with code {code}.")


# ============================================================
# SERVER START / STOP
# ============================================================


@eel.expose
def start_server():
    global server_process
    global runtime_http_host, runtime_http_port

    with server_lock:
        if server_is_running():
            return {
                "success": False,
                "error": "The server is already running.",
            }

        runtime_http_host = None
        runtime_http_port = None

        try:
            save_config_data()

            script = server_path()
            python_exe = selected_python()

            proc = subprocess.Popen(
                [python_exe, str(script)],
                cwd=str(script.parent),
                env=environment(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=getattr(
                    subprocess,
                    "CREATE_NO_WINDOW",
                    0,
                ),
            )

            server_process = proc

            status_changed(
                True,
                "Server running.",
            )

            server_log(f"Starting {script} with 32-bit Python: {python_exe}")

            threading.Thread(
                target=read_server_output,
                args=(proc,),
                daemon=True,
                name="YGO3ServerOutput",
            ).start()

            return {
                "success": True,
                "pid": proc.pid,
                "message": "Server started.",
            }

        except Exception as exc:
            server_process = None
            runtime_http_host = None
            runtime_http_port = None

            status_changed(
                False,
                "Server failed to start.",
            )

            server_log(f"Could not start server: {exc}")

            return {
                "success": False,
                "error": str(exc),
            }


@eel.expose
def stop_server():
    global server_process

    with server_lock:
        proc = server_process

        if proc is None or proc.poll() is not None:
            server_process = None

            status_changed(
                False,
                "Server is stopped.",
            )

            return {
                "success": False,
                "error": "The server is not running.",
            }

        try:
            proc.terminate()

            server_log("Stop requested...")

            try:
                proc.wait(timeout=15)

            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

            if server_process is proc:
                server_process = None

            status_changed(
                False,
                "Server stopped.",
            )

            return {
                "success": True,
                "message": "Server stopped.",
            }

        except Exception as exc:
            server_log(f"Could not stop server: {exc}")

            return {
                "success": False,
                "error": str(exc),
            }


# ============================================================
# ADMIN TOOLS
# ============================================================


def admin_host():
    host = str(config.get("admin_host", "")).strip()

    if not host:
        raise RuntimeError("Missing admin_host in ygo3_launcher_config.json.")

    return host


ADMIN_PAGE_OPS = {
    "codes",
    "new-code",
    "add-code",
    "remove-code",
    "say",
    "news",
    "news-clear",
    "maintenance",
    "maintenance-off",
    "players",
    "settings",
    "set",
    "reset",
    "titles",
    "grant-title",
    "revoke-title",
    "audit",
    "replays",
    "export-replay",
    "duel-logs",
    "inspect-dlog",
    "records",
    "dlog-folder",
    "install-dlogs",
}

# What the server can do from its saved data while it is stopped (the server's own ADMIN_OFFLINE_OPS).
ADMIN_SAVED_DATA_OPS = {
    "codes",
    "new-code",
    "add-code",
    "remove-code",
    "settings",
    "set",
    "reset",
    "titles",
    "grant-title",
    "revoke-title",
    "audit",
    "replays",
    "export-replay",
    "duel-logs",
    "inspect-dlog",
    "records",
    "dlog-folder",
    "install-dlogs",
}

# Reads the page makes on its own: not worth a line in the server log each time.
ADMIN_QUIET_OPS = {
    "codes",
    "players",
    "settings",
    "titles",
    "audit",
    "replays",
    "duel-logs",
    "inspect-dlog",
    "records",
    "dlog-folder",
}

SETTING_LINE = re.compile(
    r"^(?P<name>\S+) = (?P<value>-?\d+)(?:\s+\(default (?P<default>-?\d+)\))?"
    r"\s+(?P<what>.*?)\s*\[(?P<low>-?\d+)-(?P<high>-?\d+)\]\s*$"
)

_admin_support_cache = {}


def admin_port():
    value = str(config.get("admin_port", "")).strip()

    if not value:
        raise RuntimeError("Missing admin_port in ygo3_launcher_config.json.")

    try:
        port = int(value)

    except ValueError:
        raise RuntimeError("admin_port must be a valid integer.")

    if not 0 <= port <= 65535:
        raise RuntimeError("admin_port must be between 0 and 65535.")

    return port


def server_has_admin(script):
    """Check whether this server script contains the admin tools."""
    try:
        modified = script.stat().st_mtime

    except OSError:
        return False

    cached = _admin_support_cache.get(str(script))

    if cached and cached[0] == modified:
        return cached[1]

    try:
        found = "ADMIN_OPS" in script.read_text(
            encoding="utf-8",
            errors="ignore",
        )

    except OSError:
        found = False

    _admin_support_cache[str(script)] = (
        modified,
        found,
    )

    return found


def admin_socket_call(script, op, args, timeout=8):
    """Call one operation on the running server."""
    data_folder = resolve_data_dir(script)

    token_path = data_folder / "ygo3_admin_token.txt"

    if (
        not token_path.is_file()
        and (script.parent / "data" / "ygo3_admin_token.txt").is_file()
    ):
        token_path = script.parent / "data" / "ygo3_admin_token.txt"

    try:
        token = token_path.read_text(encoding="utf-8").strip()

    except OSError:
        return None

    if not token:
        return None

    try:
        with socket.create_connection(
            (admin_host(), admin_port()),
            timeout=timeout,
        ) as connection:

            connection.sendall(
                json.dumps(
                    {
                        "token": token,
                        "op": op,
                        "args": list(args),
                    }
                ).encode("utf-8")
                + b"\n"
            )

            data = b""

            while not data.endswith(b"\n"):
                chunk = connection.recv(65536)

                if not chunk:
                    break

                data += chunk

        answer = json.loads(data.decode("utf-8"))

        return answer if isinstance(answer, dict) else None

    except (OSError, ValueError):
        return None


def admin_cli_call(script, op, args, timeout=30):
    """Call the same operation through the server script when stopped."""
    result = subprocess.run(
        [
            selected_python(),
            str(script),
            "--admin",
            op,
            *args,
        ],
        cwd=str(script.parent),
        env=environment(),
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(
            subprocess,
            "CREATE_NO_WINDOW",
            0,
        ),
    )

    message = result.stdout.strip()

    if not message and result.returncode != 0:
        lines = result.stderr.strip().splitlines()

        message = lines[-1] if lines else "The operation failed."

    return {
        "ok": result.returncode == 0,
        "message": message,
    }


def parse_admin_rows(op, message):
    """Parse tab-separated list operation output."""
    rows = []

    for line in str(message).splitlines():
        parts = line.split("\t")

        if op == "codes" and len(parts) >= 3:
            rows.append(
                {
                    "code": parts[0],
                    "bp": parts[1],
                    "used": parts[2].removeprefix("used by "),
                }
            )

        elif op == "players" and len(parts) >= 2 and parts[0].strip().isdigit():
            rows.append(
                {"id": parts[0].strip(), "name": parts[1], "muted": len(parts) > 2}
            )

        elif op == "settings":
            found = SETTING_LINE.match(line)

            if found:
                row = found.groupdict()
                row["default"] = (
                    row["default"] if row["default"] is not None else row["value"]
                )
                rows.append(row)

    return rows


@eel.expose
def admin_run(op, args=None):
    op = str(op or "").strip()

    args = [str(arg).strip() for arg in (args or []) if str(arg).strip()]

    if op not in ADMIN_PAGE_OPS:
        return {
            "success": False,
            "error": f"Unknown admin operation: {op}",
        }

    try:
        script = server_path()

        if not server_has_admin(script):
            return {
                "success": False,
                "error": (
                    "This ygo3_server.py has no admin tools. "
                    "Use the updated server script."
                ),
            }

        answer = admin_socket_call(
            script,
            op,
            args,
        )

        live = answer is not None

        if answer is None:
            if server_is_running():
                return {
                    "success": False,
                    "error": (
                        "The server is running but its admin port "
                        f"({admin_host()}:{admin_port()}) did not answer. "
                        "It may still be starting."
                    ),
                }

            if op not in ADMIN_SAVED_DATA_OPS:
                return {
                    "success": False,
                    "error": ("Start the server first: this needs it running."),
                }

            if any(arg.startswith("--") for arg in args):
                return {
                    "success": False,
                    "error": "Values cannot start with '--'.",
                }

            answer = admin_cli_call(
                script,
                op,
                args,
            )

        message = str(answer.get("message", ""))

        if not answer.get("ok"):
            return {
                "success": False,
                "error": message or "The operation failed.",
            }

        if op not in ADMIN_QUIET_OPS:
            server_log(
                f"[Admin] {op} {' '.join(args)}: " f"{message}".replace("\t", " ")
            )

        return {
            "success": True,
            "message": message,
            "rows": parse_admin_rows(op, message),
            "live": live,
        }

    except Exception as exc:
        return {
            "success": False,
            "error": str(exc),
        }


# ============================================================
# BP MANAGEMENT
# ============================================================


@eel.expose
def grant_bp(amount_value, user_id_value):
    if not bp_lock.acquire(blocking=False):
        return {
            "success": False,
            "error": "A BP operation is already in progress.",
        }

    try:
        amount = int(str(amount_value).strip())
        user_id = int(str(user_id_value).strip())

        if amount <= 0:
            raise ValueError("Enter a positive BP amount.")

        if amount > MAX_BP:
            raise ValueError(f"BP amount cannot exceed {MAX_BP:,}.")

        if user_id < 0:
            raise ValueError("User ID must be zero or greater.")

        save_config_data()
        script = server_path()
        selected_python()

        # Never stop a live game server to perform an offline BP edit. The
        # server has an authenticated control socket for this operation. If
        # that socket is unavailable, report the problem and leave the game
        # server untouched instead of terminating/restarting it mid-duel.
        if server_is_running():
            if not server_has_admin(script):
                raise RuntimeError(
                    "The server is running but this server script does not "
                    "provide live admin operations. The server was left running; "
                    "BP was not changed."
                )

            live = admin_socket_call(
                script,
                "give-bp",
                [str(amount), str(user_id)],
            )

            if live is None:
                raise RuntimeError(
                    "Could not reach the running server's admin control socket. "
                    "The server was left running; BP was not changed. Check "
                    "admin_port and data/ygo3_admin_token.txt, then try again."
                )

            if not live.get("ok"):
                raise RuntimeError(
                    live.get("message") or "The server refused the BP grant."
                )

            message = str(live.get("message", "")).strip()
            server_log(
                f"Granted {amount:,} BP to user ID {user_id} "
                f"on the running server: {message}"
            )
            return {
                "success": True,
                "message": (
                    f"Granted {amount:,} BP to user {user_id} " "(live, no restart)."
                ),
                "output": message,
            }

        # With the server stopped, the existing offline command safely edits
        # the saved account data without needing to launch the game server.
        command = [
            selected_python(),
            str(script),
            "--grant-bp",
            str(amount),
            str(user_id),
        ]
        server_log(f"Granting {amount:,} BP to user ID {user_id}...")

        result = subprocess.run(
            command,
            cwd=str(script.parent),
            env=environment(),
            capture_output=True,
            text=True,
            timeout=30,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(
                subprocess,
                "CREATE_NO_WINDOW",
                0,
            ),
        )

        output = (result.stdout + result.stderr).strip()
        if output:
            server_log(output)

        if result.returncode != 0:
            raise RuntimeError(output or "Unknown error occurred during BP grant.")

        server_log(f"Successfully granted {amount:,} BP to user ID {user_id}.")
        return {
            "success": True,
            "message": f"Granted {amount:,} BP to user {user_id}.",
            "output": output,
        }

    except Exception as exc:
        server_log(f"BP grant error: {exc}")
        return {
            "success": False,
            "error": str(exc),
        }

    finally:
        bp_lock.release()


# ============================================================
# YGOPRODECK CARD IDS GENERATOR
# ============================================================


def create_ygopro_session():
    if requests is None:
        raise RuntimeError(
            "The requests library is required. " "Install it with: pip install requests"
        )

    session = requests.Session()

    retry_strategy = Retry(
        total=5,
        connect=4,
        read=4,
        backoff_factor=1.5,
        status_forcelist=[
            429,
            500,
            502,
            503,
            504,
        ],
        allowed_methods=["GET"],
        respect_retry_after_header=True,
    )

    adapter = HTTPAdapter(max_retries=retry_strategy)

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
    )

    return session


def _extract_cards_from_payload(api_data):
    if not isinstance(api_data, dict):
        raise ValueError("Unexpected API response structure.")

    cards = api_data.get("data")

    if not isinstance(cards, list):
        raise ValueError("The API response does not contain a valid card list.")

    return cards


def fetch_all_ygopro_cards(session, log):
    """Fetch the YGOPRODeck database, with a paginated fallback."""

    log("Requesting full card database (misc=yes)...")

    try:
        response = session.get(
            YGOPRO_API_URL,
            params={"misc": "yes"},
            timeout=REQUEST_TIMEOUT,
        )

        response.raise_for_status()

        cards = _extract_cards_from_payload(response.json())

        if cards:
            log(f"Download completed successfully " f"({len(cards):,} raw cards).")
            return cards

        log("Bulk response returned 0 cards; trying pagination...")

    except Exception as exc:
        log(f"Bulk fetch issue ({exc}); " "falling back to paginated download...")

    all_cards = []
    seen_ids = set()
    offset = 0

    while True:
        response = session.get(
            YGOPRO_API_URL,
            params={
                "misc": "yes",
                "num": PAGE_SIZE,
                "offset": offset,
            },
            timeout=REQUEST_TIMEOUT,
        )

        if response.status_code == 400:
            break

        response.raise_for_status()

        batch = _extract_cards_from_payload(response.json())

        if not batch:
            break

        added_in_batch = 0

        for card in batch:
            card_id = card.get("id") if isinstance(card, dict) else None

            if isinstance(card_id, int) and not isinstance(card_id, bool):
                if card_id in seen_ids:
                    continue

                seen_ids.add(card_id)

            all_cards.append(card)
            added_in_batch += 1

        log(
            f"Fetched offset {offset:,}: "
            f"{len(batch):,} cards "
            f"(total collected: {len(all_cards):,})"
        )

        if len(batch) < PAGE_SIZE or added_in_batch == 0:
            break

        offset += len(batch)

    if not all_cards:
        raise ValueError("No cards could be retrieved from the YGOPRODeck API.")

    return all_cards


def process_cards(cards, log=None):
    """
    Keep only cards with at least one truthy Konami ID.

    Output structure:
        {
            "id": card passcode,
            "card_images": [{"id": artwork passcode}],
            "misc_info": [{"konami_id": Konami ID}]
        }
    """

    processed_cards = []
    seen_card_ids = set()

    skipped_count = 0
    total_image_ids = 0
    total_konami_ids = 0

    for card in cards:

        if not isinstance(card, dict):
            skipped_count += 1
            continue

        card_id = card.get("id")

        if not isinstance(card_id, int) or isinstance(card_id, bool) or card_id <= 0:
            skipped_count += 1
            continue

        if card_id in seen_card_ids:
            skipped_count += 1
            continue

        # Extract all artwork IDs.
        image_ids = []

        for image in card.get("card_images") or []:
            if not isinstance(image, dict):
                continue

            image_id = image.get("id")

            if image_id:
                image_ids.append(
                    {
                        "id": image_id,
                    }
                )

        # Extract all truthy Konami IDs.
        konami_ids = []

        for info in card.get("misc_info") or []:
            if not isinstance(info, dict):
                continue

            konami_id = info.get("konami_id")

            if konami_id:
                konami_ids.append(
                    {
                        "konami_id": konami_id,
                    }
                )

        # Only include cards with Konami IDs.
        if not konami_ids:
            skipped_count += 1
            continue

        seen_card_ids.add(card_id)

        processed_cards.append(
            {
                "id": card_id,
                "card_images": image_ids,
                "misc_info": konami_ids,
            }
        )

        total_image_ids += len(image_ids)
        total_konami_ids += len(konami_ids)

    if log:
        log(
            f"Processed {len(processed_cards):,} unique cards "
            f"({total_image_ids:,} artwork IDs, "
            f"{total_konami_ids:,} Konami IDs; "
            f"{skipped_count:,} skipped)."
        )

    return processed_cards


def generate_card_ids_json(output_file, log):
    """
    Generate card-ids.json beside this Python script.

    The output_file argument is retained for compatibility
    with existing callers, but the output location is fixed.
    """

    output_file = Path(__file__).resolve().parent / "card-ids.json"

    temp_file = output_file.with_suffix(output_file.suffix + ".tmp")

    error_message = "Unknown error."

    try:
        log(f"Output location: {output_file.parent}")
        log("Output filename: card-ids.json")
        log("")
        log("Connecting to YGOPRODeck API...")
        log(f"API URL: {YGOPRO_API_URL}?misc=yes")

        with create_ygopro_session() as session:
            cards = fetch_all_ygopro_cards(
                session,
                log,
            )

        log("")
        log("Processing card information...")

        processed_cards = process_cards(
            cards,
            log=log,
        )

        if not processed_cards:
            raise ValueError("No cards with Konami IDs were found.")

        formatted_data = {
            "data": processed_cards,
        }

        log("")
        log("Writing temporary JSON file...")

        # Compact JSON with one card per line.
        content = json.dumps(
            formatted_data,
            separators=(",", ":"),
            ensure_ascii=False,
        ).replace('},{"id"', '},\n{"id"')

        with open(
            temp_file,
            "w",
            encoding="utf-8",
            newline="\n",
        ) as file:

            file.write(content + "\n")
            file.flush()
            os.fsync(file.fileno())

        log("Verifying generated JSON...")

        with open(
            temp_file,
            "r",
            encoding="utf-8",
        ) as file:
            verification = json.load(file)

        verified_cards = (
            verification.get("data") if isinstance(verification, dict) else None
        )

        if not isinstance(verified_cards, list) or len(verified_cards) != len(
            processed_cards
        ):
            raise ValueError("Generated JSON verification failed.")

        log("Saving final JSON file...")

        try:
            os.replace(
                temp_file,
                output_file,
            )

        except PermissionError as exc:
            raise PermissionError(
                f"Cannot replace the existing JSON file:\n"
                f"{output_file}\n\n"
                "Check whether the file is open in another "
                "program or is read-only."
            ) from exc

        log("")
        log("=" * 55)
        log("GENERATION COMPLETED SUCCESSFULLY!")
        log("=" * 55)
        log(f"Total API cards: {len(cards):,}")
        log(f"Cards with Konami IDs: {len(processed_cards):,}")
        log(f"Output file: {output_file}")
        log(f"File size: {output_file.stat().st_size:,} bytes")
        log("=" * 55)

        return True, None

    except Exception as exc:

        if requests is not None and isinstance(
            exc,
            requests.exceptions.Timeout,
        ):
            error_message = "The API request timed out."

        elif requests is not None and isinstance(
            exc,
            requests.exceptions.HTTPError,
        ):
            error_message = f"HTTP error:\n{exc}"

        elif requests is not None and isinstance(
            exc,
            requests.exceptions.RequestException,
        ):
            error_message = f"API connection failed:\n{exc}"

        elif isinstance(
            exc,
            (PermissionError, ValueError, TypeError),
        ):
            error_message = str(exc)

        elif isinstance(exc, OSError):
            error_message = f"File system error:\n{exc}"

        else:
            error_message = f"Unexpected error:\n" f"{type(exc).__name__}: {exc}"

    finally:
        try:
            if temp_file.exists():
                temp_file.unlink()
        except OSError:
            pass

    log("")
    log("=" * 55)
    log("GENERATION FAILED")
    log("=" * 55)
    log(error_message)
    log("=" * 55)

    return False, error_message


@eel.expose
def generate_card_ids(output_path=None):

    if not card_generator_lock.acquire(blocking=False):
        return {
            "success": False,
            "error": "Card ID generation is already running.",
        }

    if requests is None:
        card_generator_lock.release()

        return {
            "success": False,
            "error": "Install requests first: pip install requests",
        }

    # Always save beside this Python script.
    output_file = Path(__file__).resolve().parent / "card-ids.json"

    def worker():
        try:
            card_log("=" * 55)
            card_log("Starting card ID generation...")
            card_log("=" * 55)

            success, error = generate_card_ids_json(
                output_file,
                card_log,
            )

            emit(
                "on_card_generation_finished",
                bool(success),
                error or "",
                str(output_file),
            )

        finally:
            card_generator_lock.release()

    threading.Thread(
        target=worker,
        daemon=True,
        name="CardIDGenerator",
    ).start()

    return {
        "success": True,
        "message": "Card ID generation started.",
        "output": str(output_file),
    }


# ============================================================
# LM STUDIO API
# ============================================================


def lm_studio_api_root():
    base_url = (
        config.get(
            "lm_studio_url",
            "http://localhost:1234/v1",
        )
        .strip()
        .rstrip("/")
    )

    if not base_url:
        raise ValueError("Enter the LM Studio API URL first.")

    if not base_url.startswith(
        (
            "http://",
            "https://",
        )
    ):
        raise ValueError(
            "The LM Studio API URL must start with " "http:// or https://."
        )

    if base_url.endswith("/v1"):
        base_url = base_url[:-3]

    return base_url.rstrip("/")


def lm_studio_request(
    url,
    method="GET",
    data=None,
    timeout=60,
):
    body = None
    headers = {
        "Accept": "application/json",
    }

    if data is not None:
        body = json.dumps(data).encode("utf-8")

        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method=method,
    )

    with urllib.request.urlopen(
        request,
        timeout=timeout,
    ) as response:

        raw = response.read().decode("utf-8")

    if not raw.strip():
        return {}

    return json.loads(raw)


def get_loaded_instances(models):
    loaded = {}

    for model in models:
        if not isinstance(model, dict):
            continue

        if model.get("type") != "llm":
            continue

        model_id = str(model.get("key", "")).strip()

        if not model_id:
            continue

        instances = []

        for instance in model.get(
            "loaded_instances",
            [],
        ):
            if isinstance(instance, dict) and instance.get("id"):
                instances.append(str(instance["id"]))

        if instances:
            loaded[model_id] = instances

    return loaded


@eel.expose
def test_lm_studio():
    global available_models
    global loaded_model_instances

    try:
        api_root = lm_studio_api_root()

        payload = lm_studio_request(
            api_root + "/api/v1/models",
            timeout=30,
        )

        models = payload.get("models", [])

        model_ids = [
            str(model.get("key", "")).strip()
            for model in models
            if (
                isinstance(model, dict)
                and model.get("type") == "llm"
                and model.get("key")
            )
        ]

        if not model_ids:
            raise RuntimeError(
                "No downloaded language models were found. "
                "Download an LLM in LM Studio first."
            )

        refreshed_loaded = get_loaded_instances(models)

        with ai_models_lock:
            available_models = model_ids
            loaded_model_instances = refreshed_loaded

        selected = config.get(
            "lm_studio_model",
            "",
        ).strip()

        if selected not in model_ids:
            selected = model_ids[0]

        config["lm_studio_model"] = selected
        save_config_data()

        server_log("LM Studio connection successful.")

        server_log("Available models: " + ", ".join(model_ids))

        if refreshed_loaded:
            server_log("Currently loaded models: " + ", ".join(refreshed_loaded.keys()))

        else:
            server_log("No language models are currently loaded.")

        return {
            "success": True,
            "models": model_ids,
            "selected": selected,
            "loaded": refreshed_loaded,
        }

    except Exception as exc:
        server_log(f"LM Studio connection failed: {exc}")

        return {
            "success": False,
            "error": str(exc),
        }


@eel.expose
def save_ai_settings(
    enabled,
    url,
    model,
    timeout,
):
    try:
        timeout_value = int(timeout)

        if timeout_value <= 0:
            raise ValueError("Request timeout must be greater than zero.")

        if url and not str(url).startswith(
            (
                "http://",
                "https://",
            )
        ):
            raise ValueError("LM Studio URL must start with " "http:// or https://.")

        config["npc_ai_enabled"] = (
            "true" if str(enabled).lower() in ("true", "1", "yes", "on") else "false"
        )

        config["lm_studio_url"] = str(url).strip()

        config["lm_studio_model"] = str(model).strip()

        config["npc_ai_timeout"] = str(timeout_value)

        save_config_data()

        return {
            "success": True,
            "config": dict(config),
        }

    except Exception as exc:
        return {
            "success": False,
            "error": str(exc),
        }


@eel.expose
def toggle_model(model_id):
    global loaded_model_instances

    model_id = str(model_id).strip()

    with ai_models_lock:
        known_models = list(available_models)

    if not model_id or model_id not in known_models:
        return {
            "success": False,
            "error": ("Refresh Models and select a valid " "downloaded model first."),
        }

    try:
        api_root = lm_studio_api_root()

        payload = lm_studio_request(
            api_root + "/api/v1/models",
            timeout=30,
        )

        models = payload.get("models", [])

        current_loaded = get_loaded_instances(models)

        with ai_models_lock:
            loaded_model_instances = current_loaded

        selected_instances = current_loaded.get(
            model_id,
            [],
        )

        if selected_instances:
            for instance_id in selected_instances:
                server_log(f"Unloading {model_id}, " f"instance {instance_id}")

                lm_studio_request(
                    api_root + "/api/v1/models/unload",
                    method="POST",
                    data={
                        "instance_id": instance_id,
                    },
                    timeout=120,
                )

            server_log(f"Unloaded model: {model_id}")

            action = "unloaded"

        else:
            for other_model, instance_ids in current_loaded.items():
                if other_model == model_id:
                    continue

                for instance_id in instance_ids:
                    server_log(
                        f"Unloading previous model {other_model}, "
                        f"instance {instance_id}"
                    )

                    lm_studio_request(
                        api_root + "/api/v1/models/unload",
                        method="POST",
                        data={
                            "instance_id": instance_id,
                        },
                        timeout=120,
                    )

            server_log(f"Loading {model_id} into memory...")

            load_result = lm_studio_request(
                api_root + "/api/v1/models/load",
                method="POST",
                data={
                    "model": model_id,
                },
                timeout=600,
            )

            if load_result.get("status") != "loaded":
                raise RuntimeError(
                    "LM Studio did not confirm that the model loaded. "
                    f"Response: {load_result}"
                )

            server_log(f"Successfully loaded model: {model_id}")

            load_time = load_result.get("load_time_seconds")

            if isinstance(load_time, (int, float)):
                server_log(f"Model loading time: {load_time:.1f} seconds")

            if load_result.get("instance_id"):
                server_log("LM Studio instance ID: " f"{load_result['instance_id']}")

            action = "loaded"

        refreshed = lm_studio_request(
            api_root + "/api/v1/models",
            timeout=30,
        )

        final_loaded = get_loaded_instances(refreshed.get("models", []))

        with ai_models_lock:
            loaded_model_instances = final_loaded

        if action == "loaded":
            config["lm_studio_model"] = model_id
            save_config_data()

        return {
            "success": True,
            "action": action,
            "model": model_id,
            "loaded": final_loaded,
        }

    except Exception as exc:
        server_log(f"LM Studio model operation failed: {exc}")

        return {
            "success": False,
            "error": str(exc),
        }


# ============================================================
# CARD NAME LOOKUP AND AI LOG ANNOTATION
# ============================================================


def card_name(code):
    global card_db
    global card_db_path

    with card_db_lock:
        if code in card_name_cache:
            return card_name_cache[code]

        name = None

        try:
            path = config.get(
                "card_database",
                "",
            ).strip()

            if path and Path(path).is_file():
                if card_db_path != path:
                    if card_db is not None:
                        card_db.close()

                    card_db = sqlite3.connect(
                        f"file:{Path(path).as_posix()}?mode=ro",
                        uri=True,
                        check_same_thread=False,
                    )

                    card_db_path = path

                row = card_db.execute(
                    "SELECT name FROM texts WHERE id = ?",
                    (int(code),),
                ).fetchone()

                name = row[0] if row else None

        except (
            sqlite3.Error,
            OSError,
            ValueError,
            TypeError,
        ):
            name = None

        if name:
            card_name_cache[code] = name

        return name


def annotate_cards(text):
    def name_it(match):
        number = match.group(1)
        name = card_name(int(number))

        return f"{name} ({number})" if name else number

    lines = []

    for line in str(text).split("\n"):
        head = line.split(":", 1)[0]

        if head in (
            "CARD",
            "REASON",
            "THINKING",
        ):
            code = re.search(
                r"'code': (\d+)",
                line,
            )

            if head == "CARD" and code:
                match = re.match(
                    r"(\d+)",
                    code.group(1),
                )

                label = name_it(match) if match else code.group(1)

                if "'can_direct': True" in line:
                    label += ", direct attack"

                line = "CARD: " + label

            else:
                line = re.sub(
                    r"(?<![\w(])(\d{6,9})(?![\w)])",
                    lambda match: name_it(match),
                    line,
                )

        lines.append(line)

    return "\n".join(lines)


@eel.expose
def annotate_ai_text(text):
    try:
        return annotate_cards(str(text))

    except Exception:
        return str(text)


# ============================================================
# CLEAR LOGS / SHUTDOWN
# ============================================================


@eel.expose
def clear_server_logs():
    emit("on_clear_server_logs")

    return {
        "success": True,
    }


@eel.expose
def clear_ai_logs():
    emit("on_clear_ai_logs")

    return {
        "success": True,
    }


def shutdown():
    global server_process
    try:
        close_game = str(
            config.get("magpie_close_game_on_gui_exit", "false")
        ).lower() in ("true", "1", "yes", "on")
        close_magpie = str(config.get("magpie_close_app_on_exit", "false")).lower() in (
            "true",
            "1",
            "yes",
            "on",
        )
        _magpie_stop_all(close_game=close_game, close_magpie=close_magpie)
    except Exception:
        pass
    global card_db
    global card_db_path
    global runtime_http_host
    global runtime_http_port

    with server_lock:
        proc = server_process

        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)

            except Exception:
                try:
                    proc.kill()

                except Exception:
                    pass

        server_process = None
        runtime_http_host = None
        runtime_http_port = None

    with card_db_lock:
        try:
            if card_db is not None:
                card_db.close()

                card_db = None
                card_db_path = None

        except sqlite3.Error:
            pass


# ============================================================
# ADMINISTRATOR ELEVATION
# ============================================================


def ensure_elevated_for_magpie():
    """Restart the GUI elevated so both the game and Magpie share integrity."""
    if os.name != "nt" or "--elevated-relaunch" in sys.argv:
        return

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.IsUserAnAdmin.argtypes = []
    shell32.IsUserAnAdmin.restype = ctypes.c_int
    if shell32.IsUserAnAdmin():
        return

    if getattr(sys, "frozen", False):
        # A packaged GUI should already be built without a console window.
        executable = sys.executable
        arguments = [arg for arg in sys.argv[1:] if arg != "--elevated-relaunch"]
        show_window = 1
    else:
        # Relaunch source builds with pythonw.exe so the elevated helper does
        # not create a second console window that looks like part of the GUI.
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        executable = str(pythonw if pythonw.is_file() else Path(sys.executable))
        arguments = [
            str(Path(__file__).resolve()),
            *[arg for arg in sys.argv[1:] if arg != "--elevated-relaunch"],
        ]
        show_window = 0
    arguments.append("--elevated-relaunch")
    params = subprocess.list2cmdline(arguments)

    shell32.ShellExecuteW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_void_p
    result = shell32.ShellExecuteW(
        None, "runas", executable, params, str(APP_DIR), show_window
    )
    code = int(result or 0)
    if code > 32:
        raise SystemExit(0)
    if code == 5:
        raise RuntimeError(
            "Administrator permission was declined. Magpie needs the GUI, game and Magpie to run at the same elevation level."
        )
    raise RuntimeError(
        f"Could not restart the GUI as administrator (ShellExecuteW: {code})."
    )


# ============================================================
# START EEL
# ============================================================


def on_close(page, sockets):
    shutdown()
    sys.exit(0)


if __name__ == "__main__":
    ensure_elevated_for_magpie()
    load_config()

    if not WEB_DIR.is_dir():
        raise FileNotFoundError(
            f"Web folder not found: {WEB_DIR}\n"
            "Make sure the web folder is beside ygo3_gui.py "
            "or included in the PyInstaller build."
        )

    eel.init(str(WEB_DIR))

    try:
        eel.start(
            "index.html",
            size=(1220, 860),
            port=0,
            close_callback=on_close,
        )

    finally:
        shutdown()
