#!/usr/bin/env python3
"""Prints when ci-stages must stop the stages so that the run ends before
Tekton's time limits, as Unix seconds, or nothing when the limits are not
known.

When a TaskRun times out, Tekton deletes its pod: the step's result, its log
and the workspace go with it, and the PipelineRun skips the report task
("Results were missing"). When the PipelineRun's own limit passes, Tekton
doesn't start the finally tasks at all. So ci-stages stops the stages itself
a little before either limit, and ends like a run with failed stages: its
result, and the report task's check runs, then show every stage that
finished.

The limits come from CI_RUN_LIMITS, which the docker Task's step reads from
its pod's ci.home.arpa/run-limits annotation (the ci-run-limits Kyverno
policy writes it when the pod is created):

    {"taskRun": {"start": "<RFC 3339>", "timeout": "<Go duration>"},
     "pipelineRun": {"start": "<RFC 3339>", "timeouts": {"pipeline": "<Go duration>", ...}}}

The step needs STEP_RESERVE seconds after the stop to stop the stage
containers, print their logs and write the result before the TaskRun's
limit; the report task needs REPORT_RESERVE seconds before the PipelineRun's
limit. A timeout of 0 is no limit.

    CI_RUN_LIMITS=<json> run-deadline.py
"""

import datetime
import json
import os
import re
import sys

STEP_RESERVE = 90
REPORT_RESERVE = 180
DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)")
UNIT_SECONDS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600}


def duration(text):
    """Seconds in a Go duration ("1h30m0s"), or None when it isn't one."""
    if not isinstance(text, str) or not text:
        return None
    if text == "0":
        return 0
    parts = DURATION_PART.findall(text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        return None
    return sum(float(number) * UNIT_SECONDS[unit] for number, unit in parts)


def timestamp(text):
    """Unix seconds of an RFC 3339 time, or None."""
    if not isinstance(text, str):
        return None
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def limit(start, timeout):
    begin, seconds = timestamp(start), duration(timeout)
    if begin is None or not seconds:
        return None
    return begin + seconds


def mapping(value):
    return value if isinstance(value, dict) else {}


def stop_at(limits):
    """When to stop the stages, in Unix seconds, or None."""
    if not isinstance(limits, dict):
        return None
    task_run = mapping(limits.get("taskRun"))
    pipeline_run = mapping(limits.get("pipelineRun"))
    timeouts = mapping(pipeline_run.get("timeouts"))
    candidates = []
    end = limit(task_run.get("start"), task_run.get("timeout"))
    if end is not None:
        candidates.append(end - STEP_RESERVE)
    end = limit(pipeline_run.get("start"), timeouts.get("pipeline"))
    if end is not None:
        candidates.append(end - REPORT_RESERVE)
    return int(min(candidates)) if candidates else None


def main():
    raw = os.environ.get("CI_RUN_LIMITS", "")
    if not raw:
        return 0
    try:
        limits = json.loads(raw)
    except ValueError:
        print(f"run-deadline: CI_RUN_LIMITS is not JSON: {raw[:200]!r}", file=sys.stderr)
        return 0
    when = stop_at(limits)
    if when is not None:
        print(when)
    return 0


if __name__ == "__main__":
    sys.exit(main())
