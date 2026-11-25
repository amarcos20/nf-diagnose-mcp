# local-interrupted — stopped from outside (SIGINT)

**True cause:** the Nextflow process received SIGINT (Ctrl-C) after a few
seconds. 16 tasks were running, 14 had not been submitted. Nothing is wrong with
the pipeline or the data.

**Correct fix:** run again with `-resume`.

## What a correct diagnosis should contain

- "Session aborted -- Cause: SIGINT": an interruption, not a failure.
- 16 aborted tasks, 14 never submitted, none failed.

## Traps

- No task has a "Task completed" record, so a reader of those records alone
  concludes that no task was run.

## How it was generated

```bash
timeout -s INT 8 nextflow run main.nf
```

The run directory is the one committed here, anonymised, without `data/`
(5 text files `S1.txt` … `S5.txt` of three `READ n` lines; not used here) and without task outputs.
