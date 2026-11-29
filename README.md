# Gerber Film Layout

**Gerber Film Layout** is a Windows and Linux desktop application for arranging Gerber and Excellon PCB layers on virtual sheets and preparing photomasks for 1:1 printing.

> **Check the result before making a film.** Compare the imported artwork with a trusted Gerber viewer, inspect the placement, polarity and orientation, and measure a test print. Printer drivers and hardware can affect the final size and margins.

<img width="999" height="818" alt="{08AC5FAB-0809-4D2F-869E-6531D14AB0DE}" src="https://github.com/user-attachments/assets/abedd6ac-315f-4a23-922c-73b7f9614ecd" />

*The screenshot may differ from the current interface.*

## Features

- Open Gerber RS-274X/X2 and Excellon files, Gerber ZIP archives, or a project folder. Layers are identified from file attributes or common filenames. DipTrace `.dipxml` files are not supported: export Gerber and Excellon files from the PCB editor instead.
- Arrange templates on multiple virtual-sheet tabs. Add a sheet with **+**, close it with **×**, and copy or cut and paste templates between sheets.
- Configure **Copies** across and down separately for each layer; **Tile gap** is shared by the sheet. Move and rotate layers, grid copies, and the mirrored half of a pair independently.
- Choose a negative for all films, a selected layer, or an individual copy. Original and mirrored copies can use different polarities.
- Add an outside frame and corner registration marks. Use a preview-only grid, snapping, ruler and raster preview quality from 1× to 8×.
- Export vector PDF or SVG, export individual layers as PDFs, or print enabled sheets at 1:1. The preview grid and ruler are not printed.

## Install and run

Requires Python **3.10 or newer** with Tkinter. Pillow enables the faster raster preview; without it, the app falls back to vector preview. Drag-and-drop support is bundled in `vendor/`.

### Windows

1. Install Python with **Tcl/Tk** enabled.
2. In the project folder, install the runtime dependencies:

   ```powershell
   py -3 -m pip install -r requirements.txt
   ```

3. Run `run_windows.bat` or:

   ```powershell
   py -3 diptrace_print.py
   ```

`pywin32`, included in the Windows requirements, is used for direct GDI printing and printer settings. To build a Windows executable, see [INSTALL.md](INSTALL.md).

### Linux

On Debian or Ubuntu:

```bash
sudo apt install python3 python3-tk python3-pil
bash run_linux.sh
```

For printer discovery and direct printing, install `cups-client` and configure a CUPS printer queue. The app sends a temporary PDF with `print-scaling=none`; hardware margins can still clip page edges.

Pass a file path to open it at startup, for example:

```bash
python3 diptrace_print.py board.zip
```

## Getting started

1. Open a Gerber ZIP or Gerber/Excellon files with **File → Open Gerber / ZIP…** (`Ctrl+O`), or drag files or a folder into the window when drag-and-drop is available.
2. Review the layer list and **App → Current project → Show import warnings**. Check the layers you want to see, and use the **Print** column to choose output layers.
3. On **Layers**, set the copies for each layer and select the layer to edit. On **Sheet**, set the paper, margins and shared tile gap. Arrange the templates, then configure mirrors, negatives, frames and marks as needed.
4. Export PDF/SVG or print. Before production, verify polarity, orientation, dimensions, registration and printer scaling.

When no document is open, document controls and output actions are disabled. **Open**, **New virtual sheet**, **Exit** and **Help** remain available. Creating a virtual sheet activates the controls so it can be configured and filled with templates. Closing the last sheet returns to the empty workspace.

## Layers, copies and placement

The **Layers** tab contains the layer list and the selected-layer controls:

- **Edit** selects the layer for the controls below. The layer checkbox controls preview visibility; **Print** controls output; **Mirror** flips that layer's templates.
- Set the number of copies as columns × rows in each layer's **Copies** fields. **Tile gap** on the **Sheet** tab applies to the whole sheet.
- Drag a template to move it; **Shift + horizontal drag** rotates it. The selected-layer panel also provides X/Y, rotation, quarter-turn and reset controls.
- Enable **Edit grid copies independently**, then click a copy to move or rotate it separately. Disable it to move the layer's copies together; individual adjustments are retained. **Edit mirrored copy independently** allows separate adjustment of the mirrored half.
- **Auto-arrange checked layers** deliberately rearranges the layout and clears individual grid-copy adjustments. Reducing the copy count hides out-of-range adjustments; they are retained if the grid is enlarged again. Individual grid copies cannot be cut or deleted separately: change the count or remove the whole layer.

Existing placements are intended to remain in place when frame or mark settings change. Frames, marks and manually positioned templates can overlap without a warning, so inspect the preview. Avoid overlapping positive and negative templates: the result in the overlapping area depends on drawing order.

## Negative films

In **Layers → Selected layer**, choose **Negative for** and use **Negative for photoresist**:

- **All films** — the checkbox sets the polarity for the current sheet. Changing it clears the sheet's layer and copy exceptions.
- **Selected layer** — select a layer or click its template. Changing the checkbox sets all its copies and clears that layer's individual copy exceptions.
- **Selected copy** — click the desired copy and change its checkbox. The copy overrides its layer; a mirrored copy can be set independently of the original.

Selecting **Selected copy** automatically enables **Edit grid copies independently**, which also changes how dragging works. If independent grid editing is turned off, the negative control returns to **Selected layer**; existing copy exceptions remain. New copies inherit the layer's polarity unless individually changed, and layers without an override inherit the sheet setting. Copying a template transfers the selected copy's polarity to the pasted layer.

## Sheets, output and settings

- A sheet's **Include entire sheet in print/export** switch and each layer's **Print** checkbox control output. Layers selected for printing must also be visible in the preview so their positions can be checked.
- PDF can contain multiple sheets. SVG export produces a separate file for each enabled sheet. Individual layer PDFs use `_NEG` when all copies are negative and `_MIXED` when their polarities differ. If output names already exist, the app asks whether to overwrite them or use numbered names.
- The project profile stores settings such as copy counts, positions, grid-copy adjustments and negative settings. Application defaults can be saved on the **App** tab. The current settings directory is `PCB_Print_Test_Modification`: on Windows under `%APPDATA%`, and on Linux under `$XDG_CONFIG_HOME` or `~/.config`.
- Closing a populated sheet requires confirmation. A closed virtual sheet and its pasted templates cannot be restored after closing; keep the source files and a backup of settings.

## Accuracy and limitations

The importer does not implement every Gerber feature and may not detect every unsupported command. Some arcs, aperture transformations, macros or Excellon commands may be approximate or skipped. Review import warnings, but note that **no warnings does not guarantee exact geometry**. Compare the result with the original CAD data and a trusted viewer, including drill and slot positions.

Output that extends beyond configured sheet margins is rejected rather than silently clipped or moved. The bounds check is conservative and can reject borderline rotated shapes; leave additional space if needed. Printer hardware margins may be larger than the configured margins.

For 1:1 film, print at **100% / Actual size**, not “fit to page,” and measure a known dimension on a test print. Test the actual operating system, printer driver and printer before production; simulated print tests do not establish physical print accuracy.

Raster quality changes preview only, not vector output. The cache may fall back to slower vector preview if Pillow is unavailable, the estimated per-sheet cache exceeds 768 MiB, or an allocation fails. This estimate is not a total memory limit: multiple sheets can use more memory. An 8× cache needs approximately 16 times the bitmap memory of 2×.

## Keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| `Ctrl+O` | Open files |
| `Ctrl+N` / `Ctrl+W` | New virtual sheet / close current sheet |
| `Ctrl+E` | Export enabled sheets to PDF |
| `Ctrl+Shift+E` | Export layers as separate PDFs |
| `Ctrl+Shift+S` | Export SVG |
| `Ctrl+P` / `Ctrl+S` | Print / save board settings |
| `Ctrl+C` / `Ctrl+X` / `Ctrl+V` | Copy / cut / paste a template |
| `Delete` | Delete active template |
| `Ctrl++` / `Ctrl+-` / `Ctrl+0` | Zoom in / out / fit view |
| `Ctrl+R` / `Ctrl+Shift+R` | Toggle ruler / clear measurements |
| `Esc` / `Ctrl+Q` | Exit ruler mode / quit |

The shortcut list is also available under **Help → Keyboard shortcuts**.

## Checking a file without the GUI

```bash
python3 diptrace_print.py --check path/to/board.zip
```

This prints the detected format, board dimensions, layer counts and any import warnings. It is not a substitute for visually checking the artwork and a physical test print.

## Repository notes

This repository snapshot does not include the former automated test scripts or their fixtures. Some instructions in [INSTALL.md](INSTALL.md) may still refer to those removed files. `package_release.py` currently expects `VERSION.txt`, which is also absent from this snapshot, so its release-archive command needs that file restored before use.

Main files:

- `diptrace_print.py` — GUI, preview, layout, PDF/SVG output and print dispatch.
- `gerber_x2.py` — Gerber and Excellon parser.
- `windows_print.py` — Windows GDI printing backend.
- `vendor/` — bundled drag-and-drop dependency.
- `INSTALL.md`, `requirements.txt`, `run_windows.bat`, `run_linux.sh` — installation and launch helpers.

## License

The project is distributed under the [MIT License](LICENSE). Bundled third-party components may have their own licenses.
