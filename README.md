# eachextra

[![test](https://github.com/Krishna-V-Gowda/eachextra/actions/workflows/test.yml/badge.svg)](https://github.com/Krishna-V-Gowda/eachextra/actions/workflows/test.yml)

Your project has 10 extras. That is 1,024 ways to install it. Does your `pylock.toml` work for all of them?

```console
$ eachextra
FAIL  extra http2
        httpx[http2] needs h2<5,>=3, but the lock leaves it out

BROKEN: at least one combination does not work (6 features, 64 combinations, 7 checks)
```

pip and uv will usually install such a lock without complaint, because a lock does not record which extras of a package were wanted. Testing with every extra switched on can hide the fault too: another extra may bring the missing package in.

## Use

```console
pip install git+https://github.com/Krishna-V-Gowda/eachextra
eachextra                 # reads pylock.toml and pyproject.toml here
eachextra path/pylock.toml --project path/pyproject.toml --json
```

Nothing is installed and no package code is run. For files on PyPI only the small metadata file is fetched.

### Try it

`examples/tqdm` holds a real lock and a copy in which one marker forgot that `tqdm[discord]` needs `requests`. With every extra on, `telegram` brings `requests` in and hides the mistake. Both need Python 3.13.

```console
$ eachextra examples/tqdm/pylock.broken.toml --project examples/tqdm/pyproject.toml
FAIL  extra discord
        tqdm[discord] needs requests, but the lock leaves it out

BROKEN: at least one combination does not work (5 features, 32 combinations, 6 checks)
```

| Exit status | Meaning |
|---|---|
| 0 | every combination works |
| 1 | at least one is broken |
| 2 | no fault found, but not everything could be checked |
| 3 | cannot run, for example because a file is not valid |

## In GitHub Actions

```yaml
strategy:
  matrix:
    os: [ubuntu-latest, macos-latest, windows-latest]
runs-on: ${{ matrix.os }}
steps:
  - uses: actions/checkout@v4
  - uses: actions/setup-python@v5
    with: { python-version: "3.13" }
  - run: pip install git+https://github.com/Krishna-V-Gowda/eachextra
  - run: eachextra
```

A result holds for the Python version and platform that ran it, so run it on each one you support.

## Why a few checks are enough

If every marker is an "or" of features and no package is listed twice, two working combinations stay working when joined. So no features and each feature alone decide all of them. That rule has a machine-checked proof, not published yet. The proof is about the rule; this program is tested, not proved. `eachextra` tests the condition first. If a package is listed twice it also checks pairs. If a marker says `not in` or needs two features at once, a clean result is reported as *not settled*, never as OK.

## Limits

- It checks that requirements are met. It does not test that the code runs.
- Source distributions, direct links and version control entries are reported as not settled.
- For PyPI files it trusts PyPI's index to match a file's hash with its metadata.
- Conflicting features that a project locks together are not understood yet; a clean result there is *not settled*.

## Credit

Created by Krishna V. Gowda. Apache-2.0. If you use it in research, please cite it (see `CITATION.cff`); if you redistribute it, keep the `NOTICE` file.
