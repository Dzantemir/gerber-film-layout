#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
python3 -m py_compile diptrace_print.py gerber_x2.py windows_print.py selftest.py
python3 selftest.py
python3 diptrace_print.py --check tests/fixtures/sample_gerber_set.zip
