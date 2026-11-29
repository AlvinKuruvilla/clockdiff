# clockdiff

clockdiff is a profiler for `docker compose up`. It finds the seconds a stack
spends waiting on health probes that would already have passed.

Docker fires a container's first health probe one full `interval` after it
starts. A postgres ready in 780ms behind `interval: 5s` is declared unhealthy
for the rest of those five seconds, and everything gated on
`condition: service_healthy` waits it out. Across 254 real compose projects the
median gated service loses 6.6s this way.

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
so — the difference between those two is the number. Services with no
healthcheck are measured by watching their own `/proc/net/tcp` for a listener
on a port they declare, which is why `api` has a figure at all.

## Finding it without running it

One defect is visible statically: a `start_interval` Docker will ignore.

`start_interval` (Docker Engine 25.0) probes a container rapidly while it
boots, but only inside its start period. Set it without `start_period` and
there is no window for it to apply in, so probing falls back to the full
`interval` and nothing changes — in a file that reads as though it were tuned.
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

## Installing

```sh
uv tool install git+https://github.com/AlvinKuruvilla/clockdiff
```

clockdiff reads compose files through `docker compose config`, so it needs the
Docker CLI with the compose plugin on `PATH`.

## Recording and reporting

`clockdiff record` starts the stack and always writes the run to a file,
`clockdiff.json` unless `-o` names another. A run costs whatever the stack
takes to settle and its timings are not reproducible, so it is kept rather
than printed and lost. The file already there moves to `clockdiff.json.old`,
which keeps the run before a change to compare against. `clockdiff report`
reads the file back, `clockdiff.json` unless given another:

```sh
clockdiff record                  # writes clockdiff.json
clockdiff report                  # reads it
clockdiff report clockdiff.json.old
```

On a terminal, `report` opens an interactive view. Each service is a lane on a
timeline, coloured by what it was doing: waiting on a dependency, booting,
dead (its probe had passed and Docker had not yet noticed), probing and never
passing, running. Below it, a table ranks the services by when each was ready
to the services waiting on it, so the one holding up the stack is the first
row even when the time was spent in something it waited on. A bar wide enough
to hold it is labelled with its kind and duration, such as `dead 4.77s`.
Selecting a service lists its bars in words, each with what that colour means,
then its `depends_on` edges, the one actually holding it first, and the
services it held up.

| key | does |
|---|---|
| `↑` `↓` | select a service |
| `+` `-`, mouse wheel | zoom in and out around the selected service or the pointer |
| `←` `→` | move earlier or later |
| `0` | show the whole run again |
| `r` `o` `d` | rank by ready at, own time, or dead time |
| `q` | quit |

Piped, or with `--stdio`, `report` prints the text report instead.

A run that fails part-way, such as a service compose cannot start, is still
written with everything measured up to the failure. A run interrupted with
Ctrl-C writes nothing and leaves the previous file as it was. A directory that
cannot be written fails before any container starts.

Compose leaves a running container alone, so a service already up when
`record` starts goes unmeasured. Bring the stack down between recordings.

Timestamps are absolute and unrounded, and no derived duration is stored —
dead time, boot time and how long a dependent was held are all differences
between recorded moments, so a reader computing them cannot disagree with the
writer. The file carries a `version`, because the point of writing runs down
is that whatever reads them can be replaced without touching what produces
them.

## Naming the files

`check` and `record` take compose files three ways:

```sh
clockdiff check                              # discover, as compose does
clockdiff check compose.yml                  # a path
clockdiff check -f base.yml -f override.yml  # explicit, in merge order
```

With nothing named, discovery searches the working directory and then upward,
picking the first recognised filename plus its `docker-compose.override.yml`
if one sits beside it — which is what `docker compose` itself loads. Naming a
single file **suppresses that override**, so `-f base.yml` measures a
configuration nobody runs. That is the reason to prefer the bare form inside a
project.

Paths and `-f` cannot be combined, because the two would have to be ordered
against each other and merge order decides which file wins.

`record` needs a running daemon and starts your stack. `check` needs only the
Docker CLI, and `report` needs neither.
