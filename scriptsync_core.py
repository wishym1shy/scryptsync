"""
ScryptSync - core engine
=========================
By wishym1shy  (https://github.com/wishym1shy)

Takes a clip + the writer's script and produces an SRT whose text is the
writer's script (exactly as written) and whose timing comes from the audio.

How it works
------------
1. Listen: a speech model (faster-whisper) transcribes the clip with a
   timestamp for every spoken word. Its spelling does not matter.
2. Match: the script words are aligned to the spoken words (global sequence
   alignment, tolerant of mis-hearings, ad-libs and skipped words).
3. Time: every script word inherits the timestamp of the spoken word it was
   matched to. Words that were never heard get an interpolated time and are
   flagged.
4. Cue: the script's own line breaks become subtitle cues (split further only
   if too long). Doubtful cues are reported in a review file.

Only the standard library is needed for steps 2-4, so the logic can be tested
without any speech model installed.
"""
from __future__ import annotations

import bisect
import difflib
import hashlib
import importlib.util
import json
import logging
import logging.handlers
import math
import os
import platform
import re
import unicodedata
import shutil
import statistics
import subprocess
import sys
import time
import threading
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

APP_NAME = "ScryptSync"
APP_AUTHOR = "wishym1shy"
APP_URL = "https://github.com/wishym1shy/scryptsync"
APP_VERSION = "0.2.4"
# Python versions the app can be installed on: the speech engine's dependencies have ready-made
# packages for these. Python 3.15 is left out until onnxruntime ships for it (CI's "installable"
# check says when). run_windows.bat and run_mac.command list the same range; tests/test_core.py checks.
PYTHON_MIN = (3, 9)
PYTHON_MAX = (3, 14)

log = logging.getLogger("scriptsync")


# --------------------------------------------------------------------------
# Logging (for debugging; stays on this computer)
# --------------------------------------------------------------------------
# The log never holds script text or subtitles, and folder paths are replaced by placeholders
# (<home>, <clip folder>, ...) so a log can be pasted into a public GitHub issue as it is.
_private: dict = {}
_private_lock = threading.Lock()
LOG_MAX_BYTES = 1_000_000
LOG_BACKUPS = 4
LOG_NAME = "scryptsync.log"


DATA_FOLDER = "ScryptSync"
OLD_DATA_FOLDERS = ("ScryptSink", "ScriptSync")   # the app's earlier names, newest first


def data_folder(base: str) -> str:
    """<base>/ScryptSync, moving the folder of an earlier name (ScryptSink, or ScriptSync before that)
    there the first time, so settings, saved transcripts and logs survive the renames."""
    new = os.path.join(base, DATA_FOLDER)
    if os.path.exists(new):
        return new
    for name in OLD_DATA_FOLDERS:
        old = os.path.join(base, name)
        if os.path.isdir(old):
            try:
                os.rename(old, new)
            except OSError:
                return old                  # couldn't move it (in use?): keep using the old one
            break
    return new


def app_data_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".cache")
    return data_folder(base)


def log_dir() -> str:
    return os.path.join(app_data_dir(), "logs")


def review_dir() -> str:
    """Review sheets (<name>.review.txt): kept in the app's own folder, never beside the clip."""
    return os.path.join(app_data_dir(), "reviews")


def working_dir() -> str:
    """The working .srt (and word timings) of each sync, until the user saves a copy where they want it."""
    return os.path.join(app_data_dir(), "cache", "subtitles")


def log_path() -> str:
    return os.path.join(log_dir(), LOG_NAME)


def register_private_path(path: Optional[str], label: str):
    """Hide this folder (and everything in it) behind `label` in the log."""
    if not path:
        return
    d = os.path.abspath(path)
    if len(d) < 4:                                  # never register a drive root like C:/
        return
    with _private_lock:
        _private[d] = label


def scrub(text: str) -> str:
    """Replace private folder paths in text: registered folders first (longest first), then home."""
    with _private_lock:
        items = sorted(_private.items(), key=lambda kv: -len(kv[0]))
    home = os.path.expanduser("~")
    if len(home) > 3:
        items.append((home, "<home>"))
    for path, label in items:
        for variant in {path, path.replace("\\", "/")}:
            text = re.sub(re.escape(variant), lambda _m: label, text,
                          flags=re.IGNORECASE if os.name == "nt" else 0)
    return text


class _ScrubFormatter(logging.Formatter):
    def format(self, record):
        return scrub(super().format(record))


def setup_logging(directory: Optional[str] = None, console: bool = False) -> Optional[str]:
    """Send this program's log to a rotating file (about 5 x 1 MB at most). Safe to call twice;
    returns the log file's path, or None if it can't be written (the app then runs without one)."""
    lg = logging.getLogger("scriptsync")
    lg.setLevel(logging.DEBUG)
    lg.propagate = False
    for h in list(lg.handlers):
        lg.removeHandler(h)
        h.close()
    fmt = _ScrubFormatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    if console:
        ch = logging.StreamHandler()
        ch.setFormatter(fmt)
        ch.setLevel(logging.INFO)
        lg.addHandler(ch)
    d = directory or log_dir()
    path = os.path.join(d, LOG_NAME)
    try:
        os.makedirs(d, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
                                                  encoding="utf-8", delay=True)
    except OSError:
        lg.addHandler(logging.NullHandler())
        return None
    fh.setFormatter(fmt)
    lg.addHandler(fh)
    return path


def _pkg_version(name: str) -> str:
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:
        return "not installed"


def system_info() -> dict:
    """What we'd ask a user first when debugging. Cheap: imports no speech libraries."""
    ff = find_ffmpeg()
    return {
        "app": f"{APP_NAME} {APP_VERSION}",
        "python": platform.python_version() + (" (64-bit)" if sys.maxsize > 2 ** 32 else " (32-bit)"),
        "os": platform.platform(),
        "faster-whisper": _pkg_version("faster-whisper"),
        "ctranslate2": _pkg_version("ctranslate2"),
        "numpy": _pkg_version("numpy"),
        "ffmpeg": ("system" if ff and ff == shutil.which("ffmpeg") else "bundled (imageio-ffmpeg)") if ff
        else "NOT FOUND",
        "gpu": _gpu_name(),
        "gpu this session": f"NOT USABLE: {_gpu_problem}" if _gpu_problem else "no problem so far",
    }


_gpu_name_cache: list = []


def _gpu_name() -> str:
    """The NVIDIA card and driver, from nvidia-smi (installed with the driver). Cached; a few ms."""
    if not _gpu_name_cache:
        name = "none found (no nvidia-smi)"
        exe = shutil.which("nvidia-smi")
        if exe:
            kw = {"creationflags": 0x08000000} if os.name == "nt" else {}
            try:
                p = subprocess.run([exe, "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"],
                                   capture_output=True, text=True, timeout=3, **kw)
                name = p.stdout.strip().replace("\n", "; ") or f"nvidia-smi failed: {p.stderr.strip()[:100]}"
            except (OSError, subprocess.SubprocessError) as e:
                name = f"nvidia-smi failed: {e}"
        _gpu_name_cache.append(name)
    return _gpu_name_cache[0]


def log_tail(lines: int = 80) -> str:
    try:
        with open(log_path(), encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return "(no log yet)"


def diagnostics() -> str:
    """Text for a bug report: system info plus the end of the log (already scrubbed)."""
    info = "\n".join(f"{k}: {v}" for k, v in system_info().items())
    return scrub(f"{info}\n\n--- last lines of the log ---\n{log_tail()}")


def _short_settings(s) -> str:
    return (f"model={s.model} language={s.language} device={s.device} max_chars={s.max_chars} "
            f"max_words={s.max_words} fps={s.fps:g} cache={'on' if s.use_cache else 'off'} "
            f"custom_model_folder={'yes' if s.model_dir.strip() else 'no'}")


VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".mxf", ".mp3", ".wav", ".m4a"}
SCRIPT_EXTS = [".docx", ".txt", ".md", ".srt"]  # order = preference when auto-matching


# --------------------------------------------------------------------------
# Data types
# --------------------------------------------------------------------------
@dataclass
class AsrWord:
    text: str
    start: float
    end: float
    prob: float = 1.0


@dataclass
class Settings:
    # speech model
    model: str = "small"
    language: str = "auto"          # "auto" or a Whisper language code (en, tl, es ...)
    device: str = "auto"            # auto / cpu / cuda
    model_dir: str = ""             # where speech models are downloaded/kept ("" = the usual shared cache)
    prime_vocab: bool = True        # hint names/brands from the script to the model
    use_cache: bool = True          # reuse a clip's transcript if nothing changed
    # script reading
    ignore_brackets: bool = True    # drop [stage directions]
    strip_speaker_labels: bool = False   # drop "Name:" at line start
    strip_footnotes: bool = True    # drop footnote markers (superscript ¹ ² ³ ᵃ ᵇ) from the subtitles
    keep_script_lines: bool = True  # one cue per script line (split only if too long)
    # cue shape
    max_chars: int = 40             # max characters in one cue
    max_words: int = 0              # max words in one cue (0 = no limit; short-form video often wants 2-4)
    max_cue_seconds: float = 5.0    # split cues that stay on screen longer than this
    min_cue_seconds: float = 0.8    # never flash a cue shorter than this (if room)
    bridge_gap: float = 0.4         # keep a cue up through pauses shorter than this
    tail_hold: float = 0.12         # linger after the last word
    lead_in: float = 0.0            # show cue this much earlier than the first word
    min_gap: float = 0.1            # a gap shorter than this between cues is closed (it reads as a blink)
    min_show_seconds: float = 0.3   # even in fast continuous speech, a cue stays up at least this long
                                    # (a shorter one flashes: the subtitle seems to vanish and come back)
    fps: float = 30.0               # frame rate for clips that have none (audio files) or when not matching clips
    match_clip_fps: bool = True     # snap to each clip's own frame rate (read from the video) when it has one
    premiere_zero_fix: bool = False  # Premiere quirk: it drops a cue that starts at 00:00:00,000 (off unless
                                     # the user edits in Premiere: other editors show a cue at 0 just fine)
    include_unheard: bool = False   # keep cues for text that was never heard (timing = guess)
    export_words: bool = False      # also write <output>.words.json and <output>.words.srt (one word per cue)
    fix_early_starts: bool = True   # after a pause, start a line where the voice starts, not where the
                                    # speech model put its first word (it pulls it back into the pause)
    snap_to_cuts: bool = True       # move a subtitle change that is a few frames off a video cut onto the cut
    cut_snap_frames: int = 8        # ... when it is at most this many frames away


@dataclass
class Wd:
    """One word of the script."""
    text: str
    toks: list
    line: int
    start: Optional[float] = None
    end: Optional[float] = None
    conf: float = 0.0
    anchored: bool = False
    heard_as: str = ""
    tok_kinds: list = field(default_factory=list)


@dataclass
class Cue:
    index: int
    start: float
    end: float
    text: str
    conf: float
    level: str                      # ok / check / bad
    notes: list
    line_no: int
    words: int = 0
    speech_start: float = 0.0       # when its first word is said (start/end are when it's on screen)
    speech_end: float = 0.0         # when its last word ends


@dataclass
class Job:
    video: str
    script_path: Optional[str] = None
    script_text: Optional[str] = None
    out_dir: Optional[str] = None       # where the .srt goes; None = the working folder (see working_dir())
    line_breaks: Optional[str] = None   # the same script re-cut by the user / an outside tool: one cue per line
    fps: Optional[float] = None         # this clip's frame rate: None = automatic, 0 = don't snap

    def label(self):
        return os.path.basename(self.video)


@dataclass
class SyncResult:
    cues: list
    skipped: list                   # (line text, why)
    off_script: list                # (start, end, text)
    warnings: list
    match_pct: float
    n_ok: int
    n_check: int
    n_bad: int
    duration: float
    srt_path: str = ""
    report_path: str = ""
    srt_text: str = ""
    report_text: str = ""
    error: str = ""
    words: list = field(default_factory=list)      # list[Wd]: every script word with its time
    layout: list = field(default_factory=list)     # every cue's text in script order, incl. never-heard ones
    words_json_path: str = ""
    words_srt_path: str = ""
    fps: float = 0.0                               # frame rate the cue times were snapped to (0 = none)
    fps_source: str = ""                           # where that frame rate came from
    settings: Optional["Settings"] = None          # the settings these cues were built with
    meta: dict = field(default_factory=dict)       # clip/script details for the report and file names
    cuts: list = field(default_factory=list)       # times (s) of the cuts found in the video
    cut_stats: dict = field(default_factory=dict)  # {"snapped": n, "near": [cue indexes left near a cut]}


class Cancelled(Exception):
    pass


class SyncError(Exception):
    """A problem the user can fix. Shown as-is, followed by its code (see ERROR_CODES and the README's
    Troubleshooting), so a user's report says exactly what happened."""

    def __init__(self, message: str, code: str = "SS-900"):
        super().__init__(message)
        self.code = code

    def __str__(self):
        return f"{self.args[0]} [{self.code}]"


# Every code a user can see, for the README's troubleshooting table and bug reports.
ERROR_CODES = {
    "SS-101": "The Word file couldn't be opened",
    "SS-102": "Your own line breaks are empty",
    "SS-103": "Your own line breaks don't match the script's words",
    "SS-104": "The script file can't be found",
    "SS-105": "No script was given for the clip",
    "SS-106": "The script is empty after cleaning",
    "SS-201": "The clip can't be found",
    "SS-202": "The clip's audio couldn't be read",
    "SS-203": "No speech was detected in the clip",
    "SS-301": "The speech engine isn't installed",
    "SS-302": "Windows blocked the speech engine (Smart App Control)",
    "SS-303": "numpy isn't installed",
    "SS-304": "ffmpeg wasn't found",
    "SS-305": "The speech model folder can't be used",
    "SS-306": "The speech model couldn't be downloaded",
    "SS-401": "Warning: the NVIDIA graphics card couldn't be used, so listening ran on the CPU (slower)",
    "SS-402": "Warning: listening took longer than the clip itself",
    "SS-403": "Warning: couldn't look for cuts in the video",
    "SS-404": "Warning: less than 40% of the script was found in the audio",
    "SS-501": "The subtitle files couldn't be saved",
    "SS-900": "Unexpected error (a bug): please report it with the diagnostic info",
}


# --------------------------------------------------------------------------
# Script reading
# --------------------------------------------------------------------------
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_SRT_TIME = re.compile(r"\d{1,2}:\d\d:\d\d[,.]\d{1,3}\s*-->\s*\d{1,2}:\d\d:\d\d[,.]\d{1,3}")


def _read_text_file(path: str) -> str:
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _read_docx(path: str) -> str:
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml")
    except (KeyError, zipfile.BadZipFile) as e:
        raise SyncError(f"Couldn't open the Word file '{os.path.basename(path)}' ({e}).", "SS-101")
    root = ET.fromstring(xml)
    lines = []
    for p in root.iter(_W + "p"):
        buf = []
        for r in p.iter(_W + "r"):
            # Text formatted as superscript (a footnote marker typed as "1" and raised) becomes real
            # superscript characters, so it stays apart from the word ("works¹", not "works1").
            va = r.find(f"{_W}rPr/{_W}vertAlign")
            sup = va is not None and va.get(_W + "val") == "superscript"
            for el in r:
                if el.tag == _W + "t" and el.text:
                    buf.append(el.text.translate(_TO_SUPER) if sup else el.text)
                elif el.tag == _W + "tab":
                    buf.append(" ")
                elif el.tag in (_W + "br", _W + "cr"):
                    buf.append("\n")
        lines.append("".join(buf))
    return "\n".join(lines)


def _srt_to_lines(text: str) -> str:
    """Use the text of each SRT cue as one script line; ignore its timing."""
    out = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n")):
        rows = [r for r in block.strip().split("\n") if r.strip()]
        if not rows:
            continue
        if rows and re.fullmatch(r"\d+", rows[0].strip()):
            rows = rows[1:]
        if rows and _SRT_TIME.search(rows[0]):
            rows = rows[1:]
        if rows:
            out.append(" ".join(r.strip() for r in rows))
    return "\n".join(out)


def read_script_file(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".docx":
        text = _read_docx(path)
    else:
        text = _read_text_file(path)
    if ext == ".srt" or _SRT_TIME.search(text):
        text = _srt_to_lines(text)
    return text


_ZW = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)
_LABEL = re.compile(r"^\s*[A-Z][\w.'\-]*(?:\s[A-Z][\w.'\-]*)?\s*:\s+")


def _superscripts() -> str:
    """Superscript digits and letters (¹ ² ³ ⁴ ᵃ ᵇ ᴬ ⁿ ...), the marks writers put after a word for a
    footnote or source. Not ª º (Spanish ordinals: 1ª) or ™ (two letters)."""
    out = []
    for cp in list(range(0x00A0, 0x0300)) + list(range(0x1D00, 0x2100)) + list(range(0xA690, 0xAB70)):
        ch = chr(cp)
        d = unicodedata.decomposition(ch)
        if d.startswith("<super> ") and len(d.split()) == 2 and ch not in "ªº":
            if unicodedata.normalize("NFKC", ch).isalnum():
                out.append(ch)
    return "".join(out)


_SUPERSCRIPTS = _superscripts()
_SUPER_RUN = re.compile("[" + re.escape(_SUPERSCRIPTS) + "]+")
_TO_SUPER = {}                      # "1" -> "¹", "a" -> "ᵃ" (for text a Word file formats as superscript)
for _ch in _SUPERSCRIPTS:
    _TO_SUPER.setdefault(ord(unicodedata.normalize("NFKC", _ch)), _ch)
_UNIT_BEFORE = re.compile(r"\d\s?(?:mm|cm|m|km|in|ft|yd|mi)$", re.I)


def strip_footnotes(line: str) -> str:
    """Drop footnote markers ("costs $4.99¹", "studies show²ᵃ") from a script line. Kept: ordinals
    (1ˢᵗ, 2ⁿᵈ) and squared/cubed units (50 m², 3 ft³), which are part of what's said."""
    def keep_or_drop(m):
        plain = unicodedata.normalize("NFKC", m.group(0)).lower()
        before = line[:m.start()]
        if plain in ("st", "nd", "rd", "th") and before[-1:].isdigit():
            return m.group(0)
        if plain in ("2", "3") and _UNIT_BEFORE.search(before):
            return m.group(0)
        return ""
    return _SUPER_RUN.sub(keep_or_drop, line)


def parse_script(text: str, s: Settings) -> list:
    """Raw script text -> list of cleaned lines (strings)."""
    text = text.translate(_ZW).replace("\u00a0", " ").replace("\r\n", "\n").replace("\r", "\n")
    if _SRT_TIME.search(text):
        text = _srt_to_lines(text)
    lines = []
    for ln in text.split("\n"):
        if s.ignore_brackets:
            ln = re.sub(r"\[[^\]]*\]", " ", ln)
        if s.strip_speaker_labels:
            ln = _LABEL.sub("", ln)
        if s.strip_footnotes:
            ln = strip_footnotes(ln)
        ln = re.sub(r"\s+", " ", ln).strip()
        if ln and re.search(r"\w", ln):
            lines.append(ln)
    if not s.keep_script_lines and lines:
        lines = [" ".join(lines)]
    return lines


# --------------------------------------------------------------------------
# Tokenising for matching (spelling-insensitive; numbers spoken out)
# --------------------------------------------------------------------------
_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
         "fourteen fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
_SEP = re.compile(r"[\u2014\u2013/\u2026]+|\.{2,}")
_PIECE = re.compile(r"\d+(?:\.\d+)?|[^\W\d_]+|[$%]")
FILLERS = {"um", "uh", "uhm", "umm", "hmm", "mm", "mmm", "ah", "er", "erm", "huh"}


def _int_words(n: int) -> list:
    if n < 20:
        return [_ONES[n]]
    if n < 100:
        return [_TENS[n // 10]] + ([_ONES[n % 10]] if n % 10 else [])
    if n < 1000:
        return [_ONES[n // 100], "hundred"] + (_int_words(n % 100) if n % 100 else [])
    for div, name in ((10 ** 9, "billion"), (10 ** 6, "million"), (10 ** 3, "thousand")):
        if n >= div:
            return _int_words(n // div) + [name] + (_int_words(n % div) if n % div else [])
    return [str(n)]


def _number_words(num: str) -> list:
    if "." in num:
        a, b = num.split(".", 1)
        return _number_words(a) + ["point"] + [_ONES[int(d)] for d in b]
    n = int(num)
    return _int_words(n) if n < 10 ** 15 else [num]


def _not_spoken(ch: str) -> bool:
    """Footnote markers and the like (superscript ¹²³, subscript, circled digits). Python counts them as
    digits (isdigit) but int() can't read them, and nobody says them out loud. A script with "¹$4.99"
    crashed the sync."""
    return ch.isdigit() and not ch.isdecimal()


def tokens_for(word: str) -> list:
    w = "".join(ch for ch in word if not _not_spoken(ch))
    w = w.lower().replace("\u2019", "'").replace("\u2018", "'")
    w = re.sub(r"(?<=\d),(?=\d)", "", w)
    w = re.sub(r"(?<=\d)-(?=\d)", "/", w)
    out = []
    for part in (p for p in _SEP.split(w) if p):
        part = part.replace("'", "").replace("-", "")
        pieces = _PIECE.findall(part)
        i = 0
        while i < len(pieces):
            p = pieces[i]
            if p[0].isdecimal():
                out.extend(_number_words(p))
                if i > 0 and pieces[i - 1] == "$":
                    out.append("dollars")
                if i + 1 < len(pieces) and pieces[i + 1] == "%":
                    out.append("percent")
                    i += 1
                elif i + 1 < len(pieces) and pieces[i + 1] == "k":
                    out.append("thousand")
                    i += 1
            elif p in "$%":
                pass
            else:
                out.append(p)
            i += 1
    return out


# --------------------------------------------------------------------------
# Alignment
# --------------------------------------------------------------------------
_ratio_cache: dict = {}


def _ratio(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if abs(len(a) - len(b)) > max(3, 0.5 * max(len(a), len(b))):
        return 0.0
    key = (a, b)
    r = _ratio_cache.get(key)
    if r is None:
        r = difflib.SequenceMatcher(None, a, b).ratio()
        if len(_ratio_cache) > 200_000:
            _ratio_cache.clear()
        _ratio_cache[key] = r
    return r


def _pair(a: str, b: str):
    """-> (score, kind) for aligning script token a with spoken token b."""
    if a == b:
        return 3.0, "exact"
    r = _ratio(a, b)
    if r >= 0.75:
        return 2.0 * r, "fuzzy"        # 1.5 .. 2.0
    if r >= 0.5:
        return -0.5, "sub"             # looks a bit like it: treat as a mis-hearing
    return -2.5, "sub"                 # unrelated: worse than two gaps, so never paired by choice


_GAP = -1.0
_MAX_CELLS = 4_000_000


def _nw(S, A, i0, i1, j0, j1, match, kind):
    n, m = i1 - i0, j1 - j0
    if n == 0 or m == 0 or n * m > _MAX_CELLS:
        return
    H = [[0.0] * (m + 1) for _ in range(n + 1)]
    P = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        H[i][0] = i * _GAP
        P[i][0] = 1
    for j in range(1, m + 1):
        H[0][j] = j * _GAP
        P[0][j] = 2
    for i in range(1, n + 1):
        si = S[i0 + i - 1]
        Hi, Hp, Pi = H[i], H[i - 1], P[i]
        for j in range(1, m + 1):
            sc, _k = _pair(si, A[j0 + j - 1])
            d = Hp[j - 1] + sc
            u = Hp[j] + _GAP
            l = Hi[j - 1] + _GAP
            if d >= u and d >= l:
                Hi[j], Pi[j] = d, 0
            elif u >= l:
                Hi[j], Pi[j] = u, 1
            else:
                Hi[j], Pi[j] = l, 2
    i, j = n, m
    while i > 0 or j > 0:
        mv = P[i][j]
        if i > 0 and j > 0 and mv == 0:
            _sc, k = _pair(S[i0 + i - 1], A[j0 + j - 1])
            match[i0 + i - 1] = j0 + j - 1
            kind[i0 + i - 1] = k
            i -= 1
            j -= 1
        elif i > 0 and (mv == 1 or j == 0):
            i -= 1
        else:
            j -= 1


def align_tokens(S: list, A: list):
    """Global alignment of script tokens S to spoken tokens A.
    Returns (match, kind): match[i] = index into A or None."""
    match = [None] * len(S)
    kind = [None] * len(S)
    if not S or not A:
        return match, kind
    blocks = []
    if len(S) > 12 and len(A) > 12:
        sm = difflib.SequenceMatcher(None, S, A, autojunk=False)
        blocks = [b for b in sm.get_matching_blocks() if b.size >= 3]
    pi = pj = 0
    for b in blocks:
        _nw(S, A, pi, b.a, pj, b.b, match, kind)
        for k in range(b.size):
            match[b.a + k] = b.b + k
            kind[b.a + k] = "exact"
        pi, pj = b.a + b.size, b.b + b.size
    _nw(S, A, pi, len(S), pj, len(A), match, kind)
    return match, kind


_KIND_CONF = {"exact": 1.0, "fuzzy": 0.85, "sub": 0.35, None: 0.0}


def _natural_dur(w: Wd) -> float:
    n = sum(len(t) for t in w.toks) or 3
    return min(0.9, max(0.12, 0.10 + 0.06 * n))


_SQUASHED = 0.05        # a spoken word shorter than this (s) has no real timing of its own


def _spoken_dur(text: str) -> float:
    """About how long a spoken word takes to say (same scale as _natural_dur)."""
    n = sum(ch.isalnum() for ch in text) or 3
    return min(0.9, max(0.12, 0.10 + 0.06 * n))


def _untangle_stretched(asr: list) -> list:
    """Undo the speech model stretching one word over speech it couldn't make out.

    Next to a stretch it can't hear (a quiet phone call, a second speaker), the model sometimes gives the
    word beside it seconds of time (a two-letter word lasting 4 s) and squeezes the words after it into zero
    length at the far end. The cue then stays up through the whole stretch, and script words that were
    never heard there are crushed into what is left. A word that lasts more than 3x its usual length
    (and over 1 s) is cut back to its usual length on the side away from its phrase, and the
    zero-length words piled at the far end are put back next to it. Returns a new list."""
    out = [AsrWord(w.text, w.start, w.end, w.prob) for w in asr]
    n = len(out)
    for i, w in enumerate(out):
        nat = _spoken_dur(w.text)
        if w.end - w.start <= max(1.0, 3 * nat):
            continue
        # words squeezed to nothing at either end of the stretch
        j = i + 1
        while j < n and out[j].end - out[j].start < _SQUASHED and out[j].start - w.end < _SQUASHED:
            j += 1
        after = out[i + 1:j]
        k = i
        while k > 0 and out[k - 1].end - out[k - 1].start < _SQUASHED and w.start - out[k - 1].end < _SQUASHED:
            k -= 1
        before = out[k:i]
        gap_before = w.start - out[i - 1].end if i > 0 else float("inf")
        gap_after = out[i + 1].start - w.end if i + 1 < n else float("inf")
        keep_start = bool(after) or (not before and gap_before <= gap_after)
        if keep_start:                  # it belongs to the words before it: the end is the stretched side
            limit = w.end
            w.end = w.start + nat
            t = w.end
            for x in after:
                d = _spoken_dur(x.text)
                x.start, x.end = min(t, limit), min(t + d, limit)
                t += d
        else:                           # it belongs to the words after it: the start is the stretched side
            limit = w.start
            w.start = w.end - nat
            t = w.start
            for x in reversed(before):
                d = _spoken_dur(x.text)
                x.start, x.end = max(t - d, limit), max(t, limit)
                t -= d
    return out


def align_script(lines: list, asr: list, audio_duration: float):
    """lines: cleaned script lines. asr: list[AsrWord].
    Returns (words, off_script) where words is list[Wd] with times and confidence."""
    asr = _untangle_stretched(asr)
    # ---- script words
    words: list = []
    for li, line in enumerate(lines):
        pending_prefix = ""
        line_words: list = []
        for raw in line.split():
            toks = tokens_for(raw)
            if not toks:                       # punctuation-only chunk: glue to neighbour
                if line_words:
                    line_words[-1].text += " " + raw
                else:
                    pending_prefix += raw + " "
                continue
            line_words.append(Wd(text=pending_prefix + raw, toks=toks, line=li))
            pending_prefix = ""
        words.extend(line_words)

    script_set = {t for w in words for t in w.toks}
    S, S_word = [], []
    for wi, w in enumerate(words):
        for t in w.toks:
            S.append(t)
            S_word.append(wi)

    # ---- spoken tokens (with per-token times)
    A, A_start, A_end, A_word = [], [], [], []
    for ai, aw in enumerate(asr):
        toks = tokens_for(aw.text)
        toks = [t for t in toks if t not in FILLERS or t in script_set]
        if not toks:
            continue
        dur = max(aw.end - aw.start, 0.02)
        for k, t in enumerate(toks):
            A.append(t)
            A_start.append(aw.start + dur * k / len(toks))
            A_end.append(aw.start + dur * (k + 1) / len(toks))
            A_word.append(ai)

    match, kind = align_tokens(S, A)

    # ---- per-word timing and confidence
    tok_cursor = 0
    for wi, w in enumerate(words):
        starts, ends, heard, kinds = [], [], [], []
        for _t in w.toks:
            j = match[tok_cursor]
            k = kind[tok_cursor]
            kinds.append(k)
            if j is not None:
                starts.append(A_start[j])
                ends.append(A_end[j])
                heard.append(asr[A_word[j]].text.strip())
            tok_cursor += 1
        w.tok_kinds = kinds
        w.conf = sum(_KIND_CONF[k] for k in kinds) / len(kinds)
        if starts:
            w.anchored = True
            w.start, w.end = min(starts), max(ends)
            seen = []
            for h in heard:
                if h not in seen:
                    seen.append(h)
            w.heard_as = " ".join(seen)

    # ---- interpolate words that were never heard
    n = len(words)
    i = 0
    total = max(audio_duration, 0.0)
    while i < n:
        if words[i].anchored:
            i += 1
            continue
        j = i
        while j < n and not words[j].anchored:
            j += 1
        run = words[i:j]
        t0 = words[i - 1].end if i > 0 else None
        t1 = words[j].start if j < n else None
        dsum = sum(_natural_dur(w) for w in run)
        if t0 is not None and t1 is not None:
            window = max(t1 - t0, 0.0)
            f = window / dsum if window <= 1.5 * dsum else 1.0
            cur = t0
        elif t1 is not None:                       # before the first heard word
            f = 1.0
            cur = max(0.0, t1 - dsum)
            if cur + dsum > t1:
                f = max(t1 / dsum, 0.05)
        elif t0 is not None:                       # after the last heard word
            f = 1.0
            cur = t0
        else:                                      # nothing heard at all
            f = 1.0
            cur = 0.0
        for w in run:
            d = _natural_dur(w) * f
            w.start, w.end = cur, cur + d
            cur += d
        i = j

    # ---- monotonic clean-up
    prev = 0.0
    for w in words:
        w.start = max(w.start, prev)
        if w.end < w.start + 0.02:
            w.end = w.start + 0.02
        prev = w.start

    # ---- spoken-but-not-in-script runs (ad-libs)
    used_asr = {A_word[j] for j in match if j is not None}
    off = []
    run = []
    for ai, aw in enumerate(asr):
        toks = tokens_for(aw.text)
        meaningful = [t for t in toks if t not in FILLERS]
        if ai in used_asr or not meaningful:
            if run and ai in used_asr:
                off.append(run)
                run = []
            continue
        run.append(aw)
    if run:
        off.append(run)
    off_script = []
    for r in off:
        if len(r) >= 4:
            off_script.append((r[0].start, r[-1].end, " ".join(x.text.strip() for x in r)))
    return words, off_script


# --------------------------------------------------------------------------
# Cues
# --------------------------------------------------------------------------
# Words that lean on the word after them: a cue should not end on one of these
# ("the | car", "in | the morning", "will | be", "my | car", "and | then").
_GLUE_FWD = set("""
a an the
of to in on at for with from by into onto over under about after before between through during
without within across against along around behind beyond near toward towards upon via per like
and but or nor so yet because if than as that which who whom whose where when while although though unless
my your his her its our their this that these those some any every each no
is are was were be been being am has have had will would can could should shall may might must do does did
not very more most much many few such
i we they he she i'm we're you're they're it's there's that's let's
""".split())
# Glue words that a line can still end on without reading badly (prepositions, conjunctions).
_SOFT_GLUE = set("""
of to in on at for with from by into onto over under about after before between through during
without within across against along around behind beyond near toward towards upon via per like
and but or nor so yet because if than as that which who whom whose where when while although though unless
""".split())
# Good words to start a new cue with (break *before* conjunctions and prepositions).
_BREAK_BEFORE = set("""
and but or so because which who where when while although though unless until
from with to for in on at by about after before through during without
""".split())
_SENT_END = re.compile(r"[.!?…]['\")\]”’]*$")
_CLAUSE_END = re.compile(r"[,;:—–-]['\")\]”’]*$")
_CORE = re.compile(r"^\W+|\W+$")


def _bare(text: str) -> str:
    return _CORE.sub("", text).lower().replace("’", "'")


# Weights of the line cutter (lower total = better). Tuned with tests/cuts.py; see that file before changing.
COST_NEW_CUE = 100.0      # every extra subtitle line
COST_GLUE_END = 110.0     # ending a line on a word that can't stand without the next one ("the | car", "will | be")
COST_SOFT_GLUE_END = 95.0  # ... on a preposition or conjunction, which reads less badly ("walk you through | it")
COST_LONE_WORD = 90.0     # a word alone on its line ("Yes." as a whole sentence is fine)
COST_FLASH = 150.0        # a cue whose words take (almost) no time to say: it would flash by (scaled by how short)


def _break_cost(ws: list, j: int, n: int) -> float:
    """Cost of ending a cue after word j-1 (lower = more natural place to breathe)."""
    if j >= n:
        return 0.0
    prev, nxt = ws[j - 1], ws[j]
    c = 0.0
    if _SENT_END.search(prev.text):
        c -= 120                                   # end of a sentence: the best place to cut
    elif _CLAUSE_END.search(prev.text):
        c -= 45                                    # end of a clause
    else:
        b = _bare(prev.text)
        if b in _GLUE_FWD:
            c += COST_SOFT_GLUE_END if b in _SOFT_GLUE else COST_GLUE_END   # "the | car", "will | be", "and | then"
        if re.search(r"\d$", prev.text) and re.match(r"[^\W\d_]", nxt.text):
            c += 70                                # "25 | percent", "three | thousand" stays as written
        if prev.text[:1].isupper() and nxt.text[:1].isupper() and len(_bare(prev.text)) > 1:
            c += 40                                # a name: "Maple | Street"
        if _bare(nxt.text) in _BREAK_BEFORE:
            c -= 20                                # "... ring | with a ..." reads well
        if _SENT_END.search(nxt.text) or _CLAUSE_END.search(nxt.text):
            c += 60                                # "the classic | version," strands a scrap of the clause
    gap = nxt.start - prev.end
    c -= 150 * min(max(gap, 0.0), 1.0)             # the audio: a real pause is where they actually breathed,
                                                   # and it outweighs the grammar guesses above
    return c


def _split_words(ws: list, s: Settings) -> list:
    """Split one line's words into cues that fit the limits, cut where a speaker would breathe.

    Dynamic programming over every possible set of cut points. In priority order it prefers:
    cuts after sentence ends (and never two sentences in one cue), then after clause punctuation,
    then at pauses in the audio; it avoids separating words that belong together (article + noun,
    preposition + object, auxiliary + verb, number + unit, names) and one-word orphans, and only
    then balances cue lengths.
    """
    n = len(ws)
    lens = [len(w.text) for w in ws]
    max_words = s.max_words if s.max_words and s.max_words > 0 else n

    def chars(i, j):
        return sum(lens[i:j]) + (j - i - 1)

    def secs(i, j):
        return max(w.end for w in ws[i:j]) - ws[i].start

    def fits(i, j):
        return chars(i, j) <= s.max_chars and secs(i, j) <= s.max_cue_seconds and j - i <= max_words

    if fits(0, n):
        return [ws]
    k = max(math.ceil(chars(0, n) / s.max_chars), math.ceil(secs(0, n) / s.max_cue_seconds),
            math.ceil(n / max_words), 2)
    target = chars(0, n) / k
    sent_end = [bool(_SENT_END.search(w.text)) for w in ws]
    cut = [_break_cost(ws, j, n) for j in range(n + 1)]
    INF = float("inf")
    best = [INF] * (n + 1)
    back = [0] * (n + 1)
    best[0] = 0.0
    for j in range(1, n + 1):
        joins = 0                                   # sentence ends inside ws[i:j-1]
        for i in range(j - 1, -1, -1):
            if i < j - 1 and sent_end[i]:
                joins += 1
            if j - i > 1 and not fits(i, j):
                if chars(i, j) > s.max_chars or j - i > max_words:
                    break
                continue
            if best[i] == INF:
                continue
            c = COST_NEW_CUE + 0.06 * (chars(i, j) - target) ** 2 + cut[j]
            c += 400 * joins                        # two sentences in one cue
            if j - i == 1 and n > 1 and not (sent_end[i] and (i == 0 or sent_end[i - 1])):
                c += COST_LONE_WORD                 # a word alone on its line ("Yes." as a whole sentence is fine)
            if n > 1 and s.min_show_seconds > 0:    # "There | will be 195,000": "There" is 60 ms of speech
                short = s.min_show_seconds - (ws[j - 1].end - ws[i].start)
                if short > 0:
                    c += COST_FLASH * min(short / s.min_show_seconds, 1.0)
            if best[i] + c < best[j]:
                best[j] = best[i] + c
                back[j] = i
    out, j = [], n
    while j > 0:
        i = back[j]
        out.append(ws[i:j])
        j = i
    return out[::-1]


def _level(conf: float) -> str:
    return "ok" if conf >= 0.9 else ("check" if conf >= 0.55 else "bad")


def build_cues(words: list, lines: list, s: Settings, audio_duration: float, cuts: Optional[list] = None,
               cut_stats: Optional[dict] = None):
    """-> (cues, skipped, layout). With ``cuts`` (video cut times), subtitle changes near a cut are moved
    onto it; what happened is put into ``cut_stats`` if given."""
    by_line: dict = {}
    for w in words:
        by_line.setdefault(w.line, []).append(w)
    cues, skipped, layout = [], [], []
    for li in sorted(by_line):
        ws = by_line[li]
        for chunk in _split_words(ws, s):
            layout.append(" ".join(w.text for w in chunk))
            if not s.include_unheard and not any(w.anchored for w in chunk):
                skipped.append((" ".join(w.text for w in chunk), "not heard in the audio"))
                continue
            conf = sum(w.conf for w in chunk) / len(chunk)
            notes = []
            missing = [w.text for w in chunk if not w.anchored]
            if missing:
                notes.append("not heard: " + " ".join(missing))
            diff = [f'audio said "{w.heard_as}" for "{w.text}"' for w in chunk
                    if w.anchored and w.conf < 0.85]
            if diff:
                notes.append("; ".join(diff[:4]) + (" ..." if len(diff) > 4 else ""))
            cues.append(Cue(0, min(w.start for w in chunk), max(w.end for w in chunk),
                            " ".join(w.text for w in chunk), conf, _level(conf), notes, li,
                            len(chunk)))
    cues.sort(key=lambda c: c.start)
    stats = _finalize_times(cues, s, audio_duration, cuts)
    for i, c in enumerate(cues, 1):
        c.index = i
    if stats is not None and cut_stats is not None:
        cut_stats.update(stats, near=[c.index for c in cues if any(n.startswith(_NEAR_CUT) for n in c.notes)])
    return cues, skipped, layout


def _snap(t: float, fps: float) -> float:
    return round(t * fps) / fps if fps and fps > 0 else t


def _finalize_times(cues: list, s: Settings, duration: float, cuts: Optional[list] = None):
    """Decide when each cue appears and disappears.

    Consecutive cues either touch (previous end == next start) or are separated by a real,
    visible gap of at least ``min_gap``. Anything in between would show as a blank frame or
    two, so the subtitles would blink at every cue change. With ``cuts``, subtitle changes a few
    frames off a video cut are then moved onto it (see _snap_to_cuts). Returns its stats, or None.
    """
    n = len(cues)
    frame = 1.0 / s.fps if s.fps and s.fps > 0 else 0.0
    for c in cues:
        c.speech_start, c.speech_end = c.start, c.end
    for c in cues:
        c.start = _snap(max(0.0, c.start - s.lead_in), s.fps)
    # Two subtitles can't change on the same frame: the first would get no time on screen at all (the speech
    # model sometimes gives a word no length, at the same moment as the next word). Start the next one a frame
    # later, so every subtitle shows for at least one frame.
    step = frame or 0.05
    for i in range(1, n):
        if cues[i].start < cues[i - 1].start + step - 1e-9:
            cues[i].start = _snap(cues[i - 1].start + step, s.fps)
    for i, c in enumerate(cues):
        nxt = cues[i + 1].start if i + 1 < n else None
        if nxt is not None and nxt - c.end <= s.bridge_gap:
            end = nxt                                     # hold through short pauses: touch the next cue
        else:
            end = c.end + s.tail_hold
            if end - c.start < s.min_cue_seconds:
                end = c.start + s.min_cue_seconds
            if nxt is not None:
                end = min(end, nxt)
                if nxt - end < s.min_gap:                 # a sliver of a gap would blink: close it
                    end = nxt
        if duration and nxt is None:
            end = min(end, duration)
        end = _snap(end, s.fps)
        if end < c.start + max(0.05, frame):
            end = c.start + max(0.05, frame)
            if nxt is not None and end > nxt:             # crowded cues: never overlap the next one
                end = max(nxt, c.start)
        c.end = end
    _hold_flashes(cues, s, frame)
    stats = _snap_to_cuts(cues, cuts, s, duration) if (cuts and s.snap_to_cuts) else None
    if s.premiere_zero_fix and cues and cues[0].start < 0.067:
        cues[0].start = 0.067
        if cues[0].end < cues[0].start + 0.05:
            cues[0].end = cues[0].start + 0.05
    return stats


def _hold_flashes(cues: list, s: Settings, frame: float):
    """Keep a cue that is followed straight away by the next one up for at least ``min_show_seconds``.

    In fast speech a cue's words can take a frame or two to say ("There" in "There | will be 195,000" was
    60 ms), and with the next cue touching it, min_cue_seconds never applies: the cue showed for one frame,
    so the subtitle seemed to vanish and come straight back. The next cue starts a little later instead
    (a few frames behind its words), as long as it keeps at least ``min_show_seconds`` itself."""
    want = s.min_show_seconds
    if want <= 0:
        return

    def ceil_frame(t):
        return math.ceil(t * s.fps - 1e-6) / s.fps if frame else t

    def floor_frame(t):
        return math.floor(t * s.fps + 1e-6) / s.fps if frame else t

    for c, nx in zip(cues, cues[1:]):
        if abs(c.end - nx.start) > 1e-6 or c.end - c.start >= want - 1e-6:
            continue                        # not touching (a gap already gives min_cue_seconds), or long enough
        new = min(ceil_frame(c.start + want), floor_frame(nx.end - want))
        if new > c.end + 1e-6:
            c.end = nx.start = new


_NEAR_CUT = "changes "          # start of the note on a subtitle change left near a cut


def _snap_to_cuts(cues: list, cuts: list, s: Settings, duration: float) -> dict:
    """Move subtitle changes that are a few frames off a video cut onto the cut (#30).

    A subtitle that changes 1-2 frames before or after a cut looks like a glitch. Cuts never add
    subtitle changes; this only moves the ones that exist, within ``cut_snap_frames``:
    - a change between two touching subtitles moves onto the cut if the first one's words have
      ended by then and the next one's words haven't started yet (a little slack for timing);
    - a subtitle's first appearance / last frame on screen moves the same way, never into a
      neighbour and never so that a line comes up after its speech started or goes before it ended.
    Changes left near a cut (the speech runs across it) get a note so an editor can look.
    """
    fps = s.fps if s.fps and s.fps > 0 else 30.0
    frame = 1.0 / fps
    window = max(int(s.cut_snap_frames), 0) * frame + 1e-6
    slack = 3 * frame                       # word timings are good to a frame or two, not exactly
    cuts = sorted(_snap(c, s.fps) for c in cuts)
    stats = {"snapped": 0}

    def nearest(t):
        i = bisect.bisect_left(cuts, t)
        best = min((cuts[j] for j in (i - 1, i) if 0 <= j < len(cuts)), key=lambda c: abs(c - t), default=None)
        if best is None or abs(best - t) > window or abs(best - t) < frame / 2:
            return None
        return best

    def long_enough(c, start, end):         # don't turn a readable subtitle into a flash
        return end - start >= min(c.end - c.start, s.min_cue_seconds) - 1e-6

    def note(c, b, cut, why):
        k = round(abs(b - cut) * fps)
        c.notes.append(f"{_NEAR_CUT}{k} frame{'s' if k != 1 else ''} {'after' if b > cut else 'before'} "
                       f"a video cut at {short_tc(cut)}; not moved because {why}")

    n = len(cues)
    for i in range(n + 1):
        L = cues[i - 1] if i > 0 else None
        R = cues[i] if i < n else None
        if L is not None and R is not None and abs(L.end - R.start) < 1e-6:
            b = R.start
            cut = nearest(b)
            if cut is None:
                continue
            if L.speech_end > cut + slack:
                note(R, b, cut, "the previous line is still being said at the cut")
            elif R.speech_start < cut - slack:
                note(R, b, cut, "this line is already being said before the cut")
            elif not (long_enough(L, L.start, cut) and long_enough(R, cut, R.end)):
                note(R, b, cut, "a subtitle would become too short")
            else:
                L.end = R.start = cut
                stats["snapped"] += 1
            continue
        if L is not None:                   # the last frame of a subtitle followed by a gap
            b = L.end
            cut = nearest(b)
            limit = R.start if R is not None else (duration or float("inf"))
            if cut is not None and cut <= limit + 1e-6:
                if L.speech_end > cut + slack:
                    note(L, b, cut, "the line is still being said at the cut")
                elif not long_enough(L, L.start, cut):
                    note(L, b, cut, "the subtitle would become too short")
                else:
                    L.end = cut
                    stats["snapped"] += 1
        if R is not None:                   # a subtitle appearing after a gap
            b = R.start
            cut = nearest(b)
            if cut is not None:
                if R.speech_start < cut - slack:
                    note(R, b, cut, "the line is already being said before the cut")
                elif L is not None and cut < L.end - 1e-6 and L.speech_end > cut + slack:
                    note(R, b, cut, "the previous line is still being said at the cut")
                elif not long_enough(R, cut, R.end) or (
                        L is not None and cut < L.end - 1e-6 and not long_enough(L, L.start, cut)):
                    note(R, b, cut, "a subtitle would become too short")
                else:
                    if L is not None and cut < L.end:
                        L.end = cut
                    R.start = cut
                    stats["snapped"] += 1
    # Moving ends and starts onto different cuts can leave a sliver of a gap, which shows as a blink:
    # close it the same way _finalize_times does (hold the earlier subtitle until the next one).
    for a, b in zip(cues, cues[1:]):
        if 1e-6 < b.start - a.end < s.min_gap:
            a.end = b.start
    return stats


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------
def srt_time(t: float) -> str:
    ms = max(0, int(round(t * 1000)))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    sec, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"


def short_tc(t: float) -> str:
    ms = max(0, int(round(t * 1000)))
    m, ms = divmod(ms, 60_000)
    sec, ms = divmod(ms, 1000)
    return f"{m:02d}:{sec:02d}.{ms:03d}"


def make_srt(cues: list) -> str:
    parts = []
    for c in cues:
        parts.append(f"{c.index}\r\n{srt_time(c.start)} --> {srt_time(c.end)}\r\n{c.text}\r\n")
    return "\r\n".join(parts)


def make_words_json(words: list) -> str:
    """Every script word with its time, for outside tools (e.g. an AI that re-cuts the subtitles)."""
    return json.dumps([{
        "word": w.text,                       # as written in the script, punctuation included
        "start": round(w.start, 3),
        "end": round(w.end, 3),
        "confidence": round(w.conf, 2),
        "heard": w.anchored,                  # False = never heard; its time is a guess
        "heard_as": w.heard_as,               # what the speech model heard (spelling may differ)
        "line": w.line + 1,                   # script line it belongs to (1-based)
    } for w in words], ensure_ascii=False, indent=1)


def make_words_srt(words: list, s: Settings) -> str:
    """One word per cue. Never-heard words are left out unless include_unheard is set."""
    ws = [w for w in words if w.anchored or s.include_unheard]
    cues = []
    for i, w in enumerate(ws):
        end = w.end
        if i + 1 < len(ws):
            end = min(end, ws[i + 1].start)
        cues.append(Cue(i + 1, w.start, max(end, w.start + 0.02), w.text, w.conf, _level(w.conf), [],
                        w.line, 1))
    if s.premiere_zero_fix and cues and cues[0].start < 0.067:
        cues[0].start = 0.067
        cues[0].end = max(cues[0].end, cues[0].start + 0.02)
    return make_srt(cues)


LLM_PROMPT = """Below is a video script. Re-cut it into subtitles: one subtitle per line, breaking
where a speaker would naturally take a breath.

Rules:
- Do NOT change, add, remove or reorder any word or punctuation mark. Only move the line breaks.
- At most {max_chars} characters per line{max_words}.
- Break after the end of a sentence first, then after commas and other clause punctuation.
- Never put the end of one sentence and the start of the next on the same line.
- Keep together words that belong together: "the" + its noun, a preposition + its object,
  "will" + its verb, an adjective + its noun, a number + its unit, a person's or place's name.
- Prefer breaking before "and", "but", "because", "with", "to" and similar words, not after them.
- Avoid one-word lines.
- Reply with the re-cut script only: no numbering, no timestamps, no commentary.

Script:
"""


def llm_prompt(lines: list, s: Settings) -> str:
    """A prompt the user can paste into any AI tool. The app itself never calls one."""
    mw = f" and at most {s.max_words} words" if s.max_words and s.max_words > 0 else ""
    return LLM_PROMPT.format(max_chars=s.max_chars, max_words=mw) + "\n".join(lines) + "\n"


def compare_words(script_lines: list, new_lines: list) -> list:
    """-> list of human-readable differences between two versions of the script's words
    (empty = same words in the same order, only the line breaks differ)."""
    a = " ".join(script_lines).split()
    b_pos = [(li, w) for li, ln in enumerate(new_lines) for w in ln.split()]
    b = [w for _li, w in b_pos]
    if a == b:
        return []
    out = []
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        where = f" (your line {b_pos[min(j1, len(b) - 1)][0] + 1})" if b else ""
        old, new = " ".join(a[i1:i2]), " ".join(b[j1:j2])
        if op == "replace":
            out.append(f'changed "{old}" to "{new}"{where}')
        elif op == "delete":
            out.append(f'dropped "{old}"{where}')
        else:
            out.append(f'added "{new}"{where}')
    return out


def check_line_breaks(raw_script: str, line_breaks: str, s: Settings) -> list:
    """Validate a re-cut version of the script. Returns its lines; raises SyncError listing
    every word that was changed, added or dropped (the subtitles must stay the writer's text)."""
    s1 = replace(s, keep_script_lines=True)
    new_lines = parse_script(line_breaks, s1)
    if not new_lines:
        raise SyncError("Your line breaks are empty.", "SS-102")
    diffs = compare_words(parse_script(raw_script, s1), new_lines)
    if diffs:
        more = f"\n... and {len(diffs) - 8} more" if len(diffs) > 8 else ""
        raise SyncError("Your line breaks don't match the script's words, so they weren't used "
                        "(the subtitles must stay the writer's text exactly):\n- "
                        + "\n- ".join(diffs[:8]) + more, "SS-103")
    return new_lines


def make_report(job_label: str, script_label: str, res: SyncResult, s: Settings,
                n_lines: int, n_words: int, lang: str) -> str:
    L = []
    L.append(f"{APP_NAME.upper()} - REVIEW REPORT")
    L.append("=" * 60)
    L.append(f"Clip:    {job_label}")
    L.append(f"Script:  {script_label}  ({n_lines} lines, {n_words} words)")
    L.append(f"Made:    {time.strftime('%Y-%m-%d %H:%M')}  |  model {s.model}  |  language {lang}")
    if res.fps_source:
        L.append(f"Frames:  {fps_name(res.fps)}  ({res.fps_source})")
    L.append(f"Heard:   {res.match_pct:.0f}% of the script's words were found in the audio")
    li = res.meta.get("listen") or {}
    if li.get("cached"):
        L.append("Listened: saved transcript reused (no listening needed)")
    elif li.get("listen_seconds") and li.get("audio_seconds"):
        L.append(f"Listened: on the {'graphics card (GPU)' if li.get('device') == 'cuda' else 'CPU'}, "
                 f"{li['audio_seconds']:.0f} s of audio in {li['listen_seconds']:.0f} s "
                 f"({li['audio_seconds'] / max(li['listen_seconds'], 1e-6):.1f}x real time)")
    L.append(f"Cues:    {len(res.cues)} total  =  {res.n_ok} OK, {res.n_check} CHECK, {res.n_bad} BAD")
    if res.cut_stats:
        near = res.cut_stats.get("near", [])
        L.append(f"Cuts:    {len(res.cuts)} found in the video; {res.cut_stats.get('snapped', 0)} subtitle "
                 f"change(s) moved onto a cut" + (f"; {len(near)} left near one (see below)" if near else ""))
    elif res.meta.get("cuts_checked"):
        L.append("Cuts:    none found in the video")
    L.append("")
    for w in res.warnings:
        L.append(f"!! {w}")
    if res.warnings:
        L.append("")
    flagged = [c for c in res.cues if c.level != "ok"]
    L.append("NEEDS YOUR EYES")
    L.append("-" * 60)
    if not flagged:
        L.append("Nothing flagged. Still spot-check sync against the audio.")
    for c in sorted(flagged, key=lambda c: (c.level != "bad", c.start)):
        L.append(f"[{c.level.upper()}] #{c.index}  {short_tc(c.start)} - {short_tc(c.end)}")
        L.append(f"    \"{c.text}\"")
        for n in c.notes:
            L.append(f"    - {n}")
    L.append("")
    near = [c for c in res.cues if any(n.startswith(_NEAR_CUT) for n in c.notes)]
    if near:
        L.append("SUBTITLE CHANGES NEAR A VIDEO CUT (not moved onto it; check they look right)")
        L.append("-" * 60)
        for c in near:
            L.append(f"#{c.index}  {short_tc(c.start)}  \"{c.text}\"")
            for n in c.notes:
                if n.startswith(_NEAR_CUT):
                    L.append(f"    - {n}")
        L.append("")
    L.append("NOT IN THE SRT (script text that was never heard)")
    L.append("-" * 60)
    if not res.skipped:
        L.append("None.")
    for text, why in res.skipped:
        L.append(f"- \"{text}\"  ({why})")
    L.append("")
    L.append("SPOKEN BUT NOT IN THE SCRIPT (ad-libs, extra takes, intro chatter)")
    L.append("-" * 60)
    if not res.off_script:
        L.append("None.")
    for a, b, t in res.off_script:
        L.append(f"{short_tc(a)} - {short_tc(b)}  \"{t}\"")
    L.append("")
    L.append("Reminder: the SRT supplies text and timing only. Style it in your editor.")
    L.append(f"Made with {APP_NAME} by {APP_AUTHOR}")
    return "\r\n".join(L) + "\r\n"


# --------------------------------------------------------------------------
# Speech recognition
# --------------------------------------------------------------------------
def cache_dir() -> str:
    d = os.path.join(app_data_dir(), "cache")
    os.makedirs(d, exist_ok=True)
    return d


def find_ffmpeg() -> Optional[str]:
    p = shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def vocab_hint(lines: list, limit: int = 40) -> str:
    """Names / brands / numbers from the script to prime the speech model's spelling."""
    seen, out = set(), []
    for line in lines:
        toks = line.split()
        for i, t in enumerate(toks):
            core = re.sub(r"^\W+|\W+$", "", t)
            if len(core) < 3 or core.lower() in seen:
                continue
            starts_sentence = i == 0 or re.search(r"[.!?]['\")]*$", toks[i - 1])
            if (core[0].isupper() and not starts_sentence) or any(ch.isdigit() for ch in core) \
                    or (core.isupper() and len(core) > 2):
                seen.add(core.lower())
                out.append(core)
                if len(out) >= limit:
                    return ", ".join(out)
    return ", ".join(out)


def default_model_dir() -> str:
    """Where speech models go when no folder is chosen (the Hugging Face cache faster-whisper uses)."""
    if os.environ.get("HF_HUB_CACHE"):
        return os.environ["HF_HUB_CACHE"]
    home = os.environ.get("HF_HOME") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"), "huggingface")
    return os.path.join(home, "hub")


def check_model_dir(path: str) -> str:
    """Make sure a chosen model folder exists and can be written to. Returns the absolute path."""
    path = os.path.abspath(os.path.expanduser(path.strip()))
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".scriptsync_write_test")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
    except OSError as e:
        raise SyncError(f"Can't use '{path}' for the speech models: {e.strerror or e}. "
                        "Choose another folder in More options, or clear it to use the default.", "SS-305")
    return path


_model_cache: dict = {}


WINDOWS_BLOCKED = (
    "Windows refused to load part of the speech engine. This is usually Windows 11's Smart App Control, "
    "which blocks it because one of its files is not digitally signed. To use ScryptSync, turn it off: "
    "Windows Security > App & browser control > Smart App Control settings > Off. Note that Windows can "
    "only turn it back on by reinstalling Windows; Microsoft Defender keeps protecting the PC either way. "
    "On a work computer, ask your IT team first.")
SETUP_MARKER = "setup-complete.txt"   # written by run_windows.bat / run_mac.command when setup worked


def _forget_setup():
    """A required package is missing even though setup said it finished: remove the launcher's marker
    so the next launch repairs the install instead of opening a broken app again (#12)."""
    if sys.prefix == getattr(sys, "base_prefix", sys.prefix):
        return                                    # not running from the launcher's .venv
    try:
        os.remove(os.path.join(sys.prefix, SETUP_MARKER))
        log.warning("setup: a package is missing; launcher will redo setup next time")
    except OSError:
        pass


def _is_download_error(e: BaseException) -> bool:
    """The speech model couldn't be fetched from the internet (no connection, blocked, server error)."""
    mod = type(e).__module__ or ""
    return (mod.startswith(("huggingface_hub", "requests", "httpx", "urllib3"))
            or isinstance(e, (ConnectionError, TimeoutError))
            or "LocalEntryNotFound" in type(e).__name__)


def _gpu_reason(e: BaseException) -> str:
    """Why the NVIDIA GPU couldn't be used, in words a user can act on."""
    text = f"{type(e).__name__}: {e}"
    low = text.lower()
    if "cublas" in low:
        m = re.search(r"cublas\w*\.dll|libcublas[\w.]*", low)
        return f"NVIDIA's CUDA library {m.group(0) if m else 'cuBLAS'} is missing"
    if "cudnn" in low:
        return "NVIDIA's cuDNN library is missing or doesn't match"
    if "no kernel image" in low or "not compatible" in low or "unsupported gpu" in low or "sm_" in low:
        return "this graphics card is newer than the speech engine supports"
    if "out of memory" in low:
        return "the graphics card ran out of memory (try a smaller model)"
    if "driver" in low:
        return "the NVIDIA driver is too old or not working (update it)"
    return text[:200]


# After the GPU failed once, use the CPU for the rest of the session instead of failing again for every
# clip (each try loads the model onto the GPU first, which is slow). Reset by restarting the app.
_gpu_problem: Optional[str] = None
GPU_WARNING = ("Your NVIDIA graphics card couldn't be used ({}), so listening ran on the CPU, which can be "
               "many times slower. See Troubleshooting in the README.")


def _load_whisper(model: str, device: str, progress, model_dir: str = ""):
    key = (model, device, model_dir)
    if key in _model_cache:
        return _model_cache[key]
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        if "DLL load failed" in str(e):
            # Installed, but Windows refused to load it (usually Smart App Control: ctranslate2.dll is
            # not digitally signed). Reinstalling can't fix that, so keep the setup as it is.
            raise SyncError(WINDOWS_BLOCKED + f"\n\nDetails: {e}", "SS-302") from e
        _forget_setup()
        raise SyncError("The speech engine (faster-whisper) isn't installed. "
                        "Run the launcher again or: pip install faster-whisper", "SS-301")
    where = model_dir or default_model_dir()
    progress(0.02, f"Loading speech model '{model}' from {where} "
                   "(first time downloads it - this can take a few minutes)")
    ctype = "int8" if device == "cpu" else "float16"
    t0 = time.monotonic()
    log.info("model: loading '%s' on %s (%s), %s folder", model, device, ctype,
             "custom" if model_dir else "default")
    try:
        m = WhisperModel(model, device=device, compute_type=ctype, download_root=model_dir or None)
    except Exception as e:
        if _is_download_error(e):
            log.warning("model: download failed", exc_info=True)
            raise SyncError(f"Couldn't download the speech model '{model}'. The first sync with each model "
                            "downloads it once, so it needs an internet connection; a firewall or a work network "
                            f"can also block it. Details: {type(e).__name__}: {e}", "SS-306") from e
        raise
    log.info("model: ready in %.1f s", time.monotonic() - t0)
    _model_cache[key] = m
    return m


# Before the speech model listens, quiet stretches are raised towards the level of the rest (ffmpeg's dynamic
# audio normaliser: 150 ms frames, smoothed over 15 of them, up to 30x). A quiet voice next to a loud one, such as
# a phone call in a clip, was otherwise not heard at all: 6% of a caller's words at -24 dB, 81% with this. It only
# changes loudness, never timing, and made no difference on normal clips (with or without room noise).
# Only the speech model hears this; nothing is written.
ASR_LEVELER = "dynaudnorm=f=150:g=15:p=0.9:m=30"


def decode_audio(path: str, level: bool = True):
    """Clip -> mono 16 kHz float32 numpy array, using ffmpeg. ``level=False`` skips ASR_LEVELER (for measuring
    loudness, where raising the quiet stretches would hide the pauses).

    We do this ourselves instead of letting faster-whisper open the file: its built-in
    loader goes through PyAV and calls av.open(..., metadata_errors=...), which crashes
    ("open() got an unexpected keyword argument 'metadata_errors'") when the installed
    PyAV is older than that faster-whisper expects. A numpy array skips that code entirely.
    """
    ff = find_ffmpeg()
    if not ff:
        raise SyncError("ffmpeg wasn't found. Re-run the launcher so it can install it "
                        "(pip install imageio-ffmpeg), or install ffmpeg yourself.", "SS-304")
    try:
        import numpy as np
    except ImportError:
        _forget_setup()
        raise SyncError("numpy isn't installed. Re-run the launcher to finish setup.", "SS-303")
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}   # no console flash on Windows
    # aresample first_pts=0: if the audio track starts after the clip does (common in camera, phone and screen
    # recordings), pad the start with silence, so sample 0 is the clip's time 0 like the video's frames.
    # Without it every subtitle came in early by that offset.
    p = subprocess.run([ff, "-v", "error", "-nostdin", "-i", path, "-vn", "-af", "aresample=async=1:first_pts=0"
                        + ("," + ASR_LEVELER if level else ""), "-ac", "1", "-ar", "16000", "-f", "f32le", "-"], capture_output=True, **kw)
    if p.returncode != 0 or not p.stdout:
        why = (p.stderr.decode("utf-8", "replace").strip().splitlines() or ["no audio stream?"])[-1]
        raise SyncError(f"Couldn't read the audio from '{os.path.basename(path)}': {why}", "SS-202")
    return np.frombuffer(p.stdout, dtype=np.float32)


# --------------------------------------------------------------------------
# Word starts after a pause (#44). The speech model stretches the first word after a silence back into the
# silence, so a line would show up to half a second before anyone speaks (and the first line at 0.0). We move
# such a start to where the voice actually rises: in the word's own window, the voice is what is clearly louder
# than the quiet in it. A steady music bed or room noise is part of that quiet; when the voice doesn't stand out
# from it (loud, busy music) the start is left as heard.
ONSET_HOP = 0.01          # s between loudness measurements
ONSET_BAND = (300.0, 3400.0)   # Hz: where a voice is (telephone band)
ONSET_FLOOR_PCT = 0.10    # the quiet in a word's window: this percentile of its loudness
ONSET_RISE = 0.15         # the voice starts where loudness first gets this share of the way from quiet to peak
ONSET_CONTRAST = 2.0      # ... only if the peak is at least this many times the quiet (else we can't tell: leave it)
ONSET_PAUSE = 0.10        # the window must open with this much quiet (shorter is a "p" or "t", not a pause)
ONSET_MIN_SHIFT = 0.04    # don't bother moving a start by less than this
ONSET_LEAD = 0.05         # then start this much before the rise (a line may come up a touch early, never late)
ONSET_KEEP = 0.08         # a word keeps at least this long after its start moved


def loudness_envelope(audio, sr: int = 16000, hop: float = ONSET_HOP, band=ONSET_BAND) -> list:
    """Loudness (RMS in ``band``, or overall with band=None) every ``hop`` seconds, over 2-hop windows."""
    import numpy as np
    h = max(1, int(round(sr * hop)))
    win = 2 * h
    n = max(0, (len(audio) - win) // h + 1)
    if n == 0:
        return []
    frames = np.lib.stride_tricks.as_strided(audio, shape=(n, win), strides=(audio.strides[0] * h,
                                                                              audio.strides[0]))
    if band is None:
        return np.sqrt(np.mean(np.square(frames, dtype=np.float64), axis=1)).tolist()
    nfft = 1 << (win - 1).bit_length()
    spec = np.abs(np.fft.rfft(frames * np.hanning(win), n=nfft, axis=1)) ** 2
    f = np.fft.rfftfreq(nfft, 1.0 / sr)
    sel = (f >= band[0]) & (f <= band[1])
    return np.sqrt(spec[:, sel].sum(axis=1) / win).tolist()


def loudness_envelopes(audio, sr: int = 16000) -> list:
    """The envelopes fix_early_starts() tries, in order: loudness in the voice's band (sees past a bass beat or
    rumble), then overall loudness (when the band can't tell, e.g. a music chord right in the voice's range)."""
    return [loudness_envelope(audio, sr, band=ONSET_BAND), loudness_envelope(audio, sr, band=None)]


def _voice_onset(env: list, i0: int, i1: int, hop: float) -> Optional[int]:
    """Index in env where the voice starts, if the window env[i0:i1] opens with a pause; else None (the start
    is fine as it is, or we can't tell)."""
    seg = env[i0:i1]
    if len(seg) < 3:
        return None
    srt = sorted(seg)
    floor = srt[int(ONSET_FLOOR_PCT * (len(srt) - 1))]
    peak = srt[-1]
    if peak < ONSET_CONTRAST * max(floor, 1e-9):
        return None
    thr = floor + ONSET_RISE * (peak - floor)
    k = next(k for k, v in enumerate(seg) if v >= thr)
    return i0 + k if k * hop >= ONSET_PAUSE else None


def fix_early_starts(asr: list, envs: list, hop: float = ONSET_HOP) -> int:
    """Move word starts that the speech model pulled back into a pause onto where the voice rises.
    ``envs``: loudness envelopes of the same audio measured different ways (see loudness_envelopes), tried in
    order: a word uses the first one that shows a clear pause before its voice. Changes ``asr`` in place; returns how many starts moved.
    Ends are left alone."""
    moved = 0
    n = min(len(e) for e in envs) if envs else 0
    for w in asr:
        i0, i1 = int(w.start / hop), min(int(math.ceil(w.end / hop)), n)
        if i1 - i0 < 3:
            continue
        k = next((k for k in (_voice_onset(env, i0, i1, hop) for env in envs) if k is not None), None)
        if k is None:
            continue
        t = min(k * hop - ONSET_LEAD, w.end - ONSET_KEEP)
        if t - w.start >= ONSET_MIN_SHIFT:
            w.start = round(t, 3)
            moved += 1
    return moved


_FPS_RE = re.compile(r"Stream #[^\n]*?Video:(?![^\n]*attached pic)[^\n]*?(\d+(?:\.\d+)?)(k?) fps")
_TBR_RE = re.compile(r"Stream #[^\n]*?Video:(?![^\n]*attached pic)[^\n]*?(\d+(?:\.\d+)?)(k?) tbr")
_STANDARD_FPS = (24000 / 1001, 24.0, 25.0, 30000 / 1001, 30.0, 48.0, 50.0, 60000 / 1001, 60.0)
_fps_cache: dict = {}


def _video_fps(ffmpeg_info: str) -> Optional[float]:
    """The frame rate from ffmpeg's description of a clip. ffmpeg gives the average ("28.72 fps") and its
    guess at the base rate the clip was recorded at ("29.97 tbr"). They are the same for normal clips. For
    variable-frame-rate footage (phones in low light drop frames) the average is an odd number that no
    editing timeline uses, so the base rate is taken when it is a standard rate and the average isn't."""
    def rate(rx):
        m = rx.search(ffmpeg_info)
        f = float(m.group(1)) * (1000 if m.group(2) else 1) if m else 0.0
        return _normalize_fps(f) if 1 <= f <= 1000 else None
    avg, base = rate(_FPS_RE), rate(_TBR_RE)
    if avg is not None and base is not None and avg not in _STANDARD_FPS and base in _STANDARD_FPS:
        log.info("frame rate: variable (average %.3f), using the base rate %.3f", avg, base)
        return base
    return avg


def _normalize_fps(f: float) -> float:
    """ffmpeg prints rounded rates (23.98, 29.97): map them back to the exact standard rate.
    The nearest one wins: 30 and 29.97 are only 0.03 apart, so taking the first rate within reach turned
    every 30 fps clip into 29.97 (and 24 into 23.976, 60 into 59.94)."""
    std = min(_STANDARD_FPS, key=lambda s: abs(f - s))
    if abs(f - std) < 0.05:              # also catches phone footage that reports e.g. 29.98 or 30.02
        return std
    return round(f, 3)


_DUR_RE = re.compile(r"Duration: (\d+):(\d\d):(\d\d(?:\.\d+)?)")
_RES_RE = re.compile(r"Stream #[^\n]*?Video:(?![^\n]*attached pic)[^\n]*?, (\d{2,5})x(\d{2,5})")


def probe_clip(path: str) -> dict:
    """A clip's frame rate, length and picture size, read with ffmpeg (one call, cached):
    {"fps": float|None, "duration": float|None, "width": int|None, "height": int|None}.
    fps/width/height are None for audio-only files (cover art doesn't count)."""
    info = {"fps": None, "duration": None, "width": None, "height": None}
    try:
        st = os.stat(path)
    except OSError:
        return info
    key = (os.path.abspath(path), st.st_size, int(st.st_mtime))
    if key in _fps_cache:
        return dict(_fps_cache[key])
    ff = find_ffmpeg()
    if ff:
        kw = {"creationflags": 0x08000000} if os.name == "nt" else {}   # no console flash on Windows
        try:
            p = subprocess.run([ff, "-hide_banner", "-nostdin", "-i", path], capture_output=True,
                               timeout=30, **kw)
            err = p.stderr.decode("utf-8", "replace")
            info["fps"] = _video_fps(err)
            m = _DUR_RE.search(err)
            if m:
                info["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            m = _RES_RE.search(err)
            if m:
                info["width"], info["height"] = int(m.group(1)), int(m.group(2))
        except (OSError, subprocess.SubprocessError):
            log.debug("probe failed for %s", os.path.basename(path), exc_info=True)
    _fps_cache[key] = dict(info)
    return info


def detect_fps(path: str) -> Optional[float]:
    """A clip's frame rate, read with ffmpeg. None for audio-only files (cover art doesn't count)
    or when it can't be read."""
    return probe_clip(path)["fps"]


# --------------------------------------------------------------------------
# Video cuts (#30)
# --------------------------------------------------------------------------
# A cut is one frame whose picture differs from the previous one much more than the frames around it do.
# Comparing with the neighbours (not with a fixed number) is what finds jump cuts in static talking-head
# shots, where only the speaker moves a little. ffmpeg's scdet score is 0-100.
CUT_MIN_SCORE = 0.3     # a frame must change at least this much to be a cut at all
CUT_SPIKE = 6.0         # ... and this many times more than the frames around it
CUT_HARD = 12.0         # a change this big is a cut whatever its neighbours (a different shot)
CUT_FLASH_FRAMES = 4    # two similar changes this close together are a flash, not two cuts
_CUTS_VERSION = 1       # bump when frame_change_scores() changes, so cached ones are measured again
_SCORE_RE = re.compile(r"pts_time:([-\d.]+)\s*\n\s*lavfi\.scd\.score=([\d.]+)")


def frame_change_scores(path: str, cancel=None) -> list:
    """-> [(time, score)] for every video frame: how much it differs from the frame before. Read with
    the app's ffmpeg from a small copy of the picture, so it is fast. Empty for audio-only files."""
    ff = find_ffmpeg()
    info = probe_clip(path)
    if not ff or not info.get("width"):
        if ff and not info.get("duration"):  # ffmpeg couldn't even read the file's header
            raise RuntimeError("ffmpeg couldn't read the clip")
        return []
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}   # no console flash on Windows
    cmd = [ff, "-hide_banner", "-nostdin", "-v", "error", "-i", path, "-map", "0:v:0", "-an", "-sn", "-dn",
           "-vf", "scale=240:-2,scdet=threshold=0:sc_pass=0,metadata=print:key=lavfi.scd.score:file=-",
           "-f", "null", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kw)
    out = []
    try:
        while True:
            chunk = p.stdout.read(1 << 16)
            if not chunk:
                break
            out.append(chunk)
            if cancel is not None and cancel.is_set():
                p.kill()
                raise Cancelled()
    finally:
        p.stdout.close()
        p.wait()
    text = b"".join(out).decode("utf-8", "replace")
    scores = [(float(t), float(v)) for t, v in _SCORE_RE.findall(text)]
    if p.returncode != 0 and not scores:    # unreadable, not "no cuts": don't let it pass (or be cached) as one
        raise RuntimeError(f"ffmpeg couldn't read the video (exit code {p.returncode})")
    return scores


def find_cuts(scores: list) -> list:
    """Cut times (s) from frame_change_scores(): the first frame of each new shot."""
    vals = [v for _, v in scores]
    peaks = []                              # (frame index where the change starts, its score)
    for i in range(2, len(vals)):           # the first frames of a clip have nothing to cut from
        v = vals[i]
        if v < CUT_MIN_SCORE or v < max(vals[i - 1:i + 2]):
            continue                        # too small, or not the peak of this moment
        around = vals[max(1, i - 7):i] + vals[i + 1:i + 8]
        base = (statistics.median(around) if around else 0.0) + 0.02
        if v >= CUT_HARD or v / base >= CUT_SPIKE:
            # The change can spread over two frames (the encoder finishes drawing the new picture on the
            # next one), and that frame may score highest. The cut is where the change starts.
            j = i
            while j > max(i - 2, 2) and vals[j - 1] >= 0.5 * v:
                j -= 1
            if not peaks or j > peaks[-1][0]:
                peaks.append((j, v))
    # A flash (a camera flash, a light flicker) changes the picture and changes it back a few frames later:
    # two similar spikes close together. A cut changes it once.
    flash = set()
    for (a, va), (b, vb) in zip(peaks, peaks[1:]):
        if b - a <= CUT_FLASH_FRAMES and min(va, vb) >= max(va, vb) / 3:
            flash.update((a, b))
    return [scores[j][0] for j, _ in peaks if j not in flash]


def detect_cuts(path: str, use_cache: bool = True, cancel=None) -> list:
    """Cut times (s) in a clip's video, [] for audio-only files. The per-frame scores are cached, so
    finding the cuts again (or with tuned settings) needs no decoding."""
    try:
        st = os.stat(path)
    except OSError:
        return []
    key = hashlib.sha1(f"cuts{_CUTS_VERSION}|{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}"
                       .encode()).hexdigest()
    cpath = os.path.join(cache_dir(), key + ".cuts.json")
    scores = None
    if use_cache and os.path.exists(cpath):
        try:
            scores = [tuple(x) for x in json.load(open(cpath, encoding="utf-8"))]
        except Exception:
            log.warning("cuts: saved scores unreadable, measuring again", exc_info=True)
    if scores is None:
        t = time.monotonic()
        scores = frame_change_scores(path, cancel)
        log.info("cuts: measured %d frames in %.1f s", len(scores), time.monotonic() - t)
        try:
            json.dump([[round(a, 4), round(b, 3)] for a, b in scores], open(cpath, "w", encoding="utf-8"))
        except OSError:
            log.warning("cuts: couldn't save the scores for next time", exc_info=True)
    cuts = find_cuts(scores)
    log.info("cuts: %d found", len(cuts))
    return cuts


def fps_name(fps: float) -> str:
    """29.97002997 -> "29.97 fps", 0 -> "not snapped"."""
    if not fps or fps <= 0:
        return "not snapped"
    for exact, name in ((24000 / 1001, "23.976"), (30000 / 1001, "29.97"), (60000 / 1001, "59.94")):
        if abs(fps - exact) < 0.005:
            return name + " fps"
    return f"{fps:.3f}".rstrip("0").rstrip(".") + " fps"


def clip_fps(job: Job, s: Settings):
    """-> (frame rate to snap this clip's subtitles to, where it came from)."""
    if job.fps is not None:
        return max(job.fps, 0.0), "set for this clip"
    if s.match_clip_fps:
        f = detect_fps(job.video)
        if f:
            return f, "read from the clip"
        return s.fps, "clip has no video; default used"
    return s.fps, "default"


def _auto_device() -> str:
    """Use an NVIDIA GPU when CTranslate2 can see one, otherwise the CPU."""
    try:
        import ctranslate2
        return "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
    except Exception:
        return "cpu"


def _whisper_transcribe(path, s: Settings, hint: str, progress, cancel, info: Optional[dict] = None):
    global _gpu_problem
    info = info if info is not None else {}
    progress(0.01, "Reading the audio")
    audio = decode_audio(path)

    model_dir = check_model_dir(s.model_dir) if s.model_dir.strip() else ""

    def run(device):
        model = _load_whisper(s.model, device, progress, model_dir)
        progress(0.10, "Listening to the clip")
        segs, info = model.transcribe(
            audio, language=None if s.language == "auto" else s.language,
            word_timestamps=True, beam_size=5, condition_on_previous_text=False,
            initial_prompt=(f"Names and terms: {hint}." if hint else None))
        words = []
        dur = len(audio) / 16000.0
        for seg in segs:
            if cancel and cancel.is_set():
                raise Cancelled()
            for w in (seg.words or []):
                words.append(AsrWord(w.word.strip(), float(w.start), float(w.end),
                                     float(getattr(w, "probability", 1.0) or 1.0)))
            if dur:
                progress(0.10 + 0.75 * min(seg.end / dur, 1.0), "Listening to the clip")
        return words, dur, info.language

    dev = s.device if s.device != "auto" else _auto_device()
    if dev == "cuda" and s.device == "auto" and _gpu_problem:
        dev = "cpu"                         # it failed earlier in this session: don't pay for it again
        info["gpu_problem"] = _gpu_problem
        log.info("device: cpu (the GPU failed earlier in this session: %s)", _gpu_problem)
    else:
        log.info("device: %s (%s)", dev, "chosen automatically" if s.device == "auto" else "set by the user")
    t0 = time.monotonic()
    try:
        out = run(dev)
    except (Cancelled, SyncError):
        raise
    except Exception as e:
        if dev == "cpu":
            raise
        # GPU libraries missing/unusable -> retry on CPU, and remember it for the rest of the session
        _gpu_problem = _gpu_reason(e)
        info["gpu_problem"] = _gpu_problem
        log.warning("device: GPU not usable (%s), using the CPU for the rest of this session", _gpu_problem,
                    exc_info=True)
        _model_cache.pop((s.model, dev, model_dir), None)
        progress(0.05, "Graphics card not usable; using the CPU (slower)")
        dev = "cpu"
        t0 = time.monotonic()
        out = run("cpu")
    took = time.monotonic() - t0
    info.update(device=dev, listen_seconds=took, audio_seconds=out[1])
    if out[1]:
        log.info("listening: %.0f s of audio in %.0f s on %s (%.1fx real time)", out[1], took, dev,
                 out[1] / max(took, 1e-6))
    return out


def _load_plugin():
    path = os.environ.get("SCRIPTSYNC_ASR_PLUGIN")
    if not path:
        return None
    spec = importlib.util.spec_from_file_location("scriptsync_asr_plugin", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_TRANSCRIPT_VERSION = 3   # bump when decoding/timing changes, so saved transcripts made before are not reused
                          # (2: audio that starts late is no longer shifted to time 0; 3: quiet voices raised)


def transcribe(path: str, s: Settings, lines: list, progress, cancel, info: Optional[dict] = None):
    """-> (list[AsrWord], duration, language). Uses the cache when allowed. ``info`` gets how it went:
    device, listen_seconds, audio_seconds, gpu_problem, cached."""
    info = info if info is not None else {}
    hint = vocab_hint(lines) if s.prime_vocab else ""
    plugin = _load_plugin()
    st = os.stat(path)
    key = hashlib.sha1(
        f"{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}|{s.model}|{s.language}|{hint}|"
        f"{'plugin' if plugin else 'fw'}|{_TRANSCRIPT_VERSION}".encode()).hexdigest()
    cpath = os.path.join(cache_dir(), key + ".json")
    if s.use_cache and os.path.exists(cpath):
        try:
            d = json.load(open(cpath, encoding="utf-8"))
            progress(0.85, "Using the saved transcript for this clip")
            info["cached"] = True
            log.info("transcript: saved copy reused (%d words, %.1f s)", len(d["words"]), d["duration"])
            words = [AsrWord(**w) for w in d["words"]]
            if s.fix_early_starts:
                _fix_starts(path, words)
            return words, d["duration"], d.get("language", "")
        except Exception:
            log.warning("transcript: saved copy unreadable, listening again", exc_info=True)
    log.info("transcript: listening with %s", "test plugin" if plugin else "faster-whisper")
    if plugin:
        words, dur, lang = plugin.transcribe(path, s.language, hint, progress, cancel)
        words = [w if isinstance(w, AsrWord) else AsrWord(*w) for w in words]
    else:
        words, dur, lang = _whisper_transcribe(path, s, hint, progress, cancel, info)
    log.info("transcript: %d words, %.1f s of audio, language %s", len(words), dur or 0, lang or "?")
    try:
        json.dump({"words": [w.__dict__ for w in words], "duration": dur, "language": lang},
                  open(cpath, "w", encoding="utf-8"))
    except OSError:
        log.warning("transcript: couldn't save a copy for next time", exc_info=True)
    if s.fix_early_starts:                  # after saving: the saved copy is what the model heard
        _fix_starts(path, words)
    return words, dur, lang


def _fix_starts(path: str, words: list):
    """fix_early_starts() on a clip's own audio. Never fails a sync: on any problem the starts stay as heard."""
    try:
        t = time.monotonic()
        n = fix_early_starts(words, loudness_envelopes(decode_audio(path, level=False)))
        log.info("word starts: %d moved to where the voice starts (%.1f s)", n, time.monotonic() - t)
    except Exception as e:
        log.warning("word starts: couldn't measure the audio, left as heard (%s)", e)


# --------------------------------------------------------------------------
# Public entry points
# --------------------------------------------------------------------------
def sync_words(lines: list, asr: list, duration: float, s: Settings, cuts: Optional[list] = None) -> SyncResult:
    """Pure alignment + cue building (no audio, no files)."""
    if not asr:
        raise SyncError("No speech was detected in this clip.", "SS-203")
    words, off = align_script(lines, asr, duration)
    if not duration:
        duration = max(w.end for w in asr)
    cut_stats: dict = {}
    cues, skipped, layout = build_cues(words, lines, s, duration, cuts, cut_stats)
    heard = sum(1 for w in words if w.anchored and w.conf >= 0.85) / max(len(words), 1)
    pct = 100.0 * sum(w.conf for w in words) / max(len(words), 1)
    warnings = []
    if heard < 0.4:
        warnings.append("Less than 40% of the script was found in the audio. Is this the right "
                        "script for this clip, is the language set correctly, or is there loud music? [SS-404]")
    res = SyncResult(
        cues=cues, skipped=skipped, off_script=off, warnings=warnings, match_pct=pct,
        n_ok=sum(c.level == "ok" for c in cues), n_check=sum(c.level == "check" for c in cues),
        n_bad=sum(c.level == "bad" for c in cues), duration=duration, words=words, layout=layout,
        cuts=list(cuts or []), cut_stats=cut_stats)
    res.srt_text = make_srt(cues)
    return res


def run_job(job: Job, s: Settings, progress: Callable = None, cancel=None) -> SyncResult:
    """Sync one clip and write its files. Logs each step and how long it took."""
    if job.out_dir:                                 # first, so "<clip folder>" wins when they're the same
        register_private_path(job.out_dir, "<output folder>")
    register_private_path(os.path.dirname(os.path.abspath(job.video)), "<clip folder>")
    if job.script_path:
        register_private_path(os.path.dirname(os.path.abspath(job.script_path)), "<script folder>")
    t0 = time.monotonic()
    log.info("sync start: %s", job.label())
    try:
        res = _run_job(job, s, progress, cancel)
    except Cancelled:
        log.info("sync stopped by the user after %.1f s: %s", time.monotonic() - t0, job.label())
        raise
    except SyncError as e:
        log.warning("sync failed after %.1f s: %s: %s", time.monotonic() - t0, job.label(), e)
        raise
    except Exception:
        log.exception("sync crashed after %.1f s: %s", time.monotonic() - t0, job.label())
        raise
    log.info("sync done in %.1f s: %s -> %d cues (%d OK, %d CHECK, %d BAD), %.0f%% heard%s",
             time.monotonic() - t0, job.label(), len(res.cues), res.n_ok, res.n_check, res.n_bad,
             res.match_pct, "".join(f"; warning: {w}" for w in res.warnings))
    return res


def _run_job(job: Job, s: Settings, progress: Callable = None, cancel=None) -> SyncResult:
    progress = progress or (lambda f, m: None)
    if not os.path.exists(job.video):
        raise SyncError(f"Can't find the clip: {job.video}", "SS-201")
    fps, fps_source = clip_fps(job, s)
    s = replace(s, fps=fps)
    script_kind = ("pasted text" if job.script_text and job.script_text.strip() else
                   os.path.splitext(job.script_path or "")[1].lower() + " file")
    log.info("settings: %s; frame rate %s (%s); script: %s%s", _short_settings(s), fps_name(fps),
             fps_source, script_kind, "; with the user's own line breaks" if job.line_breaks else "")
    if job.script_text is not None and job.script_text.strip():
        raw, script_label = job.script_text, "(pasted text)"
    elif job.script_path:
        if not os.path.exists(job.script_path):
            raise SyncError(f"Can't find the script: {job.script_path}", "SS-104")
        raw, script_label = read_script_file(job.script_path), os.path.basename(job.script_path)
    else:
        raise SyncError("No script was given for this clip.", "SS-105")
    lines = parse_script(raw, s)
    if not lines:
        raise SyncError("The script is empty after cleaning (is everything in [brackets]?).", "SS-106")
    hint_lines = lines              # the speech model's hint (and so its saved transcript) stays the same
    s_cues = s
    if job.line_breaks and job.line_breaks.strip():
        lines = check_line_breaks(raw, job.line_breaks, s)
        script_label += f" + your line breaks ({len(lines)} lines)"
        # each of the user's lines becomes exactly one cue
        s_cues = replace(s, keep_script_lines=True, max_chars=10 ** 6, max_cue_seconds=10 ** 6, max_words=0)
    cut_box: dict = {}
    cut_thread = None
    if s.snap_to_cuts:                      # look for video cuts while the speech model listens
        def find():
            try:
                cut_box["cuts"] = detect_cuts(job.video, s.use_cache, cancel)
            except Cancelled:
                pass
            except Exception as e:          # never fail a sync over this: just don't snap
                log.warning("cuts: couldn't look for cuts", exc_info=True)
                cut_box["error"] = str(e)
        cut_thread = threading.Thread(target=find, name="find-cuts", daemon=True)
        cut_thread.start()
    t = time.monotonic()
    listen: dict = {}
    asr, dur, lang = transcribe(job.video, s, hint_lines, progress, cancel, listen)
    log.info("step: listening took %.1f s", time.monotonic() - t)
    if cancel and cancel.is_set():
        raise Cancelled()
    if cut_thread is not None:
        if cut_thread.is_alive():
            progress(0.87, "Finding the cuts in the video")
        while cut_thread.is_alive():
            cut_thread.join(0.2)
            if cancel and cancel.is_set():
                raise Cancelled()
    progress(0.88, "Matching the script to the audio")
    t = time.monotonic()
    res = sync_words(lines, asr, dur, s_cues, cut_box.get("cuts"))
    if "error" in cut_box:
        res.warnings.append("Couldn't look for cuts in the video, so subtitle changes weren't moved onto them. "
                            "[SS-403]")
    if listen.get("gpu_problem"):
        res.warnings.append(GPU_WARNING.format(listen["gpu_problem"]) + " [SS-401]")
    took, audio = listen.get("listen_seconds", 0), listen.get("audio_seconds", 0)
    if audio and took > max(audio * 1.5, 60):
        res.warnings.append(f"Listening took {took / 60:.1f} min for {audio / 60:.1f} min of audio on the "
                            f"{'graphics card' if listen.get('device') == 'cuda' else 'CPU'}. A faster model "
                            "(More options > Listening) helps; see Troubleshooting in the README. [SS-402]")
    log.info("step: matching %d script lines took %.2f s", len(lines), time.monotonic() - t)
    if s_cues is not s:
        long_lines = sum(1 for ln in lines if len(ln) > s.max_chars)
        if long_lines:
            res.warnings.append(f"{long_lines} of your lines are longer than {s.max_chars} characters "
                                "(kept as you wrote them).")
    res.fps, res.fps_source = fps, fps_source
    res.settings = s
    res.meta = {"video": job.video, "label": job.label(), "script_label": script_label, "n_lines": len(lines),
                "n_words": sum(len(l.split()) for l in lines), "lang": lang or s.language,
                "out_dir": job.out_dir,
                "own_line_breaks": s_cues is not s, "listen": dict(listen), "cuts_checked": bool(cut_box.get("cuts") is not None
                                                                          and probe_clip(job.video).get("width"))}
    progress(0.96, "Writing files")
    write_result(res)
    progress(1.0, "Done")
    return res


def recut(res: SyncResult, max_chars: int, max_words: int) -> SyncResult:
    """The same clip re-cut with other limits, from the word timings already found: no listening and no
    matching, so it takes milliseconds. Nothing is written; see write_result()."""
    s = replace(res.settings, max_chars=max(int(max_chars), 10), max_words=max(int(max_words), 0))
    cut_stats: dict = {}
    cues, skipped, layout = build_cues(res.words, None, s, res.duration, res.cuts, cut_stats)
    new = replace(res, cues=cues, skipped=skipped, layout=layout, settings=s, srt_path="", report_path="",
                  cut_stats=cut_stats,
                  words_json_path="", words_srt_path="",
                  n_ok=sum(c.level == "ok" for c in cues), n_check=sum(c.level == "check" for c in cues),
                  n_bad=sum(c.level == "bad" for c in cues))
    new.srt_text = make_srt(cues)
    return new


def write_result(res: SyncResult) -> SyncResult:
    """Write the .srt and review sheet (and word timings if asked) under a new, unique name.
    Nothing goes beside the clip: the review sheet goes to review_dir(), the .srt (and word timings) to the
    job's output folder, or to working_dir() when there is none (the app saves a copy with save_srt_as())."""
    s, m = res.settings, res.meta
    res.report_text = make_report(m["label"], m["script_label"], res, s, m["n_lines"], m["n_words"], m["lang"])
    out_dir = m.get("out_dir") or working_dir()
    rev_dir = review_dir()
    try:
        os.makedirs(out_dir, exist_ok=True)
        os.makedirs(rev_dir, exist_ok=True)
    except OSError as e:
        raise SyncError(f"Couldn't save to '{out_dir}': {e.strerror or e}", "SS-501")
    prune_old_outputs()
    stem = unique_stem([out_dir, rev_dir], output_stem(m["video"], s))
    res.srt_path = os.path.join(out_dir, stem + ".srt")
    res.report_path = os.path.join(rev_dir, stem + ".review.txt")
    try:
        log.info("output: %s (+ review sheet%s)", os.path.basename(res.srt_path),
                 ", word timings" if s.export_words else "")
        with open(res.srt_path, "w", encoding="utf-8", newline="") as f:
            f.write(res.srt_text)
        with open(res.report_path, "w", encoding="utf-8", newline="") as f:
            f.write(res.report_text)
        if s.export_words:
            res.words_json_path = os.path.join(out_dir, stem + ".words.json")
            res.words_srt_path = os.path.join(out_dir, stem + ".words.srt")
            with open(res.words_json_path, "w", encoding="utf-8", newline="") as f:
                f.write(make_words_json(res.words))
            with open(res.words_srt_path, "w", encoding="utf-8", newline="") as f:
                f.write(make_words_srt(res.words, s))
    except OSError as e:
        raise SyncError(f"Couldn't save to '{out_dir}': {e.strerror or e}", "SS-501")
    return res


def save_srt_as(res: SyncResult, dest: str) -> list:
    """Copy a sync's .srt to `dest` (the user's "Save as .srt"), with its word timings beside it if they were
    made. Returns the paths written."""
    stem = dest[:-4] if dest.lower().endswith(".srt") else dest
    dest = stem + ".srt"
    written = []
    try:
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        with open(dest, "w", encoding="utf-8", newline="") as f:
            f.write(res.srt_text)
        written.append(dest)
        for src, ext in ((res.words_json_path, ".words.json"), (res.words_srt_path, ".words.srt")):
            if src and os.path.exists(src):
                shutil.copyfile(src, stem + ext)
                written.append(stem + ext)
    except OSError as e:
        raise SyncError(f"Couldn't save to '{os.path.dirname(os.path.abspath(dest))}': {e.strerror or e}",
                        "SS-501")
    log.info("saved a copy: %s", os.path.basename(dest))
    return written


OUTPUT_KEEP_DAYS = 30


def prune_old_outputs(days: float = OUTPUT_KEEP_DAYS):
    """Working subtitles and review sheets are a cache: drop the ones older than `days` so the app's folder
    doesn't grow forever. Files the user saved with "Save as .srt" live elsewhere and are never touched."""
    limit = time.time() - days * 86400
    for d in (working_dir(), review_dir()):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for f in names:
            p = os.path.join(d, f)
            try:
                if OUTPUT_FILE.search(f) and os.path.isfile(p) and os.path.getmtime(p) < limit:
                    os.remove(p)
            except OSError:
                pass


# --------------------------------------------------------------------------
# Output file names
# --------------------------------------------------------------------------
_NTSC = {24000 / 1001: "23.976", 30000 / 1001: "29.97", 60000 / 1001: "59.94"}
# Everything ScryptSync writes: "<clip>_synced_..." plus the old "<clip>.synced.srt" style.
OUTPUT_FILE = re.compile(r"(_synced_.*|\.synced)\.srt$|\.review\.txt$|\.words\.(srt|json)$", re.I)


def fps_label(fps: float) -> str:
    """30 -> "30fps", 29.97002997 -> "29.97fps", 0 -> "nosnap"."""
    if not fps or fps <= 0:
        return "nosnap"
    for exact, name in _NTSC.items():
        if abs(fps - exact) < 0.005:
            return name + "fps"
    return f"{fps:.3f}".rstrip("0").rstrip(".") + "fps"


def output_stem(video: str, s: Settings, when: Optional[float] = None) -> str:
    """<clip>_synced_<max chars>ch_<max words>w_<fps>_<date>_<time>, e.g.
    MyClip_synced_40ch_0w_30fps_2026-11-06_14-32-05  (0w = no word limit).
    Every sync gets its own name, so earlier versions are never overwritten."""
    clip = os.path.splitext(os.path.basename(video))[0]
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(when))
    return f"{clip}_synced_{s.max_chars}ch_{max(s.max_words, 0)}w_{fps_label(s.fps)}_{stamp}"


def unique_stem(out_dir, stem: str) -> str:
    """Add _2, _3 ... if a sync with this exact name already exists (two syncs in the same second).
    `out_dir` is one folder or a list of them (the .srt's and the review sheet's)."""
    dirs = [out_dir] if isinstance(out_dir, str) else list(out_dir)
    cand, n = stem, 2
    while any(os.path.exists(os.path.join(d, cand + ext)) for d in dirs
              for ext in (".srt", ".review.txt", ".words.json", ".words.srt")):
        cand, n = f"{stem}_{n}", n + 1
    return cand


# --------------------------------------------------------------------------
# Finding script files for clips
# --------------------------------------------------------------------------
def find_script_for(video: str) -> Optional[str]:
    d, name = os.path.split(os.path.abspath(video))
    stem = os.path.splitext(name)[0].lower()
    try:
        files = os.listdir(d)
    except OSError:
        return None
    cands = []
    for f in files:
        fs, ext = os.path.splitext(f)
        if ext.lower() not in SCRIPT_EXTS or f.startswith("~$"):
            continue
        if OUTPUT_FILE.search(f):           # our own output (subtitles, review sheets), not a script
            continue
        if fs.lower() == stem:
            cands.append((0, SCRIPT_EXTS.index(ext.lower()), f))
        elif fs.lower().startswith(stem) or stem.startswith(fs.lower()):
            cands.append((1, SCRIPT_EXTS.index(ext.lower()), f))
    if not cands:
        return None
    cands.sort()
    return os.path.join(d, cands[0][2])


def previous_outputs(video: str, out_dir: Optional[str] = None) -> list:
    """Subtitle files an earlier sync of this clip left behind (newest first), looking in the working folder,
    out_dir and next to the clip (where saved copies, and syncs before this layout, are).
    Matches both "<clip>_synced_....srt" and the older "<clip>.synced.srt"."""
    stem = os.path.splitext(os.path.basename(video))[0].lower()
    dirs = {os.path.dirname(os.path.abspath(video)), os.path.abspath(working_dir())}
    if out_dir:
        dirs.add(os.path.abspath(out_dir))
    found = []
    for d in dirs:
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for f in names:
            fl = f.lower()
            if fl.endswith(".words.srt") or not fl.endswith(".srt"):
                continue
            if fl.startswith(stem + "_synced_") or fl == stem + ".synced.srt":
                found.append(os.path.join(d, f))
    return sorted(found, key=lambda p: os.path.getmtime(p), reverse=True)


def scan_folder(folder: str) -> list:
    """-> list of (video_path, script_path_or_None) for every clip in a folder."""
    out = []
    for f in sorted(os.listdir(folder)):
        p = os.path.join(folder, f)
        if os.path.isfile(p) and os.path.splitext(f)[1].lower() in VIDEO_EXTS:
            out.append((p, find_script_for(p)))
    return out


# --------------------------------------------------------------------------
# Command line (for power users):  python scriptsync_core.py clip.mp4 script.docx
# --------------------------------------------------------------------------
def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Sync a writer's script to a clip's audio -> SRT")
    ap.add_argument("video")
    ap.add_argument("script", help=".docx / .txt / .md / .srt")
    ap.add_argument("-o", "--out", help="folder for the .srt (default: next to the clip); the review sheet "
                                        "always goes to the app's reviews folder")
    ap.add_argument("--model", default="small")
    ap.add_argument("--language", default="auto")
    ap.add_argument("--max-chars", type=int, default=40)
    ap.add_argument("--fps", default="auto",
                    help="frame rate to snap subtitle times to: 'auto' = the clip's own (default; 30 for "
                         "audio-only files), a number such as 25 or 29.97, or 0 = don't snap")
    ap.add_argument("--model-dir", default=os.environ.get("SCRIPTSYNC_MODEL_DIR", ""),
                    help="folder for the speech model files (default: the shared Hugging Face cache, "
                         "or $SCRIPTSYNC_MODEL_DIR)")
    ap.add_argument("--max-words", type=int, default=0, help="max words per subtitle (0 = no limit)")
    ap.add_argument("--words", action="store_true",
                    help="also write <output>.words.json and <output>.words.srt (every word with its time)")
    ap.add_argument("--line-breaks", metavar="FILE",
                    help="the same script re-cut into subtitle lines (e.g. by an AI tool): one cue per line")
    ap.add_argument("--print-prompt", action="store_true",
                    help="print a prompt for re-cutting this script in an AI tool of your choice, then exit")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--no-cut-snap", action="store_true",
                    help="don't move subtitle changes onto nearby video cuts")
    ap.add_argument("--no-start-fix", action="store_true",
                    help="keep line starts where the speech model heard them, even when it pulled one back "
                         "into a pause (by default it starts where the voice starts)")
    ap.add_argument("--premiere-fix", action="store_true",
                    help="for Premiere Pro: start the first subtitle at 00:00:00,067 instead of 00:00:00,000 "
                         "(Premiere drops a subtitle that starts at exactly zero)")
    ap.add_argument("--keep-footnotes", action="store_true",
                    help="keep footnote markers (superscript ¹ ² ᵃ) in the subtitles; "
                         "by default they're removed")
    ap.add_argument("-v", "--verbose", action="store_true", help="also print the log to the terminal")
    a = ap.parse_args(argv)
    setup_logging(console=a.verbose)
    log.info("command line start: %s", " ".join(f"{k}={v}" for k, v in system_info().items()))
    if a.fps.strip().lower() == "auto":
        clip_rate = None
    else:
        try:
            clip_rate = _normalize_fps(float(a.fps)) if float(a.fps) > 0 else 0.0
        except ValueError:
            ap.error("--fps must be 'auto' or a number")
    s = Settings(model=a.model, language=a.language, max_chars=a.max_chars, use_cache=not a.no_cache,
                 snap_to_cuts=not a.no_cut_snap, premiere_zero_fix=a.premiere_fix,
                 fix_early_starts=not a.no_start_fix, strip_footnotes=not a.keep_footnotes,
                 model_dir=a.model_dir, max_words=a.max_words, export_words=a.words)
    if a.print_prompt:
        try:
            print(llm_prompt(parse_script(read_script_file(a.script), s), s))
        except (OSError, SyncError) as e:
            print("Error:", e, file=sys.stderr)
            return 1
        return 0

    def prog(f, m):
        print(f"[{int(f * 100):3d}%] {m}", file=sys.stderr)

    try:
        lb = read_script_file(a.line_breaks) if a.line_breaks else None
        out = a.out or os.path.dirname(os.path.abspath(a.video))   # the command line has no "Save as" step
        res = run_job(Job(a.video, a.script, None, out, line_breaks=lb, fps=clip_rate), s, prog)
    except (SyncError, OSError) as e:
        print("Error:", e, file=sys.stderr)
        return 1
    print(res.srt_path)
    print(res.report_path)
    if res.words_json_path:
        print(res.words_json_path)
        print(res.words_srt_path)
    print(f"{len(res.cues)} cues: {res.n_ok} OK, {res.n_check} CHECK, {res.n_bad} BAD")
    return 0


if __name__ == "__main__":
    sys.exit(main())
