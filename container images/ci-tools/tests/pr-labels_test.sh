#!/usr/bin/env bash
# Tests lib/pr-labels.sh: the labels ci-pr-labels prints, without characters
# no label name needs, and none (with a line saying so) when it fails.
set -eu
cd "$(dirname "$0")/.."
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
fail() { echo "pr-labels_test.sh: $1" >&2; exit 1; }
# shellcheck disable=SC2016 # the fake's own variables
printf '#!/bin/sh\n[ "$1 $2" = "o/n 12" ] || exit 2\nprintf "%%s\\n" "$LABELS"\nexit "$STATUS"\n' >"$dir/ci-pr-labels"
chmod +x "$dir/ci-pr-labels"
run() { LABELS="$1" STATUS="$2" PATH="$dir:$PATH" CI_REPO=o/n CI_PULL_REQUEST=12 sh lib/pr-labels.sh 2>"$dir/err"; }

got=$(run "area:ops,test-removal-approved" 0)
[ "$got" = "area:ops,test-removal-approved" ] || fail "got '$got'"
# shellcheck disable=SC2016 # not to be expanded
got=$(run 'a$(id)"b' 0)
[ "$got" = "aidb" ] || fail "unsafe characters kept: '$got'"
got=$(run "test-removal-approved" 1) || fail "an unreadable label list failed the run"
[ -z "$got" ] || fail "labels from a failed read: '$got'"
grep -q "could not be read" "$dir/err" || fail "a failed read says nothing"
echo "pr-labels_test.sh: ok"
