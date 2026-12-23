#!/bin/bash
# Cancels superseded default-branch push builds that haven't started, in each
# project namespace that opts in (the ci-project chart's cancelSupersededPush:
# the ci.home.arpa/cancel-superseded-push-pipeline annotation names the
# pipeline, as in the repository's .tekton/, or several with commas between
# them, each with a queue of its own).
#
# Default-branch builds run one at a time, so on a busy day they queue behind
# the running one, each waiting for a node and then testing an old commit.
# Pipelines-as-Code can't clear the queue: cancel-in-progress would also stop
# the running build on every merge, and its /cancel comment only works on the
# branch's HEAD commit.
#
# Of a namespace's unfinished push runs of that pipeline on the default
# branch, the newest is always kept. Every older one whose ci pod has not been
# scheduled to a node (or doesn't exist yet) is cancelled. A run whose ci pod
# is on a node is never touched, whatever its phase. Pipelines-as-Code sets the
# event-type label and branch annotation itself, so PR builds never qualify.
#
# DRY_RUN=1 only logs what it would cancel.
set -euo pipefail

readonly DRY_RUN="${DRY_RUN:-0}"

log() { echo "$(date -u +%FT%TZ) $*"; }

# The node the run's ci pod is on, if any.
ci_pod_node() {
  kubectl -n "$1" get pods -l tekton.dev/pipelineRun="$2",tekton.dev/pipelineTask=ci \
    -o jsonpath='{.items[*].spec.nodeName}'
}

cancel_namespace() {
  local ns="$1" branch pipelines pipeline
  branch="$(kubectl get namespace "$ns" -o jsonpath='{.metadata.annotations.ci\.home\.arpa/default-branch}')"
  pipelines="$(kubectl get namespace "$ns" -o jsonpath='{.metadata.annotations.ci\.home\.arpa/cancel-superseded-push-pipeline}')"
  [ -n "$branch" ] && [ -n "$pipelines" ] || return 0
  for pipeline in ${pipelines//,/ }; do
    cancel_pipeline "$ns" "$branch" "$pipeline"
  done
}

cancel_pipeline() {
  local ns="$1" branch="$2" pipeline="$3" scheduled run
  # PipelineRuns whose ci pod is on a node.
  scheduled="$(kubectl -n "$ns" get pods -l tekton.dev/pipelineTask=ci -o json | jq -c '
    [.items[] | select(.spec.nodeName) | .metadata.labels["tekton.dev/pipelineRun"]]')"

  # Unfinished: no Succeeded condition that is True or False, and not
  # cancelled or held (spec.status, e.g. a Pipelines-as-Code concurrency
  # queue) already. The branch annotation may be refs/heads/<branch>.
  for run in $(kubectl -n "$ns" get pipelineruns \
      -l pipelinesascode.tekton.dev/event-type=push,pipelinesascode.tekton.dev/original-prname="$pipeline" -o json \
      | jq -r --arg b "$branch" --argjson scheduled "$scheduled" '
        [.items[]
          | select((.metadata.annotations["pipelinesascode.tekton.dev/branch"] // "" | ltrimstr("refs/heads/")) == $b)
          | select(.spec.status == null)
          | select(any(.status.conditions[]?; .type == "Succeeded" and .status != "Unknown") | not)]
        | sort_by(.metadata.creationTimestamp) | .[:-1][]
        | select(.metadata.name as $n | $scheduled | index($n) | not)
        | .metadata.name'); do
    # Scheduled since the listing: leave it.
    [ -z "$(ci_pod_node "$ns" "$run")" ] || continue
    if [ "$DRY_RUN" = 1 ]; then
      log "${ns}: would cancel ${run}"
      continue
    fi
    log "${ns}: cancelling ${run}, superseded before it started"
    kubectl -n "$ns" patch pipelinerun "$run" --type merge -p '{"spec":{"status":"Cancelled"}}' \
      || log "${ns}: cancelling ${run} failed"
  done
}

for ns in $(kubectl get namespaces -l ci.home.arpa/project=true -o jsonpath='{.items[*].metadata.name}'); do
  cancel_namespace "$ns" || log "${ns}: failed"
done
