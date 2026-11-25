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

Releases are described in [PUBLISHING.md](PUBLISHING.md).
