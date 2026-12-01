# YPK Texture Upscaler v1.0
#
# Upscaling Engine:
# - Library: PyAnime4K
# - Framework: Anime4KCPP
# - Model: ACNet HDN0 (acnet-hdn0)
# - Model type: Anime-focused convolutional neural network (CNN)
# - Processing: CPU or supported GPU/OpenCL device, depending on configuration
# - Scale factors: 1x, 2x, and 4x
#
# Requirements:
# - Python 3.10
# - Packages: pyanime4k, customtkinter, numpy, pillow
#
# Switching Python versions:
# - In the GUI, open "03 Settings" -> "Python Interpreter" -> "Configure Python".
#   Select or detect the desired interpreter (for example, Python 3.10), save
#   the selection, and relaunch the application.
#
# Installation:
#   py -3.10 -m pip install --upgrade pip
#   py -3.10 -m pip install pyanime4k customtkinter numpy pillow
#
# Run:
#   py ypk_texture_upscaler.py
#
# Usage:
# 1. Source (01 Source):
#    Click "Browse YPKs" to select one or more .ypk archives.
#
# 2. Folders and Images (02 Images):
#    Click "Scan Archive" to find supported images (PNG, JPEG, BMP, WEBP,
#    TGA, TIFF). Select individual images or entire folders, preview source
#    images using "View", or open "Fullscreen". Use the Left/Right arrow keys
#    to navigate images and Esc to close the fullscreen viewer.
#
# 3. Settings (03 Settings):
#    Choose the scale factor (4x, 2x, or 1x), worker count, and output folder.
#    Use "Configure Python" to select a different Python interpreter and
#    relaunch the application.
#
# 4. Output & Progress (04 Progress & Log):
#    Click "START UPSCALING" to begin processing. The application creates
#    output archives using the same filename as the source archive, using
#    a validated temporary file before saving. Original archives are never overwritten.
#
# Notes & Safety:
# - Original .ypk archives are never overwritten. Keeping separate backups
#   is recommended.
# - "View" and "Fullscreen" display images from the currently loaded source
#   archive. To preview upscaled images, browse and scan the generated
#   <name>_<scale>x.ypk archive.
# - Archive processing enforces size limits (MAX_ARCHIVE_SIZE and
#   MAX_ENTRY_SIZE), output pixel limits (MAX_OUTPUT_PIXELS), and CRC32 checks.
# - Click "CANCEL" to stop scanning or processing. Partial temporary (.tmp)
#   files are cleaned up automatically.

from __future__ import annotations

import binascii
import json
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from tkinter import filedialog, messagebox
from typing import Callable, Iterable

import customtkinter as ctk
import numpy as np
from PIL import Image, ImageDraw, ImageFile, ImageOps, UnidentifiedImageError

try:
    import pyanime4k

    HAS_ANIME4K = True
except ImportError:
    pyanime4k = None
    HAS_ANIME4K = False


# ============================================================
# SETTINGS & THEME PALETTE
# ============================================================

SIGNATURE = b"YO\x03\x04"
HEADER_SIZE = 30

SUPPORTED_FORMATS = {"PNG", "JPEG", "BMP", "WEBP", "TGA", "TIFF"}

MAX_ENTRY_SIZE = 512 * 1024 * 1024
MAX_ARCHIVE_SIZE = 4 * 1024 * 1024 * 1024
MAX_OUTPUT_PIXELS = 120_000_000

DEFAULT_WORKERS = max(1, min(2, os.cpu_count() or 2))
MAX_WORKERS = 4

ANIME4K_MODEL = "acnet-hdn0"
ANIME4K_PROCESSOR = "cpu"
ANIME4K_DEVICE = 0

CONFIG_DIR = (
    Path(
        os.environ.get("APPDATA")
        or os.environ.get("XDG_CONFIG_HOME")
        or (Path.home() / ".config")
    )
    / "YPKTextureUpscaler"
)
PYTHON_CONFIG_FILE = CONFIG_DIR / "python_runtime.json"

Image.MAX_IMAGE_PIXELS = MAX_OUTPUT_PIXELS
ImageFile.LOAD_TRUNCATED_IMAGES = False

# Curated dark slate palette
BG_APP = "#12151C"
BG_CARD = "#1A1F29"
BG_CARD_ALT = "#212734"
BG_INPUT = "#141821"
BORDER_SUBTLE = "#2B3344"
ACCENT = "#3B82F6"
ACCENT_HOVER = "#2563EB"
SUCCESS = "#34D399"
WARNING = "#FBBF24"
DANGER = "#F87171"
DANGER_BTN = "#8B2635"
DANGER_BTN_HOVER = "#A83244"
TEXT_PRIMARY = "#F3F6FA"
TEXT_MUTED = "#94A3B8"

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")


# ============================================================
# DATA MODELS & INTERPRETER HELPERS
# ============================================================


@dataclass(frozen=True)
class PythonCandidate:
    """Represents a discovered or user-selected Python executable."""

    executable: Path
    version: str
    has_anime4k: bool
    source: str = "detected"

    @property
    def label(self) -> str:
        a4k_tag = "pyanime4k OK" if self.has_anime4k else "no pyanime4k"
        return f"Python {self.version} ({a4k_tag}) — {self.executable}"


def probe_python_interpreter(
    executable: str | Path, timeout: float = 10.0
) -> PythonCandidate:
    """Query a Python executable for its version and pyanime4k availability."""
    exe_path = Path(executable).expanduser()
    if not exe_path.exists() or not exe_path.is_file():
        raise FileNotFoundError(f"Interpreter not found: {exe_path}")

    resolved = exe_path.resolve()
    probe_code = (
        "import importlib.util, sys; "
        "print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'); "
        "print(bool(importlib.util.find_spec('pyanime4k')))"
    )

    completed = subprocess.run(
        [str(resolved), "-c", probe_code],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )

    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        raise ValueError("Interpreter returned empty version output.")

    version = lines[0]
    has_anime4k = len(lines) > 1 and lines[1].lower() == "true"
    return PythonCandidate(
        executable=resolved,
        version=version,
        has_anime4k=has_anime4k,
        source="probed",
    )


def discover_python_interpreters() -> list[PythonCandidate]:
    """Find common Python executables on the system without raising on errors."""
    raw_candidates: list[Path] = []
    seen: set[str] = set()

    def add_path(candidate: str | Path | None) -> None:
        if not candidate:
            return
        try:
            p = Path(candidate).expanduser()
            key = str(p).lower()
            if key not in seen and p.exists() and p.is_file():
                seen.add(key)
                raw_candidates.append(p)
        except OSError:
            pass

    add_path(sys.executable)

    for cmd_name in ("python3.10", "python3", "python"):
        add_path(shutil.which(cmd_name))

    if os.name == "nt":
        local_app_data = Path(
            os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")
        )
        program_files = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
        program_files_x86 = Path(
            os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")
        )

        search_roots = [
            local_app_data / "Programs" / "Python",
            program_files,
            program_files_x86,
            Path("C:/Python310"),
            Path("C:/Python311"),
            Path("C:/Python312"),
            Path("C:/Python313"),
            Path("C:/Python314"),
        ]

        for root in search_roots:
            if not root.exists():
                continue
            add_path(root / "python.exe")
            try:
                for child in sorted(root.iterdir()):
                    if child.is_dir():
                        add_path(child / "python.exe")
            except OSError:
                pass
    else:
        for folder in ("/usr/bin", "/usr/local/bin", Path.home() / ".pyenv/shims"):
            p_folder = Path(folder)
            if p_folder.exists() and p_folder.is_dir():
                for entry in sorted(p_folder.glob("python3*")):
                    add_path(entry)

    discovered: list[PythonCandidate] = []
    for exe in raw_candidates:
        try:
            candidate = probe_python_interpreter(exe, timeout=5.0)
            discovered.append(candidate)
        except Exception:
            continue

    discovered.sort(
        key=lambda c: (
            0 if c.has_anime4k else 1,
            0 if c.version.startswith("3.10.") else 1,
            str(c.executable).lower(),
        )
    )
    return discovered


def load_saved_python_path() -> Path | None:
    """Load a previously saved custom Python executable path if valid."""
    try:
        if not PYTHON_CONFIG_FILE.exists():
            return None
        payload = json.loads(PYTHON_CONFIG_FILE.read_text(encoding="utf-8"))
        raw_path = payload.get("python_executable")
        if not raw_path:
            return None
        candidate = Path(raw_path)
        if candidate.exists() and candidate.is_file():
            return candidate
    except Exception:
        return None
    return None


def save_python_path(executable: Path) -> None:
    """Persist the chosen Python executable path to user config."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"python_executable": str(executable)}
    PYTHON_CONFIG_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")


# ============================================================
# ARCHIVE & IMAGE UTILITIES
# ============================================================


def folder_name(name: str) -> str:
    """Return the normalized POSIX parent folder label for an archive entry."""
    folder = PurePosixPath(name).parent.as_posix()
    return "(Root folder)" if folder in ("", ".") else folder


def format_eta(seconds: float) -> str:
    """Format remaining processing time into a concise human-readable string."""
    if seconds <= 0 or seconds == float("inf"):
        return "calculating..."
    if seconds < 60:
        return f"~{max(1, int(round(seconds)))}s remaining"
    return f"~{seconds / 60:.1f} min remaining"


def read_archive(path: Path) -> bytes:
    """Read raw archive bytes while enforcing MAX_ARCHIVE_SIZE."""
    size = path.stat().st_size
    if size > MAX_ARCHIVE_SIZE:
        raise ValueError(f"Archive too large: {size:,} bytes")
    return path.read_bytes()


def build_folder_icon(
    size: tuple[int, int] = (52, 40), opened: bool = False
) -> Image.Image:
    """Render a crisp folder icon image for the folder grid view."""
    w, h = size
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    back = (234, 179, 64, 255) if opened else (217, 158, 46, 255)
    front = (251, 191, 36, 255) if opened else (245, 178, 41, 255)

    draw.rounded_rectangle(
        [3, 4, int(w * 0.38), int(h * 0.18) + 8], radius=4, fill=back
    )
    draw.rounded_rectangle([3, int(h * 0.20), w - 3, h - 3], radius=5, fill=back)
    draw.rounded_rectangle(
        [3, int(h * (0.38 if opened else 0.30)), w - 3, h - 3],
        radius=5,
        fill=front,
        outline=(146, 102, 18),
    )
    return img


def decompress_entry(
    method: int, payload: bytes | memoryview, expected: int | None = None
) -> bytes:
    """
    Decompress one YPK entry while enforcing both the archive size limit
    and the uncompressed size recorded in its header.
    """
    if expected is not None:
        if expected < 0 or expected > MAX_ENTRY_SIZE:
            raise ValueError("Unsafe uncompressed size.")
        limit = expected
    else:
        limit = MAX_ENTRY_SIZE

    if method == 0:
        raw = bytes(payload)

    elif method == 8:
        dec = zlib.decompressobj(-15)

        # Request one extra byte so oversized streams are caught immediately.
        raw = dec.decompress(payload, limit + 1)

        if len(raw) > limit or dec.unconsumed_tail:
            raise ValueError("Entry exceeds decompressed-size limit.")

        raw += dec.flush()

        if len(raw) > limit:
            raise ValueError("Entry exceeds decompressed-size limit.")

        if not dec.eof:
            raise ValueError("Truncated DEFLATE stream.")

        if dec.unused_data:
            raise ValueError("Unexpected trailing data in DEFLATE stream.")

    else:
        raise ValueError(f"Unsupported compression method: {method}")

    if len(raw) > MAX_ENTRY_SIZE:
        raise ValueError("Entry exceeds decompressed-size limit.")

    if expected is not None and len(raw) != expected:
        raise ValueError(
            f"Uncompressed size mismatch: expected {expected:,}, got {len(raw):,}."
        )

    return raw


def compress_entry(method: int, raw: bytes) -> bytes:
    """Compress raw entry bytes using the entry's original compression method."""
    if method == 0:
        return raw
    if method == 8:
        compressor = zlib.compressobj(level=1, wbits=-15)
        return compressor.compress(raw) + compressor.flush()
    raise ValueError(f"Unsupported compression method: {method}")


# ============================================================
# ANIME4K ENGINE
# ============================================================


class Anime4KUpscaler:
    """Thread-local wrapper around pyanime4k for image upscaling."""

    def __init__(self, scale: int = 4):
        if scale not in (1, 2, 4):
            raise ValueError("Scale must be 1, 2 or 4.")
        self.scale = scale
        self.local = threading.local()

    def get_processor(self):
        if not HAS_ANIME4K:
            raise RuntimeError("pyanime4k is not installed in this Python environment.")

        processor = getattr(self.local, "processor", None)
        if processor is None:
            processor = pyanime4k.Processor(
                processor_type=ANIME4K_PROCESSOR,
                device=ANIME4K_DEVICE,
                model=ANIME4K_MODEL,
            )
            self.local.processor = processor
        return processor

    def _upscale_rgb(self, rgb: Image.Image, width: int, height: int) -> Image.Image:
        processor = self.get_processor()
        src = np.asarray(rgb, dtype=np.uint8)
        dst = np.asarray(processor(src=src, factor=float(self.scale)))

        if dst.dtype != np.uint8:
            dst = np.clip(dst, 0, 255).astype(np.uint8)

        image = Image.fromarray(dst).convert("RGB")
        if image.size != (width, height):
            raise ValueError(
                f"Anime4K returned {image.size}; expected {(width, height)}"
            )
        return image

    def upscale_bytes(self, raw: bytes) -> bytes | None:
        """Upscale a single image blob if supported, preserving metadata and alpha."""
        try:
            with Image.open(BytesIO(raw)) as opened:
                if getattr(opened, "n_frames", 1) != 1:
                    return None

                fmt = opened.format
                if fmt not in SUPPORTED_FORMATS:
                    return None

                opened.load()
                source = ImageOps.exif_transpose(opened)

                if self.scale == 1:
                    return raw

                width = source.width * self.scale
                height = source.height * self.scale

                if width * height > MAX_OUTPUT_PIXELS:
                    raise ValueError("Upscaled image exceeds pixel limit.")

                info = dict(opened.info)
                has_alpha = "A" in source.getbands() or "transparency" in info

                if has_alpha:
                    rgba = source.convert("RGBA")
                    rgb = rgba.convert("RGB")
                    alpha = np.asarray(rgba.getchannel("A"), dtype=np.uint8)
                else:
                    rgb = source.convert("RGB")
                    alpha = None

                image = self._upscale_rgb(rgb, width, height)

                if alpha is not None:
                    scaled_alpha = np.repeat(
                        np.repeat(alpha, self.scale, axis=0), self.scale, axis=1
                    )
                    image.putalpha(Image.fromarray(scaled_alpha, mode="L"))

                options = {}
                if info.get("icc_profile"):
                    options["icc_profile"] = info["icc_profile"]
                if info.get("exif") and fmt == "JPEG":
                    options["exif"] = info["exif"]

                if fmt == "JPEG":
                    image = image.convert("RGB")
                    options.update(
                        quality=93, optimize=False, progressive=False, subsampling=0
                    )
                elif fmt == "WEBP":
                    options.update(quality=93, method=1)
                elif fmt == "PNG":
                    options.update(optimize=False, compress_level=1)
                elif fmt == "TIFF":
                    options["compression"] = "tiff_deflate"

                output = BytesIO()
                image.save(output, format=fmt, **options)
                return output.getvalue()

        except (
            UnidentifiedImageError,
            OSError,
            ValueError,
            Image.DecompressionBombError,
        ) as exc:
            if isinstance(exc, ValueError) and "exceeds" in str(exc):
                raise
            return None


# ============================================================
# YPK READER & REBUILDER
# ============================================================


def iter_fast_records(data: bytes, cancel: threading.Event):
    """
    Iterate through YPK records.

    The generator's return value is the byte offset immediately after the
    final parsed record. Any remaining bytes are preserved as archive trailer
    data when the archive is rebuilt.
    """
    pos = 0
    index = 0
    view = memoryview(data)

    while pos + HEADER_SIZE <= len(data):
        if cancel.is_set():
            raise InterruptedError("Cancelled by user")

        if bytes(view[pos : pos + 4]) != SIGNATURE:
            break

        header = bytes(view[pos : pos + HEADER_SIZE])
        flags, method = struct.unpack_from("<HH", header, 6)
        crc, compressed, uncompressed = struct.unpack_from("<III", header, 14)
        name_len, extra_len = struct.unpack_from("<HH", header, 26)

        if flags & 0x0008:
            raise ValueError("Unsupported data-descriptor records.")

        if flags & 0x0001:
            raise ValueError("Encrypted YPK entries are unsupported.")

        if method not in (0, 8):
            raise ValueError(f"Unsupported compression method: {method}")

        if uncompressed > MAX_ENTRY_SIZE:
            raise ValueError("Unsafe uncompressed size.")

        if compressed > MAX_ARCHIVE_SIZE:
            raise ValueError("Unsafe compressed size.")

        if not name_len:
            raise ValueError("YPK entry has an empty filename.")

        name_start = pos + HEADER_SIZE
        name_end = name_start + name_len
        payload_start = name_end + extra_len
        payload_end = payload_start + compressed

        if name_end > len(data) or payload_start > len(data):
            raise ValueError("YPK entry header extends beyond archive.")

        if payload_end > len(data):
            raise ValueError("YPK entry extends beyond archive.")

        yield {
            "index": index,
            "start": pos,
            "end": payload_end,
            "header": header,
            "method": method,
            "crc": crc,
            "uncompressed_size": uncompressed,
            "name": bytes(view[name_start:name_end]).decode("utf-8", "replace"),
            "name_bytes": view[name_start:name_end],
            "extra_bytes": view[name_end:payload_start],
            "payload": view[payload_start:payload_end],
        }

        pos = payload_end
        index += 1

    if not index:
        raise ValueError("No YPK records found.")

    return pos


def scan_ypk_images(path: Path, cancel: threading.Event):
    """Scan a YPK archive and return metadata for supported valid images."""
    found = []
    data = read_archive(path)

    for rec in iter_fast_records(data, cancel):
        if cancel.is_set():
            raise InterruptedError("Cancelled by user")

        if rec["name"].endswith("/"):
            continue

        try:
            raw = decompress_entry(
                rec["method"], rec["payload"], rec["uncompressed_size"]
            )

            if (binascii.crc32(raw) & 0xFFFFFFFF) != rec["crc"]:
                continue

            with Image.open(BytesIO(raw)) as img:
                if img.format not in SUPPORTED_FORMATS:
                    continue
                img.verify()

            with Image.open(BytesIO(raw)) as img:
                if img.format not in SUPPORTED_FORMATS:
                    continue
                width, height = img.size

            found.append((rec["index"], rec["name"], img.format, width, height))

        except (
            UnidentifiedImageError,
            OSError,
            ValueError,
            Image.DecompressionBombError,
        ):
            continue

    return found


def extract_image(path: Path, target_index: int) -> bytes | None:
    """Extract and CRC-verify a single image entry from a YPK archive."""
    data = read_archive(path)
    cancel = threading.Event()

    for rec in iter_fast_records(data, cancel):
        if rec["index"] == target_index:
            raw = decompress_entry(
                rec["method"], rec["payload"], rec["uncompressed_size"]
            )

            if (binascii.crc32(raw) & 0xFFFFFFFF) != rec["crc"]:
                raise ValueError("Image CRC check failed.")

            return raw

    return None


def process_record(rec: dict, upscaler: Anime4KUpscaler):
    """Decompress, verify, upscale, and recompress one YPK record."""
    raw = decompress_entry(rec["method"], rec["payload"], rec["uncompressed_size"])

    if (binascii.crc32(raw) & 0xFFFFFFFF) != rec["crc"]:
        raise ValueError(f"CRC32 mismatch: {rec['name']}")

    changed = upscaler.upscale_bytes(raw)
    if changed is None:
        return None

    compressed = compress_entry(rec["method"], changed)

    header = bytearray(rec["header"])
    struct.pack_into("<I", header, 14, binascii.crc32(changed) & 0xFFFFFFFF)
    struct.pack_into("<I", header, 18, len(compressed))
    struct.pack_into("<I", header, 22, len(changed))

    return bytes(header), compressed, len(raw), len(changed)


def validate_rebuilt_archive(
    output: bytearray,
    expected_records: int,
    expected_trailer: bytes,
    cancel: threading.Event,
) -> None:
    """
    Re-parse the rebuilt archive before replacing the destination file.
    Checks record count and verifies that the original trailing data remains.
    """
    count = 0
    gen = iter_fast_records(bytes(output), cancel)

    try:
        while True:
            next(gen)
            count += 1
    except StopIteration as stop:
        parsed_end = stop.value

    if count != expected_records:
        raise ValueError(
            f"Rebuilt archive record count mismatch: "
            f"expected {expected_records}, found {count}."
        )

    trailer = bytes(output[parsed_end:])
    if trailer != expected_trailer:
        raise ValueError("Rebuilt archive trailing data did not validate.")


def rebuild_ypk(
    source: Path,
    destination: Path,
    log: Callable[[str], None],
    cancel: threading.Event,
    upscaler: Anime4KUpscaler,
    selected: Iterable[int] | None = None,
    workers: int = DEFAULT_WORKERS,
) -> tuple[int, int, int]:
    """Rebuild a YPK archive with selected entries upscaled."""
    data = read_archive(source)
    output = bytearray()

    selected_set = set(selected or [])
    worker_count = max(1, min(int(workers), MAX_WORKERS, os.cpu_count() or 2))

    batch = []
    batch_limit = max(1, worker_count * 2)

    records = 0
    upscaled = 0
    skipped = 0
    end_pos = 0

    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_suffix(destination.suffix + ".tmp")

    def flush():
        nonlocal upscaled, skipped

        for kind, value, rec in batch:
            if cancel.is_set():
                raise InterruptedError("Cancelled by user")

            if kind == "copy":
                output.extend(value)
                continue

            result = value.result()

            if result is None:
                output.extend(data[rec["start"] : rec["end"]])
                skipped += 1
                log(f"SKIPPED: {rec['name']}")
                continue

            header, compressed, old_size, new_size = result

            output.extend(header)
            output.extend(rec["name_bytes"])
            output.extend(rec["extra_bytes"])
            output.extend(compressed)

            upscaled += 1
            log(f"UPSCALED {rec['name']}: {old_size:,} -> {new_size:,} bytes")

        batch.clear()

    try:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            gen = iter_fast_records(data, cancel)

            try:
                while True:
                    if cancel.is_set():
                        raise InterruptedError("Cancelled by user")

                    rec = next(gen)
                    records += 1

                    if rec["index"] in selected_set and not rec["name"].endswith("/"):
                        future = pool.submit(process_record, rec, upscaler)
                        batch.append(("future", future, rec))
                    else:
                        batch.append(
                            ("copy", memoryview(data)[rec["start"] : rec["end"]], rec)
                        )

                    if len(batch) >= batch_limit:
                        flush()

            except StopIteration as stop:
                end_pos = stop.value if isinstance(stop.value, int) else len(data)

            flush()

        if cancel.is_set():
            raise InterruptedError("Cancelled by user")

        original_trailer = data[end_pos:]
        output.extend(original_trailer)

        if cancel.is_set():
            raise InterruptedError("Cancelled by user")

        validate_rebuilt_archive(output, records, original_trailer, cancel)

        if cancel.is_set():
            raise InterruptedError("Cancelled by user")

        with temp.open("wb") as handle:
            handle.write(output)
            handle.flush()
            os.fsync(handle.fileno())

        if cancel.is_set():
            raise InterruptedError("Cancelled by user")

        os.replace(temp, destination)

    finally:
        if temp.exists():
            temp.unlink(missing_ok=True)

    return records, upscaled, skipped


# ============================================================
# PYTHON INTERPRETER CONFIG MODAL
# ============================================================


class PythonConfigDialog(ctk.CTkToplevel):
    """Modal dialog for choosing and launching a specific Python version."""

    def __init__(
        self,
        parent: YPKUpscalerApp,
        current_exe: Path,
        current_version: str,
        on_launch: Callable[[Path, str, bool], None],
    ):
        super().__init__(parent)
        self.parent_app = parent
        self.current_exe = current_exe
        self.current_version = current_version
        self.on_launch = on_launch

        self.title("Configure Python Interpreter")
        self.geometry("640x390")
        self.minsize(560, 350)
        self.configure(fg_color=BG_APP)
        self.transient(parent)
        self.grab_set()

        self.candidates: list[PythonCandidate] = []
        self.selected_candidate: PythonCandidate | None = None

        self._build_dialog_ui()
        self._load_candidates()

    def _build_dialog_ui(self):
        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=16, pady=14)

        ctk.CTkLabel(
            container,
            text="Configure Python Version",
            font=ctk.CTkFont(size=18, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")

        ctk.CTkLabel(
            container,
            text=(
                f"Active interpreter: Python {self.current_version} ({self.current_exe}). "
                "Select a detected Python version or browse for python.exe."
            ),
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
            wraplength=595,
            justify="left",
        ).pack(anchor="w", pady=(2, 10))

        picker_card = ctk.CTkFrame(
            container,
            fg_color=BG_CARD,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=10,
        )
        picker_card.pack(fill="x", pady=(0, 10))

        ctk.CTkLabel(
            picker_card,
            text="Detected Interpreters",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(12, 6))

        menu_row = ctk.CTkFrame(picker_card, fg_color="transparent")
        menu_row.pack(fill="x", padx=14, pady=(0, 10))

        self.combo_var = ctk.StringVar(value="Scanning interpreters...")
        self.interpreter_menu = ctk.CTkOptionMenu(
            menu_row,
            values=["Scanning interpreters..."],
            variable=self.combo_var,
            command=self._on_menu_select,
            fg_color=BG_INPUT,
            button_color=ACCENT,
            button_hover_color=ACCENT_HOVER,
            text_color=TEXT_PRIMARY,
            height=34,
        )
        self.interpreter_menu.pack(side="left", fill="x", expand=True, padx=(0, 8))

        ctk.CTkButton(
            menu_row,
            text="Browse...",
            command=self._browse_executable,
            width=100,
            height=34,
            fg_color=BG_CARD_ALT,
            hover_color="#2E3749",
            border_width=1,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_PRIMARY,
        ).pack(side="right")

        self.details_label = ctk.CTkLabel(
            picker_card,
            text="Checking installed Python versions and pyanime4k...",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
            justify="left",
            anchor="w",
        )
        self.details_label.pack(fill="x", padx=14, pady=(0, 12))

        cmd_card = ctk.CTkFrame(
            container,
            fg_color=BG_CARD,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=10,
        )
        cmd_card.pack(fill="x", pady=(0, 12))

        ctk.CTkLabel(
            cmd_card,
            text="CLI Launch Command",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(10, 4))

        self.cmd_box = ctk.CTkEntry(
            cmd_card,
            fg_color=BG_INPUT,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="Consolas", size=11),
        )
        self.cmd_box.pack(fill="x", padx=14, pady=(0, 12))

        actions = ctk.CTkFrame(container, fg_color="transparent")
        actions.pack(side="bottom", fill="x")

        ctk.CTkButton(
            actions,
            text="Cancel",
            command=self.destroy,
            width=95,
            height=34,
            fg_color=BG_CARD_ALT,
            hover_color="#2E3749",
            border_width=1,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_PRIMARY,
        ).pack(side="right", padx=(8, 0))

        self.launch_button = ctk.CTkButton(
            actions,
            text="Save & Relaunch",
            command=self._confirm_launch,
            width=145,
            height=34,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(weight="bold"),
        )
        self.launch_button.pack(side="right")

    def _load_candidates(self):
        saved_path = load_saved_python_path()
        found = discover_python_interpreters()

        if saved_path:
            try:
                saved_candidate = probe_python_interpreter(saved_path)
                if all(c.executable != saved_candidate.executable for c in found):
                    found.insert(0, saved_candidate)
            except Exception:
                pass

        self.candidates = found

        if not self.candidates:
            self.interpreter_menu.configure(values=["No Python executables found"])
            self.combo_var.set("No Python executables found")
            self.launch_button.configure(state="disabled")
            self.details_label.configure(
                text="Use 'Browse...' to locate python.exe or your Python 3.10 binary.",
                text_color=WARNING,
            )
            return

        labels = [c.label for c in self.candidates]
        self.interpreter_menu.configure(values=labels)
        self.launch_button.configure(state="normal")

        default_idx = 0
        if saved_path:
            for idx, cand in enumerate(self.candidates):
                if cand.executable == saved_path.resolve():
                    default_idx = idx
                    break

        self.combo_var.set(labels[default_idx])
        self._set_selected(self.candidates[default_idx])

    def _on_menu_select(self, label: str):
        for cand in self.candidates:
            if cand.label == label:
                self._set_selected(cand)
                return

    def _browse_executable(self):
        filetypes = (
            [("Python executable", "python*.exe"), ("All files", "*.*")]
            if os.name == "nt"
            else [("All files", "*.*")]
        )
        chosen = filedialog.askopenfilename(
            parent=self,
            title="Select Python executable (e.g. Python 3.10)",
            filetypes=filetypes,
        )
        if not chosen:
            return

        try:
            cand = probe_python_interpreter(chosen)
        except Exception as exc:
            messagebox.showerror(
                "Invalid Python",
                f"Could not inspect selected interpreter:\n\n{exc}",
                parent=self,
            )
            return

        existing_idx = next(
            (
                i
                for i, c in enumerate(self.candidates)
                if c.executable == cand.executable
            ),
            None,
        )
        if existing_idx is None:
            self.candidates.insert(0, cand)
            existing_idx = 0
        else:
            self.candidates[existing_idx] = cand

        labels = [c.label for c in self.candidates]
        self.interpreter_menu.configure(values=labels)
        self.combo_var.set(labels[existing_idx])
        self.launch_button.configure(state="normal")
        self._set_selected(cand)

    def _set_selected(self, cand: PythonCandidate):
        self.selected_candidate = cand
        script_path = Path(__file__).resolve()

        status_color = SUCCESS if cand.has_anime4k else WARNING
        a4k_msg = (
            "pyanime4k is available in this environment."
            if cand.has_anime4k
            else "pyanime4k is NOT installed (required for 2x/4x upscaling)."
        )

        self.details_label.configure(
            text=f"Version: Python {cand.version}  •  {a4k_msg}\nPath: {cand.executable}",
            text_color=status_color,
        )

        cli_cmd = f'"{cand.executable}" "{script_path}"'
        self.cmd_box.delete(0, "end")
        self.cmd_box.insert(0, cli_cmd)

    def _confirm_launch(self):
        if not self.selected_candidate:
            return
        cand = self.selected_candidate
        self.destroy()
        self.on_launch(cand.executable, cand.version, cand.has_anime4k)


# ============================================================
# MAIN APPLICATION
# ============================================================


class YPKUpscalerApp(ctk.CTk):

    def __init__(self):
        super().__init__()

        self.title("YPK Texture Upscaler v1.0")
        self.geometry("1120x740")
        self.minsize(900, 600)
        self.configure(fg_color=BG_APP)

        self.archive_paths: list[Path] = []
        self.output_folder: Path | None = None

        self.image_vars = {}
        self.image_metadata = []
        self.active_folder = None

        self.preview_ctk_image = None
        self.preview_items = []
        self.preview_index = 0

        self.fullscreen_window = None
        self.fullscreen_image = None
        self.fullscreen_image_label = None
        self.fullscreen_info_label = None

        self.cancel_event = threading.Event()
        self.events = queue.Queue()

        self.running = False
        self.scanning = False

        folder_img = build_folder_icon(size=(54, 42), opened=False)
        self.folder_icon_closed = ctk.CTkImage(
            light_image=folder_img, dark_image=folder_img, size=(54, 42)
        )

        self._build_ui()

        if HAS_ANIME4K:
            self._log(
                f"Ready. Engine: Anime4K | Model: {ANIME4K_MODEL} | "
                f"Device: {ANIME4K_PROCESSOR.upper()}"
            )
        else:
            self._log("Warning: pyanime4k is not installed in this environment.")

        self.after(100, self._poll_events)

    # --------------------------------------------------------
    # UI HELPERS
    # --------------------------------------------------------

    def card(self, parent, **kwargs):
        defaults = {
            "fg_color": BG_CARD,
            "border_width": 1,
            "border_color": BORDER_SUBTLE,
            "corner_radius": 10,
        }
        defaults.update(kwargs)
        return ctk.CTkFrame(parent, **defaults)

    def frame(self, parent, **kwargs):
        return ctk.CTkFrame(parent, **kwargs)

    def button(self, parent, text, command, **kwargs):
        defaults = {
            "fg_color": ACCENT,
            "hover_color": ACCENT_HOVER,
            "corner_radius": 7,
        }
        defaults.update(kwargs)
        return ctk.CTkButton(parent, text=text, command=command, **defaults)

    def secondary_button(self, parent, text, command, **kwargs):
        defaults = {
            "fg_color": BG_CARD_ALT,
            "hover_color": "#2E3749",
            "border_width": 1,
            "border_color": BORDER_SUBTLE,
            "text_color": TEXT_PRIMARY,
            "corner_radius": 7,
        }
        defaults.update(kwargs)
        return ctk.CTkButton(parent, text=text, command=command, **defaults)

    # --------------------------------------------------------
    # MAIN LAYOUT
    # --------------------------------------------------------

    def _build_ui(self):
        outer = ctk.CTkFrame(self, fg_color="transparent")
        outer.pack(fill="both", expand=True, padx=16, pady=12)

        # TOP HEADER
        header = ctk.CTkFrame(outer, fg_color="transparent")
        header.pack(fill="x", pady=(0, 8))

        title_block = ctk.CTkFrame(header, fg_color="transparent")
        title_block.pack(side="left")

        ctk.CTkLabel(
            title_block,
            text="YPK Texture Upscaler",
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")

        ctk.CTkLabel(
            title_block,
            text="Non-destructive texture upscaling for .ypk archives powered by Anime4K",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_MUTED,
        ).pack(anchor="w")

        status_text = "● ANIME4K READY" if HAS_ANIME4K else "● ANIME4K MISSING"
        status_color = SUCCESS if HAS_ANIME4K else DANGER

        self.engine_badge = ctk.CTkLabel(
            header,
            text=status_text,
            text_color=status_color,
            fg_color=BG_CARD,
            corner_radius=8,
            padx=12,
            pady=6,
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self.engine_badge.pack(side="right")

        # PERSISTENT SUMMARY BAR
        summary = self.card(outer, fg_color=BG_CARD)
        summary.pack(fill="x", pady=(0, 10))

        summary_inner = ctk.CTkFrame(summary, fg_color="transparent")
        summary_inner.pack(fill="x", padx=14, pady=8)

        self.summary_archives_label = ctk.CTkLabel(
            summary_inner,
            text="Archives: 0 selected",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.summary_archives_label.pack(side="left", padx=(0, 20))

        self.summary_images_label = ctk.CTkLabel(
            summary_inner,
            text="Images: 0 selected",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.summary_images_label.pack(side="left", padx=(0, 20))

        self.summary_output_label = ctk.CTkLabel(
            summary_inner,
            text="Output: Not set",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        )
        self.summary_output_label.pack(side="left", fill="x", expand=True, anchor="w")

        self.quick_start_button = self.button(
            summary_inner,
            "Run Upscaler",
            self.start,
            width=120,
            height=30,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.quick_start_button.pack(side="right")

        # TABS
        self.tabs = ctk.CTkTabview(
            outer,
            corner_radius=12,
            fg_color=BG_CARD,
            border_width=1,
            border_color=BORDER_SUBTLE,
            segmented_button_fg_color=BG_INPUT,
            segmented_button_selected_color=ACCENT,
            segmented_button_selected_hover_color=ACCENT_HOVER,
            segmented_button_unselected_color=BG_INPUT,
            segmented_button_unselected_hover_color=BG_CARD_ALT,
            text_color=TEXT_PRIMARY,
            text_color_disabled=TEXT_MUTED,
        )
        self.tabs.pack(fill="both", expand=True)

        self.tabs.add("01  Source")
        self.tabs.add("02  Images")
        self.tabs.add("03  Settings")
        self.tabs.add("04  Progress & Log")

        self._build_source_tab(self.tabs.tab("01  Source"))
        self._build_images_tab(self.tabs.tab("02  Images"))
        self._build_settings_tab(self.tabs.tab("03  Settings"))
        self._build_progress_tab(self.tabs.tab("04  Progress & Log"))

    # --------------------------------------------------------
    # TAB 01: SOURCE
    # --------------------------------------------------------

    def _build_source_tab(self, tab):
        ctk.CTkLabel(
            tab,
            text="Source Archives & Scanning",
            font=ctk.CTkFont(size=17, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(14, 2))

        ctk.CTkLabel(
            tab,
            text="Choose one or more .ypk archives, then scan them to inspect folders and select textures.",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", padx=14, pady=(0, 12))

        archive_card = self.card(tab, fg_color=BG_CARD_ALT)
        archive_card.pack(fill="x", padx=14, pady=6)

        ctk.CTkLabel(
            archive_card,
            text="1. Archive Selection",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(12, 4))

        row = ctk.CTkFrame(archive_card, fg_color="transparent")
        row.pack(fill="x", padx=14, pady=(0, 12))

        self.source_label = ctk.CTkLabel(
            row,
            text="No YPK files selected",
            text_color=TEXT_MUTED,
            anchor="w",
            justify="left",
        )
        self.source_label.pack(side="left", fill="x", expand=True, padx=(0, 10))

        self.browse_button = self.button(
            row, "Browse YPKs", self.select_archives, width=125, height=34
        )
        self.browse_button.pack(side="right")

        scan_card = self.card(tab, fg_color=BG_CARD_ALT)
        scan_card.pack(fill="x", padx=14, pady=8)

        ctk.CTkLabel(
            scan_card,
            text="2. Scan for Supported Images",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(12, 4))

        self.image_count_label = ctk.CTkLabel(
            scan_card,
            text="Choose a YPK archive to begin.",
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.image_count_label.pack(anchor="w", padx=14, pady=(0, 8))

        scan_actions = ctk.CTkFrame(scan_card, fg_color="transparent")
        scan_actions.pack(fill="x", padx=14, pady=(0, 12))

        self.scan_button = self.button(
            scan_actions, "Scan Archive", self.scan_images, width=135, height=34
        )
        self.scan_button.pack(side="left")

        ctk.CTkLabel(
            scan_actions,
            text="Supported formats: PNG, JPEG, BMP, WEBP, TGA, TIFF",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).pack(side="right")

    # --------------------------------------------------------
    # TAB 02: IMAGES & PREVIEW
    # --------------------------------------------------------

    def _build_images_tab(self, tab):
        top_bar = ctk.CTkFrame(tab, fg_color="transparent")
        top_bar.pack(fill="x", padx=12, pady=(12, 6))

        ctk.CTkLabel(
            top_bar,
            text="Folders and Images",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        self.images_selection_badge = ctk.CTkLabel(
            top_bar,
            text="0 selected",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.images_selection_badge.pack(side="right")

        toolbar = ctk.CTkFrame(tab, fg_color="transparent")
        toolbar.pack(fill="x", padx=12, pady=(0, 8))

        self.secondary_button(
            toolbar,
            "Select All",
            lambda: self.set_visible_images(True),
            width=90,
            height=34,
        ).pack(side="left", padx=(0, 4))

        self.secondary_button(
            toolbar,
            "Select None",
            lambda: self.set_visible_images(False),
            width=95,
            height=34,
        ).pack(side="left")

        split = ctk.CTkFrame(tab, fg_color="transparent")
        split.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        self.image_list = ctk.CTkScrollableFrame(
            split,
            fg_color=BG_CARD_ALT,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=10,
        )
        self.image_list.pack(side="left", fill="both", expand=True, padx=(0, 10))

        # PREVIEW SIDEBAR
        preview = self.card(split, width=300, fg_color=BG_CARD_ALT)
        preview.pack(side="right", fill="y")
        preview.pack_propagate(False)

        ctk.CTkLabel(
            preview,
            text="Image Preview",
            font=ctk.CTkFont(size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=12, pady=(12, 8))

        self.preview_canvas_frame = ctk.CTkFrame(
            preview,
            width=272,
            height=250,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        self.preview_canvas_frame.pack(padx=12, pady=(0, 8))
        self.preview_canvas_frame.pack_propagate(False)

        self.preview_image_label = ctk.CTkLabel(
            self.preview_canvas_frame,
            text="Click 'View' on an image\nto inspect it here",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        )
        self.preview_image_label.pack(fill="both", expand=True)

        self.preview_info_label = ctk.CTkLabel(
            preview,
            text="No image previewed",
            text_color=TEXT_MUTED,
            wraplength=272,
            justify="left",
            anchor="w",
            font=ctk.CTkFont(size=12),
        )
        self.preview_info_label.pack(fill="x", padx=12, pady=(0, 10))

        nav = ctk.CTkFrame(preview, fg_color="transparent")
        nav.pack(side="bottom", fill="x", padx=10, pady=12)

        self.secondary_button(
            nav, "◀", lambda: self.navigate_preview(-1), width=44, height=32
        ).pack(side="left", padx=2)

        self.button(nav, "Fullscreen", self.open_fullscreen, height=32).pack(
            side="left", fill="x", expand=True, padx=4
        )

        self.secondary_button(
            nav, "▶", lambda: self.navigate_preview(1), width=44, height=32
        ).pack(side="right", padx=2)

    # --------------------------------------------------------
    # TAB 03: SETTINGS
    # --------------------------------------------------------

    def _build_settings_tab(self, tab):
        ctk.CTkLabel(
            tab,
            text="Upscaling, Output & Python Settings",
            font=ctk.CTkFont(size=17, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(14, 2))

        ctk.CTkLabel(
            tab,
            text="Configure scale factor, worker threads, output folder, and Python version. Source archives are never modified.",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", padx=14, pady=(0, 10))

        engine_card = self.card(tab, fg_color=BG_CARD_ALT)
        engine_card.pack(fill="x", padx=14, pady=5)

        ctk.CTkLabel(
            engine_card,
            text="Anime4K Engine",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(10, 6))

        model_row = ctk.CTkFrame(engine_card, fg_color="transparent")
        model_row.pack(fill="x", padx=14, pady=4)

        ctk.CTkLabel(
            model_row, text="Model:", width=110, anchor="w", text_color=TEXT_MUTED
        ).pack(side="left")

        ctk.CTkLabel(
            model_row,
            text=ANIME4K_MODEL,
            text_color=WARNING,
            font=ctk.CTkFont(weight="bold"),
        ).pack(side="left")

        scale_row = ctk.CTkFrame(engine_card, fg_color="transparent")
        scale_row.pack(fill="x", padx=14, pady=5)

        ctk.CTkLabel(
            scale_row,
            text="Scale factor:",
            width=110,
            anchor="w",
            text_color=TEXT_MUTED,
        ).pack(side="left")

        self.scale_var = ctk.StringVar(value="4")

        ctk.CTkSegmentedButton(
            scale_row,
            values=["1", "2", "4"],
            variable=self.scale_var,
            fg_color=BG_INPUT,
            selected_color=ACCENT,
            selected_hover_color=ACCENT_HOVER,
            unselected_color=BG_INPUT,
            unselected_hover_color=BG_CARD,
            width=160,
            height=30,
        ).pack(side="left")

        ctk.CTkLabel(
            scale_row,
            text="1x = Pass-through  •  2x = Double  •  4x = Quadruple",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).pack(side="left", padx=12)

        hw_row = ctk.CTkFrame(engine_card, fg_color="transparent")
        hw_row.pack(fill="x", padx=14, pady=(4, 12))

        ctk.CTkLabel(
            hw_row, text="Worker threads:", width=110, anchor="w", text_color=TEXT_MUTED
        ).pack(side="left")

        self.workers_var = ctk.StringVar(value=str(DEFAULT_WORKERS))

        ctk.CTkOptionMenu(
            hw_row,
            values=["1", "2", "3", "4"],
            variable=self.workers_var,
            width=90,
            height=28,
            fg_color=BG_INPUT,
            button_color=ACCENT,
            button_hover_color=ACCENT_HOVER,
        ).pack(side="left")

        ctk.CTkLabel(
            hw_row,
            text=f"Runtime: {ANIME4K_PROCESSOR.upper()}",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).pack(side="left", padx=12)

        output_card = self.card(tab, fg_color=BG_CARD_ALT)
        output_card.pack(fill="x", padx=14, pady=5)

        ctk.CTkLabel(
            output_card,
            text="Output Destination",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(10, 4))

        out_row = ctk.CTkFrame(output_card, fg_color="transparent")
        out_row.pack(fill="x", padx=14, pady=(2, 12))

        self.dest_label = ctk.CTkLabel(
            out_row, text="No output folder selected", text_color=TEXT_MUTED, anchor="w"
        )
        self.dest_label.pack(side="left", fill="x", expand=True, padx=(0, 10))

        self.dest_button = self.button(
            out_row, "Choose Folder", self.select_output, width=125, height=32
        )
        self.dest_button.pack(side="right")

        python_card = self.card(tab, fg_color=BG_CARD_ALT)
        python_card.pack(fill="x", padx=14, pady=5)

        ctk.CTkLabel(
            python_card,
            text="Python Interpreter",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(10, 4))

        py_row = ctk.CTkFrame(python_card, fg_color="transparent")
        py_row.pack(fill="x", padx=14, pady=(2, 12))

        py_ver = (
            f"Python {sys.version_info.major}.{sys.version_info.minor}."
            f"{sys.version_info.micro}"
        )
        self.python_label = ctk.CTkLabel(
            py_row,
            text=f"Active: {py_ver} ({Path(sys.executable).name})",
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self.python_label.pack(side="left", fill="x", expand=True, padx=(0, 10))

        self.python_button = self.secondary_button(
            py_row, "Configure Python", self.configure_python, width=145, height=32
        )
        self.python_button.pack(side="right")

    # --------------------------------------------------------
    # TAB 04: PROGRESS & LOG
    # --------------------------------------------------------

    def _build_progress_tab(self, tab):
        ctk.CTkLabel(
            tab,
            text="Batch Processing & Activity Log",
            font=ctk.CTkFont(size=17, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(14, 2))

        ctk.CTkLabel(
            tab,
            text="Monitor archive rebuild progress, stop cleanly at any point, and inspect detailed logs.",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", padx=14, pady=(0, 10))

        control_card = self.card(tab, fg_color=BG_CARD_ALT)
        control_card.pack(fill="x", padx=14, pady=(0, 10))

        btns = ctk.CTkFrame(control_card, fg_color="transparent")
        btns.pack(fill="x", padx=14, pady=(12, 8))

        self.start_button = self.button(
            btns,
            "START UPSCALING",
            self.start,
            height=38,
            font=ctk.CTkFont(size=13, weight="bold"),
        )
        self.start_button.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.cancel_button = self.button(
            btns,
            "CANCEL",
            self.cancel,
            height=38,
            width=115,
            fg_color=DANGER_BTN,
            hover_color=DANGER_BTN_HOVER,
            state="disabled",
        )
        self.cancel_button.pack(side="right")

        self.progress = ctk.CTkProgressBar(
            control_card, height=12, progress_color=ACCENT, fg_color=BG_INPUT
        )
        self.progress.pack(fill="x", padx=14, pady=(4, 6))
        self.progress.set(0)

        self.status = ctk.CTkLabel(
            control_card,
            text="Ready",
            text_color=TEXT_MUTED,
            anchor="w",
            font=ctk.CTkFont(size=12),
        )
        self.status.pack(fill="x", padx=14, pady=(0, 12))

        log_header = ctk.CTkFrame(tab, fg_color="transparent")
        log_header.pack(fill="x", padx=14, pady=(2, 4))

        ctk.CTkLabel(
            log_header,
            text="Activity Log",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        self.secondary_button(
            log_header, "Clear Log", self.clear_log, width=80, height=26
        ).pack(side="right")

        self.log_box = ctk.CTkTextbox(
            tab,
            height=180,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="Consolas", size=11),
            state="disabled",
        )
        self.log_box.pack(fill="both", expand=True, padx=14, pady=(0, 6))

        ctk.CTkLabel(
            tab,
            text="Safety: Original .ypk archives are never overwritten; partial .tmp files are cleaned up on cancel or error.",
            text_color=WARNING,
            font=ctk.CTkFont(size=11),
        ).pack(anchor="w", padx=14, pady=(0, 10))

    # --------------------------------------------------------
    # SUMMARY BAR SYNC
    # --------------------------------------------------------

    def _refresh_summary(self):
        archive_count = len(self.archive_paths)
        selected_images = sum(1 for var in self.image_vars.values() if var.get())
        total_images = len(self.image_metadata)

        self.summary_archives_label.configure(
            text=f"Archives: {archive_count}",
            text_color=TEXT_PRIMARY if archive_count else TEXT_MUTED,
        )

        self.summary_images_label.configure(
            text=f"Images: {selected_images}/{total_images}",
            text_color=TEXT_PRIMARY if selected_images else TEXT_MUTED,
        )

        self.images_selection_badge.configure(
            text=f"{selected_images} of {total_images} selected"
        )

        if self.output_folder:
            display_out = str(self.output_folder)
            if len(display_out) > 42:
                display_out = "..." + display_out[-39:]

            self.summary_output_label.configure(
                text=f"Output: {display_out}", text_color=TEXT_PRIMARY
            )
        else:
            self.summary_output_label.configure(
                text="Output: Not set", text_color=TEXT_MUTED
            )

    # ========================================================
    # PYTHON VERSION CONFIGURATION
    # ========================================================

    def configure_python(self):
        if self.running or self.scanning:
            messagebox.showwarning(
                "Busy", "Wait for the current scan or batch to finish first."
            )
            return

        current_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        PythonConfigDialog(
            self,
            current_exe=Path(sys.executable),
            current_version=current_ver,
            on_launch=self._apply_and_relaunch_python,
        )

    def _apply_and_relaunch_python(
        self, target_exe: Path, target_version: str, has_anime4k: bool
    ):
        try:
            save_python_path(target_exe)
        except Exception as exc:
            self._log(f"Warning: could not save Python preference: {exc}")

        self._log(
            f"Configured Python {target_version} ({target_exe}, "
            f"pyanime4k={'yes' if has_anime4k else 'no'})."
        )

        prompt = (
            f"Save Python {target_version} as your configured interpreter and relaunch now?\n\n"
            f"Executable:\n{target_exe}\n"
            f"pyanime4k available: {'Yes' if has_anime4k else 'No'}"
        )
        if not messagebox.askyesno("Relaunch with Selected Python", prompt):
            return

        script_path = Path(__file__).resolve()
        try:
            subprocess.Popen([str(target_exe), str(script_path), *sys.argv[1:]])
        except Exception as exc:
            messagebox.showerror(
                "Relaunch Failed",
                f"Could not start {target_exe}:\n\n{exc}",
            )
            return

        self.destroy()

    # ========================================================
    # PREVIEW & FULLSCREEN
    # ========================================================

    def clear_preview(self, message="No image previewed"):
        self.preview_image_label.configure(
            image="", text="Click 'View' on an image\nto inspect it here"
        )
        self.preview_ctk_image = None
        self.preview_items = []
        self.preview_index = 0
        self.preview_info_label.configure(text=message)

    def preview_image(self, path, index, name, fmt, width, height):
        archive_path = str(path)
        target_folder = folder_name(name)

        folder_images = [
            item
            for item in self.image_metadata
            if (item[0][0] == archive_path and folder_name(item[2]) == target_folder)
        ]

        self.preview_items = [
            (Path(item[0][0]), item[0][1], item[2], item[3], item[4], item[5])
            for item in folder_images
        ]

        self.preview_index = next(
            (i for i, item in enumerate(self.preview_items) if item[1] == index), 0
        )

        self.show_preview_index(self.preview_index)

    def show_preview_index(self, index, fullscreen=False):
        if not self.preview_items:
            return

        self.preview_index = index % len(self.preview_items)

        archive, item_index, name, fmt, width, height = self.preview_items[
            self.preview_index
        ]

        try:
            raw = extract_image(archive, item_index)
            if not raw:
                raise ValueError("Could not extract image.")

            with Image.open(BytesIO(raw)) as img:
                img.load()
                image = img.convert("RGBA")

            if fullscreen:
                self.display_fullscreen_image(image, name, fmt, width, height)
            else:
                thumb = image.copy()
                thumb.thumbnail((256, 236))

                preview = ctk.CTkImage(
                    light_image=thumb, dark_image=thumb, size=thumb.size
                )

                self.preview_image_label.configure(image=preview, text="")
                self.preview_ctk_image = preview

            self.preview_info_label.configure(
                text=(
                    f"{Path(name).name}\n"
                    f"{width} × {height}  •  {fmt}\n"
                    f"Image {self.preview_index + 1} of {len(self.preview_items)}"
                ),
                text_color=TEXT_PRIMARY,
            )

        except Exception as exc:
            self._log(f"Preview error: {exc}")

    def navigate_preview(self, direction):
        if self.preview_items:
            self.show_preview_index(
                self.preview_index + direction, fullscreen=bool(self.fullscreen_window)
            )

    def open_fullscreen(self):
        if not self.preview_items:
            messagebox.showinfo("Preview", "Select an image first.")
            return

        if self.fullscreen_window:
            return

        window = ctk.CTkToplevel(self)
        self.fullscreen_window = window

        window.title("YPK Image Viewer")
        window.attributes("-fullscreen", True)
        window.configure(fg_color="#0C0F14")

        window.bind("<Left>", lambda e: self.navigate_preview(-1))
        window.bind("<Right>", lambda e: self.navigate_preview(1))
        window.bind("<Escape>", lambda e: self.close_fullscreen())

        self.fullscreen_info_label = ctk.CTkLabel(
            window, text="", text_color=TEXT_MUTED, font=ctk.CTkFont(size=13)
        )
        self.fullscreen_info_label.pack(pady=(16, 4))

        self.fullscreen_image_label = ctk.CTkLabel(window, text="")
        self.fullscreen_image_label.pack(fill="both", expand=True, padx=70, pady=16)

        controls = ctk.CTkFrame(window, fg_color="transparent")
        controls.pack(fill="x", padx=32, pady=18)

        self.secondary_button(
            controls,
            "◀ Previous",
            lambda: self.navigate_preview(-1),
            width=140,
            height=34,
        ).pack(side="left", padx=10)

        self.secondary_button(
            controls,
            "Close Fullscreen (Esc)",
            self.close_fullscreen,
            width=210,
            height=34,
        ).pack(side="left", expand=True)

        self.secondary_button(
            controls, "Next ▶", lambda: self.navigate_preview(1), width=140, height=34
        ).pack(side="right", padx=10)

        self.show_preview_index(self.preview_index, fullscreen=True)

    def display_fullscreen_image(self, image, name, fmt, width, height):
        if not self.fullscreen_window:
            return

        window = self.fullscreen_window
        window.update_idletasks()

        available = (
            max(200, window.winfo_width() - 160),
            max(200, window.winfo_height() - 190),
        )

        thumb = image.copy()
        thumb.thumbnail(available)

        preview = ctk.CTkImage(light_image=thumb, dark_image=thumb, size=thumb.size)

        if self.fullscreen_image_label:
            self.fullscreen_image_label.configure(image=preview, text="")
        self.fullscreen_image = preview

        if self.fullscreen_info_label:
            self.fullscreen_info_label.configure(
                text=(
                    f"{Path(name).name}  —  {width} × {height} • {fmt}  "
                    f"({self.preview_index + 1} / {len(self.preview_items)})"
                )
            )

    def close_fullscreen(self):
        if self.fullscreen_window:
            self.fullscreen_window.destroy()

        self.fullscreen_window = None
        self.fullscreen_image = None
        self.fullscreen_image_label = None
        self.fullscreen_info_label = None

    # ========================================================
    # ARCHIVES & SCANNING
    # ========================================================

    def select_archives(self):
        files = filedialog.askopenfilenames(
            title="Select YPK archives",
            filetypes=[("YPK archives", "*.ypk"), ("All files", "*.*")],
        )

        if not files:
            return

        self.archive_paths = [Path(p) for p in files]
        self.image_metadata.clear()
        self.image_vars.clear()
        self.active_folder = None

        self.clear_preview()
        self.render_image_list()

        names_preview = ", ".join(p.name for p in self.archive_paths[:3])

        if len(self.archive_paths) > 3:
            names_preview += f" (+{len(self.archive_paths) - 3} more)"

        self.source_label.configure(
            text=f"{len(self.archive_paths)} archive(s): {names_preview}",
            text_color=TEXT_PRIMARY,
        )

        self.image_count_label.configure(
            text="Archive selection updated. Click 'Scan Archive' to load images."
        )

        self._refresh_summary()
        self._log(f"Selected {len(self.archive_paths)} archive(s).")

    def scan_images(self):
        if self.running or self.scanning:
            return

        if not self.archive_paths:
            messagebox.showwarning("Missing files", "Select a YPK archive first.")
            return

        self.cancel_event.clear()

        self.image_metadata.clear()
        self.image_vars.clear()
        self.active_folder = None

        self.clear_preview()
        self.render_image_list()
        self._refresh_summary()

        self.scanning = True

        self.scan_button.configure(state="disabled")
        self.browse_button.configure(state="disabled")
        self.start_button.configure(state="disabled")
        self.quick_start_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")

        self.progress.set(0)
        self.status.configure(text="Scanning archives...")
        self.image_count_label.configure(text="Scanning archives...")

        self._log("Starting archive scan...")

        threading.Thread(
            target=self._scan_worker, args=(list(self.archive_paths),), daemon=True
        ).start()

    def _scan_worker(self, archives):
        try:
            results = []

            for path in archives:
                if self.cancel_event.is_set():
                    raise InterruptedError("Cancelled by user")

                self.events.put(("log", f"Scanning {path.name}..."))

                found = scan_ypk_images(path, self.cancel_event)

                results.append((path, found))

            if self.cancel_event.is_set():
                raise InterruptedError("Cancelled by user")

            self.events.put(("scan_complete", results))

        except InterruptedError:
            self.events.put(("scan_cancelled",))

        except Exception as exc:
            self.events.put(("scan_error", str(exc)))

    # ========================================================
    # IMAGE LIST & FOLDERS
    # ========================================================

    def render_image_list(self):
        if not hasattr(self, "image_list"):
            return

        for child in self.image_list.winfo_children():
            child.destroy()

        groups = defaultdict(list)

        for item in self.image_metadata:
            groups[(item[1], folder_name(item[2]))].append(item)

        if not groups:
            ctk.CTkLabel(
                self.image_list,
                text="No images found. Scan an archive to load its images.",
                text_color=TEXT_MUTED,
            ).pack(anchor="w", padx=12, pady=12)

        elif self.active_folder in groups:
            self.render_folder_details(self.active_folder, groups[self.active_folder])

        else:
            self.active_folder = None
            self.render_folder_grid(groups)

        self.update_selected_count()

    def render_folder_grid(self, groups):
        cols = 3

        grid = ctk.CTkFrame(self.image_list, fg_color="transparent")
        grid.pack(fill="x", padx=6, pady=6)

        for col in range(cols):
            grid.grid_columnconfigure(col, weight=1, uniform="folder")

        for idx, key in enumerate(sorted(groups)):
            archive, folder = key
            images = groups[key]

            total = len(images)
            selected = sum(self.image_vars[item[0]].get() for item in images)

            tile = self.card(grid, fg_color=BG_CARD)
            tile.grid(row=idx // cols, column=idx % cols, sticky="nsew", padx=5, pady=5)

            top = ctk.CTkFrame(tile, fg_color="transparent")
            top.pack(fill="x", padx=8, pady=(8, 2))

            var = ctk.BooleanVar(value=(total > 0 and selected == total))

            ctk.CTkCheckBox(
                top,
                text="",
                width=20,
                variable=var,
                command=lambda items=images, v=var: self.set_folder_images(
                    items, v.get()
                ),
            ).pack(side="left")

            ctk.CTkLabel(
                top,
                text=f"{total} file{'s' if total != 1 else ''}",
                text_color=TEXT_MUTED,
                font=ctk.CTkFont(size=11),
            ).pack(side="right")

            ctk.CTkButton(
                tile,
                text="",
                command=lambda g=key: self.open_folder(g),
                image=self.folder_icon_closed,
                fg_color="transparent",
                hover_color=BG_CARD_ALT,
                height=50,
            ).pack(pady=(2, 4))

            display = (
                PurePosixPath(folder).name if folder != "(Root folder)" else folder
            )

            ctk.CTkLabel(
                tile,
                text=display,
                font=ctk.CTkFont(size=12, weight="bold"),
                text_color=TEXT_PRIMARY,
                wraplength=165,
            ).pack(padx=6)

            ctk.CTkLabel(
                tile,
                text=f"{selected}/{total} selected • {archive}",
                text_color=TEXT_MUTED,
                font=ctk.CTkFont(size=11),
                wraplength=175,
            ).pack(padx=6, pady=(2, 10))

    def render_folder_details(self, key, images):
        archive, folder = key

        selected = sum(self.image_vars[item[0]].get() for item in images)

        nav = self.card(self.image_list, fg_color=BG_CARD)
        nav.pack(fill="x", padx=6, pady=(6, 8))

        self.secondary_button(
            nav, "← All Folders", self.close_folder, width=115, height=30
        ).pack(side="left", padx=8, pady=8)

        ctk.CTkLabel(
            nav,
            text=f"{folder}  ({archive})",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left", padx=6)

        var = ctk.BooleanVar(value=(len(images) > 0 and selected == len(images)))

        ctk.CTkCheckBox(
            nav,
            text=f"Select all ({selected}/{len(images)})",
            variable=var,
            command=lambda items=images, v=var: self.set_folder_images(items, v.get()),
        ).pack(side="right", padx=12)

        for item_key, _, name, fmt, width, height in images:
            archive_path, index = item_key

            row = ctk.CTkFrame(
                self.image_list,
                fg_color=BG_CARD,
                corner_radius=7,
                border_width=1,
                border_color=BORDER_SUBTLE,
            )
            row.pack(fill="x", padx=6, pady=2)

            ctk.CTkCheckBox(
                row,
                text=PurePosixPath(name).name,
                variable=self.image_vars[item_key],
                command=self.update_selected_count,
            ).pack(side="left", padx=10, pady=6)

            self.secondary_button(
                row,
                "View",
                lambda p=Path(
                    archive_path
                ), i=index, n=name, f=fmt, w=width, h=height: self.preview_image(
                    p, i, n, f, w, h
                ),
                width=58,
                height=26,
            ).pack(side="right", padx=8, pady=6)

            ctk.CTkLabel(
                row,
                text=f"{fmt} • {width}×{height}",
                text_color=TEXT_MUTED,
                font=ctk.CTkFont(size=11),
            ).pack(side="right", padx=6)

    def open_folder(self, key):
        self.active_folder = key
        self.render_image_list()

    def close_folder(self):
        self.active_folder = None
        self.render_image_list()

    def set_folder_images(self, images, selected):
        for item in images:
            self.image_vars[item[0]].set(selected)

        self.render_image_list()

    def update_selected_count(self):
        total = len(self.image_metadata)

        selected = sum(var.get() for var in self.image_vars.values())

        folders = {
            (item[1], folder_name(item[2]))
            for item in self.image_metadata
            if self.image_vars[item[0]].get()
        }

        self.image_count_label.configure(
            text=(
                f"{selected}/{total} images selected "
                f"across {len(folders)} folder(s)"
            )
        )

        self._refresh_summary()

    def set_visible_images(self, selected):
        for item in self.image_metadata:
            self.image_vars[item[0]].set(selected)

        self.render_image_list()

    # ========================================================
    # OUTPUT & PROCESSING
    # ========================================================

    def select_output(self):
        folder = filedialog.askdirectory(title="Choose output folder")

        if folder:
            self.output_folder = Path(folder)

            self.dest_label.configure(
                text=str(self.output_folder), text_color=TEXT_PRIMARY
            )

            self._refresh_summary()
            self._log(f"Output folder: {folder}")

    def start(self):
        if self.running or self.scanning:
            return

        if not self.archive_paths:
            messagebox.showwarning("Missing files", "Select a YPK archive first.")
            return

        if not self.output_folder:
            messagebox.showwarning("Missing folder", "Choose an output folder first.")
            return

        scale = int(self.scale_var.get())

        if scale != 1 and not HAS_ANIME4K:
            messagebox.showerror(
                "Missing dependency",
                "pyanime4k is not installed in this Python environment.",
            )
            return

        selected = {}

        for (archive, index), var in self.image_vars.items():
            if var.get():
                selected.setdefault(archive, set()).add(index)

        if not selected:
            messagebox.showwarning(
                "No images selected", "Select images to upscale first."
            )
            return

        output_targets = set()

        for archive in self.archive_paths:
            target = self.output_folder / archive.name

            resolved_target = target.resolve()

            if resolved_target == archive.resolve():
                messagebox.showerror(
                    "Unsafe output path",
                    "Output path would overwrite a source archive.",
                )
                return

            if resolved_target in output_targets:
                messagebox.showerror(
                    "Output filename collision",
                    (
                        "Two selected archives would produce the same "
                        f"output filename:\n\n{target.name}\n\n"
                        "Use a different output folder or rename the "
                        "source archives."
                    ),
                )
                return

            output_targets.add(resolved_target)

            if target.exists():
                if not messagebox.askyesno(
                    "Output already exists",
                    (f"{target.name} already exists.\n\nReplace this output file?"),
                ):
                    return

        self.cancel_event.clear()
        self.running = True

        self.set_controls(False)

        self.progress.set(0)
        self.status.configure(text="Starting Anime4K...")

        self.engine_badge.configure(
            text="● ANIME4K ACTIVE" if scale != 1 else "● PASS-THROUGH",
            text_color=SUCCESS,
        )

        self.tabs.set("04  Progress & Log")

        workers = max(
            1, min(int(self.workers_var.get()), MAX_WORKERS, os.cpu_count() or 2)
        )

        cfg = {"scale": scale, "workers": workers}

        self._log(f"Starting batch: scale {scale}x, {workers} worker thread(s).")

        threading.Thread(
            target=self._worker,
            args=(list(self.archive_paths), self.output_folder, cfg, selected),
            daemon=True,
        ).start()

    def set_controls(self, enabled):
        state = "normal" if enabled else "disabled"

        for button in (
            self.start_button,
            self.quick_start_button,
            self.browse_button,
            self.scan_button,
            self.dest_button,
            self.python_button,
        ):
            button.configure(state=state)

        self.cancel_button.configure(state="disabled" if enabled else "normal")

    def cancel(self):
        if not self.running and not self.scanning:
            return

        self.cancel_event.set()
        self.cancel_button.configure(state="disabled")

        self.status.configure(text="Cancellation requested...")
        self._log("Cancellation requested.")

    def _worker(self, archives, output_folder, cfg, selected):
        succeeded = 0
        failed = 0
        started = time.monotonic()

        upscaler = Anime4KUpscaler(cfg["scale"])

        self.events.put(
            (
                "log",
                (
                    f"Processing configuration: {cfg['scale']}x, "
                    f"{ANIME4K_MODEL}, {ANIME4K_PROCESSOR}, "
                    f"{cfg['workers']} worker(s)"
                ),
            )
        )

        for index, archive in enumerate(archives, 1):
            if self.cancel_event.is_set():
                break

            try:
                destination = output_folder / archive.name

                self.events.put(("log", f"Processing {archive.name}..."))

                records, upscaled, skipped = rebuild_ypk(
                    archive,
                    destination,
                    self.log_from_worker,
                    self.cancel_event,
                    upscaler,
                    selected.get(str(archive), set()),
                    workers=cfg["workers"],
                )

                succeeded += 1

                self.events.put(
                    (
                        "log",
                        (
                            f"Saved {destination.name}: "
                            f"{records} records, "
                            f"{upscaled} upscaled, "
                            f"{skipped} skipped."
                        ),
                    )
                )

            except InterruptedError:
                self.events.put(("log", f"Cancelled: {archive.name}"))
                break

            except Exception as exc:
                failed += 1

                self.events.put(("log", f"ERROR {archive.name}: {exc}"))

            elapsed = max(0.001, time.monotonic() - started)

            remaining = (len(archives) - index) / (index / elapsed)

            self.events.put(
                ("progress", index / len(archives), index, len(archives), remaining)
            )

        self.events.put(("finished", succeeded, failed, self.cancel_event.is_set()))

    def log_from_worker(self, message):
        self.events.put(("log", message))

    # ========================================================
    # EVENT LOOP & LOGGING
    # ========================================================

    def _poll_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]

                if kind == "log":
                    self._log(event[1])

                elif kind == "scan_complete":
                    self.scanning = False

                    self.set_controls(True)

                    total = 0

                    for archive, found in event[1]:
                        self._log(f"{archive.name}: found {len(found)} images.")

                        total += len(found)

                        for index, name, fmt, width, height in found:
                            key = (str(archive), index)

                            self.image_metadata.append(
                                (key, archive.name, name, fmt, width, height)
                            )

                            self.image_vars[key] = ctk.BooleanVar(value=False)

                    self.render_image_list()

                    self.status.configure(text=f"Scan complete • {total} images")

                    self.image_count_label.configure(
                        text=(
                            f"Found {total} images across "
                            f"{len(event[1])} archive(s)."
                        )
                    )

                    self._refresh_summary()
                    self._log(f"Scan complete: {total} images found.")

                    self.tabs.set("02  Images")

                elif kind == "scan_cancelled":
                    self.scanning = False

                    self.set_controls(True)

                    self.status.configure(text="Scan cancelled")
                    self.image_count_label.configure(
                        text="Scan cancelled. You can scan again."
                    )

                    self._log("Archive scan cancelled.")

                elif kind == "scan_error":
                    self.scanning = False

                    self.set_controls(True)

                    self.status.configure(text="Scan failed")

                    self._log(f"SCAN ERROR: {event[1]}")

                    messagebox.showerror("Scan failed", event[1])

                elif kind == "progress":
                    _, fraction, current, total, remaining = event

                    self.progress.set(fraction)

                    self.status.configure(
                        text=(
                            f"Processed {current}/{total} archives • "
                            f"{format_eta(remaining)}"
                        )
                    )

                elif kind == "finished":
                    _, succeeded, failed, cancelled = event

                    self.running = False
                    self.set_controls(True)

                    self.engine_badge.configure(
                        text=(
                            "● ANIME4K READY" if HAS_ANIME4K else "● ANIME4K MISSING"
                        ),
                        text_color=(SUCCESS if HAS_ANIME4K else DANGER),
                    )

                    if cancelled:
                        self.status.configure(text="Cancelled")
                        self._log(
                            "Processing stopped. Completed output files were kept."
                        )

                    else:
                        self.status.configure(
                            text=(
                                f"Finished — {succeeded} successful, "
                                f"{failed} failed"
                            )
                        )

                        self.progress.set(1)

                        messagebox.showinfo(
                            "Processing complete",
                            (
                                f"Successful: {succeeded}\n"
                                f"Failed: {failed}\n\n"
                                f"Output folder:\n{self.output_folder}"
                            ),
                        )

        except queue.Empty:
            pass

        self.after(100, self._poll_events)

    def _log(self, message):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", message + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def clear_log(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")


# ============================================================
# APPLICATION ENTRY POINT
# ============================================================

if __name__ == "__main__":
    app = YPKUpscalerApp()
    app.mainloop()
