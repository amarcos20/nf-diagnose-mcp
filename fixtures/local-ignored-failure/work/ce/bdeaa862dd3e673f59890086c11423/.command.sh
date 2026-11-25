#!/bin/bash -ue
if ! grep -q READ S5.txt; then echo "ERROR: no reads in S5.txt" >&2; exit 1; fi
grep -c READ S5.txt > S5.qc
