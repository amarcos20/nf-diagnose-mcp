#!/bin/bash -ue
awk 'NR > 30 / 20' S2.txt > S2.trim.txt
