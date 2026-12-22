#!/usr/bin/env python3
"""Summarises the CI stages that lib/stages.sh ran on Tekton.

Reads each stage's files in the output directory (`<stage>.exit`, `.start`,
`.end`, `.log` and the optional `.stats` with `memory_peak` bytes and
`usage_usec` CPU time), prints a table of results, times, peak memory and CPU
use, and writes the summary as JSON for the report task: a list with each
stage's name, result, start and end time, and for a failed stage a short
failure report. Tekton hands the result over inside the step's termination
message, as a JSON string in Tekton's own JSON next to Tekton's own entries.
Kubernetes cuts that message to a share of the pod's 12 KiB budget for
termination messages, which the step shares with the sidecar and Tekton's
init containers: 2 KiB in the docker Task's pod. A cut message loses the
result, and the report task is then skipped. So the result holds only what
the report task reads (not the memory and CPU use, which only the table
shows), is measured as it is encoded there, and fits in RESULT_LIMIT, which
leaves room for Tekton's entries; the failure reports are cut to share what
is left.

A stage that wrote a stage-table line to its STAGE_TABLE_FILE
(`<stage>.table`: `::: stage-table: <name> wall <s> s, cpu <s> s, peak <MiB>
MiB[, queued <s> s]`) gets its last one in the result, as "table": "<wall>
<cpu> <peak>[ <queued>]", with "<name> " before it when the line names another stage (a passed
stage then leaves out its "seconds"). The report
task prints the line again.

An entry per stage doesn't fit for a master run of 28 stages. The result then
loses detail, the least important first, until it fits (shrink): a stage's name
and result go last. Stages without an entry of their own share one per result,
{"result": "passed", "stages": "lint 3190;sim 5887 1872 1476 5196"}: each
stage's name, then its table entry or its seconds. If even the names don't fit,
the result says only how many stages passed, failed and were skipped
(OVERFLOW), and ci-report takes the names from the pod's log. So Tekton never
drops the result, whatever the stages are. ci-report undoes all this (ungroup).

    stages-report.py OUT_DIR SUMMARY_JSON STAGE...
"""

import collections
import json
import pathlib
import re
import sys

RESULT_LIMIT = 1536
# Lines that locate a test failure: Go's, then pytest's (its short summary
# lines and its final count) and a stage stopped at its time limit.
FAILURE_MARKERS = ("--- FAIL:", "Error Trace:", "FAIL\t", "panic:")
PYTEST_MARKER = re.compile(r"^(FAILED|ERROR) \S|^=+ .*\b\d+ (failed|errors?)\b.* in [0-9.]+s|stopped after its limit")
# A failed stage with no marker line gets at most this much of the result,
# and only after every stage that names a failure has MARKED_SHARE: a
# failure's test name matters more than a stage's time-limit note.
UNMARKED_SHARE = 48
MARKED_SHARE = 160
TABLE_UNMARKED_SHARE = 72
# Failed stages that keep a report here when the result has to lose detail. The
# report task reads the whole log from the pod: this one is its stand-in.
KEPT_REPORTS = 1
TAIL_LINES = 20
CUT = "\n[...]\n"
# ::: stage-table: <name> wall <s> s, cpu <s> s, peak <MiB> MiB[, queued <s> s] (a value the
# stage could not read is "-").
TABLE_LINE = re.compile(r"^::: stage-table: (\S+) wall (\S+) s, cpu (\S+) s, peak (\S+) MiB(?:, queued (\S+) s)?\s*$")
TABLE_VALUE = re.compile(r"^(-|\d+(\.\d+)?)$")


def read(path, default=""):
    try:
        return path.read_text(errors="replace").strip()
    except FileNotFoundError:
        return default


def failure_report(log):
    """The failure lines of a stage log, then its last lines."""
    lines = log.splitlines()
    markers = [line.strip() for line in lines
               if any(marker in line for marker in FAILURE_MARKERS) or PYTEST_MARKER.search(line.strip())]
    # The same pytest line repeats (xdist and the end-of-stage summary print it).
    markers = list(dict.fromkeys(markers))
    tail = lines[-TAIL_LINES:]
    parts = []
    if markers:
        parts.append("\n".join(markers))
    parts.append("\n".join(tail))
    return "\n---\n".join(parts)


def cut(text, limit):
    """Cuts text to at most limit characters, keeping its start and its end."""
    if len(text) <= limit:
        return text
    if limit <= len(CUT):
        return text[:max(limit, 0)]
    keep = limit - len(CUT)
    head = keep // 2
    return text[:head] + CUT + text[len(text) - (keep - head):]


def cut_report(report, limit):
    """Cuts a failure report to at most limit characters. A report that names
    its failures (marker lines, then "---", then the log's tail) keeps the
    marker lines first: the tail is cut before them, then the marker lines
    are kept from their start."""
    if len(report) <= limit:
        return report
    markers, sep, tail = report.partition("\n---\n")
    if not sep:
        return cut(report, limit)
    if len(markers) >= limit:
        # pytest's FAILED/ERROR lines name the tests: keep them from their
        # start (a cut node id still names its file and test prefix) rather
        # than a head and tail of the whole marker block.
        named = [line for line in markers.splitlines() if line.startswith(("FAILED ", "ERROR "))]
        if named:
            return "\n".join(named)[:limit]
        return cut(markers, limit)
    return markers + sep + cut(tail, limit - len(markers) - len(sep)) if limit - len(markers) > len(sep) else markers


def names_failures(report):
    """Whether a report's marker lines name a failure, not only a stage
    stopped at its time limit."""
    markers, sep, _ = report.partition("\n---\n")
    return bool(sep) and any("stopped after its limit" not in line for line in markers.splitlines())


def table_entry(out, name):
    """The stage's last stage-table line, compacted, or None."""
    entry = None
    for line in read(out / f"{name}.table").splitlines():
        match = TABLE_LINE.match(line.strip())
        if not match or not all(TABLE_VALUE.match(v) for v in match.groups()[1:] if v is not None) or len(match.group(1)) > 64:
            continue
        label, values = match.group(1), [v for v in match.groups()[1:] if v is not None]
        entry = " ".join(values if label == name else [label, *values])
    return entry


def table_line(name, entry):
    """The stage-table line of a result's "table" entry."""
    parts = entry.split()
    label = name if TABLE_VALUE.match(parts[0]) else parts.pop(0)
    wall, cpu, peak, *queued = parts
    return f"::: stage-table: {label} wall {wall} s, cpu {cpu} s, peak {peak} MiB" + "".join(f", queued {q} s" for q in queued)


def stage_summary(out, name):
    exit_code = read(out / f"{name}.exit")
    start = read(out / f"{name}.start", "0")
    end = read(out / f"{name}.end", start)
    stats = dict(line.split()[:2] for line in read(out / f"{name}.stats").splitlines() if len(line.split()) >= 2)
    summary = {
        "name": name,
        "result": {"0": "passed", "skipped": "skipped"}.get(exit_code, "failed"),
        "started": int(start),
        "ended": int(end),
        "seconds": int(end) - int(start),
        "memory_peak_bytes": int(stats.get("memory_peak", 0)),
        "cpu_seconds": round(int(stats.get("usage_usec", 0)) / 1e6, 1),
    }
    entry = table_entry(out, name)
    if entry is not None:
        summary["table"] = entry
    if summary["result"] == "failed":
        summary["report"] = failure_report(read(out / f"{name}.log"))
    elif summary["result"] == "skipped":
        # ci-stages wrote why (one short line) as the stage's log.
        summary["note"] = read(out / f"{name}.log").strip()[:120]
    return summary


def shrink(summaries, failed, reports, limit):
    """Drops detail from summaries, the least important first, until the JSON
    has room for a share for each report of failed. failed loses the stages
    that no longer have a report."""
    def over():
        # A smaller share for a stage stopped at a time limit: the line that says so.
        reserved = sum(MARKED_SHARE if names_failures(reports[s["name"]]) else TABLE_UNMARKED_SHARE for s in failed)
        return wrapped_length(encode(summaries)) > limit - reserved

    def drop_reports(keep):
        # Those that name no failure first, then the last stages'.
        for s in sorted(reversed(failed), key=lambda s: names_failures(reports[s["name"]])):
            if len(failed) <= keep or not over():
                return
            s["packed"] = True
            failed.remove(s)

    def drop(key):
        for s in reversed(summaries):
            if not over():
                return
            s.pop(key, None)

    if not over():
        return
    # Loses nothing. Not cleanup: tekton-step.sh and the cache promoter look for its entry.
    for s in summaries:
        s["packed"] = s["result"] == "passed" and s["name"] != "cleanup"
    drop_reports(KEPT_REPORTS)
    drop("table")
    drop_reports(0)
    if over():
        for s in summaries:
            if s["result"] == "skipped":
                s.pop("note", None)
                s["packed"] = True
    drop("seconds")
    if over():
        counts = collections.Counter(s["result"] for s in summaries)
        kept = [s for s in summaries if s["name"] == "cleanup"]
        summaries[:] = [*kept, {**OVERFLOW, **counts}]


def fit(summaries, limit=RESULT_LIMIT):
    """Cuts the failure reports so that the JSON of summaries fits in limit
    bytes. Every failed stage gets an equal share of the space left."""
    failed = [s for s in summaries if "report" in s]
    reports = {s["name"]: s["report"] for s in failed}
    for s in failed:
        s["report"] = ""
    shrink(summaries, failed, reports, limit)
    if not failed:
        return summaries
    left = limit - wrapped_length(encode(summaries))
    # Stages whose logs name their failures get the space; the others (a
    # stage stopped at its time limit, say) keep a short tail.
    marked = [s for s in failed if names_failures(reports[s["name"]])]
    unmarked = [s for s in failed if s not in marked]
    if marked and unmarked:
        spare = max(0, left - MARKED_SHARE * len(marked))
        small = min(UNMARKED_SHARE, spare // len(unmarked))
        shares = {s["name"]: small for s in unmarked}
        rest = (left - small * len(unmarked)) // len(marked)
        shares.update({s["name"]: rest for s in marked})
    else:
        shares = {s["name"]: left // len(failed) for s in failed}
    for s in failed:
        # Two layers of JSON escapes make a report longer than its text:
        # find the longest cut whose encoding fits the share.
        report = reports[s["name"]]
        low, high = 0, len(report)
        while low < high:
            middle = (low + high + 1) // 2
            if escaped_length(cut_report(report, middle)) <= shares[s["name"]]:
                low = middle
            else:
                high = middle - 1
        s["report"] = cut_report(report, low)
    return summaries


def escaped_length(text):
    """The length of text inside the result once the result is a string in
    the termination message. Escaping works on each character alone, so the
    lengths of the parts add up."""
    return wrapped_length(json.dumps(text)[1:-1])


def wrapped_length(text):
    return len(json.dumps(text)) - 2


# Shown in the table only, and left out of the result.
TABLE_ONLY = ("memory_peak_bytes", "cpu_seconds", "packed")


# A passed stage carries only its name, result and duration (one integer):
# with 15 stages its start and end times filled the result, so a failed
# stage's report was cut to nothing. Projects read the duration from the
# check run title (`<name> passed in <N>s`) to watch stage times. A passed
# stage with a stage-table entry carries no duration: ci-report takes the
# entry's wall time instead.
PASSED_KEYS = ("name", "result", "seconds", "note", "table")
# Not a stage: stands for all of them, with how many had each result.
OVERFLOW = {"name": "stages", "result": "overflow"}
# Not a stage: ci-report turns it into a neutral check run.
EMPTY_CACHE = {"name": "ci-cache", "result": "empty"}
# Stands for the stage's name in the note of grouped skipped stages.
NAME = "{name}"


def encode(summaries):
    packed = {}
    for s in summaries:
        if s.get("packed"):
            detail = "" if s["result"] == "skipped" else s.get("table", s.get("seconds", ""))
            packed.setdefault(s["result"], []).append(f"{s['name']} {detail}".strip())
    result = [
        {key: value for key, value in s.items() if key not in TABLE_ONLY and (s["result"] in ("failed", "overflow") or key in PASSED_KEYS and not (key == "seconds" and (s["result"] == "skipped" or "table" in s)))}
        for s in summaries if not s.get("packed")
    ]
    shared = [{"result": result, "stages": ";".join(stages)} for result, stages in packed.items()]
    return json.dumps(shared + group_skipped(result), separators=(",", ":"))


def group_skipped(result):
    """Puts skipped stages whose notes differ only in the stage's own name
    in one entry, {"names": [...], "result": "skipped", "note": ...}, with
    NAME in the note for the name. A run skips over 20 stages at once (a
    small pull request, a superseded push): with an entry each, their notes
    alone passed the termination message's size, Tekton dropped the result
    and skipped the report task. ci-report undoes this (ungroup)."""
    grouped, by_note = [], {}
    for entry in result:
        note = entry.get("note", "")
        if entry["result"] != "skipped" or NAME in note:
            grouped.append(entry)
            continue
        note = note.replace(entry["name"], NAME)
        if note in by_note:
            by_note[note]["names"].append(entry["name"])
            continue
        by_note[note] = {"names": [entry["name"]], "result": "skipped", "note": note, "entry": entry}
        grouped.append(by_note[note])
    for i, entry in enumerate(grouped):
        single = entry.pop("entry", None)
        if single is not None and len(entry["names"]) == 1:
            grouped[i] = single
    return grouped


def table(summaries):
    rows = ["stage        result  time    peak memory  CPU (cores)"]
    for s in summaries:
        cores = s["cpu_seconds"] / s["seconds"] if s["seconds"] else 0
        memory = f"{s['memory_peak_bytes'] / 2**30:.1f} GiB" if s["memory_peak_bytes"] else "-"
        rows.append(f"{s['name']:<12} {s['result']:<7} {s['seconds']:>4}s  {memory:>11}  {cores:>4.1f}")
    return "\n".join(rows)


def main(argv):
    if len(argv) < 3:
        print("usage: stages-report.py OUT_DIR SUMMARY_JSON STAGE...", file=sys.stderr)
        return 2
    out = pathlib.Path(argv[1])
    # ci-stages leaves this file when the run started without the shared cache.
    extra = "," + json.dumps(EMPTY_CACHE, separators=(",", ":")) if (out / "cache-empty").exists() else ""
    summaries = [stage_summary(out, name) for name in argv[3:]]
    print(table(summaries))
    for s in summaries:
        if "table" in s:
            print(table_line(s["name"], s["table"]))
    result = encode(fit(summaries, RESULT_LIMIT - wrapped_length(extra)))
    pathlib.Path(argv[2]).write_text(result[:-1] + (extra if result != "[]" else extra[1:]) + "]")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
