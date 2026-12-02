#!/bin/sh
set -eu

if ! commit=$(git rev-parse --verify HEAD); then
  echo "A Git repository with at least one commit is required to tag images." >&2
  exit 1
fi

if [ -n "$(git status --porcelain --untracked-files=normal -- src/catalog src/orders src/frontend)" ]; then
  echo "Commit changes in the service source directories before building images." >&2
  exit 1
fi

azd env set IMAGE_TAG "$commit"
echo "Image tag: $commit"