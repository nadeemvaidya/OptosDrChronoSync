import sys, tempfile, time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import optos_sync as o

tmp = Path(tempfile.mkdtemp())
o.DATA_DIR = tmp
o.CONFIG_FILE = tmp / "config.json"
o.SECRETS_FILE = tmp / "secrets.bin"
o.STATE_FILE = tmp / "state.json"
o.CACHE_FILE = tmp / "patients.cache"

# ------------------------------------------------------------ iCalendar parsing
local_9am_utc = datetime(2026, 11, 17, 9, 0).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
ICS = "\r\n".join([
    "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//drchrono//EN",
    "BEGIN:VEVENT", "UID:a1", f"DTSTART:{local_9am_utc}", "DURATION:PT30M",
    "SUMMARY:Main Office - Exam 1 - Chart ZZ0001", "END:VEVENT",
    "BEGIN:VEVENT", "UID:a2", "DTSTART;TZID=America/Los_Angeles:20261117T103000",
    "DTEND;TZID=America/Los_Angeles:20261117T104500",
    "SUMMARY:ZZ-0002", "LOCATION:Main Office\\, Exam 2", "END:VEVENT",
    "BEGIN:VEVENT", "UID:a3", "DTSTART:20261117T110000", "DTEND:20261117T113000",
    "SUMMARY:Exam 3", "DESCRIPTION:Patient chart: zz0003\\nDuration 30 min", "STATUS:CANCELLED", "END:VEVENT",
    "BEGIN:VEVENT", "UID:a4", "DTSTART:20261117T120000", "SUMMARY:Chart 99999 unknown", "END:VEVENT",
    "BEGIN:VEVENT", "UID:a5", "DTSTART:20261118T090000", "SUMMARY:ZZ0004 tomorrow", "END:VEVENT",
    "BEGIN:VEVENT", "UID:a6", "DTSTART;VALUE=DATE:20261117", "SUMMARY:Office closed early", "END:VEVENT",
    "BEGIN:VEVENT", "UID:a7", "DTSTART:20261117T130000", "SUMMARY:Exam 1 - ZZ00", "END:VEVENT",
    "BEGIN:VEVENT", "UID:a8", "DTSTART:20261117T14", "SUMMARY:ZZ0001 bad time", "END:VEVENT",
    "BEGIN:VEVENT", "UID:a9", "DTSTART:20261117T150000", "SUMMARY:Long title that is fol",
    " ded onto the next line ZZ0005", "END:VEVENT",
    "END:VCALENDAR", ""])

evs = o.parse_ics(ICS)
assert [e["uid"] for e in evs] == ["a1", "a2", "a3", "a4", "a5", "a6", "a7", "a9"], [e["uid"] for e in evs]
assert evs[0]["start"] == datetime(2026, 11, 17, 9, 0) and evs[0]["minutes"] == 30          # UTC -> local
assert evs[1]["location"] == "Main Office, Exam 2"
assert evs[2]["description"] == "Patient chart: zz0003\nDuration 30 min" and evs[2]["status"] == "CANCELLED"
assert evs[5]["start"] == datetime(2026, 11, 17)                                              # all-day
assert evs[7]["summary"].endswith("onto the next line ZZ0005")                                # unfolded

patients = {1: {"id": 1, "chart_id": "ZZ0001"}, 2: {"id": 2, "chart_id": "ZZ0002"},
            3: {"id": 3, "chart_id": "ZZ0003"}, 4: {"id": 4, "chart_id": "ZZ0004"},
            5: {"id": 5, "chart_id": "ZZ0005"}, 6: {"id": 6, "chart_id": ""}}


class Resp:
    def __init__(self, text, code=200):
        self.text, self.status_code, self.ok = text, code, code < 400

    def raise_for_status(self):
        if self.status_code >= 400:
            raise o.requests.HTTPError(response=self)


feed = {"text": ICS, "code": 200, "calls": 0}


def fake_get(url, **kw):
    feed["calls"] += 1
    return Resp(feed["text"], feed["code"])


o.requests.get = fake_get
appts, unmatched = o.feed_appointments("https://x/feed", "2026-11-17", patients)
by = {a["id"]: a for a in appts}
assert sorted(by) == ["a1", "a2", "a3", "a9"], sorted(by)
assert by["a1"]["patient"] == 1 and by["a1"]["scheduled_time"] == "2026-11-17T09:00:00" and by["a1"]["duration"] == 30
assert by["a2"]["patient"] == 2 and by["a2"]["duration"] == 15 and by["a2"]["reason"] == "Main Office, Exam 2"
assert by["a3"]["patient"] == 3 and by["a3"]["status"] == "Cancelled"
assert sorted(unmatched) == ["99999", "?", "ZZ00"], unmatched   # unknown chart, all-day note, partial chart
# a room number never matches a short chart ID; the chart-looking token wins
short = {**patients, 7: {"id": 7, "chart_id": "1"}, 8: {"id": 8, "chart_id": "1234"}}
feed["text"] = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:b1\nDTSTART:20261117T090000\nSUMMARY:Exam 1 1234\nEND:VEVENT\nEND:VCALENDAR"
a_short, _ = o.feed_appointments("https://x/feed", "2026-11-17", short)
assert [x["patient"] for x in a_short] == [8]
feed["text"] = ICS
groups = o.group_appointments(appts, {})
assert sorted(g["did"] for g in groups) == [1, 2, 3, 5] and groups[0]["did"] == 1
assert next(g for g in groups if g["did"] == 3)["cancelled"] is True

for code in (403, 404):
    feed["code"] = code
    try:
        o.feed_appointments("https://x/feed", "2026-11-17", patients)
        raise SystemExit("expected ForbiddenError")
    except o.ForbiddenError as e:
        assert "Calendar Sync" in str(e)
feed["code"] = 200
feed["text"] = "<html>Please log in</html>"
try:
    o.feed_appointments("https://x/feed", "2026-11-17", patients)
    raise SystemExit("expected ForbiddenError")
except o.ForbiddenError:
    pass
feed["text"] = ICS

# ------------------------------------------------------------ read_schedule fallback order
app = o.App()
app.cache.patients = {k: dict(v, first_name="F", last_name=f"L{k}") for k, v in patients.items()}
app.cache._reindex()
app.cache.synced_at = app.cache.full_at = time.time()
api = {"mode": "forbidden", "calls": 0}


def fake_fetch_appointments(auth, day):
    api["calls"] += 1
    if api["mode"] == "forbidden":
        raise o.ForbiddenError("refused")
    return [{"id": 9, "patient": 2, "scheduled_time": f"{day}T08:00:00", "status": ""}]


o.fetch_appointments = fake_fetch_appointments
o.fetch_profiles = lambda auth: {}
refreshes = []
app.cache.refresh = lambda auth, full=False, full_hours=24, progress=None: refreshes.append(full)

# no Calendar Sync link: the API's refusal reaches the window as before
try:
    app.read_schedule("2026-11-17")
    raise SystemExit("expected ForbiddenError")
except o.ForbiddenError:
    pass
# link saved: falls back to it, and does not ask the API again for 30 minutes
app.auth.s["calendar_feed_url"] = "https://x/feed"
a, prof, note = app.read_schedule("2026-11-17")
assert {x["id"] for x in a} == {"a1", "a2", "a3", "a9"} and "Calendar Sync" in note and "not matched" in note
assert refreshes == [False]                       # unmatched chart IDs -> one quick patient-list update
n = api["calls"]
app.read_schedule("2026-11-17")
assert api["calls"] == n                           # API skipped while refused recently
# API starts working (e.g. after re-sign-in with the clinical permission): used again once the pause ends
api["mode"] = "ok"
app.api_refused_until = 0
a, prof, note = app.read_schedule("2026-11-17")
assert a[0]["id"] == 9 and note == ""
# API works and no link: unchanged behaviour
app.auth.s.pop("calendar_feed_url")
assert app.read_schedule("2026-11-17")[0][0]["id"] == 9

# ------------------------------------------------------------ worker asks to sign in again when clinical:read is missing
prompts = []
app.start_login_prompt = lambda reason: prompts.append(reason)
app.auth.s.update(client_id="c", client_secret="s", refresh_token="r",
                  scope="calendar:read patients:read user:read")
app.open_patient_window = lambda: None
app.process_queue = lambda: app.stop.set()
app.start_cache_refresh = lambda: None
app.worker()
assert prompts and "clinical:read" in prompts[0], prompts
app.stop.clear()
app.worker()
assert len(prompts) == 1                           # asked once, never in a loop

# ------------------------------------------------------------ UI Automation clicking / iris (simulated controls)


class Info:
    def __init__(self, ctype, aid=""):
        self.control_type, self.automation_id, self.name = ctype, aid, ""


class El:
    def __init__(self, ctype, name="", aid="", enabled=True, items=None, selected=""):
        self.element_info = Info(ctype, aid)
        self.name, self.enabled, self.items, self.selected = name, enabled, items or [], selected
        self.invoked = False

    def window_text(self):
        return self.name

    def is_visible(self):
        return True

    def is_enabled(self):
        return self.enabled

    def invoke(self):
        self.invoked = True

    def texts(self):
        return list(self.items)          # pywinauto: the item texts

    def selected_text(self):
        return self.selected

    def select(self, v):
        assert v in self.items
        self.selected = v


class Dlg:
    def __init__(self, els):
        self.els = els

    def descendants(self, control_type=None):
        return [e for e in self.els if control_type in (None, e.element_info.control_type)]


ok = El("Button", "&OK")
cancel = El("Button", "Cancel")
iris = El("ComboBox", "", "cboIris", items=["Light", "Medium", "Dark"])
gender = El("ComboBox", "", "cboGender", items=["M", "F", "O"])
prac = El("ComboBox", "Practitioner", "", items=["Nadeem Vaidya"])
dlg = Dlg([El("Text", "SMITH, MARY 19810203"), gender, prac, iris, cancel, ok])
o._dialog_candidates = lambda: [{"hwnd": 1, "owned": True, "enabled": True}]
o._uia_wrapper = lambda hwnd: dlg
cfg = dict(o.DEFAULT_CONFIG)
assert o.uia_fill_iris(cfg) == "iris drop-down set to 'Medium'" and iris.selected == "Medium"
assert gender.selected == "" and prac.selected == ""
assert o.uia_fill_iris(cfg) is None                # already filled: left alone
iris.selected = "Dark"
assert o.uia_fill_iris(cfg) is None and iris.selected == "Dark"      # never overrides a value already there
# iris box without a helpful name/id: recognised by its choices
iris2 = El("ComboBox", "", "comboBox3", items=["Light", "Medium", "Dark"])
dlg.els = [gender, iris2, ok]
assert o.uia_fill_iris(cfg) and iris2.selected == "Medium"
assert o.uia_fill_iris(dict(cfg, default_iris="")) is None

assert o.uia_click(cfg) == "button 'OK' (UI Automation, invoke)" and ok.invoked and not cancel.invoked
ok.invoked, ok.enabled = False, False
save = El("Button", "Save")
dlg.els = [ok, save]
assert o.uia_click(cfg) == "button 'Save' (UI Automation, invoke)" and save.invoked and not ok.invoked
dlg.els = [cancel]
assert o.uia_click(cfg) is None
# log text: button captions and states only - never the dialog's text
dlg.els = [El("Text", "Please select an iris category for SMITH, MARY (19810203)"), ok, cancel]
t = o.uia_button_states()
assert t == "OK (disabled), Cancel", t
# a button whose pattern call fails falls back to a window-message click, then a real click
class Stubborn(El):
    def invoke(self):
        raise RuntimeError("no invoke pattern")

    def click(self):
        raise RuntimeError("no handle")

    def click_input(self):
        self.invoked = True


stub = Stubborn("Button", "OK")
dlg.els = [stub]
assert o.uia_click(cfg) == "button 'OK' (UI Automation, click_input)" and stub.invoked
# details shown as a panel inside the main window (no separate dialog window): found with wide=True
o._dialog_candidates = lambda: []
o._scheduler_top_windows = lambda: [{"hwnd": 7, "owned": False, "enabled": True}]
ok.enabled, ok.invoked = True, False
dlg.els = [ok]
assert o.uia_click(cfg) is None and o.uia_has_confirm(cfg) is True
assert o.uia_click(cfg, wide=True).startswith("button 'OK'") and ok.invoked
o._dialog_candidates = lambda: [{"hwnd": 1, "owned": True, "enabled": True}]

# confirm_dialog prefers UI Automation and never needs the keyboard when it works
ok.enabled = True
dlg.els = [ok]
o._win_api = lambda: (None, None, None)
assert "(UI Automation" in o.confirm_dialog(cfg)

# _uia() off Windows: reports unavailable once, no crash
o._UIA.update(desk=None, failed=False)
del o._uia_wrapper
import importlib
assert o._uia() is None and o._UIA["failed"] is True

print("FEED / UIA CHECKS PASSED")
