# nf-diagnose-mcp

A read-only [MCP](https://modelcontextprotocol.io) server that helps an AI
assistant work out why a Nextflow / nf-core run failed, from the files the run
left on disk.

It does not run Nextflow, does not re-run tasks and does not change anything.
It reads `.nextflow/history`, `.nextflow.log`, `pipeline_info/` and the task
work directories, and returns the evidence a diagnosis needs in a few
kilobytes of text: which tasks failed, with what exit status, the command,
the limits that were actually enforced, and the relevant end of the task's
output.

Status: v0.1.0. Developed and tested against real `nf-core/demo` runs on a
workstation (local executor, Apptainer) and on one SLURM cluster
(Singularity), and small pipelines that are not nf-core. See [Limitations](#limitations) for what has not been tested.

## Contents

- [Install](#install)
- [Connect it to a client](#connect-it-to-a-client)
- [How it works](#how-it-works)
- [Tools](#tools)
- [Prompt and resources](#prompt-and-resources)
- [What it reads](#what-it-reads)
- [Safety model](#safety-model)
- [Output limits](#output-limits)
- [Limitations](#limitations)
- [Development](#development)

## Install

Requires Python 3.10 or newer. The package is not published on PyPI; install it from a
clone:

```bash
git clone https://github.com/amarcos20/nf-diagnose-mcp.git
cd nf-diagnose-mcp
python -m venv .venv
.venv/bin/pip install -e .
```

This installs the `nf-diagnose-mcp` command. Its only dependency is the
official `mcp` Python SDK (1.30 or newer; `pydantic` and `anyio` come with it).

## Connect it to a client

The server speaks MCP over stdio. It takes the directories it may read as
arguments:

```bash
nf-diagnose-mcp /path/to/runs /another/root
```

The allowed directories are taken from, in this order:

1. the arguments;
2. `$NF_DIAGNOSE_ROOTS` (separated by `:`);
3. the client's [roots](https://modelcontextprotocol.io/specification/2025-06-18/client/roots),
   asked on every call, so a client that changes them is followed. Only local
   `file://` roots are used; if the client offers none, the call fails rather
   than reading anything else;
4. the current directory, if the client does not support roots.

Relative paths passed to the tools are resolved against the first root.

**Claude Code.** Put this in `.mcp.json` at the root of the project that holds
your runs (the file in this repository does the same for the fixtures):

```json
{
  "mcpServers": {
    "nf-diagnose": {
      "command": "/path/to/nf-diagnose-mcp/.venv/bin/nf-diagnose-mcp",
      "args": ["/path/to/runs"]
    }
  }
}
```

**Other MCP clients** take the same command and arguments in their own server
configuration.

Then ask, for example, "why did my last run in `rnaseq-2026-11/` fail?".

The server never writes files, so a diagnosis exists only in the conversation
with your assistant. To keep one, ask the assistant to save it ("write this
diagnosis to `diagnosis.md`"): it will use its own file tools, in a location
you choose.

## How it works

A black-and-white diagram with the reason for every design choice is in [`ARCHITECTURE.pdf`](ARCHITECTURE.pdf).

The assistant calls one of five tools over stdio. Each tool reads the run's
files through the sandbox and returns bounded text plus a small
summary; nothing flows back to the disk. The server also offers one prompt
and the exit-code explanations as resources.

```mermaid
flowchart LR
    client["MCP client<br/>(Claude Code, …)"]

    subgraph server["nf-diagnose-mcp (stdio)"]
        direction TB
        lr["list_runs"]
        ft["failed_tasks"]
        ee["explain_exit_code"]
        tr["task_resources"]
        cr["compare_runs"]
        pr["prompt: diagnose_run"]
        rs["resources:<br/>nf-diagnose://exit-codes/…"]
        sb{{"Sandbox<br/>allowed roots only,<br/>read-only"}}
    end

    subgraph disk["Run files on disk"]
        direction TB
        hist[".nextflow/history"]
        log[".nextflow.log*"]
        pi["pipeline_info/<br/>report + trace"]
        work["work/xx/yyyy…/<br/>.command.*  .exitcode"]
        sheet["samplesheet<br/>(named in a validation error)"]
    end

    kb[("Built-in exit-code<br/>knowledge + sources")]

    client -- "tool call, prompt,<br/>resource read" --> server
    server -- "text + summary in _meta,<br/>or isError" --> client
    server -. "roots/list (only if no<br/>roots on the command line)" .-> client
    lr & ft & tr & cr --> sb
    ee & rs --> kb
    ft -. "exit meaning" .-> kb
    sb --> hist & log & pi & work & sheet
```

The intended diagnosis flow:

```mermaid
flowchart LR
    A["list_runs<br/>which run?"] --> B["failed_tasks<br/>what failed, with evidence"]
    B --> C["explain_exit_code<br/>what the status means"]
    B --> D["task_resources<br/>memory / time suspected?"]
    B --> E["compare_runs<br/>it worked before, or<br/>-resume re-ran tasks?"]
    C -.-> D
```

Inside the package, every module that needs a file goes through
`sandbox.py`:

```mermaid
flowchart TD
    server["server.py<br/>MCP wiring, roots, prompt,<br/>resources, CLI"] --> tools["tools.py<br/>the five tools"]
    server --> schema["schema.py<br/>summary schemas"]
    server --> sandbox

    tools --> runs["runs.py<br/>find runs, match trace/report"]
    tools --> tasks["tasks.py<br/>task tables, work-dir evidence"]
    tools --> resources["resources.py<br/>requested vs used"]
    tools --> compare["compare.py<br/>two runs, task by task"]
    tools --> exit["exit_codes.py<br/>meanings + sources"]
    tools --> textutil["textutil.py<br/>clip, render, limits"]

    runs --> nflog["nflog.py<br/>.nextflow.log parser"]
    tasks --> runs
    compare --> tasks
    resources --> tasks
    resources --> exit

    runs & tasks & nflog & tools --> sandbox{{"sandbox.py<br/>only filesystem access"}}
    sandbox --> fs[("allowed roots")]
```

## Tools

All five tools are read-only and return plain, YAML-like text for the
assistant. The text is the evidence. Each result also carries a small summary
for programs in `_meta["nf-diagnose/summary"]` (see
[schema.py](src/nf_diagnose_mcp/schema.py)): the run, its status, the failed
groups or counts, and `truncated` when the text was cut. It never carries file
content. It is not sent as `structuredContent` because some clients (Claude
Code among them) then give the model the summary *instead of* the text.
A tool that cannot run (a path outside the roots, an exit code
outside 0–255) returns a one-line error with `isError: true`.

The intended
order is `list_runs` → `failed_tasks` → `explain_exit_code` →
`task_resources`, and `compare_runs` when there is an earlier run to compare with.

Wherever a tool takes `run`, it accepts the launch directory (where
`nextflow run` was started), the `--outdir`, its `pipeline_info/`, or a
`.nextflow.log*` file.

### `list_runs`

Finds runs under a directory and lists them, latest first.

| Argument | Default | Meaning |
|---|---|---|
| `root` | first allowed root | Directory to search, up to 4 levels deep |
| `limit` | 20 | Runs to show (1–100) |

For each run: name, status, start, duration, pipeline and version, Nextflow
version, task counts and the command line. The status does not rely on
`.nextflow/history` alone: a run that aborts during parameter validation has
no status there, and is reported as `FAILED` from the errors in its log.

### `failed_tasks`

The main tool: why a run failed, or what is missing from one that did not.

| Argument | Default | Meaning |
|---|---|---|
| `run` | required | The run, as shown by `list_runs` |
| `run_name` | latest run there | Nextflow run name, e.g. `high_raman` |
| `tail_lines` | 40 | Lines from the end of `.command.err` / `.command.log` (5–200) |
| `max_tasks` | 5 | Tasks shown in detail (1–20) |

Failed tasks are grouped by process and exit status, and failures with the
same error are shown once, so 300 identical failures cost one block. For the
task shown in each group:

- exit status with a one-line meaning, attempt number and Nextflow's error
  action;
- Nextflow's own error for the task, when it says more than the exit status
  (for example a task it refused to launch because it asks for more memory
  than the machine has: such a task has no `.command.err` at all);
- requested CPUs, memory and time against what was used;
- the command from `.command.sh`, without the nf-core boilerplate;
- from `.command.run`, what was actually submitted: scheduler directives
  (`#SBATCH …`), the container command with its options, and where each
  staged input came from;
- the end of `.command.err`, the lines of `.command.log` not already shown,
  and error-looking lines from further up the file.

It also reports, when the files support it:

| Section | Shown when | What it says |
|---|---|---|
| `run_aborted_because`, `log_errors` | always, if present | What Nextflow says ended the run |
| `pipeline_script_location` | an error happened in the workflow code | The script and line, found in the Java stack trace, with the source lines |
| `run_stopped_by_signal` | Nextflow itself was signalled (Ctrl-C, closed terminal, `kill`) | Which signal, and that the tasks killed with it are not the cause |
| `ignored_failures` | tasks failed under `errorStrategy 'ignore'` | How many: the run can be `OK` without their results |
| `processes_without_tasks` | the run ended `OK` and a process never got any input | Which ones |
| `samples_lost_between_processes` | the run ended `OK` and samples stop half way | Which samples, and between which processes |
| `called_at` | with the two above | Where the workflow code calls the process, if the script is in the allowed roots |
| `input_file_patterns` | with the two above, for workflows that look files up with a glob | How many files each pattern matches now, and some names |
| `failed_before_submission` | a task failed while Nextflow was preparing it (e.g. input file name collision) | Which one, and where the workflow calls it |
| `unfinished_tasks` | the log stops before some tasks end | That Nextflow is still running, or was killed |
| `validated_files` | the run aborted on file validation (e.g. `--input`) | The first lines of the rejected file, so a misnamed samplesheet column is visible |
| `container_environment` | the task's output complains about an environment variable and the container engine was started through `env -` | Which variables are passed on, and that one set in the launching shell does not reach the engine |
| `not_run_for` | other processes ran for samples the failed process did not | Which samples are missing |
| `files_in_workdir` (per task) | the command succeeded and a declared output is missing | What the task wrote instead |
| `never_submitted` | the log records pending tasks when the run stopped | How many tasks never started (their names are not recorded anywhere) |
| `completed_tasks_with_same_inputs` | the failed task's output looks like an input-data problem (truncated, corrupt, …) | Completed tasks that were given the same files, whose outputs should not be trusted |
| `aborted_tasks` | tasks were killed by Nextflow when the run stopped | That these are not failures of their own |

Four of these are heuristics and say so in the output: `not_run_for` and
`samples_lost_between_processes` compare task tags (a sample that appears again
in a later process is not reported as lost), `completed_tasks_with_same_inputs` matches words in the
task's output literally, and `container_environment` looks for a variable
name next to "not set" or similar.

It is also the tool for a run that ended `OK` but whose results look
incomplete. When no task failed, it returns the errors from `.nextflow.log`
instead, which is where validation and configuration errors are recorded.

### `explain_exit_code`

What an exit status means.

| Argument | Default | Meaning |
|---|---|---|
| `code` | required | 0–255, or `-` for a task with no exit status |
| `executor` | `local` | `local`, `slurm`, or another executor name |

Returns the meaning, likely causes, what to check, the typical fix and
whether the nf-core base configuration retries that code. Every statement is
tied to a quoted source with its URL (the Bash manual, `signal(7)`, the
Nextflow, nf-core, Slurm and Apptainer documentation or source), or is marked
as an observation from a real run, or as not documented. An exit status never
proves a cause on its own, and the output says what else to check.

### `task_resources`

Requested against used memory and time.

| Argument | Default | Meaning |
|---|---|---|
| `run` | required | The run, as shown by `list_runs` |
| `run_name` | latest run there | Nextflow run name |
| `threshold` | 0.8 | Flag tasks at or above this fraction of their request (0.1–1.0) |
| `max_tasks` | 15 | Rows per list, and processes in the summary (1–50) |

Lists the tasks killed by a signal, the tasks near their memory or time
request, and a per-process summary (largest `peak_rss` and `realtime`
against the request). Killed tasks have no usage metrics, because Nextflow
could not collect them; the tool says so and points to the successful tasks
of the same process for comparison.

### `compare_runs`

What changed between two runs: why `-resume` ran tasks again instead of reusing
them, or why a run that used to work fails now.

| Argument | Default | Meaning |
|---|---|---|
| `run` | required | The later run, as shown by `list_runs` |
| `run_name` | latest run there | Its Nextflow run name |
| `baseline` | same as `run` | Launch directory of the earlier run |
| `baseline_name` | the run before, of the same session if there is one | Nextflow run name of the earlier run |

It compares the two launches (command line, revision, versions, work directory,
config files, params) and which tasks changed outcome. Then each task that was
not reused is compared with the same task of the earlier run:

| Reason | Seen in |
|---|---|
| the command changed (with the changed lines) | `.command.sh` |
| the container image changed | `.command.run` |
| different input files | `.command.run` |
| an input file, or a script in `bin/`, was modified since | file dates |
| the task had not succeeded, or is new, or its work directory is gone | task tables, `work/` |
| a remote input was downloaded again by another session | `.command.run` |
| only a consequence: an input comes from a task that was itself run again | `.command.run` |
| launched with other container options or scheduler directives (does not affect reuse) | `.command.run` |

Processes that ran again only as a consequence are listed apart from those where
something changed. Nextflow's task hash is not stored in readable form, so when no
difference is visible the tool says so and names what it cannot see, instead of
guessing. File dates are not compared when the work directory was moved or copied.

## Prompt and resources

| Kind | Name | What it gives |
|---|---|---|
| Prompt | `diagnose_run` (argument `run`, optional) | The diagnosis steps above as a ready-made request, with how to report the cause and its evidence |
| Resource | `nf-diagnose://exit-codes` | One line per common exit status |
| Resource template | `nf-diagnose://exit-codes/{executor}/{code}` | The same explanation as `explain_exit_code`, e.g. `nf-diagnose://exit-codes/slurm/137` |

In Claude Code the prompt appears as `/mcp__nf-diagnose__diagnose_run`.

## What it reads

| File | Used for |
|---|---|
| `.nextflow/history` | Runs in a launch directory: name, start, duration, status, command |
| `.nextflow.log`, `.nextflow.log.N` | Errors, the abort cause, executor, work directory, validated files, pending-task count, and tasks when nothing else has them |
| `pipeline_info/execution_report_*.html` | The richest task table: attempt, work directory, requested CPUs, memory and time |
| `pipeline_info/execution_trace_*.txt` | Task table when the report is missing or has none |
| `execution/report.html`, `execution/trace.txt` | The same two files as written by EPI2ME workflows (e.g. `wf-16s`) in `--out_dir`; no timestamp in the name |
| `work/xx/yyyy…/.command.sh`, `.command.run`, `.command.err`, `.command.log`, `.exitcode` | Evidence for each failed task |
| Pipeline scripts named in the log, if in the allowed roots | The line of an error in the workflow code, and where a process is called |
| Dates of input files and of `bin/` scripts | `compare_runs` |
| The file named in a validation error (e.g. the samplesheet) | Its first lines |

Trace and report files are matched to runs by timestamp. The `execution/` files of
EPI2ME workflows have none: they are overwritten by every run, so they are given to
the latest run that started before the file was last written. Task directories are
located by their recorded path and, if the run directory was moved or copied
from a cluster, by their hash under `work/`.

## Safety model

- **Read-only.** There is no code path that writes, deletes, executes a
  subprocess or opens a network connection. `tests/test_readonly.py` checks
  this.
- **Sandboxed.** Every read goes through one class
  ([sandbox.py](src/nf_diagnose_mcp/sandbox.py)) that resolves the path,
  following symlinks and `..`, and refuses anything outside the allowed
  roots. This includes paths the tool finds inside logs, such as a
  samplesheet or a recorded work directory.
- **No tracebacks.** Errors are returned as a one-line message with
  `isError: true`.

The files of a run can contain anything a pipeline printed. The server passes
that text on, clipped, as evidence; treat it as data.

## Output limits

Outputs are truncated on purpose, and every truncation is marked in the text.

| Limit | Value |
|---|---|
| `list_runs` | 6,000 characters |
| `failed_tasks` | 12,000 characters |
| `explain_exit_code` | 5,000 characters |
| `task_resources` | 6,000 characters |
| One line of file content | 300 characters |
| End of `.command.err` / `.command.log` read | last 256 KB |
| Validated file shown | first 5 lines, from the first 4 KB |
| `compare_runs` | 8,000 characters; 60 tasks compared per process, 600 in total |
| Directory scan | 4 levels, 5,000 directories |

## Limitations

- **SLURM is validated on one cluster and two kinds of failure.** The real
  SLURM runs in this repository are an out-of-memory kill and a time-limit
  cancellation on Slurm 23.11 with the cgroup plugins. Node failures,
  preemption, job arrays and other sites' configurations have only synthetic
  tests or none. Other schedulers (PBS, LSF, SGE) are not validated at all:
  the code reads their directives from `.command.run` and nothing more.
- **The tools do not query the scheduler.** They never run `sacct` or
  `squeue`. What SLURM wrote into `.command.log` is shown; the job state,
  real elapsed time and `MaxRSS` are only in the scheduler's accounting.
- **Few pipelines.** The committed runs are `nf-core/demo` 1.2.0 (Nextflow
  26.10.5 with Apptainer locally, Nextflow 25.10.4 with Singularity on SLURM)
  and small pipelines written for this repository. `nf-core/rnaseq` 3.28.0 was
  run and diagnosed during development but is not committed. Pipelines that do
  not write `pipeline_info/` are read from `.nextflow.log`, which has no
  resource usage.
- **Lost samples are found by tag.** Processes without a `tag`, or tagged
  differently from the step before, cannot be compared; and a sample that skips
  a step but appears in a process that starts later is never reported.
- **It reports evidence, not a verdict.** The tools show what the files say
  and where it comes from. Naming the cause is left to the reader.
- **Cleaned work directories.** If `work/` was removed, only the trace,
  report and log remain, and the tools say the task directory was not found.
- **Requested resources need the execution report.** The default trace
  columns do not include them.

## Development

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

The code is in [src/nf_diagnose_mcp/](src/nf_diagnose_mcp/):

| Module | Role |
|---|---|
| `server.py` | MCP wiring: tools, roots, prompt, resources, the command-line entry point |
| `schema.py` | Shape of the summary each tool puts in `_meta` |
| `tools.py` | The five tools as plain functions returning bounded text |
| `runs.py` | Finding runs and matching trace/report files to them |
| `nflog.py` | Parser for `.nextflow.log` |
| `tasks.py` | Task tables and evidence from task work directories |
| `resources.py` | Requested against used resources |
| `compare.py` | What changed between two runs, and why tasks were not reused |
| `exit_codes.py` | Exit-status explanations and their sources |
| `sandbox.py` | The only module that touches the filesystem |
| `textutil.py` | Clipping, unit parsing, rendering, output limits |

[fixtures/](fixtures/) holds real launch directories: `nf-core/demo`, one
success and four different failures on a workstation and two failures on a
SLURM cluster; and seven runs of small pipelines that are not nf-core. Each has an `EXPECTED.md` with the
true cause and the command that produced it. They are the reference for
evaluating a diagnosis, so they are never edited to match the tools' output.
See [fixtures/README.md](fixtures/README.md) for what is committed and how
the runs were anonymised.

[docs/evaluation.md](docs/evaluation.md) records how the tools were evaluated
against those runs, example outputs, the defects found and what is still open.

## License

MIT. See [LICENSE](LICENSE).
