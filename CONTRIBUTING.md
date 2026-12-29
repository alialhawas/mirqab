# Development

```bash
uv sync
uv run pytest -q                  # unit tests
uv run pytest -q -m integration   # starts postgres:17-alpine in Docker (pipeline, read-only check, staging trial)
uv run pytest -q -m integration -k hypopg   # builds tests/docker/hypopg (postgres:17 + hypopg) and runs its test
uv run ruff check
uv run python tests/client_fixtures.py   # rewrite clients/fixtures/*.json after a deliberate change to the document
```

A unit test fails when `clients/fixtures/*.json` no longer matches what the code produces, and another validates the
documents against `docs/review.schema.json`.

The floors in `pyproject.toml` are the lowest supported versions, and CI runs the unit tests with them. Raise one when
the code starts to need a newer version, and check with:

```bash
uv run --isolated --python 3.11 --resolution lowest-direct pytest -q
```

`.github/workflows/publish.yml` runs on every pull request to `dev`, every push to `dev` and every `v*` tag:

| Job | Runs |
|---|---|
| `verify` | secret scan, lockfile check, lint, unit tests, package build |
| `integration` | the integration tests, in Docker |
| `lowest` | the unit tests with the lowest supported version of each dependency |
| `clients` | the .NET tests (`dotnet test`) and the Java tests (`./mvnw test`) |

Releases are described in [PUBLISHING.md](PUBLISHING.md).
