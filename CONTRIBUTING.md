# Contributing

Thanks for your interest in improving cox_automotive_mcp.

## Development setup

```bash
git clone https://github.com/sanjibani/cox_automotive_mcp
cd cox_automotive_mcp
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pre-commit install         # (optional) install git hooks
```

## Running tests

```bash
pytest                     # run all unit tests
pytest --cov=cox_automotive_mcp --cov-report=term-missing   # with coverage
```

Tests use `respx` to mock httpx and `hypothesis` for property-based tests. No live
API calls happen in the default test suite.

## Linting & typing

```bash
ruff format src tests      # auto-format
ruff check src tests       # lint
mypy src                   # strict type check
```

The CI pipeline runs all three on Python 3.10–3.13 across ubuntu/macos/windows.

## Adding a new MCP tool

1. Add the API method to `client.py` (one resource group at a time).
2. Add the `@mcp.tool()` wrapper to `server.py` with a rich docstring
   (what / when / example).
3. Add at least one test in `tests/test_smoke.py` covering happy path + error path.
4. Update `README.md` Tools table.
5. Bump `__version__` in `src/cox_automotive_mcp/__init__.py`.
6. Add a CHANGELOG entry under `[Unreleased]`.

## Pull request process

1. Fork the repo, create a feature branch.
2. Make your changes + tests. Run `ruff format`, `ruff check`, `mypy src`, `pytest`.
3. Push and open a PR using the PR template.
4. CI must pass (lint + matrix of Python versions × OS).

## Release process

1. Update `CHANGELOG.md` — move entries from `[Unreleased]` to a new `[X.Y.Z]` section.
2. Bump `__version__` in `src/cox_automotive_mcp/__init__.py`.
3. Commit + tag: `git tag vX.Y.Z && git push --tags`.
4. GitHub Actions `publish.yml` builds the wheel/sdist and uploads to PyPI.
