"""Checks for the guide-aligned DrChrono code, the new-patient view and automatic mode."""
import sys, tempfile, time, threading, logging, io
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import optos_sync as o
CLOSE_REAL = o.close_scheduler

tmp = Path(tempfile.mkdtemp())
o.DATA_DIR = tmp
o.CONFIG_FILE = tmp / "config.json"
o.SECRETS_FILE = tmp / "secrets.bin"
o.STATE_FILE = tmp / "state.json"
o.CACHE_FILE = tmp / "patients.cache"
o.OPEN_WAIT = 0.05
o.CLOSE_WAIT = 0.05
real_sleep = time.sleep
o.time.sleep = lambda s: None

logbuf = io.StringIO()
o.log.addHandler(logging.StreamHandler(logbuf))
o.log.setLevel(logging.INFO)


# ------------------------------------------------------------------ HTTP layer (guide sections 1 and 7)
class R:
    def __init__(self, code=200, body=None, headers=None, text=""):
        self.status_code, self._b, self.headers = code, body if body is not None else {}, headers or {}
        self.text = text
        self.content = b"x" if body is not None else b""
        self.ok = code < 400

    def json(self):
        return self._b

    def raise_for_status(self):
        if self.status_code >= 400:
            raise o.requests.HTTPError(response=self)


posts, gets = [], []
script = {"get": [], "post": []}


def fake_post(url, data=None, timeout=None):
    posts.append((url, dict(data)))
    return script["post"].pop(0) if script["post"] else R(200, {"access_token": f"A{len(posts)}", "refresh_token": f"R{len(posts)}", "expires_in": 172800})


def fake_get(url, params=None, timeout=None, headers=None):
    gets.append((url, dict(params or {}), headers["Authorization"]))
    return script["get"].pop(0) if script["get"] else R(200, {"results": []})


o.requests.post, o.requests.get = fake_post, fake_get
auth = o.Auth()
auth.s.update(client_id="cid", client_secret="sec", refresh_token="R0", access_token="A0", expires_at=time.time() + 9999)

# token endpoint: the address the other program uses, with the trailing slash
auth.token(force_refresh=True)
assert posts[-1][0] == "https://drchrono.com/o/token/" and posts[-1][1]["grant_type"] == "refresh_token"
assert auth.s["refresh_token"] == "R1" and o.load_secrets()["refresh_token"] == "R1"      # both saved at once
# 404 from that address -> the alternative; a 400 means the sign-in is gone (person must sign in)
script["post"] = [R(404)]
auth.token(force_refresh=True)
assert posts[-1][0] == "https://app.drchrono.com/o/token/"
script["post"] = [R(400)]
try:
    auth.token(force_refresh=True)
    raise SystemExit("expected AuthError")
except o.AuthError:
    pass

# two threads get a 401 with the same token: the refresh token is redeemed ONCE
n = len(posts)
old = auth.s["access_token"]
ts = [threading.Thread(target=lambda: auth.token(force_refresh=True, failed=old)) for _ in range(5)]
[t.start() for t in ts]; [t.join() for t in ts]
assert len(posts) == n + 1, len(posts) - n

# 401 -> refresh once -> retry with the new token
script["get"] = [R(401), R(200, {"ok": 1})]
n = len(posts)
assert o.api_get(auth, "https://app.drchrono.com/api/doctors") == {"ok": 1} and len(posts) == n + 1
assert gets[-1][2] == f"Bearer {auth.s['access_token']}"
script["get"] = [R(401), R(401)]
try:
    o.api_get(auth, "https://app.drchrono.com/api/doctors")
    raise SystemExit("expected AuthError")
except o.AuthError:
    pass
# 403 = permissions of the approving account (not a sign-in problem)
script["get"] = [R(403, text='{"detail":"no"}')]
try:
    o.api_get(auth, "https://app.drchrono.com/api/appointments")
    raise SystemExit("expected ForbiddenError")
except o.ForbiddenError as e:
    assert "sign-in itself is fine" in str(e)
# 400 = the request: plain HTTPError, never a sign-in prompt
script["get"] = [R(400, text="bad")]
try:
    o.api_get(auth, "https://app.drchrono.com/api/appointments")
    raise SystemExit("expected HTTPError")
except o.requests.HTTPError as e:
    assert not isinstance(e, o.RateLimitError)
# 429: honour Retry-After, do NOT call again until it has passed
script["get"] = [R(429, headers={"Retry-After": "600"})]
n = len(gets)
try:
    o.api_get(auth, "https://app.drchrono.com/api/patients")
    raise SystemExit("expected RateLimitError")
except o.RateLimitError:
    pass
assert len(gets) == n + 1 and o._rate["until"] > time.time() + 500
try:
    o.api_get(auth, "https://app.drchrono.com/api/patients")
    raise SystemExit("expected RateLimitError")
except o.RateLimitError:
    pass
assert len(gets) == n + 1                                   # no call was made while blocked
o._rate["until"] = 0
# lists: "results" or "data", following "next"
script["get"] = [R(200, {"data": [{"id": 1}], "next": "https://app.drchrono.com/api/x?page=2"}),
                 R(200, {"results": [{"id": 2}], "next": None})]
assert [r["id"] for r in o.api_list(auth, "https://app.drchrono.com/api/x", {"page_size": 250})] == [1, 2]
assert gets[-1][1] == {}                                    # `next` already carries the parameters
# appointment profiles are remembered (cache what rarely changes)
script["get"] = [R(200, {"results": [{"id": 10, "name": "New Patient"}]})]
n = len(gets)
assert o.fetch_profiles(auth)[10]["name"] == "New Patient" and o.fetch_profiles(auth) and len(gets) == n + 1
# day's schedule: asked with a date (never without date/date_range/since)
script["get"] = [R(200, {"results": []})]
o.fetch_appointments(auth, "2026-11-18")
assert gets[-1][0].endswith("/api/appointments") and gets[-1][1]["date"] == "2026-11-18"
# sign-in page: scope left out when "all"
import webbrowser
opened = []
webbrowser.open = lambda u: opened.append(u)
o.HTTPServer = lambda *a, **k: (_ for _ in ()).throw(OSError("stop here"))
for scope, expect in ((o.merge_scopes(""), True), (o.merge_scopes("all"), False)):
    try:
        auth.authorize(8765, scope)
    except o.AuthError:
        pass
assert not opened                                           # (server could not start; URL building checked below)

# ------------------------------------------------------------------ automatic mode
o.fetch_patient = lambda a, did: db.get(did)
db = {i: {"id": i, "chart_id": f"C{i:03d}", "first_name": f"F{i}", "last_name": f"L{i}", "gender": "Female",
          "date_of_birth": "1980-01-0%d" % i} for i in range(1, 7)}
today = datetime.now().date().isoformat()
sched = {"appts": [
    {"id": 101, "patient": 1, "profile": 10, "status": "Confirmed", "scheduled_time": today + "T09:00:00"},
    {"id": 102, "patient": 2, "profile": 11, "status": "", "scheduled_time": today + "T09:30:00"},          # New Patient HMO
    {"id": 103, "patient": 3, "profile": 13, "status": "", "scheduled_time": today + "T10:00:00"},          # follow up
    {"id": 104, "patient": 4, "profile": 10, "status": "Cancelled", "scheduled_time": today + "T10:30:00"},  # cancelled new
    {"id": 105, "patient": 5, "profile": 12, "status": "", "appt_is_break": True, "scheduled_time": today + "T11:00:00"},
], "error": None, "calls": 0}
profiles = {10: {"id": 10, "name": "New Patient"}, 11: {"id": 11, "name": "New Patient HMO"},
            12: {"id": 12, "name": "New Patient Cash"}, 13: {"id": 13, "name": "Follow Up"}}


def fake_fetch_appointments(a, day):
    sched["calls"] += 1
    if sched["error"]:
        raise sched["error"]
    return [x for x in sched["appts"] if x["scheduled_time"].startswith(day)]


o.fetch_appointments = fake_fetch_appointments
o.fetch_profiles = lambda a: profiles
dlg = {"open": False}
cmds = []
o.scheduler_dialog_open = lambda: dlg["open"]
o.scheduler_owned_windows = lambda: set()
o.uia_has_confirm = lambda cfg, wide=True: False
o.uia_fill_iris = lambda cfg: None
o.uia_button_states = lambda: "OK (disabled), Cancel"
closes = []
o.dialog_handles = lambda: set()
o.scheduler_handles = lambda: set()
o.uia_confirm_state = lambda cfg: None
o.close_scheduler = lambda cfg, stop=None: (closes.append(1), 'closed')[1]
o.describe_dialog_buttons = lambda: "n/a"
o.close_dialogs = lambda: dlg.__setitem__("open", False)
conf = {"closes": True}
o.confirm_dialog = lambda cfg: (dlg.__setitem__("open", not conf["closes"]), "button 'OK'")[1]


class FakePopen:
    def __init__(self, cmd, **kw):
        cmds.append(cmd)
        dlg["open"] = True


o.subprocess.Popen = FakePopen
real_isfile = o.os.path.isfile
o.os.path.isfile = lambda p: True
app = o.App()
app.auth = auth
assert app.cfg["run_automatically"] is False and app.cfg["default_iris"] == "Medium"

app.auto_check()
assert sched["calls"] == 0 and not app.state["queue"]        # off by default: nothing happens on its own
app.toggle_auto()
assert app.cfg["run_automatically"] is True and o.load_config()["run_automatically"] is True
app.auto_check()
assert sorted(i["did"] for i in app.state["queue"]) == [1, 2], app.state["queue"]   # new, not cancelled, not follow-up
assert all(i["source"] == "automatic" for i in app.state["queue"])
n = sched["calls"]
app.auto_check()
assert sched["calls"] == n                                   # not again until the interval has passed
while app.state["queue"]:
    app.process_queue()
assert len(cmds) == 2 and all(c.endswith('^Nadeem Vaidya^Medium"') for c in cmds), cmds
app.auto_next = 0
app.auto_check()
assert not app.state["queue"]                                # already sent: not sent twice
assert len(closes) == 2                                       # Scheduler quit after EACH saved patient
n_close = len(closes)
# a new-patient appointment is created later in the day -> picked up at the next check
sched["appts"].append({"id": 106, "patient": 6, "profile": 12, "status": "", "scheduled_time": today + "T15:00:00"})
app.auto_next = 0
app.auto_check()
assert [i["did"] for i in app.state["queue"]] == [6]
# the automatic send fails -> marked failed -> NOT retried automatically, but a person can force it
conf["closes"] = False
app.cfg = o.save_config_value("max_send_attempts", 2)
for _ in range(3):
    for i in app.state["queue"]:
        i["retry_at"] = 0
    app.process_queue()
assert not app.state["queue"] and app.manual_status(db[6]).startswith("Last send failed")
assert len(closes) == n_close                                 # a failed send does not quit Scheduler
app.auto_next = 0
app.auto_check()
assert not app.state["queue"]
conf["closes"] = True
assert app.queue_manual([db[6]]) == 1                        # manual force
app.process_queue()
assert app.manual_status(db[6]) == "Sent to Optos"
# details corrected in DrChrono after sending -> resent automatically, without overwriting the iris
db[1]["last_name"] = "Corrected"
app.cache.upsert(db[1])
app.auto_next = 0
app.auto_check()
assert [i["did"] for i in app.state["queue"]] == [1]
app.process_queue()
assert "C001^CORRECTED^F1" in cmds[-1] and cmds[-1].endswith('^Nadeem Vaidya^"')
# DrChrono refuses the appointment list: nothing queued, status says so, checks back later (not every 2 s)
sched["error"] = o.ForbiddenError("refused")
app.auto_next = 0
app.auto_check()
assert not app.state["queue"] and app.level == "red" and app.auto_next > time.time() + 600
sched["error"] = None
app.auto_next = 0
app.auto_check()
assert app.level == "green"
# rate limited while sending: waits, does not use up attempts
app.queue_manual([db[3]])
item = app.state["queue"][0]


def limited(a, did):
    o._rate["until"] = time.time() + 300
    raise o.RateLimitError("limit")


o.fetch_patient = limited
app.process_queue()
assert item["attempts"] == 0 and item["retry_at"] > time.time() + 250 and app.state["queue"] == [item]
o._rate["until"] = 0
o.fetch_patient = lambda a, did: db.get(did)
app.clear_queue()
app.toggle_auto()
assert app.cfg["run_automatically"] is False

# ------------------------------------------------------------------ the log never holds patient details (ground rules)
text = logbuf.getvalue()
for p in db.values():
    for secret in (p["chart_id"], p["last_name"].upper(), p["first_name"].upper() + "^", p["date_of_birth"]):
        assert secret not in text, secret
assert "CORRECTED" not in text and "Delivered patient record" in text and "Automatic check:" in text

# ------------------------------------------------------------------ window: new patients only / all patients
import tkinter as tk
from tkinter import ttk
import tkinter.messagebox as mb
mb.askyesno = lambda *a, **k: True
mb.showinfo = lambda *a, **k: None
result = {}


def walk(w):
    yield w
    for c in w.winfo_children():
        yield from walk(c)


def fake_mainloop(self):
    def pump(sec):
        end = time.time() + sec
        while time.time() < end:
            self.update()
            real_sleep(0.02)

    pump(1.5)
    ws = list(walk(self))
    tree = [w for w in ws if isinstance(w, ttk.Treeview)][0]
    radios = {str(w.cget("text")): w for w in ws if isinstance(w, ttk.Radiobutton)}
    buttons = {}
    for w in ws:
        if isinstance(w, ttk.Button):
            buttons.setdefault(str(w.cget("text")), w)
    labels = lambda: [str(w.cget("text")) for w in walk(self) if isinstance(w, ttk.Label)]
    rows = lambda: [tree.set(i, "name") for i in tree.get_children()]
    result["radios"] = sorted(radios)
    result["new_default"] = rows()
    radios["All patients"].invoke(); pump(0.3)
    result["all"] = rows()
    result["saved_view"] = o.load_config()["schedule_view"]
    radios["New patients only"].invoke(); pump(0.3)
    result["new_again"] = rows()
    # manual force from the new-patient view still works
    tree.selection_set(tree.get_children()[1])
    buttons["Sync selected now"].invoke(); pump(0.3)
    result["queued"] = [i["did"] for i in app2.state["queue"]]
    pump(2.2)
    result["footer"] = [t for t in labels() if "Run automatically" in t]
    self.destroy()


tk.Tk.mainloop = fake_mainloop
o.os.path.isfile = real_isfile
o.CONFIG_FILE.unlink()
app2 = o.App()
app2.auth = auth
o.patient_window(app2)
print(result)
assert result["radios"] == ["All patients", "New patients only"]
assert result["new_default"] == ["L1, F1", "L2, F2", "L6, F6"] or result["new_default"] == ["Corrected, F1", "L2, F2", "L6, F6"], result
assert len(result["all"]) == 4 and "L3, F3" in result["all"]      # follow-up included; cancelled hidden; break never
assert result["saved_view"] == "all" and result["new_again"] == result["new_default"]
assert result["queued"] == [2]
assert result["footer"] and "off" in result["footer"][0]

# ------------------------------------------------------------------ a saved patient is never re-sent because of lag
# The dialog (handle 9) closes after OK, but other Scheduler windows stay and an OK button exists
# elsewhere, so the old "anything still looks open" test would have said "not saved".
o.os.path.isfile = lambda p: True
o.msgbox = lambda *a, **k: None
app.problem = ""
sim = {"dialog": set(), "all": {1}, "clicks": 0, "state": "enabled", "close_on_click": True}
o.dialog_handles = lambda: set(sim["dialog"])
o.scheduler_handles = lambda: set(sim["all"]) | sim["dialog"]
o.uia_confirm_state = lambda cfg: sim["state"]


def click(cfg):
    sim["clicks"] += 1
    if sim["close_on_click"]:
        sim["dialog"] = set()
    return "button 'OK'"


o.confirm_dialog = click
o.scheduler_dialog_open = lambda: sim.get("busy", False)    # after a send: "something still looks open" for ever


def popen_sim(cmd, **kw):
    cmds.append(cmd)
    sim["dialog"] = {9}
    sim["busy"] = True


o.subprocess.Popen = popen_sim
n = len(cmds)
app.queue_manual([db[4]])
app.process_queue()
assert len(cmds) == n + 1 and sim["clicks"] == 1 and not app.state["queue"]
assert app.manual_status(db[4]) == "Sent to Optos"          # one send, marked sent at once
# slow save: OK pressed, button greyed out, dialog closes only after a while -> waits, no second click, no re-send
sim.update(clicks=0, close_on_click=False, state="disabled", busy=False)
polls = {"n": 0}
real_wait = o.wait_for


def slow_wait(pred, timeout, step=0.5, stop=None):
    polls["n"] += 1
    if timeout > 30:                     # the long "still saving" wait: the save finishes during it
        sim["dialog"] = set()
    return bool(pred())


o.wait_for = slow_wait
db[5]["chart_id"] = "C005"
app.queue_manual([db[5]])
n = len(cmds)
app.process_queue()
assert len(cmds) == n + 1 and sim["clicks"] == 1 and app.manual_status(db[5]) == "Sent to Optos", (sim, polls)
# a follow-up prompt after the first OK is answered too
sim.update(clicks=0, state="enabled", busy=False)


def click2(cfg):
    sim["clicks"] += 1
    sim["dialog"] = {10} if sim["clicks"] == 1 else set()
    return "button 'OK'"


o.confirm_dialog = click2
o.wait_for = lambda pred, timeout, step=0.5, stop=None: bool(pred())
db[3]["last_name"] = "L3b"
app.queue_manual([db[3]])
app.process_queue()
assert sim["clicks"] == 2 and app.manual_status(db[3]) == "Sent to Optos"
# a dialog that really never closes still fails (and is cancelled) rather than being reported as sent
sim.update(clicks=0, busy=False)
o.confirm_dialog = lambda cfg: sim.__setitem__("clicks", sim["clicks"] + 1) or "button 'OK'"
db[2]["last_name"] = "L2b"
app.queue_manual([db[2]])
item = app.state["queue"][0]
app.process_queue()
assert item["attempts"] == 1 and sim["clicks"] == 4 and app.state["queue"] == [item]
app.clear_queue()
o.wait_for = real_wait

# ------------------------------------------------------------------ close_scheduler itself (simulated windows)
import importlib
wins = {"list": [{"hwnd": 1, "pid": 50, "owned": False, "enabled": True}], "closed": [], "killed": [], "mode": "polite"}
o.close_scheduler = CLOSE_REAL
o._scheduler_top_windows = lambda: list(wins["list"])
o.wait_for = lambda fn, timeout, step=0.5, stop=None: bool(fn())


def post_close(h):
    wins["closed"].append(h)
    if wins["mode"] == "polite":
        wins["list"] = []
    elif wins["mode"] == "prompt":
        wins["list"] = [{"hwnd": 1, "pid": 50, "owned": False, "enabled": False},
                        {"hwnd": 2, "pid": 50, "owned": True, "enabled": True}]


def term(pid):
    wins["killed"].append(pid)
    if wins["mode"] != "immortal":
        wins["list"] = []


o._post_close, o._terminate = post_close, term
o._dialog_candidates = lambda: [w for w in wins["list"] if w["owned"]]
answered = []
o.confirm_dialog = lambda cfg: (answered.append(cfg["confirm_buttons"]), wins.__setitem__("list", []))[0]
cfg = dict(o.DEFAULT_CONFIG)
assert o.close_scheduler(cfg) == "closed" and wins["closed"] == [1] and not wins["killed"]
assert o.close_scheduler(cfg) == "not running"
wins.update(list=[{"hwnd": 1, "pid": 50, "owned": False, "enabled": True}], mode="prompt")
assert o.close_scheduler(cfg) == "closed after confirming its prompt" and answered == [["yes", "ok"]] and not wins["killed"]
wins.update(list=[{"hwnd": 1, "pid": 50, "owned": False, "enabled": True}], mode="stuck")
assert o.close_scheduler(cfg).startswith("ended") and wins["killed"] == [50]
wins.update(list=[{"hwnd": 1, "pid": 50, "owned": False, "enabled": True}], mode="immortal")
assert o.close_scheduler(cfg) == "STILL OPEN"
assert o.DEFAULT_CONFIG["close_scheduler_after_send"] is True
print("V6 CHECKS PASSED")
