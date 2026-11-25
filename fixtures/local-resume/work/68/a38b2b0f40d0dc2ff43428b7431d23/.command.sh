#!/bin/bash -ue
awk 'NR > 20 / 20' S2.txt > S2.trim.txt
