# Gerber Film Layout

**Gerber Film Layout (PCB Print)** is a Windows/Linux desktop utility for arranging Gerber and Excellon PCB photomasks, preparing photoresist negatives, and printing film at true 1:1 scale.

Suggested GitHub repository: **`gerber-film-layout`**. Repository description and topics are listed in [`GITHUB_METADATA.md`](GITHUB_METADATA.md).


<img width="954" height="771" alt="image" src="https://github.com/user-attachments/assets/9168027d-1815-4f47-a7b5-9e6d76527551" />


## Features

- Opens conventional RS-274X (including files without X2 attributes), Gerber X2, Gerber ZIP sets, and Excellon drill files. Drag a ZIP, one or more Gerber/Excellon files, or a folder containing them into the window to open them. Layer types are read from file attributes when present or inferred from common filenames/extensions. DipTrace `.dipxml` is intentionally unsupported; export Gerber and Excellon from your CAD application instead.
- Places selected layers in a compact sheet-centered grid; newly enabled layers occupy nearby free slots instead of appearing far outside the visible area. The active film is outlined in blue on the sheet. Hover over a film to see its layer name and whether it is the mirrored copy; disable this hint with **App → Application defaults → Show layer-name tooltip** (the choice is saved automatically).
- Lets you move and rotate the original and mirrored copy independently on the sheet. Left-drag moves; **Shift + horizontal drag** rotates. Click the frame to grab a film when the frame is enabled.
- Includes quick 90° left/right rotation buttons and precise X/Y/angle fields.
- Supports negative films, outline-only frames, and registration marks.
- Exports vector PDF and SVG. Printing remains 1:1; it does not silently shrink an oversized layout.
- Uses direct Windows GDI printing with optional `pywin32`; on Linux it sends a temporary PDF through CUPS `lp` or `lpr` with `print-scaling=none` to avoid automatic fit-to-page scaling. Hardware margins may still clip page edges.
- Saves per-board profiles and reusable application defaults.
- Optional virtual-sheet grid with configurable spacing and grid snapping while dragging; use **View → Ruler mode** to measure by click-drag-release, see length and ΔX/ΔY, and keep multiple marks. **View → Clear measurements** removes them. Grid/ruler overlays are not printed, but snapping changes actual film placement.
- File actions (open, export, print, printer settings, and save settings) are grouped in the **File** menu. Shortcuts include Ctrl+O, Ctrl+E, Ctrl+P, Ctrl+S, Ctrl+0 (fit view), Ctrl+R (ruler), and Ctrl+Shift+R (clear measurements); see **Help → Keyboard shortcuts** for the complete list. Zoom controls sit at the bottom-right of the preview and can be shown or hidden from **View → Show zoom controls** (the preference is saved automatically). Each settings tab scrolls independently; the tab strip stays fixed while scrolling its contents.
- Smooth layer dragging moves cached canvas vectors rather than rebuilding the full preview on every mouse event.

## Requirements

- Python **3.10 or newer**.
- Tkinter for the desktop interface. On Debian/Ubuntu: `sudo apt install python3 python3-tk`.
- Drag-and-drop support is bundled with the project; no separate Python package installation is needed. Drop Gerber ZIPs, individual layers, or folders of Gerber/Excellon files directly into the window.
- Linux printing requires a configured CUPS queue and `lp` or `lpr` (`sudo apt install cups-client`).
- Windows direct printing and driver settings require `pywin32`; install optional printer support with:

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

## Keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| `Ctrl+O` | Open a Gerber ZIP, layer file, or project files |
| `Ctrl+E` | Export the current sheet to PDF |
| `Ctrl+Shift+E` | Export each selected layer to a separate PDF |
| `Ctrl+Shift+S` | Export SVG |
| `Ctrl+P` | Print the sheet |
| `Ctrl+S` | Save the current board settings |
| `Ctrl+Q` | Exit |
| `Ctrl++` / `Ctrl+-` | Zoom in / out |
| `Ctrl+0` | Fit the sheet to the preview |
| `Ctrl+R` | Toggle ruler mode |
| `Ctrl+Shift+R` | Clear measurements |
| `Esc` | Exit ruler mode |

The same list is available in **Help → Keyboard shortcuts**. Zoom controls can also be shown or hidden via **View → Show zoom controls**.

## Build a Windows executable

With Python and Tcl/Tk installed, run:

```powershell
py -3 -m pip install -r requirements-build.txt
build_windows_exe.bat
```

The one-file executable is created at `dist/GerberFilmLayout.exe`. The build script includes the bundled drag-and-drop files.

## GitHub source release

To create a clean source ZIP that includes the application, test fixture, documentation, GitHub templates, and bundled drag-and-drop files, run:

```bash
python3 package_release.py
```

The archive is written to `dist/gerber-film-layout-v1.4.34.zip` (the version is read from `VERSION.txt`). See [`GITHUB_PUBLISH.md`](GITHUB_PUBLISH.md) for repository and release steps.

## Verify

```bash
./test_linux.sh
```

The test suite checks Gerber parsing, layout/exports, drag-and-drop path handling, settings persistence, independent mirrored-copy transforms, frame hit-testing, and mocked Windows GDI and Linux CUPS print pipelines. It does **not** test a live printer or real Windows/CUPS queue.

The bundled fixture in `tests/fixtures/sample_gerber_set.zip` is a small synthetic Gerber/Excellon design generated for tests; it is not a user's PCB.

## Project files

- `diptrace_print.py` — Tkinter interface, preview, layout, exports, and platform-specific print dispatch.
- `gerber_x2.py` — Gerber X2 / RS-274X and Excellon parser.
- `windows_print.py` — optional Windows GDI backend.
- `selftest.py` — parser, geometry, persistence, export, and mocked print tests.
- `INSTALL.md` — platform installation guide.
- `THIRD_PARTY_NOTICES.md` — bundled TkinterDnD2 licensing and attribution.
- `CHANGELOG.md` and `VERSION.txt` — release history and current release highlights.
- `package_release.py` — creates a clean, reproducible source ZIP for GitHub releases.
- `GITHUB_METADATA.md` / `GITHUB_PUBLISH.md` — suggested repository details and publishing steps.
- `.github/ISSUE_TEMPLATE/` and `.github/PULL_REQUEST_TEMPLATE.md` — structured issue and PR forms.
- `CONTRIBUTING.md` — development and contribution notes.
- `.github/workflows/tests.yml` — Linux/Windows CI matrix.

## License

MIT. See [`LICENSE`](LICENSE).
