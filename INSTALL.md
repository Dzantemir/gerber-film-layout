# Installation and setup

## Requirements

- Python 3.10 or newer.
- Tkinter for the GUI. Install it from your operating system package manager; do not try to install Tkinter with `pip`.
- Pillow (`Pillow>=9.2`) enables the cached raster preview. Without it, the preview falls back to slower vector rendering. PDF/SVG exports remain vector. Install it with `python -m pip install -r requirements.txt` (or through your OS packages).
- Native file drag-and-drop support is bundled under `vendor/`.

## Linux

Debian, Ubuntu, and Linux Mint:

```bash
sudo apt update
sudo apt install python3 python3-tk python3-pil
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
2. Install runtime packages (Pillow enables the cached raster preview):

   ```powershell
   py -3 -m pip install -r requirements.txt
   ```
3. Run `run_windows.bat`. Drag-and-drop support is bundled. The requirements file also installs optional Windows direct-print support and driver settings via `pywin32`.


### Optional Windows executable

Install the build dependency and run the build script:

```powershell
py -3 -m pip install -r requirements-build.txt
build_windows_exe.bat
```

The executable is written to `dist/GerberFilmLayout.exe`.

## Self-test

Linux:

```bash
bash test_linux.sh
```

Install `xvfb` and `xauth` to include the Tk GUI tests.

Windows:

```powershell
test_windows.bat
```

The print tests are mocked. Verify driver-specific options, physical scale, polarity, and registration on a real printer before production use.
