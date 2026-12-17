#!/usr/bin/env bash
set -euo pipefail

rm -rf core/__pycache__
rm -f MojiToAnki_Speedup.ankiaddon
zip -r MojiToAnki_Speedup.ankiaddon core assets __init__.py manifest.json -x "*/__pycache__/*" "*.pyc"
