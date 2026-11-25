# local-script-error — error in the workflow code, not in a task

**True cause:** `modules/sub.nf` line 13 calls `f.nope()`, a method that does not
exist. The one task (`X`) completed; the run aborts with status `ERR`.

**Correct fix:** correct line 13 of `modules/sub.nf`.

## What a correct diagnosis should contain

- `modules/sub.nf:13` (the log only has a Java stack trace where one frame of
  about 25 is in the pipeline script, under a generated class name).
- No task failed.

## How it was generated

```bash
nextflow run main.nf
```

The run directory is the one committed here, anonymised, without `data/`
(5 text files `S1.txt` … `S5.txt` of three `READ n` lines; not used here) and without task outputs.
