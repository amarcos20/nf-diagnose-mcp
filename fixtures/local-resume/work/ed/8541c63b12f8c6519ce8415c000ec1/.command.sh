#!/bin/bash -ue
awk 'NR > 20 / 20' S1.txt > S1.trim.txt
