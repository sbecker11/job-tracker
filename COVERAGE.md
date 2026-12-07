# Coverage policy (job-tracker)

**Floor, enforced: every source file has at least 85% of its lines covered by
the test suite.** That means three folders:

- `src/job_tracker/` (the Python package)
- `scripts/*.py` (entry points, one-off and maintenance scripts)
- `pending-actions-ui/src/` (the Pending Actions page, TypeScript and React)

Target, reported but not enforced: 90% per file. Branch coverage is measured
and shown; for Python only the combined total is gated (see below), for the
page it is not gated.

## The gates

The two Python gates run in `./scripts/coverage.sh` and in CI
(`.github/workflows/tests.yml`). The page gate runs in `npm test` and
`npm run coverage` (in `pending-actions-ui/`); CI does not run the page tests.

| Gate | What fails it | Where it is set |
|---|---|---|
| Python, per file, 85% of lines | Any measured file below 85%, including a new file with no tests | `scripts/check_per_file_coverage.py --fail-under 85` |
| Python, whole source, 80% combined (lines + branches) | The total dropping below 80% | `fail_under` in `pyproject.toml` `[tool.coverage.report]` |
| Page, per file, 85% of lines | Any file under `pending-actions-ui/src` below 85%, including a new file with no tests | `thresholds: { perFile: true, lines: 85 }` in `pending-actions-ui/vitest.config.ts` |

The number 85 is written in four places: `scripts/coverage.sh`, the CI
workflow, `pending-actions-ui/vitest.config.ts`, and `PER_FILE_FLOOR` in
`scripts/render_coverage_report.py` (the report page colours a file green from
that number up). `tests/test_coverage_gate_config.py` fails if they disagree.

## How to run

```bash
./scripts/coverage.sh                                  # tests + both gates; non-zero exit if either fails
./scripts/check_per_file_coverage.py                   # report only, against the last coverage.json
./scripts/check_per_file_coverage.py --fail-under 85   # the gate on its own
cd pending-actions-ui && npm test                      # page tests + the page's per-file gate
cd pending-actions-ui && npm run coverage              # Python suite + page tests, then rewrites the coverage report page
```

The report page (`http://127.0.0.1:3174/coverage-report.html`) has one section
for the package, one for `scripts/`, and one for the page's own tests.

## Measured source

Set once, in `[tool.coverage.run] source` in `pyproject.toml`:
`["job_tracker", "scripts"]`. The runners pass a bare `--cov` so that list is
used; a `--cov=<name>` on the command line would replace it. `scripts` is a
folder name relative to the repo root, so run from there.

A file in `scripts/` that no test imports is reported at 0% and fails the
per-file gate. A thin wrapper (`from job_tracker.cli.x import main`) is covered
automatically by `tests/test_script_wrappers.py`.

Not measured: shell scripts.

## The page (`pending-actions-ui/src`)

Vitest measures every `.ts` and `.tsx` file under `src` (`coverage.include` in
`vitest.config.ts`). Left out, and why:

| Pattern | Why |
|---|---|
| `src/**/*.test.{ts,tsx}` | The tests themselves |
| `src/**/*.d.ts` | Type declarations, no code |
| `src/testing/**` | Test fixtures and helpers (see below) |
| `src/main.tsx` | Only mounts `<App />` into `#root` |

Do not add a source file to that list to reach the number. A file with no
tests is reported at 0% and fails `npm test`.

How the page tests are written:

- Tests sit next to the file they cover (`Foo.tsx` and `Foo.test.tsx`), run on
  `happy-dom` with React's own `act`. There is no component testing library.
- `src/testing/dom.tsx` has the shared helpers (`mount`, `click`, `type`,
  `choose`, `button`, `jsonResponse`, `setPageUrl`). `src/testing/fixtures.ts`
  has made-up leads. Use made-up names, companies and message text only.
- `fetch` is always faked with `vi.stubGlobal`. No test calls the local API on
  port 3175 or the dev server on 3174.
- happy-dom has no layout, so the real list virtualizer renders no rows. A test
  for a virtualized list starts with
  `vi.mock('@tanstack/react-virtual', async () => await import('../testing/virtual'))`.
- happy-dom starts on `localhost`, which the page reads as "this browser is on
  the server Mac". Call `setPageUrl(OFFICE_URL)` in `beforeEach` for the links
  another machine gets, and `setPageUrl(SERVER_URL)` for the server ones.
- A test should assert what the reader sees or which request or helper link is
  sent. Rendering a component without checking anything does not count.

## What tests may not touch

`tests/conftest.py` applies these to every test:

- **Home folder.** `HOME` points at an empty temporary folder before
  `job_tracker` is imported, so defaults worked out from `Path.home()`
  (`~/Desktop/Resumes/2026`, `~/CLAUDE.md`, ...) never reach real files.
- **Network.** A socket connection to anything but the local machine raises.
- **Gmail credentials.** The credential and token paths point at files that do
  not exist.

So a test for a script that moves folders or talks to a service has to give it
a `tmp_path` root and a fake. Do not work around these guards.

## Omit allowlist

Only what cannot reasonably run under test is left out:

| Pattern | Why |
|---|---|
| `*/__main__.py` | Entry wrappers; CLIs are tested via `main(argv=...)` |
| `if __name__ == "__main__":` blocks | Excluded by `exclude_lines` in `pyproject.toml` |
| Lines marked `# pragma: no cover` | Three uses, all `except ImportError` for an optional library: `htmltext.py`, `ats/jd_resolver.py`, `email/gmail_reader.py`. None in `scripts/` |

Do **not** omit CLIs, network clients, one-off scripts or helpers to reach the
number. Use a fake instead. A script that is no longer needed should be deleted
rather than excluded.

## Colour bands (terminal output)

- Green: 90% and above
- Yellow: 70% and above
- Red: below 70%
