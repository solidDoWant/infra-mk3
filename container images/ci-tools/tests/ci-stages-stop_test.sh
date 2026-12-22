#!/usr/bin/env bash
# Tests ci-stages against a fake docker: a stage that finishes before the
# run's time limit (CI_RUN_LIMITS) keeps its stage-table line in the stages
# result, a stage still running is stopped and fails with a line saying so,
# a `last` stage that never started fails too, and the result is written.
# Then the same for ci.yaml `stop-check`, which ends a push run early.
# Runs in the ci-tools image (ci-stages takes its lib/ from /ci-tools).
set -euo pipefail
if [ ! -x /ci-tools/bin/ci-stages ]; then
	echo "ci-stages-stop_test.sh: skipped outside the ci-tools image"
	exit 0
fi
dir=$(mktemp -d)
server=""
cleanup() {
	kill "$server" 2>/dev/null || true
	if [ -f "$dir/fake/slow.pid" ]; then kill "$(cat "$dir/fake/slow.pid")" 2>/dev/null || true; fi
	rm -rf "$dir"
}
trap cleanup EXIT
fail() { echo "ci-stages-stop_test.sh: $1" >&2; exit 1; }

export WS="$dir/ws" CI_REPO=owner/repo CI_CPUS=1 CI_HOST=test
mkdir -p "$WS/src" "$WS/ci/pod" "$dir/fake" "$dir/bin"
cp "$SSL_CERT_FILE" "$WS/ci/pod/system-ca.crt"
cat >"$WS/src/ci.yaml" <<'EOF'
version: 1
stages:
  fast:
    run: fast
  slow:
    run: slow
  later:
    run: later
    last: true
EOF

# The GitHub API check: any HTTP answer passes.
python3 -u -m http.server --bind 127.0.0.1 0 >"$dir/http.log" 2>&1 &
server=$!
# Up to 30 s: on a busy CI pod, Python's start-up alone can take several seconds.
for _ in $(seq 300); do
	port=$(grep -o 'port [0-9]*' "$dir/http.log" | cut -d' ' -f2 || true)
	[ -n "$port" ] && break
	kill -0 "$server" 2>/dev/null || break
	sleep 0.1
done
[ -n "$port" ] || fail "the fake GitHub API did not start: $(cat "$dir/http.log")"
export CI_GITHUB_API_URL="http://127.0.0.1:$port"

cat >"$dir/bin/ci-image" <<'EOF'
#!/bin/sh
echo fake-ci-image:1
EOF
printf '#!/bin/sh\necho cleaned\n' >"$dir/bin/ci-cleanup"
# The fake dockerd: `fast` writes its stage-table line and passes, `slow`
# runs until `docker stop`, every other container passes (the CPU list is
# 0-3, and there is no /dev/kvm).
cat >"$dir/bin/docker" <<'EOF'
#!/usr/bin/env bash
fake="$FAKE_DIR"
cmd=$1
shift
all="$*"
case "$cmd" in
run)
	name="" table=""
	while [ $# -gt 0 ]; do
		case "$1" in
		--name) name=$2; shift 2 ;;
		-e) case "$2" in STAGE_TABLE_FILE=*) table=${2#*=} ;; esac; shift 2 ;;
		*) shift ;;
		esac
	done
	case "$name" in
	stage-broken)
		echo "FAILED tests/test_a.py::test_a"
		exit 1 ;;
	stage-stop-check)
		echo "$all" >>"$fake/stop-check.calls"
		echo "a newer commit waits"
		exit "$(cat "$fake/stop-check.status")" ;;
	stage-fast)
		echo "fast ran"
		echo "::: stage-table: fast wall 1 s, cpu 2 s, peak 3 MiB" >>"$table"
		exit 0 ;;
	stage-slow)
		echo $$ >"$fake/slow.pid"
		trap 'echo "slow got SIGTERM"; exit 143' TERM
		while :; do sleep 0.2; done ;;
	stage-later)
		echo started >"$fake/later.started"
		exit 0 ;;
	esac
	case "$all" in
	*--device*) exit 1 ;;
	*cpuset.cpus.effective*) echo 0-3 ;;
	esac
	exit 0 ;;
ps)
	case "$all" in
	*--filter*) if [ -f "$fake/slow.pid" ] && kill -0 "$(cat "$fake/slow.pid")" 2>/dev/null; then echo slowid; fi ;;
	esac ;;
volume) [ "$1" != inspect ] || [ -f "$fake/warm" ] || exit 1 ;;
stop) [ -f "$fake/slow.pid" ] && kill -TERM "$(cat "$fake/slow.pid")"; echo stopped >"$fake/stopped" ;;
esac
exit 0
EOF
chmod +x "$dir/bin/ci-image" "$dir/bin/ci-cleanup" "$dir/bin/docker"
export PATH="$dir/bin:$PATH" FAKE_DIR="$dir/fake"

# The TaskRun's limit is 1h, from a start that puts the stop (its limit
# less the step's reserve) 6 s from now.
reserve=$(python3 -I -c 'import importlib.util as u; s = u.spec_from_file_location("d", "/ci-tools/lib/run-deadline.py"); m = u.module_from_spec(s); s.loader.exec_module(m); print(m.STEP_RESERVE)')
start=$(date -u -d "@$(($(date +%s) + 6 + reserve - 3600))" +%Y-%m-%dT%H:%M:%SZ)
export CI_RUN_LIMITS="{\"taskRun\":{\"start\":\"$start\",\"timeout\":\"1h0m0s\"}}"

status=0
(cd "$WS/src" && timeout 120 /ci-tools/bin/ci-stages push) >"$dir/out.log" 2>&1 || status=$?
[ "$status" = 1 ] || { cat "$dir/out.log"; fail "ci-stages exited $status, not 1"; }
[ -f "$dir/fake/stopped" ] || { cat "$dir/out.log"; fail "the slow stage was not stopped"; }
[ ! -f "$dir/fake/later.started" ] || fail "the last stage started after the stop"
result=$(cat "$WS/ci/stages.json")
check() { jq -e "$1" <<<"$result" >/dev/null || { cat "$dir/out.log"; echo "$result"; fail "$2"; }; }
check '.[] | select(.name == "fast") | .result == "passed" and .table == "1 2 3"' "fast lost its stage-table entry"
check '.[] | select(.name == "slow") | .result == "failed" and (.report | contains("stopped after its limit"))' "slow is not failed as stopped"
check '.[] | select(.name == "later") | .result == "failed" and (.report | contains("not started"))' "later is not failed as not started"
grep -q '^::: stage-table: fast wall 1 s, cpu 2 s, peak 3 MiB$' "$dir/out.log" || fail "the step log lacks fast's stage-table line"
grep -q 'stops the stages\|are stopped, before the run' "$dir/out.log" || fail "the step log does not say when the stages stop"
# The live report's lines: one nonce, the stage list, then each stage once.
nonce=$(sed -n 's/^::: ci-stages \([0-9a-f]\{24\}\) start$/\1/p' "$dir/out.log")
[ -n "$nonce" ] || fail "the step log lacks the live report's start line"
grep -qx "::: ci-stages $nonce stages fast slow later" "$dir/out.log" || fail "the step log lacks the stage list"
for want in "fast passed" "slow failed" "later failed"; do
	[ "$(grep -c "^::: ci-stages $nonce stage ${want} [0-9]* [0-9]*$" "$dir/out.log")" = 1 ] || { cat "$dir/out.log"; fail "the step log lacks one '${want}' line"; }
done
# A failed stage's log is printed once, when it ends, between its log marker
# and its stage line (the live report's failure text), and only listed at the
# end of the run.
for stage in slow later; do
	block=$(sed -n "/^::: ci-stages $nonce log $stage\$/,/^::: ci-stages $nonce stage $stage /p" "$dir/out.log")
	grep -q "^==================== stage $stage: FAILED after [0-9]*s ====" <<<"$block" || { cat "$dir/out.log"; fail "$stage's log is not between its log marker and its stage line"; }
	grep -q "stopped after its limit" <<<"$block" || { cat "$dir/out.log"; fail "$stage's log lacks its stop line"; }
	[ "$(grep -c "^==================== stage $stage: " "$dir/out.log")" = 1 ] || { cat "$dir/out.log"; fail "$stage's log is printed more than once"; }
	grep -q "^stage $stage: FAILED after [0-9]*s (its log is above" "$dir/out.log" || { cat "$dir/out.log"; fail "the end of the run does not list $stage"; }
done

check 'any(.[]; .name == "ci-cache" and .result == "empty")' "a run without a cache volume does not say so"

# Without CI_RUN_LIMITS nothing is stopped: fast passes and keeps its line.
sed -i '/slow:/,/run: slow/d; /later:/,/last: true/d' "$WS/src/ci.yaml"
unset CI_RUN_LIMITS
rm -f "$dir/fake/stopped"
touch "$dir/fake/warm" # this run's disk has the cache volume
(cd "$WS/src" && timeout 120 /ci-tools/bin/ci-stages push) >"$dir/out.log" 2>&1 || { cat "$dir/out.log"; fail "a run without limits failed"; }
[ ! -f "$dir/fake/stopped" ] || fail "a run without limits stopped its stages"
result=$(cat "$WS/ci/stages.json")
check '.[] | select(.name == "fast") | .table == "1 2 3"' "fast lost its stage-table entry without limits"
check 'all(.[]; .result != "empty")' "a run with a cache volume says that it was empty"

# stop-check: after a stage failed, exit 0 ends the run. The failed stage
# keeps its report, the others are skipped with the reason, the cleanup runs.
cat >"$WS/src/ci.yaml" <<'EOF'
version: 1
stop-check: ./red.sh
stages:
  broken:
    run: broken
  slow:
    run: slow
  later:
    run: later
    last: true
EOF
run_stop_check() {
	rm -rf "$dir/fake" "$WS/ci/out" "$WS/ci/stages.json"
	mkdir -p "$dir/fake"
	echo "$2" >"$dir/fake/stop-check.status"
	status=0
	(cd "$WS/src" && STOP_CHECK_SECONDS=1 timeout "$3" /ci-tools/bin/ci-stages "$1") >"$dir/out.log" 2>&1 || status=$?
	if [ -f "$dir/fake/slow.pid" ]; then kill "$(cat "$dir/fake/slow.pid")" 2>/dev/null || true; fi
}
run_stop_check push 0 120
[ "$status" = 1 ] || { cat "$dir/out.log"; fail "a run ended by its stop-check exited $status, not 1"; }
result=$(cat "$WS/ci/stages.json")
check '.[] | select(.name == "broken") | .result == "failed" and (.report | contains("FAILED tests/test_a.py::test_a"))' "broken lost its report"
check '[.[] | select(.result == "skipped") | .names // [.name] | .[]] == ["slow", "later"]' "slow and later are not skipped"
check 'all(.[] | select(.result == "skipped"); .note == "stopped: a newer commit waits")' "the skipped stages do not say why"
check '.[] | select(.name == "cleanup") | .result == "passed"' "the cleanup did not run"
[ ! -f "$dir/fake/later.started" ] || fail "the last stage started after the stop-check ended the run"
grep -q -- '-e CI_FAILED_STAGES=broken ' "$dir/fake/stop-check.calls" || fail "the stop-check does not get the failed stages"
grep -q "^::: ci-stages [0-9a-f]* stage slow skipped " "$dir/out.log" || { cat "$dir/out.log"; fail "the live report does not get slow as skipped"; }

# Any other exit lets the run go on, and asks again.
run_stop_check push 1 25
[ "$status" = 124 ] || { cat "$dir/out.log"; fail "a run whose stop-check says no exited $status before its slow stage ended"; }
[ "$(wc -l <"$dir/fake/stop-check.calls")" -gt 1 ] || fail "the stop-check is not asked again"
echo "ci-stages-stop_test.sh: ok"
