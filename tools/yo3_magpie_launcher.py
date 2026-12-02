# ============================================================
# YO3 + MAGPIE LAUNCHER
# Windows 10/11 | CustomTkinter GUI
# Automatically launches YO3, configures Magpie upscaling,
# manages scaling profiles, and supports F11 scaling toggles.
#
# PURPOSE:
# This program automates the launching and configuration of YO3
# alongside Magpie upscaling on Windows 10/11.
#
# FEATURES:
# - Launches and manages YO3.
# - Automatically configures Magpie upscaling.
# - Creates and manages Magpie scaling profiles.
# - Detects whether required processes are already running.
# - Toggles scaling on and off using F11.
# - Handles administrator permissions when required.
# - Optionally closes Magpie using taskkill when the launcher
#   exits.
# - Optionally closes YO3 when the launcher exits.
#
# GOAL:
# Simplify the YO3 + Magpie setup into one convenient launcher,
# reducing manual configuration and making upscaling easier
# to manage and control.
# ============================================================

from __future__ import annotations

import ctypes
import csv
import json
import os
import subprocess
import sys
import time
import traceback
import webbrowser
from pathlib import Path
from ctypes import wintypes
from tkinter import filedialog, messagebox

import customtkinter as ctk

# ============================================================
# CONSTANTS
# ============================================================

if os.name != "nt":
    raise SystemExit("YO3 Magpie Launcher requires Windows 10/11.")

APP_NAME = "YO3 + Magpie"
MAGPIE_HOTKEY = "Alt+Shift+A"
MAGPIE_CLASS = "Window_Magpie_967EB565-6F73-4E94-AE53-00CC42592A22"

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"

DEFAULTS = {
    "game_exe": "",
    "magpie_exe": "",
    "close_game_on_exit": False,
    "close_magpie_on_exit": False,
    "scaling_model": "Anime4K",
    "appearance_mode": "Light",
}

GW_OWNER = 4
SW_RESTORE = 9
VK_F11 = 0x7A
KEYUP = 0x0002
PROCESS_QUERY = 0x1000
HWND_BROADCAST = 0xFFFF

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ============================================================
# WINDOWS API
# ============================================================

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


EnumWindowsProc = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HWND,
    wintypes.LPARAM,
)


def setup_api():
    signatures = {
        user32: {
            "EnumWindows": (
                [EnumWindowsProc, wintypes.LPARAM],
                wintypes.BOOL,
            ),
            "GetWindowThreadProcessId": (
                [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)],
                wintypes.DWORD,
            ),
            "IsWindowVisible": (
                [wintypes.HWND],
                wintypes.BOOL,
            ),
            "IsWindow": (
                [wintypes.HWND],
                wintypes.BOOL,
            ),
            "GetWindow": (
                [wintypes.HWND, wintypes.UINT],
                wintypes.HWND,
            ),
            "GetForegroundWindow": (
                [],
                wintypes.HWND,
            ),
            "GetAsyncKeyState": (
                [ctypes.c_int],
                ctypes.c_short,
            ),
            "ShowWindow": (
                [wintypes.HWND, ctypes.c_int],
                wintypes.BOOL,
            ),
            "SetForegroundWindow": (
                [wintypes.HWND],
                wintypes.BOOL,
            ),
            "GetWindowRect": (
                [wintypes.HWND, ctypes.POINTER(RECT)],
                wintypes.BOOL,
            ),
            "GetWindowTextLengthW": (
                [wintypes.HWND],
                ctypes.c_int,
            ),
            "GetWindowTextW": (
                [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int],
                ctypes.c_int,
            ),
            "GetClassNameW": (
                [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int],
                ctypes.c_int,
            ),
            "keybd_event": (
                [
                    ctypes.c_byte,
                    ctypes.c_byte,
                    wintypes.DWORD,
                    ctypes.c_size_t,
                ],
                None,
            ),
            "RegisterWindowMessageW": (
                [wintypes.LPCWSTR],
                wintypes.UINT,
            ),
            "PostMessageW": (
                [
                    wintypes.HWND,
                    wintypes.UINT,
                    wintypes.WPARAM,
                    wintypes.LPARAM,
                ],
                wintypes.BOOL,
            ),
        },
        kernel32: {
            "OpenProcess": (
                [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD],
                wintypes.HANDLE,
            ),
            "QueryFullProcessImageNameW": (
                [
                    wintypes.HANDLE,
                    wintypes.DWORD,
                    wintypes.LPWSTR,
                    ctypes.POINTER(wintypes.DWORD),
                ],
                wintypes.BOOL,
            ),
            "CloseHandle": (
                [wintypes.HANDLE],
                wintypes.BOOL,
            ),
        },
        shell32: {
            "ShellExecuteW": (
                [
                    wintypes.HWND,
                    wintypes.LPCWSTR,
                    wintypes.LPCWSTR,
                    wintypes.LPCWSTR,
                    wintypes.LPCWSTR,
                    ctypes.c_int,
                ],
                ctypes.c_void_p,
            ),
            "IsUserAnAdmin": (
                [],
                wintypes.BOOL,
            ),
        },
    }

    for dll, functions in signatures.items():
        for name, (args, result) in functions.items():
            function = getattr(dll, name)
            function.argtypes = args
            function.restype = result


setup_api()


# ============================================================
# ADMINISTRATOR
# ============================================================


def ensure_elevated():
    if (
        "--no-elevate" in sys.argv
        or os.environ.get("YO3_NO_ELEVATE") == "1"
        or shell32.IsUserAnAdmin()
    ):
        return

    script = str(Path(__file__).resolve())
    params = subprocess.list2cmdline([script, "--no-elevate"])

    result = shell32.ShellExecuteW(
        None,
        "runas",
        sys.executable,
        params,
        str(Path(script).parent),
        1,
    )

    code = int(result or 0)

    if code > 32:
        raise SystemExit(0)

    raise RuntimeError(
        f"Could not elevate launcher (ShellExecuteW: {code}).\n"
        "Try running: python yo3_launcher.py --no-elevate"
    )


# ============================================================
# CONFIGURATION
# ============================================================


def read_json(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig"))

    if not isinstance(data, dict):
        raise ValueError("JSON root must be an object.")

    return data


def write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)

    temp = path.with_name(path.name + ".tmp")

    temp.write_text(
        json.dumps(data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    os.replace(temp, path)


def load_config():
    data = DEFAULTS.copy()

    if not CONFIG_PATH.is_file():
        return data, None

    try:
        data.update({k: v for k, v in read_json(CONFIG_PATH).items() if k in DEFAULTS})

        return data, None

    except Exception as exc:
        return data, f"Settings could not be read: {exc}"


# ============================================================
# WINDOWS / PROCESS HELPERS
# ============================================================


def window_title(hwnd):
    length = user32.GetWindowTextLengthW(hwnd)

    buffer = ctypes.create_unicode_buffer(max(2, length + 1))

    user32.GetWindowTextW(hwnd, buffer, len(buffer))

    return buffer.value


def window_class(hwnd):
    buffer = ctypes.create_unicode_buffer(512)

    user32.GetClassNameW(hwnd, buffer, len(buffer))

    return buffer.value


def window_pid(hwnd):
    pid = wintypes.DWORD()

    user32.GetWindowThreadProcessId(
        hwnd,
        ctypes.byref(pid),
    )

    return pid.value


def process_path(pid):
    handle = kernel32.OpenProcess(
        PROCESS_QUERY,
        False,
        pid,
    )

    if not handle:
        return None

    try:
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))

        if kernel32.QueryFullProcessImageNameW(
            handle,
            0,
            buffer,
            ctypes.byref(size),
        ):
            return buffer.value

    finally:
        kernel32.CloseHandle(handle)

    return None


def enumerate_windows(callback):
    proc = EnumWindowsProc(callback)

    user32.EnumWindows(proc, 0)


def find_magpie_window(pid=None):
    matches = []

    def callback(hwnd, _):
        if window_class(hwnd) == MAGPIE_CLASS:
            if pid is None or window_pid(hwnd) == pid:
                matches.append(hwnd)

        return True

    enumerate_windows(callback)

    return matches[0] if matches else None


def find_game_window(pid):
    matches = []

    def callback(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True

        if user32.GetWindow(hwnd, GW_OWNER):
            return True

        if window_pid(hwnd) != pid:
            return True

        rect = RECT()

        if not user32.GetWindowRect(
            hwnd,
            ctypes.byref(rect),
        ):
            return True

        area = max(0, rect.right - rect.left) * max(
            0,
            rect.bottom - rect.top,
        )

        if area:
            matches.append(
                (
                    area,
                    bool(window_title(hwnd).strip()),
                    hwnd,
                )
            )

        return True

    enumerate_windows(callback)

    matches.sort(reverse=True)

    return matches[0][2] if matches else None


def tasklist_pids(image_name):
    try:
        result = subprocess.run(
            [
                "tasklist",
                "/FI",
                f"IMAGENAME eq {image_name}",
                "/FO",
                "CSV",
                "/NH",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=NO_WINDOW,
        )

        return [
            int(row[1].strip())
            for row in csv.reader(result.stdout.splitlines())
            if len(row) >= 2 and row[1].strip().isdigit()
        ]

    except Exception:
        return []


def find_running_magpie(executable):
    expected = os.path.normcase(os.path.abspath(str(executable)))

    inaccessible = []

    for pid in tasklist_pids("Magpie.exe"):
        actual = process_path(pid)

        if actual is None:
            inaccessible.append(pid)

        elif os.path.normcase(os.path.abspath(actual)) == expected:
            return pid

    if inaccessible:
        raise RuntimeError(
            "Magpie is running but its executable path cannot be inspected.\n"
            "Close Magpie manually and try again."
        )

    return None


def broadcast_magpie_quit():
    msg = user32.RegisterWindowMessageW("WM_MAGPIE_QUIT")

    if not msg:
        raise ctypes.WinError(ctypes.get_last_error())

    if not user32.PostMessageW(
        HWND_BROADCAST,
        msg,
        0,
        0,
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def stop_magpie(pid, timeout=12):
    broadcast_magpie_quit()

    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        if pid not in tasklist_pids("Magpie.exe"):
            return

        time.sleep(0.15)

    raise RuntimeError("Magpie did not exit after the shutdown message.")


# ============================================================
# MAGPIE CONFIGURATION
# ============================================================


def locate_magpie_config(executable):
    portable = executable.parent / "config" / "config.json"

    if portable.is_file():
        return portable

    base = (
        Path(
            os.environ.get(
                "LOCALAPPDATA",
                Path.home() / "AppData/Local",
            )
        )
        / "Magpie"
        / "config"
    )

    if not base.is_dir():
        return None

    candidates = []

    try:
        for child in base.iterdir():
            config = child / "config.json"

            if child.is_dir() and config.is_file():
                version = (
                    int(child.name[1:])
                    if child.name.startswith("v") and child.name[1:].isdigit()
                    else 0
                )

                candidates.append((version, config))

    except OSError:
        return None

    candidates.sort(
        reverse=True,
        key=lambda item: item[0],
    )

    return candidates[0][1] if candidates else None


def initialize_magpie_config(executable):
    try:
        proc = subprocess.Popen(
            [str(executable), "-t"],
            cwd=str(executable.parent),
        )

    except OSError:
        return None

    deadline = time.monotonic() + 10
    config = None

    while time.monotonic() < deadline:
        config = locate_magpie_config(executable)

        if config or proc.poll() is not None:
            break

        time.sleep(0.2)

    try:
        broadcast_magpie_quit()
        proc.wait(timeout=4)

    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=2)

        except Exception:
            pass

    return config or locate_magpie_config(executable)


def mode_index(modes, name):
    for index, mode in enumerate(modes):
        if (
            isinstance(mode, dict)
            and str(mode.get("name", "")).strip().casefold() == name.casefold()
        ):
            return index

    return None


def get_mode_names(config):
    try:
        modes = read_json(config).get("scalingModes", [])

        return [
            str(item.get("name", "")).strip()
            for item in modes
            if isinstance(item, dict) and str(item.get("name", "")).strip()
        ]

    except Exception:
        return []


def get_ready_mode(config, game, class_name, model):
    try:
        data = read_json(config)

        index = mode_index(
            data.get("scalingModes", []),
            model,
        )

        if index is None:
            return None

        expected = os.path.normcase(os.path.abspath(str(game)))

        for profile in data.get("profiles", []):
            if not isinstance(profile, dict):
                continue

            path = os.path.normcase(os.path.abspath(str(profile.get("pathRule", ""))))

            if (
                path == expected
                and profile.get("classNameRule") == class_name
                and profile.get("scalingMode") == index
                and profile.get("autoScale", 0) == 0
            ):
                return index

    except Exception:
        pass

    return None


def add_scaling_profile(config, game, class_name, model):
    data = read_json(config)

    modes = data.get("scalingModes")
    profiles = data.get("profiles")

    if not isinstance(modes, list) or not isinstance(profiles, list) or not profiles:
        raise RuntimeError("Magpie config is missing scalingModes/profiles.")

    index = mode_index(modes, model)

    if index is None:
        raise RuntimeError(f"Magpie model '{model}' was not found.")

    game_path = os.path.abspath(str(game))
    normalized = os.path.normcase(game_path)

    profile = next(
        (
            p
            for p in profiles
            if isinstance(p, dict)
            and os.path.normcase(os.path.abspath(str(p.get("pathRule", ""))))
            == normalized
            and p.get("classNameRule") == class_name
        ),
        None,
    )

    if profile is None:
        profile = dict(profiles[0]) if isinstance(profiles[0], dict) else {}

        profiles.append(profile)

    profile.update(
        {
            "name": "YO3",
            "packaged": False,
            "pathRule": game_path,
            "classNameRule": class_name,
            "autoScale": 0,
            "scalingMode": index,
            "3DGameMode": False,
        }
    )

    write_json(config, data)

    return index


# ============================================================
# HOTKEY
# ============================================================


def send_hotkey(value=MAGPIE_HOTKEY):
    modifiers = {
        "ALT": 0x12,
        "CTRL": 0x11,
        "CONTROL": 0x11,
        "SHIFT": 0x10,
    }

    parts = [p.strip().upper() for p in value.split("+") if p.strip()]

    if len(parts) < 2:
        raise ValueError("Invalid Magpie shortcut.")

    keys = []

    for part in parts[:-1]:
        if part not in modifiers:
            raise ValueError(f"Unsupported modifier: {part}")

        keys.append(modifiers[part])

    key = parts[-1]

    if len(key) != 1 or not key.isalnum():
        raise ValueError(f"Unsupported shortcut key: {key}")

    pressed = []

    try:
        for vk in keys:
            user32.keybd_event(vk, 0, 0, 0)
            pressed.append(vk)

        time.sleep(0.05)

        vk = ord(key)

        user32.keybd_event(vk, 0, 0, 0)

        time.sleep(0.05)

        user32.keybd_event(vk, 0, KEYUP, 0)

    finally:
        for vk in reversed(pressed):
            user32.keybd_event(vk, 0, KEYUP, 0)


# ============================================================
# MAIN APPLICATION
# ============================================================


class YO3MagpieLauncher:

    def __init__(self, root):
        self.root = root

        root.title(APP_NAME)
        root.geometry("920x520")
        root.minsize(780, 440)
        root.protocol("WM_DELETE_WINDOW", self.close)

        self.game_proc = None
        self.game_exe = None
        self.magpie_exe = None
        self.game_hwnd = None
        self.game_pid = None
        self.magpie_pid = None

        self.model_name = ""
        self.running = False
        self.scaled = False
        self.closing = False
        self.f11_down = False
        self.launch_in_progress = False
        self.launch_generation = 0
        self.loading_config = False
        self.config_dirty = False

        saved, warning = load_config()

        default_game = SCRIPT_DIR / "yo3.exe"

        self.game_var = ctk.StringVar(value=saved.get("game_exe") or str(default_game))

        self.magpie_var = ctk.StringVar(
            value=saved.get("magpie_exe") or self.find_magpie_default() or ""
        )

        self.kill_game_var = ctk.BooleanVar(
            value=bool(saved.get("close_game_on_exit", False))
        )

        self.kill_magpie_var = ctk.BooleanVar(
            value=bool(saved.get("close_magpie_on_exit", False))
        )

        self.model_var = ctk.StringVar(value=str(saved.get("scaling_model", "Anime4K")))

        self.appearance_var = ctk.StringVar(
            value=str(saved.get("appearance_mode", "Dark"))
        )

        self.status_var = ctk.StringVar(value=warning or "Ready")

        self.config_state_var = ctk.StringVar()

        ctk.set_appearance_mode(self.appearance_var.get())
        ctk.set_default_color_theme("blue")

        self.build_gui()

        for variable in (
            self.game_var,
            self.magpie_var,
            self.kill_game_var,
            self.kill_magpie_var,
            self.model_var,
            self.appearance_var,
        ):
            variable.trace_add(
                "write",
                self.on_setting_changed,
            )

        self.loading_config = True

        try:
            self.refresh_models(
                quiet=True,
                preserve=True,
            )

        finally:
            self.loading_config = False

        self.set_config_clean(
            "Loaded config.json" if CONFIG_PATH.is_file() else "Defaults loaded"
        )

        root.after(60, self.poll_f11)
        root.after(500, self.poll_game_process)

    # --------------------------------------------------------
    # DEFAULT LOCATION
    # --------------------------------------------------------

    @staticmethod
    def find_magpie_default():
        candidates = [
            SCRIPT_DIR / "Magpie.exe",
            SCRIPT_DIR / "Magpie" / "Magpie.exe",
            (
                Path(
                    os.environ.get(
                        "ProgramFiles",
                        "C:/Program Files",
                    )
                )
                / "Magpie"
                / "Magpie.exe"
            ),
            (
                Path(
                    os.environ.get(
                        "LOCALAPPDATA",
                        Path.home() / "AppData/Local",
                    )
                )
                / "Magpie"
                / "Magpie.exe"
            ),
        ]

        return next(
            (str(path.resolve()) for path in candidates if path.is_file()),
            None,
        )

    # --------------------------------------------------------
    # GUI
    # --------------------------------------------------------

    def build_gui(self):
        outer = ctk.CTkFrame(
            self.root,
            corner_radius=12,
        )

        outer.pack(
            fill="both",
            expand=True,
            padx=14,
            pady=14,
        )

        header = ctk.CTkFrame(
            outer,
            fg_color="transparent",
        )

        header.pack(
            fill="x",
            padx=16,
            pady=(14, 0),
        )

        title = ctk.CTkFrame(
            header,
            fg_color="transparent",
        )

        title.pack(
            side="left",
            fill="x",
            expand=True,
        )

        ctk.CTkLabel(
            title,
            text=APP_NAME,
            font=ctk.CTkFont(
                family="Segoe UI",
                size=22,
                weight="bold",
            ),
        ).pack(anchor="w")

        ctk.CTkLabel(
            title,
            text="Magpie captures YO3 and renders fullscreen upscaling.",
            font=ctk.CTkFont(size=13),
            text_color=("gray35", "gray70"),
        ).pack(
            anchor="w",
            pady=(2, 8),
        )

        theme = ctk.CTkFrame(
            header,
            fg_color="transparent",
        )

        theme.pack(
            side="right",
            anchor="n",
        )

        ctk.CTkLabel(
            theme,
            text="Theme",
        ).pack(anchor="w")

        ctk.CTkOptionMenu(
            theme,
            variable=self.appearance_var,
            values=["Dark", "Light"],
            command=self.change_appearance,
            width=105,
        ).pack()

        # Executable paths

        form = ctk.CTkFrame(
            outer,
            fg_color="transparent",
        )

        form.pack(
            fill="x",
            padx=16,
            pady=(4, 6),
        )

        form.columnconfigure(1, weight=1)

        for row, (label, variable, command) in enumerate(
            [
                ("YO3 executable", self.game_var, self.browse_game),
                ("Magpie.exe", self.magpie_var, self.browse_magpie),
            ]
        ):
            ctk.CTkLabel(
                form,
                text=label,
                width=120,
                anchor="w",
            ).grid(
                row=row,
                column=0,
                sticky="w",
                pady=5,
            )

            ctk.CTkEntry(
                form,
                textvariable=variable,
            ).grid(
                row=row,
                column=1,
                sticky="ew",
                padx=8,
                pady=5,
            )

            ctk.CTkButton(
                form,
                text="Browse…",
                width=95,
                command=command,
            ).grid(
                row=row,
                column=2,
                pady=5,
            )

        # Scaling settings

        settings = ctk.CTkFrame(
            outer,
            corner_radius=10,
        )

        settings.pack(
            fill="x",
            padx=16,
            pady=8,
        )

        ctk.CTkLabel(
            settings,
            text="Scaling settings",
            font=ctk.CTkFont(
                size=13,
                weight="bold",
            ),
        ).grid(
            row=0,
            column=0,
            columnspan=4,
            sticky="w",
            padx=12,
            pady=(10, 4),
        )

        ctk.CTkLabel(
            settings,
            text="Upscaling model",
        ).grid(
            row=1,
            column=0,
            sticky="w",
            padx=(12, 6),
            pady=4,
        )

        self.model_combo = ctk.CTkComboBox(
            settings,
            variable=self.model_var,
            state="readonly",
            width=240,
            values=["Anime4K"],
        )

        self.model_combo.grid(
            row=1,
            column=1,
            sticky="w",
            padx=(0, 8),
            pady=4,
        )

        ctk.CTkButton(
            settings,
            text="Refresh models",
            width=120,
            command=self.refresh_models,
        ).grid(
            row=1,
            column=2,
            sticky="w",
            pady=4,
        )

        # YO3 shutdown option

        ctk.CTkCheckBox(
            settings,
            text="Close game when launcher closes",
            variable=self.kill_game_var,
        ).grid(
            row=2,
            column=0,
            columnspan=4,
            sticky="w",
            padx=12,
            pady=(8, 4),
        )

        # Magpie shutdown option

        ctk.CTkCheckBox(
            settings,
            text="Close Magpie when launcher closes",
            variable=self.kill_magpie_var,
        ).grid(
            row=3,
            column=0,
            columnspan=4,
            sticky="w",
            padx=12,
            pady=(4, 4),
        )

        ctk.CTkLabel(
            settings,
            text=(
                f"F11 toggles scaling when YO3 or Magpie is active "
                f"(Magpie shortcut: {MAGPIE_HOTKEY})."
            ),
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        ).grid(
            row=4,
            column=0,
            columnspan=4,
            sticky="w",
            padx=12,
            pady=(2, 10),
        )

        # Configuration buttons

        config_bar = ctk.CTkFrame(
            outer,
            fg_color="transparent",
        )

        config_bar.pack(
            fill="x",
            padx=16,
            pady=(2, 6),
        )

        self.save_config_btn = ctk.CTkButton(
            config_bar,
            text="Save Config",
            width=120,
            command=self.save_config,
        )

        self.save_config_btn.pack(side="left")

        ctk.CTkButton(
            config_bar,
            text="Load Config",
            width=110,
            command=self.load_config,
        ).pack(
            side="left",
            padx=(8, 0),
        )

        ctk.CTkLabel(
            config_bar,
            textvariable=self.config_state_var,
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        ).pack(side="right")

        # Main actions

        actions = ctk.CTkFrame(
            outer,
            fg_color="transparent",
        )

        actions.pack(
            fill="x",
            padx=16,
            pady=(4, 8),
        )

        self.launch_btn = ctk.CTkButton(
            actions,
            text="▶  Launch YO3 + Scale",
            font=ctk.CTkFont(
                size=13,
                weight="bold",
            ),
            height=36,
            command=self.launch,
        )

        self.launch_btn.pack(side="left")

        self.toggle_btn = ctk.CTkButton(
            actions,
            text="Scale / Unscale (F11)",
            height=36,
            command=self.toggle_scaling,
            state="disabled",
        )

        self.toggle_btn.pack(
            side="left",
            padx=8,
        )

        ctk.CTkButton(
            actions,
            text="Get Magpie",
            height=36,
            width=110,
            fg_color=("#E5E7EB", "#343638"),
            hover_color=("#D1D5DB", "#45484B"),
            text_color=("#1F2937", "#FFFFFF"),
            border_width=1,
            border_color=("#9CA3AF", "#55585C"),
            command=lambda: webbrowser.open(
                "https://github.com/Blinue/Magpie/releases"
            ),
        ).pack(side="left")

        ctk.CTkLabel(
            actions,
            textvariable=self.status_var,
            font=ctk.CTkFont(size=12),
            wraplength=320,
            justify="right",
        ).pack(side="right")

        divider = ctk.CTkProgressBar(
            outer,
            height=2,
        )

        divider.set(1)

        divider.pack(
            fill="x",
            padx=16,
            pady=(4, 8),
        )

        ctk.CTkLabel(
            outer,
            text=(
                "Keep YO3 in Windowed mode (not exclusive fullscreen "
                "or maximised). Settings: " + str(CONFIG_PATH)
            ),
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
            wraplength=850,
            justify="left",
        ).pack(
            anchor="w",
            padx=16,
            pady=(0, 14),
        )

    # --------------------------------------------------------
    # SETTINGS / BROWSING
    # --------------------------------------------------------

    def change_appearance(self, value):
        ctk.set_appearance_mode(value)

    def browse_game(self):
        path = filedialog.askopenfilename(
            title="Select YO3 executable",
            filetypes=[
                ("Windows executable", "*.exe"),
                ("All files", "*.*"),
            ],
        )

        if path:
            self.game_var.set(path)

    def browse_magpie(self):
        path = filedialog.askopenfilename(
            title="Select Magpie.exe",
            filetypes=[
                ("Magpie executable", "Magpie.exe"),
                ("Windows executable", "*.exe"),
            ],
        )

        if path:
            self.magpie_var.set(path)
            self.refresh_models()

    def on_setting_changed(self, *_):
        if self.loading_config:
            return

        self.config_dirty = True

        self.save_config_btn.configure(text="Save Config *")

        self.config_state_var.set("Unsaved changes")

    def set_config_clean(self, message):
        self.config_dirty = False

        self.save_config_btn.configure(text="Save Config")

        self.config_state_var.set(message)

    # --------------------------------------------------------
    # SAVE / LOAD
    # --------------------------------------------------------

    def save_config(self):
        data = {
            "game_exe": self.game_var.get().strip(),
            "magpie_exe": self.magpie_var.get().strip(),
            "close_game_on_exit": bool(self.kill_game_var.get()),
            "close_magpie_on_exit": bool(self.kill_magpie_var.get()),
            "scaling_model": self.model_var.get().strip(),
            "appearance_mode": (self.appearance_var.get().strip() or "Dark"),
        }

        try:
            write_json(CONFIG_PATH, data)

        except Exception as exc:
            messagebox.showerror(
                "Could not save config",
                str(exc),
                parent=self.root,
            )

            return False

        self.set_config_clean(f"Saved to {CONFIG_PATH.name}")

        return True

    def load_config(self):
        if self.config_dirty and not messagebox.askyesno(
            "Discard unsaved changes?",
            "Discard unsaved changes and reload config.json?",
            parent=self.root,
        ):
            return

        if not CONFIG_PATH.is_file():
            messagebox.showinfo(
                "No saved config",
                "No config.json exists yet.",
                parent=self.root,
            )

            return

        try:
            data = DEFAULTS.copy()

            data.update(
                {k: v for k, v in read_json(CONFIG_PATH).items() if k in DEFAULTS}
            )

        except Exception as exc:
            messagebox.showerror(
                "Could not load config",
                str(exc),
                parent=self.root,
            )

            return

        self.loading_config = True

        try:
            self.game_var.set(str(data["game_exe"]))

            self.magpie_var.set(str(data["magpie_exe"]))

            self.kill_game_var.set(bool(data["close_game_on_exit"]))

            self.kill_magpie_var.set(bool(data["close_magpie_on_exit"]))

            self.model_var.set(str(data["scaling_model"]))

            mode = data["appearance_mode"]

            if mode not in ("Dark", "Light"):
                mode = "Dark"

            self.appearance_var.set(mode)

            ctk.set_appearance_mode(mode)

            self.refresh_models(
                quiet=True,
                preserve=True,
            )

        finally:
            self.loading_config = False

        self.set_config_clean("Loaded config.json")

    # --------------------------------------------------------
    # MAGPIE MODEL REFRESH
    # --------------------------------------------------------

    def refresh_models(self, quiet=False, preserve=False):
        text = self.magpie_var.get().strip()

        config = None

        if text:
            executable = Path(text).expanduser()

            if executable.is_file():
                config = locate_magpie_config(executable)

        names = get_mode_names(config) if config else []

        if names:
            self.model_combo.configure(
                values=names,
                state="readonly",
            )

            if self.model_var.get().strip() not in names and not preserve:
                selected = next(
                    (n for n in names if n.casefold() == "anime4k"),
                    names[0],
                )

                self.model_var.set(selected)

            if not quiet:
                self.status_var.set(f"Loaded {len(names)} Magpie models")

        else:
            self.model_combo.configure(
                values=[self.model_var.get().strip() or "Anime4K"],
                state="disabled",
            )

            if not quiet:
                messagebox.showinfo(
                    "Magpie models unavailable",
                    (
                        "Open Magpie once to complete setup, "
                        "then click Refresh models."
                    ),
                    parent=self.root,
                )

    # --------------------------------------------------------
    # VALIDATE SETTINGS
    # --------------------------------------------------------

    def read_settings(self):
        game = Path(self.game_var.get()).expanduser()

        magpie = Path(self.magpie_var.get()).expanduser()

        if not game.is_absolute():
            game = SCRIPT_DIR / game

        if not game.is_file():
            raise FileNotFoundError(f"YO3 executable not found:\n{game}")

        if not magpie.is_file() or magpie.name.casefold() != "magpie.exe":
            raise FileNotFoundError("Select a valid Magpie.exe.")

        model = self.model_var.get().strip()

        if not model:
            raise ValueError("Choose an upscaling model.")

        return (
            game.resolve(),
            magpie.resolve(),
            model,
        )

    # --------------------------------------------------------
    # LAUNCH
    # --------------------------------------------------------

    def launch(self):
        if self.running or self.launch_in_progress:
            return

        if self.game_proc and self.game_proc.poll() is None:
            self.status_var.set("YO3 is already running")

            return

        try:
            game, magpie, model = self.read_settings()

        except Exception as exc:
            messagebox.showerror(
                "Invalid settings",
                str(exc),
                parent=self.root,
            )

            return

        self.launch_generation += 1

        launch_id = self.launch_generation

        self.launch_in_progress = True

        self.launch_btn.configure(state="disabled")

        self.status_var.set(f"Starting YO3 — model: {model}…")

        try:
            self.game_proc = subprocess.Popen(
                [str(game)],
                cwd=str(game.parent),
            )

            self.game_exe = game
            self.magpie_exe = magpie
            self.model_name = model

            self.root.after(
                250,
                lambda: self.wait_for_game_window(launch_id=launch_id),
            )

        except Exception as exc:
            self.launch_in_progress = False
            self.game_proc = None

            self.launch_btn.configure(state="normal")

            messagebox.showerror(
                "Launch failed",
                str(exc),
                parent=self.root,
            )

    # --------------------------------------------------------
    # WAIT FOR GAME WINDOW
    # --------------------------------------------------------

    def wait_for_game_window(
        self,
        deadline=None,
        launch_id=None,
    ):
        if self.closing:
            return

        if launch_id is not None and launch_id != self.launch_generation:
            return

        if deadline is None:
            deadline = time.monotonic() + 35

        if not self.game_proc or self.game_proc.poll() is not None:
            self.launch_in_progress = False
            self.game_proc = None

            self.launch_btn.configure(state="normal")

            self.status_var.set("YO3 exited before its window appeared")

            return

        hwnd = find_game_window(self.game_proc.pid)

        if not hwnd:
            if time.monotonic() >= deadline:
                self.fail_launch("No visible top-level window was found for YO3.")

            else:
                self.root.after(
                    250,
                    lambda: self.wait_for_game_window(
                        deadline,
                        launch_id,
                    ),
                )

            return

        self.game_hwnd = hwnd
        self.game_pid = window_pid(hwnd)

        actual_path = process_path(self.game_pid)
        class_name = window_class(hwnd)

        if not actual_path or not class_name:
            self.fail_launch("Could not inspect YO3 process path or window class.")

            return

        self.game_exe = Path(actual_path)

        try:
            user32.ShowWindow(
                hwnd,
                SW_RESTORE,
            )

            user32.SetForegroundWindow(hwnd)

            running_pid = find_running_magpie(self.magpie_exe)

            config = locate_magpie_config(self.magpie_exe) or initialize_magpie_config(
                self.magpie_exe
            )

            if config is None:
                raise RuntimeError("Magpie config could not be initialized.")

            if self.model_name not in get_mode_names(config):
                raise RuntimeError(
                    f"Model '{self.model_name}' is not available in Magpie."
                )

            ready = get_ready_mode(
                config,
                self.game_exe,
                class_name,
                self.model_name,
            )

            if running_pid is not None and ready is not None:
                self.magpie_pid = running_pid

            else:
                if running_pid is not None:
                    if find_magpie_window(running_pid) and not messagebox.askyesno(
                        "Restart Magpie?",
                        (
                            "Restart Magpie to apply the YO3 profile "
                            "and stop active scaling?"
                        ),
                        parent=self.root,
                    ):
                        self.fail_launch("Launch cancelled.")

                        return

                    self.status_var.set("Restarting Magpie…")

                    stop_magpie(running_pid)

                index = (
                    ready
                    if ready is not None
                    else add_scaling_profile(
                        config,
                        self.game_exe,
                        class_name,
                        self.model_name,
                    )
                )

                self.status_var.set(
                    f"Starting Magpie ({self.model_name}, mode {index})…"
                )

                proc = subprocess.Popen(
                    [
                        str(self.magpie_exe),
                        "-t",
                    ],
                    cwd=str(self.magpie_exe.parent),
                )

                self.magpie_pid = proc.pid

            self.launch_in_progress = False
            self.running = True

            self.toggle_btn.configure(state="normal")

            self.status_var.set(f"YO3 ready — {self.model_name} profile configured")

            self.root.after(
                1800,
                lambda: self.start_scaling(launch_id),
            )

        except Exception as exc:
            self.fail_launch(str(exc))

    # --------------------------------------------------------
    # LAUNCH FAILURE
    # --------------------------------------------------------

    def fail_launch(self, message):
        self.launch_generation += 1

        self.launch_in_progress = False
        self.running = False
        self.scaled = False

        if self.game_proc and self.game_proc.poll() is None:
            try:
                self.game_proc.terminate()
                self.game_proc.wait(timeout=2)

            except Exception:
                pass

        self.game_proc = None
        self.game_hwnd = None
        self.game_pid = None

        self.launch_btn.configure(state="normal")

        self.toggle_btn.configure(
            state="disabled",
            text="Scale / Unscale (F11)",
        )

        self.status_var.set("Launch setup failed")

        messagebox.showerror(
            "Magpie setup failed",
            message,
            parent=self.root,
        )

    # --------------------------------------------------------
    # SCALING
    # --------------------------------------------------------

    def start_scaling(self, launch_id=None):
        if self.closing or not self.running or not self.game_hwnd:
            return

        if launch_id is not None and launch_id != self.launch_generation:
            return

        if not user32.IsWindow(self.game_hwnd):
            return

        try:
            user32.ShowWindow(
                self.game_hwnd,
                SW_RESTORE,
            )

            user32.SetForegroundWindow(self.game_hwnd)

            time.sleep(0.1)

            send_hotkey()

            self.scaled = True

            self.toggle_btn.configure(text="Unscale (F11)")

            self.status_var.set(f"Scaling active ({self.model_name})")

        except Exception as exc:
            self.status_var.set(f"Could not trigger scaling: {exc}")

    def toggle_scaling(self):
        if not self.running:
            return

        try:
            active = find_magpie_window(self.magpie_pid)

            if self.game_hwnd and user32.IsWindow(self.game_hwnd) and not active:
                user32.SetForegroundWindow(self.game_hwnd)

                time.sleep(0.05)

            send_hotkey()

            self.root.after(
                300,
                self.update_scaling_state,
            )

        except Exception as exc:
            self.status_var.set(f"Toggle failed: {exc}")

    def update_scaling_state(self):
        if not self.running:
            return

        active = bool(find_magpie_window(self.magpie_pid))

        self.scaled = active

        self.toggle_btn.configure(text=("Unscale (F11)" if active else "Scale (F11)"))

        self.status_var.set(
            (f"Scaling active ({self.model_name})" if active else "Scaling paused")
        )

    # --------------------------------------------------------
    # F11 MONITOR
    # --------------------------------------------------------

    def poll_f11(self):
        if self.closing:
            return

        pressed = bool(user32.GetAsyncKeyState(VK_F11) & 0x8000)

        if pressed and not self.f11_down and self.running:
            foreground = user32.GetForegroundWindow()

            pid = window_pid(foreground) if foreground else 0

            cls = window_class(foreground) if foreground else ""

            if (
                foreground == self.game_hwnd
                or pid == self.game_pid
                or cls == MAGPIE_CLASS
            ):
                self.toggle_scaling()

        self.f11_down = pressed

        self.root.after(
            60,
            self.poll_f11,
        )

    # --------------------------------------------------------
    # GAME PROCESS MONITOR
    # --------------------------------------------------------

    def poll_game_process(self):
        if self.closing:
            return

        if self.running and (
            self.game_proc is None or self.game_proc.poll() is not None
        ):
            self.running = False
            self.scaled = False

            self.game_proc = None
            self.game_hwnd = None
            self.game_pid = None

            self.launch_btn.configure(state="normal")

            self.toggle_btn.configure(
                state="disabled",
                text="Scale / Unscale (F11)",
            )

            self.status_var.set("YO3 closed — Ready")

        self.root.after(
            500,
            self.poll_game_process,
        )

    # --------------------------------------------------------
    # CLOSE
    # --------------------------------------------------------

    def close(self):
        self.closing = True

        # Close Magpie if enabled.
        if self.kill_magpie_var.get():
            try:
                subprocess.run(
                    [
                        "taskkill",
                        "/IM",
                        "Magpie.exe",
                        "/T",
                        "/F",
                    ],
                    capture_output=True,
                    timeout=5,
                    creationflags=NO_WINDOW,
                )

            except Exception:
                pass

        # Close YO3 if enabled.
        if (
            self.kill_game_var.get()
            and self.game_proc
            and self.game_proc.poll() is None
        ):
            try:
                self.game_proc.terminate()
                self.game_proc.wait(timeout=3)

            except Exception:
                pass

        self.root.destroy()


# ============================================================
# ENTRY POINT
# ============================================================


def main():
    try:
        ensure_elevated()

        root = ctk.CTk()

        YO3MagpieLauncher(root)

        root.mainloop()

    except SystemExit:
        raise

    except Exception:
        traceback.print_exc()
        raise


if __name__ == "__main__":
    main()
