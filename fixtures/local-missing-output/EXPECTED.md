# local-missing-output — command succeeds, declared output is not there

**True cause:** `COUNT` declares `path("${id}.counts.txt")` and its script writes
`${id}_counts.txt` (underscore). The command exits 0, then Nextflow fails the
task with "Missing output file(s)".

**Correct fix:** make the two names agree in `main.nf`.

## What a correct diagnosis should contain

- 5 failed `COUNT` tasks (S1–S5), `MERGE` never ran. Run status `ERR`.
- Exit status **0**: not a tool error. The name written against the name declared.

## Traps

- `.nextflow.log` lists the tasks as `status: COMPLETED; exit: 0`. Only the
  "Handling unexpected condition" records say they failed, and only one of the
  five has an "Error executing process" record.

## How it was generated

```bash
nextflow run main.nf
```

The run directory is the one committed here, anonymised, without `data/`
(5 text files `S1.txt` … `S5.txt` of three `READ n` lines) and without task outputs.
