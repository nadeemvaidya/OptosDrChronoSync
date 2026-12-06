# Optos / DrChrono Patient Sync
# Copyright (C) 2026 Nadeem Vaidya
#
# This program is free software: you can redistribute it and/or modify it under the
# terms of the GNU General Public License as published by the Free Software Foundation,
# version 3. It is distributed WITHOUT ANY WARRANTY; without even the implied warranty
# of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the LICENSE file or
# <https://www.gnu.org/licenses/gpl-3.0.html> for details.
# SPDX-License-Identifier: GPL-3.0-only
"""
Optos <- drchrono manual patient sync  (Windows tray app)

The app shows a window listing the patients who have a drchrono appointment on a
chosen day (today by default). Staff select the patients they want and press
"Sync selected now"; each one is then handed to Optos Scheduler through its
command line:

    Scheduler.exe -sp "<ID>^<FamilyName>^<GivenName>^<MiddleInitials>^<Gender>^<DOB>^<Practitioner>^<IrisCategory>"

* NOTHING is sent to Optos unless someone presses the button.
* Names are sent in ALL CAPS, with no middle name / nickname.
* ID = drchrono chart ID, Gender = M/F/O, DOB = YYYYMMDD.
* Scheduler opens its patient-details dialog (create mode, or update mode if the
  ID already exists). The app confirms that dialog itself (clicks OK/Save).
  Scheduler ignores new command lines while a dialog or imaging session is open,
  so selected patients are queued and sent one at a time.
* A second tab lists ALL patients with a search box, as a backup when the
  appointment list is unavailable or a patient has no appointment today.
* drchrono access uses OAuth2 with this app's own API credentials. If drchrono
  rejects the saved sign-in, the user is prompted to update the credentials.

Run with --inspect while a Scheduler patient dialog is open to write a list of
its buttons to %APPDATA%\\OptosDrChronoSync\\inspect.txt (used to tune auto-confirm).
"""
import ctypes
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests

APP_NAME = "OptosDrChronoSync"
DATA_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / APP_NAME
CONFIG_FILE = DATA_DIR / "config.json"
SECRETS_FILE = DATA_DIR / "secrets.bin"   # encrypted with Windows DPAPI (this Windows user only)
STATE_FILE = DATA_DIR / "state.json"
CACHE_FILE = DATA_DIR / "patients.cache"  # saved patient list, encrypted with Windows DPAPI
LOG_FILE = DATA_DIR / "sync.log"

API = "https://app.drchrono.com"
# drchrono's v4 documentation lists BOTH the calendar and the clinical scope for /api/appointments
# (and the user permissions Access Billing, Show Billing Tab, Access Clinical Notes).
REQUIRED_SCOPES = ("calendar:read", "clinical:read", "patients:read", "user:read")
# Asked for at the next sign-in; the app works without it. It lets the patient list be read from
# drchrono's lighter "patient summary" (name, chart ID, birth date, gender only).
OPTIONAL_SCOPES = ("patients:summary:read",)
# Scope names DrChrono has (BASE:read / BASE:write); anything else in config.json is dropped.
SCOPE_BASES = ("user", "calendar", "patients", "patients:summary", "billing", "clinical", "labs")
TOKEN_URL = "https://drchrono.com/o/token/"        # the address the practice's other program uses daily
TOKEN_URL_ALT = "https://app.drchrono.com/o/token/"

DEFAULT_SCHEDULER_PATH = r"C:\Program Files (x86)\Optos\Optomap Applications\Scheduler.exe"
DEFAULT_CONFIG = {
    "scheduler_path": DEFAULT_SCHEDULER_PATH,
    "oauth_scope": "calendar:read patients:read user:read",
    "redirect_port": 8765,
    "max_send_attempts": 40,
    "confirm_mode": "auto",                     # "auto": click OK/Save (else press Enter); "off": leave dialog for a human
    "confirm_buttons": ["ok", "save", "yes", "accept", "apply", "done"],
    "default_practitioner": "Nadeem Vaidya",
    "default_iris": "Medium",                   # must match an iris category defined in Optos (Light/Medium/Dark)
    "new_patient_match": "new patient",         # appointment profiles containing this text are new patients
    "schedule_view": "new",                     # "new": new patients only; "all": every appointment of the day
    "run_automatically": False,                 # send today's new patients to Optos without anyone pressing Sync
    "auto_check_minutes": 5,                    # how often the automatic mode looks at today's schedule
    "open_window_on_start": True,               # show the patient window when the app starts
    "hide_cancelled": True,                     # hide cancelled / no-show appointments until ticked
    "auto_refresh_minutes": 5,                  # refresh today's list while the window is open
    "patient_full_refresh_hours": 24,           # re-download the whole patient list this often (changes arrive sooner)
    "patient_update_minutes": 15,               # how often to fetch recent patient changes into the saved list
    "close_scheduler_after_send": True,         # quit Scheduler after each saved patient (it errors on a second one)
    "seconds_after_close": 3,
    "save_wait_seconds": 90,                    # how long a slow save in Scheduler is waited for before giving up                   # pause before Scheduler is started again for the next patient
    "config_version": 3,
}

# Other places Optos installs Scheduler.exe; tried when scheduler_path is wrong.
SCHEDULER_FALLBACKS = (
    r"C:\Program Files (x86)\Optos\Optomap Applications\Scheduler.exe",
    r"C:\Program Files\Optos\Optomap Applications\Scheduler.exe",
    r"C:\Program Files (x86)\Optos\Optomap Applications\Capture.exe",
    r"C:\Program Files\Optos\Optomap Applications\Capture.exe",
)

SCHEDULER_EXES = ("scheduler.exe", "capture.exe")
SKIP_STATUSES = {"cancelled", "canceled", "no show", "noshow", "rescheduled"}   # compared after norm()
OPEN_WAIT = 30      # seconds to wait for Scheduler's dialog to appear after sending
CLOSE_WAIT = 8      # seconds to wait for it to close after confirming
MAX_ROWS = 500
CACHE_SECONDS = 600

log = logging.getLogger(APP_NAME)


# --------------------------------------------------------------------------
# Patient -> Optos command line, and list helpers (pure functions)
# --------------------------------------------------------------------------
def clean_name(value, max_len):
    """UPPERCASE, drop (nicknames) / "nicknames", strip the Optos field separator."""
    s = value or ""
    s = re.sub(r"\([^)]*\)|\"[^\"]*\"|\u201c[^\u201d]*\u201d", " ", s)
    s = s.replace("^", " ").replace('"', "")
    s = re.sub(r"\s+", " ", s).strip().upper()
    return s[:max_len].strip()


def map_gender(value):
    g = (value or "").strip().lower()
    if g in ("male", "m"):
        return "M"
    if g in ("female", "f"):
        return "F"
    if g in ("other", "o", "non-binary", "nonbinary"):
        return "O"
    return ""  # unknown/blank: leave unset in Scheduler


def format_dob(value):
    digits = re.sub(r"\D", "", value or "")
    return digits if len(digits) == 8 else ""


def _plain(value):
    return (value or "").replace("^", " ").replace('"', "").strip()


def build_select_patient_arg(p, practitioner="", iris=""):
    """Returns (patient_id, argument) or None if the patient has no usable ID."""
    pid = str(p.get("chart_id") or p.get("id") or "").replace("^", "").strip()[:20]
    if not pid:
        return None
    fields = [
        pid,
        clean_name(p.get("last_name"), 50),
        clean_name(p.get("first_name"), 20),
        "",                                   # middle initials: intentionally never sent
        map_gender(p.get("gender")),
        format_dob(p.get("date_of_birth")),
        _plain(practitioner),
        _plain(iris),
    ]
    return pid, "^".join(fields)


def build_command_line(scheduler_path, arg):
    return f'"{scheduler_path}" -sp "{arg}"'


def arg_hash(arg):
    return hashlib.sha1(arg.encode("utf-8")).hexdigest()


def demo_hash(p):
    """Fingerprint of what identifies the patient in Optos (ID, name, gender, birth date) - not iris/practitioner."""
    built = build_select_patient_arg(p)
    return arg_hash("^".join(built[1].split("^")[:6])) if built else ""


def sent_matches(sent, p, practitioner=""):
    """True if the details last sent to Optos still match DrChrono."""
    if sent.get("dh"):
        return sent["dh"] == demo_hash(p)
    for iris in ("", "Light", "Medium", "Dark"):          # records written by earlier versions
        built = build_select_patient_arg(p, practitioner, iris)
        if built and arg_hash(built[1]) == sent.get("hash"):
            return True
    return False


def norm(text):
    """Lower case, single spaces: statuses and profile names are compared this way."""
    return " ".join(str(text or "").lower().split())


def is_new_patient(kind, match):
    """Does this appointment profile name mark a new patient ('New Patient', 'New Patient HMO', ...)?"""
    m = norm(match)
    return bool(m) and m in norm(kind)


def usable_appointments(appts):
    """Real patient appointments: no blocked slots, breaks or deleted rows."""
    return [a for a in appts
            if a.get("patient") is not None and not a.get("appt_is_break") and not a.get("deleted_flag")]


def wait_for(pred, timeout, step=0.5, stop=None):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        if stop is not None and stop.is_set():
            return False
        time.sleep(step)
    return pred()


def merge_scopes(configured):
    """
    Scope string for the sign-in page. "all" (or "*") returns None: the scope is then left out,
    which asks DrChrono for everything the approving user may do.
    """
    text = (configured or "").strip()
    if text.lower() in ("all", "*"):
        return None
    scopes = [x for x in text.split() if x.rsplit(":", 1)[0] in SCOPE_BASES and x.rsplit(":", 1)[-1] in ("read", "write")]
    for x in REQUIRED_SCOPES + OPTIONAL_SCOPES:
        if x not in scopes:
            scopes.append(x)
    return " ".join(scopes)


def display_name(p):
    last = (p.get("last_name") or "").strip()
    first = (p.get("first_name") or "").strip()
    return f"{last}, {first}" if last and first else (last or first)


def format_time(value):
    """'2026-11-13T09:30:00' -> '9:30 AM' (blank if unknown)."""
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return ""
    return f"{dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def group_appointments(appts, profiles, new_match="new patient"):
    """One entry per patient: their earliest active appointment of the day."""
    by_patient = {}
    for a in usable_appointments(appts):
        by_patient.setdefault(a["patient"], []).append(a)

    def kind_of(a):
        return (profiles.get(a.get("profile")) or {}).get("name") or a.get("reason") or ""

    out = []
    for did, lst in by_patient.items():
        lst.sort(key=lambda a: a.get("scheduled_time") or "")
        active = [a for a in lst if norm(a.get("status")) not in SKIP_STATUSES]
        new_ones = [a for a in active if is_new_patient(kind_of(a), new_match)]
        first = (new_ones or active or lst)[0]
        more = len(active) - 1
        out.append({"did": did, "appt_id": first.get("id"), "sort": first.get("scheduled_time") or "",
                    "time": format_time(first.get("scheduled_time")),
                    "type": kind_of(first) + (f" (+{more} more appointment{'s' if more > 1 else ''})" if more > 0 else ""),
                    "status": first.get("status") or "", "cancelled": not active, "new": bool(new_ones)})
    out.sort(key=lambda g: g["sort"])
    return out


def patient_haystack(p):
    """Lower-case text the search box looks in (name, chart ID, birth date)."""
    return " ".join(str(p.get(k) or "") for k in
                    ("last_name", "first_name", "middle_name", "nickname", "chart_id", "date_of_birth")).lower()


def filter_items(items, query):
    """Every word typed must appear in the name, chart ID, birth date or appointment type."""
    words = [w for w in re.split(r"\s+", (query or "").lower().strip()) if w]
    if not words:
        return list(items)
    out = []
    for it in items:
        hay = it.get("hay")
        if hay is None:
            hay = patient_haystack(it["patient"])
        hay = hay + " " + str(it.get("type") or "").lower()
        if all(w in hay for w in words):
            out.append(it)
    return out


PATIENT_FIELDS = ("id", "chart_id", "first_name", "last_name", "middle_name", "nickname",
                  "gender", "date_of_birth")


def slim_patient(p):
    """Only the fields this app uses; keeps the saved patient list small."""
    return {k: p.get(k) for k in PATIENT_FIELDS}


def find_scheduler(cfg):
    """Returns (path or None, [paths tried]). The configured path first, then the usual Optos locations."""
    tried = []
    configured = os.path.expandvars(str(cfg.get("scheduler_path") or "").strip().strip('"'))
    candidates = []
    if configured:
        if os.path.isdir(configured):
            candidates += [os.path.join(configured, n) for n in ("Scheduler.exe", "Capture.exe")]
        else:
            candidates.append(configured)
    candidates += list(SCHEDULER_FALLBACKS)
    for c in candidates:
        if c in tried:
            continue
        tried.append(c)
        if os.path.isfile(c):
            return c, tried
    return None, tried


# --------------------------------------------------------------------------
# Windows helpers: DPAPI, message box, single instance, autostart, Scheduler windows
# --------------------------------------------------------------------------
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _make_blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def dpapi_protect(data):
    if sys.platform != "win32":
        return data
    blob_in, keep = _make_blob(data)
    blob_out = _Blob()
    if not ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def dpapi_unprotect(data):
    if sys.platform != "win32":
        return data
    blob_in, keep = _make_blob(data)
    blob_out = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def msgbox(title, text, yes_no=False):
    """Returns True for Yes/OK."""
    flags = 0x40000 | 0x30 | (0x4 if yes_no else 0x0)  # topmost | warning icon | yes/no
    return ctypes.windll.user32.MessageBoxW(None, text, title, flags) in (1, 6)


_mutex_handle = None


def already_running():
    global _mutex_handle
    _mutex_handle = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\" + APP_NAME)
    return ctypes.windll.kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS


def _run_key():
    import winreg
    return winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                          r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                          winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE)


def is_autostart():
    import winreg
    try:
        winreg.QueryValueEx(_run_key(), APP_NAME)
        return True
    except OSError:
        return False


def set_autostart(enabled):
    import winreg
    key = _run_key()
    if enabled:
        if getattr(sys, "frozen", False):
            cmd = f'"{sys.executable}"'
        else:
            cmd = f'"{sys.executable}" "{os.path.abspath(__file__)}"'
        winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, cmd)
    else:
        try:
            winreg.DeleteValue(key, APP_NAME)
        except OSError:
            pass


_API = None


def _win_api():
    """Private user32/kernel32 handles with proper argument types (Windows only)."""
    global _API
    if _API:
        return _API
    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    vp, ul = ctypes.c_void_p, ctypes.c_ulong
    kernel32.OpenProcess.restype = vp
    kernel32.OpenProcess.argtypes = [ul, ctypes.c_bool, ul]
    kernel32.CloseHandle.argtypes = [vp]
    kernel32.QueryFullProcessImageNameW.argtypes = [vp, ul, ctypes.c_wchar_p, ctypes.POINTER(ul)]
    user32.IsWindowVisible.argtypes = [vp]
    user32.IsWindowEnabled.argtypes = [vp]
    user32.GetWindow.argtypes = [vp, ctypes.c_uint]
    user32.GetWindow.restype = vp
    user32.GetWindowThreadProcessId.argtypes = [vp, ctypes.POINTER(ul)]
    user32.GetClassNameW.argtypes = [vp, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetWindowTextW.argtypes = [vp, ctypes.c_wchar_p, ctypes.c_int]
    user32.PostMessageW.argtypes = [vp, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.SetForegroundWindow.argtypes = [vp]
    user32.EnumWindows.argtypes = [enum_proc, vp]
    user32.EnumChildWindows.argtypes = [vp, enum_proc, vp]
    _API = (user32, kernel32, enum_proc)
    return _API


def _class_name(hwnd):
    user32 = _win_api()[0]
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _window_text(hwnd):
    user32 = _win_api()[0]
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buf, 256)
    return buf.value


def _scheduler_top_windows():
    """Visible top-level windows of Scheduler.exe / Capture.exe."""
    user32, kernel32, enum_proc = _win_api()
    out = []

    def cb(hwnd, _):
        if hwnd and user32.IsWindowVisible(hwnd):
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            h = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
            if h:
                try:
                    buf = ctypes.create_unicode_buffer(520)
                    size = ctypes.c_ulong(520)
                    if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                        if os.path.basename(buf.value).lower() in SCHEDULER_EXES:
                            out.append({"hwnd": hwnd, "pid": pid.value,
                                        "enabled": bool(user32.IsWindowEnabled(hwnd)),
                                        "owned": bool(user32.GetWindow(hwnd, 4))})  # GW_OWNER
                finally:
                    kernel32.CloseHandle(h)
        return True

    user32.EnumWindows(enum_proc(cb), None)
    return out


def _child_controls(hwnd):
    user32, _, enum_proc = _win_api()
    out = []

    def cb(h, _):
        out.append((h, _class_name(h), _window_text(h),
                    bool(user32.IsWindowEnabled(h)), bool(user32.IsWindowVisible(h))))
        return True

    user32.EnumChildWindows(hwnd, enum_proc(cb), None)
    return out


def scheduler_dialog_open():
    """
    True when a Scheduler window is visible but disabled, which is how Windows
    shows an owner window while a modal dialog (e.g. the patient-details dialog)
    is open on top of it.
    """
    return any(not w["enabled"] for w in _scheduler_top_windows())


def scheduler_owned_windows():
    """Handles of visible Scheduler windows that are owned by another window (dialogs)."""
    return {w["hwnd"] for w in _scheduler_top_windows() if w["owned"]}


def _dialog_candidates():
    """Windows that may be Scheduler's patient dialog (or a message box it raised)."""
    wins = _scheduler_top_windows()
    blocked = any(not w["enabled"] for w in wins)
    cands = [w for w in wins if w["enabled"] and (w["owned"] or blocked)]
    cands.sort(key=lambda w: not w["owned"])   # owned (modal) windows first
    return cands


# ----- UI Automation (pywinauto). Finds buttons and drop-downs in .NET/WPF dialogs, which
# often have no separate Windows handles for their controls, and presses them without
# needing the keyboard focus (important on an unattended PC).
_UIA = {"desk": None, "failed": False}


def _uia():
    if _UIA["failed"]:
        return None
    try:
        import comtypes                            # pywinauto itself selects multithreaded COM
        try:
            comtypes.CoInitializeEx(0)
        except OSError:
            pass                                   # this thread is already initialised
        if _UIA["desk"] is None:
            from pywinauto import Desktop
            _UIA["desk"] = Desktop(backend="uia")
        return _UIA["desk"]
    except Exception as e:                         # not installed / not Windows
        _UIA["failed"] = True
        log.info("UI Automation not available (%s); using Windows buttons only", type(e).__name__)
        return None


def _uia_wrapper(hwnd):
    desk = _uia()
    if not desk:
        return None
    try:
        return desk.window(handle=hwnd).wrapper_object()
    except Exception:
        return None


def _uia_name(el):
    try:
        return (el.window_text() or el.element_info.name or "").replace("&", "").strip()
    except Exception:
        return ""


def uia_fill_iris(cfg):
    """
    If the dialog has an iris drop-down that is still empty, choose default_iris (e.g. Light).
    Returns a short description of what was done, or None.
    """
    iris = str(cfg.get("default_iris") or "").strip()
    if not iris:
        return None
    for w in _dialog_candidates():
        dlg = _uia_wrapper(w["hwnd"])
        if not dlg:
            continue
        try:
            combos = dlg.descendants(control_type="ComboBox")
        except Exception:
            continue
        for c in combos:
            try:
                label = f"{_uia_name(c)} {c.element_info.automation_id or ''}".lower()
                items = []
                try:
                    items = [str(x) for x in c.texts()] if "iris" not in label else []
                except Exception:
                    pass
                if "iris" not in label and not any(x.strip().lower() == iris.lower() for x in items):
                    continue
                current = ""
                try:
                    current = (c.selected_text() or "").strip()
                except Exception:
                    pass
                if current:
                    return None                    # Scheduler already took the value from the command line
                c.select(iris)
                return f"iris drop-down set to {iris!r}"
            except Exception as e:
                log.info("Could not set the iris drop-down (%s)", type(e).__name__)
    return None


def _click_targets(wide):
    """Dialog windows; with wide=True every Scheduler window (for a details panel inside the main window)."""
    cands = _dialog_candidates()
    if cands or not wide:
        return cands
    return [w for w in _scheduler_top_windows() if w["enabled"]]


def _uia_buttons(wide):
    out = []
    for w in _click_targets(wide):
        dlg = _uia_wrapper(w["hwnd"])
        if not dlg:
            continue
        try:
            out += [b for b in dlg.descendants(control_type="Button") if b.is_visible()]
        except Exception:
            continue
    return out


def uia_has_confirm(cfg, wide=True):
    """Is an enabled OK/Save-type button showing anywhere in Scheduler?"""
    wanted = [b.lower() for b in cfg["confirm_buttons"]]
    try:
        return any(_uia_name(b).lower() in wanted and b.is_enabled() for b in _uia_buttons(wide))
    except Exception:
        return False


def dialog_handles():
    """Window handles of Scheduler's open dialog(s)."""
    return {w["hwnd"] for w in _dialog_candidates()}


def scheduler_handles():
    """Window handles of every visible Scheduler window."""
    return {w["hwnd"] for w in _scheduler_top_windows()}


def uia_confirm_state(cfg):
    """
    State of the OK/Save button in the open dialog: "enabled", "disabled", "missing",
    or None when UI Automation cannot tell.
    """
    if _uia() is None:
        return None
    wanted = [b.lower() for b in cfg["confirm_buttons"]]
    try:
        found = [b for b in _uia_buttons(False) if _uia_name(b).lower() in wanted]
        if not found:
            return "missing"
        return "enabled" if any(b.is_enabled() for b in found) else "disabled"
    except Exception:
        return None


def uia_click(cfg, wide=False):
    """Press OK/Save (etc.) through UI Automation. Returns how, or None."""
    wanted = [b.lower() for b in cfg["confirm_buttons"]]
    buttons = [b for b in _uia_buttons(wide) if b.is_enabled()]
    for want in wanted:
        for b in buttons:
            if _uia_name(b).lower() != want:
                continue
            for how in ("invoke", "click", "click_input"):   # pattern, window message, real mouse click
                try:
                    getattr(b, how)()
                    return f"button '{_uia_name(b)}' (UI Automation, {how})"
                except Exception:
                    continue
    return None


def uia_button_states():
    """Captions of the dialog's buttons and whether each is enabled (for the log; no patient text)."""
    parts = []
    for b in _uia_buttons(True):
        try:
            name = _uia_name(b)
            if name and len(name) <= 20:
                parts.append(f"{name}{'' if b.is_enabled() else ' (disabled)'}")
        except Exception:
            continue
    return ", ".join(parts[:15]) or "none"


def _force_foreground(hwnd):
    """Bring a window to the front even though this app is in the background (Alt-key trick)."""
    user32 = _win_api()[0]
    try:
        user32.keybd_event(0x12, 0, 0, 0)      # Alt down
        user32.keybd_event(0x12, 0, 2, 0)      # Alt up: Windows now allows SetForegroundWindow
        user32.ShowWindow(hwnd, 5)             # SW_SHOW
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def confirm_dialog(cfg):
    """Click OK/Save on the open Scheduler dialog. Returns how it was done, or None."""
    user32 = _win_api()[0]
    how = uia_click(cfg) or uia_click(cfg, wide=True)
    if how:
        return how
    cands = _dialog_candidates()
    wanted = [b.lower() for b in cfg["confirm_buttons"]]
    for w in cands:
        controls = _child_controls(w["hwnd"])
        for want in wanted:
            for h, cls, txt, enabled, visible in controls:
                if ("button" in cls.lower() and enabled and visible
                        and txt.replace("&", "").strip().lower() == want):
                    user32.PostMessageW(h, 0x00F5, 0, 0)   # BM_CLICK
                    return f"button '{txt}'"
    if cands:
        _force_foreground(cands[0]["hwnd"])
        time.sleep(0.3)
        user32.keybd_event(0x0D, 0, 0, 0)    # Enter down
        user32.keybd_event(0x0D, 0, 2, 0)    # Enter up
        return "Enter key (no matching button found)"
    return None


def describe_dialog_buttons():
    """Button captions of the open Scheduler dialog (for the log; no patient text)."""
    parts = []
    for w in _dialog_candidates():
        for h, cls, txt, enabled, visible in _child_controls(w["hwnd"]):
            if "button" in cls.lower():
                parts.append(f"{cls}:{txt!r}")
    return "; ".join(parts) or "none found"


def _post_close(hwnd):
    _win_api()[0].PostMessageW(hwnd, 0x0010, 0, 0)         # WM_CLOSE: the same as clicking the X


def _terminate(pid):
    kernel32 = _win_api()[1]
    h = kernel32.OpenProcess(0x0001, False, pid)           # PROCESS_TERMINATE
    if h:
        try:
            kernel32.TerminateProcess(ctypes.c_void_p(h), 1)
        finally:
            kernel32.CloseHandle(h)


def close_scheduler(cfg, stop=None):
    """
    Quit Scheduler after a patient was saved, so the next patient starts it fresh (Scheduler
    shows an error when a second patient is handed to a copy that is already open).
    Asks it to close like a person would; answers an "are you sure" prompt; only if it is
    still open after that is the process ended. Returns how it went (for the log).
    """
    if not _scheduler_top_windows():
        return "not running"
    for w in _scheduler_top_windows():
        if not w["owned"]:
            _post_close(w["hwnd"])
    if wait_for(lambda: not _scheduler_top_windows(), 6, stop=stop):
        return "closed"
    if _dialog_candidates():                               # e.g. "Exit Scheduler?" - answer Yes/OK
        try:
            confirm_dialog(dict(cfg, confirm_buttons=["yes", "ok"]))
        except Exception:
            pass
        if wait_for(lambda: not _scheduler_top_windows(), 6, stop=stop):
            return "closed after confirming its prompt"
    for pid in {w["pid"] for w in _scheduler_top_windows() if w.get("pid")}:
        _terminate(pid)
    if wait_for(lambda: not _scheduler_top_windows(), 5, stop=stop):
        return "ended (it did not close when asked)"
    return "STILL OPEN"


def close_dialogs():
    user32 = _win_api()[0]
    for w in _dialog_candidates():
        user32.PostMessageW(w["hwnd"], 0x0010, 0, 0)   # WM_CLOSE


def inspect_scheduler():
    """Write the Scheduler windows/buttons to inspect.txt (run while the dialog is open)."""
    lines = []
    wins = _scheduler_top_windows()
    if not wins:
        lines.append("No visible Scheduler/Capture windows found. Open the patient dialog first "
                     "(run Scheduler.exe -sp \"TEST1^TEST^PATIENT^^M^19000101^^\"), then run --inspect again.")
    for w in wins:
        title = _window_text(w["hwnd"]) if w["owned"] else "<hidden>"
        lines.append(f"WINDOW class={_class_name(w['hwnd'])!r} title={title!r} "
                     f"enabled={w['enabled']} owned={w['owned']}")
        for h, cls, txt, enabled, visible in _child_controls(w["hwnd"]):
            if "edit" in cls.lower() or "combo" in cls.lower():
                txt = "<hidden>"
            lines.append(f"    control class={cls!r} text={txt!r} enabled={enabled} visible={visible}")
    for w in wins:
        dlg = _uia_wrapper(w["hwnd"])
        if not dlg:
            lines.append("UI Automation: not available")
            break
        lines.append(f"UI AUTOMATION for window owned={w['owned']} enabled={w['enabled']}:")
        try:
            for el in dlg.descendants():
                info = el.element_info
                ctype = info.control_type or "?"
                name = _uia_name(el) if ctype in ("Button", "TabItem", "CheckBox", "RadioButton") else "<hidden>"
                extra = ""
                if ctype == "ComboBox":
                    try:
                        extra = f" items={[str(x) for x in el.texts()][:12]}"
                    except Exception:
                        pass
                lines.append(f"    {ctype} name={name!r} automation_id={info.automation_id!r} "
                             f"enabled={el.is_enabled()}{extra}")
        except Exception as e:
            lines.append(f"    (could not list: {type(e).__name__})")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / "inspect.txt"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# Config / secrets / state storage
# --------------------------------------------------------------------------
CONFIG_NOTES = []      # problems found while reading config.json (shown once to the user)


def load_config():
    """
    Read config.json. Tolerates a byte-order mark and Windows paths typed with single
    backslashes (invalid JSON); a repaired file is rewritten correctly. A file that cannot
    be repaired is set aside as config.json.bad and replaced with the defaults, with a note
    in CONFIG_NOTES (never silently ignored).
    """
    cfg = dict(DEFAULT_CONFIG)
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8-sig")
    except OSError:
        text = None
    rewrite = text is None
    if text is not None:
        data = None

        def repaired():
            # double every lone backslash; leave doubled backslashes and escaped quotes alone
            return json.loads(re.sub(r'\\(\\|")|\\', lambda m: m.group(0) if m.group(1) else "\\\\", text))

        def has_ctrl(d):
            return isinstance(d, dict) and any(ord(c) < 32 for c in str(d.get("scheduler_path") or ""))

        try:
            data = json.loads(text)
            if has_ctrl(data):                 # e.g. C:\temp parsed as a tab: valid JSON, wrong path
                data = repaired()
                rewrite = True
                log.warning("config.json had single backslashes in a path; repaired it")
        except ValueError:
            try:
                data = repaired()
                rewrite = True
                log.warning("config.json had single backslashes in a path; repaired it")
            except ValueError as e:
                msg = f"config.json is not valid JSON ({e}); default settings were used"
                if msg not in CONFIG_NOTES:
                    CONFIG_NOTES.append(msg)
                log.error(msg)
                try:
                    os.replace(CONFIG_FILE, CONFIG_FILE.with_name("config.json.bad"))
                except OSError:
                    pass
                rewrite = True
        if isinstance(data, dict):
            cfg.update(data)
            if int(data.get("config_version") or 1) < 2:
                # version 1 wrote a blank iris; Scheduler then waits for someone to choose one
                if not str(cfg.get("default_iris") or "").strip():
                    cfg["default_iris"] = "Light"
                cfg["config_version"] = 2
                rewrite = True
            if int(cfg.get("config_version") or 1) < 3:
                # version 3: the practice's default iris is Medium (was blank, then Light)
                if str(cfg.get("default_iris") or "").strip().lower() in ("", "light"):
                    cfg["default_iris"] = "Medium"
                cfg["config_version"] = 3
                rewrite = True
    if any(ord(c) < 32 for c in str(cfg.get("scheduler_path") or "")):
        log.warning("scheduler_path contains control characters; using the default path")
        cfg["scheduler_path"] = DEFAULT_SCHEDULER_PATH
        rewrite = True
    if rewrite:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        except OSError:
            log.exception("could not write config.json")
    return cfg


def save_config_value(key, value):
    cfg = load_config()
    cfg[key] = value
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


class PatientCache:
    """
    The patient list kept in an encrypted local file so searching never waits on drchrono.
    Updated in the background: recent changes are merged in often (small request) and the
    whole list is re-downloaded now and then as a safety net.
    """

    def __init__(self):
        self.patients = {}                 # drchrono id -> slim patient dict
        self.hay = {}                      # drchrono id -> lower-case search text
        self.full_at = 0.0                 # when the list was last downloaded in full
        self.synced_at = 0.0               # start time of the last successful download (full or changes)
        self.source = ""                   # which drchrono endpoint filled the list (for the log / connection test)
        self.refresh_lock = threading.Lock()   # one download at a time
        self.write_lock = threading.Lock()     # guards swapping self.patients / self.hay
        self.progress = ""

    @classmethod
    def load(cls):
        c = cls()
        try:
            j = json.loads(dpapi_unprotect(CACHE_FILE.read_bytes()).decode("utf-8"))
            if j.get("version") == 1:
                c.patients = {p["id"]: p for p in j["patients"] if "id" in p}
                c.full_at = float(j.get("full_at", 0))
                c.synced_at = float(j.get("synced_at", 0))
                c._reindex()
        except FileNotFoundError:
            pass
        except Exception:
            log.warning("saved patient list could not be read; it will be downloaded again")
            c.patients, c.full_at, c.synced_at = {}, 0.0, 0.0
        return c

    def _reindex(self):
        self.hay = {did: patient_haystack(p) for did, p in self.patients.items()}

    def save(self):
        data = {"version": 1, "full_at": self.full_at, "synced_at": self.synced_at,
                "patients": list(self.patients.values()), "source": self.source}
        tmp = CACHE_FILE.with_suffix(".tmp")
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(dpapi_protect(json.dumps(data).encode("utf-8")))
        os.replace(tmp, CACHE_FILE)

    def empty(self):
        return not self.patients

    def full_due(self, hours):
        return self.empty() or time.time() - self.full_at > max(1, hours) * 3600

    def update_due(self, minutes):
        return time.time() - self.synced_at > max(1, minutes) * 60

    def upsert(self, p):
        """Add or replace one patient (e.g. one just read from drchrono)."""
        if not p or "id" not in p:
            return
        s = slim_patient(p)
        with self.write_lock:                          # readers take list() snapshots, so in-place is safe
            self.patients[s["id"]] = s
            self.hay[s["id"]] = patient_haystack(s)

    def items(self):
        """Search-list items, sorted by name."""
        ordered = sorted(list(self.patients.values()), key=lambda p: ((p.get("last_name") or "").lower(),
                                                                (p.get("first_name") or "").lower()))
        hay = self.hay
        return [{"patient": p, "hay": hay.get(p["id"]) or patient_haystack(p)} for p in ordered]

    def refresh(self, auth, full=False, full_hours=24, progress=None):
        """Download changes (or everything) from drchrono into the saved list. Returns how many came back."""
        with self.refresh_lock:
            started = time.time()
            full = full or self.full_due(full_hours)
            since = None
            if not full:
                since = (datetime.fromtimestamp(self.synced_at, timezone.utc)
                         - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")   # a day of overlap covers time-zone slop

            def note(n):
                self.progress = (f"downloading the patient list from drchrono: {n} so far..." if full
                                 else "checking drchrono for changed patients...")
                if progress:
                    progress(self.progress)

            try:
                rows = fetch_patients(auth, since, on_page=note)
            except requests.HTTPError as e:
                if since and e.response is not None and e.response.status_code == 400:
                    log.warning("drchrono did not accept the 'since' filter; downloading the full list")
                    full, rows = True, fetch_patients(auth, None, on_page=note)
                else:
                    raise
            finally:
                self.progress = ""
            slim = [slim_patient(r) for r in rows if "id" in r]
            with self.write_lock:
                merged = {} if full else dict(self.patients)
                merged.update({p["id"]: p for p in slim})
                self.patients = merged                   # swapped in whole; readers never see a half-updated list
                self._reindex()
            if full:
                self.full_at = started
            self.synced_at = started
            self.save()
            log.info("Patient list %s: %d received, %d saved", "downloaded in full" if full else "updated",
                     len(slim), len(self.patients))
            return len(slim)


def load_secrets():
    try:
        return json.loads(dpapi_unprotect(SECRETS_FILE.read_bytes()).decode("utf-8"))
    except Exception:
        return {}


def save_secrets(data):
    SECRETS_FILE.write_bytes(dpapi_protect(json.dumps(data).encode("utf-8")))


def load_state():
    state = {"queue": [], "sent": {}, "failed": {}}
    try:
        state.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    if not isinstance(state.get("failed"), dict):
        state["failed"] = {}
    return state


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


# --------------------------------------------------------------------------
# drchrono OAuth2 + API
# --------------------------------------------------------------------------
class AuthError(Exception):
    pass


class ForbiddenError(Exception):
    """drchrono accepted the sign-in but refused a request (permissions / scopes)."""


class RateLimitError(requests.RequestException):
    """HTTP 429: DrChrono's call limit was reached. Wait; retrying only extends the block."""


_rate = {"until": 0.0}                 # no DrChrono calls before this time
_ids_cache = {}                        # doctor / office id lists (they rarely change)


class Auth:
    def __init__(self):
        self.s = load_secrets()
        self._lock = threading.Lock()      # the worker and the patient window both refresh tokens

    def configured(self):
        return bool(self.s.get("client_id") and self.s.get("client_secret"))

    def signed_in(self):
        return self.configured() and bool(self.s.get("refresh_token"))

    def _token_request(self, data):
        data = dict(data, client_id=self.s["client_id"], client_secret=self.s["client_secret"])
        r = requests.post(TOKEN_URL, data=data, timeout=30)
        if r.status_code in (404, 405):                    # address not served: nothing was redeemed, safe to try the other
            r = requests.post(TOKEN_URL_ALT, data=data, timeout=30)
        if r.status_code in (400, 401):
            raise AuthError(f"drchrono rejected the credentials (HTTP {r.status_code}).")
        r.raise_for_status()
        j = r.json()
        self.s.update(access_token=j["access_token"], refresh_token=j["refresh_token"],
                      scope=j.get("scope", self.s.get("scope")), issued_at=time.time(),
                      expires_at=time.time() + int(j.get("expires_in", 172800)) - 300)
        save_secrets(self.s)

    def token(self, force_refresh=False, failed=None):
        """
        The access token, refreshed when expired. force_refresh after a 401: pass the token that
        was refused as `failed`; if another thread has already refreshed, the new one is used and
        the refresh token is NOT redeemed a second time.
        """
        if not self.signed_in():
            raise AuthError("Not signed in to drchrono.")
        with self._lock:
            already = force_refresh and failed and failed != self.s.get("access_token")
            if not already and (force_refresh or time.time() >= self.s.get("expires_at", 0)):
                self._token_request({"grant_type": "refresh_token", "refresh_token": self.s["refresh_token"]})
            return self.s["access_token"]

    def authorize(self, port, scope, timeout=300):
        """Interactive sign-in: opens the browser, waits for drchrono's redirect on localhost."""
        import webbrowser
        state = secrets.token_urlsafe(16)
        redirect = f"http://127.0.0.1:{port}/callback"
        box = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                box["q"] = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<h3>Signed in to drchrono. You can close this tab.</h3>")

            def log_message(self, *args):
                pass

        try:
            server = HTTPServer(("127.0.0.1", port), Handler)
        except OSError as e:
            raise AuthError(f"Could not listen on port {port}: {e}")
        server.timeout = 2
        q = {"response_type": "code", "client_id": self.s["client_id"],
             "redirect_uri": redirect, "state": state}
        if scope:                                          # None = leave it out = everything the user may do
            q["scope"] = scope
        url = f"{API}/o/authorize/?" + urlencode(q)
        webbrowser.open(url)
        deadline = time.time() + timeout
        try:
            while "q" not in box and time.time() < deadline:
                server.handle_request()
        finally:
            server.server_close()
        q = box.get("q")
        if not q:
            raise AuthError("Timed out waiting for the drchrono sign-in.")
        if "error" in q:
            raise AuthError(f"drchrono sign-in was refused: {q['error']}")
        if q.get("state") != state or "code" not in q:
            raise AuthError("Unexpected sign-in response.")
        self._token_request({"grant_type": "authorization_code", "code": q["code"],
                             "redirect_uri": redirect})


def api_get(auth, url, params=None):
    if time.time() < _rate["until"]:
        raise RateLimitError(f"DrChrono's call limit was reached; waiting "
                             f"{int((_rate['until'] - time.time()) / 60) + 1} more minute(s).")
    refreshed = False
    while True:
        tok = auth.token()
        r = requests.get(url, params=params, timeout=(10, 60), headers={"Authorization": f"Bearer {tok}"})
        if r.status_code == 401:                           # sign-in: refresh once, then a person must sign in
            if refreshed:
                raise AuthError("drchrono rejected the access token.")
            auth.token(force_refresh=True, failed=tok)
            refreshed = True
            continue
        if r.status_code == 403:                           # permissions of the account that approved the app
            path = urlparse(url).path
            detail = (r.text or "").strip().replace("\n", " ")[:200]
            log.warning("drchrono returned 403 for %s: %s", path, detail)
            raise ForbiddenError(
                f"drchrono refused the request for {path}.\n"
                f"drchrono said: {detail or '(no details)'}\n\n"
                "The sign-in itself is fine. The DrChrono user who approved this app is not allowed "
                "to do this (a missing permission on that user, or a permission that was not approved "
                "at sign-in). Sign in again with an account that has the permission - for example the "
                "same DrChrono user your other DrChrono program was approved with - and approve "
                "everything listed.")
        if r.status_code == 429:                           # do not retry: it only extends the block
            try:
                wait = int(r.headers.get("Retry-After", "60"))
            except ValueError:
                wait = 60
            _rate["until"] = time.time() + max(wait, 1)
            log.warning("drchrono call limit reached (429); no calls for %d s", wait)
            raise RateLimitError(f"DrChrono's call limit was reached; waiting {wait // 60 + 1} minute(s).")
        r.raise_for_status()
        return r.json() if r.content else {}


def api_list(auth, url, params=None, on_page=None):
    out = []
    while url:
        j = api_get(auth, url, params)
        out.extend(j["results"] if j.get("results") is not None else (j.get("data") or []))
        url, params = j.get("next"), None
        if on_page:
            on_page(len(out))
    return out


def _try_ids(auth, path, key="id"):
    """IDs from a small drchrono list endpoint (remembered); empty if it is not readable."""
    if path in _ids_cache:
        return _ids_cache[path]
    try:
        ids = [r[key] for r in api_list(auth, f"{API}{path}", {"page_size": 100}) if key in r]
    except RateLimitError:
        raise
    except (ForbiddenError, requests.RequestException):
        return []
    _ids_cache[path] = ids
    return ids


def fetch_appointments(auth, day):
    """
    Appointments for one date (YYYY-MM-DD) - this is drchrono's calendar (the calendar:read
    permission covers it). Tries the plain date query first; if drchrono refuses, retries
    filtered by the practice's doctor(s) and then by office(s), which some accounts need.
    """
    url = f"{API}/api/appointments"
    state = {"forbidden": None, "http": None}

    def attempt(extra):
        try:
            return api_list(auth, url, dict({"page_size": 250}, **extra))
        except ForbiddenError as e:
            state["forbidden"] = state["forbidden"] or e
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code != 400:
                raise
            state["http"] = e
            log.warning("drchrono did not accept appointment query %s", sorted(extra))
        return None

    for extra in ({"date": day}, {"date_range": f"{day}/{day}"}):
        rows = attempt(extra)
        if rows is not None:
            return rows
    if state["forbidden"]:
        doctors = []
        try:
            cur = api_get(auth, f"{API}/api/users/current")
            if cur.get("doctor"):
                doctors.append(cur["doctor"])
        except (ForbiddenError, requests.RequestException):
            pass
        doctors += [d for d in _try_ids(auth, "/api/doctors") if d not in doctors]
        for d in doctors:
            rows = attempt({"date": day, "doctor": d})
            if rows is not None:
                log.info("Appointments readable with the doctor filter (doctor %s)", d)
                return rows
        merged, got = {}, False
        for o in _try_ids(auth, "/api/offices"):
            rows = attempt({"date": day, "office": o})
            if rows is not None:
                got = True
                log.info("Appointments readable with the office filter (office %s)", o)
                merged.update({r.get("id", id(r)): r for r in rows})
        if got:
            return list(merged.values())
        raise state["forbidden"]
    if state["http"]:
        raise state["http"]
    return []


# --------------------------------------------------------------------------
# drchrono "Calendar Sync" link (Account > Account Settings > Services).
# An iCalendar feed meant for Google Calendar. For privacy drchrono puts only the
# office, exam room, the patient's chart ID and the duration in each event, so the
# chart ID is matched against the saved patient list. Needs no API permission.
# --------------------------------------------------------------------------
def _ics_unfold(text):
    out = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] in (" ", "\t") and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def _ics_unescape(v):
    """iCalendar text escapes: backslash-n is a newline; backslash before , ; or backslash is literal."""
    return re.sub(r"\\([nN,;\\])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), v)


def _ics_time(value, params):
    """Local naive datetime for a DTSTART/DTEND value (UTC 'Z', TZID=..., floating or all-day)."""
    v = value.strip()
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", v):
        return datetime.strptime(v[:8], "%Y%m%d")
    utc = v.endswith("Z")
    dt = datetime.strptime(v.rstrip("Z")[:15], "%Y%m%dT%H%M%S")
    if utc:
        return dt.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
    tzid = params.get("TZID")
    if tzid:
        try:
            from zoneinfo import ZoneInfo
            return dt.replace(tzinfo=ZoneInfo(tzid.strip('"'))).astimezone().replace(tzinfo=None)
        except Exception:
            pass                                   # unknown zone name: treat as local time
    return dt


def parse_ics(text):
    """VEVENTs as dicts: start, end (local naive datetimes), summary, description, location, status, uid."""
    events, cur = [], None
    for line in _ics_unfold(text):
        if line == "BEGIN:VEVENT":
            cur = {}
            continue
        if line == "END:VEVENT":
            if cur is not None and cur.get("start"):
                events.append(cur)
            cur = None
            continue
        if cur is None or ":" not in line:
            continue
        head, value = line.split(":", 1)
        name, *ps = head.split(";")
        params = dict(p.split("=", 1) for p in ps if "=" in p)
        name = name.upper()
        try:
            if name == "DTSTART":
                cur["start"] = _ics_time(value, params)
            elif name == "DTEND":
                cur["end"] = _ics_time(value, params)
            elif name == "DURATION":
                m = re.fullmatch(r"P(?:T)?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value.strip())
                if m:
                    cur["minutes"] = int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
            elif name in ("SUMMARY", "DESCRIPTION", "LOCATION", "STATUS", "UID"):
                cur[name.lower()] = _ics_unescape(value)
        except ValueError:
            continue
    return events


def _norm_chart(x):
    return re.sub(r"[^0-9a-z]", "", str(x or "").lower())


def feed_appointments(url, day, patients):
    """
    Appointments for one date from the Calendar Sync link, in the same shape as the API's.
    patients: {drchrono id: patient}. Returns (appointments, chart IDs that matched no patient).
    """
    r = requests.get(url, timeout=60)
    if r.status_code in (401, 403, 404, 410):
        raise ForbiddenError(f"drchrono refused the Calendar Sync link (HTTP {r.status_code}). "
                             "Copy it again from Account > Account Settings > Services.")
    r.raise_for_status()
    if "BEGIN:VCALENDAR" not in r.text[:2000]:
        raise ForbiddenError("The Calendar Sync link did not return a calendar. "
                             "Copy it again from Account > Account Settings > Services.")
    by_chart = {}
    for did, p in patients.items():
        c = _norm_chart(p.get("chart_id"))
        if c:
            by_chart.setdefault(c, did)
    want = datetime.strptime(day, "%Y-%m-%d").date()
    appts, unmatched = [], []
    for ev in parse_ics(r.text):
        if ev["start"].date() != want:
            continue
        text = " ".join(ev.get(k) or "" for k in ("summary", "description", "location"))
        tokens = [t for t in re.split(r"[\s,;:|()\[\]#/]+", text) if t]
        # the longest token that is a known chart ID; 1-2 characters are room/office numbers, not charts
        hits = sorted((t for t in tokens if len(_norm_chart(t)) >= 3 and _norm_chart(t) in by_chart),
                      key=lambda t: -len(_norm_chart(t)))
        did = by_chart[_norm_chart(hits[0])] if hits else None
        if not did:
            digits = [t for t in tokens if re.search(r"\d", t)]
            unmatched.append(max(digits, key=len) if digits else "?")
            continue
        minutes = ev.get("minutes")
        if minutes is None and ev.get("end"):
            minutes = int((ev["end"] - ev["start"]).total_seconds() // 60)
        where = (ev.get("location") or "").strip()
        status = "Cancelled" if (ev.get("status") or "").upper() == "CANCELLED" else ""
        appts.append({"id": ev.get("uid") or f"feed-{len(appts)}", "patient": did,
                      "scheduled_time": ev["start"].strftime("%Y-%m-%dT%H:%M:%S"),
                      "duration": minutes, "status": status,
                      "reason": where or "(from Calendar Sync)"})
    return appts, unmatched


_profiles = {"at": 0.0, "map": {}}


def fetch_profiles(auth):
    """Appointment profiles (the visit types): {id: {name, duration, ...}}. Remembered for an hour."""
    if _profiles["map"] and time.time() - _profiles["at"] < 3600:
        return _profiles["map"]
    try:
        rows = api_list(auth, f"{API}/api/appointment_profiles", {"page_size": 250})
    except (AuthError, ForbiddenError, requests.RequestException) as e:
        log.warning("Could not read appointment profiles (%s); using appointment reason text instead",
                    type(e).__name__)
        return _profiles["map"]                            # an older copy is better than none
    _profiles.update(at=time.time(), map={r["id"]: r for r in rows if "id" in r})
    return _profiles["map"]


def fetch_patient(auth, did):
    try:
        return api_get(auth, f"{API}/api/patients/{did}")
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return None
        raise


_summary = {"ok": None}      # None: not tried yet; False: drchrono refused it, use /api/patients


def fetch_patients(auth, since=None, on_page=None):
    """
    All patients, or only those changed since an ISO timestamp. Uses drchrono's lighter
    patient-summary list when the sign-in includes that permission (much less data per
    patient, so the first download is faster); otherwise the full patient list.
    """
    params = {"page_size": 250}
    if since:
        params["since"] = since
    granted = ((getattr(auth, "s", None) or {}).get("scope") or "").split()
    if "patients:summary:read" in granted and _summary["ok"] is not False:
        why = None
        try:
            rows = api_list(auth, f"{API}/api/patients_summary", params, on_page=on_page)
            if not rows or all(k in rows[0] for k in ("id", "chart_id", "last_name", "date_of_birth")):
                _summary["ok"] = True
                return rows
            why = "unexpected fields"
        except ForbiddenError:
            why = "permission refused"
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            if code not in (400, 404) or (code == 400 and since and _summary["ok"]):
                raise
            why = f"HTTP {code}"
        _summary["ok"] = False
        log.warning("Patient summary list not usable (%s); using the full patient list instead", why)
    return api_list(auth, f"{API}/api/patients", params, on_page=on_page)


def run_diagnostics(auth, cfg):
    """Probe each drchrono request the app makes. Output has statuses, counts and the
    signed-in staff user only: no patient information."""
    lines = [f"Run at {datetime.now().isoformat(timespec='seconds')}",
             f"Scope requested: {merge_scopes(cfg['oauth_scope']) or 'all (scope left out)'}",
             f"Scope granted by drchrono: {auth.s.get('scope') or '(drchrono did not report one)'}"]
    issued = auth.s.get("issued_at")
    lines.append(f"Token last issued/refreshed: {int((time.time() - issued) / 60)} minutes ago"
                 if issued else "Token last issued/refreshed: unknown (signed in with an older version)")
    if not auth.signed_in():
        lines.append("Not signed in yet: use 'Sign in / update drchrono credentials...' first.")
        return lines
    today = datetime.now().date().isoformat()

    def probe(label, url, params=None):
        """Logs the HTTP status; returns the parsed JSON (or None)."""
        try:
            r = requests.get(url, params=params, timeout=60,
                             headers={"Authorization": f"Bearer {auth.token()}"})
        except (AuthError, requests.RequestException) as e:
            lines.append(f"{label}: ERROR {e}")
            return None
        line = f"{label}: HTTP {r.status_code}"
        j = None
        if r.ok:
            try:
                j = r.json()
            except ValueError:
                j = None
            if label == "current user" and isinstance(j, dict):
                keep = {k: j.get(k) for k in ("username", "is_doctor", "is_staff", "practice_group", "doctor")
                        if k in j}
                line += f"  {keep}"
            elif isinstance(j, dict) and "results" in j:
                line += f"  ({len(j['results'])} returned on the first page)"
        else:
            line += "  " + (r.text or "").strip().replace("\n", " ")[:200]
        lines.append(line)
        return j

    cur = probe("current user", f"{API}/api/users/current")
    a1 = probe("appointments (date)", f"{API}/api/appointments", {"date": today, "page_size": 5})
    a2 = probe("appointments (date_range)", f"{API}/api/appointments",
               {"date_range": f"{today}/{today}", "page_size": 5})
    doctor = cur.get("doctor") if isinstance(cur, dict) else None
    a3 = None
    if doctor:
        a3 = probe(f"appointments (date + doctor={doctor})", f"{API}/api/appointments",
                   {"date": today, "doctor": doctor, "page_size": 5})
    docs = probe("doctors", f"{API}/api/doctors", {"page_size": 5})
    offs = probe("offices", f"{API}/api/offices", {"page_size": 5})
    a4 = None
    first_office = ((offs or {}).get("results") or [{}])[0].get("id") if isinstance(offs, dict) else None
    if first_office:
        a4 = probe(f"appointments (date + office={first_office})", f"{API}/api/appointments",
                   {"date": today, "office": first_office, "page_size": 5})
    probe("appointment profiles", f"{API}/api/appointment_profiles", {"page_size": 5})
    probe("patients", f"{API}/api/patients", {"page_size": 1})
    if "patients:summary:read" in (auth.s.get("scope") or "").split():
        probe("patient summary (lighter list)", f"{API}/api/patients_summary", {"page_size": 1})
    else:
        lines.append("patient summary (lighter list): not requested yet - it is asked for at the next sign-in")
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
    probe("patients (changed since yesterday)", f"{API}/api/patients", {"since": yesterday, "page_size": 1})
    feed = auth.s.get("calendar_feed_url")
    if feed:
        try:
            r = requests.get(feed, timeout=60)
            n = len([e for e in parse_ics(r.text) if e["start"].date() == datetime.now().date()]) if r.ok else 0
            lines.append(f"calendar sync link: HTTP {r.status_code}  ({n} event(s) today)")
        except requests.RequestException as e:
            lines.append(f"calendar sync link: ERROR {type(e).__name__}")
    else:
        lines.append("calendar sync link: not set (tray menu > Set drchrono Calendar Sync link...)")
    if all(x is None for x in (a1, a2, a3, a4)):
        lines.append("")
        lines.append("Result: the sign-in works (other requests succeed) but DrChrono answers 403 for "
                     "appointments. 403 means the DrChrono user who approved this app is not allowed to read "
                     "them, or a permission was not approved at sign-in. Sign in again with the same DrChrono "
                     "user your other DrChrono program was approved with and approve everything listed. "
                     "If it still fails, set \"oauth_scope\": \"all\" in config.json and sign in once more.")
    return lines


# --------------------------------------------------------------------------
# UI helpers
# --------------------------------------------------------------------------
def credentials_dialog(current, port):
    import tkinter as tk
    out = {}
    root = tk.Tk()
    root.title("drchrono sign-in - Optos sync")
    root.attributes("-topmost", True)
    root.resizable(False, False)
    tk.Label(root, justify="left", text=(
        "Enter this app's drchrono API credentials (drchrono > Account > API).\n"
        f"Register this redirect URI there:  http://127.0.0.1:{port}/callback\n"
        "Leave the secret blank to keep the saved one.")
    ).grid(row=0, column=0, columnspan=2, padx=12, pady=(12, 8), sticky="w")
    tk.Label(root, text="Client ID").grid(row=1, column=0, padx=12, sticky="e")
    e_id = tk.Entry(root, width=50)
    e_id.insert(0, current.get("client_id", ""))
    e_id.grid(row=1, column=1, padx=12, pady=3)
    tk.Label(root, text="Client secret").grid(row=2, column=0, padx=12, sticky="e")
    e_sec = tk.Entry(root, width=50, show="*")
    e_sec.grid(row=2, column=1, padx=12, pady=3)

    def ok():
        out["client_id"] = e_id.get().strip()
        out["client_secret"] = e_sec.get().strip()
        root.destroy()

    row = tk.Frame(root)
    row.grid(row=3, column=0, columnspan=2, pady=12)
    tk.Button(row, text="Save and sign in", width=16, command=ok).pack(side="left", padx=6)
    tk.Button(row, text="Cancel", width=10, command=root.destroy).pack(side="left", padx=6)
    root.mainloop()
    return out if out.get("client_id") else None


def run_blocking(fn, *args):
    """Run a Tk dialog in its own thread (Tk must live and die in one thread)."""
    box = {}

    def target():
        try:
            box["r"] = fn(*args)
        except Exception:
            log.exception("dialog failed")

    t = threading.Thread(target=target)
    t.start()
    t.join()
    return box.get("r")


class ListTab:
    """One tab of the patient window: a searchable list with a 'Sync selected now' button."""

    def __init__(self, app, root, parent, columns, load_fn, row_fn, extra_filter=None,
                 select_all=False, on_forbidden=None, cached_fn=None, note_fn=None):
        import tkinter as tk
        from tkinter import ttk
        self.app, self.root = app, root
        self.load_fn, self.row_fn, self.extra_filter = load_fn, row_fn, extra_filter
        self.on_forbidden = on_forbidden
        self.cached_fn, self.note_fn = cached_fn, note_fn   # saved list shown instantly / extra info text
        self.progress = ""
        self._after = None
        self.busy_widgets = []
        self.items, self.by_id, self.box = [], {}, {}
        self.loading = self.loaded = self.again = False

        self.frame = ttk.Frame(parent)
        self.top = ttk.Frame(self.frame, padding=8)
        self.top.pack(fill="x")
        ttk.Label(self.top, text="Search:").pack(side="left")
        self.query = tk.StringVar()
        self.entry = ttk.Entry(self.top, textvariable=self.query, width=28)
        self.entry.pack(side="left", padx=6)
        self.refresh_btn = ttk.Button(self.top, text="Refresh list", command=lambda: self.load(True))
        self.refresh_btn.pack(side="left")
        self.busy_widgets.append(self.refresh_btn)

        mid = ttk.Frame(self.frame, padding=(8, 0))
        mid.pack(fill="both", expand=True)
        cols = list(columns) + [("status", "Optos sync status", 330)]
        self.tree = ttk.Treeview(mid, columns=[c[0] for c in cols], show="headings", selectmode="extended")
        for cid, title, width in cols:
            self.tree.heading(cid, text=title)
            self.tree.column(cid, width=width, anchor="w")
        scroll = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        self.info = tk.StringVar(value="")
        bottom = ttk.Frame(self.frame, padding=8)
        bottom.pack(fill="x")
        ttk.Label(bottom, textvariable=self.info).pack(side="left")
        self.sync_btn = ttk.Button(bottom, text="Sync selected now", command=self.sync_selected)
        self.sync_btn.pack(side="right")
        if select_all:
            ttk.Button(bottom, text="Select all shown", command=self.select_all).pack(side="right", padx=8)
        self.query.trace_add("write", lambda *a: self.schedule_fill())

    def schedule_fill(self):
        """Wait for a short pause in typing before re-filtering."""
        if self._after:
            try:
                self.root.after_cancel(self._after)
            except Exception:
                pass
        self._after = self.root.after(120, self.fill)

    def set_items(self, items):
        self.items = items
        self.by_id = {str(it["patient"]["id"]): it for it in items}
        self.fill()

    def visible(self):
        items = filter_items(self.items, self.query.get())
        if self.extra_filter:
            items = [it for it in items if self.extra_filter(it)]
        return items

    def fill(self):
        items = self.visible()
        keep = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        for it in items[:MAX_ROWS]:
            p = it["patient"]
            self.tree.insert("", "end", iid=str(p["id"]),
                             values=tuple(self.row_fn(it)) + (self.app.manual_status(p),))
        self.tree.selection_set([i for i in keep if self.tree.exists(i)])
        more = f" - showing the first {MAX_ROWS}, type more to narrow the list" if len(items) > MAX_ROWS else ""
        note = self.note_fn() if self.note_fn else ""
        self.info.set(f"{len(items)} shown" + (f" of {len(self.items)}" if len(items) != len(self.items) else "")
                      + more + (f"  |  {note}" if note else ""))

    def load(self, force=False):
        if self.loading:
            self.again = True
            return
        self.loading = True
        for w in self.busy_widgets:
            w.state(["disabled"])
        showing_saved = False
        if not self.loaded and self.cached_fn:
            saved = self.cached_fn()
            if saved:
                self.set_items(saved)
                showing_saved = True
        self.progress = ""
        if not showing_saved:
            self.info.set("Loading from drchrono...")
        elif self.note_fn:
            self.info.set(self.info.get() + "  |  checking drchrono for changes...")

        def work():
            try:
                self.box["items"] = self.load_fn(force, lambda t: setattr(self, "progress", t))
            except ForbiddenError as e:
                self.box["forbidden"] = True
                self.box["error"] = str(e).split("\n")[0]
            except (AuthError, requests.RequestException) as e:
                self.box["error"] = "Could not load from drchrono: " + str(e).split("\n")[0]
            except Exception:
                log.exception("list load failed")
                self.box["error"] = "Unexpected error - see sync.log"

        threading.Thread(target=work, daemon=True).start()

    def pump(self):
        done = False
        shared = self.progress or (getattr(self.app.cache, "progress", "") if self.cached_fn else "")
        if self.loading and shared and "items" not in self.box and "error" not in self.box:
            shown = f"{len(self.items)} saved patients shown  |  " if self.items else ""
            self.info.set(shown + shared[0].upper() + shared[1:])
        if "items" in self.box:
            self.loaded = done = True
            self.set_items(self.box.pop("items"))
        elif "error" in self.box:
            err = self.box.pop("error")
            forbidden = self.box.pop("forbidden", False)
            done = True
            self.info.set(err)
            if forbidden and self.on_forbidden:
                self.on_forbidden(err)
        if done:
            self.loading = False
            for w in self.busy_widgets:
                w.state(["!disabled"])
            if self.again:
                self.again = False
                self.load(False)

    def refresh_status(self):
        for iid in self.tree.get_children():
            it = self.by_id.get(iid)
            if it:
                self.tree.set(iid, "status", self.app.manual_status(it["patient"]))

    def select_all(self):
        self.tree.selection_set(self.tree.get_children())

    def sync_selected(self):
        from tkinter import messagebox
        chosen = [self.by_id[i]["patient"] for i in self.tree.selection() if i in self.by_id]
        if not chosen:
            messagebox.showinfo("Sync", "Select one or more patients first.", parent=self.root)
            return
        if not messagebox.askyesno(
                "Sync to Optos",
                f"Send {len(chosen)} patient(s) to Optos now?\n\nScheduler opens each patient's record "
                "one at a time and this app confirms it automatically. If the patient already exists "
                "in Optos, the record is updated with the current drchrono details.", parent=self.root):
            return
        added = self.app.queue_manual(chosen)
        skipped = len(chosen) - added
        note = f" ({skipped} skipped: already waiting or no chart ID)" if skipped else ""
        self.info.set(f"{added} patient(s) queued{note}; they are sent one at a time.")
        self.refresh_status()


def patient_window(app):
    """Main window: appointments for a chosen day, plus an all-patients search tab."""
    import tkinter as tk
    from tkinter import ttk, messagebox

    root = tk.Tk()
    root.title("Optos sync - choose patients to send to Optos")
    root.geometry("1240x660")
    state = {"day": datetime.now().date(), "warned": False}
    show_cancelled = tk.BooleanVar(value=not app.cfg["hide_cancelled"])
    view = tk.StringVar(value="all" if app.cfg.get("schedule_view") == "all" else "new")
    day_text = tk.StringVar()

    notebook = ttk.Notebook(root)
    notebook.pack(fill="both", expand=True)

    def load_appointments(force, progress=None):
        appts, profiles, note = app.read_schedule(state["day"].isoformat(), progress)
        groups = group_appointments(appts, profiles, app.cfg["new_patient_match"])
        # visit types unknown (Calendar Sync link, or profiles unreadable and no reason text): show everyone
        state["no_types"] = bool(groups) and not any(g["type"] for g in groups) or bool(note)
        if state["no_types"]:
            note = (note + "; " if note else "") + "visit types unavailable, so all appointments are shown"
        state["note"] = note
        app.refresh_patient_cache(quiet=True)            # cheap: only recent changes
        patients = app.get_patients([g["did"] for g in groups], force)
        items = []
        for g in groups:
            if g["did"] in patients:
                g["patient"] = patients[g["did"]]
                items.append(g)
        return items

    full_next = {"v": False}

    def load_all(force, progress=None):
        full, full_next["v"] = full_next["v"], False
        app.refresh_patient_cache(full=full, progress=progress)
        return app.cache.items()

    def cache_note():
        c = app.cache
        if not c.synced_at:
            return ""
        mins = int((time.time() - c.synced_at) / 60)
        return "saved list updated " + ("just now" if mins < 1 else f"{mins} min ago" if mins < 120
                                        else f"{mins // 60} h ago")

    def appointments_unavailable(message):
        notebook.select(all_tab.frame)
        if not state["warned"]:
            state["warned"] = True
            messagebox.showinfo(
                "Appointments unavailable",
                "Today's appointments could not be read:\n\n" + message +
                "\n\nYou can still find any patient on the 'All patients' tab, and "
                "'Run connection test' in the tray menu shows exactly which requests are refused.",
                parent=root)

    def pcol(key):
        return lambda it: it["patient"].get(key) or ""

    appts_tab = ListTab(
        app, root, notebook,
        [("time", "Time", 80), ("name", "Patient", 220), ("chart", "Chart ID", 110),
         ("dob", "Date of birth", 100), ("type", "Appointment type", 190), ("appt", "Appt status", 100)],
        load_appointments,
        lambda it: (it["time"], display_name(it["patient"]), pcol("chart_id")(it), pcol("date_of_birth")(it),
                    it["type"], it["status"]),
        extra_filter=lambda it: ((show_cancelled.get() or not it["cancelled"])
                                 and (view.get() == "all" or it["new"] or state.get("no_types"))),
        select_all=True, on_forbidden=appointments_unavailable, note_fn=lambda: state.get("note", ""))
    all_tab = ListTab(
        app, root, notebook,
        [("name", "Patient", 260), ("chart", "Chart ID", 120), ("dob", "Date of birth", 110),
         ("gender", "Gender", 80)],
        load_all,
        lambda it: (display_name(it["patient"]), pcol("chart_id")(it), pcol("date_of_birth")(it),
                    pcol("gender")(it)),
        cached_fn=lambda: app.cache.items(), note_fn=cache_note)

    def redownload():
        if messagebox.askyesno("Re-download all patients",
                               "Download the complete patient list from drchrono again?\n\n"
                               "This can take a while for a large practice; search keeps working meanwhile.",
                               parent=root):
            full_next["v"] = True
            all_tab.load(True)

    full_btn = ttk.Button(all_tab.top, text="Re-download all patients", command=redownload)
    full_btn.pack(side="left", padx=8)
    all_tab.busy_widgets.append(full_btn)
    notebook.add(appts_tab.frame, text="  Appointments  ")
    notebook.add(all_tab.frame, text="  All patients (search)  ")

    def set_day(delta=None):
        if delta is None:
            state["day"] = datetime.now().date()
        else:
            state["day"] += timedelta(days=delta)
        day_text.set(state["day"].strftime("%a %b %d, %Y").replace(" 0", " "))
        appts_tab.items, appts_tab.by_id = [], {}
        appts_tab.fill()
        appts_tab.load(False)

    top = appts_tab.top
    ttk.Label(top, text="     Date:").pack(side="left")
    ttk.Button(top, text="<", width=3, command=lambda: set_day(-1)).pack(side="left", padx=(6, 2))
    ttk.Label(top, textvariable=day_text, width=16, anchor="center").pack(side="left")
    ttk.Button(top, text=">", width=3, command=lambda: set_day(1)).pack(side="left", padx=(2, 6))
    ttk.Button(top, text="Today", command=lambda: set_day(None)).pack(side="left")
    def set_view():
        appts_tab.fill()
        try:
            app.cfg = save_config_value("schedule_view", view.get())     # remembered for next time
        except OSError:
            pass

    ttk.Radiobutton(top, text="New patients only", variable=view, value="new",
                    command=set_view).pack(side="left", padx=(14, 2))
    ttk.Radiobutton(top, text="All patients", variable=view, value="all",
                    command=set_view).pack(side="left", padx=(2, 6))
    ttk.Checkbutton(top, text="Show cancelled / no-show", variable=show_cancelled,
                    command=appts_tab.fill).pack(side="left", padx=8)

    footer = ttk.Frame(root, padding=(8, 0, 8, 8))
    footer.pack(fill="x")
    ttk.Button(footer, text="Close", command=root.destroy).pack(side="right")
    queue_text = tk.StringVar()
    ttk.Label(footer, textvariable=queue_text).pack(side="left")

    def clear_queue():
        n = len(app.state["queue"])
        if n == 0 and not app.state["failed"]:
            messagebox.showinfo("Clear queue", "Nothing is waiting to be sent.", parent=root)
            return
        if messagebox.askyesno("Clear waiting queue",
                               f"Remove the {n} patient(s) waiting to be sent to Optos and clear any "
                               "'send failed' marks?\n\nNothing is deleted in Optos or drchrono.", parent=root):
            app.clear_queue()
            appts_tab.refresh_status()
            all_tab.refresh_status()

    ttk.Button(footer, text="Clear waiting queue", command=clear_queue).pack(side="left", padx=12)

    def on_tab(_event=None):
        if notebook.select() == str(all_tab.frame) and not all_tab.loaded and not all_tab.loading:
            all_tab.load(False)

    def pump_all():
        appts_tab.pump()
        all_tab.pump()
        root.after(300, pump_all)

    def status_all():
        n = len(app.state["queue"])
        auto = "Run automatically: ON" + (f" ({app.auto_note})" if app.auto_note else "") \
            if app.cfg.get("run_automatically") else "Run automatically: off (tray menu)"
        queue_text.set(f"Waiting to send to Optos: {n}   |   {auto}"
                       + (f"   |   {app.problem}" if app.problem else ""))
        appts_tab.refresh_status()
        all_tab.refresh_status()
        root.after(2000, status_all)

    def auto_refresh():
        if state["day"] == datetime.now().date() and notebook.select() == str(appts_tab.frame):
            appts_tab.load(False)
        root.after(max(1, int(app.cfg["auto_refresh_minutes"])) * 60000, auto_refresh)

    notebook.bind("<<NotebookTabChanged>>", on_tab)
    root.attributes("-topmost", True)
    root.after(400, lambda: root.attributes("-topmost", False))
    appts_tab.entry.focus_set()
    set_day(None)
    root.after(300, pump_all)
    root.after(2000, status_all)
    root.after(max(1, int(app.cfg["auto_refresh_minutes"])) * 60000, auto_refresh)
    root.mainloop()


# --------------------------------------------------------------------------
# The app
# --------------------------------------------------------------------------
class App:
    def __init__(self):
        self.cfg = load_config()
        self.auth = Auth()
        self.state = load_state()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.declined = False          # sign-in prompt dismissed; do not re-open it automatically
        self.prompting = False
        self.scope_prompted = False
        self.window_open = False
        self.window_autoopened = False
        self.cache = PatientCache.load()     # saved patient list (encrypted file)
        self.fetched = {}              # drchrono id -> time the details were read individually
        self.problem = ""              # short text shown in the window while sending is blocked
        self.scheduler_warned = False
        self.notes_shown = False
        self.cache_thread = None
        self.cache_retry_at = 0
        self.api_refused_until = 0
        self.auto_next = 0
        self.auto_note = ""
        self.status, self.level = "Starting", "amber"
        self.icon = None
        self.lock = threading.Lock()

    # ----- status / persistence
    def set_status(self, text, level="green"):
        if (text, level) == (self.status, self.level):
            return
        self.status, self.level = text, level
        if self.icon:
            try:
                self.icon.icon = make_icon(level)
                self.icon.update_menu()
            except Exception:
                pass

    def persist(self):
        with self.lock:
            save_state(self.state)

    # ----- sign in
    def reauthenticate(self, reason=None):
        """Prompt for credentials and sign in. reason=None skips the Yes/No question."""
        while True:
            if reason:
                if not msgbox("drchrono sign-in problem - Optos sync",
                              f"{reason}\n\nUpdate the drchrono credentials now?", yes_no=True):
                    return False
            creds = run_blocking(credentials_dialog, self.auth.s, self.cfg["redirect_port"])
            if not creds:
                return False
            self.auth.s["client_id"] = creds["client_id"]
            self.auth.s["client_secret"] = creds["client_secret"] or self.auth.s.get("client_secret", "")
            self.auth.s.pop("refresh_token", None)
            self.auth.s["expires_at"] = 0
            try:
                self.auth.authorize(self.cfg["redirect_port"], merge_scopes(self.cfg["oauth_scope"]))
                _profiles.update(at=0.0, map={})           # a different account may see different lists
                _ids_cache.clear()
                self.api_refused_until = 0
                self.auto_next = 0
                log.info("Signed in to drchrono; granted scope: %s", self.auth.s.get("scope") or "(not reported)")
                return True
            except (AuthError, requests.RequestException) as e:
                log.warning("Sign-in failed: %s", e)
                reason = f"Sign-in failed: {e}"

    def start_login_prompt(self, reason):
        """Prompt in a background thread so sending never waits on a person."""
        if self.prompting:
            return
        self.prompting = True
        threading.Thread(target=self._login_flow, args=(reason,), daemon=True).start()

    def _login_flow(self, reason):
        try:
            if self.reauthenticate(reason):
                self.declined = False          # scope_prompted stays set: never loop on a scope drchrono won't grant
                self.set_status("Signed in", "green")
                self.wake.set()
            else:
                self.declined = True
                self.set_status("Signed out - use the tray menu to sign in", "red")
        finally:
            self.prompting = False

    def manual_signin(self):
        self.declined = False
        self.start_login_prompt(None)

    # ----- patient window support
    def manual_status(self, p):
        did = p.get("id")
        if any(i["did"] == did for i in list(self.state["queue"])):
            return "Waiting to send to Optos" + (f" - {self.problem}" if self.problem else "")
        if str(did) in self.state["failed"]:
            return "Last send failed - select and sync again"
        sent = self.state["sent"].get(str(did))
        if sent:
            if not sent_matches(sent, p, self.cfg["default_practitioner"]):
                return "Sent - details changed in drchrono since (sync again to update Optos)"
            return "Sent to Optos"
        return "Not sent"

    def queue_manual(self, patients, source="manual"):
        """Queue the chosen drchrono patients; they are sent one at a time."""
        added = 0
        for p in patients:
            built = build_select_patient_arg(p)
            if not built or any(i["did"] == p["id"] for i in self.state["queue"]):
                continue
            self.state["queue"].append({"did": p["id"], "id": built[0], "attempts": 0, "retry_at": 0,
                                        "source": source})
            self.state["failed"].pop(str(p["id"]), None)
            added += 1
        if added:
            log.info("Queued %d patient(s) (%s)", added, source)
        self.persist()
        self.wake.set()
        return added

    # ----- automatic mode
    def toggle_auto(self):
        on = not self.cfg.get("run_automatically")
        self.cfg = save_config_value("run_automatically", on)
        self.auto_next = 0
        self.auto_note = ""
        log.info("Run automatically switched %s", "ON" if on else "OFF")
        self.wake.set()

    def auto_check(self):
        """
        Automatic mode: look at today's schedule and queue new-patient appointments that have not
        been sent (or whose details changed since). Patients whose last send failed are left for a
        person to re-send from the window, so a broken send is never retried for ever.
        """
        if not self.cfg.get("run_automatically") or time.time() < self.auto_next:
            return
        self.auto_next = time.time() + max(1, int(self.cfg["auto_check_minutes"])) * 60
        try:
            appts, profiles, note = self.read_schedule(datetime.now().date().isoformat())
            groups = [g for g in group_appointments(appts, profiles, self.cfg["new_patient_match"])
                      if g["new"] and not g["cancelled"]]
            patients = self.get_patients([g["did"] for g in groups])
        except AuthError as e:
            if not self.declined:
                self.start_login_prompt(f"drchrono rejected the saved sign-in.\n\n{e}")
            return
        except ForbiddenError:
            self.auto_note = "automatic mode cannot read appointments (permission refused)"
            self.auto_next = time.time() + 900
            self.set_status("Automatic mode: DrChrono refused the appointment list", "red")
            return
        except requests.RequestException as e:
            self.auto_note = f"automatic check failed ({type(e).__name__}); will retry"
            return
        todo = [p for p in patients.values()
                if self.manual_status(p).startswith(("Not sent", "Sent - details changed"))]
        if note:                                           # Calendar Sync link in use: it carries no visit types
            self.auto_note = "automatic mode needs the appointments list from the DrChrono API (visit types)"
            return
        self.auto_note = f"last automatic check {datetime.now().strftime('%I:%M %p').lstrip('0')}: " \
                         f"{len(groups)} new-patient appointment(s) today"
        if self.level == "red" and self.status.startswith("Automatic mode"):
            self.set_status("Ready", "green")
        if todo:
            n = self.queue_manual(todo, source="automatic")
            log.info("Automatic check: %d new-patient appointment(s) today, %d queued", len(groups), n)

    def get_patients(self, ids, force=False):
        """Patient details for the given drchrono ids: from the saved list, else read from drchrono."""
        now = time.time()
        out, need = {}, []
        for did in ids:
            hit = self.cache.patients.get(did)
            if hit and not (force and now - self.fetched.get(did, 0) > 5):
                out[did] = hit
            else:
                need.append(did)
        if need:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for did, p in zip(need, pool.map(lambda d: fetch_patient(self.auth, d), need)):
                    if p:
                        self.fetched[did] = now
                        self.cache.upsert(p)
                        out[did] = self.cache.patients[did]
        return out

    def refresh_patient_cache(self, full=False, quiet=False, progress=None):
        """Bring the saved patient list up to date. quiet: only if the last update is older than the interval."""
        if quiet and (self.cache.empty() or not self.cache.update_due(self.cfg["patient_update_minutes"])
                      or self.cache.refresh_lock.locked()):
            return                                         # nothing due, or the background refresh is running
        try:
            self.cache.refresh(self.auth, full=full, full_hours=self.cfg["patient_full_refresh_hours"],
                               progress=progress)
        except AuthError as e:
            if not self.declined:
                self.start_login_prompt(f"drchrono rejected the saved sign-in.\n\n{e}")
            if not quiet:
                raise
        except (ForbiddenError, requests.RequestException) as e:
            log.warning("Patient list update failed: %s", str(e).split("\n")[0])
            if not quiet:
                raise

    def start_cache_refresh(self):
        """Background top-up of the saved list; never blocks sending."""
        if (self.cache_thread and self.cache_thread.is_alive()) or time.time() < self.cache_retry_at:
            return
        due = self.cache.empty() or self.cache.update_due(self.cfg["patient_update_minutes"]) \
            or self.cache.full_due(self.cfg["patient_full_refresh_hours"])
        if not due:
            return
        self.cache_thread = threading.Thread(target=self._bg_refresh, daemon=True)
        self.cache_thread.start()

    def _bg_refresh(self):
        try:
            self.refresh_patient_cache()
        except (AuthError, ForbiddenError, requests.RequestException):
            self.cache_retry_at = time.time() + 300        # already logged; try again in 5 minutes
        except Exception:
            self.cache_retry_at = time.time() + 300
            log.exception("background patient list update failed")

    # ----- schedule
    def read_schedule(self, day, progress=None):
        """
        Appointments for a day: drchrono's appointments API, or, when drchrono refuses it and a
        Calendar Sync link is saved, that calendar feed. Returns (appointments, profiles, note).
        """
        feed = self.auth.s.get("calendar_feed_url")
        if not (feed and time.time() < self.api_refused_until):
            try:
                appts = fetch_appointments(self.auth, day)
                self.api_refused_until = 0
                return appts, fetch_profiles(self.auth), ""
            except ForbiddenError:
                if not feed:
                    raise
                self.api_refused_until = time.time() + 1800     # don't ask the API again for 30 minutes
                log.info("Appointments API refused; using the Calendar Sync link")
        if self.cache.empty():
            self.refresh_patient_cache(full=True, progress=progress)   # chart IDs are matched against it
        appts, unmatched = feed_appointments(feed, day, self.cache.patients)
        if unmatched:                                  # maybe patients added since the last update
            try:
                self.cache.refresh(self.auth, full=False, full_hours=self.cfg["patient_full_refresh_hours"])
            except Exception:
                log.warning("patient list update failed while matching the calendar")
            appts, unmatched = feed_appointments(feed, day, self.cache.patients)
        note = "from drchrono Calendar Sync (shows chart ID, office and room only)"
        if unmatched:
            note += f"; {len(unmatched)} appointment(s) not matched to a patient (chart ID {', '.join(unmatched[:3])})"
            log.warning("Calendar Sync: %d event(s) matched no patient", len(unmatched))
        return appts, {}, note

    def set_calendar_link(self):
        """Tray: paste drchrono's Calendar Sync link (stored encrypted with the sign-in)."""
        def dialog():
            import tkinter as tk
            from tkinter import simpledialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            try:
                return simpledialog.askstring(
                    "drchrono Calendar Sync link",
                    "In drchrono open Account > Account Settings > Services, copy the Calendar Sync URL "
                    "and paste it here.\n\nUse the link of the doctor whose schedule should be shown. "
                    "Leave empty and press OK to remove a saved link.",
                    initialvalue=self.auth.s.get("calendar_feed_url") or "", parent=root)
            finally:
                root.destroy()

        def run():
            url = run_blocking(dialog)
            if url is None:
                return
            url = url.strip().replace("webcal://", "https://", 1)
            if not url:
                self.auth.s.pop("calendar_feed_url", None)
                save_secrets(self.auth.s)
                log.info("Calendar Sync link removed")
                return
            if not url.lower().startswith("https://"):
                msgbox("Calendar Sync link", "That does not look like a link (it should start with https://).")
                return
            try:
                appts, unmatched = feed_appointments(url, datetime.now().date().isoformat(), self.cache.patients)
            except (ForbiddenError, requests.RequestException) as e:
                msgbox("Calendar Sync link", f"The link could not be read:\n\n{e}")
                return
            self.auth.s["calendar_feed_url"] = url
            save_secrets(self.auth.s)
            self.api_refused_until = 0
            log.info("Calendar Sync link saved (%d matched / %d unmatched appointment(s) today)",
                     len(appts), len(unmatched))
            extra = ("" if not self.cache.empty() else
                     "\n\nThe saved patient list is still downloading, so appointments will appear once it finishes.")
            msgbox("Calendar Sync link", f"Saved. Today: {len(appts)} appointment(s) matched to patients"
                   + (f", {len(unmatched)} not matched." if unmatched else ".") + extra)

        threading.Thread(target=run, daemon=True).start()

    # ----- queue control
    def clear_queue(self):
        """Drop everything waiting to be sent and clear 'failed' marks (nothing is changed in Optos)."""
        with self.lock:
            n = len(self.state["queue"])
            self.state["queue"].clear()
            self.state["failed"].clear()
            save_state(self.state)
        self.problem = ""
        self.scheduler_warned = False
        log.info("Queue cleared by user (%d waiting item(s) removed)", n)
        self.set_status("Ready", "green")
        self.wake.set()
        return n

    def _drop(self, item):
        with self.lock:
            if item in self.state["queue"]:
                self.state["queue"].remove(item)

    def choose_scheduler(self):
        """Tray: pick Scheduler.exe in a file dialog and save it to config.json."""
        def dialog():
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            try:
                return filedialog.askopenfilename(
                    parent=root, title="Select Scheduler.exe (or Capture.exe)",
                    initialdir=os.path.dirname(find_scheduler(self.cfg)[0] or DEFAULT_SCHEDULER_PATH),
                    filetypes=[("Optos Scheduler", "*.exe"), ("All files", "*.*")])
            finally:
                root.destroy()

        def run():
            path = run_blocking(dialog)
            if path:
                path = os.path.normpath(path)
                self.cfg = save_config_value("scheduler_path", path)
                self.problem = ""
                self.scheduler_warned = False
                log.info("Scheduler path set to %s", path)
                self.set_status("Ready", "green")
                self.wake.set()

        threading.Thread(target=run, daemon=True).start()

    def open_patient_window(self):
        if self.window_open:
            return
        if not self.auth.signed_in():
            threading.Thread(target=msgbox, args=("Optos sync", "Sign in to drchrono first "
                             "(tray menu > Sign in / update drchrono credentials)."), daemon=True).start()
            return
        self.window_open = True

        def run():
            try:
                patient_window(self)
            except Exception:
                log.exception("patient window failed")
            finally:
                self.window_open = False

        threading.Thread(target=run, daemon=True).start()

    # ----- sending to Optos
    def _attempt_failed(self, item, why):
        item["attempts"] += 1
        item["retry_at"] = time.time() + 30
        log.warning("Patient record %s not delivered (%s), attempt %d", item["did"], why, item["attempts"])
        if item["attempts"] >= self.cfg["max_send_attempts"]:
            if item in self.state["queue"]:
                self.state["queue"].remove(item)
            self.state["failed"][str(item["did"])] = True
            log.error("Giving up on patient record %s; it can be sent again from the patient window", item["did"])
            self.set_status(f"Could not send chart ID {item['id']} to Optos", "red")
            if self.icon:
                try:
                    self.icon.notify(f"Could not send chart ID {item['id']} to Optos. "
                                     "Select the patient and sync again.", "Optos sync")
                except Exception:
                    pass
        self.persist()

    def _confirm(self, present=None):
        """
        Fill in the iris if empty, then confirm Scheduler's dialog. True once THAT dialog window is
        gone. Success is tied to the dialog itself, not to "no Scheduler window looks busy": other
        Scheduler windows or a slow save must not make a saved patient look unsaved (and be re-sent).
        """
        present = present or scheduler_dialog_open
        if self.cfg["confirm_mode"] == "off":
            return True
        time.sleep(1.0)                                    # let the dialog finish drawing
        deadline = time.monotonic() + float(self.cfg.get("save_wait_seconds", 90))
        for _ in range(4):                                 # extra rounds handle a follow-up prompt
            targets = dialog_handles()                     # the dialog window(s) about to be confirmed
            try:
                filled = uia_fill_iris(self.cfg)
                if filled:
                    log.info("Scheduler dialog: %s", filled)
                    time.sleep(0.3)
            except Exception:
                log.exception("iris fill-in failed")
            how = confirm_dialog(self.cfg)
            if how:
                log.info("Confirmed Scheduler dialog via %s", how)

            def gone():
                return not (targets & scheduler_handles()) if targets else not present()

            closed = wait_for(gone, CLOSE_WAIT, stop=self.stop)
            if not closed and how and uia_confirm_state(self.cfg) in ("disabled", "missing"):
                # the button was pressed and can no longer be pressed: Scheduler is saving. Wait, don't click again.
                log.info("Scheduler is still saving; waiting")
                closed = wait_for(gone, max(0.0, deadline - time.monotonic()), stop=self.stop)
            if closed:
                time.sleep(1.0)
                if targets and dialog_handles() - targets and uia_confirm_state(self.cfg) == "enabled":
                    continue                               # a follow-up prompt appeared: answer it too
                return True
            if time.monotonic() >= deadline:
                break
            log.info("Scheduler dialog still open; buttons: %s", uia_button_states())
        log.warning("Scheduler dialog did not close. Buttons seen: %s | %s",
                    describe_dialog_buttons(), uia_button_states())
        close_dialogs()
        wait_for(lambda: not present(), 5, stop=self.stop)
        return False

    def process_queue(self):
        if self.stop.is_set():
            return
        now = time.time()
        item = next((i for i in list(self.state["queue"]) if i.get("retry_at", 0) <= now), None)
        if not item:
            return
        if scheduler_dialog_open():
            return                                         # imaging session / dialog in progress; wait
        self.cfg = load_config()                           # pick up a corrected config.json without a restart
        exe, tried = find_scheduler(self.cfg)
        if not exe:
            self._scheduler_missing(item, tried)
            return
        if self.problem:
            self.problem = ""
            self.set_status("Ready", "green")
        try:
            p = fetch_patient(self.auth, item["did"])
        except AuthError as e:
            if not self.declined:
                self.start_login_prompt(f"drchrono rejected the saved sign-in.\n\n{e}")
            self._attempt_failed(item, "drchrono sign-in problem")
            return
        except RateLimitError:
            item["retry_at"] = _rate["until"] + 5          # wait it out; this is not a failed attempt
            self.set_status("DrChrono call limit reached - waiting", "amber")
            return
        except (ForbiddenError, requests.RequestException) as e:
            self._attempt_failed(item, f"could not read the patient from drchrono ({type(e).__name__})")
            return
        if p:
            self.cache.upsert(p)
        # A patient this app already sent under the same ID is an update: leave the iris out so a
        # category the technician chose in Optos is not overwritten.
        before = self.state["sent"].get(str(item["did"])) or {}
        probe = build_select_patient_arg(p) if p else None
        iris = "" if (probe and before.get("chart") == probe[0]) else self.cfg["default_iris"]
        built = build_select_patient_arg(p, self.cfg["default_practitioner"], iris) if p else None
        if not built:
            self._drop(item)
            self.persist()
            return
        pid, arg = built
        cmd = build_command_line(exe, arg)
        owned_before = scheduler_owned_windows()
        button_before = uia_has_confirm(self.cfg)          # an OK/Save already on screen is not ours
        sent_at = time.monotonic()
        try:
            subprocess.Popen(cmd, close_fds=True)
        except OSError as e:
            log.error("Could not start Scheduler (%s): %s", exe, e)
            self.set_status("Cannot start Scheduler.exe - see sync.log", "red")
            item["start_failures"] = item.get("start_failures", 0) + 1
            if item["start_failures"] >= 3:               # do not leave it stuck: fail it so it can be retried by hand
                self._drop(item)
                self.state["failed"][str(item["did"])] = True
                self.problem = ""
                log.error("Giving up on patient record %s after 3 failed starts of %s", item["did"], exe)
                if self.icon:
                    try:
                        self.icon.notify(f"Scheduler.exe could not be started, so chart ID {item['id']} was "
                                         "not sent. Select the patient and sync again.", "Optos sync")
                    except Exception:
                        pass
                self.persist()
            else:
                item["retry_at"] = time.time() + 30
                self.persist()
            return
        def present():
            if scheduler_dialog_open() or scheduler_owned_windows() - owned_before:
                return True
            # no separate dialog window after a few seconds: the details may be a panel in the main window
            return (not button_before and time.monotonic() - sent_at > 5 and uia_has_confirm(self.cfg))

        if not wait_for(present, OPEN_WAIT, step=1.0, stop=self.stop):
            self._attempt_failed(item, "Scheduler did not open the dialog (imaging session active?)")
            return
        if not self._confirm(present):
            self._attempt_failed(item, "dialog could not be confirmed")
            return
        log.info("Delivered patient record %s to Scheduler", item["did"])
        self.state["sent"][str(item["did"])] = {"chart": pid, "dh": demo_hash(p), "checked": time.time()}
        self.state["failed"].pop(str(item["did"]), None)
        self._drop(item)
        self.set_status("Ready", "green")
        self.persist()
        if self.cfg.get("close_scheduler_after_send"):
            try:
                how = close_scheduler(self.cfg, stop=self.stop)
                log.info("Scheduler after the send: %s", how)
                if how == "STILL OPEN":
                    self.set_status("Scheduler could not be closed - the next patient may show an error", "amber")
            except Exception:
                log.exception("closing Scheduler failed")
            self.stop.wait(max(0, float(self.cfg.get("seconds_after_close", 3))))

    def _scheduler_missing(self, item, tried):
        """Scheduler.exe not found: keep the patients queued (no attempts used up) and tell the user how to fix it."""
        item["retry_at"] = time.time() + 15
        self.problem = "Scheduler.exe not found (tray menu > Set Scheduler.exe location)"
        self.set_status("Scheduler.exe not found - set its location from the tray menu", "red")
        if not self.scheduler_warned:
            self.scheduler_warned = True
            log.error("Scheduler.exe not found. Looked in: %s", "; ".join(tried))
            text = ("Scheduler.exe could not be found, so patients cannot be sent to Optos.\n\n"
                    "Looked in:\n" + "\n".join(tried[:4]) +
                    "\n\nRight-click the tray icon and choose 'Set Scheduler.exe location...'. "
                    "Waiting patients stay in the queue and are sent once it is found; "
                    "'Clear waiting queue' (tray menu or patient window) empties the queue.")
            threading.Thread(target=msgbox, args=("Optos sync - Scheduler.exe not found", text),
                             daemon=True).start()

    # ----- main loop
    def worker(self):
        while not self.stop.is_set():
            try:
                if not self.auth.signed_in():
                    self.set_status("Waiting for drchrono sign-in", "red")
                    if not self.declined:
                        self.start_login_prompt(None)
                else:
                    granted = (self.auth.s.get("scope") or "").split()
                    missing = [x for x in REQUIRED_SCOPES if x not in granted]
                    if granted and missing and not self.scope_prompted:
                        self.scope_prompted = True
                        self.set_status("Sign in again to allow reading appointments", "red")
                        self.start_login_prompt(
                            "The saved drchrono sign-in is missing a permission drchrono requires for "
                            f"reading appointments ({', '.join(missing)}).\n\nSign in once more and "
                            "approve everything listed.")
                    elif not self.window_autoopened and self.cfg["open_window_on_start"]:
                        self.window_autoopened = True
                        self.open_patient_window()
                    if self.level == "amber":
                        self.set_status("Ready", "green")
                    self.start_cache_refresh()
                    self.auto_check()
                if CONFIG_NOTES and not self.notes_shown:
                    self.notes_shown = True
                    threading.Thread(target=msgbox, args=(
                        "Optos sync - settings problem", "\n".join(CONFIG_NOTES) +
                        "\n\nThe bad file was saved as config.json.bad in the app's data folder."),
                        daemon=True).start()
                self.process_queue()
            except Exception:
                log.exception("worker error")
            if self.wake.wait(2):
                self.wake.clear()

    def diagnose_ui(self):
        try:
            lines = run_diagnostics(self.auth, self.cfg)
            path = DATA_DIR / "diagnose.txt"
            path.write_text("\n".join(lines), encoding="utf-8")
            log.info("Connection test written to %s", path)
            os.startfile(str(path))
        except Exception:
            log.exception("connection test failed")

    def toggle_autostart(self):
        set_autostart(not is_autostart())

    def quit(self):
        self.stop.set()
        self.wake.set()
        if self.icon:
            self.icon.stop()

    def run(self):
        import pystray
        from pystray import MenuItem as Item
        if "autostart_initialized" not in self.state:
            self.state["autostart_initialized"] = True
            try:
                set_autostart(True)
            except OSError:
                log.exception("Could not enable start with Windows")
            self.persist()
        menu = pystray.Menu(
            Item(lambda i: f"Status: {self.status}", None, enabled=False),
            Item(lambda i: f"Waiting to send to Optos: {len(self.state['queue'])}", None, enabled=False),
            Item("Open patient list...", lambda: self.open_patient_window(), default=True),
            Item("Run automatically", lambda: self.toggle_auto(),
                 checked=lambda i: bool(self.cfg.get("run_automatically"))),
            Item("Clear waiting queue", lambda: self.clear_queue()),
            Item("Set Scheduler.exe location...", lambda: self.choose_scheduler()),
            Item("Set drchrono Calendar Sync link...", lambda: self.set_calendar_link()),
            Item("Sign in / update drchrono credentials...", lambda: self.manual_signin()),
            Item("Run connection test", lambda: threading.Thread(target=self.diagnose_ui, daemon=True).start()),
            Item("Start with Windows", lambda: self.toggle_autostart(), checked=lambda i: is_autostart()),
            Item("Open log folder", lambda: os.startfile(str(DATA_DIR))),
            Item("Quit", lambda: self.quit()),
        )
        self.icon = pystray.Icon(APP_NAME, make_icon(self.level), "Optos / drchrono sync", menu)
        threading.Thread(target=self.worker, daemon=True).start()
        self.icon.run()


def make_icon(level):
    from PIL import Image, ImageDraw
    color = {"green": (40, 160, 70), "amber": (230, 160, 20), "red": (200, 40, 40)}.get(level, (120, 120, 120))
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((6, 6, 58, 58), fill=color)
    d.ellipse((24, 24, 40, 40), fill=(255, 255, 255))
    return img


def main():
    if sys.platform != "win32":
        print("This program runs on Windows only.")
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if "--inspect" in sys.argv:
        os.startfile(str(inspect_scheduler()))
        return
    handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    if already_running():
        return
    try:
        App().run()
    except Exception:
        log.exception("Fatal error")
        raise


if __name__ == "__main__":
    main()
