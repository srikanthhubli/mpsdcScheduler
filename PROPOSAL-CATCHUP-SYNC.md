# Proposal: Super Admin Catch-up Sync after a Blockchain API outage

**System:** MP TDR–Blockchain scheduler  
**Date:** 23 December 2026  
**Prepared for:** Department / TDR operations and Super Admin

## 1. Purpose

When the Blockchain APIs are unavailable, the department continues its regular work in the TDR system. Applications are created, owner details are updated, DRCs are generated, and transfers are processed. Those changes do not reach the Blockchain during the outage.

When the APIs return, the next scheduler run can report mismatches for work that TDR completed while the ledger could not be written.

This proposal adds a dedicated **Catch-up Sync** feature, available only to the Super Admin, with two options:

1. **Time-Based Sync** — the Super Admin enters the start and end time of the Blockchain API outage. The scheduler collects the affected application IDs, fetches the latest TDR data, and syncs it to the Blockchain.
2. **Application ID-Based Sync** — the TDR / Department team provides the affected application IDs. The Super Admin enters or uploads those IDs. The scheduler fetches the latest TDR data and syncs it to the Blockchain.

Both options reuse the existing Phase 2 / Phase 3 synchronization logic. The purpose is to recover activity missed during the outage and to avoid unnecessary mismatches in later scheduler runs.

Catch-up does **not** bypass the five-admin approval process for a change to a record that is already present on the Blockchain.

## 2. Why the current process is not enough

Phase 2 and Phase 3 already write one application in a fixed order: generating area, owners, DRC certificates, then transfer. If a Blockchain call fails, that application stops and is stored as a failed job.

Today recovery means running Phase 2 or Phase 3 again, one application at a time, or walking the full TDR application list. There is no Super Admin screen for:

- an outage window, or
- a supplied list of application IDs.

A later verify then compares TDR with the ledger and can raise mismatches for records that simply never arrived during the outage.

## 3. Who can use Catch-up Sync

| Role | Access |
|---|---|
| Super Admin | Open Catch-up Sync, collect IDs, confirm, and start the run |
| Operator | No access to Catch-up Sync |
| Five admin users | No access to Catch-up Sync. They continue to accept or reject mismatches on records already on the Blockchain |
| Super Admin vote | The Super Admin still cannot vote on a mismatch |

The feature is a recovery action after an API outage. It is not a daily automatic job. Phase 3 remains a manual live sync.

## 4. Option 1 — Time-Based Sync

The Super Admin enters:

- outage start time
- outage end time
- timezone, default Asia/Kolkata

Example:

```text
Blockchain API down from: 23-12-2026 10:00 IST
Blockchain API restored:  23-12-2026 12:30 IST
```

The scheduler then collects application IDs that belong to that window, shows the list to the Super Admin, and waits for confirmation before any write.

### 4.1 How the application IDs are collected

TDR `GET /GetApplicationList` currently returns only `sno`, `application_id`, and `rid`. It does not return a created or updated time. The downtime window therefore cannot be turned into a complete application list from that call alone.

Until TDR can list applications changed between two times, the scheduler collects IDs from:

1. **Scheduler jobs** whose last attempt falls inside the window and whose last error is a Blockchain API failure or a Blockchain connection failure.
2. **Scheduler logs** that recorded a Blockchain failure for an application ID during the window.
3. **Application IDs supplied by the Department**, using Option 2, for TDR work that never reached the scheduler while the APIs were down.

The Super Admin sees each collected ID, its source, and the last scheduler error. An ID can be removed before the write starts.

If the window finds no IDs, the screen asks for the Department list in Option 2.

### 4.2 TDR support needed for a complete time window

A complete Time-Based Sync needs a TDR list of applications created or updated between two times. Requested addition, if it is not already available internally:

```http
GET /GetApplicationListByDate?from=<ISO time>&to=<ISO time>
```

Each row needs at least `application_id` and the TDR time of the last change.

Until that list exists, Time-Based Sync recovers applications the scheduler already tried during the outage. Applications that TDR accepted during the outage, and that never reached the scheduler, are recovered through Option 2.

## 5. Option 2 — Application ID-Based Sync

The TDR / Department team shares the affected application IDs. The Super Admin pastes them or uploads a text or CSV file, one ID per line or comma separated.

Example:

```text
TDR202471184557197
TDR202464121453871
```

The scheduler:

1. Trims blanks and duplicate IDs.
2. Rejects an empty list.
3. Shows the cleaned list for confirmation.
4. Fetches each ID from TDR.
5. Runs the same sync used by Phase 2 and Phase 3.
6. Records `SUCCESS`, `FAILED`, `SKIPPED`, or `NOT_FOUND` for each ID.

An ID that TDR does not return is `NOT_FOUND`. The rest of the list continues.

## 6. Sync behaviour for both options

For each confirmed application ID the scheduler reads the latest TDR bundle and follows the existing Phase 2 / Phase 3 order.

| Step | Source | Call |
|---|---|---|
| Generating area, plots, lands | TDR | `GET /GetGeneratingApplicationByApplicationID` |
| Owners, nested DRCs, transfers, document paths | TDR | `GET /GetApplicationDetailByApplicationID` |
| Owner or certificate detail when needed | TDR | Existing owner and certificate reads |
| Write generating area | Blockchain | `POST /Agency/InsertGeneratingArea` |
| Write each owner | Blockchain | `POST /Agency/InsertOwnerDetail` |
| Write each DRC | Blockchain | `POST /Department/DRCUpload` |
| Write a valid transfer | Blockchain | `POST /User/InsertTransferRequest` |
| Read back | Blockchain | Application, owner, and DRC reads |

Rules that stay the same as the current scheduler:

- TDR remains the system of record. The scheduler only reads TDR.
- Write order is generating area, owners, DRC, transfer.
- A failed Blockchain call stops that application. The next ID in the list still runs.
- An “already exists” response on a first write is treated as success. The scheduler then reads the record back.
- A transfer amount must be greater than zero.
- A blank Blockchain field is not treated as a mismatch.
- Pause, resume, and stop work between applications and between stages.
- Only one Catch-up, Phase 2, or Phase 3 write run is active at a time.
- Catch-up uses job mode `catchup`, so an earlier Phase 2 success does not hide an application that failed later during the outage.

### 6.1 Records that are not yet on the Blockchain

If the application, owner, DRC, or transfer is missing on the ledger, Catch-up writes it with the same rule as Phase 2 and Phase 3. This recovers work that never reached the Blockchain during the outage.

### 6.2 Records that are already on the Blockchain

If the ledger already holds the record and the latest TDR value differs, Catch-up does **not** overwrite the ledger. The difference is raised as a mismatch and follows the existing five-admin approval process. After five accepts, the approved correction writes the TDR value.

This keeps the outage recovery path from changing a stored Blockchain record without the current approval control.

## 7. Super Admin screen

Add one panel, **Catch-up Sync**, visible only after Super Admin sign-in.

**Time-Based Sync**

- Outage start and end
- Button: Collect application IDs
- Table of collected IDs, source, and last scheduler error

**Application ID-Based Sync**

- Text box and file upload for the Department list

**Both options**

- Button: Confirm and sync to Blockchain
- Per-application result table
- Summary counts: collected, written, already present, sent to approval, failed, not found

## 8. HTTP API

`POST /run/catchup` is accepted only for a Super Admin session.

```json
{
  "from": "2026-12-23T10:00:00+05:30",
  "to": "2026-12-23T12:30:00+05:30",
  "applicationIds": ["TDR202471184557197", "TDR202464121453871"],
  "background": true
}
```

- `from` and `to` select the downtime window.
- `applicationIds` is the Department list.
- Either the window, the list, or both may be sent. When both are sent, the scheduler unions the IDs.
- `background: true` returns as soon as the run has started, matching the screen.

`GET /runs/catchup` returns the collected IDs and the per-application result.

## 9. Result returned to the Super Admin

For each application ID:

| Field | Meaning |
|---|---|
| application_id | TDR application |
| source | `job`, `log`, `tdr-window`, or `supplied-list` |
| status | `SUCCESS`, `FAILED`, `SKIPPED`, `NOT_FOUND`, or `PENDING_APPROVAL` |
| last_successful_stage | generating area, owner, DRC, or transfer |
| last_error | Blockchain or TDR error text |
| finished_at | time Catch-up finished that ID |

`PENDING_APPROVAL` means the ledger already held the record and the TDR value differs. The case is on the Approvals screen for the five admin users.

## 10. What this prevents

After Catch-up:

- Applications created in TDR during the outage can be written to the Blockchain.
- Owner, DRC, and transfer rows that never arrived can be written.
- A later scheduler verify compares records that have been recovered, instead of treating a missed outage write as an unexplained mismatch.
- A real difference on a record already stored on the Blockchain still goes to the five admin users.

## 11. Out of scope

- Access for the operator or the five admin users
- Automatic Catch-up on a timer
- Writing back to the TDR database
- Overwriting a Blockchain record without five-admin approval
- Changing plot numbers
- Replaying a correction that was still waiting for admin votes when the API went down. Those cases stay on the Approvals screen and commit when the fifth accept is recorded after the API is back
- Changing Phase 3 from a manual live sync

## 12. Build order

1. Add the Super Admin Catch-up Sync screen and restrict the API to that role.
2. Accept an application-ID list, fetch each ID from TDR, and run the existing Phase 2 / Phase 3 sync.
3. Collect failed application IDs from jobs and logs for a downtime window.
4. Show the collected list and require Super Admin confirmation before the write.
5. Send a difference on an existing Blockchain record to the five-admin approval queue. Do not overwrite it during Catch-up.
6. Add the TDR dated list when that API is available.
7. Add Postman requests and tests for list sync, downtime collection, duplicate IDs, `NOT_FOUND`, a Blockchain failure in the middle of the list, and a mismatch on a record already on the ledger.

## 13. Decisions requested

1. Confirm that Catch-up Sync is Super Admin only.
2. Confirm that “latest TDR data” means the application bundle for that application ID: generating area, owners, DRC rows, transfers, and document paths.
3. Confirm that a missing Blockchain record may be written by Catch-up with the same rule as Phase 2 and Phase 3.
4. Confirm that a change to a record already on the Blockchain still requires five-admin approval.
5. Confirm whether TDR can provide applications changed between two times. Until that list exists, Time-Based Sync uses scheduler jobs and logs, and the Department list covers the remaining IDs.
