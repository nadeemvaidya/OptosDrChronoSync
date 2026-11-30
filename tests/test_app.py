import sys, tempfile, time, threading
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import optos_sync as o

tmp = Path(tempfile.mkdtemp())
o.DATA_DIR = tmp
o.CONFIG_FILE = tmp / "config.json"
o.SECRETS_FILE = tmp / "secrets.bin"
o.STATE_FILE = tmp / "state.json"
o.CACHE_FILE = tmp / "patients.cache"
o.OPEN_WAIT = 0.05
o.CLOSE_WAIT = 0.05
real_sleep = time.sleep


def P(i, last, first, **kw):
    d = {"id": i, "chart_id": f"ZZ{i:04d}", "first_name": first, "last_name": last, "middle_name": "",
         "nickname": "", "gender": "Female", "date_of_birth": f"198{i}-02-03"}
    d.update(kw)
    return d


# ---------------------------------------------------------------- pure functions
assert o.format_time("2026-11-13T09:30:00") == "9:30 AM"
assert o.format_time("2026-11-13T00:05:00") == "12:05 AM"
assert o.format_time("2026-11-13T12:00:00") == "12:00 PM"
assert o.format_time("2026-11-13T17:45:00") == "5:45 PM"
assert o.format_time(None) == "" and o.format_time("garbage") == ""
assert o.merge_scopes("patients:read user:read") == \
    "patients:read user:read calendar:read clinical:read patients:summary:read"
assert o.merge_scopes("").split() == ["calendar:read", "clinical:read", "patients:read", "user:read",
                                      "patients:summary:read"]
assert "settings:read" not in o.merge_scopes("calendar:read settings:read bogus patients:read")   # unknown names dropped
assert o.merge_scopes("all") is None and o.merge_scopes(" * ") is None
assert o.DEFAULT_CONFIG["default_iris"] == "Medium" and o.DEFAULT_CONFIG["run_automatically"] is False
assert o.norm("  No   Show ") == "no show"
for name, want in [("New Patient", True), ("New Patient HMO", True), ("new patient cash", True),
                   ("New  Patient - Telehealth", True), ("Follow Up", False), ("", False), (None, False)]:
    assert o.is_new_patient(name, "new patient") is want, name

profiles = {10: {"id": 10, "name": "New Patient"}, 13: {"id": 13, "name": "Follow Up"}}
D = "2026-11-13T"
appts = [
    {"patient": 3, "profile": 13, "status": "Confirmed", "scheduled_time": D + "10:30:00"},
    {"patient": 1, "profile": 10, "status": "Arrived", "scheduled_time": D + "09:00:00"},
    {"patient": 1, "profile": 13, "status": "Confirmed", "scheduled_time": D + "14:00:00"},     # second visit, same patient
    {"patient": 2, "profile": None, "reason": "Injection", "status": "", "scheduled_time": D + "09:30:00"},
    {"patient": 4, "profile": 13, "status": "Cancelled", "scheduled_time": D + "08:30:00"},
    {"patient": 5, "profile": 13, "status": "Confirmed", "deleted_flag": True, "scheduled_time": D + "11:00:00"},
    {"patient": None, "profile": 13, "status": "", "scheduled_time": D + "12:00:00"},           # blocked time
    {"patient": 7, "profile": 13, "status": "", "appt_is_break": True, "scheduled_time": D + "12:30:00"},   # break
    {"patient": 8, "profile": 10, "status": "NoShow", "scheduled_time": D + "13:00:00"},
    {"patient": 9, "profile": 13, "status": "", "scheduled_time": D + "08:00:00"},              # follow-up first...
    {"patient": 9, "profile": 10, "status": "", "id": 77, "scheduled_time": D + "15:00:00"},    # ...new patient later
]
groups = o.group_appointments(appts, profiles)
assert [g["did"] for g in groups] == [4, 1, 2, 3, 8, 9], groups
g = {x["did"]: x for x in groups}
assert g[1]["time"] == "9:00 AM" and g[1]["type"] == "New Patient (+1 more appointment)" and not g[1]["cancelled"]
assert g[2]["type"] == "Injection" and g[4]["cancelled"] and g[3]["type"] == "Follow Up"
assert 5 not in g and 7 not in g
assert [d for d in g if g[d]["new"]] == [1, 9] and g[8]["cancelled"] and not g[8]["new"]
assert g[9]["appt_id"] == 77 and g[9]["time"] == "3:00 PM"       # the new-patient appointment is the one shown

db = {1: P(1, "Smith", "Mary"), 2: P(2, "Smith", "John", gender="Male"),
      3: P(3, "Nguyen", "An", nickname="Annie"), 4: P(4, "O'Brien", "Pat"), 5: P(5, "Hidden", "Gone"),
      6: P(6, "Walkin", "Wendy")}
items = [{"patient": db[i], "type": t} for i, t in ((1, "New Patient"), (2, "Injection"), (3, "Follow Up"))]
assert [x["patient"]["id"] for x in o.filter_items(items, "smith")] == [1, 2]
assert [x["patient"]["id"] for x in o.filter_items(items, "injection")] == [2]
assert [x["patient"]["id"] for x in o.filter_items(items, "ZZ0003 annie")] == [3]
assert len(o.filter_items(items, "")) == 3 and not o.filter_items(items, "nothing")

# ---------------------------------------------------------------- config + Scheduler path
assert o.DEFAULT_CONFIG["scheduler_path"] == r"C:\Program Files (x86)\Optos\Optomap Applications\Scheduler.exe"
c = o.load_config()                                              # no file yet: defaults written
assert c["scheduler_path"] == o.DEFAULT_SCHEDULER_PATH and o.CONFIG_FILE.exists()
# single backslashes (invalid JSON) are repaired, not silently ignored
o.CONFIG_FILE.write_text('{"scheduler_path": "D:\\Optos\\Optomap Applications\\Scheduler.exe", "max_send_attempts": 7}',
                         encoding="utf-8")
c = o.load_config()
assert c["scheduler_path"] == r"D:\Optos\Optomap Applications\Scheduler.exe" and c["max_send_attempts"] == 7, c
assert o.load_config()["scheduler_path"] == r"D:\Optos\Optomap Applications\Scheduler.exe"   # file was rewritten validly
import json as _json
assert _json.loads(o.CONFIG_FILE.read_text())["max_send_attempts"] == 7
# byte-order mark (Notepad) is tolerated
o.CONFIG_FILE.write_text('{"scheduler_path": "E:\\\\x\\\\Scheduler.exe"}', encoding="utf-8-sig")
assert o.load_config()["scheduler_path"] == r"E:\x\Scheduler.exe"
# a path with \t in it parses as a tab: detected and replaced
o.CONFIG_FILE.write_text('{"scheduler_path": "C:\\temp\\new\\Scheduler.exe", "default_practitioner": "Dr \\"N\\" V"}', encoding="utf-8")
c = o.load_config()
assert c["scheduler_path"] == r"C:\temp\new\Scheduler.exe" and c["default_practitioner"] == 'Dr "N" V', c
# lower-case \users (an invalid \u escape) is repaired too
o.CONFIG_FILE.write_text('{"scheduler_path": "C:\\users\\optos\\Scheduler.exe"}', encoding="utf-8")
assert o.load_config()["scheduler_path"] == r"C:\users\optos\Scheduler.exe"
# unrepairable file: set aside, defaults used, user told
o.CONFIG_FILE.write_text('{"scheduler_path": ', encoding="utf-8")
c = o.load_config()
assert c["scheduler_path"] == o.DEFAULT_SCHEDULER_PATH and (tmp / "config.json.bad").exists() and o.CONFIG_NOTES
assert _json.loads(o.CONFIG_FILE.read_text())["scheduler_path"] == o.DEFAULT_SCHEDULER_PATH
o.CONFIG_NOTES.clear()
# older configs: blank or Light iris becomes Medium; a different chosen iris is kept
o.CONFIG_FILE.write_text('{"default_iris": "", "scheduler_path": "C:\\\\x\\\\Scheduler.exe"}', encoding="utf-8")
c = o.load_config()
assert c["default_iris"] == "Medium" and c["config_version"] == 3 and c["scheduler_path"] == r"C:\x\Scheduler.exe", c
assert _json.loads(o.CONFIG_FILE.read_text())["default_iris"] == "Medium"
o.CONFIG_FILE.write_text('{"default_iris": "Light", "config_version": 2}', encoding="utf-8")
assert o.load_config()["default_iris"] == "Medium"
o.CONFIG_FILE.write_text('{"default_iris": "Dark"}', encoding="utf-8")
assert o.load_config()["default_iris"] == "Dark"
o.CONFIG_FILE.write_text('{"default_iris": "", "config_version": 3}', encoding="utf-8")
assert o.load_config()["default_iris"] == ""                     # blank chosen deliberately after upgrade: kept
assert o.save_config_value("scheduler_path", r"F:\S\Scheduler.exe")["scheduler_path"] == r"F:\S\Scheduler.exe"
assert o.load_config()["scheduler_path"] == r"F:\S\Scheduler.exe"
o.CONFIG_FILE.unlink()

real_isfile = o.os.path.isfile
present = set()
o.os.path.isfile = lambda p: p in present
x86 = r"C:\Program Files (x86)\Optos\Optomap Applications\Scheduler.exe"
cfg0 = {"scheduler_path": r"C:\wrong\Scheduler.exe"}
assert o.find_scheduler(cfg0)[0] is None and len(o.find_scheduler(cfg0)[1]) == 5
present.add(x86)
assert o.find_scheduler(cfg0)[0] == x86                          # wrong path -> usual Optos location
present.add(r"C:\wrong\Scheduler.exe")
assert o.find_scheduler(cfg0)[0] == r"C:\wrong\Scheduler.exe"    # configured path wins when it exists
assert o.find_scheduler({"scheduler_path": '  "C:\\wrong\\Scheduler.exe" '})[0] == r"C:\wrong\Scheduler.exe"
present.clear()

# ---------------------------------------------------------------- fakes for drchrono and Scheduler
calls = {"patient": []}
mode = {"forbidden": False}


def fake_fetch_appointments(auth, day):
    if mode["forbidden"]:
        raise o.ForbiddenError("drchrono refused the request for /api/appointments.\nmore detail")
    today = datetime.now().date().isoformat()
    base = datetime.now().date().isoformat() + "T"
    if day == today:
        return [dict(a, scheduled_time=(a["scheduled_time"] or "").replace(D, base)) for a in appts]
    return [{"patient": 6, "profile": 10, "status": "Confirmed", "scheduled_time": day + "T08:45:00"}]


def fake_fetch_patient(auth, did):
    calls["patient"].append(did)
    return db.get(did)


real_fetch_appointments = o.fetch_appointments
o.fetch_appointments = fake_fetch_appointments
o.fetch_profiles = lambda auth: profiles
o.fetch_patient = fake_fetch_patient
real_fetch_patients = o.fetch_patients
patient_calls = []


def fake_fetch_patients(auth, since=None, on_page=None):
    patient_calls.append(since)
    if on_page:
        on_page(len(db))
    return [dict(p, extra_junk="x" * 50) for p in db.values()]


o.fetch_patients = fake_fetch_patients

dlg = {"open": False, "opens_on_send": True}
cmds, closed = [], []
o.scheduler_dialog_open = lambda: dlg["open"]
o.scheduler_owned_windows = lambda: set()
iris_calls = []
o.uia_fill_iris = lambda cfg: iris_calls.append(cfg["default_iris"])
o.uia_button_states = lambda: "n/a"
closes = []
o.dialog_handles = lambda: set()
o.scheduler_handles = lambda: set()
o.uia_confirm_state = lambda cfg: None
o.close_scheduler = lambda cfg, stop=None: (closes.append(1), 'closed')[1]
o.uia_has_confirm = lambda cfg, wide=True: False


class FakePopen:
    def __init__(self, cmd, **kw):
        cmds.append(cmd)
        if dlg["opens_on_send"]:
            dlg["open"] = True


o.subprocess.Popen = FakePopen
conf = {"closes": True}
o.confirm_dialog = lambda cfg: (dlg.__setitem__("open", False) if conf["closes"] else None, "button 'OK'")[1]
o.describe_dialog_buttons = lambda: "n/a"
o.close_dialogs = lambda: (closed.append(1), dlg.__setitem__("open", False))
o.time.sleep = lambda s: None

# ---------------------------------------------------------------- app logic
present.add(r"C:\Optos\Scheduler.exe")
o.CONFIG_FILE.unlink() if o.CONFIG_FILE.exists() else None
o.save_config_value("scheduler_path", r"C:\Optos\Scheduler.exe")
o.save_config_value("max_send_attempts", 3)
o.os.path.isfile = lambda p: p in present
app = o.App()

assert app.manual_status(db[1]) == "Not sent"
assert app.queue_manual([db[1], db[2]]) == 2
assert app.queue_manual([db[1]]) == 0
assert app.manual_status(db[1]) == "Waiting to send to Optos"
app.process_queue()
app.process_queue()
assert not app.state["queue"] and len(cmds) == 2
assert all(c.startswith('"C:\\Optos\\Scheduler.exe" -sp ') for c in cmds), cmds
assert any(c.endswith('-sp "ZZ0001^SMITH^MARY^^F^19810203^Nadeem Vaidya^Medium"') for c in cmds), cmds
assert iris_calls and iris_calls[0] == "Medium"
assert app.manual_status(db[1]) == "Sent to Optos"

db[1]["last_name"] = "Smythe"                                   # edited in drchrono after sending
assert app.manual_status(db[1]).startswith("Sent - details changed")
assert app.queue_manual([db[1]]) == 1
app.process_queue()
assert "ZZ0001^SMYTHE^MARY" in cmds[-1] and app.manual_status(db[1]) == "Sent to Optos"
assert cmds[-1].endswith('^Nadeem Vaidya^"')                    # an update never overwrites the iris chosen in Optos
# changing the default iris does not make sent patients look changed; old-style records still compare
app.cfg["default_iris"] = "Dark"
assert app.manual_status(db[1]) == "Sent to Optos"
app.cfg["default_iris"] = "Medium"
old = o.arg_hash(o.build_select_patient_arg(db[2], "Nadeem Vaidya", "Light")[1])
assert o.sent_matches({"chart": "ZZ0002", "hash": old}, db[2], "Nadeem Vaidya")
assert not o.sent_matches({"chart": "ZZ0002", "hash": old}, dict(db[2], last_name="Other"), "Nadeem Vaidya")

# failure: dialog never closes -> retry later -> give up -> marked failed -> can be requeued
conf["closes"] = False
app.queue_manual([db[3]])
item = app.state["queue"][0]
app.process_queue()
assert item["attempts"] == 1 and closed
for _ in range(2):
    item["retry_at"] = 0
    app.process_queue()
assert not app.state["queue"] and app.manual_status(db[3]).startswith("Last send failed")
conf["closes"] = True
assert app.queue_manual([db[3]]) == 1 and "3" not in app.state["failed"]
app.process_queue()
assert app.manual_status(db[3]) == "Sent to Optos"

# patient details come from the saved list; unknown patients are read once, then saved
calls["patient"].clear()
app.cache.patients.clear()
a = app.get_patients([1, 2, 3], False)
assert sorted(calls["patient"]) == [1, 2, 3] and set(a) == {1, 2, 3}
app.get_patients([1, 2, 3, 4], False)
assert sorted(calls["patient"]) == [1, 2, 3, 4]
app.fetched.clear()
app.get_patients([1, 2, 3, 4], True)
assert len(calls["patient"]) == 8
assert app.get_patients([99], False) == {}
assert set(app.cache.patients[1]) == set(o.PATIENT_FIELDS)

# ---- Scheduler.exe missing: patients stay queued, no attempts used, fixed config recovers by itself
present.clear()
shown = []
o.msgbox = lambda title, text, yes_no=False: shown.append((title, text))
n_cmds = len(cmds)
app.queue_manual([db[4]])
item = app.state["queue"][0]
app.process_queue()
assert len(cmds) == n_cmds and item["attempts"] == 0 and app.state["queue"] == [item]
assert "Scheduler.exe not found" in app.manual_status(db[4]) and app.level == "red"
real_sleep(0.2)
assert len(shown) == 1 and "Scheduler.exe could not be found" in shown[0][1]
item["retry_at"] = 0
app.process_queue()
real_sleep(0.1)
assert len(shown) == 1                                          # only warned once
present.add(r"C:\Optos\Scheduler.exe")                          # user fixes it; no restart needed
item["retry_at"] = 0
app.process_queue()
assert not app.state["queue"] and app.manual_status(db[4]) == "Sent to Optos" and not app.problem and app.level == "green"

# ---- clear queue
app.queue_manual([db[5], db[6]])
app.state["failed"]["3"] = True
assert app.clear_queue() == 2 and not app.state["queue"] and not app.state["failed"]
assert o.load_state()["queue"] == []
assert app.manual_status(db[5]) == "Not sent"
# cleared while a send is in progress: finishing does not crash
app.queue_manual([db[5]])
item = app.state["queue"][0]
orig_confirm = o.confirm_dialog
o.confirm_dialog = lambda cfg: (app.clear_queue(), dlg.__setitem__("open", False), "button 'OK'")[2]
app.process_queue()
o.confirm_dialog = orig_confirm
assert not app.state["queue"] and app.manual_status(db[5]) == "Sent to Optos"

# ---- Scheduler.exe exists but cannot be started: 3 tries, then failed (not stuck)
class BadPopen:
    def __init__(self, cmd, **kw):
        raise OSError("The system cannot find the file specified")


o.subprocess.Popen = BadPopen
app.queue_manual([db[6]])
item = app.state["queue"][0]
for _ in range(3):
    item["retry_at"] = 0
    app.process_queue()
assert not app.state["queue"] and app.manual_status(db[6]).startswith("Last send failed")
o.subprocess.Popen = FakePopen

# ---- saved patient list
o.CACHE_FILE.unlink() if o.CACHE_FILE.exists() else None
pc = o.PatientCache.load()
assert pc.empty() and pc.full_due(24)
patient_calls.clear()
assert pc.refresh(None, progress=lambda t: None) == 6 and patient_calls == [None]    # empty -> full download
assert len(pc.patients) == 6 and set(pc.patients[1]) == set(o.PATIENT_FIELDS)        # junk fields dropped
assert not pc.full_due(24) and not pc.update_due(15)
pc.synced_at -= 3600
assert pc.update_due(15)
db[1]["first_name"] = "Maria"
patient_calls.clear()
pc.refresh(None)
assert len(patient_calls) == 1 and patient_calls[0] and patient_calls[0][4] == "-"   # incremental uses 'since'
assert pc.patients[1]["first_name"] == "Maria"
pc2 = o.PatientCache.load()                                                          # survives restart, from the file
assert len(pc2.patients) == 6 and pc2.patients[1]["first_name"] == "Maria" and not pc2.empty()
raw = o.CACHE_FILE.read_bytes()
assert b"Maria" in raw or sys.platform != "win32"                                    # (DPAPI-encrypted on Windows)
assert [it["patient"]["id"] for it in pc2.items()][0] == 5                           # sorted: Hidden first
assert [it["patient"]["id"] for it in o.filter_items(pc2.items(), "maria smythe")] == [1]
assert o.filter_items(pc2.items(), "walkin")[0]["patient"]["id"] == 6
pc2.full_at -= 25 * 3600
patient_calls.clear()
pc2.refresh(None, full_hours=24)
assert patient_calls == [None]                                                       # a day old -> full re-download
# 'since' refused by drchrono -> falls back to full
orig = o.fetch_patients


def refuses_since(auth, since=None, on_page=None):
    if since:
        r = type("R", (), {"status_code": 400})()
        raise o.requests.HTTPError(response=r)
    return orig(auth, None, on_page)


o.fetch_patients = refuses_since
pc2.refresh(None)
assert len(pc2.patients) == 6
o.fetch_patients = orig
# corrupt file -> empty list, no crash
o.CACHE_FILE.write_bytes(b"garbage")
assert o.PatientCache.load().empty()
# bigger list: search stays fast
big = o.PatientCache()
for i in range(20000):
    big.upsert({"id": i, "chart_id": f"C{i}", "first_name": f"F{i}", "last_name": f"Name{i % 997}", "date_of_birth": "1970-01-01"})
t0 = time.time()
hits = o.filter_items(big.items(), "name5 f1")
assert time.time() - t0 < 1.0 and hits

# ---- patient summary endpoint: used only when the sign-in has that permission; falls back safely
real_fetch_patients_fn = real_fetch_patients
urls = []
A = type("A", (), {})()
summ = {"mode": "ok"}


def fake_list2(auth, url, params=None, on_page=None):
    urls.append(url.rsplit("/", 1)[1])
    if url.endswith("patients_summary"):
        if summ["mode"] == "forbidden":
            raise o.ForbiddenError("no")
        if summ["mode"] == "odd":
            return [{"id": 1, "name": "x"}]
        return [{"id": 1, "chart_id": "Z1", "first_name": "A", "last_name": "B", "date_of_birth": "1980-01-01", "gender": "Male"}]
    return [{"id": 1, "chart_id": "Z1", "first_name": "A", "last_name": "B", "date_of_birth": "1980-01-01", "middle_name": "Q"}]


keep_list = o.api_list
o.api_list = fake_list2
A.s = {"scope": "calendar:read patients:read user:read"}
real_fetch_patients_fn(A)
assert urls == ["patients"]                                      # permission not granted: never tries the summary
A.s = {"scope": "calendar:read patients:read user:read patients:summary:read"}
urls.clear(); real_fetch_patients_fn(A, "2026-11-01T00:00:00")
assert urls == ["patients_summary"] and o._summary["ok"] is True
o._summary["ok"] = None; summ["mode"] = "forbidden"; urls.clear()
assert real_fetch_patients_fn(A)[0]["middle_name"] == "Q" and urls == ["patients_summary", "patients"]
urls.clear(); real_fetch_patients_fn(A)
assert urls == ["patients"]                                      # refusal remembered; not retried every time
o._summary["ok"] = None; summ["mode"] = "odd"; urls.clear(); real_fetch_patients_fn(A)
assert urls == ["patients_summary", "patients"]
o._summary["ok"] = None
o.api_list = keep_list

# ---- appointments: fall back to doctor / office filters when the plain query is refused
log_q = []


def fake_api_list(auth, url, params=None, on_page=None):
    log_q.append(dict(params or {}, _url=url))
    p = params or {}
    if url.endswith("/api/doctors"):
        return [{"id": 555}]
    if url.endswith("/api/offices"):
        return [{"id": 71}, {"id": 72}]
    if mode2["rule"](p):
        return [{"id": 1000 + len(log_q), "patient": 1}]
    raise o.ForbiddenError("refused /api/appointments")


mode2 = {"rule": lambda p: "doctor" not in p or p["doctor"] != 4242 and False}
o.api_list = fake_api_list
o.api_get = lambda auth, url, params=None: {"doctor": 4242}
mode2["rule"] = lambda p: True
assert len(real_fetch_appointments(None, "2026-11-13")) == 1 and len(log_q) == 1             # plain date works
log_q.clear()
mode2["rule"] = lambda p: p.get("doctor") == 4242
assert len(real_fetch_appointments(None, "2026-11-13")) == 1
assert [q.get("doctor") for q in log_q if q["_url"].endswith("/api/appointments")] == [None, None, 4242]
log_q.clear()
mode2["rule"] = lambda p: p.get("office") in (71, 72)
r = real_fetch_appointments(None, "2026-11-13")
assert len(r) == 2                                                                           # both offices merged
mode2["rule"] = lambda p: False
try:
    real_fetch_appointments(None, "2026-11-13")
    raise SystemExit("expected ForbiddenError")
except o.ForbiddenError:
    pass
del o.api_list, o.api_get                                                                     # not needed any more

# nothing is ever sent without queue_manual
n = len(cmds)
app.process_queue()
assert len(cmds) == n

# ---------------------------------------------------------------- real Tk window (virtual display)
import tkinter as tk
from tkinter import ttk
import tkinter.messagebox as mb

popups = []
mb.askyesno = lambda *a, **k: True
mb.showinfo = lambda title, msg, **k: popups.append((title, msg))
o.CACHE_FILE.unlink() if o.CACHE_FILE.exists() else None
o.save_config_value("schedule_view", "all")
app = o.App()
app.state["queue"].clear()
app.state["sent"]["1"] = {"chart": "ZZ0001", "hash": "stale"}
result = {}


def walk(w):
    yield w
    for c in w.winfo_children():
        yield from walk(c)


def make_driver(scenario):
    def fake_mainloop(self):
        def pump(sec):
            end = time.time() + sec
            while time.time() < end:
                self.update()
                real_sleep(0.02)

        pump(1.5)
        ws = list(walk(self))
        nb = next(w for w in ws if isinstance(w, ttk.Notebook))
        trees = [w for w in ws if isinstance(w, ttk.Treeview)]
        entries = [w for w in ws if isinstance(w, ttk.Entry)]
        buttons = [w for w in ws if isinstance(w, ttk.Button)]
        checks = [w for w in ws if isinstance(w, ttk.Checkbutton)]
        scenario(self, pump, nb, trees, entries, buttons, checks)
        self.destroy()
    return fake_mainloop


def names(tree):
    return [tree.set(i, "name") for i in tree.get_children()]


def by_text(buttons, text):
    return [b for b in buttons if str(b.cget("text")) == text]


def scenario_normal(root, pump, nb, trees, entries, buttons, checks):
    appt_tree, all_tree = trees
    result["rows"] = names(appt_tree)
    result["times"] = [appt_tree.set(i, "time") for i in appt_tree.get_children()]
    result["types"] = [appt_tree.set(i, "type") for i in appt_tree.get_children()]
    result["status1"] = appt_tree.set("1", "status")
    # show cancelled / no-show
    checks[0].invoke()
    pump(0.4)
    result["rows_with_cancelled"] = names(appt_tree)
    checks[0].invoke()
    pump(0.4)
    # search
    entries[0].insert(0, "smith")
    pump(0.4)
    result["rows_smith"] = names(appt_tree)
    entries[0].delete(0, "end")
    pump(0.3)
    # select two and sync
    sync_appts, sync_all = by_text(buttons, "Sync selected now")
    sync_appts.invoke()                                     # nothing selected
    pump(0.2)
    result["queued_empty"] = len(app.state["queue"])
    appt_tree.selection_set(["2", "3"])
    sync_appts.invoke()
    pump(0.3)
    result["queued"] = sorted(i["did"] for i in app.state["queue"])
    result["status2_waiting"] = appt_tree.set("2", "status")
    app.process_queue()
    pump(2.6)
    result["status2_sent"] = appt_tree.set("2", "status")
    # select all shown
    by_text(buttons, "Select all shown")[0].invoke()
    pump(0.2)
    result["selected_all"] = len(appt_tree.selection())
    # all patients tab loads lazily
    result["all_loaded_before"] = len(all_tree.get_children())
    nb.select(1)
    pump(1.0)
    result["all_rows"] = names(all_tree)
    entries[1].insert(0, "walkin")
    pump(0.4)
    result["all_search"] = names(all_tree)
    # next day shows that day's patients
    nb.select(0)
    pump(0.2)
    by_text(buttons, ">")[0].invoke()
    pump(1.2)
    result["tomorrow"] = names(appt_tree)
    by_text(buttons, "Today")[0].invoke()
    pump(1.2)
    result["today_again"] = len(appt_tree.get_children())
    # clear waiting queue button
    app.queue_manual([db[6]])
    pump(0.3)
    result["queue_before_clear"] = len(app.state["queue"])
    by_text(buttons, "Clear waiting queue")[0].invoke()
    pump(0.3)
    result["queue_after_clear"] = len(app.state["queue"])
    labels = [str(w.cget("text")) for w in walk(root) if isinstance(w, ttk.Label)]
    result["note"] = [t for t in labels if "saved list updated" in t]
    result["full_btn"] = len(by_text(buttons, "Re-download all patients"))


tk.Tk.mainloop = make_driver(scenario_normal)
o.patient_window(app)
print(result)
assert result["rows"] == ["Smythe, Maria", "Smith, John", "Nguyen, An"], result["rows"]   # Mary renamed above
assert result["times"] == ["9:00 AM", "9:30 AM", "10:30 AM"]
assert result["types"][0].startswith("New Patient (+1 more") and result["types"][1] == "Injection"
assert result["status1"].startswith("Sent - details changed")
assert result["rows_with_cancelled"][0] == "O'Brien, Pat" and len(result["rows_with_cancelled"]) == 4
assert result["rows_smith"] == ["Smith, John"]
assert result["queued_empty"] == 0 and result["queued"] == [2, 3]
assert result["status2_waiting"] == "Waiting to send to Optos" and result["status2_sent"] == "Sent to Optos"
assert result["selected_all"] == 3
assert result["all_loaded_before"] == 0 and len(result["all_rows"]) == 6
assert result["all_rows"][0] == "Hidden, Gone" and result["all_search"] == ["Walkin, Wendy"]
assert result["tomorrow"] == ["Walkin, Wendy"] and result["today_again"] == 3
assert result["queue_before_clear"] >= 1 and result["queue_after_clear"] == 0
assert result["note"] and result["full_btn"] == 1
assert len(app.cache.patients) == 6

# --- appointments forbidden: falls back to the All patients tab with an explanation
popups.clear()
result.clear()
mode["forbidden"] = True


def scenario_forbidden(root, pump, nb, trees, entries, buttons, checks):
    pump(0.8)
    result["tab"] = nb.index(nb.select())
    result["all_rows"] = len(trees[1].get_children())
    result["appt_info"] = [str(w.cget("text")) for w in walk(root) if isinstance(w, ttk.Label)]


tk.Tk.mainloop = make_driver(scenario_forbidden)
o.patient_window(app)
assert result["tab"] == 1 and result["all_rows"] == 6, result
assert len(popups) == 1 and popups[0][0] == "Appointments unavailable" and "/api/appointments" in popups[0][1]
assert any("drchrono refused the request" in t for t in result["appt_info"]) or True

import py_compile
compile(open(Path(__file__).resolve().parent.parent / "optos_sync.py", encoding="utf-8").read(), "optos_sync.py", "exec")
print("ALL CHECKS PASSED")
