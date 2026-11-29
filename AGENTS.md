# AGENTS.md

clockdiff profiles `docker compose up`. It was written in Go and ported to
Python; the Go version and its React viewer were deleted once the port
reproduced their measurements on precogly. They can still be read at commit
`098b7d6` (`git show 098b7d6:internal/runtime/events.go`), which is what the
comments that say "copied from the Go version" refer to.

## Layout

| path | what |
|---|---|
| `src/clockdiff/` | the package |
| `tests/` | pytest; `tests/fixtures/run_go_*.json` were written by the Go version |
| `.github/workflows/ci.yml` | CI, owned by the copier template |

## Validating a change

Matching `ci.yml`:

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest
```

Tests that bring up containers skip when no Docker daemon answers. Locally,
start one before trusting a change to `engine`, `observe` or `main`.

## The corpus

254 real compose files from the population scan, kept outside this repository
at `~/Dev/oss/precogly/tmp/clockdiff/corpus`. Override the location with
`CLOCKDIFF_CORPUS`. Tests that need it skip when it is absent, so CI never runs
them; run them locally before trusting a change to compose loading or `check`.

It has a known answer: 17 services set `start_interval`, 13 of them inertly,
all 13 in one project. `Rahona-Hosting__secrets.yml` fails to load, and
`docker compose` rejects it too.

## Rules

1. **What is the contract between measuring and viewing?** `run.json`,
   `version: 1`. Run files the Go version wrote must keep loading through
   `runfile.loads`, and the fixtures from it pin that. Outcome names
   (`healthy`, `accepting`, `no-readiness`, ...) are part of the format.
2. **Which clock?** The host clock, at the moment each observation arrives.
   Daemon timestamps are not used. On Docker Desktop the VM clock drifts from
   the host's, so mixing the two corrupts every subtraction.
3. **Are durations stored?** No. `run.json` holds absolute, unrounded moments;
   every duration is computed by the reader.
4. **How are compose files loaded?** By running
   `docker compose config --format json` and validating the fields clockdiff
   reads into pydantic models. No Python library loads compose files the way
   compose does: `compose-go` has no Python port, `python-on-whales` wraps the
   same command and drops `healthcheck`, and `compose-spec` parses one file
   with no merge, interpolation or profiles. Porting `compose-go` would mean
   17.1k lines of Go (measured 2026-11) that took more than 50 commits in the
   preceding six months. The command needs the Docker CLI installed but not a
   running daemon.
5. **How is the Engine reached?** Through `docker` (docker-py), for the event
   stream, exec probes and inspect. `docker compose up -d` itself runs as a
   subprocess.

## Behaviour that looks wrong and is not

- Naming a single compose file (`-f base.yml`) suppresses the
  `docker-compose.override.yml` that bare discovery would load. Compose does
  the same.
- `check` exits 1 when it reports a finding, such as an inert
  `start_interval`, so it can gate a pre-commit hook. Load errors, bad usage
  and a failed `record` exit 2.
- `record` prints a two-line summary, not the report. The run file is the one
  place a run is read from, so `report` renders it the same whether the run
  is a minute or a month old.
- `start_interval` without a nonzero `start_period` has no effect: probing
  only uses the tight interval inside the start period.
- `observe` passes no `since` to the event stream but still drops events for
  containers it never saw created or started. The filter is for recreation,
  not replay: see the module docstring.

## Commits

Scoped commits, `<scope>: <description>`, with the module as the scope
(`engine`, `observe`, `runfile`, `report`, `main`, `compose`, ...), `ci`,
`docs`, or `treewide`. Take the vocabulary from `git log --oneline`.
