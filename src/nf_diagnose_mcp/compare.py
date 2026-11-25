"""What changed between two runs, and why tasks were run again instead of reused.

Nextflow reuses a task when its hash is the same, and the hash is not readable
from the files a run leaves (unless it ran with ``-dump-hashes``). What went into
the hash mostly is: the script, the container and the input files. So each task
is compared with the task of the same name in the earlier run, and what differs
is reported. A difference found this way is enough to explain a re-run; finding
none does not mean there was none, and the result says so.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from pathlib import Path

from .runs import Run
from .sandbox import Sandbox, SandboxError
from .tasks import Task, locate_workdir, read_wrapper_facts, short_hash, staged_inputs
from .textutil import clip_line

MAX_PER_PROCESS = 60        # tasks compared on disk, per process
MAX_COMPARED = 600          # and in total
MAX_SCRIPT_BYTES = 256 * 1024

REUSABLE = {"COMPLETED", "CACHED"}
NOT_RERUN = {"CACHED"}
# kinds that explain nothing by themselves: something else made these tasks run again
CONSEQUENCES = {"upstream", "staged_again"}
_STAGE_DIR = re.compile(r"/stage-[0-9a-f]{8}-[0-9a-f-]+/")

# reason kinds, in the order they are shown
KINDS = {
    "new": "no task with this name in the baseline",
    "not_ok_before": "the task did not succeed in the baseline, so there was nothing to reuse",
    "workdir_gone": "the work directory of the baseline task is not on disk (cleaned?), so it could not be reused or compared",
    "command": "the command changed",
    "container": "the container changed",
    "inputs_set": "it is given different input files",
    "input_modified": "an input file was modified after the baseline task was submitted (same path)",
    "bin_script": "a script in bin/ that the command uses was modified after the baseline task was submitted",
    "staged_again": "a remote input was downloaded again, to another staging directory (each session has its own)",
    "upstream": "consequence: an input is the output of a task that was itself run again",
    "launch": "launched with different container options or scheduler directives (does not stop -resume from reusing it, "
              "but can change whether it succeeds)",
    "undetermined": "no difference found in command, container or input files",
}


@dataclass
class Finding:
    kind: str
    detail: str = ""


@dataclass
class ProcessDiff:
    process: str
    tasks: int = 0
    reused: int = 0
    findings: dict[str, list[tuple[Task, str]]] = field(default_factory=dict)
    not_compared: int = 0


def _script(sandbox: Sandbox, workdir: Path) -> list[str] | None:
    path = workdir / ".command.sh"
    if not sandbox.is_file(path):
        return None
    try:
        return sandbox.read_text(path, MAX_SCRIPT_BYTES)[0].splitlines()
    except SandboxError:
        return None


def diff_lines(old: list[str], new: list[str], limit: int = 8) -> str:
    """The changed lines only, '-' for the baseline and '+' for this run."""
    lines = [clip_line(l, 220) for l in difflib.unified_diff(old, new, lineterm="", n=0)
             if l[:1] in "+-" and not l.startswith(("+++", "---"))]
    if len(lines) > limit:
        lines = lines[:limit] + [f"…[{len(lines) - limit} more changed lines]"]
    return "\n".join(lines)


def container_image(facts: dict) -> str | None:
    """The image is the last word of the container command."""
    words = (facts.get("container") or "").split()
    return words[-1] if words else None


def launch_options(facts: dict) -> list[str]:
    """Container options and scheduler directives, without the paths (they always differ)."""
    words = (facts.get("container") or "").split()[:-1]
    lines = [" ".join(words)] if words else []
    lines += [d for d in facts.get("scheduler_directives", []) if not re.match(r"#\S+ -(?:o|e|J|N|D)\b", d)]
    return [re.sub(r"(?<![\w.])/\S+", "<PATH>", line) for line in lines]


def _producer(source: str, by_hash: dict[str | None, Task]) -> Task | None:
    """The task that wrote this file, when it is in a task's work directory."""
    parts = Path(source).parts
    for i in range(len(parts) - 1):
        if re.fullmatch(r"[0-9a-f]{2}", parts[i]) and re.fullmatch(r"[0-9a-f]{30}", parts[i + 1]):
            return by_hash.get(f"{parts[i]}/{parts[i + 1][:6]}")
    return None


def label(t: Task) -> str:
    """The sample, or the full name when the tag is only Nextflow's counter."""
    return t.tag if t.tag and not t.tag.isdigit() else t.name


def _tail(path: str) -> str:
    parts = path.rstrip("/").split("/")
    return path if len(parts) <= 3 else "…/" + "/".join(parts[-2:])


def _input_findings(sandbox: Sandbox, before: Path, after: Path, relocated: bool,
                    by_hash: dict[str | None, Task], old_by_hash: dict[str | None, Task]) -> list[Finding]:
    old, new = dict(staged_inputs(sandbox, before)), dict(staged_inputs(sandbox, after))
    upstream, changed, modified, staged = [], [], [], []
    since = None if relocated else sandbox.mtime(before / ".command.run")
    for name, source in new.items():
        if name not in old:
            changed.append(f"+ {name} <- {_tail(source)}")
        elif source != old[name]:
            task, was = _producer(source, by_hash), _producer(old[name], old_by_hash)
            if task is not None and was is not None and task.name == was.name and task.status not in NOT_RERUN:
                upstream.append(f"{name} from {task.name}")
            elif _STAGE_DIR.search(source) and _STAGE_DIR.search(old[name]) and Path(source).name == Path(old[name]).name:
                staged.append(name)
            else:
                changed.append(f"{name}: {_tail(old[name])} -> {_tail(source)}")
        elif since is not None:
            when = sandbox.mtime(source)
            if when is not None and when > since:
                modified.append(_tail(source))
    changed += [f"- {name} <- {_tail(source)}" for name, source in old.items() if name not in new]
    out = []
    for kind, rows in (("inputs_set", changed), ("input_modified", modified), ("staged_again", staged), ("upstream", upstream)):
        if rows:
            out.append(Finding(kind, "; ".join(rows[:3]) + (f" (+{len(rows) - 3} more)" if len(rows) > 3 else "")))
    return out


def bin_scripts(sandbox: Sandbox, run: Run) -> dict[str, float]:
    """Name -> modification time of the pipeline's own scripts (bin/ next to the main
    script), which Nextflow puts in the hash of the tasks that call them."""
    log = run.log(sandbox)
    main = log.scripts.get("Main") if log is not None else None
    if main is None:
        return {}
    folder = Path(main).parent / "bin"
    if not sandbox.is_dir(folder):
        return {}
    times = {n: sandbox.mtime(folder / n) for n in sandbox.listdir(folder)[:500]}
    return {n: t for n, t in times.items() if t is not None}


def compare_task(sandbox: Sandbox, run: Run, base: Run, task: Task, before: Task,
                 by_hash: dict[str | None, Task], old_by_hash: dict[str | None, Task]) -> list[Finding] | None:
    """Why `task` is not `before`. None if this run's own directory cannot be read."""
    new_dir = locate_workdir(sandbox, run, task)
    if new_dir is None:
        return None
    old_dir = locate_workdir(sandbox, base, before)
    if old_dir is None:
        return [Finding("workdir_gone")]
    # modification times mean nothing in a copied work directory
    relocated = not (before.workdir and Path(before.workdir) == old_dir)
    findings: list[Finding] = []
    old, new = _script(sandbox, old_dir), _script(sandbox, new_dir)
    if old is not None and new is not None and old != new:
        findings.append(Finding("command", diff_lines(old, new)))
    old_facts, new_facts = read_wrapper_facts(sandbox, old_dir), read_wrapper_facts(sandbox, new_dir)
    images = container_image(old_facts), container_image(new_facts)
    # only the file name of an image on disk: its directory belongs to the launch
    names = [(image or "").rsplit("/", 1)[-1] for image in images]
    if names[0] != names[1]:
        findings.append(Finding("container", f"{images[0] or 'none'} -> {images[1] or 'none'}"))
    findings += _input_findings(sandbox, old_dir, new_dir, relocated, by_hash, old_by_hash)
    since = None if relocated else sandbox.mtime(old_dir / ".command.run")
    if since is not None and new:
        edited = [n for n, when in bin_scripts(sandbox, run).items()
                  if when > since and re.search(rf"(?<![\w.-]){re.escape(n)}(?![\w.-])", "\n".join(new))]
        if edited:
            findings.append(Finding("bin_script", ", ".join(edited[:5])))
    launch = diff_lines(launch_options(old_facts), launch_options(new_facts))
    if not findings:
        why = " (modification times not compared: the work directory was moved or copied)" if relocated else ""
        findings.append(Finding("undetermined", why.strip()))
    if launch:
        findings.append(Finding("launch", launch))
    return findings


def _pairs(sandbox: Sandbox, run: Run, base: Run, tasks: list[Task], old: list[Task]) -> dict[int, Task]:
    """id(task) -> the baseline task with the same name.

    A process without a `tag` numbers its tasks, and the numbers follow the order of
    arrival, which changes between runs: those are paired by command and inputs first.
    """
    last: dict[str, Task] = {}
    for t in old:
        prev = last.get(t.name)
        # with several attempts under one name, the successful one is what can be reused
        if prev is None or prev.status not in REUSABLE or (t.status in REUSABLE and not t.failed):
            last[t.name] = t
    pairs = {id(t): last[t.name] for t in tasks if t.name in last}
    numbered = [t for t in tasks if (t.tag or "").isdigit() and t.status not in NOT_RERUN]
    if 0 < len(numbered) <= MAX_COMPARED:
        def content(r: Run, t: Task):
            d = locate_workdir(sandbox, r, t)
            if d is None:
                return None
            # not the source paths: those of a task that was run again always differ
            return t.process, tuple(_script(sandbox, d) or ()), tuple(sorted(n for n, _ in staged_inputs(sandbox, d)))
        known: dict[tuple, list[Task]] = {}
        for t in last.values():
            if (t.tag or "").isdigit():
                key = content(base, t)
                if key is not None:
                    known.setdefault(key, []).append(t)
        for t in numbered:
            match = known.get(content(run, t))
            if match:
                same = next((m for m in match if m.name == t.name), match[0])
                match.remove(same)
                pairs[id(t)] = same
    return pairs


def compare_tasks(sandbox: Sandbox, run: Run, base: Run, tasks: list[Task], old: list[Task]) -> list[ProcessDiff]:
    by_hash = {t.hash or short_hash(t.workdir): t for t in tasks}
    old_by_hash = {t.hash or short_hash(t.workdir): t for t in old}
    pairs = _pairs(sandbox, run, base, tasks, old)
    out: dict[str, ProcessDiff] = {}
    compared = 0
    seen: set[str] = set()
    for t in tasks:
        d = out.setdefault(t.process or t.name, ProcessDiff(t.process or t.name))
        if t.status not in NOT_RERUN and t.name in seen:
            continue        # a retry: the first attempt is the one that was not reused
        seen.add(t.name)
        d.tasks += 1
        if t.status in NOT_RERUN:
            d.reused += 1
            continue
        before = pairs.get(id(t))
        if before is None:
            findings: list[Finding] | None = [Finding("new")]
        elif before.status not in REUSABLE or before.failed:
            findings = [Finding("not_ok_before", f"{before.status}, exit {before.exit if before.exit is not None else '-'}")]
        elif compared >= MAX_COMPARED or d.tasks - d.reused > MAX_PER_PROCESS:
            d.not_compared += 1
            continue
        else:
            compared += 1
            findings = compare_task(sandbox, run, base, t, before, by_hash, old_by_hash)
        if findings is None:
            d.not_compared += 1
            continue
        for f in findings:
            d.findings.setdefault(f.kind, []).append((t, f.detail))
    return list(out.values())


def run_differences(sandbox: Sandbox, run: Run, base: Run, params: tuple[dict | None, dict | None]) -> list[str]:
    """Differences between the two launches themselves."""
    rows: list[str] = []

    def add(label: str, old, new) -> None:
        if old != new:
            rows.append(f"{label}: {clip_line(str(old or '-'), 200)} -> {clip_line(str(new or '-'), 200)}")

    old_log, new_log = base.log(sandbox), run.log(sandbox)
    add("command line", base.command, run.command)
    add("pipeline revision / script id", base.revision, run.revision)
    if old_log is not None and new_log is not None:
        add("nextflow version", old_log.nextflow_version, new_log.nextflow_version)
        add("pipeline version", old_log.pipeline_version, new_log.pipeline_version)
        add("work directory", old_log.work_dir, new_log.work_dir)
        add("executor", ", ".join(old_log.executors), ", ".join(new_log.executors))
        for key in ("profile", "containerEngine"):
            add(key, old_log.summary.get(key), new_log.summary.get(key))
        files = [[f.strip() for f in (log.summary.get("configFiles") or "").split(",") if f.strip()]
                 for log in (old_log, new_log)]
        for label, mine, other in (("config file only in the baseline", *files), ("config file only in this run", *files[::-1])):
            only = [f for f in mine if f not in other]
            if only:
                rows.append(f"{label}: {clip_line(', '.join(only), 300)}")
    old, new = params
    if old is not None and new is not None:
        for key in sorted(old.keys() | new.keys()):
            if key != "trace_report_suffix":      # nf-core's timestamp, different on every run
                add(f"params.{key}", old.get(key), new.get(key))
    return rows
