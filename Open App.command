#!/bin/zsh
# Double-click in Finder to open the AI Call Assistant app (first time: right-click > Open).
cd "$(dirname "$0")"
source .venv/bin/activate
python -m ui
