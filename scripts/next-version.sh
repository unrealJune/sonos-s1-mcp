#!/usr/bin/env bash
# Decide the next release version from commits since the last vX.Y.Z tag.
#
#   feat: ...                      -> minor
#   type!: ... / BREAKING CHANGE   -> major (minor while still 0.x)
#   anything else (fix:, Bump ...) -> patch
#
# No release when nothing shippable changed: commits that only touch CI,
# docs, or scripts don't produce a new image or chart.
#
# Prints `version=X.Y.Z` and `release=true|false` (GITHUB_OUTPUT format).
set -euo pipefail

last=$(git describe --tags --abbrev=0 --match 'v[0-9]*.[0-9]*.[0-9]*' 2>/dev/null || true)
if [[ -z "$last" ]]; then
  echo "version=0.1.0"
  echo "release=true"
  exit 0
fi

shippable=$(git diff --name-only "$last"..HEAD \
  | grep -vE '^(\.github/|scripts/|README\.md$|LICENSE$|\.gitignore$|\.env\.example$)' || true)
if [[ -z "$shippable" ]]; then
  echo "version=${last#v}"
  echo "release=false"
  exit 0
fi

IFS=. read -r major minor patch <<<"${last#v}"
log=$(git log --format='%s%n%b' "$last"..HEAD)
if grep -qE '^[a-z]+(\([^)]*\))?!:|^BREAKING[ -]CHANGE' <<<"$log"; then
  if (( major == 0 )); then minor=$((minor + 1)); patch=0
  else major=$((major + 1)); minor=0; patch=0; fi
elif grep -qE '^feat(\([^)]*\))?:' <<<"$log"; then
  minor=$((minor + 1)); patch=0
else
  patch=$((patch + 1))
fi
echo "version=${major}.${minor}.${patch}"
echo "release=true"
