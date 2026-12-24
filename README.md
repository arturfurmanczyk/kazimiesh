# Płatnerz (working name)

A self-hosted service that watches your applications, finds out why things fail, proposes fixes for you to approve, and checks after the release whether they helped.

**Status: early development.** The service runs: it collects, diagnoses, asks you and measures. It has not yet watched a real application for long. It never changes, merges or releases anything in your application.

## How it works

1. Every application prints daily error counts in one fixed format, without personal data.
2. Every night the service fetches them over SSH, groups the errors into problems and ranks them.
3. Once a week a model with read-only access to a copy of the source code looks for the cause and writes a card: evidence, cause, proposed fix, risk, expected result.
4. You approve or reject the card in a web panel.
5. An approved card becomes a work order for the coding tool of your choice.
6. You tell the panel which version or day released the change, and the service compares the numbers before and after.

## Try the demo

You need Docker. No key, no account and no file of yours:

```
docker compose up --build
```

Open the address it prints (`http://localhost:8000`, not `127.0.0.1`) and sign in with the printed password. The demo plays three months of an invented shop through the real engine, with a scripted model in place of a real one. Stop it with Ctrl+C. Nothing is kept. When port 8000 is taken, set `PLATNERZ_DEMO_PORT`.

## Install

You need a Linux server with Docker, a proxy with HTTPS in front of it, and an Anthropic API key.

1. **Settings.** Create `config/settings.yaml`, and put a copy of the code of every application under `config/`, or mount it there read-only (see `compose.yaml`).

   ```yaml
   apps:
     - id: my-app                  # lower case letters, digits and hyphens
       name: My application
       source: {host: my-app.example.invalid, user: platnerz}   # port: 22
       code_path: code/my-app      # relative to this folder
       release_by: version         # or date
       expected_codes: [forbidden] # correct behaviour, a problem only when it rises
       sensitive_paths: ["billing/*"]  # a change there is always high risk
   monthly_limit_usd: 10           # for the model; no call is made that could pass it
   model: claude-sonnet-5-6
   max_open_cards: 5
   problems_per_diagnosis: 3
   night_at: "02:30"               # UTC
   diagnosis_at: "mon 05:00"       # UTC
   ```

2. **Secrets.** Each is a file in `secrets/`:

   | File | Content |
   |---|---|
   | `model_key` | the Anthropic API key |
   | `password_hash` | the line starting with `$argon2` that `docker compose --profile live run --rm service hash-password` prints |
   | `ssh_key` | a private key without passphrase, used only for this |
   | `known_hosts` | the host keys of your servers, checked by you |
   | `telegram_token` | the token of your bot, or an empty file |

   Create the other files, also an empty `password_hash`, before the first command, because Compose wants every file to exist. The container runs as user 10001, which must be able to read them: `chown -R 10001 secrets && chmod 400 secrets/*`.

3. **The key on your server.** Allow it to run the export and nothing else, in `~/.ssh/authorized_keys`:

   ```
   command="/path/to/export",restrict ssh-ed25519 AAAA... platnerz
   ```

4. **Environment.** Copy `.env.example` to `.env` and set `PLATNERZ_PUBLIC_URL`, the https address of the panel. For a message about new cards also set `PLATNERZ_TELEGRAM_CHAT_ID`.

5. **Start.**

   ```
   docker compose --profile live up -d --build service
   docker compose --profile live logs -f service
   ```

   The panel listens on `127.0.0.1:8000`. Point your proxy there. After five wrong passwords from one address, or a hundred from all, signing in pauses for 15 minutes. **Behind a proxy set `TRUSTED_PROXY`**, or all visitors count as one and a stranger can keep you out. Set it to the address your proxy has as the container sees it (for a proxy on the host, usually the gateway of the Docker network). The proxy must add `X-Forwarded-For`.

A new service collects at once and then diagnoses. A run missed while it was off is made up once. To run one by hand:

```
docker compose --profile live exec service python -m platnerz night
docker compose --profile live exec service python -m platnerz week
```

## Language

`PLATNERZ_LANGUAGE=pl` or `en` (the default) is the language of new cards, work orders and the Telegram message; it works for the demo too. A card keeps the language it was written in. The language button in the panel changes only the panel: its labels and buttons, not the texts of the cards.

## The export

Your application prints JSON Lines on standard output: one header line, then one line per row. Count full past days only (UTC), at most 92 days; the service replaces every day of the period you name. Export at least the last 35.

```
{"schema":"platnerz.signals/1","service.name":"my-app","service.version":"1.4.0","deployment.environment.name":"production","generated_at":"2026-03-10T02:00:00Z","first_day":"2026-02-03","last_day":"2026-03-09"}
{"kind":"daily_count","day":"2026-03-09","operation":"search.query","channel":"web","error.type":null,"count":230}
{"kind":"daily_count","day":"2026-03-09","operation":"search.query","channel":"web","error.type":"internal_error","count":20}
{"kind":"daily_count","day":"2026-03-09","operation":"thumbnail.make","error.type":null,"count":360,"distinct_items":12}
{"kind":"error_count","day":"2026-03-09","level":"error","error.type":"KeyError","module":"shop","code.location":"shop/cart.py:12","count":3}
```

- `service.name` must equal the `id` of the application in the settings.
- `daily_count` counts calls of an operation; `error.type` is `null` for those that succeeded. `distinct_items` says how many different things the calls were about, which shows repeated work.
- `error_count` counts errors from a log.
- Optional: `hour`, `channel`, `avg_duration_ms`. Names use letters, digits and `_ . : / \ -`.
- **No personal data**: no names, addresses, order or account numbers, message texts or tokens. A row with seven digits in a row in a name is refused, which catches only some of them.

The full rules are in `src/platnerz/core/export.py`. The service takes at most 20,000 rows from one export; a larger one is refused as `too_many_signals`.

A weekly run that could not do its work (no data yet, the model service unavailable, an application that failed) or that was killed is tried again after an hour, at most 24 times for one week. An application that was finished is not run again in that week, `problems_per_diagnosis` holds for the week, and one problem is paid for at most 3 times in it. The log says why, and `python -m platnerz week` then ends with status 1. A week stopped by the monthly limit is not tried again on its own: after raising the limit run `python -m platnerz week`, which goes on with the places that are left. A Telegram message that could not be sent goes again with the next nightly run.

## Backup and restore

```
docker compose --profile live exec service python -m platnerz backup /data/backup-2026-03-10.db
docker compose --profile live cp service:/data/backup-2026-03-10.db .
```

The copy is safe while the service runs. It holds your cards, so keep it private. To restore, stop the service and give the copy to `restore` on standard input:

```
docker compose --profile live stop service
docker compose --profile live run --rm --no-deps -T service restore < backup-2026-03-10.db
docker compose --profile live start service
```

Your own shell reads the file, so it does not have to be readable by the user in the container. `restore` writes it beside the database, checks it with SQLite's integrity check and only then replaces the database; the one that was there stays beside it as `platnerz.db.before-restore-<time>`. It refuses while the service or a job works on the database. PowerShell has no `<`: run the middle line as `cmd /c "docker compose ... restore < backup-2026-03-10.db"`.

## Known limits

- Twenty or more networks guessing together reach the limit of all addresses and pause signing in for you too.
- **Numbers cannot tell a fix from an application that is switched off or barely used.** With no calls there is no verdict, but errors that stop for a reason of their own can look like success.
- **A password or token written in an ordinary source file is sent to the model provider.** Files that are secret by their name, such as `.env` and keys, are never read.
- **One process, one owner.** Sessions live in memory, so a restart signs you out. There is one password.
- A card that is approved and never released stays in repair; the panel says so after 60 days.
- The service works on a copy of your code that you keep up to date. A stale copy gives stale diagnoses.

## Later: the full loop

Planned, not available yet. The service will also write the fix on its own branch, test it, let a second model review it, release it and undo it when the application stops working. You choose the level for every application:

1. you approve the card and then the finished change;
2. you approve only the finished change;
3. small, low-risk changes go in by themselves, and you can undo them.

Payments, prices, permissions, secrets and database migrations always wait for you. The model never holds the keys to production.

## Tests

You need Python and Docker. The tests run without network:

```
python scripts/test.py -q
```

The tests run side by side, on up to 8 processes. The image holds what `requirements.lock` lists; only the test image adds `requirements-test.lock`. After a change of the dependencies, write both again:

```
uv pip compile pyproject.toml --extra test --generate-hashes --python-version 3.12 --python-platform linux -o requirements-test.lock
uv pip compile pyproject.toml --generate-hashes --python-version 3.12 --python-platform linux -c requirements-test.lock -o requirements.lock
```

## Rules of this repository

- It is meant to become public. Commit no secrets, no real data and no names of private applications or clients, because git history keeps deleted files too.
- Examples and tests use an invented demo application.
- No licence has been chosen yet. Until there is a `LICENSE` file, all rights are reserved.
