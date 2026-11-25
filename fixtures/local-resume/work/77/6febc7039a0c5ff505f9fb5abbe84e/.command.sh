#!/bin/bash -ue
awk 'NR > 30 / 20' S1.txt > S1.trim.txt
