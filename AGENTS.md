# AGENTS.md

clockdiff is being ported from Go to Python on the `python-port` branch. Until
the Python version reproduces the Go version's measurements on a real stack,
both trees live side by side and both run CI.

## Layout

| path | what | fate |
|---|---|---|
| `main.go`, `view.go`, `internal/{compose,report,runtime}` | the Go implementation | deleted once the port matches it |
| `viewer/` | React viewer; `viewer/dist` is committed because `view.go` embeds it with `//go:embed` | deleted with the Go tree; replaced by a Textual TUI |
| `src/clockdiff/`, `tests/` | the Python port | |
| `.github/workflows/go.yml` | Go and viewer CI | deleted with the Go tree |
| `.github/workflows/ci.yml` | Python CI, owned by the copier template | |

## Validating a change

Python, matching `ci.yml`:

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest
```

Go and viewer, matching `go.yml`:

```sh
just ci
```

A change to `viewer/src` needs `just viewer-build` and the rebuilt
`viewer/dist` committed with it, or CI fails on a stale bundle.

## The corpus

254 real compose files from the population scan, kept outside this repository
at `~/Dev/oss/precogly/tmp/clockdiff/corpus`. Override the location with
`CLOCKDIFF_CORPUS`. Tests that need it skip when it is absent, so CI never runs
them; run them locally before trusting a change to compose loading or `check`.

It has a known answer: 17 services set `start_interval`, 13 of them inertly,
all 13 in one project. `Rahona-Hosting__secrets.yml` fails to load, and
`docker compose` rejects it too.

## Rules for the port

1. **What is the contract between the measurer and the viewer?** `run.json`,
   `version: 1`. The Python writer must produce files the Go viewer reads and
   the Textual viewer must read files the Go writer produced. Outcome names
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
   stream, exec probes and inspect. The Go version used the moby client for the
   same calls.
6. **What is the spec?** The Go tests. Translate a Go test to pytest before
   porting the code it covers.

## Behaviour that looks wrong and is not

- Naming a single compose file (`-f base.yml`) suppresses the
  `docker-compose.override.yml` that bare discovery would load. Compose does
  the same.
- `check` exits 1 when it reports a finding, such as an inert
  `start_interval`, so it can gate a pre-commit hook. Load errors and bad usage
  exit 2.
- `start_interval` without a nonzero `start_period` has no effect: probing
  only uses the tight interval inside the start period.

## Commits

Scoped commits, `<scope>: <description>`, with scopes taken from
`git log --oneline` (`runtime`, `report`, `compose`, `viewer`, `ci`, `docs`,
`python`).
