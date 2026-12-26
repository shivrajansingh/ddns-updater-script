# DDNS Updater

Keep Cloudflare DNS records (`A` and/or `AAAA`) pointed at your current IP address. A small, dependency-free Python tool for home labs, servers, and cron jobs.

## Overview

DDNS Updater resolves the machine's current address, compares it with the existing Cloudflare DNS records, and creates or updates a record only when something actually differs. If nothing changed, no write requests are sent. Addresses can come from public IP lookup services, a local network interface, or a fixed value.

## Features

- **IPv4, IPv6, or both** — maintain `A`, `AAAA`, or `A,AAAA` records for one or more hostnames.
- **Three IP sources** — `public` (HTTPS lookup with fallbacks), `interface` (local address used for the default route; no packets are sent), or `static`.
- **Smart updates** — writes only when the IP, TTL, or proxy setting differs. IPv6 addresses are compared numerically.
- **Creates missing records** and refuses to guess when duplicate records exist.
- **Resilient API calls** — retries HTTP 429, 5xx, and network errors with exponential backoff and honors `Retry-After`.
- **Safe credentials** — API token only via environment or `.env`; there is no token command-line flag, and tokens are never logged.
- **Testable** — `--dry-run` for a real preview, plus an offline `--demo` that uses `example.com` data.
- **No dependencies** — Python 3.10+ standard library only.

## Requirements

- Python 3.10 or newer.
- A Cloudflare-managed zone and its 32-character zone ID (shown on the zone overview page in the Cloudflare dashboard).
- A scoped Cloudflare API token with **Zone → DNS → Edit** permission, limited to the zone you want to update. Legacy Global API Keys are not supported.

## Installation

There is nothing to install or build.

```bash
git clone https://github.com/your-username/ddns-updater-script.git
cd ddns-updater-script
cp .env.example .env
chmod 600 .env
```

On Windows PowerShell, copy and edit the file with `Copy-Item .env.example .env`.

## Configuration

Settings are read from an optional `.env` file and from process environment variables. Process environment variables take precedence over `.env`.

- Default `.env` location: next to `ddns_updater.py`.
- Use `--env-file PATH` to load a different file. If the file passed to `--env-file` does not exist, the script exits with code `2`.
- The file is parsed literally (`KEY=VALUE`, optional quotes, optional `export ` prefix, `#` comment lines). Values are never executed or expanded, and inline comments are not stripped.
- Never commit `.env`. The bundled `.gitignore` excludes `.env` and `.env.*` except `.env.example`.

| Variable | Required | Default | Description | Placeholder example |
| --- | --- | --- | --- | --- |
| `CLOUDFLARE_API_TOKEN` | Yes | — | Scoped Cloudflare API token (Zone → DNS → Edit). | `your_cloudflare_api_token` |
| `CLOUDFLARE_ZONE_ID` | Yes | — | 32-character hexadecimal zone ID. | `your_cloudflare_zone_id` |
| `DDNS_RECORD_NAME` | Yes | — | DNS record name(s), comma-separated. | `home.example.com` |
| `DDNS_RECORD_TYPES` | No | `A` | Record types to maintain: `A`, `AAAA`, or `A,AAAA`. | `A,AAAA` |
| `DDNS_IP_SOURCE` | No | `public` | Where the desired address comes from: `public`, `interface`, or `static`. | `public` |
| `DDNS_STATIC_IP` | When source is `static` | — | Comma-separated addresses; must include one per configured record type. | `203.0.113.25,2001:db8::25` |
| `DDNS_TTL` | No | `1` | `1` for automatic, or `60`–`86400` seconds. Proxied records always use automatic TTL. | `120` |
| `DDNS_PROXIED` | No | `false` | Whether records are proxied through Cloudflare. | `false` |
| `DDNS_IPV4_LOOKUP_URLS` | No | Built-in HTTPS services | Comma-separated HTTPS endpoints returning plain text or JSON `{"ip": "..."}`. Earlier entries are tried first. | `https://api.ipify.org` |
| `DDNS_IPV6_LOOKUP_URLS` | No | Built-in HTTPS services | Same as above, for IPv6. | `https://api6.ipify.org` |
| `DDNS_HTTP_TIMEOUT` | No | `10` | HTTP timeout in seconds (`0.1`–`300`). | `10` |
| `DDNS_RETRIES` | No | `3` | Retries after a failed Cloudflare API request (`0`–`10`). | `3` |
| `DDNS_RETRY_BACKOFF_SECONDS` | No | `1` | Base backoff in seconds; doubles each retry. `Retry-After` is honored, capped at 60 seconds. | `1` |
| `DDNS_DRY_RUN` | No | `false` | Same as `--dry-run`. | `false` |
| `DDNS_LOG_LEVEL` | No | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`. | `INFO` |

### IP sources

- **`public`** (default) — asks public lookup services for your internet-facing address. For `A` records the default chain is `https://api.ipify.org`, `https://ipv4.icanhazip.com`, and `https://ifconfig.me/ip`; for `AAAA` records it is `https://api6.ipify.org` and `https://ipv6.icanhazip.com`. A lookup result is accepted only if it matches the record family and is a globally routable address.
- **`interface`** — returns the local source address the operating system would use for the default route of that family (for example the LAN address on a router or server with a public IPv6 prefix). A UDP route lookup is used; no packets are sent. The address is not required to be public, so private LAN addresses work.
- **`static`** — uses the addresses in `DDNS_STATIC_IP` or supplied with `--ip`. Useful for split-horizon DNS, testing, and manual updates.

### How records are managed

For each configured record name and type, DDNS Updater lists the matching Cloudflare records, then:

- **No match** → creates the record with the desired IP, TTL, and proxy setting.
- **One match, identical** → does nothing.
- **One match, different IP/TTL/proxy setting** → updates the record.
- **More than one match** → logs an error and exits with code `4` instead of guessing which record to change.
- **No IP for a family** → logs an error for that family, still processes the other configured family, and exits with code `3`.

Record names are lowercased, surrounding whitespace and a trailing dot are removed, and wildcard names are rejected.

## Usage

```bash
# Preview: read current records and report planned changes (no writes)
python3 ddns_updater.py --dry-run

# Update now
python3 ddns_updater.py

# Use a different environment file
python3 ddns_updater.py --env-file /etc/ddns-updater.env

# IPv6 only (environment override)
DDNS_RECORD_TYPES=AAAA python3 ddns_updater.py --dry-run

# Override the looked-up address for a single run (repeat --ip for A and AAAA)
python3 ddns_updater.py --dry-run --ip 203.0.113.25
python3 ddns_updater.py --dry-run --ip 203.0.113.25 --ip 2001:db8::25

# Version
python3 ddns_updater.py --version
```

On systems where `python3` is not available, use `python` or `py -3`. The optional POSIX wrapper `ddns-updater.sh` forwards all arguments to the Python script:

```bash
chmod +x ddns-updater.sh
./ddns-updater.sh --dry-run
PYTHON=python ./ddns-updater.sh --demo
```

### Dry-run and demo mode

- **`--dry-run`** uses your real configuration. It resolves the IP, reads existing records with `GET` requests, and logs what *would* be created or updated (`[dry-run] Would update home.example.com A: ...`). It never sends `POST` or `PATCH` requests. Cloudflare credentials are still required because the current state is read from the API.
- **`--demo`** is fully offline. It uses built-in `example.com` data (documentation IP ranges) and an in-memory Cloudflare API stand-in, so no credentials, `.env` file, or network access are needed. It exercises update, create, and unchanged paths:

```text
$ python3 ddns_updater.py --demo
2026-01-01 12:00:00 INFO    DDNS Updater 1.0.0 demo: offline run with example.com data (no network calls, no real credentials)
2026-01-01 12:00:00 INFO    Detected A address: 203.0.113.25
2026-01-01 12:00:00 INFO    Detected AAAA address: 2001:db8::25
2026-01-01 12:00:00 INFO    Updated home.example.com A: 198.51.100.10 -> 203.0.113.25
2026-01-01 12:00:00 INFO    Unchanged: unchanged.example.com A already points to 203.0.113.25
2026-01-01 12:00:00 INFO    Created new.example.com A -> 203.0.113.25 (TTL 120, proxied=false)
2026-01-01 12:00:00 INFO    Updated home.example.com AAAA: 2001:db8::10 -> 2001:db8::25
2026-01-01 12:00:00 INFO    Unchanged: unchanged.example.com AAAA already points to 2001:db8::25
2026-01-01 12:00:00 INFO    Created new.example.com AAAA -> 2001:db8::25 (TTL 120, proxied=false)
2026-01-01 12:00:00 INFO    Summary: updated=2, created=2, unchanged=2, failed=0
2026-01-01 12:00:00 INFO    Demo finished with exit code 0
```

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success, including "no changes needed", dry-run, and demo runs. |
| `1` | Unexpected internal error. |
| `2` | Configuration or command-line usage error. |
| `3` | IP lookup failed (or no address available for a configured record type). |
| `4` | Cloudflare API error (authentication, validation, HTTP failure after retries, or ambiguous duplicate records). |
| `130` | Interrupted (Ctrl+C). |

INFO messages go to stdout; warnings and errors go to stderr. If several problems happen in one run, the exit code reflects the first failure category encountered.

## Scheduling

DDNS Updater runs once and exits, so use the scheduler already available on the machine.

### cron

```cron
*/5 * * * * cd /opt/ddns-updater && /usr/bin/flock -n /tmp/ddns-updater.lock /usr/bin/python3 ddns_updater.py >> /var/log/ddns-updater.log 2>&1
```

`flock -n` prevents overlapping runs if a lookup is slow. Make sure the log file is writable by the cron user and rotated by your logrotate setup. Run the job as an unprivileged user that can read `.env` (mode `600`).

### systemd timer

Use a oneshot service and a timer:

```ini
# /etc/systemd/system/ddns-updater.service
[Unit]
Description=DDNS Updater
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=/opt/ddns-updater
ExecStart=/usr/bin/python3 /opt/ddns-updater/ddns_updater.py
User=ddns-updater
```

```ini
# /etc/systemd/system/ddns-updater.timer
[Unit]
Description=Run DDNS Updater every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min
Persistent=true

[Install]
WantedBy=timers.target
```

Then run `systemctl enable --now ddns-updater.timer`. The script loads `.env` from its own directory, so no extra `EnvironmentFile` is required. Check results with `journalctl -u ddns-updater.service`.

### Windows Task Scheduler

Create a task that runs `python ddns_updater.py` (or `py -3 ddns_updater.py`) with "Start in" set to the project folder, repeat every 5 minutes. `.env` is loaded from the script's directory.

### GitHub Actions

A scheduled GitHub Actions workflow is **not a replacement for running this on the machine whose IP you want to publish**. GitHub-hosted runners cannot see your home or office machine's local interface address, and their own egress IPs are unrelated to your network. Only use an Actions schedule if you genuinely want a DNS record to track a runner's public egress IP. Use cron, a systemd timer, or Task Scheduler for normal DDNS use.

This repository does include `.github/workflows/tests.yml`, which runs the unit tests and the offline demo on pushes and pull requests. Unit tests never need credentials or network access.

## Tests

```bash
python3 -m unittest discover -s tests -v
python3 ddns_updater.py --demo
```

The 54 unit tests cover `.env` parsing, configuration validation, IPv4/IPv6 response parsing and lookup fallback, retry/backoff/`Retry-After` handling, request payloads, record reconciliation, dry-run behavior, exit codes, token redaction, and the CLI. HTTP is replaced with in-process fake transports, so the suite runs offline.

## Security notes

- **Use a scoped token.** Create a Cloudflare API token with only **Zone → DNS → Edit** for the specific zone. Do not use a Global API Key. If a token was ever committed or shared, revoke and rotate it.
- **Keep secrets out of the repo and shell history.** The token is accepted only through `CLOUDFLARE_API_TOKEN` (environment or `.env`), never as a command-line argument. `.env` is git-ignored; restrict it with `chmod 600 .env` (the script warns on POSIX if the file is readable by other users).
- **No secret logging.** Tokens are sent only in the `Authorization: Bearer` header to `https://api.cloudflare.com`. Logs include record names, IP addresses, and sanitized API error messages, but never the token or request headers.
- **Encrypted transport only.** Cloudflare API calls and custom lookup URLs must use HTTPS. Certificate verification stays at the Python standard library default (enabled).
- **Input validation.** Record names are checked against hostname rules; zone and record IDs must be 32-character hex strings; IPs are parsed and family-checked. Request bodies are JSON-encoded and URLs are built with `urllib.parse`, so there is no shell interpolation or injection surface.
- **Public lookup guard.** When the IP source is `public`, only globally routable results are accepted; private or loopback responses from a misbehaving lookup service are rejected and the next service is tried.
- **Logs are not secret-free by content.** Log files contain hostnames and IP addresses. Restrict access and rotate them like any other operational log.
- **Verify with dry-run first.** Run `--dry-run` after changing configuration to confirm the target names and planned actions before letting a scheduled job write to Cloudflare.

## Cloudflare note

Cloudflare is the DNS provider this tool integrates with; the name is used only to describe that integration. This project is not affiliated with or endorsed by Cloudflare, Inc.

## Vercel note

Not applicable. DDNS Updater is a local command-line and cron utility, not a web application. It has no HTTP server, build step, static site, or hosting configuration, and nothing needs to be deployed to Vercel (or any other platform) for it to work. It runs on the machine or network whose IP you want to publish.

## Limitations

- Cloudflare is the only supported DNS provider.
- Wildcard record names are not supported.
- Records with the same name and type are expected to be unique; DDNS Updater refuses to choose between duplicates.
- No built-in daemon mode; scheduling is delegated to cron, systemd timers, or Task Scheduler.
- Proxied records always use automatic TTL, matching Cloudflare's behavior.

## License

MIT License. See [LICENSE](LICENSE). This license was added for this project; the original script did not include one.
