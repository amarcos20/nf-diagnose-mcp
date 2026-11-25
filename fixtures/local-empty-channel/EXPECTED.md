# local-empty-channel — run ends OK and two of three processes never ran

**True cause:** `ANNOTATE` takes `ALIGN.out.join(beds)`. The keys of `beds` come
from `baseName` and are `S1_targets`, those of `ALIGN.out` are `S1`: nothing
matches, the channel is empty, and `ANNOTATE` and `REPORT` get no input. Nothing
fails and the log has no error or warning.

**Correct fix:** make the join keys agree (e.g. strip `_targets`), and use
`failOnMismatch: true` so that it cannot happen silently.

## What a correct diagnosis should contain

- `ANNOTATE` and `REPORT` have no task at all, no report was written.
- The call site `ANNOTATE(ALIGN.out.join(beds))` and that the join keys differ.
  The key format of the BED files is visible only in `data/` (not committed).

## How it was generated

```bash
nextflow run main.nf
```

The run directory is the one committed here, anonymised, without `data/`
(5 text files `S1.txt` … `S5.txt` of three `READ n` lines, and `S1_targets.bed` … `S5_targets.bed`) and without task outputs.
