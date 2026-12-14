# AutoETAUpdate

`auto-eta-update` takes a CSV file with the columns

```
Invoice No., Customer, Carrier, Sailing, ETA
```

and writes each row's **ETA** into

- **QuickBooks Online**: the ETA custom field of the invoice with that number, and
- **VShipCRM**: the expected arrival date of the booking that invoice belongs to.

That is all it changes. It sends no e-mails, writes no VShip notes, never touches an invoice number (no `A`
suffix), no other invoice field and no QuickBooks setting. It shows a plan first and writes nothing until you
answer `y`.

It is built on the QuickBooks and VShip code of the `eta` tool
([ETAutomationsAPI](https://github.com/Koilparampil/ETAutomationsAPI), branch `build-program`). That code is
copied into this repository unchanged ([VENDORED.md](VENDORED.md)), so AutoETAUpdate installs on its own.

Contents: [Install](#install) · [One settings file](#one-settings-file) · [The input file](#the-input-file) ·
[Running it](#running-it) · [Which invoice, which booking](#which-invoice-which-booking) ·
[The report](#the-report) · [Exit codes](#exit-codes) · [When something goes wrong](#when-something-goes-wrong) ·
[Safety notes](#safety-notes) · [Development](#development)

## Install

Python 3.12 or newer (tested on 3.12 and 3.13). Windows, macOS or Linux. Dependencies: `httpx` and
`python-dotenv`, installed by `pip`. No browser.

```sh
git clone <this repository> AutoETAUpdate
cd AutoETAUpdate
python -m venv .venv               # Windows: py -m venv .venv
source .venv/bin/activate          # Windows cmd: .venv\Scripts\activate   PowerShell: .venv\Scripts\Activate.ps1
pip install -e .                   # or  pip install -e ".[dev]"  to run the tests as well
auto-eta-update --help
```

`python -m auto_eta_update …` is the same program. On Windows, `scripts\auto_eta_update.bat` starts it from this
folder with the `.venv` Python; double-clicking it opens a file picker. (It runs in this folder, so give a CSV
file on its command line with the full path.)

## One settings file

AutoETAUpdate reads the same `.env` settings as the `eta` tool (same variable names) and keeps its sign-ins in
the same state folder (`%LOCALAPPDATA%\ETAutomationsAPI` on Windows; `~/.local/state/eta_automations` elsewhere).

**If you use the `eta` tool on this PC, AutoETAUpdate must read that tool's own `.env` file. Do not copy it.**

Why: QuickBooks replaces its sign-in token from time to time. The program that receives the new token saves it
and writes it back into the `.env` it was started with. With two `.env` files, one of them goes stale, and the
program started with it then offers QuickBooks a token that no longer works. One file, shared by both programs,
cannot go stale.

The settings file is, in this order:

1. `--env-file PATH`
2. the `AUTO_ETA_ENV_FILE` environment variable (there is a line for it in `scripts\auto_eta_update.bat`)
3. `.env` in the folder you start the program from
4. `..\ETAutomationsAPI\.env`, the `eta` tool's folder next to this one

So with the two folders side by side (`…\ETAutomationsAPI` and `…\AutoETAUpdate`) nothing needs to be configured.
If both 3 and 4 exist, the program stops and asks you to choose, because that is the two-file setup described
above. Before it signs in, it also compares the `QB_REFRESH_TOKEN` of the file it loaded with the saved sign-in
and stops if they differ ([details](#when-something-goes-wrong)).

Because the two programs share one sign-in they **never run at the same time**: each takes the same lock
(`run.lock` in the state folder). If `eta run` is open, even waiting at its `[y/N]` prompt, AutoETAUpdate stops
with "Another ETAutomationsAPI run is in progress", and the other way round.

**If this PC has no `eta` tool**, copy `.env.example` to `.env` in this folder and fill it in. What this
program uses:

| Variable | Default | Meaning |
|---|---|---|
| `QB_CLIENT_ID`, `QB_CLIENT_SECRET`, `QB_REALM_ID` | — (required) | Your Intuit app's keys and the QuickBooks company id |
| `QB_REFRESH_TOKEN` | — (first run) | OAuth refresh token (Intuit's OAuth Playground, or `eta qbo-auth`); kept up to date by the program afterwards |
| `VSHIP_USER_NAME`, `VSHIP_PASSWORD` | — (required) | A VShipCRM user that may read bookings and edit the expected arrival date |
| `QB_ETA_FIELD_NAME` | `ETA` | Name of the invoice custom field that holds the ETA |
| `QB_ETA_DEFINITION_ID` | — | The field's id. Needed when no invoice in the file shows the field yet (`eta qbo-fields --invoice <number>` prints it) |
| `QB_ETA_FIELD_TYPE`, `QB_ETA_STRING_FORMAT` | `DateType`, `%m/%d/%Y` | Used only when no invoice in the file shows the field |
| `QB_VERIFY_UPDATES` | `true` | Re-read each invoice after writing to confirm the ETA was stored. Keep it on |
| `QB_SANDBOX` | `false` | Use the QuickBooks sandbox (with its own keys, realm **and its own `ETA_STATE_DIR`**) |
| `ETA_OUTPUT_DIR` | the folder you start from | Where `reports\` and `logs\` are written |
| `ETA_STATE_DIR` | see above | Where `tokens.json` and `run.lock` live. Use an absolute path |
| `ETA_MAX_PARALLEL_BOOKINGS` | `8` | Rows written at the same time |
| `ETA_LOG_LEVEL` | `INFO` | Console log level (the log file is always DEBUG) |

Every other setting of the `eta` tool in a shared `.env` (carriers, e-mail) is ignored here, but a malformed
value still stops the program, exactly as it stops `eta`.

Before the first real run, QuickBooks must let the API write the ETA field, which is the same requirement the
`eta` tool has (its rollout checklist: `eta qbo-fields`, `eta probe qbo --write-test`). AutoETAUpdate checks
every write itself: if QuickBooks accepts an update without storing the date, the row is reported as failed.

## The input file

A `.csv` file, for example saved from Excel with *File > Save As > CSV*. See
[`examples/eta_updates_example.csv`](examples/eta_updates_example.csv).

| Column | Used for |
|---|---|
| `Invoice No.` | The QuickBooks invoice number, **exactly as it is in QuickBooks** (`EBKG17208602`, `267546627 A`, `NAM1234567 C`, `267546627/$150/RlsR`) |
| `ETA` | The new ETA |
| `Customer`, `Carrier`, `Sailing` | Shown in the plan and the report only. Nothing is checked against them and nothing is written from them |

- The file needs the **header row** with these names. Upper/lower case, spaces and punctuation do not matter
  (`Invoice No`, `INVOICE NO.`, `Invoice Number`, `Invoice #`), nor does the column order. Other columns are
  ignored, and so are title rows above the header. `Customer`, `Carrier` and `Sailing` may be missing.
- The ETA column must be named `ETA`. A file that also has a `New ETA` or `Old ETA` column, or only an
  `ETA Date` column, is refused: picking the wrong one would write old dates over newer ones.
- "CSV UTF-8" and plain "CSV (Comma delimited)" both work; so do semicolon- and tab-separated files.

**Dates are read month first**, the way Excel writes them on a US-English PC:

| Accepted | Read as |
|---|---|
| `12/25/2026`, `12/25/26`, `12-25-2026` | 25 December 2026 |
| `3/4/2026` | **4 March** 2026 |
| `2026-12-25` | 25 December 2026 |
| `25-Dec-2026`, `25-Dec-26`, `Dec 25, 2026`, `December 25, 2026` | 25 December 2026 |
| `12/25/2026 14:30`, `12/25/2026 2:30 PM` | 25 December 2026, 14:30. VShip gets the time, QuickBooks the date. `0:00` means "no time" |

A two-digit year is 20xx (`12/25/26` is 2026).

| Refused (the row is reported, nothing is written for it) | Why |
|---|---|
| `25/12/2026` | Day first. It is never quietly re-read as 25 December |
| `46381` | A number: the cell is not formatted as a date in Excel |
| `Dec-26`, `12/25`, `next week` | Not a full date |
| a date more than two years from today (`12/25/2062`, `12/25/2023`) | A typing mistake in the year |

A date more than 120 days in the past or more than a year ahead is applied, with a warning in the plan.

Rows:

- **No ETA** (an empty cell, or `TBD`, `TBA`, `N/A`, `-`, `?`): the row is skipped. It never clears an ETA.
- **The same invoice twice with the same ETA**: applied once.
- **The same invoice twice with different ETAs**: none of those rows is applied.

## Running it

Try a dry run first. It signs in, reads QuickBooks and VShip, shows the plan, saves it as a report and writes
nothing:

```sh
auto-eta-update eta_updates.csv --dry-run
```

Then run it for real:

```sh
auto-eta-update eta_updates.csv
```

```text
Plan (run 20261214_103000) for eta_updates.csv: 7 row(s)
  QuickBooks ... to update 3 | already up to date 1 | cannot update 1
  VShip ........ to update 2 | already up to date 1 | cannot update 2
  Skipped ...... 1 (no ETA given: 1)
Updates:
    row  invoice no.   ETA               QuickBooks                    VShip
      2  EBKG17208602  2026-12-25        2026-12-18 -> 2026-12-25      2026-12-18 -> 2026-12-25
      3  267546627 A   2027-01-09        (empty) -> 2027-01-09         already 2027-01-09
      4  NAM1234567 C  2027-01-03        already 2027-01-03            (unknown) -> 2027-01-03
      6  HLCU1234567   2027-01-15        (empty) -> 2027-01-15         not updated
Problems (these rows will not be fully updated):
  row 5  EBKG17208777: QuickBooks: invoice 'EBKG17208777' not found in QuickBooks (QuickBooks has 'EBKG17208777 A' for this booking - write the invoice number exactly as it is in QuickBooks) | VShip: not updated either
  row 6  HLCU1234567: VShip: no VShip booking is numbered 'HLCU1234567' (closest: 'HLCU1234567 HOLD') - not updated: this number is not a known carrier's booking number, so only an exact match counts
  row 8  EBKG17208999: ETA: '31/12/2026' is not a month-first date (month 31); dates are read as MM/DD/YYYY - write it as MM/DD/YYYY, for example 12/25/2026
Plan saved to C:\Tools\AutoETAUpdate\reports\eta_update_20261214_103000.csv
Apply 3 QuickBooks update(s) and 2 VShip update(s)? [y/N] y

Done (run 20261214_103000): 3 row(s) updated, 0 already up to date, 1 skipped, 3 with problems
  QuickBooks ... updated 3 | already up to date 1 | cannot update 1
  VShip ........ updated 2 | already up to date 1 | cannot update 2
Problems (these rows were not fully updated):
  (the same three rows as above)
Report: C:\Tools\AutoETAUpdate\reports\eta_update_20261214_103000.csv | C:\Tools\AutoETAUpdate\reports\eta_update_20261214_103000.json
Log: C:\Tools\AutoETAUpdate\logs\eta_update_20261214_103000.log
```

Only `y` or `yes` applies the plan. `(unknown)` means the current VShip date could not be read; the update is
made anyway.

| Option | |
|---|---|
| `INPUT_CSV` | The file. Without it a file picker opens |
| `--dry-run` | Plan only; nothing is written to QuickBooks or VShip |
| `--yes`, `-y` | Apply without asking (needed when no terminal is attached) |
| `--only INVOICE …` | Process only these invoice numbers (or booking numbers). Put `INPUT_CSV` before `--only` |
| `--limit N` | Process only the first N rows. `--only X` or `--limit 1` is a good first real run |
| `--env-file PATH` | The settings file ([One settings file](#one-settings-file)) |
| `--log-level LEVEL` | Console detail: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `--allow-env-mismatch` | Go on although the settings file's `QB_REFRESH_TOKEN` is not the saved sign-in ([details](#when-something-goes-wrong)) |
| `--version` | Version, and the ETAutomationsAPI commit the copied code comes from |

**Double-click** (`scripts\auto_eta_update.bat` with no arguments): a small window asks for the CSV file, the
plan appears in the console window, you answer `y` or `n`, and the window stays open until you press ENTER.

**Running the same file again is safe.** A system that already holds the ETA is left alone, so a second run
writes only what the first one could not.

**Ctrl+C** before the prompt changes nothing. While updates are being written, the ones already sent are
finished and recorded, the rest is marked `INTERRUPTED` in the report, and the program asks you to wait instead
of pressing Ctrl+C again.

## Which invoice, which booking

**QuickBooks.** The invoice is looked up by the number in the file, exactly as written. A single invoice that
differs only in upper/lower case is accepted too. If the number is not in QuickBooks, or several invoices carry
it, the row is reported and **nothing is written for it, VShip included**: the invoice is what proves that the
row names a real shipment. When QuickBooks has the same booking under another notice suffix (the file says
`EBKG17208602`, QuickBooks `EBKG17208602 A`), the message says so; it is never matched by guessing.

Invoice numbers the `eta` tool skips or sets aside (ending in `R`, or carrying other annotations) are updated
here like any other, since the row gives an ETA for exactly that invoice.

**VShip.** The booking number is taken out of the invoice number:

| Invoice number | VShip booking |
|---|---|
| `EBKG17208602`, `EBKG17208602 A`, `EBKG17208602AA`, `EBKG17208602 A R`, `EBKG17208602 C 2` | `EBKG17208602` |
| `267546627`, `267546627 A`, `267546627/$150/RlsR` | `267546627` |
| `NAM1234567 C` | `NAM1234567` |
| `S312345678 A` | `S312345678` |
| `HLCU1234567 A` (a number of another carrier with a notice suffix) | `HLCU1234567` |
| `HLCU1234567 C` (another carrier, other annotation) | none: QuickBooks is updated, VShip is reported as not updated |

1. A booking number of MSC (`EBKG` + 8 digits), Maersk (9 digits starting with 2), CMA CGM (`NAM` + 7 digits)
   or Grimaldi (`S3` + 8 digits) anywhere in the invoice number: the shapes the `eta` tool knows. When VShip has
   no booking with exactly that number, an annotated one such as `EBKG17208602_Copy_76099` or
   `EBKG17208602 HOLD` is updated, as in the `eta` tool, and the plan shows a warning. A longer number that
   merely starts with the same digits (`2675466271` for `267546627`) is a different booking and is never taken.
2. Any other number: the `eta` tool's suffix rule (a trailing `A` or `AA` is dropped). Such a number must match a
   VShip booking **exactly**, because an ordinary invoice number like `1001` is "contained" in many unrelated
   booking numbers.

Several invoices of one booking with the same ETA update the booking once. If they give different ETAs, the
booking is not touched and those rows are reported.

**Independence.** QuickBooks and VShip are updated independently. If one fails, the other is still updated and
the row is reported as `PARTIAL`.

## The report

`reports\eta_update_<run id>.csv` (opens in Excel) and `.json`, under `ETA_OUTPUT_DIR`. It is written when the
plan is ready and rewritten at the end; the log of the run is `logs\eta_update_<run id>.log`. One line per input
row:

| Column | |
|---|---|
| `row`, `invoice_no`, `customer`, `carrier`, `sailing`, `eta` | The input row (`row` is the row number in Excel) |
| `result` | `OK` updated · `UNCHANGED` already up to date · `PARTIAL` one system updated, the other not · `FAILED` nothing updated · `SKIPPED` no ETA or duplicate · `INTERRUPTED` · `TO UPDATE` (in a plan or dry run) |
| `quickbooks`, `vship` | `UPDATED`, `UNCHANGED`, `PROBLEM` (cannot be updated), `FAILED` (the write failed), `NOT ATTEMPTED`, `INTERRUPTED`, `PLANNED` |
| `quickbooks_before`, `quickbooks_after`, `vship_before`, `vship_after` | The ETA found and the ETA written |
| `quickbooks_invoice_id`, `quickbooks_customer`, `vship_booking_no`, `vship_booking_id` | What was matched, to check by eye |
| `message`, `warnings` | Why a row was not (fully) applied; things worth a look |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Every row was applied or was already up to date (also: `--dry-run` finished, nothing to do) |
| 1 | Unexpected error (traceback in the log file) |
| 2 | Settings, sign-in, run lock or input file problem. Nothing was changed |
| 3 | Stopped: declined at the prompt, no terminal without `--yes`, or Ctrl+C |
| 5 | Finished, but at least one row could not be fully applied. See the report |

Codes 0–3 mean the same as for `eta`; `eta` uses 4 for its e-mail path, which this program does not have.

## When something goes wrong

| Message | What to do |
|---|---|
| `No settings file (.env) was found` | Pass `--env-file` with the `eta` tool's `.env`, or set `AUTO_ETA_ENV_FILE`. Without an `eta` tool: copy `.env.example` to `.env` |
| `Two settings files were found` | There is a `.env` here and one in `..\ETAutomationsAPI`. Delete the copy here, or name the one to use with `--env-file` |
| `… holds an older QB_REFRESH_TOKEN` / `… is not the one saved by the last run` / `… has no QB_REFRESH_TOKEN` | The file you started with is not the one that received QuickBooks' newest token, usually because it is a copy. Use the `eta` tool's own `.env`. If it really is the only `.env` on this PC (you have just pasted a new token, or the file was read-only last time), run once with `--allow-env-mismatch` |
| `The QuickBooks sign-in saved in … belongs to company …` | `tokens.json` holds another company's sign-in. For a second company or the sandbox set a separate `ETA_STATE_DIR` in that `.env` |
| `Another ETAutomationsAPI run is in progress` | `eta run` or another AutoETAUpdate is open (maybe waiting at its prompt). Let it finish |
| `QuickBooks sign-in failed … invalid_grant` | The refresh token is no longer valid. Reconnect (`eta qbo-auth`, or the OAuth Playground and paste the new token into `QB_REFRESH_TOKEN`). Do not delete `tokens.json` |
| `invoice '…' not found in QuickBooks` | Use the number exactly as QuickBooks shows it, including a trailing ` A` / ` AA` |
| `… QuickBooks invoices share DocNumber …` | Two invoices have the same number. Fix it in QuickBooks |
| `Cannot determine the QuickBooks ETA custom field` | No invoice in the file shows the ETA field yet. Set `QB_ETA_DEFINITION_ID` (`eta qbo-fields --invoice <number>` prints it) |
| `QuickBooks accepted the update but the ETA custom field did not change` | The QuickBooks API did not store the date. See the `eta` tool's notes on the ETA field (spec `04-quickbooks-online.md` §8) |
| `no VShip booking matches …` / `no VShip booking is numbered …` | Check the booking number in VShip; update that booking by hand |
| `ETA … is more than two years from today` | A typing mistake in the year. Correct the cell |
| `the header row has an ETA column and also …` / `… has no column named ETA, only …` | Keep one column with the new ETA and name it `ETA` |
| `no booking number recognised in invoice number …` | QuickBooks was updated; set the VShip date by hand |
| `… it may or may not have been saved; run the same file again to check` | The connection broke after the request was sent. Run the same file again: what is already saved shows as "already up to date" |
| `no header row found` | Add the header row `Invoice No., Customer, Carrier, Sailing, ETA` |
| `… is a number, not a date` | Format the ETA column as a date in Excel and save again |

Messages that mention `eta …` commands (`eta qbo-auth`, `eta qbo-fields`, `eta probe qbo`) refer to the `eta`
tool; they come from the code shared with it.

## Safety notes

- **What it can send.** A run makes eight kinds of request and no other: the QuickBooks token refresh, the
  invoice query, an invoice re-read, the invoice update; the VShip login, the booking search, the booking
  detail, the booking update. `tests/test_eta_only.py` checks this on a run that exercises every kind of row,
  and checks that the two updates carry only the ETA.
- **The QuickBooks update** is the `eta` tool's: a sparse update that carries the invoice's custom fields as
  just read, with the ETA entry replaced. QuickBooks' answer is checked, and the invoice is read again if the
  answer does not show the new date.
- **The VShip update** is the `eta` tool's `PATCH` with the booking id and the date (`YYYY-MM-DDT00:00:00` when
  the file gives no time). It is not repeated after a timeout; the row then says that the outcome is unknown.
- **Not verified against the live services from here:** how VShip names the expected arrival date when a booking
  is read. If the program cannot find it, the plan shows `(unknown)` and the update is made regardless. Whether
  QuickBooks' API stores a *date* custom field is the open point the `eta` tool documents; here every write is
  verified, so a field that cannot be written shows up as a failed row, not as silent success.
- **A crashed `eta run`** can leave the QuickBooks invoice e-mail subject modified; `eta` repairs that on its
  next run. AutoETAUpdate only warns about it (`eta probe qbo --restore-template`), because repairing it means
  writing QuickBooks e-mail settings.
- Secrets are only in `.env` and `tokens.json`. They are masked in the console output and the log file.

## Development

```sh
pip install -e ".[dev]"
python -m pytest                    # offline: QuickBooks and VShip are simulated, the network is blocked
python tools/sync_vendor.py --check # the copied modules are unchanged
```

| Path | |
|---|---|
| `src/auto_eta_update/cli.py` | Command line, settings file, logging, exit codes |
| `src/auto_eta_update/csv_input.py`, `dates.py` | Reading the file; the date rules |
| `src/auto_eta_update/booking.py` | Invoice number to VShip booking number |
| `src/auto_eta_update/envfile.py` | Which `.env`; the shared sign-in check |
| `src/auto_eta_update/updater.py` | Plan, confirm, apply. The only module that talks to QuickBooks and VShip |
| `src/auto_eta_update/model.py`, `report.py` | Row states; report files and console texts |
| `src/auto_eta_update/_vendor/` | The copied `eta_automations` modules. Never edit them ([VENDORED.md](VENDORED.md)) |
| `tests/fake_services.py` | A stand-in for QuickBooks and VShip; the tests drive the real copied clients against it |
