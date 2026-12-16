#!/usr/bin/env bash

# uv doesn't yet support reading dynamic version: https://github.com/astral-sh/uv/issues/14137
#VERSION=$(uv version --short)
VERSION=$(uv run scripts/version_from_git.py)

# Each pre-release has its own documentation (1.0.0a1), final releases share one per minor (1.0)
if [[ $VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+(a|b|rc)[0-9]+$ ]]; then
  echo "$VERSION"
else
  SEMVER=( ${VERSION//./ } )
  echo "${SEMVER[0]}.${SEMVER[1]}"
fi
