#!/bin/bash -ue
if ! grep -q READ S3.txt; then echo "ERROR: no reads in S3.txt" >&2; exit 1; fi
grep -c READ S3.txt > S3.qc
