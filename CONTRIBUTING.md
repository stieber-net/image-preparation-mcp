# Contributing

Thanks for your interest in improving image-preparation-mcp. Bug reports,
feature ideas and pull requests are welcome. By participating you agree to
the [Code of Conduct](CODE_OF_CONDUCT.md).

## Before you start

- Search the [issues](https://github.com/stieber-net/image-preparation-mcp/issues)
  first. For larger changes, open an issue to discuss the approach before
  writing code.
- Report security problems privately as described in [SECURITY.md](SECURITY.md).
- Never attach private photos or images whose license you do not hold. Small
  generated test images are enough for most reports.

## Development setup

Install [uv](https://docs.astral.sh/uv/), then:

```sh
git clone https://github.com/stieber-net/image-preparation-mcp
cd image-preparation-mcp
uv sync
```

Run the checks that CI runs:

```sh
uv run python -m unittest discover -s tests
uv run ruff check
uv run ruff format --check
uv run pyright
```

Tests with a real Canon CR2 file run only if `IMAGE_PREPARATION_TEST_CR2`
points to such a file.

To try your changes in an MCP client, point the client to your checkout:

```sh
uv run --directory /path/to/image-preparation-mcp image-preparation-mcp --allow /path/to/test/project
```

## Pull requests

- Keep each pull request focused on one change and add tests for new behavior.
- Update `README.md`, the agent skill
  (`src/image_preparation_mcp/skill/SKILL.md`) and the server instructions when
  tools or their behavior change.
- Add an entry under `[Unreleased]` in `CHANGELOG.md`.
- If you change the sidecar models, regenerate `schema/sidecar-v1.json` from
  `uv run image-preparation-mcp schema` as UTF-8 with LF line endings; a test
  fails while it is outdated. Version 1 may only gain optional fields; anything
  else needs a new schema version and a migration path for existing sidecars.

## Releases

Maintainers release by updating the version in `pyproject.toml` and
`server.json`, moving the changelog entries to a new version section and
pushing a tag `vX.Y.Z`. The release workflow publishes to PyPI and the MCP
Registry.
