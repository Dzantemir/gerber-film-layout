# Contributing

Thanks for helping improve Gerber Film Layout.

## Before opening an issue

- Include your operating system and Python version.
- For parser issues, attach a small synthetic Gerber/Excellon example when possible; do not share private board files without permission.
- For printing issues, include the printer queue/driver, selected media size, and whether the same issue occurs in an exported PDF.
- Distinguish mock/self-test results from tests on a physical printer.

## Development checks

Run these from the repository root:

```bash
python3 -m py_compile diptrace_print.py gerber_x2.py windows_print.py selftest.py
python3 selftest.py
python3 diptrace_print.py --check tests/fixtures/sample_gerber_set.zip
```

The CI print paths are mocked. Verify real CUPS/Windows queues and printer-specific behavior separately before relying on a driver-related change.

## Pull requests

- Keep changes focused and update `README.md` or `INSTALL.md` when user-facing behavior changes.
- Add a `CHANGELOG.md` entry for user-visible release changes and keep `VERSION.txt` current for releases.
- Add regression tests for parser, geometry, export, persistence, drag-and-drop, or print-dispatch changes.
- Use `python3 package_release.py` to create and validate the source archive attached to a GitHub release.
- Do not commit generated build directories, local settings, credentials, or private PCB designs.
