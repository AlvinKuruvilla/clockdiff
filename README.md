# clockdiff

[![CI](https://github.com/AlvinKuruvilla/clockdiff/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/AlvinKuruvilla/clockdiff/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)

A profiler for `docker compose up`. clockdiff finds the seconds a stack spends
waiting on health probes that would already have passed.

![clockdiff report on a recording of precogly: db is dead for 4.77s, and every other service waits on it](docs/images/report-precogly.png)

Docker fires a container's first health probe one full `interval` after it
starts. A postgres ready in 780ms behind `interval: 5s` is declared unhealthy
for the rest of those five seconds, and everything gated on
`condition: service_healthy` waits it out. Across 254 real compose projects the
median gated service loses 6.6s this way.

## Contents

- [Installing](#installing)
- [Quick start](#quick-start)
- [How it measures](#how-it-measures)
- [Reading the report](#reading-the-report)
- [Finding it without running it](#finding-it-without-running-it)
- [Recording](#recording)
- [Comparing runs](#comparing-runs)
- [Naming the files](#naming-the-files)
- [Development](#development)

## Installing

```sh
uv tool install git+https://github.com/AlvinKuruvilla/clockdiff
```

`uv` provides Python 3.11 or later if it is not already installed. clockdiff
reads compose files through `docker compose config`, so it also needs the
Docker CLI with the compose plugin on `PATH`. `record` needs a running daemon
and starts your stack; `check` needs only the Docker CLI, and `report` needs
neither.

## Quick start

From the directory that holds your compose file:

```sh
docker compose build     # record runs `up -d`, which does not rebuild
docker compose down      # record measures only what it starts
clockdiff record         # writes clockdiff.json
clockdiff report         # opens the interactive report
```

## How it measures

```console
$ cat compose.yml
services:
  db:
    image: postgres:16
    environment:
      POSTGRES_PASSWORD: dev
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres"]
      interval: 5s

  api:
    image: python:3.12-slim
    command: ["sh", "-c", "sleep 2; python -m http.server 8000"]
    ports:
      - "8000"
    depends_on:
      db:
        condition: service_healthy

$ clockdiff record
recorded demo: 2 services in 8.24s
wrote clockdiff.json; read it with: clockdiff report clockdiff.json

$ clockdiff report --stdio
  api  blocked 5.68s on db, accepting connections 2.29s
  db   ready 780ms, declared healthy 5.06s, 4.28s dead, accepting 950ms
```

`db` was answering `pg_isready` 780ms in and Docker did not notice until 5.06s.
Those 4.3 seconds are dead, and they do not stay on the row that caused them:
`api` sat created but not started for 5.68s, then took 2.29s of its own. Fixing
`db` takes roughly four seconds off the whole stack.

Readiness is measured rather than taken on trust. clockdiff runs each service's
own `healthcheck.test` from the moment its container starts, so it knows when
the service became ready independently of when the daemon got round to saying
so. The difference between those two moments is the dead time. Services with
no healthcheck are measured by watching their own `/proc/net/tcp` for a
listener on a port they declare, which is why `api` has a figure at all.

## Reading the report

On a terminal, `clockdiff report` opens an interactive view. Piped, or with
`--stdio`, it prints the text report above instead.

![clockdiff report on the storefront test fixture, with postgres selected and its bars explained in the inspector](docs/images/report-storefront.png)

Each service is a lane on a timeline. A bar wide enough to hold it is
labelled with its kind and duration, such as `dead 4.9s`. Below the timeline,
a table ranks the services by when each was ready to the services waiting on
it, so the one holding up the stack is the first row even when the time was
spent in something it waited on. Selecting a service lists its bars in words,
then its `depends_on` edges, the one actually holding it first, and the
services it held up.

The screenshot is the `storefront` stack from the test fixtures, chosen
because it has a service in every state.

| colour | kind | what it means |
|---|---|---|
| dark grey, at a lane's start | `create` | created, with nothing holding it: Docker's own start latency |
| dark blue | `wait` | held by `depends_on` until what it waits on met its condition |
| grey-blue | `boot` | starting up, until its healthcheck passed or its port accepted |
| orange | `dead` | ready, but Docker had not run its next healthcheck yet; `start_period` with a short `start_interval` recovers this |
| shaded red | `probing` | healthchecked and never passed, so no time here was recoverable |
| green | `ran` | running, with nothing further to measure |
| dark grey, at a lane's end | `done` | ran and exited cleanly |
| red | `crashed` | ran and exited non-zero |

| key | does |
|---|---|
| `↑` `↓` | select a service |
| `+` `-`, mouse wheel | zoom in and out around the selected service or the pointer |
| `←` `→` | move earlier or later |
| `0` | show the whole run again |
| `r` `o` `d` | rank by ready at, own time, or dead time |
| `q` | quit |

## Finding it without running it

One defect is visible statically: a `start_interval` Docker will ignore.

`start_interval` (Docker Engine 25.0) probes a container rapidly while it
boots, but only inside its start period. Set it without `start_period` and
there is no window for it to apply in, so probing falls back to the full
`interval` and nothing changes, in a file that reads as though it were tuned.
13 of the 17 services setting the key across those 254 projects set it this
way.

```console
$ cat tuned.yml
services:
  postgres:
    image: postgres:16
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U app"]
      interval: 5s
      start_period: 0s
      start_interval: 250ms

  cache:
    image: redis:7
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 5s
      start_interval: 250ms

$ clockdiff check -f tuned.yml
tuned.yml

  cache      start_interval: 250ms has no effect
             start_period is absent, so probes never enter the tight interval.

  postgres   start_interval: 250ms has no effect
             start_period is 0s, so probes never enter the tight interval.

2 inert start_intervals found

2 services, 2 with a healthcheck. Whether those probe intervals waste time is not
statically decidable — it needs a measured run.
```

Findings exit 1, so `check` can gate a pre-commit hook.

## Recording

`clockdiff record` runs `docker compose up -d` and always writes the run to a
file, `clockdiff.json` unless `-o` names another. A run costs whatever the
stack takes to settle and its timings are not reproducible, so it is kept
rather than printed and lost. The file already there moves to
`clockdiff.json.old`, which keeps the run before a change to compare against:

```sh
clockdiff record                         # writes clockdiff.json
clockdiff report                         # reads it
clockdiff report clockdiff.json.old      # the run before
clockdiff record -o tmp/clockdiff.json   # somewhere your repository ignores
```

| option | does |
|---|---|
| `-o`, `--output PATH` | where to write the run; default `clockdiff.json` |
| `--timeout DURATION` | give up if the stack has not settled, as a Go duration; default `2m` |
| `-p`, `--project-name NAME` | the compose project name; default the name compose gives it |

`record` does not build images: run `docker compose build` first when the code
behind them has changed. Compose leaves a running container alone, so a
service already up when `record` starts goes unmeasured. Bring the stack down
between recordings.

A run that fails part-way, such as a service compose cannot start, is still
written with everything measured up to the failure, and `record` exits 2. A
run interrupted with Ctrl-C writes nothing and leaves the previous file as it
was. A directory that cannot be written fails before any container starts.

Timestamps are absolute and unrounded, and no derived duration is stored. Dead
time, boot time and how long a dependent was held are all differences between
recorded moments, so a reader computing them cannot disagree with the writer.
The file carries a `version`, because the point of writing runs down is that
whatever reads them can be replaced without touching what produces them.

## Comparing runs

`clockdiff diff` compares two recordings service by service. With no files it
compares the run `record` moved aside with the latest, as `perf diff` compares
`perf.data.old` with `perf.data`. This is precogly before and after giving
`db`'s healthcheck a `start_period` and a 250ms `start_interval`:

```console
$ clockdiff diff
before  clockdiff.json.old  (precogly, 2026-11-29 14:24:12)
after   clockdiff.json  (precogly, 2026-11-29 14:25:21)

                  before  after  change
dead
  db               4.85s   70ms  -4.78s  -98.5%
ready at
  backend         13.68s  8.76s  -4.92s  -36.0%
  db               5.43s  630ms   -4.8s  -88.5%
  frontend         6.52s  1.57s  -4.95s  -75.9%
own
  backend          7.68s   7.8s  +110ms   +1.5%
  db               5.04s  270ms  -4.77s  -94.7%
  frontend         390ms  440ms   +50ms  +12.6%
blocked
  backend          5.78s  750ms  -5.03s  -86.9%
  frontend         5.86s  870ms  -4.99s  -85.2%
  lmstudio-proxy   5.78s  750ms  -5.03s  -87.1%
stack settled     13.68s  8.76s  -4.92s  -36.0%
```

A service whose outcome changed, such as `healthy → crashed`, is listed above
the tables. A service missing from one run shows `—` on that side, not a
change from zero. Each side is a single run, so `diff` prints every change as
measured rather than judging which are noise.

## Naming the files

`check` and `record` take compose files three ways:

```sh
clockdiff check                              # discover, as compose does
clockdiff check compose.yml                  # a path
clockdiff check -f base.yml -f override.yml  # explicit, in merge order
```

With nothing named, discovery searches the working directory and then upward,
picking the first recognised filename plus its `docker-compose.override.yml`
if one sits beside it, which is what `docker compose` itself loads. Naming a
single file suppresses that override, so `-f base.yml` measures a
configuration nobody runs. That is the reason to prefer the bare form inside a
project.

Paths and `-f` cannot be combined, because the two would have to be ordered
against each other and merge order decides which file wins.

## Development

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest
```

Tests that start containers skip when no Docker daemon answers. The corpus
tests read 254 real compose files kept outside this repository and skip when
the corpus is absent; `CLOCKDIFF_CORPUS` gives its location.

## License

[MIT](LICENSE)
