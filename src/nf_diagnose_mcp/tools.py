"""The five tools as plain functions returning size-bounded text.

Kept separate from the MCP wiring so they can be tested without a client.
Each tool has a ``*_report`` function returning a :class:`Report`: the text
the assistant reads, plus a small structured summary for programs (sent in the
MCP result's ``_meta``). The plain functions return the text only.
"""
from __future__ import annotations

import fnmatch
import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import compare, exit_codes, resources
from .nflog import java_frame, script_locations
from .runs import (Run, discover, effective_status, option_from_command, previous_run, resolve_run,
                   task_counts)
from .sandbox import Sandbox, SandboxError
from .tasks import (Task, collect_evidence, input_problem_hint, load_tasks, locate_workdir, tail_file,
                    split_name, staged_sources)
from .textutil import MAX_CHARS, cap, clip_line, clip_lines, fmt_bytes, fmt_ms, render

MAX_COMPARE_PER_GROUP = 50
MAX_SHARED_SCAN = 200       # completed tasks whose .command.run is read to find shared inputs
MAX_SHARED_SHOWN = 10
MAX_SUMMARY_GROUPS = 50
MAX_LOST_ROWS = 8
MAX_GLOBS = 8
MAX_EFFECTS = 10


class InvalidArgument(ValueError):
    """A tool argument that cannot be used (e.g. an exit code outside 0-255)."""


@dataclass
class Report:
    text: str        # bounded, for the assistant
    summary: dict    # small and bounded, matches the schemas in schema.py


def _report(out: dict, tool: str, summary: dict, hint: str = "") -> Report:
    text = render(out)
    summary["truncated"] = len(text) > MAX_CHARS[tool]
    return Report(cap(text, MAX_CHARS[tool], hint), summary)


_RUN_FIELDS = ("run", "name", "status", "started", "duration", "pipeline", "version", "nextflow", "tasks")


def _run_summary(row: dict) -> dict:
    return {k: (None if row.get(k) is None else str(row[k])) for k in _RUN_FIELDS}


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def _run_header(sandbox: Sandbox, run: Run) -> dict:
    status, note = effective_status(sandbox, run)
    head = run.head or run.log(sandbox)
    where = run.launch_dir or run.outdir
    header = {
        "run": sandbox.display(where) if where else None,
        "name": run.name,
        "status": status + (f" ({note})" if note else ""),
        "started": run.started,
        "duration": run.duration,
        "pipeline": (head.pipeline if head and head.pipeline else run.pipeline),
        "version": " ".join(x for x in (
            head.pipeline_version if head else None,
            f"revision {run.revision}" if run.revision else None) if x) or None,
        "nextflow": head.nextflow_version if head else None,
    }
    return header


def _counts_text(counts: Counter) -> str | None:
    if not counts:
        return None
    order = ["COMPLETED", "CACHED", "FAILED", "ABORTED", "UNFINISHED"]
    keys = [k for k in order if k in counts] + sorted(k for k in counts if k not in order)
    return ", ".join(f"{counts[k]} {k.lower()}" for k in keys)


# -- list_runs ---------------------------------------------------------------

def list_runs(sandbox: Sandbox, root: str | None = None, limit: int = 20) -> str:
    return list_runs_report(sandbox, root, limit).text


def list_runs_report(sandbox: Sandbox, root: str | None = None, limit: int = 20) -> Report:
    limit = _clamp(limit, 1, 100)
    base = sandbox.resolve(root) if root else sandbox.roots[0]
    runs, hit_limit = discover(sandbox, base)
    out: dict = {"root": sandbox.display(base), "runs_found": len(runs)}
    summary: dict = {"root": out["root"], "runs_found": len(runs), "runs": []}
    if not runs:
        out["note"] = ("no .nextflow/history, .nextflow.log* or pipeline_info/ found within 4 directory levels. "
                       "Pass the launch directory (where `nextflow run` was started) or the --outdir.")
        return _report(out, "list_runs", summary)
    shown = runs[-limit:]
    if len(runs) > len(shown):
        out["showing"] = f"latest {len(shown)} (raise `limit`, max 100, or pass a narrower root)"
    if hit_limit:
        out["warning"] = "directory scan stopped at its limit; pass a narrower root to be sure nothing is missed"
    rows = []
    for run in reversed(shown):
        row = _run_header(sandbox, run)
        row["tasks"] = _counts_text(task_counts(sandbox, run)) or ("0" if run.trace_path else None)
        if run.command:
            row["command"] = clip_line(run.command, 200)
        if run.launch_dir is not None and run.trace_path is None:
            row["note"] = "no pipeline_info trace/report matched this run"
        rows.append(row)
    out["runs"] = rows
    summary["runs"] = [_run_summary(row) for row in rows]
    return _report(out, "list_runs", summary, "use a smaller `limit`")


# -- failed_tasks ------------------------------------------------------------

_VALIDATION_FAILED = re.compile(r"\* --([\w.-]+) \((.+?)\): Validation of file failed")
VALIDATED_HEAD_BYTES = 4096
VALIDATED_HEAD_LINES = 5
MAX_VALIDATED_FILES = 3


def _validated_files(sandbox: Sandbox, run: Run, log) -> list[dict]:
    """The start of each file whose validation aborted the run (e.g. the samplesheet).

    The validation error names the fields it expected; the header of the file
    shows what was actually there. The path comes from the log, so it goes
    through the sandbox like any user-supplied path.
    """
    found: dict[tuple[str, str], None] = {}
    for line in log.abort_cause:
        m = _VALIDATION_FAILED.search(line)
        if m:
            found.setdefault((m.group(1), m.group(2)), None)
    out = []
    for param, shown in list(found)[:MAX_VALIDATED_FILES]:
        option = f"--{param}"
        base = shown.rsplit("/", 1)[-1]
        candidates = [option_from_command(run.command or log.command, option), shown]
        candidates += [p for p in log.validated_files if p.rsplit("/", 1)[-1] == base]
        entry: dict = {"param": option}
        for cand in dict.fromkeys(c for c in candidates if c):
            if "://" in cand:
                continue
            path = Path(cand)
            if not path.is_absolute():
                if run.launch_dir is None:
                    continue
                path = run.launch_dir / path
            if not sandbox.is_file(path):
                continue
            try:
                text, cut = sandbox.read_text(path, VALIDATED_HEAD_BYTES)
            except SandboxError:
                continue
            lines = text.splitlines()
            if cut and len(lines) > 1:
                lines = lines[:-1]      # the last line is probably cut in the middle
            more = cut or len(lines) > VALIDATED_HEAD_LINES
            lines = [clip_line(l, 200) for l in lines[:VALIDATED_HEAD_LINES]]
            entry["file"] = sandbox.display(sandbox.resolve(path))
            label = f"first_lines ({len(lines)}{', file continues' if more else ', whole file'})"
            entry[label] = "\n".join(lines) if lines else "(empty file)"
            break
        else:
            entry["file"] = f"{clip_line(shown, 200)}: not read (remote, not on disk, or outside the allowed roots)"
        out.append(entry)
    return out


def _signature(sandbox: Sandbox, run: Run, task: Task) -> tuple[str, str] | None:
    """(file, normalised end of that file), to tell 'same error' from 'different error'.

    The file is .command.err, or .command.log when there is no .command.err: a
    job the scheduler cancels before the command starts leaves only the log."""
    workdir = locate_workdir(sandbox, run, task)
    if workdir is None:
        return None
    for name, label in ((".command.err", "stderr"), (".command.log", ".command.log")):
        tail = tail_file(sandbox, workdir / name, 15)
        if tail is not None:
            break
    else:
        return None
    text = "\n".join(tail[0])
    if task.exit == 0 and task.error:       # the command succeeded: its output says nothing about the failure
        text += "\n" + task.error
    if task.tag:
        text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(task.tag)}(?![A-Za-z0-9])", "<TAG>", text)
    text = re.sub(r"/\S+", "<PATH>", text)
    return label, re.sub(r"\d+", "N", text)


def _not_run_for(tasks: list[Task], process: str | None) -> str | None:
    """Tags (usually samples) other processes ran for but this process did not.

    Only processes whose tags include all of this one's are compared, so a
    process tagged by something else (a chromosome, a chunk) is ignored.
    """
    by_process: dict[str | None, set[str]] = {}
    for t in tasks:
        if t.tag:
            by_process.setdefault(t.process, set()).add(t.tag)
    own = by_process.get(process)
    if not own:
        return None
    missing: dict[str, str | None] = {}
    for other, tags in by_process.items():
        if other != process and tags > own:
            for tag in sorted(tags - own):
                missing.setdefault(tag, other)
    if not missing:
        return None
    example = next(iter(missing.values()))
    return (clip_line(", ".join(missing), 300)
            + f" — other processes have tasks with these tags (e.g. {example}) and this one has none: never "
              "submitted because the run was stopping, or not applicable to them (heuristic: compares task tags)")


def _process_order(log) -> dict[str, int]:
    """Process -> position of its first task, in the order the log mentions them."""
    order: dict[str, int] = {}
    for name in log.task_order:
        order.setdefault(split_name(name)[0], len(order))
    return order


def _lost_samples(log, tasks: list[Task]) -> dict[tuple[str, tuple[str, ...]], list[str]]:
    """(process, tags that succeeded in it) -> later processes that have no task for those tags.

    For runs that were not aborted: there, a missing task means its input never
    arrived (dropped by join, filter, combine...), and nothing in the log says so.
    A tag that comes back in a process that starts later still skipped a step that
    does not apply to it, so it is not reported.
    """
    order = _process_order(log)
    ok: dict[str, set[str]] = {}
    any_: dict[str, set[str]] = {}
    for t in tasks:
        if t.process in order and t.tag:
            any_.setdefault(t.process, set()).add(t.tag)
            if not t.failed and t.status in ("COMPLETED", "CACHED"):
                ok.setdefault(t.process, set()).add(t.tag)
    rows: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    for process in sorted(any_, key=order.__getitem__):
        own = any_[process]
        later = set().union(*(any_[p] for p in any_ if order[p] > order[process]))
        sources = [p for p in ok if order[p] < order[process] and ok[p] > own]
        if not sources:
            continue
        # the process with the fewest extra tags, i.e. most probably the one just before
        source = min(sources, key=lambda p: (len(ok[p]), -order[p]))
        missing = ok[source] - own - later
        if missing:
            rows.setdefault((source, tuple(sorted(missing))), []).append(process)
    return rows


def _lost_rows(lost: dict[tuple[str, tuple[str, ...]], list[str]], tasks: list[Task]) -> list[str]:
    out = []
    for (source, missing), processes in list(lost.items())[:MAX_LOST_ROWS]:
        n = len({t.tag for t in tasks if t.process == source and not t.failed})
        out.append(f"{len(missing)} of the {n} tags that succeeded in {source} have no task in "
                   f"{clip_line(', '.join(processes), 200)}: {clip_line(', '.join(missing), 300)}")
    if len(lost) > MAX_LOST_ROWS:
        out.append(f"…[{len(lost) - MAX_LOST_ROWS} more]")
    return out


def _call_sites(sandbox: Sandbox, run: Run, log, processes: list[str], limit: int = 3) -> list[str]:
    """Where the workflow code calls these processes, with the lines above the call
    (the channel it is given is usually built there). Only scripts in the allowed roots."""
    names = list(dict.fromkeys(p.rsplit(":", 1)[-1] for p in processes))
    call = re.compile(rf"(?<![\w.])({'|'.join(map(re.escape, names))})\s*\(") if names else None
    out: list[str] = []
    for source in log.scripts.values() if call else ():
        path = run.locate_file(sandbox, source)
        if path is None:
            continue
        try:
            text, _ = sandbox.read_text(path, 256 * 1024)
        except SandboxError:
            continue
        code = text.splitlines()
        shown = sandbox.display(path)
        for i, line in enumerate(code):
            if call.search(line) and not line.lstrip().startswith(("//", "*", "/*")):
                start = max(0, i - 3)
                out.append(f"{shown}:{i + 1}\n" + "\n".join(
                    clip_line(f"{n + 1}{'>' if n == i else ' '} {code[n]}", 200)
                    for n in range(start, i + 1) if code[n].strip()))
                if len(out) >= limit:
                    return out
    return out


def _idle_processes(log, tasks: list[Task]) -> list[str]:
    ran = {t.process for t in tasks}
    return [p for p in log.processes if p not in ran]


def _idle_text(log, idle: list[str]) -> str | None:
    if not idle:
        return None
    return (f"{len(idle)} of {len(log.processes)}: {clip_line(', '.join(idle), 600)} — these processes are part of the "
            "workflow and received no input at all. Expected for optional steps; otherwise an input channel was "
            "empty (a join/filter/branch that matched nothing, a glob with no files) and the workflow code shows which")


_SIGNALLED = {
    "SIGINT": "Ctrl-C in the terminal, or an interrupt sent to it",
    "SIGTERM": "`kill`, a scheduler or the system stopping the job or machine Nextflow ran in",
    "SIGHUP": "the terminal or SSH session it ran in was closed",
}


def _signal_note(log) -> str | None:
    cause = log.abort_cause[0].strip() if log.abort_cause else ""
    if cause not in _SIGNALLED:
        return None
    return (f"the Nextflow process itself received {cause} (typically: {_SIGNALLED[cause]}), so the run was stopped "
            "from outside. Tasks that failed or were aborted at that moment are a consequence, not the cause")


def _script_lines(sandbox: Sandbox, run: Run, log, lines: list[str]) -> list[dict]:
    """Where in the pipeline script an error happened, with the source lines when readable."""
    out = []
    for source, number in script_locations(log, lines)[:2]:
        row: dict = {"line": f"{source.rsplit('/', 1)[-1]}:{number}"}
        path = run.locate_file(sandbox, source) if "/" in source else None
        if path is not None:
            try:
                text, _ = sandbox.read_text(path, 512 * 1024)
                code = text.splitlines()
                row["line"] = f"{sandbox.display(path)}:{number}"
                row["source"] = "\n".join(clip_line(f"{i}{'>' if i == number else ' '} {code[i - 1]}", 160)
                                          for i in range(max(1, number - 2), min(len(code), number + 2) + 1))
            except SandboxError:
                pass
        elif "/" in source:
            row["line"] = f"{_short_path(source)}:{number}"
        out.append(row)
    return out


def _expand_braces(pattern: str) -> list[str]:
    m = re.search(r"\{([^{}]*)\}", pattern)
    if not m:
        return [pattern]
    return [p for option in m.group(1).split(",")
            for p in _expand_braces(pattern[:m.start()] + option + pattern[m.end():])]


def _input_globs(sandbox: Sandbox, run: Run, log) -> list[str]:
    """What the file patterns of the workflow match now: an empty channel often is a
    pattern that matches nothing, and a join that fails shows in the file names."""
    out = []
    for folder, pattern in log.globs[:MAX_GLOBS]:
        base = Path(folder)
        if not base.is_absolute():
            if run.launch_dir is None:
                continue
            base = run.launch_dir / folder
        label = f"{folder.rstrip('/')}/{pattern}"
        if "**" in pattern or "/" in pattern or not sandbox.is_dir(base):
            out.append(f"{label}: not checked (recursive, or the folder is not on disk or outside the allowed roots)")
            continue
        patterns = _expand_braces(pattern)
        names = [n for n in sandbox.listdir(base) if any(fnmatch.fnmatchcase(n, p) for p in patterns)]
        shown = ", ".join(names if len(names) <= 6 else [*names[:3], "…", *names[-2:]])
        out.append(f"{label}: {len(names)} files" + (f": {clip_line(shown, 250)}" if names else ""))
    return out


def _short_path(path: str) -> str:
    parts = path.rstrip("/").split("/")
    return path if len(parts) <= 3 else "…/" + "/".join(parts[-2:])


def _same_inputs(sandbox: Sandbox, run: Run, failed: Task, tasks: list[Task], tail_lines: int) -> dict | None:
    """Completed tasks that were given a file the failed task was also given,
    shown only when the failed task's output looks like an input-data problem."""
    workdir = locate_workdir(sandbox, run, failed)
    if workdir is None:
        return None
    lines: list[str] = []
    for name in (".command.err", ".command.log"):
        tail = tail_file(sandbox, workdir / name, tail_lines)
        if tail is not None:
            lines += tail[0]
    hint = input_problem_hint(lines)
    if hint is None:
        return None
    mine = set(staged_sources(sandbox, workdir))
    if not mine:
        return None
    completed = [t for t in tasks if t.status in ("COMPLETED", "CACHED") and not t.failed]
    rows, unreadable = [], 0
    for t in completed[:MAX_SHARED_SCAN]:
        other = locate_workdir(sandbox, run, t)
        if other is None:
            unreadable += 1
            continue
        shared = [s for s in staged_sources(sandbox, other) if s in mine]
        if shared:
            files = ", ".join(_short_path(s) for s in shared[:3]) + (f" (+{len(shared) - 3} more)" if len(shared) > 3 else "")
            rows.append(clip_line(f"{t.name} [{t.hash or '?'}]: {t.status}, exit {t.exit if t.exit is not None else '-'} — same input: {files}", 400))
    if not rows:
        return None
    checked = f"{min(len(completed), MAX_SHARED_SCAN) - unreadable} of {len(completed)} completed tasks checked"
    out: dict = {
        "why_shown": f"the output of the failed task looks like an input-data problem (it says '{hint}'); "
                     "heuristic, the words are matched literally",
        "tasks": rows[:MAX_SHARED_SHOWN],
    }
    if len(rows) > MAX_SHARED_SHOWN:
        out["omitted"] = f"{len(rows) - MAX_SHARED_SHOWN} more tasks share an input"
    out["note"] = ("an exit status of 0 does not show that a task read its input to the end. If one of the shared files "
                   "is the cause, the outputs of these tasks should not be trusted; which staged file the error refers "
                   f"to is not determined here (see staged_inputs and the command). {checked}.")
    return out


def _task_detail(sandbox: Sandbox, run: Run, t: Task, tail_lines: int, scheduler: bool, log=None) -> dict:
    meaning = exit_codes.short_meaning(t.exit)
    if t.exit == 0:
        meaning = "the command itself succeeded; Nextflow failed the task afterwards (see nextflow_error)"
    detail: dict = {
        "task": t.name,
        "hash": t.hash,
        "status": t.status,
        "exit": f"{t.exit if t.exit is not None else '-'} — {meaning}",
        "attempt": t.attempt,
        "error_action": t.error_action,
    }
    cause = log.process_errors.get(t.name) if log is not None else None
    # the usual cause only repeats the exit status; anything else is evidence found nowhere else
    if cause and not any("terminated with an error exit status" in line for line in cause):
        detail["nextflow_error"] = "\n".join(clip_lines(cause, head=6, tail=2)) + \
            "  (from the 'Error executing process' record in .nextflow.log)"
    elif t.error and "terminated with an error exit status" not in t.error:
        detail["nextflow_error"] = clip_line(t.error, 400) + "  (from .nextflow.log)"
    if scheduler and t.native_id:
        detail["job_id"] = t.native_id
    if t.cpus or t.memory or t.time:
        detail["requested"] = f"cpus {t.cpus or '-'}, memory {fmt_bytes(t.memory)}, time {fmt_ms(t.time)}"
    used = f"peak_rss {fmt_bytes(t.peak_rss)}, realtime {fmt_ms(t.realtime)}"
    if t.pcpu is not None:
        used += f", cpu {t.pcpu:.0f}%"
    if t.peak_rss is None and t.source != "nextflow_log":
        used += " (Nextflow recorded no usage metrics for this task, as observed for tasks that fail or are killed)"
    detail["used"] = used
    detail.update(collect_evidence(sandbox, run, t, tail_lines))
    return detail


def failed_tasks(sandbox: Sandbox, run: str, run_name: str | None = None,
                 tail_lines: int = 40, max_tasks: int = 5) -> str:
    return failed_tasks_report(sandbox, run, run_name, tail_lines, max_tasks).text


def failed_tasks_report(sandbox: Sandbox, run: str, run_name: str | None = None,
                        tail_lines: int = 40, max_tasks: int = 5) -> Report:
    tail_lines = _clamp(tail_lines, 5, 200)
    max_tasks = _clamp(max_tasks, 1, 20)
    r = resolve_run(sandbox, run, run_name)
    out = _run_header(sandbox, r)
    log = r.log(sandbox)
    tasks, notes = load_tasks(sandbox, r)
    counts = Counter(t.status or "?" for t in tasks)
    out["tasks"] = _counts_text(counts) or "0 (no task was run)"
    scheduler = bool(log and any(e != "local" for e in log.executors))
    if log and log.executors:
        out["executor"] = ", ".join(log.executors)

    failed = [t for t in tasks if t.failed]

    # what Nextflow itself says ended the run
    if log is not None:
        if log.abort_cause:
            lines = log.abort_cause if not failed else log.abort_cause[:3]
            out["run_aborted_because"] = "\n".join(clip_lines(lines, head=30, tail=5))
            out["run_stopped_by_signal"] = _signal_note(log)
        if not failed:
            validated = _validated_files(sandbox, r, log)
            if validated:
                out["validated_files"] = validated
            errs = []
            where = _script_lines(sandbox, r, log, [l for rec in log.errors for l in rec.lines])
            if where:
                out["pipeline_script_location"] = where
            for rec in log.errors[:5]:
                # Java frames say nothing about the pipeline; '@unknown' is Nextflow's "no message"
                body = [l for l in rec.lines if l.strip() and not java_frame(l) and l.strip() != "@unknown"]
                if not body:
                    continue
                errs.append("\n".join(clip_lines(body, head=12, tail=3)))
            if errs:
                out["log_errors"] = errs
            if len(log.errors) > 5:
                out["log_errors_omitted"] = len(log.errors) - 5 + log.dropped_records
            warns = [clip_line(w.first, 200) for w in log.warnings[:5]]
            if warns and (log.abort_cause or log.errors):
                out["log_warnings"] = warns
    elif not failed:
        notes.append("no .nextflow.log found for this run: errors that happen before any task starts "
                     "(parameter/samplesheet validation, config errors) are only recorded there")

    ignored = [t for t in failed if (t.error_action or "").upper() == "IGNORE"]
    if ignored:
        out["ignored_failures"] = (f"{len(ignored)} of the {len(failed)} failed task(s) were ignored (errorStrategy "
                                   "'ignore'): the run went on without their results, whatever its status says")
    if log is not None and tasks and not log.abort_cause and effective_status(sandbox, r)[0] == "OK":
        idle = _idle_processes(log, tasks)
        out["processes_without_tasks"] = _idle_text(log, idle)
        lost = _lost_samples(log, tasks)
        if lost:
            out["samples_lost_between_processes"] = {
                "found": _lost_rows(lost, tasks),
                "note": ("heuristic, compares task tags: no task was ever created for these, so nothing failed and the "
                         "log has no error. Either the step does not apply to them, or their input was dropped on the "
                         "way (join without a matching key, filter, branch)"),
            }
        if idle or lost:
            out["input_file_patterns"] = _input_globs(sandbox, r, log)
        # the first process that got nothing (or too little) is where to look
        out["called_at"] = _call_sites(sandbox, r, log, [ps[0] for ps in lost.values()][:2] + idle[:2])
    unfinished = [t for t in tasks if t.status == "UNFINISHED"]
    if unfinished:
        out["unfinished_tasks"] = (f"{len(unfinished)} (submitted; the log stops before they end, so Nextflow is still "
                                   "running or was killed without writing its final records): "
                                   + clip_line(", ".join(t.name for t in unfinished), 300))
    aborted = [t for t in tasks if t.status == "ABORTED"]
    if aborted:
        out["aborted_tasks"] = (f"{len(aborted)} (killed by Nextflow when the run stopped; not failures of their own): "
                                + clip_line(", ".join(t.name for t in aborted), 300))
    pending = log.stats.get("pendingCount", 0) if log is not None else 0
    if pending:
        out["never_submitted"] = (
            f"{pending} task(s) were still pending when the run stopped (pendingCount in the WorkflowStats line "
            "of .nextflow.log). They were never submitted, so they have no trace row and no work directory, and "
            "their names are not recorded: compare the samples above with the samplesheet to see which are missing")

    summary: dict = {"run": _run_summary(out), "failed_tasks": len(failed), "failed_groups": [],
                     "run_aborted": bool(log is not None and log.abort_cause)}
    known = {t.name for t in tasks}
    unsubmitted = [n for n in (log.process_errors if log is not None else ()) if n not in known]
    if unsubmitted:
        out["failed_before_submission"] = (f"{clip_line(', '.join(unsubmitted), 300)} — the error is about preparing the "
                                           "task (its inputs or directives): no command ran and there is no work "
                                           "directory to look at")
        if not out.get("called_at"):
            out["called_at"] = _call_sites(sandbox, r, log, [split_name(n)[0] for n in unsubmitted[:2]])
    if not failed:
        out["failed_tasks"] = "none" if not unsubmitted else "none that was submitted"
        if notes:
            out["notes"] = notes
        return _report(out, "failed_tasks", summary)

    # group attempts that failed the same way so 300 identical failures cost one block
    groups: dict[tuple, list[Task]] = {}
    for t in failed:
        groups.setdefault((t.process, t.exit), []).append(t)

    def order(t: Task) -> int:
        return int(t.task_id) if t.task_id.isdigit() else 0

    budget = max_tasks
    blocks = []
    for (process, code), members in groups.items():
        members.sort(key=order)
        rep = members[-1]
        names = {t.name for t in members}
        block: dict = {
            "process": process,
            "exit": code if code is not None else "-",
            "failed_attempts": f"{len(members)} ({len(names)} task{'s' if len(names) > 1 else ''})",
            "samples": clip_line(", ".join(dict.fromkeys(t.tag or t.hash or "?" for t in members)), 400),
            "not_run_for": _not_run_for(tasks, process),
        }
        details = []
        if budget > 0:
            details.append(_task_detail(sandbox, r, rep, tail_lines, scheduler, log))
            budget -= 1
        rep_sig = _signature(sandbox, r, rep)
        same, different, unknown = 0, [], 0
        for t in members[:-1][:MAX_COMPARE_PER_GROUP]:
            sig = _signature(sandbox, r, t)
            if sig is None or rep_sig is None:
                unknown += 1
            elif sig == rep_sig:
                same += 1
            else:
                different.append(t)
        skipped = max(0, len(members) - 1 - MAX_COMPARE_PER_GROUP)
        for t in different:
            if budget <= 0:
                break
            details.append(_task_detail(sandbox, r, t, tail_lines, scheduler, log))
            budget -= 1
        if len(members) > 1:
            what = rep_sig[0] if rep_sig else "stderr"
            parts = [f"{same} with the same {what} ending as the task shown" if same else "",
                     f"{len(different)} with a different {what} (shown below if within max_tasks)" if different else "",
                     f"{unknown} whose work dir, .command.err and .command.log were not found" if unknown else "",
                     f"{skipped} not compared" if skipped else ""]
            block["other_attempts"] = "; ".join(p for p in parts if p)
        block["details"] = details
        block["completed_tasks_with_same_inputs"] = _same_inputs(sandbox, r, rep, tasks, tail_lines)
        blocks.append(block)
    out["failed_groups"] = blocks

    if budget <= 0 and sum(len(b["details"]) for b in blocks) < len(failed):
        notes.append(f"details limited to max_tasks={max_tasks}; raise it (max 20) to see more")
    if notes:
        out["notes"] = notes
    summary["failed_groups"] = [{"process": b["process"], "exit": str(b["exit"]),
                                 "failed_attempts": int(b["failed_attempts"].split()[0])} for b in blocks[:MAX_SUMMARY_GROUPS]]
    return _report(out, "failed_tasks", summary, "lower tail_lines or max_tasks")


# -- explain_exit_code -------------------------------------------------------

def explain_exit_code(code: int | str | None, executor: str = "local") -> str:
    return explain_exit_code_report(code, executor).text


def explain_exit_code_report(code: int | str | None, executor: str = "local") -> Report:
    out = exit_codes.explain(code, executor)
    if "error" in out:
        raise InvalidArgument(out["error"])
    summary = {"exit_code": str(out["exit_code"]), "signal": out.get("signal"), "meaning": out["meaning"]}
    return _report(out, "explain_exit_code", summary)


# -- task_resources ----------------------------------------------------------

def task_resources(sandbox: Sandbox, run: str, run_name: str | None = None,
                   threshold: float = 0.8, max_tasks: int = 15) -> str:
    return task_resources_report(sandbox, run, run_name, threshold, max_tasks).text


def task_resources_report(sandbox: Sandbox, run: str, run_name: str | None = None,
                          threshold: float = 0.8, max_tasks: int = 15) -> Report:
    threshold = max(0.1, min(1.0, float(threshold)))
    max_tasks = _clamp(max_tasks, 1, 50)
    r = resolve_run(sandbox, run, run_name)
    out = _run_header(sandbox, r)
    tasks, notes = load_tasks(sandbox, r)
    if not tasks:
        out["tasks"] = "0 (no task was run, or no trace/report/log found for this run)"
        if notes:
            out["notes"] = notes
        return _report(out, "task_resources", {"run": _run_summary(out), "killed_by_signal": 0,
                                               "near_limit": 0, "threshold": threshold})
    result = resources.analyse(tasks, threshold)
    out["tasks"] = _counts_text(Counter(t.status or "?" for t in tasks))
    if not any(t.memory or t.time for t in tasks):
        notes.append("requested memory/time unknown: they are not in the default trace columns and no "
                     "execution_report_*.html was found, so usage cannot be compared with the request")

    def limited(rows: list[dict], label: str) -> list[dict]:
        if len(rows) > max_tasks:
            notes.append(f"{label}: showing {max_tasks} of {len(rows)} (raise max_tasks, max 50)")
        return rows[:max_tasks]

    out["killed_by_signal"] = limited(result["killed"], "killed_by_signal") or "none"
    if result["no_exit"]:
        out["failed_without_exit_status"] = limited(result["no_exit"], "failed_without_exit_status")
        notes.append("failed_without_exit_status: for these tasks `realtime` ends when Nextflow stopped waiting for "
                     "the missing .exitcode (executor.exitReadTimeout), not when the job stopped, "
                     "so it is not compared with the requested time. failed_tasks shows what the scheduler wrote "
                     "in .command.log; the scheduler's accounting has the real elapsed time")
    near = sorted(result["near"], key=lambda row: row["why"], reverse=True)
    out[f"near_limit (>= {threshold:.0%} of request)"] = limited(near, "near_limit") or "none"
    processes = result["by_process"]
    out["by_process"] = processes[:max_tasks]
    if len(processes) > max_tasks:
        notes.append(f"by_process: showing {max_tasks} of {len(processes)} processes: those with failed tasks, "
                     "then those that used the largest share of their request (raise max_tasks, max 50)")
    if any(t.peak_rss is None for t in tasks if resources.signal_for(t.exit) in resources.LIMIT_SIGNALS):
        notes.append("killed tasks have no usage metrics (Nextflow could not collect them), so the trace cannot "
                     "show how close to the limit they got; compare with successful tasks of the same process")
    if result["killed"]:
        notes.append("an exit status of 128+signal shows the task was signalled, not why: see explain_exit_code "
                     "and the task's .command.log / scheduler accounting")
    if notes:
        out["notes"] = notes
    summary = {"run": _run_summary(out), "killed_by_signal": len(result["killed"]),
               "near_limit": len(result["near"]), "threshold": threshold}
    return _report(out, "task_resources", summary, "lower max_tasks")


# -- compare_runs ------------------------------------------------------------

def compare_runs(sandbox: Sandbox, run: str, run_name: str | None = None,
                 baseline: str | None = None, baseline_name: str | None = None) -> str:
    return compare_runs_report(sandbox, run, run_name, baseline, baseline_name).text


def _params(sandbox: Sandbox, run: Run) -> dict | None:
    if run.params_path is None:
        return None
    try:
        data = json.loads(sandbox.read_text(run.params_path, 1024 * 1024)[0])
    except (SandboxError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _resume_note(run: Run, base: Run) -> str | None:
    words = (run.command or "").split()
    if "-resume" not in words:
        return ("this run was not started with -resume, so Nextflow reused nothing, whatever the tasks look like. "
                "The differences below are what would also stop a -resume from reusing them")
    if run.session_id and base.session_id and run.session_id != base.session_id:
        return (f"the two runs belong to different sessions ({base.session_id[:8]} and {run.session_id[:8]}): "
                "-resume continues one session, so this run could not reuse tasks of this baseline")
    return None


def _outcome_changes(tasks: list[Task], old: list[Task]) -> list[str]:
    before = dict.fromkeys(t.name for t in old)
    now: dict[str, None] = dict.fromkeys(t.name for t in tasks)

    def names(ts: list[Task], failed: bool) -> set[str]:
        ok = {t.name for t in ts if t.status in compare.REUSABLE and not t.failed}
        return {t.name for t in ts if t.failed} - ok if failed else ok      # a retry that worked is a success
    ok_now, ok_before, bad_now, bad_before = names(tasks, False), names(old, False), names(tasks, True), names(old, True)
    broke = [n for n in now if n in bad_now and n in ok_before]
    fixed = [n for n in now if n in ok_now and n in bad_before]
    gone = [n for n in before if n not in now]
    rows = []
    for label, which in (("failed now, succeeded in the baseline", broke),
                         ("succeeded now, failed in the baseline", fixed),
                         ("in the baseline only", gone)):
        if which:
            rows.append(f"{label}: {len(which)} ({clip_line(', '.join(which), 250)})")
    return rows


def compare_runs_report(sandbox: Sandbox, run: str, run_name: str | None = None,
                        baseline: str | None = None, baseline_name: str | None = None) -> Report:
    r = resolve_run(sandbox, run, run_name)
    if baseline or baseline_name:
        base = resolve_run(sandbox, baseline or run, baseline_name)
    else:
        found = previous_run(sandbox, r)
        if found is None:
            raise InvalidArgument("no earlier run in this launch directory; give `baseline` (another launch directory) "
                                  "or `baseline_name`")
        base = found
    if base.name == r.name and base.launch_dir == r.launch_dir:
        raise InvalidArgument("the run and the baseline are the same run")

    out: dict = {"run": None, "baseline": None}
    summary: dict = {}
    for label, which in (("run", r), ("baseline", base)):
        head = _run_header(sandbox, which)
        out[label] = head
    tasks, notes = load_tasks(sandbox, r)
    old, _ = load_tasks(sandbox, base)
    for head, ts in ((out["run"], tasks), (out["baseline"], old)):
        head["tasks"] = _counts_text(Counter(t.status or "?" for t in ts)) or "0 (no task was run)"
    out["resume"] = _resume_note(r, base)
    if not tasks:
        notes.append("the run has no task: it ended before any was submitted (see failed_tasks)")
    out["run_differences"] = compare.run_differences(sandbox, r, base, (_params(sandbox, base), _params(sandbox, r))) or \
        "none in command line, revision, Nextflow version, profile or work directory"
    if old and tasks:
        out["outcome_changes"] = _outcome_changes(tasks, old)

    diffs = compare.compare_tasks(sandbox, r, base, tasks, old)
    resumed = out["resume"] is None
    reasons: Counter = Counter()
    rows = []
    for d in diffs:
        row: dict = {"process": d.process, **({"tasks": d.tasks} if not resumed else {"reused": f"{d.reused} of {d.tasks}"})}
        whys = []
        for kind, text in compare.KINDS.items():
            hits = d.findings.get(kind)
            if not hits:
                continue
            reasons[kind] += len(hits)
            names = clip_line(", ".join(compare.label(t) for t, _ in hits), 200)
            why: dict = {"reason": f"{text} — {len(hits)} of {d.tasks - d.reused} task(s)"
                                   + (f": {names}" if len(hits) < d.tasks - d.reused or len(hits) <= 5 else "")}
            t, detail = hits[0]
            if detail:
                why["example"] = f"{compare.label(t)}:" + ("\n" if "\n" in detail else " ") + detail
            whys.append(why)
        row["not_reused_because" if resumed else "differences"] = whys
        if d.not_compared:
            row["not_compared"] = f"{d.not_compared} (beyond the limit, or their work directory was not found)"
        rows.append(row)
    # processes where something was re-run for a reason of its own come first, then the
    # consequences, then those that were reused completely (one line for all of them)
    complete = [row["process"] for row, d in zip(rows, diffs) if d.reused == d.tasks]
    effects = [d for d in diffs if d.findings and set(d.findings) <= compare.CONSEQUENCES]
    new = [d for d in diffs if set(d.findings) == {"new"} and not d.reused]
    # without a -resume there was nothing to reuse, so "no difference" needs no explanation
    same = [d for d in diffs if set(d.findings) == {"undetermined"} and not resumed]
    causes = [(row, d) for row, d in zip(rows, diffs)
              if d.reused != d.tasks and d not in effects and d not in new and d not in same]
    causes.sort(key=lambda pair: not set(pair[1].findings) - compare.CONSEQUENCES - {"undetermined"})
    out["processes"] = [row for row, _ in causes] or (
        "every task was reused" if tasks and not effects and not new and not same else None)
    if same:
        out["no_difference_found"] = (f"{len(same)} processes (command, container, input files): "
                                      + clip_line(", ".join(d.process for d in same), 400))
    if new:
        out["new_processes"] = (f"{len(new)} with no task in the baseline: "
                                + clip_line(", ".join(f"{d.process} ({d.tasks})" for d in new), 500))
    if effects:
        out["consequences_only"] = {
            "processes": [f"{d.process}: {d.reused} of {d.tasks} reused, e.g. {compare.label(t)}: {detail}"
                          for d in effects[:MAX_EFFECTS] for t, detail in [next(iter(d.findings.values()))[0]]]
            + ([f"…[{len(effects) - MAX_EFFECTS} more: "
                + clip_line(", ".join(d.process for d in effects[MAX_EFFECTS:]), 300) + "]"] if len(effects) > MAX_EFFECTS else []),
            "note": "only " + "; or ".join(compare.KINDS[k] for k in ("upstream", "staged_again")
                                           if any(k in d.findings for d in effects)),
        }
    if complete:
        out["reused_completely"] = f"{len(complete)} processes: {clip_line(', '.join(complete), 400)}"
    if reasons.get("undetermined") and resumed:
        notes.append("undetermined: what else goes into the hash cannot be read from these files: values used only in "
                     "directives or not at all, scripts in bin/, conda/module/Spack settings, the cache mode, `cache false`, "
                     "an input restored with an older date. Running with `-dump-hashes json` writes what was hashed to the log")
    if reasons.get("input_modified"):
        notes.append("input_modified: a changed date is enough, the content may be identical (the default cache mode "
                     "hashes path, size and date; `cache 'lenient'` ignores the date)")
    if notes:
        out["notes"] = list(dict.fromkeys(notes))
    summary.update(run=_run_summary(out["run"]), baseline=_run_summary(out["baseline"]),
                   reused=sum(d.reused for d in diffs), not_reused=sum(d.tasks - d.reused for d in diffs),
                   reasons=dict(reasons))
    return _report(out, "compare_runs", summary, "compare two runs of fewer processes")
