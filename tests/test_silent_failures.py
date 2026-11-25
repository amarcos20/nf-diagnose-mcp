"""Failures that leave no failed row in a trace, on real runs of small pipelines that
are not nf-core: no pipeline_info/, so everything comes from .nextflow.log and work/."""
import re

from nf_diagnose_mcp import tools
from nf_diagnose_mcp.nflog import parse_log, script_locations
from nf_diagnose_mcp.runs import resolve_run
from nf_diagnose_mcp.tasks import load_tasks


def failed(sb, run):
    return tools.failed_tasks_report(sb, run)


def test_missing_output_is_a_failure_although_the_command_exits_0(sb):
    r = failed(sb, "local-missing-output")
    assert r.summary["failed_tasks"] == 5 and r.summary["failed_groups"][0]["exit"] == "0"
    assert "Missing output file(s) `S" in r.text and ".counts.txt` expected by process" in r.text
    assert "the command itself succeeded" in r.text
    # the same failure with another sample name in the message is the same failure
    assert "4 with the same" in r.text and "with a different" not in r.text
    assert "failed_attempts: 5 (5 tasks)" in r.text
    assert re.search(r"wc -l < (S\d)\.txt > \1_counts\.txt", r.text)      # the name it wrote instead


def test_missing_output_lists_what_the_task_wrote(copy_fixture):
    sandbox, run = copy_fixture("local-missing-output")
    assert "none besides .command.*" in tools.failed_tasks(sandbox, str(run))   # outputs are not committed
    for d in run.glob("work/*/*"):
        (d / "S9_counts.txt").write_text("3\n")
        (d / "S9.txt").symlink_to("/nonexistent/S9.txt")
    assert "files_in_workdir: S9.txt (staged input), S9_counts.txt" in tools.failed_tasks(sandbox, str(run))


def test_ignored_failures_are_visible_in_a_run_that_ended_ok(sb):
    listed = tools.list_runs(sb, "local-ignored-failure")
    assert "status: OK (but 1 task failure(s) were ignored" in listed
    assert "tasks: 5 completed, 1 failed" in listed       # no trace: counters from the end of the log
    out = failed(sb, "local-ignored-failure").text
    assert "ignored_failures: 1 of the 1" in out and "error_action: IGNORE" in out
    assert "ERROR: no reads in S2.txt" in out


def test_process_that_never_got_input(sb):
    out = failed(sb, "local-empty-channel").text
    assert "processes_without_tasks: 2 of 3: ANNOTATE, REPORT" in out
    assert "ANNOTATE(ALIGN.out.join(beds))" in out        # the call site, although the recorded path is stale


def test_samples_dropped_by_a_join(sb):
    out = failed(sb, "local-lost-samples").text
    assert "2 of the 5 tags that succeeded in ALIGN have no task in ANNOTATE: S2, S4" in out
    assert "ANNOTATE(ALIGN.out.join(beds))" in out
    assert "processes_without_tasks" not in out


def test_file_patterns_show_what_the_channels_are_made_from(copy_fixture):
    sandbox, run = copy_fixture("local-empty-channel")
    assert "data/*.bed: not checked" in tools.failed_tasks(sandbox, str(run))   # data/ is not committed
    (run / "data").mkdir()
    for i in range(1, 9):
        (run / "data" / f"S{i}_targets.bed").write_text("")
    out = tools.failed_tasks(sandbox, str(run))
    assert "data/*.bed: 8 files: S1_targets.bed, S2_targets.bed, S3_targets.bed, …, S7_targets.bed, S8_targets.bed" in out
    assert "data/*.txt: 0 files" in out
    assert "input_file_patterns" not in tools.failed_tasks(sandbox, str(copy_fixture("demo-ok")[1]))


def test_task_that_fails_before_it_is_submitted(copy_fixture):
    # MODIFIED copy of a real run: REPORT fails as a real input file name collision was logged
    sandbox, run = copy_fixture("local-lost-samples")
    log = run / ".nextflow.log"
    text = log.read_text()
    cut = text.index("nov.", text.rindex("ANNOTATE (S")) - 1
    log.write_text(text[:cut] + """
nov.-25 19:06:27.000 [Actor Thread 8] ERROR nextflow.processor.TaskProcessor - Error executing process > 'REPORT'

Caused by:
  Process `REPORT` input file name collision -- There are multiple input files for each of the following file names: x.txt


nov.-25 19:06:27.001 [Actor Thread 8] DEBUG nextflow.Session - Session aborted -- Cause: Process `REPORT` input file name collision -- There are multiple input files for each of the following file names: x.txt
""")
    out = tools.failed_tasks(sandbox, str(run))
    assert "failed_before_submission: REPORT" in out and "failed_tasks: none that was submitted" in out
    assert "REPORT(ANNOTATE.out.collect())" in out


def test_brace_patterns():
    assert tools._expand_braces("a_{1,2}.f{q,astq}") == ["a_1.fq", "a_1.fastq", "a_2.fq", "a_2.fastq"]


def test_samples_that_come_back_later_were_not_lost(copy_fixture):
    # MODIFIED copy of a real run: S2 and S4 skip ANNOTATE but are there in a later process
    sandbox, run = copy_fixture("local-lost-samples")
    log = run / ".nextflow.log"
    extra = "".join(
        f"nov.-25 19:06:26.{i:03d} [Task submitter] INFO  nextflow.Session - [ff/00000{i}] Submitted process > LAST (S{i})\n"
        for i in range(1, 6))
    text = log.read_text()
    cut = text.index("nov.", text.index("Submitted process > REPORT"))
    log.write_text(text[:cut] + extra + text[cut:])
    assert "samples_lost" not in tools.failed_tasks(sandbox, str(run))


def test_aborted_runs_do_not_report_lost_samples(sb):
    for run in ("local-missing-output", "local-interrupted", "demo-oom", "slurm-timeout"):
        out = failed(sb, run).text
        assert "samples_lost" not in out and "processes_without_tasks" not in out, run


def test_complete_run_reports_nothing_missing(sb):
    out = failed(sb, "demo-ok").text
    assert "samples_lost" not in out and "processes_without_tasks" not in out and "ignored" not in out


def test_interrupted_run_names_the_signal_and_the_tasks_it_stopped(sb):
    out = failed(sb, "local-interrupted").text
    assert "run_stopped_by_signal: the Nextflow process itself received SIGINT" in out
    assert "tasks: 16 aborted" in out and "no task was run" not in out
    assert "never_submitted: 14 task(s)" in out            # also without a failed task


def test_killed_nextflow_leaves_unfinished_tasks(copy_fixture):
    # MODIFIED copy of a real run: the log is cut before the signal, as after SIGKILL or a node crash
    sandbox, run = copy_fixture("local-interrupted")
    log = run / ".nextflow.log"
    text = log.read_text()
    log.write_text(text[: text.index("nov.-25", text.rindex("Submitted process"))])
    history = run / ".nextflow" / "history"
    history.write_text(history.read_text().replace("\tERR\t", "\t-\t"))
    out = tools.failed_tasks(sandbox, str(run))
    assert "status: UNKNOWN" in out and "unfinished_tasks: 16" in out


def test_script_error_points_at_the_line_and_drops_java_frames(sb):
    out = failed(sb, "local-script-error").text
    assert "local-script-error/modules/sub.nf:13" in out
    assert "13>   X.out.map { f -> f.nope() }.view()" in out
    assert "java.base" not in out and "@unknown" not in out


def test_script_locations_need_a_stack_frame(sb):
    log = parse_log(sb, "local-script-error/.nextflow.log")
    assert script_locations(log, ["some text (Main:3)"]) == []
    assert script_locations(log, ["\tat Main.run(Main:3)"])[0][1] == 3


def test_refused_run_says_why(tmp_path):
    from nf_diagnose_mcp.sandbox import Sandbox
    (tmp_path / ".nextflow.log").write_text(
        "nov.-25 19:02:22.883 [main] DEBUG nextflow.cli.Launcher - $> nextflow run main.nf -profile tset\n"
        "nov.-25 19:02:23.460 [main] DEBUG nextflow.cli.Launcher - Operation aborted\n"
        "nextflow.exception.AbortOperationException: Unknown configuration profile: 'tset'\n\n"
        "Did you mean one of these?\n    test\n\n\n"
        "\tat nextflow.config.ConfigBuilder.checkValidProfile(ConfigBuilder.groovy:362)\n")
    out = tools.failed_tasks(Sandbox([tmp_path]), str(tmp_path))
    assert "Unknown configuration profile: 'tset'" in out and "ConfigBuilder" not in out
    assert "status: FAILED" in out


def test_tasks_of_a_grid_executor_are_read_from_the_log(sb):
    # SLURM handlers are logged as TaskHandler[jobId: N; id: ...]
    log = parse_log(sb, "slurm-timeout/.nextflow.log")
    assert len(log.tasks) == 7
    assert {t["job_id"] for t in log.tasks.values()} >= {"2232444", "2232445"}


def test_slurm_run_without_pipeline_info(copy_fixture):
    import shutil
    sandbox, run = copy_fixture("slurm-timeout")
    shutil.rmtree(run / "results")
    out = tools.failed_tasks(sandbox, str(run))
    assert "SEQTK_TRIM" in out and "DUE TO TIME LIMIT" in out and "job_id: 22324" in out


def test_log_and_report_agree_on_every_fixture(sb, fixtures):
    """Every failed task in the report is failed in the log too, with the same exit status."""
    from nf_diagnose_mcp.tasks import tasks_from_log
    for name in sorted(p.name for p in fixtures.iterdir() if p.is_dir()):
        run = resolve_run(sb, name)
        tasks, _ = load_tasks(sb, run)
        log = {t.hash: t for t in tasks_from_log(sb, run)}
        for t in tasks:
            if t.failed:
                assert log[t.hash].failed and log[t.hash].exit == t.exit, f"{name}: {t.name}"
