"""compare_runs on a real -resume that ran tasks again, and on pairs of real runs."""
import os
import re
import shutil

import pytest

from nf_diagnose_mcp import schema, tools
from nf_diagnose_mcp.compare import diff_lines
from nf_diagnose_mcp.tools import InvalidArgument


@pytest.fixture()
def resume(copy_fixture):
    """The run as it was on disk: recorded paths are valid, dates are in order."""
    sandbox, run = copy_fixture("local-resume")
    (run / "data").mkdir()
    for i in (1, 2, 3):
        (run / "data" / f"S{i}.txt").write_text("READ 1\nREAD 2\nREAD 3\n")
    for path in [*run.glob(".nextflow.log*"), *run.glob("work/*/*/.command.*")]:
        path.write_text(path.read_text().replace("/home/user/runs/local-resume", str(run)))
    for path in run.glob("work/*/*/.command.run"):
        os.utime(path, (2000, 2000))
    for path in run.glob("data/*"):
        os.utime(path, (1000, 1000))
    return sandbox, run


def block(out: str, process: str) -> str:
    m = re.search(rf"  - process: {re.escape(process)}\n(?:    .*\n)+", out)
    return m.group(0) if m else ""


def test_resume_separates_causes_from_consequences(resume):
    sandbox, run = resume
    os.utime(run / "data" / "S2.txt", (3000, 3000))
    r = tools.compare_runs_report(sandbox, str(run))
    schema.CompareRunsOutput.model_validate(r.summary)
    assert r.summary["reused"] == 2 and r.summary["not_reused"] == 7
    assert r.summary["reasons"] == {"command": 3, "input_modified": 2, "upstream": 3}
    assert "-resume --minq 30" in r.text
    trim = block(r.text, "TRIM")
    assert "reused: 0 of 3" in trim and "the command changed — 3 of 3" in trim
    assert re.search(r"-awk 'NR > 20 / 20'.*\n\s+\+awk 'NR > 30 / 20'", trim)
    check = block(r.text, "CHECK")
    assert "reused: 2 of 3" in check and "modified after the baseline" in check and "data/S2.txt" in check
    assert block(r.text, "COUNT") == ""
    assert re.search(r"consequences_only:\n  processes:\n    - COUNT: 0 of 3 reused", r.text)


def test_no_visible_cause_is_said_to_be_undetermined(resume):
    sandbox, run = resume       # S2.txt keeps its old date, e.g. restored with cp -p
    out = tools.compare_runs(sandbox, str(run))
    assert "no difference found" in block(out, "CHECK") and "-dump-hashes json" in out


def test_dates_are_not_compared_in_a_copied_run(sb):
    out = tools.compare_runs(sb, "local-resume")
    assert "modified after" not in out
    assert "modification times not compared" in block(out, "CHECK")
    assert "the command changed" in block(out, "TRIM")      # still visible


def test_bin_script_modified_between_runs(resume):
    sandbox, run = resume
    (run / "bin").mkdir()
    (run / "bin" / "md5sum").write_text("#!/bin/sh\n")      # CHECK calls md5sum
    (run / "bin" / "md5").write_text("#!/bin/sh\n")         # not a whole word of any command
    os.utime(run / "bin" / "md5sum", (3000, 3000))
    os.utime(run / "bin" / "md5", (3000, 3000))
    os.utime(run / "bin" / "md5sum", (1500, 1500))          # older than the baseline task
    assert "script in bin/" not in tools.compare_runs(sandbox, str(run)).replace("not at all, scripts in bin/", "")
    os.utime(run / "bin" / "md5sum", (3000, 3000))
    check = block(tools.compare_runs(sandbox, str(run)), "CHECK")
    assert "script in bin/" in check and check.rstrip().endswith(": md5sum")


def test_baseline_work_directory_gone(resume):
    sandbox, run = resume
    baseline = (run / ".nextflow.log.1").read_text()
    work = re.search(r"CHECK \(S2\); status: COMPLETED.*?workDir: (\S+?)\]", baseline).group(1)
    shutil.move(work, run / "elsewhere")
    assert "not on disk" in block(tools.compare_runs(sandbox, str(run)), "CHECK")


def test_numbered_tasks_are_paired_by_content_not_by_number(resume):
    # MODIFIED copy: CHECK without a tag, numbered in another order in the second run
    sandbox, run = resume
    for log, numbers in ((".nextflow.log", "231"), (".nextflow.log.1", "123")):
        text = (run / log).read_text()
        text = re.sub(r"CHECK \(S(\d)\)", lambda m: f"CHECK ({numbers[int(m.group(1)) - 1]})", text)
        (run / log).write_text(text)
    check = block(tools.compare_runs(sandbox, str(run)), "CHECK")
    assert "different input files" not in check and "the command changed" not in check
    assert "CHECK (3)" in check     # the full name, a bare '2' would say nothing


def test_run_that_was_not_resumed_says_so(resume):
    sandbox, run = resume
    history = run / ".nextflow" / "history"
    history.write_text(history.read_text().replace(" -resume", ""))
    out = tools.compare_runs(sandbox, str(run))
    assert "was not started with -resume" in out and "not_reused_because" not in out


def test_resume_of_another_session(resume):
    sandbox, run = resume
    history = run / ".nextflow" / "history"
    first, second = history.read_text().splitlines()
    history.write_text(first + "\n" + re.sub(r"\t[0-9a-f]{8}-", "\t00000000-", second) + "\n")
    assert "different sessions" in tools.compare_runs(sandbox, str(run))


@pytest.mark.parametrize("run, baseline, shown", [
    ("demo-oom", "demo-ok", ["+apptainer exec --no-home --pid -B <PATH> --memory 200M", "low-memory.config",
                             "failed now, succeeded in the baseline: 3"]),
    ("slurm-timeout", "slurm-oom", ["-#SBATCH -t 00:10:00", "+#SBATCH -t 00:01:00"]),
    ("demo-bad-samplesheet", "demo-ok", ["params.input: https://", "-> samplesheet.csv", "the run has no task"]),
    ("demo-truncated-fastq", "demo-ok", ["failed now, succeeded in the baseline", "different input files"]),
])
def test_what_changed_since_a_run_that_worked(sb, run, baseline, shown):
    out = tools.compare_runs(sb, run, baseline=baseline)
    for text in shown:
        assert text in out, text
    assert len(out) <= 8000


def test_errors(sb):
    with pytest.raises(InvalidArgument, match="no earlier run"):
        tools.compare_runs(sb, "demo-oom")
    with pytest.raises(InvalidArgument, match="same run"):
        tools.compare_runs(sb, "demo-oom", baseline="demo-oom")
    first = tools.resolve_run(sb, "local-resume").name
    with pytest.raises(InvalidArgument, match="same run"):
        tools.compare_runs(sb, "local-resume", baseline_name=first)


def test_diff_shows_only_changed_lines_and_is_bounded():
    old = [f"line {i}" for i in range(50)]
    assert diff_lines(old, old) == ""
    assert diff_lines(old, old[:10] + ["x"] + old[11:]) == "-line 10\n+x"
    assert "more changed lines" in diff_lines(old, [])
