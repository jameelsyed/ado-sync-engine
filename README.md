<<<<<<< HEAD
# adosync: multi-client Azure DevOps sync

One engine, one config file per client. Syncs tagged work items from each client's Azure DevOps (ADO)
organization into the Axia AMS organization. Runs from a laptop first, then moves to an Azure Function.

**Start here: Step 0, the read-only audit. It changes nothing. Do not run any sync until you are satisfied with it.**

## Step 0: Read-only audit (changes nothing)

`readonly_audit.py` reads both organizations and writes an Excel report. It answers:
which tagged Hino items already exist in Axia and how they map, which tagged Hino items are missing in Axia,
and exactly what a live sync would change. It never creates, edits, or deletes a work item.

**Four safety layers**
1. **Read-only tokens (you create these).** Make two new tokens with only the scope Work Items, Read.
   Azure DevOps itself then refuses any write, even if every other layer failed.
2. **Code that cannot write.** The audit uses a gateway that has no write methods.
3. **A request guard.** Every outgoing request is checked. Only GET, HEAD, OPTIONS, and the POST that carries a
   WIQL SELECT query are allowed. Anything else is blocked before it leaves your machine, and the run stops.
4. **A live lock.** The sync itself refuses to write unless the environment variable `ADOSYNC_ALLOW_LIVE=yes`
   is set for that run. Without it, `--mode live` stops immediately.

The audit does not use the sync engine or the local state database. Every request it makes is listed in
`out/Audit Request Log.txt` (method and path only, no credentials).

**Run it**
```
python -m venv .venv
.venv\Scripts\activate                 # Windows. macOS or Linux: source .venv/bin/activate
pip install -e ".[dev]"
copy .env.example .env                 # fill PAT_AXIA_READONLY and PAT_HMM_USA_READONLY (never commit .env)
```
1. Edit `config/axia.yaml` and `config/clients/hmm-usa.yaml` (organization URLs and project names).
2. `python readonly_audit.py --client HMM-USA --preflight-only`
   Checks connection, and that every configured type, field, link field, and state target exists. A connection problem stops the audit. A FAIL that concerns one work item type leaves only that type out of the analysis (the report says which and why).
3. `python readonly_audit.py --client HMM-USA`
   Writes `out/HMM-USA Sync Audit Report <date time>.xlsx`, a states suggestion file, and the request log.

**Reading the report**

| Sheet | What it tells you |
|---|---|
| Summary | Counts, safety proof (requests sent, blocked write attempts), notes |
| Preflight | Each configuration check with OK, WARN, or FAIL |
| Matched | Hino items already linked to an Axia item, with type check, state check, title check, and which fields a sync would change |
| Planned Changes | One row per field a live sync would change: Axia value now, value after |
| Missing in Axia | Tagged Hino items with no Axia item. Shows what would be created, plus a possible existing Axia item found by title similarity |
| Orphan Links | Axia items pointing at a Hino item that is not in the tagged set, with the reason (deleted, tag removed, other project) |
| Unmapped Types | Tagged Hino items of a type the mapping ignores (for example Phase or Workstream) |
| Duplicates and Bad Links | Two Axia items for one Hino item, or unreadable link ids |
| State Pairs | Hino state seen against Axia state on matched items, with the configured mapping beside it |
| Outside Client Area | Axia items linked to this client but filed outside its area path |
| Axia Tagged Unlinked | Axia items carrying the sync tag but no client link at all |

The Planned Changes sheet uses the same code the sync uses, and a test proves the audit and a sync dry run
produce identical change lists. The States Suggestion file is built from pairs the old sync already created.
It is a suggestion only, and ambiguous pairs are marked.

**Things the audit will show on a first look**
- Every matched item probably lists Description as a planned change, because the sync adds a footer
  (source id, link, parent path). Set `description_footer: false` in the client config if you do not want that.
- Hino Phase and Workstream items appear under Unmapped Types by design, and so do items of a type excluded by a failed preflight check.
- A Hino item that is tagged but has no Axia item is listed, even if an item with a similar title exists
  without a link. The title hint column helps you tell the difference.

## If the audit stops with a certificate error

Error text like `CERTIFICATE_VERIFY_FAILED ... CA cert does not include key usage extension` means your network
inspects HTTPS traffic and Python 3.13 or later rejects its certificate. Both fixes below keep verification on.
1. `pip install truststore`, then add `ADOSYNC_SYSTEM_CERTS=1` to your env file (or pass `--system-certs`).
   Python then trusts the same certificates Windows does.
2. If that does not help, add `ADOSYNC_RELAX_X509_STRICT=1` instead. This turns off only the extra strict format
   check. The certificate chain and the host name are still verified.
Ask your IT team before using this on a laptop with special security rules.

## Step 1 onward (only after you are satisfied)

- `adosync run --client HMM-USA` is a dry run by default and writes only a CSV.
- A live run needs both `--mode live` and `ADOSYNC_ALLOW_LIVE=yes`. Start with one tagged item, then widen.
- Use separate tokens with Work Items, Read & write for live runs, named `PAT_AXIA` and `PAT_HMM_USA`.
- `adosync health` exits with code 2 when a client is stale, failed, or never ran.

Other commands: `adosync validate [--connect]`, `adosync discover --side client|axia`, `adosync seed --client X`.

## Add a client

Copy `config/clients/_template.yaml`, set `tenant` (the value stored in `Custom.ExternalADOTenant`), the types,
and the secret name. Run the read-only audit first, fill `states` from its suggestion, then dry run, then live.
For nuances config cannot express, add a small hook (`hook: adosync.hooks.example:demo_hook`).

## Where new items land, per client

In Axia the **area path identifies the customer** (Hino, Club Assist, Nyron each have their own). Each client file
therefore sets:

```yaml
axia_defaults:
  area_path: 'AXIA_PROJECT\CLIENT_AREA'     # required before any live sync creates items
  iteration_path: ""                         # empty: uses defaults.iteration_path in config/axia.yaml
```

- **Create only.** The area and iteration are set when the sync creates an item. Updates never move an existing item,
  so sprint planning and re-filing by your team are never undone.
- **Cannot be mapped from the client.** `System.AreaPath` and `System.IterationPath` are rejected in `inbound.fields`.
- **One area per client.** Two clients sharing an area path is a configuration error.
- **Live safety.** A live sync refuses to create an item for a client that has no area path.
- **The audit uses the area as a boundary.** Searches for Axia items that are tagged but unlinked, and the title hints
  for missing items, look only under that client's area path. It also lists linked Axia items filed outside the area
  (sheet "Outside Client Area"), and the preflight checks that both paths exist in Axia.
- Find the exact path names with `adosync discover --side axia` (it lists every area and iteration path).
- In YAML, write paths in **single quotes** with single backslashes, for example `'D365 AMS request tracking\Hino'`.
  Double quotes treat a backslash as an escape code and break the file. Forward slashes also work.

## Items that exist only in Axia

Only Axia items that carry a client link are ever read, matched, or changed. Axia-only work, such as the internal
Tasks created in response to a client's enhancements and requests, is never touched. Do not put a type in a client's
`types` mapping unless it exists in both organizations.

## How the sync behaves (when you do turn it on)

- Hino owns the inbound fields. Seeded Axia items get Hino's values on the first live run.
- States are set in a separate call. If Axia rejects a transition, the item still syncs, the run shows a warning,
  and the next run retries.
- Watermarks only advance on clean runs. A 10 minute overlap plus a content hash makes re-reads harmless.
- Identity fields (assigned to, created by) are rejected in config, because users differ between organizations.
- Axia to Hino write-back is off by default, limited to a listed whitelist, and each field has one owner.

## What was verified, and what was not

Verified offline with 66 automated tests: config validation, mapping, create, update, skip, adoption of existing links,
duplicates, state failure and retry, watermarks, parent path, outbound whitelist, client isolation, health, the live
lock, the request guard (writes blocked, reads and WIQL allowed, blocked requests never reach the network), the audit
classification of every item category, equality of audit and sync dry run results, and the Excel report. The audit
source files are also checked by a test that fails if a write call or the sync engine is ever added to them.

Not verified (needs a real organization): live API behavior. The first audit run is the live check, and it is read-only.
Please confirm from its Preflight and Matched sheets:
1. The Axia link field names (`Custom.ExternalADOTenant`, `Custom.ExternalADOWorkItemId`) were inferred from an export.
2. Hino has the fields listed in `inbound.fields` (for example `Microsoft.VSTS.Common.Priority`).
3. The state targets exist in Axia (the preflight checks this).
4. Hino items carry the sync tag.

## Moving to Azure later

The engine only talks to three interfaces (`src/adosync/interfaces.py`): secrets, state, and logging.

| Piece | Laptop | Azure |
|---|---|---|
| Secrets | `EnvSecretProvider` (`.env`) | Key Vault provider (managed identity) |
| State | `SqliteStateStore` (file) | Table Storage store (same methods) |
| Logging | console and `logs/` | Application Insights |

```python
import azure.functions as func
from adosync.config import load_all
from adosync.runner import run_all

app = func.FunctionApp()

@app.timer_trigger(schedule="0 */10 * * * *", arg_name="timer", run_on_startup=False)
def sync(timer: func.TimerRequest) -> None:
    axia, clients = load_all("config")
    run_all(axia, clients, KeyVaultSecretProvider(...), TableStateStore(...))   # to be written in the Azure step
```

Set `ADOSYNC_ALLOW_LIVE=yes` in the Function's settings only when you are ready to write. Alert on any client whose
heartbeat is older than `health.max_age_hours`, and on any run with status `auth_error`.

## Layout

```
readonly_audit.py             Step 0 script (read-only)
config/axia.yaml              Axia organization, tag, link fields
config/clients/*.yaml         one file per client
src/adosync/audit.py          read-only analysis        audit_report.py: Excel and text output
src/adosync/readonly.py       request guard and read-only gateway
src/adosync/engine.py         sync logic for one client (not used by the audit)
src/adosync/runner.py         run_all with the live lock
src/adosync/mapping.py        mapping, hashing, plan_changes (shared by sync and audit)
src/adosync/ado_gateway.py    all azure-devops library calls
tests/                        offline tests with an in-memory fake of Azure DevOps
```
=======
# ado-sync-engine
>>>>>>> bff37697033346c8d69e9641dc690b1980191dae
