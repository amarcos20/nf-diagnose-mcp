# local-lost-samples — run ends OK without two of the samples

**True cause:** `ANNOTATE` takes `ALIGN.out.join(beds)` and there is no BED file
for `S2` and `S4`, so `join` drops them. Nothing fails and the log has no error.

**Correct fix:** provide the missing BED files, or make the mismatch an error
(`failOnMismatch: true`) or explicit (`remainder: true`).

## What a correct diagnosis should contain

- S2 and S4 ran in `ALIGN` and have no `ANNOTATE` task; the report lacks them.
- The join is where they are dropped.

## How it was generated

```bash
nextflow run main.nf
```

The run directory is the one committed here, anonymised, without `data/`
(5 text files `S1.txt` … `S5.txt` of three `READ n` lines, and `S1.bed`, `S3.bed`, `S5.bed`) and without task outputs.
