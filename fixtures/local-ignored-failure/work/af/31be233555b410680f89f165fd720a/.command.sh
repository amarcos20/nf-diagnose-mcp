#!/bin/bash -ue
if ! grep -q READ S1.txt; then echo "ERROR: no reads in S1.txt" >&2; exit 1; fi
grep -c READ S1.txt > S1.qc
