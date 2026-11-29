# Dashboard

This folder is the admin screen. The scheduler in `../scheduler/` can serve it at `http://<server>:8088/`. It can also be opened from its own static server. Accounts are in [ACCOUNTS.md](../ACCOUNTS.md).

## Run it

```bash
cd ../scheduler
cp .env.example .env
```

Set `BLOCKCHAIN_API_KEY`, `ADMIN_USERNAME`, and `ADMIN_PASSWORD` in `.env`.

Foreground:

```bash
python3 -m schedulermp serve
```

Background:

```bash
chmod +x tdrctl
./tdrctl start
```

Then open `http://<server>:8088/` in a browser and sign in.

To serve only this folder, with the API already on 8088:

```bash
python3 -m http.server 8090
```

Open `http://127.0.0.1:8090/`, set Scheduler URL to `http://127.0.0.1:8088`, and choose Connect. Opening `index.html` from disk cannot reach the API.

`./tdrctl status` shows whether the process is up. `./tdrctl logs -f` follows the log. `./tdrctl stop` stops the process and the screen with it.

Screen checks are in [TESTING.md](../TESTING.md).
