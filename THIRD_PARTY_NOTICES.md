# Third-party components

## TkinterDnD2 / tkdnd

The `vendor/tkinterdnd2` directory bundles TkinterDnD2 0.7.0 and the Windows/Linux tkdnd extension files used by this project, so file drag-and-drop works without a separate pip installation. Unused macOS binaries, Windows linker import libraries, and packaging hooks are omitted from the source archive. TkinterDnD2 is distributed under the MIT License; a copy is in [`third_party/TkinterDnD2-LICENSE.txt`](third_party/TkinterDnD2-LICENSE.txt).

Upstream project: <https://github.com/Eliav2/tkinterdnd2>

## Pillow

Pillow is an installed runtime dependency used only for temporary raster previews during interactive movement. It is not copied into the source archive; Windows executable builds bundle the installed Pillow package. Pillow is distributed under the HPND license; see the package metadata and <https://python-pillow.org/> for license details.
