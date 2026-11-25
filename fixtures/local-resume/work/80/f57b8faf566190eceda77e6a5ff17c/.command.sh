#!/bin/bash -ue
awk 'NR > 20 / 20' S3.txt > S3.trim.txt
