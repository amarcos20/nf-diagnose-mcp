# local-resume — `-resume` ran most tasks again

Two runs in one launch directory; the second with `-resume --minq 30`. Both `OK`.

**True cause** of the 7 tasks that ran again (2 were reused):

- `TRIM` (3): `params.minq` is in its script, so the command changed (`NR > 20 / 20`
  to `NR > 30 / 20`).
- `COUNT` (3): only a consequence. Its inputs are the outputs of `TRIM`, which are
  in new work directories.
- `CHECK (S2)`: `data/S2.txt` was touched between the runs. Same content, new date,
  and the default cache mode hashes path, size and date. `S1` and `S3` were reused.
- `TRIM (S2)` has both reasons.

## Trap

- The changed date cannot be seen in the committed files: git keeps no dates and
  `data/` is not committed. There a tool can only say that it found no difference
  for `CHECK (S2)`.

## How it was generated

```bash
nextflow run main.nf
touch data/S2.txt
nextflow run main.nf -resume --minq 30
```

Anonymised; without `data/` (three text files of three lines) and task outputs.
