# Proposal: catch-up sync after a blockchain API outage

This proposal adds two operator actions to the TDR scheduler. Both reuse the existing application sync. Neither writes the TDR database.

1. The operations team reports the time window when the blockchain APIs were down. The scheduler finds the affected application ids, fetches each application from TDR, and stores it on the ledger.
2. The operations team shares a list of application ids. The scheduler fetches each id from TDR and stores it on the ledger.

## 1. Why this is needed

Phase 2 and Phase 3 already write one application in a fixed order: generating area, owners, DRC certificates, then transfer. If the MPSDC API is down, that write stops. The job is stored as `FAILED` with an `API_FAILURE` or a blockchain connection error.

Today the operator has to run Phase 2 or Phase 3 again, one application id at a time, or walk the full TDR application list. There is no catch-up for “the API was down from this time to that time”, and there is no batch for a supplied list of ids.

TDR `GET /GetApplicationList` currently returns only `sno`, `application_id`, and `rid`. It does not return a created or updated time. A downtime window therefore cannot be turned into an application list from that call alone.

## 2. What already exists

The scheduler already fetches one application by id and writes it through the same sync used by Phase 2 and Phase 3.

| Step | Source | Call |
|---|---|---|
| Generating area, plots, lands | TDR | `GET /GetGeneratingApplicationByApplicationID?applicationid=` |
| Owners, nested DRCs, transfers, document paths | TDR | `GET /GetApplicationDetailByApplicationID?application_id=` |
| Owner detail when needed | TDR | `GET /getOwnerDetailByOwnerID?owner_id=` |
| Certificate detail when needed | TDR | `GET /GetDetailByCertificateNo` and `GET /getOwnerDetailByCertificateNo` |
| Write generating area | MPSDC | `POST /Agency/InsertGeneratingArea` |
| Write each owner | MPSDC | `POST /Agency/InsertOwnerDetail` |
| Write each DRC | MPSDC | `POST /Department/DRCUpload` |
| Write a valid transfer | MPSDC | `POST /User/InsertTransferRequest` |
| Read back | MPSDC | `GetApplicationDetails`, owner read, `GetDRCDetails` |

Document paths on the TDR payload (`site_plan_doc`, owner document paths, `drc_certificate_doc_path`) travel with that bundle. The ledger stores those references and, when a DRC PDF is uploaded through the API, the PDF hashes. The PDF file itself is not written to the chain.

An “already exists” response on an ordinary sync is treated as success. The scheduler then reads the record back. A later TDR change that must overwrite the ledger still goes through the five-admin approval path.

## 3. Proposed operator actions

Both actions are started by the operator on the Run screen, or by Postman. Phase 3 stays a manual live sync. These catch-up runs do not start themselves.

### 3.1 Catch-up from a downtime window

The team sends:

- start time
- end time
- timezone, default Asia/Kolkata

The scheduler builds the application-id list from three sources, in this order, and removes duplicates:

1. **Scheduler jobs.** Jobs whose last attempt falls inside the window and whose last error is a blockchain API failure or a blockchain connection failure.
2. **Scheduler logs.** Application ids written in `scheduler-YYYY-MM-DD.log` and `scheduler-YYYY-MM-DD-calls.log` during the window with a blockchain failure.
3. **TDR change list, if TDR can provide it.** Application ids created or updated in TDR during the same window. This source is required for applications that never reached the scheduler while the API was down. `GetApplicationList` cannot supply this today.

The operator sees the collected ids before the write starts, and can remove an id. After confirmation, each remaining id is fetched from TDR and synced.

If sources 1 and 2 find nothing, and TDR has not supplied a change list, the screen asks for the application-id list in section 3.2.

### 3.2 Catch-up from a list of application ids

The team pastes or uploads application ids, one per line or comma separated.

The scheduler:

1. Trims blanks and duplicate ids.
2. Rejects an empty list.
3. Shows the cleaned list.
4. For each id, fetches the TDR bundle and runs the same sync as Phase 2 / Phase 3.
5. Records `SUCCESS`, `FAILED`, `SKIPPED`, or `NOT_FOUND` per id.

An id that TDR does not return is `NOT_FOUND`. The rest of the list continues.

## 4. Sync rules for both actions

These rules stay the same as the current scheduler.

- TDR remains the system of record. The scheduler only reads TDR.
- Write order is generating area, owners, DRC, transfer.
- A failed blockchain call stops that application. The next application in the list still runs.
- A record already on the ledger is read back. Ordinary catch-up does not overwrite it.
- A transfer amount must be greater than zero.
- A blank ledger field is not treated as a mismatch.
- Pause, resume, and stop work between applications and between stages.
- Only one catch-up, Phase 2, or Phase 3 write run is active at a time.
- Each application result is stored on the Jobs screen and in the daily log, with the application id, stage, and time.

Catch-up uses a separate job mode, `catchup`, so a previous Phase 2 `SUCCESS` does not hide an application that failed later during the outage. If the ledger already matches TDR, the job finishes `SUCCESS` after the read-back. If the ledger is missing the application, the sync writes it.

## 5. Screen and API

### Run screen

Add one panel, **Catch-up sync**:

- Downtime start and end
- Button: Collect application ids
- Table of collected ids, source, and last scheduler error
- Text box or file for an application-id list
- Button: Fetch and store on blockchain

### HTTP

`POST /run/catchup`

```json
{
  "from": "2026-12-23T10:00:00+05:30",
  "to": "2026-12-23T12:30:00+05:30",
  "applicationIds": ["TDR202471184557197", "TDR202464121453871"],
  "background": true
}
```

- `from` and `to` select the downtime window.
- `applicationIds` is the explicit list.
- Either the window, the list, or both may be sent. When both are sent, the scheduler unions the ids.
- `background: true` returns as soon as the run has started, matching the screen.

`GET /runs/catchup` returns the collected ids and the per-application result.

## 6. What the team sends

**Outage report**

```text
Blockchain API down from: 23-12-2026 10:00 IST
Blockchain API restored:  23-12-2026 12:30 IST
```

**Application-id list**

```text
TDR202471184557197
TDR202464121453871
```

## 7. Result the team receives

For each application id:

| Field | Meaning |
|---|---|
| application_id | TDR application |
| source | `job`, `log`, `tdr-window`, or `supplied-list` |
| status | `SUCCESS`, `FAILED`, `SKIPPED`, or `NOT_FOUND` |
| last_successful_stage | generating area, owner, DRC, or transfer |
| last_error | blockchain or TDR error text |
| finished_at | time the catch-up finished that id |

A short summary counts how many ids were collected, written, already present, failed, and not found.

## 8. Dependency on TDR

The downtime window is complete only if TDR can list applications created or updated between two times. Until that list exists, the scheduler can recover:

- applications the scheduler already tried and failed during the window
- application ids the team supplies

It cannot discover an application that TDR accepted during the outage and that never reached the scheduler.

Requested TDR addition, if it is not already available internally:

```http
GET /GetApplicationListByDate?from=<ISO time>&to=<ISO time>
```

Each row needs at least `application_id` and the TDR time of the last change.

## 9. Out of scope

- Automatic restart of Phase 3 on a timer
- Writing back to the TDR database
- Overwriting a ledger record without the five-admin approval
- Changing plot numbers
- Replaying a correction that was still waiting for admin votes when the API went down. Those cases stay on the Approvals screen and commit when the fifth accept is recorded after the API is back

## 10. Build order

1. Accept an application-id list, fetch each id from TDR, and run the existing sync.
2. Collect failed application ids from jobs and logs for a downtime window.
3. Show the collected list on the Run screen and require confirmation before the write.
4. Add the TDR dated list when that API is available.
5. Add Postman requests and a test for list sync, downtime collection, duplicate ids, `NOT_FOUND`, and a blockchain failure in the middle of the list.

## 11. Decision needed

1. Confirm that “documents” means the TDR application bundle for that application id: generating area, owners, DRC rows, transfers, and document paths.
2. Confirm whether TDR can provide applications changed between two times.
3. Confirm that catch-up may write a missing application without a new admin vote, using the same rule as Phase 2 and Phase 3.
