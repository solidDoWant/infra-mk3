#!/usr/bin/env bash
# Tests lib/tekton-step.sh's exit status when stages failed: a push run exits 3,
# which keeps the cache promoter off its disk, when it can't show that
# ci-cleanup passed. Fake git and docker; the fake ci-stages writes $RESULT.
set -eu
cd "$(dirname "$0")/.."
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
mkdir "$dir/bin"
printf '#!/bin/sh\nexit 0\n' >"$dir/bin/git"
cat >"$dir/bin/docker" <<'SH'
#!/bin/sh
[ -z "$RESULT" ] || printf '%s' "$RESULT" >"$WS/ci/stages.json"
exit 1
SH
chmod +x "$dir/bin/git" "$dir/bin/docker"

# expect <status> <event> <stages result> <case>
expect() {
	rm -rf "$dir/ws"
	mkdir -p "$dir/ws"
	status=0
	RESULT="$3" WS="$dir/ws" PATH="$dir/bin:$PATH" CI_TOOLS_IMAGE=i REPO_URL=u REVISION=r CI_REPO=o/n \
		DOCKER_TASK_OUTPUT="$dir/ws/output" sh lib/tekton-step.sh "$2" >"$dir/out.log" 2>&1 || status=$?
	[ "$status" = "$1" ] || { echo "tekton-step_test.sh: $4: exit $status, not $1" >&2; cat "$dir/out.log" >&2; exit 1; }
}
big=$(printf '%2000s' '' | tr ' ' x)
passed='{"name":"cleanup","result":"passed","seconds":1}'
failed='{"name":"cleanup","result":"failed","report":""}'

expect 0 push "[$failed]" "a result that fits"
expect 1 push "[{\"name\":\"$big\"},$passed]" "too big, cleanup passed"
expect 3 push "[{\"name\":\"$big\"},$failed]" "too big, cleanup failed"
expect 3 push "[{\"name\":\"$big\"}]" "too big, no cleanup"
expect 3 push "" "no stages result"
expect 1 pull_request "[{\"name\":\"$big\"}]" "too big, pull request"
expect 1 pull_request "" "no stages result, pull request"

echo "tekton-step_test.sh: ok"
