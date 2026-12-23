#!/bin/bash
# Promotes the Docker cache of each project's newest finished push build on
# its default branch to be the project's golden cache, which later builds clone
# (../../golden-clone-policy.yaml).
#
# Only builds of the project's golden pipelines qualify (the namespace's
# ci.home.arpa/docker-cache-golden-pipelines annotation, a regular expression
# matched against the PipelineRun's name in the repository's .tekton/, by
# default ^<project>-push$: its main CI pipeline). Other push pipelines, such
# as image builds, clone the golden, finish in minutes and leave it as it was;
# when they could promote, they took 7 of 9 promotions (2026-12-16/17), and with
# the once-a-day limit below the main pipeline's caches (compile caches,
# result caches) then waited a day or more to reach the golden.
#
# Finished means succeeded, or failed on its own (reason Failed). A failed
# master build's caches are as valid as a passing one's (content-addressed
# layers and compile caches). Promoting only passing builds deadlocked: a
# change that made the tests recompile pushed every master run past its stage
# time limit, and because none passed, the next run started from the old cache
# and recompiled again. That includes a run whose stages ci-tools stopped
# shortly before the run's time limit: it still cleans its disk and ends on its
# own (ci-stages). Cancelled runs and runs that Tekton timed out never promote:
# their dockerd was stopped mid-write.
#
# A run of the shared CI (its `ci` task) must also have cleaned its disk:
# ci-tools' ci-cleanup removes what builds no longer need and fails when the
# disk stays nearly full. Failed runs promote, so without this a full disk
# became the golden cache, every build cloning it emptied it (the docker Task's
# dind.sh), and it stayed the golden until the next promotion, up to a day
# later. So a run doesn't promote when its stages result has no passed
# `cleanup` (it failed or ran out of time, it was skipped because a stage's
# container did not stop at the run's time limit, or every stage was skipped
# because a newer commit replaced the run, ci.yaml `superseded-check`), when
# its step exited 3 (tekton-step.sh: the same, where the result was too big to
# keep) or was killed (any status over 1, such as 137 for an evicted pod) or
# never started, or when its sidecar ran out of memory (it was stopped
# mid-write; a sidecar that ended with 0 was not: builds run inside it, and one
# that hits its own memory limit marks it OOMKilled too). Tekton also drops the
# result of a replaced run when it has many stages, and that run's step passes,
# so the notes in the cut-off termination message are checked too.
#
# Only those builds can promote: Pipelines-as-Code sets the event-type label
# and branch annotation on PipelineRuns itself, overwriting anything a
# repository's .tekton/ files declare, so PR builds and builds of other
# branches never qualify. Snapshot names derive from the PipelineRun, so
# promoting the same run twice (another replica, a resync) is a no-op.
set -euo pipefail

# Golden snapshots kept per project. The newest is cloned; the previous one
# stays until its replacement is ready.
readonly KEEP=2
# Minimum age of a project's newest golden or candidate snapshot before
# another one is made. Every promotion stores a full copy of the cache in
# Ceph, and the old golden's image can't be removed while any build disk
# cloned from it exists, so with many long overlapping builds each extra
# promotion pins another full copy in the RBD trash. Builds finishing inside
# the interval leave the golden as it is; once it has passed, the next pass
# (a push build finishing, or the 30-minute resync) promotes the newest one.
# A project without any golden yet always promotes. A project's
# ci.home.arpa/docker-cache-promote-seconds annotation (the project
# chart's docker.promoteIntervalSeconds) replaces this default.
readonly PROMOTE_INTERVAL_SECONDS="${PROMOTE_INTERVAL_SECONDS:-86400}"
# How long to wait for a finished run's pods to finish too (sidecars are
# stopped after the PipelineRun reports success).
readonly POD_WAIT_SECONDS=120

log() { echo "$(date -u +%FT%TZ) $*"; }

# The cache volume of a run's docker Task pod that finished last, once every
# such pod has finished (and so released its volume, making the snapshot
# consistent). Empty if the run has no docker Task pods. "Finished" means all
# containers terminated, including the dind sidecar, which is a native
# sidecar and so reports under initContainerStatuses. Not phase Succeeded:
# the sidecar's exit status on shutdown isn't the build's.
run_cache_pvc() {
  local ns="$1" run="$2" waited=0 pods
  while :; do
    pods="$(kubectl -n "$ns" get pods -l tekton.dev/pipelineRun="$run" -o json | jq '
      [.items[]
        | . as $pod
        | .spec.volumes[]?
        | select(.ephemeral.volumeClaimTemplate.metadata.labels["ci.home.arpa/docker-cache"] == "true")
        | {pvc: ($pod.metadata.name + "-" + .name),
           statuses: (($pod.status.containerStatuses // []) + ($pod.status.initContainerStatuses // []))}
        | {pvc, done: (.statuses | length > 0 and all(.state.terminated != null)),
           finished: ([.statuses[].state.terminated.finishedAt] | max)}]')"
    if [ "$(jq 'all(.done)' <<<"$pods")" = true ]; then
      jq -r 'sort_by(.finished) | last | .pvc // empty' <<<"$pods"
      return
    fi
    if [ "$waited" -ge "$POD_WAIT_SECONDS" ]; then
      log "${ns}: ${run}: docker pods still running after ${POD_WAIT_SECONDS}s, skipping"
      return
    fi
    sleep 5
    waited=$((waited + 5))
  done
}

promote_namespace() {
  local ns="$1" branch pipelines run snapshot pvc interval
  branch="$(kubectl get namespace "$ns" -o jsonpath='{.metadata.annotations.ci\.home\.arpa/default-branch}')"
  [ -n "$branch" ] || return 0
  pipelines="$(kubectl get namespace "$ns" -o jsonpath='{.metadata.annotations.ci\.home\.arpa/docker-cache-golden-pipelines}')"
  [ -n "$pipelines" ] || return 0
  interval="$(kubectl get namespace "$ns" -o jsonpath='{.metadata.annotations.ci\.home\.arpa/docker-cache-promote-seconds}')"
  [[ "$interval" =~ ^[0-9]+$ ]] || interval="$PROMOTE_INTERVAL_SECONDS"

  # Newest finished push build of a golden pipeline on the default branch
  # (see the header). The branch annotation is the pushed ref
  # (refs/heads/<branch>).
  # PipelineRuns whose ci TaskRun shows that its disk must not be promoted
  # (see the header).
  local unclean
  unclean="$(kubectl -n "$ns" get taskruns -l tekton.dev/pipelineTask=ci -o json | jq -c '
    [.items[]
      | select(
          any(.status.results[]?; .name == "output"
            and ((.value | try fromjson catch []) as $s
              | ($s | length) > 0 and (any($s[]; .name == "cleanup" and .result == "passed") | not)))
          or any(.status.steps[]?; (.terminated.exitCode // 0) > 1)
          or (.status.steps // [] | length) == 0
          or any(.status.steps[]?; .terminated.message // "" | contains("superseded: "))
          or (any(.status.conditions[]?; .reason == "SidecarOOM")
            and (.status.sidecars // [] | length > 0 and all(.terminated.exitCode == 0) | not)))
      | .metadata.labels["tekton.dev/pipelineRun"]]')"
  run="$(kubectl -n "$ns" get pipelineruns -l pipelinesascode.tekton.dev/event-type=push -o json | jq -r --arg b "$branch" --arg p "$pipelines" --argjson unclean "$unclean" '
    [.items[]
      | select((.metadata.annotations["pipelinesascode.tekton.dev/branch"] // "" | ltrimstr("refs/heads/")) == $b)
      | select(.metadata.labels["pipelinesascode.tekton.dev/original-prname"] // "" | test($p))
      | select(.metadata.name as $n | $unclean | index($n) | not)
      | select(any(.status.conditions[]?; .type == "Succeeded"
          and (.status == "True" or (.status == "False" and .reason == "Failed"))))]
    | sort_by(.status.completionTime) | last | .metadata.name // empty')"
  [ -n "$run" ] || return 0

  snapshot="docker-cache-${run}"
  kubectl -n "$ns" get volumesnapshot "$snapshot" >/dev/null 2>&1 && return 0

  # Rate limit (PROMOTE_INTERVAL_SECONDS). Candidates count too, so a slow
  # warm-up doesn't let a second one start.
  local newest
  newest="$(kubectl -n "$ns" get volumesnapshots -o json | jq -r '
    [.items[]
      | select(.metadata.labels["ci.home.arpa/docker-cache-golden"] == "true"
          or .metadata.labels["ci.home.arpa/docker-cache-candidate"] == "true")
      | .metadata.creationTimestamp]
    | max // empty')"
  if [ -n "$newest" ] && jq -e --arg t "$newest" --argjson i "$interval" \
      -n '(now - ($t | fromdateiso8601)) < $i' >/dev/null; then
    log "${ns}: newest golden is from ${newest}, not promoting ${run} before ${interval}s have passed"
    return 0
  fi

  pvc="$(run_cache_pvc "$ns" "$run")"
  if [ -z "$pvc" ] || ! kubectl -n "$ns" get pvc "$pvc" >/dev/null 2>&1; then
    log "${ns}: not promoting ${run}: its docker disk is gone or still in use"
    return 0
  fi

  log "${ns}: promoting ${pvc} (PipelineRun ${run})"
  # Created as a candidate, not yet golden: builds keep cloning the previous
  # golden until warm_candidates has flattened this one.
  kubectl -n "$ns" create -f - <<YAML || return 0
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshot
metadata:
  name: ${snapshot}
  labels:
    ci.home.arpa/docker-cache-candidate: "true"
  annotations:
    ci.home.arpa/source-pipelinerun: ${run}
spec:
  volumeSnapshotClassName: ssd-replicated-3x-block
  source:
    persistentVolumeClaimName: ${pvc}
YAML
}

# Every golden is a snapshot of a build disk that was itself cloned from the
# previous golden, so the RBD clone chain grows by one per promotion. Past
# ceph-csi's soft clone-depth limit, the first clone of a snapshot makes
# ceph-csi flatten it, and every build cloning it meanwhile waits ("flatten in
# progress", 10-14 min for six CI pods on 2026-12-02). So a candidate is cloned
# once here, off the critical path, before it is labelled golden: the warm-up
# PVC binds only once any flatten has finished, and later clones start at
# depth 1.
readonly WARM_WAIT_SECONDS=1800
warm_candidates() {
  local ns="$1" snap size warm waited
  for snap in $(kubectl -n "$ns" get volumesnapshots -l ci.home.arpa/docker-cache-candidate=true,'!ci.home.arpa/docker-cache-golden' -o json \
      | jq -r '.items[] | select(.status.readyToUse == true) | .metadata.name'); do
    size="$(kubectl -n "$ns" get volumesnapshot "$snap" -o jsonpath='{.status.restoreSize}')"
    warm="warm-${snap}"
    warm="${warm:0:63}"
    if ! kubectl -n "$ns" get pvc "$warm" >/dev/null 2>&1; then
      log "${ns}: warming ${snap}"
      kubectl -n "$ns" create -f - <<YAML || continue
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: ${warm}
  labels:
    ci.home.arpa/docker-cache-warmup: "true"
spec:
  storageClassName: ci-docker-cache
  accessModes:
    - ReadWriteOnce
  volumeMode: Block
  resources:
    requests:
      storage: ${size}
  dataSource:
    apiGroup: snapshot.storage.k8s.io
    kind: VolumeSnapshot
    name: ${snap}
YAML
    fi
    waited=0
    until [ "$(kubectl -n "$ns" get pvc "$warm" -o jsonpath='{.status.phase}' 2>/dev/null)" = Bound ]; do
      # Both replicas act on the same candidate. Once the other one has
      # promoted it (and deleted the warm-up PVC), stop waiting for it.
      if [ -z "$(kubectl -n "$ns" get volumesnapshot "$snap" --ignore-not-found \
          -o jsonpath='{.metadata.labels.ci\.home\.arpa/docker-cache-candidate}')" ]; then
        continue 2
      fi
      if [ "$waited" -ge "$WARM_WAIT_SECONDS" ]; then
        log "${ns}: ${warm} not bound after ${WARM_WAIT_SECONDS}s, retrying on the next pass"
        continue 2
      fi
      sleep 10
      waited=$((waited + 10))
    done
    kubectl -n "$ns" delete pvc "$warm" --wait=false
    kubectl -n "$ns" label volumesnapshot "$snap" ci.home.arpa/docker-cache-golden=true ci.home.arpa/docker-cache-candidate-
    log "${ns}: ${snap} warmed and promoted to golden"
  done
}

prune_goldens() {
  local ns="$1"
  # Drop all but the newest KEEP ready golden snapshots.
  kubectl -n "$ns" get volumesnapshots -l ci.home.arpa/docker-cache-golden=true -o json \
    | jq -r --argjson keep "$KEEP" '
      [.items[] | select(.status.readyToUse == true)]
      | sort_by(.metadata.creationTimestamp) | reverse | .[$keep:][] | .metadata.name' \
    | while read -r old; do
        log "${ns}: deleting old golden snapshot ${old}"
        kubectl -n "$ns" delete volumesnapshot "$old" --wait=false
      done
}

# How long a new candidate snapshot may take to become ready before the pass
# moves on (the next pass picks it up).
readonly READY_WAIT_SECONDS=600

# One namespace: snapshot a new push build, wait for it, warm every ready
# candidate into a golden, then prune old goldens.
process_namespace() {
  local ns="$1" waited=0
  promote_namespace "$ns" || log "${ns}: promotion failed"
  while kubectl -n "$ns" get volumesnapshots -l ci.home.arpa/docker-cache-candidate=true -o json       | jq -e '[.items[] | select(.status.readyToUse != true)] | length > 0' >/dev/null; do
    [ "$waited" -ge "$READY_WAIT_SECONDS" ] && break
    sleep 10
    waited=$((waited + 10))
  done
  warm_candidates "$ns" || log "${ns}: warming failed"
  prune_goldens "$ns" || log "${ns}: pruning failed"
}

promote_all() {
  local ns
  for ns in $(kubectl get namespaces -l ci.home.arpa/project=true -o jsonpath='{.items[*].metadata.name}'); do
    process_namespace "$ns"
  done
}

# Event-driven: react to push PipelineRuns that finished, passed or failed (see
# the header). A failed run can't wait for the resync: the cluster keeps only
# 100 finished pods (kube-controller-manager's terminated-pod-gc-threshold) and
# deletes the oldest first, and a disk goes with its pod. On 2026-12-22 the
# disk of a 2.7-hour master run was gone 6 minutes after the run. Each pass
# starts with a full scan, which catches anything missed while restarting or
# reconnecting; the watch is restarted every 30 minutes, so that scan also runs
# as a periodic resync. The watch is bounded with `timeout` rather than
# kubectl's --request-timeout: any such override flag makes kubectl skip its
# in-cluster config and fall back to localhost:8080.
while :; do
  promote_all
  timeout 1800 kubectl get pipelineruns --all-namespaces \
    -l pipelinesascode.tekton.dev/event-type=push \
    --watch-only \
    -o jsonpath='{.metadata.namespace}{" "}{.status.conditions[?(@.type=="Succeeded")].status}{" "}{.status.conditions[?(@.type=="Succeeded")].reason}{"\n"}' \
    | while read -r ns succeeded reason; do
        if [ "$succeeded" = True ] || [ "$reason" = Failed ]; then
          process_namespace "$ns"
        fi
      done || true
  # Don't spin against the API if the watch keeps failing.
  sleep 10
done
