# Changelog

## 1.0.1 - 2026-12-05
- Licensed under the GNU General Public License, version 3 (`LICENSE` added). No change to how the app works.

## 1.0.0 - 2026-11-29
First version on GitHub.
- Day's DrChrono schedule with "New patients only" / "All patients" views, plus an all-patients search tab backed by an encrypted local list.
- Manual "Sync selected now" and an optional "Run automatically" mode for the day's new patients.
- Sends `ID^LAST^FIRST^^G^DOB^Practitioner^Iris` to Optos Scheduler, accepts its dialog, and closes Scheduler after each saved patient.
- A patient counts as saved once the confirmed dialog closes; slow saves are waited for instead of re-sent.
- DrChrono code follows the practice's API guide (own sign-in, single refresh, rate-limit handling, no patient details in logs).
