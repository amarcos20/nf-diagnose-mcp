#!/bin/bash -ue
if ! grep -q READ S4.txt; then echo "ERROR: no reads in S4.txt" >&2; exit 1; fi
grep -c READ S4.txt > S4.qc
