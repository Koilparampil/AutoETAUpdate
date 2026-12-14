# Code copied from ETAutomationsAPI

AutoETAUpdate talks to QuickBooks Online and VShipCRM with the code of the `eta` tool. So that this
repository installs and runs on its own, the modules it needs are **copied in, unchanged**:

| | |
|---|---|
| Source repository | <https://github.com/Koilparampil/ETAutomationsAPI> |
| Branch | `build-program` |
| Commit | `489b25b3cb35c57e02659f253d3c58f829e00292` |
| Source folder | `src/eta_automations/` |
| Copied to | `src/auto_eta_update/_vendor/eta_automations/` |
| Record | `src/auto_eta_update/_vendor/manifest.json` (source commit and a SHA-256 per file) |

Every import inside those modules is relative, so they work under another parent package without a single
edit. The Python package name `eta_automations` is not taken: the `eta` tool and AutoETAUpdate can be
installed in the same environment.

## What was copied

19 files, about 6,400 lines:

| Files | Why |
|---|---|
| `qbo/client.py`, `qbo/auth.py` | Invoice lookup by number, the sparse update of the ETA custom field (stale-object retry, verification), QuickBooks OAuth with refresh-token rotation |
| `vship/client.py`, `vship/logic.py` | VShip login, booking search and best match, booking detail, the expected-arrival-date PATCH |
| `config.py`, `models.py` | The `.env` settings (same variable names, same defaults, same state folder as the `eta` tool) |
| `http.py`, `auth.py`, `errors.py`, `token_store.py`, `clock.py` | HTTP retries, token handling, error classes, `tokens.json` |
| `logging_setup.py` | Console and file logging with secrets masked |
| `run_lock.py` | The lock that keeps two runs (of either program) from overlapping |
| `prompt.py`, `ui.py` | The interruptible `[y/N]` prompt and the file picker of double-click mode |
| `qbo/email.py` | **Never used.** It is here only because `QboClient.aclose()` imports two names from it. AutoETAUpdate builds the QuickBooks client without a state folder and without e-mail settings, so no e-mail code can run (see `tests/test_eta_only.py`) |
| `__init__.py` (3×) | Package markers and the version string used in the HTTP `User-Agent` |

Not copied: the pipeline, the command line, the business rules for notices, the ledger, the output files and
every carrier client. The two small rules AutoETAUpdate shares with them (the notice suffixes `A` / `AA` and the
carriers' booking-number shapes) are written out in `src/auto_eta_update/booking.py` and tested against the
examples of the eta tool's specification.

## Rules

1. **Never edit a copied file.** A fix belongs in ETAutomationsAPI; then re-copy. `tests/test_vendor.py` fails
   when a copy differs from the manifest.
2. Re-copy from a checkout of ETAutomationsAPI (it records the new commit and hashes):

   ```sh
   python tools/sync_vendor.py --source ../ETAutomationsAPI
   python -m pytest
   ```

3. Check without changing anything:

   ```sh
   python tools/sync_vendor.py --check
   python tools/sync_vendor.py --source ../ETAutomationsAPI --check     # also against that checkout
   ```

4. If a newer version of a copied module imports a module that is not in the list, add it to `FILES` in
   `tools/sync_vendor.py` (`tests/test_vendor.py` names the missing one).

Messages produced by the copied code sometimes mention commands of the `eta` tool (`eta qbo-auth`,
`eta qbo-fields`, `eta probe qbo`). They mean that tool; AutoETAUpdate has no such commands of its own.
