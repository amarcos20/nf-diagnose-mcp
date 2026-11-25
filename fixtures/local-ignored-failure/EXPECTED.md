# local-ignored-failure — run ends OK with a sample missing

**True cause:** `S2.txt` has no `READ` line, so `QC (S2)` exits 1. `QC` has
`errorStrategy 'ignore'`, so the run goes on and ends `OK`, and
`results/all.txt` is built from four samples instead of five.

**Correct fix:** replace or remove the bad input; do not ignore errors silently.

## What a correct diagnosis should contain

- The run is **not** complete although its status is `OK`.
- `QC (S2)`, exit 1, "ERROR: no reads in S2.txt", error ignored.

## How it was generated

```bash
nextflow run main.nf
```

The run directory is the one committed here, anonymised, without `data/`
(5 text files `S1.txt` … `S5.txt` of three `READ n` lines; `S2.txt` is the single line `junk`) and without task outputs.
