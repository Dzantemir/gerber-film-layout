# Installation and setup

## Requirements

- Python 3.10 or newer.
- Tkinter for the GUI. Install it from your operating system package manager; do not try to install Tkinter with `pip`.
- The core parser, PDF/SVG export, and tests use the Python standard library only.

## Linux

Debian, Ubuntu, and Linux Mint:

```bash
sudo apt update
sudo apt install python3 python3-tk
```

For printer discovery and CUPS printing, also install:

```bash
sudo apt install cups-client
```

Configure a printer queue in the OS. The app looks for `lpstat` to list available queues and uses `lp` or `lpr` to submit jobs. CUPS jobs request `print-scaling=none` to prevent fit-to-page scaling; the printer's hardware margins can still clip content.

Run from the project directory:

```bash
chmod +x run_linux.sh test_linux.sh
./run_linux.sh
```

To check a file without opening the GUI:

```bash
python3 diptrace_print.py --check tests/fixtures/sample_gerber_set.zip
```

## Windows 10/11

1. Install Python 3.10+ with **Tcl/Tk and IDLE** enabled.
2. Run `run_windows.bat`.
3. For direct GDI printing and the driver's settings dialog, install the optional dependency:

   ```powershell
   py -3 -m pip install -r requirements.txt
   ```

   Or run `install_windows_printing.bat`.

PDF/SVG export and Gerber parsing do not require `pywin32`.

### Optional Windows executable

Install the build dependency and run the build script:

```powershell
py -3 -m pip install -r requirements-build.txt
build_windows_exe.bat
```

The executable is written to `dist/GerberFilmLayout.exe`.

## Self-test

Linux/macOS:

```bash
python3 -m py_compile diptrace_print.py gerber_x2.py windows_print.py selftest.py
python3 selftest.py
```

Windows:

```powershell
py -3 -m py_compile diptrace_print.py gerber_x2.py windows_print.py selftest.py
py -3 selftest.py
```

The print tests are mocked. Verify driver-specific options, physical scale, polarity, and registration on a real printer before production use.
