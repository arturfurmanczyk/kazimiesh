# Kazimiesh

*Say "kah-ZEE-myesh".* Named after King Casimir the Great (in Polish, Kazimierz), who, as the saying goes, found Poland built of wood and left it built of stone.

A self-hosted service that watches your applications, finds out why things fail, proposes fixes for you to approve, and checks after the release whether they helped.

**Status: early development.** The service runs: it collects, diagnoses, asks you and measures. It has not yet watched a real application for long. It changes, merges and releases nothing in your application unless you switch that on for it; see [The full loop](#the-full-loop), which has so far run only with an invented application.

## How it works

1. Every application prints daily error counts in one fixed format, without personal data.
2. Every night the service fetches them over SSH, groups the errors into problems and ranks them.
3. Once a week a model with read-only access to a copy of the source code looks for the cause and writes a card: evidence, cause, proposed fix, risk, expected result.
4. You approve or reject the card in a web panel. Its home page lists the applications of the settings file; each has a page with its cards, problems without a card, downloads, runs, costs and settings. There you can also pause an application. Applications are added in the settings file.
5. An approved card becomes a work order for the coding tool of your choice. It holds a line for the commit message, `Kazimiesh-Card: my-app/7`; with `code_remote`, the service finds it in the version that runs and records the release itself. Or, where you switched the workshop on, the service writes the fix itself, tests it and has a second model review it, and you decide about the finished change.
6. The service compares the numbers before and after the release. Without that line, you tell the panel which version or day released the change. A card that only asked to record more is closed instead, and its problem is diagnosed again once it comes back.

Besides fixing what fails, it follows your own ideas for making an application better, from a few sentences to a measured result; see [Ideas](#ideas).

## Try the demo

You need Docker. No key, no account and no file of yours:

```
docker compose up --build
```

Open the address it prints (`http://localhost:8000`, not `127.0.0.1`) and sign in with the printed password. The demo plays three months of an invented shop through the real engine, with a scripted model and an invented server in place of real ones. One fix is released and helps, one is taken back because the application stopped answering, and one waits for you: approve it and watch the release. Under the ideas of the shop, one helped, one asks for your judgement, one waits for you to start its building and one waits for your answer. An idea you type yourself gets a card within seconds, written by a script; as a small one it is built and released without a file, and you can take it back. Stop it with Ctrl+C. Nothing is kept. When port 8000 is taken, set `KAZIMIESH_DEMO_PORT`.

## Install

You need a Linux server with Docker, a proxy with HTTPS in front of it, and an API key of Anthropic or OpenRouter.

1. **Settings.** Create `config/settings.yaml`, and put a copy of the code of every application under `config/`, or mount it there read-only (see `compose.yaml`).

   ```yaml
   apps:
     - id: my-app                  # lower case letters, digits and hyphens
       name: My application
       source: {host: my-app.example.invalid, user: kazimiesh}   # port: 22
       code_path: code/my-app      # relative to this folder
       release_by: version         # or date
       expected_codes: [forbidden] # correct behaviour, a problem only when it rises
       sensitive_paths: ["billing/*"]  # a change there is always high risk
       hidden_paths: [docs, "customers/*"]  # no model ever sees these
   monthly_limit_usd: 10           # for the model; no call is made that could pass it
   model: claude-sonnet-5-6
   max_open_cards: 5
   problems_per_diagnosis: 3
   night_at: "02:30"               # UTC
   diagnosis_at: "mon 05:00"       # UTC
   time_zone: Europe/Warsaw        # of the hours that the panel shows; without it UTC
   ```

   `time_zone` changes only what the panel shows. `night_at` and `diagnosis_at` stay in UTC, and so do the days by which errors, costs and results are counted. A release window has a zone of its own.

   Instead of `code_path`, the service can keep the copy itself. Every night it takes the version that the export reports, as a tag or a full commit:

   ```yaml
       code_remote: git@git.example.invalid:me/my-app.git
       code_tag: "v{version}"      # the default
   ```

   An application without version numbers can name a branch instead, `code_branch: live`. Every night the copy goes where that branch is, so move it with every deployment: a card made from other code than the running one names the wrong places.

   Put a key that may only read this repository in `secrets/code_keys/my-app`, and the host key of the git server in `known_hosts`. When the version cannot be fetched, the old copy stays and the log says `code not updated`.

   When most of a repository is not code of the application, name what a model may see: `visible_paths: [app]`. Everything else is hidden, also what is added later. `hidden_paths` still hides inside it. The workshop needs its tests, and what they need to run, named there too: it can neither run nor add a test that it may not see.

   Files with the name of a secret, such as `.env` or `credentials.py`, are hidden without any setting. If one of them is ordinary code that the diagnosis or the tests need, name it in `shown_paths: [shop/credentials.py]`. A file that holds a private key stays hidden, and no fix may change a file with such a name.

2. **Secrets.** Each is a file in `secrets/`:

   | File | Content |
   |---|---|
   | `model_key` | the Anthropic API key, or an empty file when every model is one of OpenRouter |
   | `openrouter_key` | the OpenRouter API key, or an empty file; see [Models](#models) |
   | `password_hash` | the line starting with `$argon2` that `docker compose --profile live run --rm service hash-password` prints |
   | `ssh_key` | a private key without passphrase, used only for this |
   | `known_hosts` | the host keys of your servers, checked by you |
   | `telegram_token` | the token of your bot, or an empty file |

   Create the other files, also an empty `password_hash`, before the first command, because Compose wants every file to exist. The container runs as user 10001, which must be able to read them: `chown -R 10001 secrets && chmod -R u=rX,go= secrets`.

3. **The key on your server.** Allow it to run the export and nothing else, in `~/.ssh/authorized_keys`:

   ```
   command="/path/to/export",restrict ssh-ed25519 AAAA... kazimiesh
   ```

4. **Environment.** Copy `.env.example` to `.env` and set `KAZIMIESH_PUBLIC_URL`, the https address of the panel. For a message about new cards also set `KAZIMIESH_TELEGRAM_CHAT_ID`.

5. **Start.**

   ```
   docker compose --profile live up -d --build service
   docker compose --profile live logs -f service
   ```

   The panel listens on `127.0.0.1:8000`. Point your proxy there. After five wrong passwords from one address, or a hundred from all, signing in pauses for 15 minutes. **Behind a proxy set `TRUSTED_PROXY`**, or all visitors count as one and a stranger can keep you out. Set it to the address your proxy has as the container sees it (for a proxy on the host, usually the gateway of the Docker network). The proxy must add `X-Forwarded-For`.

A new service collects at once and then diagnoses. A run missed while it was off is made up once. To run one by hand:

```
docker compose --profile live exec service python -m kazimiesh night
docker compose --profile live exec service python -m kazimiesh week
docker compose --profile live exec service python -m kazimiesh idea   # the card of one new idea
```

The Polish spelling works too: `python -m kazimierz night` is the same command.

## Parts and profiles

A project may have several parts, such as an application and the site in front of it. Each part is an entry of `apps`; those with the same `project` stand together in the panel, and an entry without it is a project of its own.

```yaml
apps:
  - id: my-app
    name: My application
    project: my-project
    source: {host: my-app.example.invalid, user: kazimiesh}
    code_path: code/my-app
  - id: my-site
    name: My site
    project: my-project
    connection: connector      # module (the default), plugin or connector: how much can be done with it
```

A part may have no `source`: nothing is downloaded or diagnosed for it. It may then have no code either. The panel says what it does not see of a part.

A profile says what a project is for. It is the file `profiles/<project>.yaml` beside the settings file:

```yaml
name: My project
goal: "More visitors finish an order: at least 5 of 100."
target: {app: my-app, path: buy, from: product, to: order, value: 0.05}
paths:                       # the steps of an important way
  buy: {app: my-app, steps: [product, cart, order]}
actions: {my-app: [add-to-cart]}
metrics:
  load-time: {app: my-app, better: lower, areas: [home, product]}
feedback: [idea, problem]
sensitive_paths: {my-app: ["shop/coupons.py"]}
monthly_limit_usd: 2         # for the ideas of this project, at most 3
```

Names are lower case letters, digits and hyphens. A profile can only make the rules stricter: it adds sensitive paths and lowers a limit. A file with an unknown key stops the service.

## Ideas

1. In the tab "Ideas" of a project you write an idea in a few sentences. **What you write goes to the model.**
2. The model, which may read the code but not change it, makes a card: what is seen today, the proposal, what it serves, a cheaper way, size, risk and the measure with a target. The numbers on the card are written by code. The card waits for your decision at once; you can correct it first, or fill it in yourself. Where too few visitors came to judge a share of a path, the card says so, and you will be asked instead.
3. You decide: yes, talk it over, later, or no with a reason. **A small idea needs no yes**: a change of wording, a link or a layout, of medium size and low risk, that names only templates, style sheets and text files, starts on its own where the service can build, and you are told. You can stop it. One drafted while the application is paused starts after the pause, unless you touched it.
4. With a [workshop](#the-full-loop) and releases switched on for the application, Kazimiesh builds the idea as it repairs a card: it writes the change with a test, runs your tests and has another model review it, then releases it. Where they are off, you get a file for Claude Code instead (an idea you then take there is not built later by itself). Where they are on, you get the file after the button "I will build it myself", which stops the service's own build, with a line for the commit message, `Kazimiesh-Idea: my-app/7`. With `code_remote` the service finds that line in the version that runs; otherwise you tell the panel which version or day released the change.
5. After 28 days, and at most 60, it compares the measure before and after; the day of the release and days without data do not count. Where the numbers cannot tell, it asks you, and your word is shown as yours, not as a measurement.

A change of an idea goes out without a second question only when all of this holds: you said yes, or the idea was small; the tests passed and the reviewer accepted; some change of this application was released before and still stands; neither the card nor the change is high risk; only files of the card changed, beside new tests; no migration; no path that a card would ask about (other than its kind of file); no changed translation into a language other than English or Polish; the reviewer, who names what the change touches (money, sign-in, permissions, personal data, consent, legal, stored data, data sent out), saw none of it; and no word or amount about such things in the card, your words, the paths or the added and removed lines. An idea that started without your yes must also have changed only templates, style sheets and text files (and new tests), at most 200 lines, and every added or removed line must be plain words with a few simple tags (`class` and `id` only, no address, no template code), or a simple look (colour, spacing, border, size) in a style sheet. Few changes of real templates pass this. Otherwise the panel shows the change, says why, and asks. The hours for releases, a pause and taking back work as for repairs. A change that made things worse is proposed to be taken back, never taken back alone.

The service looks for new ideas on its own. An idea gets at most 3 tries at a draft; a try that paid for a call counts, also when a limit then stops it. Ideas may cost at most 3 USD in a month, out of `monthly_limit_usd`; diagnoses and repairs can use all of it. When the money is spent, a new idea waits for the next month, and so does a build. A build that was paid for twice and could not be finished within the limits stops for good, until you ask for it again. The model that writes the changes of ideas is `idea_author_model` (default: `model`); it must not be `reviewer_model`. Words about prices, payments, personal data, permissions, legal texts and deleting make a card high risk, as sensitive files do.

## Models

A Claude model needs only its name. Any other model comes through [OpenRouter](https://openrouter.ai), with a name of the form `maker/model` and the highest price you accept, in dollars per million tokens:

```yaml
model: claude-sonnet-5-6           # finds the causes
author_model: maker/model-1.0      # writes the fixes in the workshop; without this line `model` does
reviewer_model: claude-opus-5-6    # reviews them, and must be another model than the author
idea_author_model: claude-sonnet-5-6   # writes the changes of ideas; without this line `model` does
openrouter_prices:
  maker/model-1.0: {input: 0.15, output: 0.70}
```

- One model is served by many companies at different prices. A request goes only to those that ask no more than your highest price and do not keep or train on what is sent. When there is none, the run ends with `status_404` or `status_503`.
- Set the price somewhat above the present one, or a small rise stops the work. What OpenRouter reports as charged counts towards `monthly_limit_usd`; before each call the highest price is reserved.
- Some makers charge more for very long requests, which your highest price may not cover. So give the OpenRouter key a limit of its own as well.
- The model must be able to use tools.

When you update from a version without `openrouter_key`, create the file first, empty if you do not use it.

## Language

`KAZIMIESH_LANGUAGE=pl` or `en` (the default) is the language of new cards, work orders and the Telegram message; it works for the demo too. A card keeps the language it was written in. The language button in the panel changes only the panel: its labels and buttons, not the texts of the cards.

## The export

Your application prints JSON Lines on standard output: one header line, then one line per row. Count full past days only (UTC), at most 92 days; the service replaces every day of the period you name. Export at least the last 35.

```
{"schema":"kazimiesh.signals/1","service.name":"my-app","service.version":"1.4.0","deployment.environment.name":"production","generated_at":"2026-03-10T02:00:00Z","first_day":"2026-02-03","last_day":"2026-03-09"}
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

The full rules are in `src/kazimiesh/core/export.py`. The service takes at most 20,000 rows from one export; a larger one is refused as `too_many_signals`.

### What visitors do: version 2

A header with `"schema":"kazimiesh.signals/2"` allows all of version 1 and rows of these kinds. Version 1 is taken as before, so nothing has to change until you want to measure more.

| `kind` | Fields |
|---|---|
| `step_count` | `day`, `path`, `step`, `device`, `count` |
| `action_count` | `day`, `action`, `device`, `count`, `succeeded` |
| `metric` | `day`, `metric`, `device`, `value`, optionally `area` |
| `feedback_count` | `day`, `feedback`, `count` |
| `check_result` | `day`, `hour`, `check`, `step`, `outcome`, optionally `duration_ms`; not kept yet |

```
{"kind":"step_count","day":"2026-03-09","path":"buy","step":"cart","device":"phone","count":60}
{"kind":"action_count","day":"2026-03-09","action":"add-to-cart","device":"computer","count":70,"succeeded":68}
{"kind":"metric","day":"2026-03-09","metric":"load-time","area":"product","device":"phone","value":2.8}
```

`device` is `phone`, `computer` or `other`. Counts are events, never people: send no identifier and no way of one visitor. Names of paths, steps, actions, metrics and areas must be in the profile; others are refused and the panel says so. At most 5,000 such rows are kept from one export, apart from the 20,000 of errors, so too many of them never cost the errors. Send no days from before the application started counting: a day without rows reads as a day without use.

An error that has not occurred for 14 days is not diagnosed: it is probably over. Its problem stays in the queue and has its turn again when the error comes back.

A weekly run that could not do its work (no data yet, the model service unavailable, an application that failed) or that was killed is tried again after an hour, at most 24 times for one week. An application that was finished is not run again in that week, `problems_per_diagnosis` holds for the week, and one problem is paid for at most 3 times in it. The log says why, and `python -m kazimiesh week` then ends with status 1. A week stopped by the monthly limit is not tried again on its own: after raising the limit run `python -m kazimiesh week`, which goes on with the places that are left. A Telegram message that could not be sent goes again with the next nightly run.

## Backup and restore

```
docker compose --profile live exec service python -m kazimiesh backup /data/backup-2026-03-10.db
docker compose --profile live cp service:/data/backup-2026-03-10.db .
```

The copy is safe while the service runs. It holds your cards, so keep it private. To restore, stop the service and give the copy to `restore` on standard input:

```
docker compose --profile live stop service
docker compose --profile live run --rm --no-deps -T service restore < backup-2026-03-10.db
docker compose --profile live start service
```

With the full loop, stop and start `releases` together with `service`.

Your own shell reads the file, so it does not have to be readable by the user in the container. `restore` writes it beside the database, checks it with SQLite's integrity check and only then replaces the database; the one that was there stays beside it as `kazimiesh.db.before-restore-<time>`. It refuses while the service or a job works on the database. PowerShell has no `<`: run the middle line as `cmd /c "docker compose ... restore < backup-2026-03-10.db"`.

## Kazimiesh watches itself

Add this as the last application:

```yaml
  - id: kazimiesh
    name: Kazimiesh
    own: true
```

The `id` is always `kazimiesh`, and no other key except `expected_codes` is taken. No key, port or command on the server is needed: the service counts from its own database how its downloads, runs, diagnoses, repairs and releases ended. Exceptions, and ends that nobody ordered, are counted in a small file beside the database, `kazimiesh.db.own`, which a backup does not hold and an older version passes over. Only numbers, codes, and names and places from its own code are kept, never the name of an application or the message of an exception. `python -m kazimiesh export` prints it.

These rules are in the code (`core/own.py`) and in no setting:

- It has its turn after all other applications and one card about itself at a time, until the verdict. That card takes no place of the others.
- It may use at most 2 USD of `monthly_limit_usd` in a month.
- The workshop and the release part refuse its code, also when the settings call it by another name.
- A card about a closed part gives only the evidence and the place, without a proposed change. Closed are risk, budget, settings, isolation, the export, signing in, the gate, releases, verdicts, and everything that the list of open parts does not name.

## How Kazimiesh itself does

The panel has a screen for this: how often the named cause was right (also by the confidence on the card and by application), what became of the cards, what it costs, where diagnoses and workshop runs stop. Plain code counts it from the database; no model is asked and nothing is sent anywhere. It can be filtered by period, application and engine version, two versions can be set side by side, and the numbers can be downloaded as JSON, without any text of a card or note. Under 10 ratings there are only counts. Cards that only ask for data, and cards of an application called `demo-shop`, do not count towards right causes.

The engine version is a number made of the code itself, so it is also known in an image without git; the version of the prompts is made of their text. When you reject a card or rate its cause you can add a note of up to 500 characters. It is only shown to you: it goes to no model and no log.

## Updating

A new version converts the database when it first opens it, and keeps a copy beside it, for example `kazimiesh.db.before-v7`. Keep the image you have under a second name, stop the services, make your own backup, build the new image and start again:

```
docker image tag kazimiesh:local kazimiesh:previous
docker compose --profile live exec service python -m kazimiesh backup /data/backup-before-update.db
docker compose --profile live stop service
docker compose --profile live build service
docker compose --profile live up -d service
```

With the full loop, stop and start `releases` together with `service`, and give both compose files to every command.

### Going back after a failed update

The old program refuses a database that the new one has converted, so it needs the copy of before the conversion.

1. Stop the services:

   ```
   docker compose --profile live stop service
   ```

2. Copy that copy out of the volume, because `restore` reads it from your own shell. It is named after the new version of the database; when several stand there, take the newest:

   ```
   docker compose --profile live cp service:/data/kazimiesh.db.before-v7 .
   ```

   When there is none, the new program never converted the database: skip step 5.

3. Give the old image its name back, so that every command below runs the old program:

   ```
   docker image tag kazimiesh:previous kazimiesh:local
   ```

4. Take out of your settings file the keys that only the new version knows, for the version before this one that is `idea_author_model`. Going back further, take out also `project`, `connection` and every application without a `source`. The old program refuses to start with them. A `profiles` folder may stay; it is not read.

5. Put the copy in place:

   ```
   docker compose --profile live run --rm --no-deps -T service restore < kazimiesh.db.before-v7
   ```

6. Start the old version, without building:

   ```
   docker compose --profile live up -d --no-build --force-recreate service
   ```

Whatever was written after the copy is lost from the live database: downloads, cards, decisions and costs. `restore` keeps the converted database beside it, as `kazimiesh.db.before-restore-<time>`.

## Known limits

- Twenty or more networks guessing together reach the limit of all addresses and pause signing in for you too.
- **Numbers cannot tell a fix from an application that is switched off or barely used.** With no calls there is no verdict, but errors that stop for a reason of their own can look like success.
- **A password or token written in an ordinary source file is sent to the model provider.** Files that are secret by their name, such as `.env` and keys, are never read.
- **One process, one owner.** Sessions live in memory, so a restart signs you out. There is one password.
- A card that is approved and never released stays in repair; the panel says so after 60 days.
- A release is recognised only from the line in the commit message. A commit that was taken back later still counts as released; then the numbers say that it did not help.
- Databases of schema 3 and newer are converted. An older one is refused: begin with a new one.
- What happened before an update was not written down: such cards show as "not recorded" under the engine version.
- After a restore, the panel knows only the releases that the copy holds. Take no change back before you have checked what runs.
- The service works on a copy of your code that you keep up to date. A stale copy gives stale diagnoses.

## The full loop

Off by default, for every application on its own. When it is on, an approved card goes on by itself:

1. **Workshop.** It takes every approved card, also one that only asks to record more, and also those approved before you switched it on. The service copies the code, a model writes the change and a test, and the tester runs the tests: the new test must fail on the old code, and all must pass on the new. A second model, never the one that wrote it, reviews the change. The model has no shell and no network.
2. **You.** The panel shows the diff, the tests, the review, the risk, and a warning for database migrations and sensitive files. Your yes holds for that one commit. When a newer change exists, it holds no more.
3. **Release.** Only in the hours you allow. The change is joined with the main version, deployed and checked. When the check fails, the version from before returns by itself. In the panel you can take a released change back, also while the git server is away; the change then stays in the main version of the code, and you are told.
4. **Measurement**, as for any other card.

You choose the level for every application (`autonomy`):

- **1**: you approve the card and then the finished change (the default).
- **2**: the same today. Later, only the finished change.
- **3**: the same, but a released change whose numbers got worse is taken back without asking you. It also allows [small fixes without a question](#small-fixes-without-a-question), which you switch on separately.

Payments, prices, permissions, secrets, database migrations and files that build or install the application always wait for you, at every level. The model never holds the keys to production.

### Switch it on

Do it in this order, and begin with the workshop alone. Add to the application in `config/settings.yaml`:

```yaml
    autonomy: 1
    workshop:
      enabled: true
      # command: only when the default (pytest) does not fit; then the same as in tester.json
      # test_folders, test_names: where the tests of your application are
    release:
      enabled: true
      remote: git@git.example.invalid:me/my-app.git
      branch: main
      server: {host: my-app.example.invalid, user: deploy}  # default: the same as source
      window: "09:00-16:00"
      zone: Europe/Warsaw
```

`reviewer_model` (default `claude-opus-5-6`) stands beside `author_model` (default: `model`) and must be another one; see [Models](#models). All count towards `monthly_limit_usd`; the workshop and the diagnosis share that limit and never run at the same time.

- With `code_path`, the folder must now be the root of a git repository, on the commit that you want changes built on. Keep it up to date, or use `code_remote`. That copy stands at the version that runs, so a fix can only be released while the main version holds nothing that is not deployed yet: a change made on an old commit is refused when it no longer joins cleanly.
- `closed_paths: ["*.sql", composer.lock]`, beside `sensitive_paths`, names what your server refuses to deploy, such as migrations or locked dependencies. The models may read these files. The workshop does not write them and the release part does not merge them, whoever approved the change. Without this setting such a change fails only on the server, after the merge. A path closed after the merge takes the change back from main. Write `*.sql`, which fits in every folder; `**` is refused. The setting knows paths, not contents.
- The **tester** must run first; see [Isolation](#isolation).
- The release part reads four more files in `secrets/`, each a private key without passphrase: `deploy_key`, `health_key`, `rollback_key` and `push_key`. The first three get a forced command each on your server, as in step 3 above; what these commands must do stands at the top of `src/kazimiesh/release/connector.py`. `push_key` may write to that one repository. `known_hosts` must also hold the git server.
- Those four files serve one application. Each further one needs four keys of its own, made **before** you add its `release` settings, in a folder with its id as name: `secrets/release_keys/other-app/` with `deploy_key`, `health_key`, `rollback_key` and `push_key`. No key may be used twice. The first application may keep the single files or get such a folder too; when every application has one, leave the four single files empty. The container runs as user 10001 and must be able to read the folders, as the other secrets. Start `releases` again after a change of the keys. When a key of one application is missing or empty, only its releases stop, and the log names the application and the file. When two or more applications have no folder, nobody can say whose the single files are: none of them is released until each has a folder, and the log names them. Meanwhile you get a message when a change, or taking one back, waits for the keys.

```
docker compose -f compose.yaml -f compose.loop.yaml --profile live up -d --build service releases
```

When your server cannot deploy right now, for one because the application is in the middle of its work, its `deploy` ends with 75 and changes nothing. The change then waits in the main version, the panel says so, you get one message, and the server is asked again every ten minutes, within the hours you allow. You can stop it in the panel. Any other failure takes the change back and that commit never goes out again; `src/kazimiesh/release/connector.py` says exactly what may be a 75.

A step that was cut off by a restart is taken up again within a few minutes. Telegram messages about finished changes and releases are kept until they are sent. To stop everything, set `enabled: false` and restart, but leave `remote` in place. Nothing is deployed any more: a change that was on its way is stopped, and taken out of the main version again; a deploy that was cut off is taken back. You get a message, still hear when the numbers got worse, and can still take a change back.

### Small fixes without a question

Off by default. Fixed rules, never a model, decide whether a card and its change may go on without you. For one application:

```yaml
    autonomy: 3
    workshop: {enabled: true}
    release: {enabled: true, zone: Europe/Warsaw}   # with the rest as above; the zone is required here
    automatic: {enabled: true, after_releases: 5}   # good releases in a row before it begins; at least 3
    sensitive_paths: ["billing/*"]                  # name everything that must always wait for you
```

- **The card**: a known cause, low risk, the first try for this problem.
- **The change**: at most 3 files that the card names, 2 new test files and 200 lines; no objection of the reviewer; no sensitive file or word.
- **The day**: one card and one change, begun between 9:00 and 15:45.

Everything else waits for you as before, also cards and changes from before the switch. The first release that fails, is taken back by itself or makes the numbers worse switches the automation off. Only you can switch it on again, on the page of the application; only good releases after that failure count again. The list of sensitive words can never be complete, so fill in `sensitive_paths` first. After restoring an old backup, check the switch: its history is restored too.

## Isolation

The tests run code that a model wrote. So no part holds everything:

| Part | Has | Does not have |
|---|---|---|
| `service` (panel, diagnosis, workshop) | model key, export key, database | Docker, keys to production |
| `releases` | keys to production and git, database | Docker, model key, password, open port |
| tester (`compose.tester.yaml`) | Docker | keys, database, network |
| one test run | the code, read-only | everything else: no network, no rights, limited memory, processes and time |

The service and the tester share only a folder. The service writes to `requests`, the tester to `results`. A request names an application and the code; the image and the command stand in the tester's own `tester.json`:

```json
{"my-app": {"image": "my-app-test:1", "timeout_s": 600}}
```

You build that image with everything the tests need, because they have no network. `timeout_s` (one run of the tests or of one check) is at most 3600; the workshop waits accordingly. Without `command`, pytest starts in a way that lets no file of the application take the place of a part of pytest. When you set a command of your own, as `-m pytest` without `-I`, you lose that.

An application whose tests need more can have its own limits. Without them a container gets what stands here:

```json
{"my-app": {"image": "my-app-test:1", "memory_mb": 1024, "cpus": 2, "work_mb": 512}}
```

`memory_mb` may be 256 to 8192, `cpus` 0.5 to 8 and `work_mb` 64 to 4096. `work_mb` is the space for the code and for what the tests write. It lies in memory, so it must be smaller than `memory_mb`. The computer of the tester must have this much free beside everything else that runs there.

`checks` (optional, at most 5) run style, format and type checks in the same closed container, on the changed files; all must pass before the review:

```json
{"my-app": {"image": "my-app-test:1", "checks": [{"command": ["python", "-I", "-m", "ruff", "check"], "files": ["*.py"]}]}}
```

Without `files`, a check gets every changed file. A formatter must only check, and the tool must be in the image. A check that also fails without the change stops the repair.

`slow` (optional) is for tests that `command` leaves out because they take long:

```json
{"my-app": {"image": "my-app-test:1", "slow": {"commands": [["my-tests", "slow"]], "timeout_s": 1800}}}
```

Each of the at most 5 commands is a part with a container of its own. They run one after another, only when everything else passed, the review too, and up to the first part that fails. `timeout_s` (at most 3600) is for one part. The same part then runs without the change: when it fails there too, the repair stops and the panel says so; otherwise the author gets the output for the next attempt. While they run, no diagnosis starts. **Without `slow`, a change that is ready has not passed the tests that `command` leaves out.**

What a test prints is shown to the model. So files that are secret by their name (`.env*`, `*.pem`, `credentials.*` and others) or hold a private key are left out of the tests, and no fix may touch them. Tests that need such a file, also a module named `credentials.py`, have to do without it; the panel says so when they fail.

**Whoever may talk to an ordinary Docker engine is root on that server.** Therefore run the tester under a user of its own with [rootless Docker](https://docs.docker.com/engine/security/rootless/), or better on another machine that mounts the same folder:

1. Create a user, for example `kazimiesh-tester`, without sudo and not in the group `docker`, and install rootless Docker for it.
2. Create the shared folder with `requests` (owner 10001) and `results` (owner `kazimiesh-tester`), both mode 755, in a parent that no other user can enter: the requests hold your code.
3. As that user, set `KAZIMIESH_SPOOL_DIR`, `KAZIMIESH_TESTER_DIR` and `KAZIMIESH_TESTER_SOCKET` (usually `/run/user/<uid>/docker.sock`), and start `docker compose -f compose.tester.yaml up -d --build`.
4. Set the same `KAZIMIESH_SPOOL_DIR` for the service.

What remains:

- A hole in the kernel can let code out of a container. With rootless Docker it then has the rights of `kazimiesh-tester`, not of root. On a separate machine it does not reach the service at all.
- Rootless Docker limits memory and processors only with cgroup v2 and delegation. Check `docker info`: a warning about missing limits means that a test can use up the server.
- Whoever takes over the tester can report tests as passed. A green result is a hint for you, not a proof.
- The panel and the releases share the database. Whoever takes over the service can record an approval; the forced commands and the protected branch of your git server are the last line.

This arrangement has been tried with ordinary Docker on one computer, not yet with rootless Docker on a server.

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

- It is public. Commit no secrets, no real data and no names of private applications or clients, because git history keeps deleted files too.
- Examples and tests use an invented demo application.
- A contribution comes under the licence of the project, unless its author says otherwise.

## Licence

Copyright 2026 Artur Furmańczyk. Licensed under the [Apache License 2.0](LICENSE): you may use, change and share Kazimiesh, also commercially. It comes without any warranty. The licence gives no right to the name.
