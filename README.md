# Gerber Film Layout

**Gerber Film Layout** is a Windows and Linux desktop application for arranging Gerber and Excellon layers on virtual sheets and preparing PCB photomasks for 1:1 printing.

Current version: **1.4.61**. See [CHANGELOG.md](CHANGELOG.md) for the release history.


<img width="912" height="753" alt="{56B39CA8-A288-450D-8D83-8B32C70972F6}" src="https://github.com/user-attachments/assets/17681444-1494-400e-a2f7-f76fa250a47f" />


## What it does

- Opens Gerber RS-274X/X2 and Excellon files, Gerber ZIP archives, and folders. Layers are identified from file attributes or common filenames. DipTrace `.dipxml` files are not supported; export Gerber and Excellon from your PCB editor instead.
- Arranges films on multiple virtual-sheet tabs. Use **+** to add a sheet, **×** to close one, and copy/cut/paste to move templates between sheets. Closing a populated sheet requires confirmation; closed virtual-sheet contents cannot be restored.
- Moves and rotates each template and its mirrored copy independently. For repeated copies of **one checked layer**, turn off **Print a mirrored pair for each layer**, set **Copies across/down** on Sheet, then enable **Edit grid copies independently** on Placement. Click a copy and drag it; **Shift + horizontal drag** rotates it, and the X/Y and angle controls edit the selected copy. The single-layer **Mirror every other column** option and layer mirroring still work. Disable independent mode to move the whole grid while keeping the individual adjustments. Saving the board settings retains those adjustments; Auto-arrange clears them. Reducing the row or column count hides out-of-range copies but retains their adjustments if the grid is enlarged again. Individual grid copies cannot be cut or deleted; change the copy count or turn off independent mode to remove the whole layer. When a copy is copied to another sheet, its orientation and rotation are retained.
- Existing films and grid copies stay in place when frames or marks change; use **Auto-arrange checked layers** to reposition deliberately. Larger frames or marks can overlap at the old spacing, and manually moved copies can overlap without a warning: inspect the preview. Precise X/Y and angle controls, optional snapping, frames, registration marks, negatives, and repeated rows and columns are available.
- Exports vector PDF and SVG, or prints enabled sheets. GUI SVG uses the selected paper size and template arrangement; PDF can contain multiple sheets. The preview grid and ruler are not printed.
- Uses a raster cache for interactive preview when Pillow is available. Zooming, fitting the view, and clicking a different film normally reuse the cache; the blue selection outline and label are separate overlays. Quality choices range from 1× to 8×, with 3× as the default. Quality affects the preview, not vector export or printing.

## Accuracy and limitations

**Check the artwork before making a film.** The importer does not implement every Gerber feature, and it may not detect every unsupported command. For example, G74 single-quadrant arcs and some aperture transformations or macros may be inaccurate or skipped. Compare the result with the original CAD data and a trusted Gerber viewer. No warnings does not guarantee exact geometry.

Use **Show import warnings** to review detected issues. The application asks for confirmation before exporting or printing a project with warnings, and copied templates retain source warnings.

Output that extends beyond the configured sheet margins is rejected rather than silently clipped or moved. The bounds check is conservative and can reject borderline rotated shapes; leave additional space if needed. Printer hardware margins may be larger than the configured margins.

For 1:1 film, print at **100% / Actual size**, not “fit to page,” and measure a known dimension on the printed result. Windows GDI printing and the physical printer/driver have not been verified here on real hardware; mock tests do not establish physical print accuracy.

The raster cache includes offscreen artwork so a template remains complete when moved back into view. Raster caching falls back to a slower vector preview if Pillow is unavailable, the estimated per-sheet cache exceeds 768 MiB, or an allocation fails. The estimate is not a total memory limit; multiple sheets can use more memory. 8× needs approximately 16 times the bitmap memory of 2×.

## Install and run

Requires Python **3.10 or newer** and Tkinter. Drag-and-drop files are included in `vendor/`.

### Windows

1. Install Python with **Tcl/Tk** enabled.
2. From the project directory, install runtime dependencies:

   ```powershell
   py -3 -m pip install -r requirements.txt
   ```

3. Run `run_windows.bat` or `py -3 diptrace_print.py`.

`pywin32` is needed for direct Windows GDI printing and printer settings; it is included in the Windows requirements.

### Linux

On Debian/Ubuntu, install Tkinter and Pillow through the system package manager:

```bash
sudo apt install python3 python3-tk python3-pil
bash run_linux.sh
```

For direct printing, install `cups-client` and configure a CUPS printer queue. The app submits a temporary PDF with `print-scaling=none`; the printer's hardware margins can still clip page edges.

To open a file at startup, pass its path after the script, for example `python3 diptrace_print.py board.zip`. More installation and Windows executable build details are in [INSTALL.md](INSTALL.md).

## Typical workflow

1. Open or drag in a Gerber ZIP, folder, or individual Gerber/Excellon files.
2. Review the layer list and import warnings. Select the films and sheets to include in output.
3. Choose the paper, arrange or copy templates, and configure mirrors, frames and marks as needed.
4. Export PDF/SVG or print. Verify orientation, polarity, reference dimensions and printer scaling before producing the final film.

## Keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| `Ctrl+O` | Open files |
| `Ctrl+N` / `Ctrl+W` | New / close virtual sheet |
| `Ctrl+E` | Export enabled sheets to PDF |
| `Ctrl+Shift+E` | Export selected layers as separate PDFs |
| `Ctrl+Shift+S` | Export SVG |
| `Ctrl+P` / `Ctrl+S` | Print / save board settings |
| `Ctrl+C` / `Ctrl+X` / `Ctrl+V` | Copy / cut / paste a template |
| `Delete` | Delete active template |
| `Ctrl++` / `Ctrl+-` / `Ctrl+0` | Zoom in / out / fit view |
| `Ctrl+R` / `Ctrl+Shift+R` | Toggle ruler / clear measurements |
| `Esc` / `Ctrl+Q` | Exit ruler mode / quit |

The complete list is also available under **Help → Keyboard shortcuts**.

## Tests

On Linux, run:

```bash
bash test_linux.sh
```

With `xvfb-run` and `xauth` installed, the script also runs real Tk GUI tests for tabs, copying, raster zoom/drag, offscreen recovery, stable layout, grid, warnings, and PDF/SVG layout. Without them it reports that GUI tests were skipped. On Windows, run `test_windows.bat` for non-GUI tests. CI runs Linux and Windows tests on multiple Python versions; print pipelines are mocked, not physical-printer tests.

`tests/fixtures/sample_gerber_set.zip` is a small synthetic test design, not a private PCB project.

## Source archive and GitHub

Create a clean source archive with:

```bash
python3 package_release.py
```

The archive is written to `dist/gerber-film-layout-v1.4.61.zip` using the version in `VERSION.txt`. It contains the source, tests, documentation, GitHub workflow and bundled drag-and-drop dependencies. Extract it and copy the **contents** of the `gerber-film-layout` folder into the repository root. When updating an existing repository, remove obsolete files there separately; copying new files does not delete old ones.

## Project files

- `diptrace_print.py` — GUI, preview, layout, export and print dispatch.
- `gerber_x2.py` — Gerber and Excellon parser.
- `windows_print.py` — Windows GDI printing backend.
- `selftest.py`, `test_audit_regressions.py`, `gui_*_test.py` — automated tests.
- `vendor/`, `third_party/`, `THIRD_PARTY_NOTICES.md` — bundled drag-and-drop dependency and licensing.
- `INSTALL.md`, `CHANGELOG.md`, `VERSION.txt` — installation and release information.
- `.github/` and `CONTRIBUTING.md` — CI and contribution information.

## License

MIT. See [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
