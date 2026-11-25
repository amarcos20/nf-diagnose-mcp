"""Parser for ``.nextflow.log``.

Works on the default (DEBUG-to-file) log that every Nextflow run writes.
Timestamps are locale dependent (``nov.-11``, ``Nov-11``), so they are used
only to recognise where a record starts, never parsed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .sandbox import Sandbox, SandboxError
from .textutil import strip_ansi

MAX_LOG_BYTES = 200 * 1024 * 1024
MAX_RECORD_LINES = 60
MAX_KEPT_RECORDS = 40
MAX_PROCESS_ERRORS = 200
MAX_CAUSE_LINES = 8

_RECORD = re.compile(
    r"^\S{2,12}-\d{1,2} \d\d:\d\d:\d\d\.\d{3} \[(?P<thread>.*?)\] (?P<level>[A-Z]+)\s+(?P<logger>\S+) - (?P<msg>.*)$"
)
_TASK = re.compile(
    r"TaskHandler\[(?:jobId: (?P<job_id>[^;]*); )?id: (?P<id>\d+); name: (?P<name>.*?); status: (?P<status>\w+); "
    r"exit: (?P<exit>\S+); error: (?P<error>.*?); workDir: (?P<workdir>[^\s\]]+)"
)
_SUBMIT = re.compile(r"^\[(?P<hash>\w\w/\w{6})\] (?:Re-)?[Ss]ubmitted process > (?P<name>.*)$")
# a task whose results were reused (-resume, or a storeDir)
_CACHED = re.compile(r"^\[(?P<hash>\w\w/\w{6}|skipping)\s*\] (?:Cached|Stored) process > (?P<name>.*)$")
# what Nextflow did about a failed task, when it did not end the run
_NOTE = re.compile(r"^\[(?P<hash>\w\w/\w{6})\] NOTE: .* -- (?P<action>Error is ignored|Execution is retried)")
_CONDITION_TASK = re.compile(r"^\s+task: name=(?P<name>.*); work-dir=(?P<workdir>\S+)")
_CONDITION_ERROR = re.compile(r"^\s+error \[(?P<cls>[\w.$]+)\]: (?P<text>.*)$")
_SCRIPT_FILE = re.compile(r"^\s+(\S+): (\S.*)$")
_SCRIPT_FRAME = re.compile(r"\((?P<script>Main|_nf_script_\w+|Script_\w+|_nf_config_\w+):(?P<line>\d+)\)\s*$")
_PROCESS_ERROR = re.compile(r"^Error executing process > '(?P<name>.*)'\s*$")
_STATS = re.compile(r"WorkflowStats\[(?P<body>[^\]]*)\]")
_SUMMARY_KEY = re.compile(r"^\s{2}(\w+)\s*: (.*)$")
_BANNER = re.compile(r"^\s*([\w.-]+/[\w.-]+) (v?\d+\.\d+[\w.-]*)\s*$")
_SUMMARY_KEYS = {
    "runName", "containerEngine", "launchDir", "workDir", "projectDir",
    "profile", "configFiles", "outdir", "revision", "input",
}


_GLOB = re.compile(r"^files for syntax: glob; folder: (?P<folder>.*?); pattern: (?P<pattern>.*?); options: ")


@dataclass
class LogRecord:
    level: str
    logger: str
    lines: list[str]
    dropped_lines: int = 0

    @property
    def first(self) -> str:
        return self.lines[0] if self.lines else ""


@dataclass
class LogInfo:
    path: str
    run_name: str | None = None
    session_id: str | None = None
    command: str | None = None
    nextflow_version: str | None = None
    work_dir: str | None = None
    executors: list[str] = field(default_factory=list)
    pipeline: str | None = None
    pipeline_version: str | None = None
    summary: dict[str, str] = field(default_factory=dict)
    abort_cause: list[str] = field(default_factory=list)
    errors: list[LogRecord] = field(default_factory=list)
    warnings: list[LogRecord] = field(default_factory=list)
    dropped_records: int = 0
    tasks: dict[str, dict[str, str]] = field(default_factory=dict)
    hash_by_name: dict[str, list[str]] = field(default_factory=dict)
    # task name -> the 'Caused by:' block of its "Error executing process" record (last one wins)
    process_errors: dict[str, list[str]] = field(default_factory=dict)
    validated_files: list[str] = field(default_factory=list)   # nf-schema "Started validating <path>"
    stats: dict[str, int] = field(default_factory=dict)
    cached: dict[str, str] = field(default_factory=dict)       # hash -> name of a task that was not run again
    submitted: dict[str, str] = field(default_factory=dict)    # hash -> name
    # work dir -> (exception class, message): every task failure Nextflow handled,
    # including those with exit status 0 (e.g. a declared output that was not produced)
    task_errors: dict[str, tuple[str, str]] = field(default_factory=dict)
    actions: dict[str, str] = field(default_factory=dict)      # hash -> IGNORE / RETRY
    processes: list[str] = field(default_factory=list)         # processes the workflow started
    task_order: dict[str, None] = field(default_factory=dict)  # task names, as first submitted or found cached
    globs: list[tuple[str, str]] = field(default_factory=list)  # (folder, pattern) the workflow looked files up with
    scripts: dict[str, str] = field(default_factory=dict)      # script class -> source file
    completed: bool = False
    truncated: bool = False


def _caused_by(lines: list[str]) -> list[str]:
    """The paragraph under 'Caused by:' in an "Error executing process" record."""
    cause: list[str] = []
    inside = False
    for line in lines:
        if not inside:
            inside = line.strip() == "Caused by:"
        elif line.strip():
            if len(cause) < MAX_CAUSE_LINES:
                cause.append(line.strip())
        elif cause:
            break
    return cause


def java_frame(line: str) -> bool:
    return line.startswith(("\tat ", "\t... "))


def script_locations(info: LogInfo, lines: list[str]) -> list[tuple[str, int]]:
    """(source file, line) for the frames of a stack trace that are in a pipeline
    script: the only part of a Java stack trace that says where the error is."""
    found: dict[tuple[str, int], None] = {}
    for line in lines:
        m = _SCRIPT_FRAME.search(line) if java_frame(line) else None
        if m:
            name = m.group("script")
            source = info.scripts.get(name) or ("main script" if name == "Main" else name)
            found.setdefault((source, int(m.group("line"))), None)
    return list(found)


def parse_stats(body: str) -> dict[str, int]:
    """The counters of a ``WorkflowStats[...]`` line."""
    stats: dict[str, int] = {}
    for part in body.split(";"):
        key, _, value = part.strip().partition("=")
        if value.isdigit():
            stats[key] = int(value)
    return stats


def tail_stats(sandbox: Sandbox, path, max_bytes: int = 128 * 1024) -> dict[str, int]:
    """The final task counters of a run, without parsing the whole log. Empty if not there."""
    try:
        text, _ = sandbox.read_text(path, max_bytes, tail=True)
    except SandboxError:
        return {}
    matches = _STATS.findall(text)
    return parse_stats(matches[-1]) if matches else {}


def parse_log(sandbox: Sandbox, path, max_bytes: int = MAX_LOG_BYTES) -> LogInfo:
    info = LogInfo(path=str(path))
    try:
        info.truncated = sandbox.size(path) > max_bytes
    except OSError:
        pass

    current: LogRecord | None = None
    in_abort = False
    condition_dir: str | None = None

    def finish(record: LogRecord | None) -> None:
        if record is None:
            return
        if record.first == "Operation aborted" and not info.abort_cause and len(record.lines) > 1:
            # a run refused before it started (unknown profile, missing file...): only a DEBUG record
            lines = [l for l in record.lines[1:] if not java_frame(l)]
            lines[0] = re.sub(r"^nextflow\.exception\.\w+: ", "", lines[0]) if lines else ""
            info.abort_cause = lines
        if record.level not in ("ERROR", "WARN"):
            return
        while record.lines and not record.lines[-1].strip():
            record.lines.pop()
        pm = _PROCESS_ERROR.match(record.first) if record.level == "ERROR" else None
        if pm and (pm.group("name") in info.process_errors or len(info.process_errors) < MAX_PROCESS_ERRORS):
            cause = _caused_by(record.lines)
            if cause:
                info.process_errors[pm.group("name")] = cause
        bucket = info.errors if record.level == "ERROR" else info.warnings
        if len(bucket) < MAX_KEPT_RECORDS:
            bucket.append(record)
        else:
            info.dropped_records += 1

    for raw in sandbox.iter_lines(path, max_bytes):
        line = strip_ansi(raw)
        m = _RECORD.match(line)
        if not m:
            # continuation of the previous record
            if in_abort:
                info.abort_cause.append(line)
            if current is not None:
                if current.first.startswith("Handling unexpected condition for"):
                    tm = _CONDITION_TASK.match(line)
                    em = _CONDITION_ERROR.match(line)
                    if tm:
                        condition_dir = tm.group("workdir")
                    elif em and condition_dir:
                        info.task_errors[condition_dir] = (em.group("cls").rsplit(".", 1)[-1], em.group("text"))
                        condition_dir = None
                elif current.first.startswith("Parsed script files"):
                    fm = _SCRIPT_FILE.match(line)
                    if fm and len(info.scripts) < 2000:
                        info.scripts[fm.group(1)] = fm.group(2)
                if len(current.lines) < MAX_RECORD_LINES:
                    current.lines.append(line)
                else:
                    current.dropped_lines += 1
            vm = re.match(r"^\s+Version: (\S+) build", line)
            if vm and not info.nextflow_version:
                info.nextflow_version = vm.group(1)
            km = _SUMMARY_KEY.match(line)
            if km and km.group(1) in _SUMMARY_KEYS:
                info.summary.setdefault(km.group(1), km.group(2).strip())
            bm = _BANNER.match(line)
            if bm and not info.pipeline:
                info.pipeline, info.pipeline_version = bm.group(1), bm.group(2)
            continue

        finish(current)
        in_abort = False
        level, logger, msg = m.group("level"), m.group("logger"), m.group("msg")
        current = LogRecord(level, logger, [msg])

        if msg.startswith("$> "):
            info.command = info.command or msg[3:].strip()
        elif msg.startswith("Session UUID: "):
            info.session_id = msg.split(": ", 1)[1].strip()
        elif msg.startswith("Run name: "):
            info.run_name = msg.split(": ", 1)[1].strip()
        elif msg.startswith("Work-dir: "):
            info.work_dir = msg.split(": ", 1)[1].split(" [")[0].strip()
        elif msg.startswith("[warm up] executor > "):
            name = msg.rsplit("> ", 1)[1].strip()
            if name not in info.executors:
                info.executors.append(name)
        elif msg.startswith("Session aborted -- Cause: "):
            info.abort_cause = [msg.split("Cause: ", 1)[1]]
            in_abort = True
        elif msg.startswith("files for syntax: glob; "):
            gm = _GLOB.match(msg)
            if gm and gm.groups() not in info.globs and len(info.globs) < 20:
                info.globs.append((gm.group("folder"), gm.group("pattern")))
        elif msg.startswith("Started validating "):
            if len(info.validated_files) < 20:
                info.validated_files.append(msg[len("Started validating "):].strip())
        elif "Execution complete -- Goodbye" in msg:
            info.completed = True
        elif "TaskHandler[" in msg and "Task completed" in msg:
            tm = _TASK.search(msg)
            if tm:
                info.tasks[tm.group("id")] = tm.groupdict()
        elif "WorkflowStats[" in msg:
            sm = _STATS.search(msg)
            if sm:
                info.stats.update(parse_stats(sm.group("body")))
        elif msg.startswith("Starting process > "):
            name = msg.split("> ", 1)[1].strip()
            if name not in info.processes:
                info.processes.append(name)
        else:
            sub = _SUBMIT.match(msg)
            cached = None if sub else _CACHED.match(msg)
            note = None if sub or cached else _NOTE.match(msg)
            if sub:
                info.hash_by_name.setdefault(sub.group("name"), []).append(sub.group("hash"))
                info.submitted[sub.group("hash")] = sub.group("name")
                info.task_order.setdefault(sub.group("name"))
            elif cached:
                key = cached.group("hash")
                info.task_order.setdefault(cached.group("name"))
                info.cached[key if key != "skipping" else f"skipping:{cached.group('name')}"] = cached.group("name")
            elif note:
                info.actions[note.group("hash")] = "IGNORE" if "ignored" in note.group("action") else "RETRY"
    finish(current)
    while info.abort_cause and not info.abort_cause[-1].strip():
        info.abort_cause.pop()
    return info
