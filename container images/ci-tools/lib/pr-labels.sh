#!/bin/sh
# Prints the labels of pull request $CI_PULL_REQUEST of $CI_REPO,
# comma-separated and only with label-name characters, for ci-stages. When
# they can't be read it says so and prints none: a label only ever relaxes a
# check (the test guard's approval) or adds stages (ci:full), so the run goes
# on with the stricter rules, and /retest reads them again.
set -u
labels=$(ci-pr-labels "$CI_REPO" "$CI_PULL_REQUEST") || {
	echo "ci-stages: the labels of pull request $CI_PULL_REQUEST could not be read; the run continues as if it had none" >&2
	labels=""
}
printf '%s' "$labels" | tr -cd 'A-Za-z0-9,._:/ -'
