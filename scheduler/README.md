# Scheduler

Reads TDR DataSharing and writes the four MP-TDR blockchain APIs.

| Stage | Write | Read-back |
|---|---|---|
| Generating area | `POST /Agency/InsertGeneratingArea` | `GET /Agency/GetApplicationDetails` |
| Owner | `POST /Agency/InsertOwnerDetail` | `GET /api/tdr/owners/{ownerId}` |
| DRC | `POST /Department/DRCUpload` | `GET /Agency/GetDRCDetails` |
| Transfer | `POST /User/InsertTransferRequest` | no separate read-back |

Owner and DRC reads use the v1.4 envelope (`success`, `statusCode`, `message`, `data`). If that route is missing, the scheduler falls back to `GetOwnerDetails` and `GetDRCDetails`. Certificate numbers keep their slashes in the DRC path.

`InsertOwnerDetail` requires `applicationid`, `owner_id`, and `ownernm`. A transfer whose `trn_value_tdr` is above `remaining_value_tdr` is failed before the write, matching the Fabric validation.

Phase 1 only compares DRCs. It does not write. Phase 2 migrates the application list. Phase 3 syncs one live application, or polls ids that are not already `SUCCESS`.

Run these from this directory. One process can serve both the API and the screen. They can also run apart: the API stays on port 8088, and the screen is a static folder that calls that API.

Together:

```bash
python3 -m schedulermp serve
```

Open http://127.0.0.1:8088/ .

Separately:

```bash
# terminal 1, from scheduler/
python3 -m schedulermp serve

# terminal 2, from frontend/
python3 -m http.server 8090
```

Open http://127.0.0.1:8090/ . In the Scheduler URL box enter `http://127.0.0.1:8088` and choose Connect.

Five admin users accept or reject a mismatch. Defaults are `admin1` through `admin5`, password `admin`. Change them with `APPROVAL_USERS=admin1:secret,admin2:secret,admin3:secret,admin4:secret,admin5:secret`. The Super Admin is `superadmin` / `admin` (`SUPERADMIN_USERNAME`, `SUPERADMIN_PASSWORD`) and can only monitor, plus reopen, return, or close a rejected case. That account cannot vote. On Approvals and Admins the Super Admin can change an admin name, login id, and password on the same account. The account id, votes, Accepted, Rejected, and Pending counts, and earlier action history stay with that account. Click a count to see each application. Both callbacks POST `UpdateMisMatchStatus` on the TDR base URL. The body is `application_id`, `owner_id`, `misMatchStage`, and `flag`. `flag: true` means that stage is a mismatch. `flag: false` means it is cleared.

Legacy migration calls it after each phase 2 stage. A match sends `flag: false`. A mismatch sends `flag: true`.

Verification calls it when a compare finds a mismatch (`flag: true`), and again after all five admin users accept and the correction is committed (`flag: false`). Set `TDR_CALLBACK_URL` only when the path is not `{TDR_BASE_URL}/UpdateMisMatchStatus`. `POST /approvals/retry` resends a failed verification callback without writing again. The operator login (`ADMIN_USERNAME`) still runs the phases.

```bash
cp .env.example .env
```

Set `BLOCKCHAIN_API_KEY`. Change `ADMIN_PASSWORD` on the server. Leave `HTTP_HOST=0.0.0.0` and `HTTP_PORT=8088` so a browser can open the screen.

```bash
python3 -m schedulermp serve
```

That stays in the terminal. For a background process that restarts if it exits:

```bash
chmod +x tdrctl
./tdrctl start
./tdrctl status
./tdrctl logs -f
./tdrctl logs --calls
./tdrctl logs --verify
./tdrctl restart
./tdrctl stop
```

As root, `python3 -m schedulermp install` registers systemd service `tdr-scheduler` and starts it on boot. After that, `./tdrctl` controls the service.

Open `http://<server>:8088/` and sign in with `ADMIN_USERNAME` and `ADMIN_PASSWORD`. The sample values are `admin` and `admin`. Do not open `frontend/index.html` as a file.

One-off runs, without the screen:

```bash
python3 -m schedulermp phase1 --certificate "DRC/2024/00002/Indore"
python3 -m schedulermp phase2 --application-id TDR202471184557197
python3 -m schedulermp phase3 --application-id TDR202471184557197 --certificate "DRC/2024/00002/Indore"
python3 -m unittest tests.test_sync
```

`DRY_RUN=true` builds bodies and does not POST them. The full screen checks are in `../TESTING.md`.

Each TDR and blockchain call is also written as one lined row in `data/logs/scheduler-YYYY-MM-DD-calls.log`. `time` is when the call finished. `dns_ms` is the name lookup, timed beside the HTTP call. `dns_s` is the same lookup in seconds. The HTTP call does not wait for that lookup to finish. `call_ms` and `call_s` are the HTTP time. `gap_ms` and `gap_s` are the wait since the previous call finished. A DNS failure shows status `DNS`. The client reuses one HTTPS connection per thread. `./tdrctl logs --calls` prints that table. Each `/verify` writes one lined table in `data/logs/scheduler-YYYY-MM-DD-verify.log`. The table title has the application id, status, elapsed time, TDR wall time, blockchain wall time, and compare time, each in milliseconds and seconds. Each following row is one TDR or blockchain call, with `dns_ms`, `dns_s`, `call_ms`, and `call_s`. Two blank lines separate one verify from the next. `./tdrctl logs --verify` prints those tables. `POST /verify` reads TDR and the blockchain application together, then returns the compare result while mismatch callbacks continue in the background. If the blockchain application is missing, verify stops without scanning the TDR certificate list. Owner and DRC fallback reads run together. A blank or never-stored blockchain value is not compared, is not a mismatch, and does not enter the approval queue. A later verify keeps every still-unresolved stored mismatch and adds any newly detected field to the same active queue entry.

Postman: `postman/TDR-Scheduler.postman_collection.json`.

Set `BLOCKCHAIN_API_KEY` to the MP-TDR `X-API-Key`. The UAT host needs legacy TLS renegotiation; the scheduler turns that on. Without a real key, phase 1 still reads TDR and records the blockchain 401 as `API_FAILURE`.
