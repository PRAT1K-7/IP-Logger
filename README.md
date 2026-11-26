# Linkdrop

Linkdrop uses a small Python and SQLite server to create persistent, shareable short links.

## Run locally

From this directory, run:

```sh
python3 server.py
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). Links are stored in `linkdrop.sqlite3` beside the server and survive restarts.

Set `LINKDROP_HOST` and `LINKDROP_PORT` to change the bind address or port. For a public deployment, set `LINKDROP_PUBLIC_URL` to the canonical HTTPS origin, for example `https://links.example.com`, and configure DNS and HTTPS termination to forward traffic to this server. Configure custom domains to forward to the same server as well.

The included server is a small self-hosted starter. A public production deployment should run behind a hardened HTTPS reverse proxy and add operational protections such as rate limiting, backups, and monitoring.
