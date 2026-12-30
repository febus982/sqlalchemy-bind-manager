.PHONY: dev-dependencies update-dependencies test docs fix check typing lint format ci-test ci-coverage

#########################
###### dev commands #####
#########################
# Installs the versions in uv.lock. Fails if uv.lock doesn't match pyproject.toml.
dev-dependencies:
	uv sync --all-groups --locked

# Upgrades uv.lock to the latest allowed versions, and installs them
update-dependencies:
	uv lock --upgrade
	uv sync --all-groups --locked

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
