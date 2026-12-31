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

# Kubernetes' SIGTERM goes to the step's whole process group, as Tekton's
# entrypoint forwards it. The step says so at once and keeps exit code 255.
# expect_stopped <event> <command that hangs> <what it was doing>
expect_stopped() {
	rm -rf "$dir/ws" "$dir/hung"
	mkdir -p "$dir/ws" "$dir/slow"
	cp "$dir/bin/git" "$dir/bin/docker" "$dir/slow/"
	# docker run ends only when its container does, so it outlives the signal.
	# shellcheck disable=SC2016 # the fake docker expands $1
	printf '#!/bin/sh\n[ "$1" != version ] || exit 0\ntrap "" TERM\n: >"%s"\nexec sleep 5\n' "$dir/hung" >"$dir/slow/$2"
	[ "$2" != git ] || printf '#!/bin/sh\n: >"%s"\nexec sleep 5\n' "$dir/hung" >"$dir/slow/git"
	WS="$dir/ws" PATH="$dir/slow:$PATH" CI_TOOLS_IMAGE=i REPO_URL=u REVISION=r CI_REPO=o/n RELEASE_REF=refs/tags/v1 \
		setsid sh lib/tekton-step.sh "$1" >"$dir/out.log" 2>&1 &
	pid=$!
	for _ in $(seq 50); do [ ! -e "$dir/hung" ] || break; sleep 0.1; done
	start=$(date +%s)
	kill -TERM -- "-$pid"
	status=0
	wait "$pid" || status=$?
	took=$(($(date +%s) - start))
	if [ "$status" != 255 ] || [ "$took" -gt 3 ] || ! grep -q "SIGTERM) while it ran: $3" "$dir/out.log"; then
		echo "tekton-step_test.sh: stopped during $3: exit $status after ${took}s" >&2
		cat "$dir/out.log" >&2
		exit 1
	fi
}
expect_stopped pull_request git "the checkout"
expect_stopped push docker "ci-stages"
expect_stopped release docker "ci-release"

# Optional Ceph RGW S3 cache config/secret is staged into $WS/ci/pod/s3-cache.env.
rm -rf "$dir/ws" "$dir/s3"
mkdir -p "$dir/ws" "$dir/s3/config" "$dir/s3/secret"
printf 's3.example.com\n' >"$dir/s3/config/BUCKET_HOST"
printf '443\n' >"$dir/s3/config/BUCKET_PORT"
printf 'ci-demo-cache\n' >"$dir/s3/config/BUCKET_NAME"
printf 'us-east-1\n' >"$dir/s3/config/BUCKET_REGION"
printf 'AKIA_TEST\n' >"$dir/s3/secret/AWS_ACCESS_KEY_ID"
printf 'SECRET_TEST\n' >"$dir/s3/secret/AWS_SECRET_ACCESS_KEY"
RESULT="[$passed]" WS="$dir/ws" CI_S3_CACHE_DIR="$dir/s3" PATH="$dir/bin:$PATH" \
	CI_TOOLS_IMAGE=i REPO_URL=u REVISION=r CI_REPO=o/n DOCKER_TASK_OUTPUT="$dir/ws/output" \
	sh lib/tekton-step.sh pull_request >"$dir/out.log" 2>&1 || true
expected_env="CI_S3_CACHE_ENDPOINT=https://s3.example.com:443
CI_S3_CACHE_BUCKET=ci-demo-cache
CI_S3_CACHE_REGION=us-east-1
CI_S3_CACHE_ACCESS_KEY_ID=AKIA_TEST
CI_S3_CACHE_SECRET_ACCESS_KEY=SECRET_TEST"
actual_env=$(cat "$dir/ws/ci/pod/s3-cache.env")
[ "$actual_env" = "$expected_env" ] || { echo "tekton-step_test.sh: unexpected s3-cache.env: $actual_env" >&2; exit 1; }
# Without the mounted S3 cache, no s3-cache.env file is created.
rm -rf "$dir/ws"
mkdir -p "$dir/ws"
RESULT="[$passed]" WS="$dir/ws" CI_S3_CACHE_DIR="$dir/missing" PATH="$dir/bin:$PATH" \
	CI_TOOLS_IMAGE=i REPO_URL=u REVISION=r CI_REPO=o/n DOCKER_TASK_OUTPUT="$dir/ws/output" \
	sh lib/tekton-step.sh pull_request >"$dir/out.log" 2>&1 || true
[ ! -e "$dir/ws/ci/pod/s3-cache.env" ] || { echo "tekton-step_test.sh: unexpected s3-cache.env when disabled" >&2; exit 1; }

echo "tekton-step_test.sh: ok"
