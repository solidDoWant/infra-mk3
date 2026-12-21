#!/usr/bin/env bash
# Tests bin/ci-cleanup's steps for a nearly full disk, with a fake docker
# whose disk usage drops as images and build cache are removed.
set -eu
cd "$(dirname "$0")/.."
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
mkdir "$dir/bin"
cat >"$dir/bin/docker" <<'SH'
#!/usr/bin/env bash
echo "$*" >>"$FAKE/calls"
case "$*" in
	*'df -P /storage'*)
		used=$(head -n 1 "$FAKE/usage")
		sed -i '1{$!d}' "$FAKE/usage" # the last value stays
		printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\nx 1 1 1 %s%% /storage\n' "$used"
		;;
	'image inspect --format {{.Id}} app-ci:new') echo sha256:current ;;
	'image inspect --format {{.Id}} e2e/kept:v2') echo sha256:kept ;;
	'image inspect '*) exit 1 ;;
	'image ls --quiet --no-trunc') printf 'sha256:%s\n' current kept old running old ;;
	'image rm -f sha256:running') exit 1 ;;
	*'/cache/gobuild'*) cat >/dev/null ;;
esac
SH
chmod +x "$dir/bin/docker"
printf 'e2e/kept:v2@sha256:abc\ne2e/absent:v1\n' >"$dir/keep"

fail() { echo "ci-cleanup_test.sh: $1" >&2; cat "$dir/out.log" "$dir/calls" >&2; exit 1; }

# run <disk usage at each measurement>...; sets status.
run() {
	: >"$dir/calls"
	printf '%s\n' "$@" >"$dir/usage"
	status=0
	FAKE="$dir" PATH="$dir/bin:$PATH" CI_TOOLS_LIB="$PWD/lib" sh bin/ci-cleanup app-ci:new "$dir/keep" app </dev/null >"$dir/out.log" 2>&1 || status=$?
}
removed() { grep '^image rm -f' "$dir/calls" | awk '{ print $4 }' | tr '\n' ' '; }
pruned_all() { grep -q -x 'builder prune -af' "$dir/calls"; }

run 40
[ "$status" = 0 ] || fail "a disk with room failed: $status"
[ -z "$(removed)" ] || fail "a disk with room lost images: $(removed)"
! pruned_all || fail "a disk with room lost its build cache"

run 91 60
[ "$status" = 0 ] || fail "removing images was enough, yet it failed: $status"
[ "$(removed)" = "sha256:old sha256:running " ] || fail "removed: $(removed)"
! pruned_all || fail "the build cache went although removing images was enough"

run 91 85 50
[ "$status" = 0 ] || fail "removing the build cache was enough, yet it failed: $status"
pruned_all || fail "the build cache was kept on a nearly full disk"
! grep -q '^volume ' "$dir/calls" || fail "a cache volume was removed"

run 91 88 85
[ "$status" = 1 ] || fail "a disk still nearly full passed: $status"
grep -q 'docker storage is 85% full after cleanup' "$dir/out.log" || fail "no reason given"

echo "ci-cleanup_test.sh: ok"
