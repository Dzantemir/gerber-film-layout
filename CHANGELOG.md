# Changelog

User-visible changes are recorded here. See `VERSION.txt` for the current application version.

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
