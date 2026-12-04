#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || $1 != --require || ! $2 =~ ^[0-9a-fA-F]{40}$ ]]; then
  echo 'usage: main-tip.sh --require <40-character commit SHA>' >&2
  exit 2
fi

if ! main_tip=$(gh api repos/iyilang/infra/git/ref/heads/main --jq '.object.sha'); then
  echo 'Cannot read the current main ref; refusing to continue.' >&2
  exit 1
fi
if [[ ! $main_tip =~ ^[0-9a-fA-F]{40}$ ]]; then
  echo 'The current main ref did not return a valid commit SHA.' >&2
  exit 1
fi
expected=$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]')
actual=$(printf '%s' "$main_tip" | tr '[:upper:]' '[:lower:]')
if [[ $actual != "$expected" ]]; then
  echo "Refusing stale main revision $expected; current main is $actual." >&2
  exit 1
fi
