# Scheduler accounts

These are the default sign-in accounts for the TDR scheduler screen and API. They are local to this service. Change every password in `scheduler/.env` before the server is shared. The blockchain API key is not listed here. It stays only in `BLOCKCHAIN_API_KEY` on the server.

Restart the scheduler after changing `.env`.

## Operator

Runs phase 1, phase 2, and phase 3. Does not accept or reject a mismatch.

| User ID | Password | Environment |
|---|---|---|
| admin | admin | `ADMIN_USERNAME` / `ADMIN_PASSWORD` |

## Five admin users

Only these accounts can accept or reject a mismatch. All five must accept before the correction is written to the blockchain. Any order is allowed. One rejection stops the commit.

| User ID | Password | Role |
|---|---|---|
| admin1 | admin | admin |
| admin2 | admin | admin |
| admin3 | admin | admin |
| admin4 | admin | admin |
| admin5 | admin | admin |

Set them together:

```bash
APPROVAL_USERS=admin1:admin,admin2:admin,admin3:admin,admin4:admin,admin5:admin
```

Keep exactly five `name:password` pairs.

## Super Admin

Sees every vote, reason, and timestamp. Can reopen, return, or close a rejected case. Cannot accept, reject, or commit.

| User ID | Password | Environment |
|---|---|---|
| superadmin | admin | `SUPERADMIN_USERNAME` / `SUPERADMIN_PASSWORD` |

## Sign-in

`POST /login` with `{ "username", "password" }` returns `token` and `role`. `role` is `operator`, `admin`, or `superadmin`.

The Super Admin can change any of these user ids and passwords from Approvals or Admins. The saved logins are stored in `scheduler/data/state.json` and are used instead of the environment values after the first save. Passwords are not returned by `GET /accounts`.

`POST /accounts` with `{ "role", "username", "newUsername", "password" }` is Super Admin only. `username` is the current user id. `newUsername` can be the same, or blank, to keep it. `password` can be blank to keep the current password. For an admin, `name` can also be sent. The same account id is kept. Votes move to the new user id, earlier actions stay recorded under the old user id, and Accepted, Rejected, and Pending counts continue on that account. `GET /accounts/actions?username=admin1&kind=accepted` lists each application with current status, the admin who originally accepted or rejected it, the current account owner, the original action date/time, and the complete accept/reject history. `kind` is `accepted`, `rejected`, or `pending`. After a rename, `username` can be the current or a previous user id.

Send `Authorization: Bearer <token>` on later calls.

The same accounts are used in the screen and in `scheduler/postman/TDR-Scheduler.postman_collection.json`.
