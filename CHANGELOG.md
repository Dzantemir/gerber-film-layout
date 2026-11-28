# Changelog

User-visible changes are recorded here. See `VERSION.txt` for the current application version.

## 1.4.61

- Add **Edit grid copies independently** on Placement. With one checked layer, at least two grid copies and mirrored-pair printing disabled, select each copy on the preview and move or rotate it independently. Numeric controls, layer mirroring, alternate-column mirroring, frame/marks and negative film apply to the selected copy. Disabling the mode moves the whole grid without discarding individual adjustments; auto-arrange clears them.
- Persist per-copy transforms with the board settings and across sheet switches; retain hidden cells' adjustments when the grid shrinks. Copying a grid cell preserves its effective orientation and rotation; cut/delete of an individual repeated cell is intentionally blocked.
- Apply per-copy changes consistently to PDF, SVG, individual-layer PDF export and direct Windows GDI printing; validate each copy against sheet margins. Overlapping independently placed copies are not automatically detected.
- Added Tk tests for separate dragging, rotation, numeric controls, persistence, switching sheets, resizing, alternate mirroring, copy/paste, fallback and export; added PDF/SVG coordinate and mocked GDI comparisons. Actual Windows and printer hardware remain untested.

## 1.4.60

- Preserve already placed template positions when frame, registration mark, and other spacing parameters change, instead of automatically reallocating all tile slots. New slots use the current spacing; use Auto-arrange checked layers when intentional re-layout is desired.
- Keep the positions of repeated-grid copies when frame or marks change, including after saving/reloading settings and switching sheets. Enlarged frames/marks can overlap at the old spacing; a status warning advises increasing the gap or using auto-arrange.
- Extend the raster cache to include offscreen artwork and the whole page; expand it when a dragged film leaves its previous bounds. Changing a checkbox and returning a film from outside the viewport no longer leaves it cropped. If an expanded cache exceeds the safety budget or allocation fails, fall back to the full vector preview instead of retaining a clipped raster.
- Added real-Tk tests for stable preview/PDF positions, repeated-grid persistence, all viewport edges, quality refresh while zoomed in, and the memory fallback.

## 1.4.59

- Prepared a cleaner GitHub source package: refreshed the README and installation instructions, removed obsolete publishing boilerplate, and excluded local caches and artifacts from source archives.
- Prevent full vector-scene rebuilds during ordinary repeated zooming: scrollbars now overlay the viewport rather than resizing the Canvas when they appear or disappear. Fit view also reuses the existing raster when it is ready.
- Selecting another film or mirrored copy by clicking no longer rebuilds the PCB at mouse-down. The active outline and label are a separate lightweight overlay and follow move, rotation, zoom and pan; the existing artwork raster and instance caches remain in use.
- Added real-Tk checks for repeated zoom across both scrollbar thresholds, fit view, selection of another layer and mirror, movement and rotation with no full redraw; verified with the bundled fixture. Full vector rendering remains necessary for initial or content/settings changes and as a fallback when raster caching is unavailable or over budget.

## 1.4.58

- Preserve the effective Bottom/manual mirror state when copying templates to another sheet. Correct circular Profile footprint bounds and legacy G54Dnn aperture selection.
- Keep thin PDF lines at their specified width instead of enforcing 0.2 pt. Windows GDI uses each template's actual bounds for negative fields, frames and marks; fix double-scaling polygon holes. Windows and physical printers need independent testing.
- SVG output from the GUI now represents the full selected paper and repeats the same rows, columns, positioning and alternating mirroring as PDF, rather than exporting a single tightly cropped film. Direct API calls without a paper retain tight-film mode.
- Reject PDF, SVG and direct GDI output whose transformed artwork or annotations extend outside configured sheet margins, without silently moving or scaling it. The test uses conservative bounding boxes and may reject some borderline rotated geometry. Printer hardware margins can still be larger.
- Show import warnings, ask for confirmation before output, and carry warnings to copied templates. Warn about G74 single-quadrant arcs; warnings are not a guarantee that all unsupported Gerber features are detected.
- Bound the estimated per-sheet raster cache allocation (768 MiB); fall back to vector preview on an excessive estimate or allocation failure. Other memory usage, including other sheets, is not covered by this estimate. Pillow is optional for vector fallback, though recommended for responsive raster interaction.
- Add audit regression and Tk GUI tests to the Linux test script and CI; run non-GUI audit regressions in the Windows test script.

## 1.4.57

- Added Ctrl+N to create a virtual sheet and Ctrl+W to close the current sheet. The close shortcut uses the same confirmation as the tab close button.
- Displayed both shortcuts in the File menu, the built-in keyboard-shortcut list and the README. Added Tk keyboard-event tests with canvas and entry focus, including close confirmation and cancellation.

## 1.4.56

- Added a close × button to every sheet tab and a + tab for creating a new virtual sheet. File menu commands remain available.
- A populated sheet asks for confirmation before closing; closing the last sheet leaves an empty workspace. Closing an inactive tab does not switch or disturb the active sheet.
- Closed tabs release their Canvas and raster resources. Added real Tk checks for mouse and keyboard creation, cancellation and confirmation, inactive/active tabs, and the last-sheet case.

## 1.4.55

- Added 1× and 8× raster preview quality choices alongside 2×, 3×, and 4×. The default remains 3×; the selection persists in application preferences.
- Warned that 8× can require 16 times the bitmap memory of 2×. Raster quality does not change the vector PDF/SVG/print geometry.
- Added tests for settings persistence and real Tk refresh at 1× and 8×, including a vector PDF comparison.

## 1.4.54

- Fixed the blank rectangle left in the sheet grid when dragging a template: the raster cache now captures the actual static page, margins and grid separately instead of painting the old template bounds white.
- Added a GUI regression check for grid pixels during and after a drag and after switching sheets, while keeping the fast raster-drag path.

## 1.4.53

- Fixed slow raster dragging caused by releasing a Tk PhotoImage while it was still attached to a canvas item. This made entering layer mode fail and forced repeated scene rebuilds on every mouse movement.
- Keep the existing layer raster during pauses while the mouse is held; coalesce inexpensive image moves at up to approximately 60 Hz, and avoid per-item canvas calls and empty ruler-overlay rendering when committing a drag.
- Added a real Tk regression test for raster-layer activation, pause and resume, final pending movement, repeated drags, and retained scene mode. If a drag starts before the raster cache is ready, it still uses the vector fallback until release.

## 1.4.52

- Fixed copied circular Gerber flashes: only the center is translated; the radius descriptor is no longer mistaken for a coordinate. This fixes oversized black shapes in the preview and PDF/SVG/print output after paste.
- Added paste regression checks for circular flashes, holes, SVG and the Tkinter copy/paste workflow. Existing copies saved with corrupted radii need to be deleted and pasted again from the original source.

## 1.4.51

- Fixed copied Gerber templates on virtual sheets using the entire A4/A3 paper bounds as their own artwork bounds. Template-specific bounds now drive transforms, frame/registration geometry, negative fields, layout fit, preview hit regions, and PDF/SVG output while `board_bounds` remains the physical paper size.
- Preserved copy/paste placement under the current preview pointer and limited the placement to the printable sheet area when the template fits. Stale pointer coordinates from another sheet are ignored.
- Kept virtual-sheet physical bounds synchronized with paper size and orientation changes without altering imported Gerber board dimensions.
- Added a Tkinter GUI smoke test under Xvfb covering copy → create sheet → paste, a single raster instance, pointer placement, A4 vector PDF output, and sheet switching. Added regression tests for template-bound persistence and virtual paper dimensions.

## 1.4.50

- Fixed a copied template being unexpectedly repeated in the default 2×4 grid on a fresh virtual sheet; new sheets now start with one copy, while saved sheet-specific grids remain unchanged.

## 1.4.49

- Fixed pasted templates appearing as unintended mirrored pairs or negative fields on new virtual sheets; fresh blank sheets now start as a single positive (white-page) layout unless a saved sheet profile says otherwise.
- Paste-at-cursor on a blank virtual sheet now clamps the template to the printable page area when it can fit, instead of leaving it clipped off-page.
- Added regression tests for blank-sheet defaults and paste-position clamping.

## 1.4.48

- Fixed a blank/new sheet inheriting omitted settings (notably negative film mode) from the previously active sheet when the saved app preferences contain only UI options.
- Pasting a template onto a virtual sheet now preserves the physical paper bounds, centers the copied artwork within that page, and keeps the white paper preview visible instead of shrinking the sheet to the source board bounds.

## 1.4.47

- Fixed Copy/Cut → Paste crashing because the `re` module was missing from imports; added a regression test for pasting a template onto a blank sheet.
- Clarified the per-sheet print/export control as “Include entire sheet in print/export”. This independent sheet-level switch includes or excludes the whole page, while per-template print checkboxes choose which artwork appears on an included sheet.

## 1.4.46

- Fixed the multi-sheet preview layout: the sheet tabs and active virtual-sheet canvas now expand to fill the full preview pane/window instead of staying constrained to a shallow strip.
- Moved New virtual sheet and Close current sheet actions into the File menu so they do not take width away from the canvas.

## 1.4.45

- Added virtual-sheet tabs for multiple independent Gerber projects. Dropping multiple ZIP archives opens each archive on its own sheet; dropping raw Gerber/Excellon files prompts whether to add the batch to an existing sheet or create a new one.
- Added per-sheet print/export inclusion and independent per-template Print and Mirror controls. Single templates can be mirrored without creating a paired duplicate; mirrored grid copies inherit that layer's mirror setting.
- Added Copy, Cut, Paste-at-cursor, and Delete for individual layer templates, including clipboard transfer between sheets. Added files merged into a sheet are remembered in the board profile when source files remain available.
- Enabled PDF export as a multi-page vector document across enabled sheets, SVG export as one vector SVG per enabled sheet, and printing of enabled sheets with per-template print selection.
- Added regression checks for standalone mirroring and multi-page PDF assembly.

## 1.4.44

- Added a persistent Raster preview quality setting with 2×, 3×, and 4× options (3× default); higher detail uses more memory and takes longer to prepare.
- While interacting, the preview continues to transform the existing raster for responsiveness; after a pause, it rebuilds the raster at the selected quality while keeping the current preview visible.
- The quality preference is saved automatically with application settings; screen rendering remains raster-only and PDF/SVG export and printing remain vector.

## 1.4.43

- Fixed a Tkinter callback crash when a delayed raster refresh runs after the preview image item has been removed; the raster item is safely recreated instead of indexing an empty item list.
- Added a regression test for recovery from a missing Canvas raster item.

## 1.4.42

- The virtual-sheet preview now remains rasterized after scene generation; pan, zoom, layer movement, and rotation reuse and transform cached raster imagery.
- Raster source images are retained at 2× screen resolution for improved normal-zoom clarity; very high zoom may soften.
- Removed the raster optimization toggle: raster preview is always used when Pillow is available.
- Vector output remains separate and unchanged for PDF/SVG export and printing.
- Added regression checks for permanent raster installation, 2× cache dimensions, and committing moved raster layers without revealing vectors.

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
