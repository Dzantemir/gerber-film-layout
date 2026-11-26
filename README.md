# Gerber Film Layout

**Gerber Film Layout (PCB Print)** is a Windows/Linux desktop utility for arranging Gerber and Excellon PCB photomasks, preparing photoresist negatives, and printing film at true 1:1 scale.

Suggested GitHub repository: **`gerber-film-layout`**. Repository description and topics are listed in [`GITHUB_METADATA.md`](GITHUB_METADATA.md).



<img width="1182" height="792" alt="{4FC007F0-D5AF-4C72-BF9E-274F034E5B58}" src="https://github.com/user-attachments/assets/97f797f7-95e3-400d-8df7-38900c3ecd66" />



## Features

- Opens Gerber X2 / RS-274X files, Gerber ZIP sets, and Excellon drill files. DipTrace `.dipxml` is intentionally unsupported; export Gerber and Excellon from your CAD application instead.
- Places selected layers as separate tiles, with optional original/mirrored pairs.
- Lets you move and rotate the original and mirrored copy independently on the sheet. Left-drag moves; **Shift + horizontal drag** rotates. Click the frame to grab a film when the frame is enabled.
- Includes quick 90° left/right rotation buttons and precise X/Y/angle fields.
- Supports negative films, outline-only frames, and registration marks.
- Exports vector PDF and SVG. Printing remains 1:1; it does not silently shrink an oversized layout.
- Uses direct Windows GDI printing with optional `pywin32`; on Linux it sends a temporary PDF through CUPS `lp` or `lpr` with `print-scaling=none` to avoid automatic fit-to-page scaling. Hardware margins may still clip page edges.
- Saves per-board profiles and reusable application defaults.

## Requirements

- Python **3.10 or newer**.
- Tkinter for the desktop interface. On Debian/Ubuntu: `sudo apt install python3 python3-tk`.
- No third-party Python packages are required for parsing, preview, PDF/SVG export, or tests.
- Linux printing requires a configured CUPS queue and `lp` or `lpr` (`sudo apt install cups-client`).
- Windows direct printing and driver settings require `pywin32`:

  ```powershell
  py -3 -m pip install -r requirements.txt
  ```

## Run

### Linux

```bash
chmod +x run_linux.sh test_linux.sh
./run_linux.sh
```

Or run `python3 diptrace_print.py` directly. To open a supported file on startup, pass its path as an argument.

### Windows

Install Python 3.10+ with Tcl/Tk, then run `run_windows.bat`. Optional scripts are provided to install direct-print support, run tests, and build a one-file EXE.

## Verify

```bash
./test_linux.sh
```

The test suite checks Gerber parsing, layout/exports, settings persistence, independent mirrored-copy transforms, frame hit-testing, and mocked Windows GDI and Linux CUPS print pipelines. It does **not** test a live printer or real Windows/CUPS queue.

The bundled fixture in `tests/fixtures/sample_gerber_set.zip` is a small synthetic Gerber/Excellon design generated for tests; it is not a user's PCB.

## Project files

- `diptrace_print.py` — Tkinter interface, preview, layout, exports, and platform-specific print dispatch.
- `gerber_x2.py` — Gerber X2 / RS-274X and Excellon parser.
- `windows_print.py` — optional Windows GDI backend.
- `selftest.py` — parser, geometry, persistence, export, and mocked print tests.
- `INSTALL.md` — platform installation guide.
- `CONTRIBUTING.md` — development and contribution notes.
- `.github/workflows/tests.yml` — Linux/Windows CI matrix.

## License

MIT. See [`LICENSE`](LICENSE).
