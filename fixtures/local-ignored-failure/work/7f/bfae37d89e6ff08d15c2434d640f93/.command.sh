#!/bin/bash -ue
if ! grep -q READ S2.txt; then echo "ERROR: no reads in S2.txt" >&2; exit 1; fi
grep -c READ S2.txt > S2.qc
