#!/bin/bash -ue
awk 'NR > 30 / 20' S3.txt > S3.trim.txt
