# Changelog

User-visible changes are recorded here. See `VERSION.txt` for the current application version.

## 1.4.41

- Coalesced interactive raster updates with a 33 ms timer (about a 30 FPS target); this is a scheduling cap, not a measured frame-rate claim.
- Reworked scene snapshots as short cooperative chunks, avoiding a synchronous multi-second Canvas conversion when interaction begins.
- Added an App settings switch for the raster interaction preview; the preference is saved automatically. Settled preview and PDF/SVG export remain vector.
- Added regression coverage for the raster frame timer and the 33 ms coalescing interval.

## 1.4.40

- Temporary raster previews now honor miter joins so registration/frame corners stay sharp instead of appearing rounded.
- Registration marks are drawn above the active-selection contrast halo, preventing a white halo from masking a cross at the selected film corner.
- Added a regression check for sharp rasterized miter corners.

## 1.4.39

- During pan, zoom, layer move, and rotation, show a temporary raster proxy and restore the exact vector preview after a short pause or release.
- PDF/SVG export and settled preview remain vector; raster support is provided by Pillow.
- Added tests for transparent, tagged rasterization of basic Canvas shapes.

## 1.4.38

- Panning now translates existing Canvas items and hit-test regions instead of rebuilding the full Gerber scene for every pointer event.
- Preview scrollbar positions stay synchronized during pan; panning remains clamped to the virtual sheet.
- Added regression checks that panning performs Canvas moves without invoking scene redraws.

## 1.4.37

- Accelerated preview redraws with a per-layer primitive index, conservative per-object viewport culling, and cached affine transforms.
- Kept the original Gerber compositing order while drawing indexed layer lists, including when manually placed layers overlap.
- Added regression checks for transform equivalence/inversion, conservative primitive bounds, and per-layer indexing.

## 1.4.36

- Refined left-panel wheel handling: scroll the active tab only when its content is taller than the viewport; short groups and the tab strip stay fixed.

## 1.4.35

- Disabled accidental mouse-wheel scrolling over the left settings panel so tab groups remain fixed; explicit tab scrollbars remain available for long content.
- Added horizontal and vertical preview scrollbars that appear when the virtual sheet is larger than the visible canvas and navigate the sheet at any zoom level.

## 1.4.34

- Added a saved preference to show or hide the zoom controls in the preview, accessible from **View → Show zoom controls** and the App settings tab.
- Added keyboard shortcuts for open, exports, print, save settings, zoom, fit view, ruler, clearing measurements, and exit; added **Help → Keyboard shortcuts**.
- Added an App setting to show or hide the layer-name hover tooltip; the choice is saved automatically.
- Bundled TkinterDnD2 and platform-specific tkdnd files so dropping Gerber ZIPs/files/folders works without installing a separate Python package.
- Added a high-contrast active-film outline and label in the preview.
- Refined layer placement, preview navigation, and per-tab scrolling in earlier 1.4.x updates.

## Compatibility notes

- Python 3.10 or newer and Tkinter are required.
- `pywin32` is optional and only needed for direct Windows GDI printing and printer-driver settings.
- DipTrace `.dipxml` files are not supported; export Gerber RS-274X/X2 and Excellon instead.
- Printer tests are mocked; verify scale and margins on the actual printer before production use.
