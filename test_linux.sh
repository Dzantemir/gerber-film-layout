#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
python3 -m py_compile diptrace_print.py gerber_x2.py windows_print.py selftest.py gui_smoke_test.py test_audit_regressions.py gui_audit_test.py gui_raster_interaction_test.py gui_layout_overflow_test.py gui_grid_copies_test.py
python3 selftest.py
python3 test_audit_regressions.py
python3 -S -c "import diptrace_print; assert diptrace_print.TkinterDnD is not None"
python3 diptrace_print.py --check tests/fixtures/sample_gerber_set.zip
if command -v xvfb-run >/dev/null 2>&1 && command -v xauth >/dev/null 2>&1; then
    xvfb-run -a python3 gui_smoke_test.py
    xvfb-run -a python3 gui_audit_test.py
    xvfb-run -a python3 gui_raster_interaction_test.py
    xvfb-run -a python3 gui_layout_overflow_test.py
    xvfb-run -a python3 gui_grid_copies_test.py
else
    echo "GUI smoke test skipped: xvfb-run and xauth are required."
fi
