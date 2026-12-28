#!/bin/bash

source ./00-tools/setup-env-mlx-audio-vad.sh
./00-tools/download-podcasts.sh
./00-tools/transcribe-tree-01-mlx-audio-vad.py
./00-tools/transcribe-tree-02-extract-txt-sentences.py
