# Optos / DrChrono Patient Sync

Tray app for the Optos computer. It shows the day's DrChrono schedule, and sends the patients you choose (or, in automatic mode, the day's new patients) to Optos Scheduler with `Scheduler.exe -sp "..."`.

Its DrChrono code follows the practice's "Working with the DrChrono API" guide (sign-in, token refresh, schedule, error meanings, ground rules).

## Using the window
It opens when the app starts (switch off with `open_window_on_start` in `config.json`). Reopen it by double-clicking the tray icon or choosing **Open patient list...**.

**Appointments tab**
- **New patients only / All patients.** *New patients only* shows appointments whose profile contains "New Patient" (so New Patient, New Patient Cash, New Patient HMO and other variants). *All patients* shows every appointment of the day: new, follow-up and any other profile. The choice is remembered. The text that counts as "new" is the `new_patient_match` setting.
- Each row: time, name, chart ID, date of birth, appointment type and status. A patient with several appointments appears once; if one of them is a new-patient appointment, that is the one shown.
- `<`, `>` and **Today** change the day. Today's list refreshes every 5 minutes; **Refresh list** refreshes on demand.
- Cancelled, no-show and rescheduled appointments are hidden unless you tick **Show cancelled / no-show**. Blocked time and breaks are never shown.
- **Search** filters by name, chart ID, birth date or appointment type.
- Select patients (Ctrl-click, Shift-click or **Select all shown**) and press **Sync selected now**. This manual send always works, whether or not automatic mode is on, and is how you re-send a patient whose send failed.

**All patients (search) tab**
- Every patient, from a list saved in an encrypted local file so searching is instant. The app fetches changed patients every 15 minutes and re-downloads the list once a day. **Re-download all patients** forces a fresh copy.

**Optos sync status column**
- *Not sent* / *Waiting to send to Optos* / *Sent to Optos*
- *Sent - details changed in drchrono since*: name, DOB, gender or chart ID changed after sending. Sync again to update Optos.
- *Last send failed - select and sync again*: Scheduler did not accept the patient. The tray shows a notification.

**Footer:** how many patients are waiting, whether automatic mode is on (with the time and result of its last check), and **Clear waiting queue**.

## Run automatically
Tray menu > **Run automatically** (a tick shows it is on; off by default). While on, every 5 minutes (`auto_check_minutes`) the app reads **today's** schedule and sends each patient who has a new-patient appointment (same rule as the *New patients only* view) and has not been sent yet. A new-patient appointment created during the day is picked up at the next check.
- Cancelled, no-show and rescheduled appointments are skipped.
- If a sent patient's details are corrected in DrChrono later that day, the patient is sent again so Optos is updated.
- If an automatic send fails, the patient is marked *Last send failed* and is **not** retried automatically. Select the patient and press **Sync selected now** to force it.
- If DrChrono refuses the appointment list, automatic mode sends nothing and the tray icon turns red.

## What it sends
`ID^FAMILYNAME^GIVENNAME^^G^YYYYMMDD^Nadeem Vaidya^Medium`
- ID = DrChrono chart ID (max 20 chars). Names in ALL CAPS; middle names and nicknames are never sent.
- Gender: M / F / O (blank if DrChrono has none).
- Practitioner = `default_practitioner`. Iris = `default_iris`, default **Medium**. It must match an iris category defined in Optos (usually Light, Medium, Dark). Existing installs with a blank or Light iris are switched to Medium automatically.
- When the app re-sends a patient it already sent (an update), the iris is left out, so a category the technician chose in Optos is not overwritten.

Limits:
- If a patient's chart ID changes in DrChrono, Optos creates a new record; the command line cannot merge or delete the old one.
- Optos records typed in by hand under a different ID are not found by the command line and will be duplicated.

## Scheduler's dialog (accepting it automatically)
Optos's command line has one command, `-sp`, and it always opens the patient-details dialog. There is no switch to make Scheduler save without it, so the app accepts the dialog itself:
1. If the iris drop-down is empty it chooses `default_iris`. It never changes a value already there.
2. It presses the button named OK, Save, Yes, Accept, Apply or Done (`confirm_buttons`) through Windows UI Automation: first by the button's own "invoke" action, then a window message, then a real mouse click.
3. If the details appear as a panel inside Scheduler's main window instead of a separate dialog, the button is looked for there.
4. Last resort: bring the dialog to the front and press Enter.

**When a patient counts as saved.** The app treats the patient as saved as soon as the dialog it confirmed has closed, whatever other Scheduler windows are open. If Scheduler is slow to save (OK pressed, dialog still showing), the app waits up to `save_wait_seconds` (default 90) without pressing anything again, so a slow save is not sent a second time.

**Scheduler is closed after each patient.** Scheduler shows an error when a second patient is handed to a copy that is already open, so after each saved patient the app quits Scheduler and the next patient starts it fresh. It asks Scheduler to close the normal way, answers a "do you want to exit" prompt, and only ends the program if it still has not closed. Scheduler is left alone when a send fails. Turn this off with `close_scheduler_after_send: false`; `seconds_after_close` (default 3) is the pause before the next patient.

Requirements on the Optos PC: the Windows user must stay signed in and the screen **unlocked** (no lock screen, no disconnected remote-desktop session). Windows does not let any program press buttons on a locked desktop.

If a dialog will not close, the app cancels it, retries every 30 seconds up to `max_send_attempts`, then marks the patient failed. `sync.log` lists the dialog's button captions and which were disabled (a disabled OK means Scheduler still wants a field).

To see what your Scheduler version shows: open the dialog with `Scheduler.exe -sp "TEST1^TEST^PATIENT^^M^19000101^^"`, run `OptosDrChronoSync.exe --inspect` while it is open, and look at `inspect.txt` in `%APPDATA%\OptosDrChronoSync\`. It lists control types, button captions and drop-down choices; typed-in and displayed text is hidden. Delete the test patient in Optos afterwards. Set `confirm_mode` to `"off"` to leave the dialog for a person.

## One-time setup (someone must be at the PC)
1. **DrChrono API app:** Account > API, create an application for this program with the redirect URI `http://127.0.0.1:8765/callback`. This program needs its **own** application sign-in; never copy tokens from another program (a refresh by one signs the other out).
2. **Build:** unzip, then on a Windows PC with Python 3.10+ run `build.bat`. This creates `dist\OptosDrChronoSync.exe`.
3. **Install:** copy the exe to the Optos computer and run it. Enter the Client ID and Client Secret, sign in to DrChrono in the browser and approve everything listed. Sign in as a DrChrono user who can open the schedule, ideally the same user your other DrChrono program was approved with.
4. "Start with Windows" is enabled automatically. The PC must log in to Windows automatically after a restart.

Upgrading: keep the `%APPDATA%\OptosDrChronoSync\` folder. Sign-in, settings and the record of sent patients carry over.

## If appointments won't load
Use tray menu > **Run connection test**. It writes `diagnose.txt` (HTTP codes and counts only, no patient information). Read the result this way:
- **401**: the sign-in expired. The app refreshes once; if that fails it asks you to sign in again.
- **403**: the sign-in is fine, but the DrChrono user who approved this app is not allowed to read that list, or a permission was not approved at sign-in. Choose **Sign in / update drchrono credentials...**, log in as a user who can see the schedule (the user your other DrChrono program uses works there), and approve everything. The app asks for the calendar, clinical, patients, patient-summary and user read permissions. If it is still refused, set `"oauth_scope": "all"` in `config.json` and sign in once more; the app then asks for every permission that user has.
- **400**: DrChrono refused what was asked, not who asked. Send me `diagnose.txt`.
- **429**: too many calls this hour. The app stops calling DrChrono until the time DrChrono gives; waiting patients are sent afterwards.

Optional fallback: tray menu > **Set drchrono Calendar Sync link...** (the link from DrChrono Account > Account Settings > Services). It is used only when DrChrono refuses the appointment list. It carries chart IDs, office and room but no visit types, so the new-patient view and automatic mode do not work from it.

## If Scheduler.exe is not found
Default: `C:\Program Files (x86)\Optos\Optomap Applications\Scheduler.exe`; the app also tries `C:\Program Files\...` and `Capture.exe`. If none exists, waiting patients stay queued and the tray turns red. Use tray menu > **Set Scheduler.exe location...**, or edit `scheduler_path` in `config.json` (read again before every send; single backslashes are repaired).

## Privacy and files
- `sync.log` holds counts, HTTP codes, statuses, button captions and DrChrono's internal record numbers only. It never holds names, chart IDs, birth dates or dialog text.
- Client secret, tokens and the Calendar Sync link are stored encrypted (Windows DPAPI, this Windows user only) in `%APPDATA%\OptosDrChronoSync\secrets.bin`, never in the code or `config.json`.
- `patients.cache` (chart ID, name, gender, birth date of every patient) is encrypted the same way. Keep the Optos PC's disk encrypted (BitLocker).
- `state.json` holds DrChrono record numbers, chart IDs and a fingerprint of what was sent.
- The app only reads from DrChrono. It never creates, changes or deletes anything there.

## Settings (`%APPDATA%\OptosDrChronoSync\config.json`)
`scheduler_path`, `oauth_scope`, `redirect_port`, `max_send_attempts`, `confirm_mode`, `confirm_buttons`, `default_practitioner`, `default_iris` (Medium), `new_patient_match` ("new patient"), `schedule_view` (new/all), `run_automatically`, `auto_check_minutes` (5), `close_scheduler_after_send` (true), `seconds_after_close` (3), `save_wait_seconds` (90), `open_window_on_start`, `hide_cancelled`, `auto_refresh_minutes`, `patient_update_minutes` (15), `patient_full_refresh_hours` (24).

## License
Copyright (C) 2026 Nadeem Vaidya. Released under the GNU General Public License, version 3 (see `LICENSE`). The program comes with no warranty.
