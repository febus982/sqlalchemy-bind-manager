.PHONY: dev-dependencies update-dependencies test docs fix check typing lint format ci-test ci-coverage

#########################
###### dev commands #####
#########################
# Installs the latest runtime dependencies pyproject.toml allows, as users get them,
# and the development tools at the versions in uv.lock, so that their releases
# don't break the tests. Fails if uv.lock doesn't match pyproject.toml.
dev-dependencies:
	uv lock --check
	uv export --quiet --frozen --no-default-groups --all-extras --no-emit-project --no-hashes --no-annotate --no-header \
		| sed -E 's/^([A-Za-z0-9._-]+).*/--upgrade-package \1/' \
		| xargs uv lock
	uv sync --all-groups --all-extras --locked

# Upgrades everything in uv.lock, development tools included
update-dependencies:
	uv lock --upgrade
	uv sync --all-groups --all-extras --locked

test:
	uv run pytest -n auto --cov

docs:
	uv run mkdocs serve

fix:
	uv run ruff format .
	uv run ruff check . --fix
	uv run ruff format .

check:
	uv run tox

typing:
	uv run tox -e typing

lint:
	uv run tox -e lint

format:
	uv run tox -e format


#########################
###### CI commands ######
#########################
ci-test:
	uv run pytest

ci-coverage:
	uv run pytest --cov
