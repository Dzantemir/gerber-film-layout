#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gerber Film Layout: Gerber/Excellon photomask layout and 1:1 vector PDF exporter.

Gerber parsing/export uses the Python standard library; bundled TkinterDnD2 enables file drag-and-drop. Target: Windows 10/11 and Linux with Tkinter.
"""
from __future__ import annotations

import math
import os
import re
import sys
import json
import tempfile
import shutil
import time
import zlib
try:
    from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageTk
except ImportError:  # vector preview remains functional without raster interaction support
    Image = ImageColor = ImageDraw = ImageFont = ImageTk = None
try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except ImportError:  # parsing/export still work without a GUI
    tk = ttk = filedialog = messagebox = None
_VENDOR_PATH=os.path.join(os.path.dirname(os.path.abspath(__file__)),"vendor")
if os.path.isdir(_VENDOR_PATH) and _VENDOR_PATH not in sys.path:
    sys.path.insert(0,_VENDOR_PATH)
try:
    from tkinterdnd2 import COPY as DND_COPY, DND_FILES, REFUSE_DROP, TkinterDnD
except ImportError:  # opening files from the menu remains available without drag-and-drop support
    DND_COPY = "copy"
    REFUSE_DROP = "refuse_drop"
    DND_FILES = None
    TkinterDnD = None
import subprocess
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

APP_NAME = "Gerber Film Layout"
MM_TO_PT = 72.0 / 25.4
# Estimated RGBA cache plus one working buffer, per active sheet. Prevent a
# single very large preview allocation from exhausting the process at 8x.
RASTER_CACHE_LIMIT_BYTES = 768 * 1024 * 1024
# A 32-bit process only has ~2 GB of address space in total, so a 768 MB
# bitmap budget can starve Tk and Pillow before the fallback triggers.
if sys.maxsize <= 2**32:
    RASTER_CACHE_LIMIT_BYTES = 256 * 1024 * 1024


@dataclass
class Primitive:
    key: str
    kind: str                    # line, polyline, polygon, circle
    pts: list[tuple[float,float]]
    width: float = 0.1           # mm
    fill: bool = False
    hole_d: float = 0.0
    polarity: str = "dark"       # Gerber dark/clear image polarity
    bounds: Optional[tuple[float, float, float, float]] = field(default=None, init=False, repr=False)

    def __post_init__(self):
        """Cache conservative source-space bounds (used for layer extents and output validation)."""
        if not self.pts:
            return
        if self.kind == "circle" and len(self.pts) >= 2:
            x, y = self.pts[0]
            radius = max(abs(self.pts[1][0]), abs(self.hole_d) / 2.0)
            pad = abs(self.width) / 2.0
            self.bounds = (x-radius-pad, y-radius-pad, x+radius+pad, y+radius+pad)
            return
        xs = [point[0] for point in self.pts]
        ys = [point[1] for point in self.pts]
        # Unfilled paths are stroked; include stroke and any rendered center hole
        # so the extent is conservative and never smaller than the visible artwork.
        pad = (abs(self.width) / 2.0 if not self.fill else 0.0) + abs(self.hole_d) / 2.0
        self.bounds = (min(xs)-pad, min(ys)-pad, max(xs)+pad, max(ys)+pad)


@dataclass
class LayerTransform:
    """Per-layer placement in board coordinates (mm, degrees, reflection)."""
    dx: float = 0.0
    dy: float = 0.0
    angle_deg: float = 0.0
    mirror_x: bool = False


@dataclass
class BoardDoc:
    filename: str
    units: str
    board_bounds: tuple[float,float,float,float]
    primitives: list[Primitive]
    layer_labels: dict[str,str]
    layer_counts: dict[str,int]
    warnings: list[str] = field(default_factory=list)
    source_format: str = "Gerber RS-274X / X2 and Excellon"
    default_on: set[str] = field(default_factory=set)
    # A virtual sheet has physical paper bounds in ``board_bounds``. Each
    # pasted template still needs its own original board/film footprint for
    # transforms, registration marks, negative fields and layout spacing.
    # Imported Gerber documents leave this empty and use board_bounds for all
    # layers, preserving the legacy single-board behaviour.
    layer_bounds: dict[str, tuple[float, float, float, float]] = field(default_factory=dict)

    @property
    def width(self): return self.board_bounds[2]-self.board_bounds[0]
    @property
    def height(self): return self.board_bounds[3]-self.board_bounds[1]


def layer_board_bounds(doc: BoardDoc, key: str) -> tuple[float, float, float, float]:
    """Return a layer's board footprint, separate from virtual paper bounds."""
    bounds=(getattr(doc,"layer_bounds",None) or {}).get(key) if doc is not None else None
    if bounds is None:
        return tuple(doc.board_bounds)
    try:
        values=tuple(float(value) for value in bounds)
        if len(values)==4 and values[2]>values[0] and values[3]>values[1]:
            return values
    except (TypeError,ValueError):
        pass
    return tuple(doc.board_bounds)


# Drawing/assembly/drill layers are legitimately assembled from several files; film layers are not.
_DUPLICATE_WARN_LAYERS = ("gerber:copper_", "gerber:mask_", "gerber:paste_", "gerber:legend_", "gerber:profile")
_GERBER_SNIFF = (b"%FS", b"%MO", b"%ADD", b"%AM", b"%TF.FILEFUNCTION")
_EXCELLON_SNIFF = (b"M48", b";FILE_FORMAT", b";FORMAT={", b"METRIC,", b"INCH,")
_EXCELLON_TOOL_BYTES_RE = re.compile(rb"(?:^|\n)\s*T0*\d+C[0-9.]+")
MAX_ZIP_MEMBER_BYTES = 80 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 600 * 1024 * 1024


def _shapes_extent(shapes, include_stroke: bool):
    """Running min/max over shape points without building intermediate point lists."""
    x0 = y0 = float("inf")
    x1 = y1 = float("-inf")
    for sh in shapes:
        pts = sh.pts
        if sh.kind == "circle" and len(pts) >= 2:
            x, y = pts[0]
            r = abs(pts[1][0])
            lo_x, hi_x, lo_y, hi_y = x - r, x + r, y - r, y + r
        elif pts:
            xs = [pt[0] for pt in pts]
            ys = [pt[1] for pt in pts]
            lo_x, hi_x, lo_y, hi_y = min(xs), max(xs), min(ys), max(ys)
            if include_stroke and sh.width > 0 and sh.kind == "line":
                half = sh.width / 2
                lo_x -= half; lo_y -= half; hi_x += half; hi_y += half
        else:
            continue
        if lo_x < x0: x0 = lo_x
        if lo_y < y0: y0 = lo_y
        if hi_x > x1: x1 = hi_x
        if hi_y > y1: y1 = hi_y
    return None if x0 == float("inf") else (x0, y0, x1, y1)


def parse_gerber_sources(sources, filename: str, source_format: str = "Gerber RS-274X / X2 and Excellon",
                         extra_warnings=()) -> BoardDoc:
    """Read a set of Gerber files and keep each FileFunction as a print layer."""
    try:
        from gerber_x2 import parse_gerber, parse_excellon
    except ImportError:
        from .gerber_x2 import parse_gerber, parse_excellon

    merged = {}
    warnings = list(extra_warnings)
    for source_name, raw in sources:
        if not raw:
            continue
        # One bytes-level upper() instead of decoding and upper-casing the whole file as text.
        head = raw.upper()
        head_top = head[:16384]
        # RS-274X files need not contain X2 attributes. Detect the core
        # parameter blocks (units, format, apertures, or aperture macros),
        # including files whose first aperture definition occurs much later.
        if any(token in head for token in _GERBER_SNIFF):
            layer = parse_gerber(raw, source_name)
        elif (any(tok in head_top for tok in _EXCELLON_SNIFF)
              or _EXCELLON_TOOL_BYTES_RE.search(head_top)
              or source_name.lower().endswith((".drl", ".xln", ".exc"))):
            layer = parse_excellon(raw, source_name)
        else:
            warnings.append(f"Skipped unsupported file: {source_name}")
            continue
        del head, head_top
        warnings.extend(layer.warnings)
        if not layer.shapes:
            if layer.function:
                if layer.key not in merged:
                    merged[layer.key]=layer
                if "nonplated" in layer.function.lower() or "npth" in layer.function.lower():
                    warnings.append(f"{source_name}: NPTH layer is present but contains no drill coordinates.")
            continue
        if layer.key not in merged:
            merged[layer.key] = layer
        else:
            previous = merged[layer.key]
            if layer.key.startswith(_DUPLICATE_WARN_LAYERS):
                # Two files for one copper/mask/legend layer is usually a duplicate export.
                warnings.append(f"{source_name}: maps to the same layer as {previous.source_name or 'an earlier file'} "
                                f"({layer.label}); the geometry was merged. Remove a duplicate file if this is unintended.")
            previous.shapes.extend(layer.shapes)
            previous.warnings.extend(layer.warnings)

    if not merged:
        raise ValueError("No supported Gerber/Excellon geometry was found in the selected files.")

    primitives=[]; labels={}; counts={}
    for key, layer in merged.items():
        labels[key]=layer.label
        counts[key]=len(layer.shapes)
        for shape in layer.shapes:
            primitives.append(Primitive(key,shape.kind,shape.pts,shape.width,shape.fill,
                                        shape.hole_d,shape.polarity))

    # Prefer the explicit board profile. If not present, derive the extent from
    # all artwork including stroke radii and flash radii.
    profile = merged.get("gerber:profile")
    extent = _shapes_extent(profile.shapes, False) if profile else None
    if extent is None:
        extent = _shapes_extent((s for layer in merged.values() for s in layer.shapes), True)
    if extent is None:
        raise ValueError("Gerber files contain no coordinates from which to determine board size.")
    bounds = extent
    if bounds[2]-bounds[0] <= 0 or bounds[3]-bounds[1] <= 0:
        raise ValueError("Gerber geometry has zero size. Check the FS coordinate format and MO units.")

    # Sensible first view: top copper (or bottom copper if that's all we have)
    # and board profile. Drill marks remain available as a separate optional layer.
    default_on=set()
    if "gerber:copper_top" in labels:
        default_on.add("gerber:copper_top")
    elif "gerber:copper_bottom" in labels:
        default_on.add("gerber:copper_bottom")
    if "gerber:profile" in labels:
        default_on.add("gerber:profile")
    if not default_on:
        default_on.add(next(iter(labels)))
    return BoardDoc(os.path.abspath(filename),"mm",bounds,primitives,labels,counts,
                  warnings,source_format,default_on)


def parse_gerber_zip(path: str) -> BoardDoc:
    """Load all Gerber/Excellon layers from a ZIP; X2 attributes beat filenames."""
    sources=[]; skipped=[]; total=0
    try:
        with zipfile.ZipFile(path,"r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name=info.filename
                if not (info.flag_bits & 0x800):
                    # Archives from Russian Windows store OEM cp866 names without the UTF-8 flag.
                    try: name=name.encode("cp437").decode("cp866")
                    except (UnicodeError, ValueError): pass
                # The header size can lie, so the limit is enforced while reading.
                with zf.open(info) as member:
                    raw=member.read(MAX_ZIP_MEMBER_BYTES+1)
                total+=len(raw)   # everything actually decompressed counts, including skipped members
                if total>MAX_ZIP_TOTAL_BYTES:
                    raise ValueError(f"The ZIP expands to more than {MAX_ZIP_TOTAL_BYTES//2**20} MiB; refusing to load it.")
                if len(raw)>MAX_ZIP_MEMBER_BYTES:
                    skipped.append(f"Skipped {name}: larger than {MAX_ZIP_MEMBER_BYTES//2**20} MiB.")
                    continue
                if not raw.strip():
                    continue
                sources.append((name,raw))
    except (zipfile.BadZipFile, OSError) as e:
        raise ValueError(f"Could not open ZIP: {e}") from e
    return parse_gerber_sources(sources,path,extra_warnings=skipped)


def parse_gerber_files(paths) -> BoardDoc:
    sources=[]
    for path in paths:
        p=Path(path)
        try: raw=p.read_bytes()
        except OSError as e: raise ValueError(f"Could not read {p.name}: {e}") from e
        sources.append((p.name,raw))
    if len(paths)==1:
        fmt="Gerber RS-274X / X2 and Excellon"
    else:
        fmt=f"Gerber set ({len(paths)} files)"
    filename=paths[0]
    return parse_gerber_sources(sources,filename,fmt)


PAPER_MM={"A4":(210.0,297.0),"A3":(297.0,420.0),"A5":(148.0,210.0),"Letter":(215.9,279.4),"Legal":(215.9,355.6)}


def grid_geometry(doc: BoardDoc, cols: int, rows: int, gap: float, margin: float,
                  paper: str, landscape: bool, fit: bool, layout_bounds=None,
                  allow_overflow: bool=False):
    pw,ph=PAPER_MM.get(paper,PAPER_MM["A4"])
    if landscape: pw,ph=ph,pw
    lminx,lminy,lmaxx,lmaxy=layout_bounds or doc.board_bounds
    bw,bh=lmaxx-lminx,lmaxy-lminy
    gridw=cols*bw+(cols-1)*gap
    gridh=rows*bh+(rows-1)*gap
    availw,availh=pw-2*margin,ph-2*margin
    if availw<=0 or availh<=0: raise ValueError("Margins exceed the paper size.")
    scale=1.0
    if fit:
        scale=min(1.0,availw/max(gridw,0.001),availh/max(gridh,0.001))
    if not allow_overflow and (gridw*scale>availw+1e-7 or gridh*scale>availh+1e-7):
        raise ValueError(f"The layout does not fit on {paper} at 1:1 scale. Required: {gridw:.1f} × {gridh:.1f} mm, available {availw:.1f} × {availh:.1f} mm. Choose landscape orientation, A3, or reduce the number of copies.")
    left=(pw-gridw*scale)/2.0
    bottom=(ph-gridh*scale)/2.0
    # x0/y0 are page coordinates of the local coordinate origin (0,0),
    # not of the untransformed board corner. This keeps rotated/moved layers in-page.
    x0=left-lminx*scale
    y0=bottom-lminy*scale
    return pw,ph,scale,x0,y0,bw,bh


def pdf_num(x):
    s = f"{x:.4f}".rstrip("0").rstrip(".") or "0"
    return "0" if s == "-0" else s


def _polygon_centroid(pts):
    if not pts:
        return 0.0, 0.0
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    n = len(pts)
    return sum(x for x, _ in pts) / n, sum(y for _, y in pts) / n


def pdf_escape(s: str) -> str:
    return s.replace("\\","\\\\").replace("(","\\(").replace(")","\\)")


def is_bottom_layer(key: str) -> bool:
    return any(tag in key for tag in ("gerber:copper_bottom", "gerber:mask_bottom",
                                      "gerber:paste_bottom", "gerber:legend_bottom",
                                      "gerber:drawing_bottom"))


def is_mask_artwork(key: str) -> bool:
    """Layers whose dark image represents copper/usable photoresist."""
    return key.startswith(("gerber:copper_", "gerber:mask_", "gerber:paste_"))


def primitive_is_white(p: "Primitive", negative_mask: bool=False) -> bool:
    """Return the output polarity for one *independent* photoplot layer.

    Normal image: dark Gerber features stay black and clear-polarity features
    knock them out to white. Negative image: those two polarities are reversed.
    The caller supplies a single layer and paints its own background, so this
    is deliberately independent of the layer's semantic name (copper, mask,
    paste, legend, inner copper, profile, etc.).
    """
    source_clear = (p.polarity == "clear")
    return (not source_clear) if negative_mask else source_clear


def mirror_partner(key: str, labels: dict[str, str]) -> Optional[str]:
    """Return the matching layer on the opposite side, where one exists."""
    fixed = {
        "gerber:copper_top": "gerber:copper_bottom", "gerber:copper_bottom": "gerber:copper_top",
        "gerber:mask_top": "gerber:mask_bottom", "gerber:mask_bottom": "gerber:mask_top",
        "gerber:paste_top": "gerber:paste_bottom", "gerber:paste_bottom": "gerber:paste_top",
        "gerber:legend_top": "gerber:legend_bottom", "gerber:legend_bottom": "gerber:legend_top",
        "gerber:drawing_top": "gerber:drawing_bottom", "gerber:drawing_bottom": "gerber:drawing_top",
    }
    if key in fixed and fixed[key] in labels:
        return fixed[key]
    return None


def layer_affine_matrix(doc: BoardDoc, key: str, transform: Optional[LayerTransform] = None,
                        mirror_bottom: bool = True, mirror_alt: bool = False,
                        mirror_pair: bool = False) -> tuple[float, float, float, float, float, float]:
    """Return flattened 2D affine coefficients (a, b, tx, c, d, ty) mapping board->sheet mm."""
    minx, miny, maxx, maxy = layer_board_bounds(doc, key)
    cx, cy = (minx + maxx) / 2.0, (miny + maxy) / 2.0
    tr = transform or LayerTransform()
    bottom_reflection = bool(mirror_bottom and is_bottom_layer(key))
    reflect_x = bool(tr.mirror_x) ^ bool(mirror_alt) ^ bottom_reflection
    sx = -1.0 if reflect_x else 1.0
    if abs(tr.angle_deg) > 1e-10:
        ang = math.radians(tr.angle_deg)
        cos_a, sin_a = math.cos(ang), math.sin(ang)
    else:
        cos_a, sin_a = 1.0, 0.0
    px = -1.0 if mirror_pair else 1.0
    a = px * cos_a * sx
    b = -px * sin_a
    c = sin_a * sx
    d = cos_a
    tx = (cx + tr.dx) - (a * cx + b * cy)
    ty = (cy + tr.dy) - (c * cx + d * cy)
    return a, b, tx, c, d, ty


def transform_xy(x: float, y: float, doc: BoardDoc, key: str,
                 transforms: Optional[dict] = None,
                 mirror_bottom: bool = True, mirror_alt: bool = False,
                 mirror_pair: bool = False) -> tuple[float, float]:
    """Apply bottom/alternate reflection, then a group rotation and translation."""
    tr = (transforms or {}).get((key, bool(mirror_pair)), (transforms or {}).get(key, LayerTransform()))
    a, b, tx, c, d, ty = layer_affine_matrix(doc, key, tr, mirror_bottom, mirror_alt, mirror_pair)
    return a * x + b * y + tx, c * x + d * y + ty


def _make_preview_transform(doc: BoardDoc, key: str, transform: LayerTransform,
                            mirror_bottom: bool, mirror_alt: bool,
                            mirror_pair: bool = False):
    """Precompute the affine transform for the hot preview vertex loop."""
    minx, miny, maxx, maxy = layer_board_bounds(doc, key)
    cx, cy = (minx + maxx) / 2.0, (miny + maxy) / 2.0
    tr = transform or LayerTransform()
    bottom_reflection = bool(mirror_bottom and is_bottom_layer(key))
    reflect_x = bool(tr.mirror_x) ^ bool(mirror_alt) ^ bottom_reflection
    a, b, tx, c, d, ty = layer_affine_matrix(doc, key, tr, mirror_bottom, mirror_alt, mirror_pair)
    if abs(tr.angle_deg) > 1e-10:
        angle = math.radians(tr.angle_deg)
        cosine, sine = math.cos(angle), math.sin(angle)
    else:
        cosine, sine = 1.0, 0.0
    mirror_sum = minx + maxx
    dx, dy = tr.dx, tr.dy
    paired = bool(mirror_pair)

    def apply(x, y):
        return a * x + b * y + tx, c * x + d * y + ty

    def undo(rx, ry):
        if paired:
            rx = 2.0 * (cx + dx) - rx
        rx -= dx
        ry -= dy
        vx, vy = rx - cx, ry - cy
        x = cx + vx * cosine + vy * sine
        y = cy - vx * sine + vy * cosine
        if reflect_x:
            x = mirror_sum - x
        return x, y

    apply.inverse = undo
    return apply


def _index_preview_primitives(doc: BoardDoc) -> dict[str, list[tuple[int, Primitive]]]:
    """Build a stable per-layer index once when a document is loaded."""
    if hasattr(doc, "_layer_art_bounds_cache"):
        doc._layer_art_bounds_cache = {}
    if hasattr(doc, "_layer_art_hull_cache"):
        doc._layer_art_hull_cache = {}
    by_layer = {key: [] for key in doc.layer_labels}
    for index, primitive in enumerate(doc.primitives):
        by_layer.setdefault(primitive.key, []).append((index, primitive))
    return by_layer


def profile_layer_key(doc: BoardDoc) -> str:
    if "gerber:profile" in doc.layer_labels: return "gerber:profile"
    if "outline" in doc.layer_labels: return "outline"
    return "gerber:profile"


def primary_group_key(doc: BoardDoc, selected: set[str]) -> str:
    """Pick the selected artwork layer whose transform anchors frame/crosses/background."""
    priority = ["gerber:copper_top", "gerber:copper_bottom"]
    for key in priority:
        if key in selected:
            return key
    for key in doc.layer_labels:
        if key in selected and is_mask_artwork(key):
            return key
    for key in doc.layer_labels:
        if key in selected:
            return key
    return profile_layer_key(doc)


def compute_layout_bounds(doc: BoardDoc, selected: set[str],
                           transforms: Optional[dict[str, LayerTransform]]=None,
                           mirror_bottom: bool=True, negative_mask: bool=False,
                           frame_enabled: bool=False, frame_width: float=0.0,
                           crosses_enabled: bool=False, cross_size: float=2.5,
                           cross_offset: float=2.0,
                           frame_offset: float=1.0,
                           mirror_pair: bool=False, mirror_alt: bool=False) -> tuple[float,float,float,float]:
    """Page bounds include layer, negative field, registration crosses and outer frame."""
    transforms=transforms or {}
    keys=set(selected)
    gkey=primary_group_key(doc,selected)
    if negative_mask or frame_enabled or crosses_enabled:
        keys.add(gkey)
    if not keys:
        keys.add(profile_layer_key(doc))
    pts=[]
    instances=[(key,paired) for key in sorted(keys)
               for paired in ((False,True) if mirror_pair and key in selected else (False,))]
    for key,paired in instances:
        minx,miny,maxx,maxy=layer_board_bounds(doc,key)
        corners=((minx,miny),(maxx,miny),(maxx,maxy),(minx,maxy))
        for x,y in corners:
            pts.append(transform_xy(x,y,doc,key,transforms,mirror_bottom,mirror_alt,paired))
    annotation_keys=[(key,paired) for key in (sorted(selected) if selected else [gkey])
                     for paired in ((False,True) if mirror_pair and key in selected else (False,))]
    if frame_enabled and frame_width>0:
        for key,paired in annotation_keys:
            minx,miny,maxx,maxy=layer_board_bounds(doc,key)
            off=max(0.0,frame_offset)+max(0.0,frame_width)
            frame_corners=[(minx-off,miny-off),(maxx+off,miny-off),
                           (maxx+off,maxy+off),(minx-off,maxy+off)]
            pts.extend(transform_xy(x,y,doc,key,transforms,mirror_bottom,mirror_alt,paired) for x,y in frame_corners)
    if crosses_enabled:
        for key,paired in annotation_keys:
            minx,miny,maxx,maxy=layer_board_bounds(doc,key)
            off=max(0.0,cross_offset)+(max(0.0,frame_offset)+max(0.0,frame_width) if frame_enabled and frame_width>0 else 0.0)
            centers=[(minx-off,miny-off),(maxx+off,miny-off),
                     (minx-off,maxy+off),(maxx+off,maxy+off)]
            for cx,cy in centers:
                for x1,y1,x2,y2 in _cross_points(cx,cy,cross_size):
                    pts.append(transform_xy(x1,y1,doc,key,transforms,mirror_bottom,mirror_alt,paired))
                    pts.append(transform_xy(x2,y2,doc,key,transforms,mirror_bottom,mirror_alt,paired))
    if not pts:
        return doc.board_bounds
    xs=[x for x,y in pts]; ys=[y for x,y in pts]
    return min(xs),min(ys),max(xs),max(ys)


def _get_grid_copy_extra(grid_transforms, key, row, col, paired=False):
    if not grid_transforms:
        return None
    extra=grid_transforms.get((key,row,col,bool(paired)))
    if extra is None and not paired:
        extra=grid_transforms.get((key,row,col))
    return extra


def grid_cell_transforms(transforms,grid_transforms,selected,row,col):
    """Combine common layer transforms with per-grid-copy adjustments."""
    if not grid_transforms:
        return transforms
    result=dict(transforms or {})
    for key in selected:
        for paired in (False, True):
            extra=_get_grid_copy_extra(grid_transforms,key,row,col,paired)
            if extra is None:
                continue
            base=result.get((key,paired),result.get(key,LayerTransform()))
            result[(key,paired)]=LayerTransform(base.dx+extra.dx,base.dy+extra.dy,
                                                base.angle_deg+extra.angle_deg,base.mirror_x)
    return result


def raster_instance_tag(key,paired,cell=None):
    base=f"instance::{key}::{int(bool(paired))}"
    return base if cell is None else f"{base}::cell::{cell[0]}::{cell[1]}"


def decode_raster_instance_tag(tag):
    text=tag[len("instance::"):]
    cell=None
    if "::cell::" in text:
        text,row,col=text.rsplit("::",2)
        text=text[:-len("::cell")]
        cell=(int(row),int(col))
    key,paired=text.rsplit("::",1)
    return key,bool(int(paired)),cell


def validate_output_placement(doc,selected,transforms,mirror_bottom,negative_mask,
                              frame_enabled,frame_width,crosses_enabled,cross_size,
                              cross_offset,frame_offset,mirror_pair,cols,rows,gap,
                              margin,pw,ph,scale,x0,y0,bw,bh,layout_origin_shift=(0.0,0.0),
                              mirror_alt=False,cross_width=0.1,grid_transforms=None,
                              _single_alt=False):
    """Reject output outside sheet margins without recentering manual moves.

    grid_geometry centers the *base* layout; actual transforms can then move a
    film or its marks outside the page. Check the full transformed placement.
    """
    if not selected:
        return
    if grid_transforms:
        for row in range(rows):
            for col in range(cols):
                local=grid_cell_transforms(transforms,grid_transforms,selected,row,col)
                validate_output_placement(doc,selected,local,mirror_bottom,negative_mask,
                    frame_enabled,frame_width,crosses_enabled,cross_size,cross_offset,frame_offset,
                    mirror_pair,1,1,gap,margin,pw,ph,scale,
                    x0+col*(bw+gap)*scale,y0+row*(bh+gap)*scale,bw,bh,
                    layout_origin_shift,False,cross_width,None,bool(mirror_alt and col%2))
        return
    bounds=list(compute_layout_bounds(doc,selected,transforms,mirror_bottom,negative_mask,
        frame_enabled,frame_width,crosses_enabled,cross_size,cross_offset,frame_offset,mirror_pair,_single_alt))
    if mirror_alt and cols>1:
        alternate_bounds=compute_layout_bounds(doc,selected,transforms,mirror_bottom,negative_mask,
            frame_enabled,frame_width,crosses_enabled,cross_size,cross_offset,frame_offset,mirror_pair,True)
        bounds=[min(bounds[0],alternate_bounds[0]),min(bounds[1],alternate_bounds[1]),
                max(bounds[2],alternate_bounds[2]),max(bounds[3],alternate_bounds[3])]
    if crosses_enabled:
        # Round-capped registration lines extend beyond their endpoints.
        pad=max(0.02,cross_width)/2
        bounds=[bounds[0]-pad,bounds[1]-pad,bounds[2]+pad,bounds[3]+pad]
    # Artwork can extend beyond the nominal board profile. Checking the cached
    # layer convex hull gives bit-for-bit identical extreme bounds in O(H) instead
    # of iterating over every primitive in O(N).
    alt_values = (False, True) if mirror_alt and cols > 1 else (_single_alt,)
    for key in selected:
        for paired in ((False, True) if mirror_pair else (False,)):
            tr = (transforms or {}).get((key, bool(paired)), (transforms or {}).get(key, LayerTransform()))
            if abs(tr.angle_deg % 90.0) < 1e-9:
                ax0, ay0, ax1, ay1 = _layer_art_bounds(doc, key)
                ext_pts = ((ax0, ay0), (ax1, ay0), (ax1, ay1), (ax0, ay1))
            else:
                ext_pts = _layer_art_hull(doc, key)
            for alternate in alt_values:
                a, b, tx, c, d, ty = layer_affine_matrix(doc, key, tr, mirror_bottom, alternate, paired)
                for x, y in ext_pts:
                    xx = a * x + b * y + tx
                    yy = c * x + d * y + ty
                    if xx < bounds[0]: bounds[0] = xx
                    if yy < bounds[1]: bounds[1] = yy
                    if xx > bounds[2]: bounds[2] = xx
                    if yy > bounds[3]: bounds[3] = yy
    ox=x0+layout_origin_shift[0]; oy=y0+layout_origin_shift[1]
    left=ox+bounds[0]*scale
    bottom=oy+bounds[1]*scale
    right=ox+((cols-1)*(bw+gap)+bounds[2])*scale
    top=oy+((rows-1)*(bh+gap)+bounds[3])*scale
    tolerance=1e-6
    if (left < margin-tolerance or bottom < margin-tolerance or
        right > pw-margin+tolerance or top > ph-margin+tolerance):
        raise ValueError("The actual template placement or its marks extend beyond "
            "the sheet margins. Move the template inside the page before exporting or printing "
            f"(bounds {left:.2f}, {bottom:.2f} to {right:.2f}, {top:.2f} mm).")


def _clamp_paste_offset(source_bounds, sheet_bounds, dx, dy, margin=0.0):
    """Keep a centered copied board within a virtual paper sheet when possible."""
    sx0,sy0,sx1,sy1=map(float,source_bounds)
    dx0,dy0,dx1,dy1=map(float,sheet_bounds)
    source_cx=(sx0+sx1)/2.0; source_cy=(sy0+sy1)/2.0
    sheet_cx=(dx0+dx1)/2.0; sheet_cy=(dy0+dy1)/2.0
    base_x=sheet_cx-source_cx; base_y=sheet_cy-source_cy
    safe=max(0.0,float(margin))
    lo_x=dx0+safe-(sx0+base_x); hi_x=dx1-safe-(sx1+base_x)
    lo_y=dy0+safe-(sy0+base_y); hi_y=dy1-safe-(sy1+base_y)
    clamped_x=max(lo_x,min(hi_x,float(dx))) if lo_x<=hi_x else 0.0
    clamped_y=max(lo_y,min(hi_y,float(dy))) if lo_y<=hi_y else 0.0
    return clamped_x,clamped_y


def _cross_points(cx: float, cy: float, size: float):
    h = max(0.1, size) / 2.0
    return ((cx-h, cy, cx+h, cy), (cx, cy-h, cx, cy+h))


def _tile_annotation_extents(frame_enabled, frame_width, frame_offset,
                             crosses_enabled, cross_size, cross_offset, cross_width):
    frame_extent=(max(0.0,frame_offset)+max(0.0,frame_width)
                  if frame_enabled and frame_width>0 else 0.0)
    cross_extent=(max(0.0,cross_offset)+frame_extent+max(0.1,cross_size)/2+
                  max(0.02,cross_width)/2 if crosses_enabled else 0.0)
    return frame_extent,cross_extent


@dataclass
class TilePlacement:
    """Exact sheet placement for one copy/mirror instance of a single layer."""
    key: str
    row: int
    col: int
    paired: bool
    slot_dx: float
    slot_dy: float
    transform: LayerTransform
    mirror_alt: bool
    bounds: tuple[float, float, float, float]
    # None means use the writer's legacy sheet-wide setting.
    negative: Optional[bool] = None


def _placement_negative_flags(jobs, placements, negative_mask):
    if placements is not None:
        if len(placements) != len(jobs):
            raise ValueError("Placement and output job counts differ.")
        return [bool(negative_mask) if p.negative is None else bool(p.negative) for p in placements]
    return [bool(negative_mask)] * len(jobs)


def _layer_art_bounds(doc: BoardDoc, key: str) -> tuple[float, float, float, float]:
    """Cached union of board footprint and primitive bounds for one layer."""
    cache = getattr(doc, "_layer_art_bounds_cache", None)
    if cache is None:
        cache = {}
        doc._layer_art_bounds_cache = cache
    cached = cache.get(key)
    if cached is not None:
        return cached
    b = list(layer_board_bounds(doc, key))
    for p in getattr(doc, "primitives", ()):
        if p.key == key and p.bounds is not None:
            px0, py0, px1, py1 = p.bounds
            if px0 < b[0]: b[0] = px0
            if py0 < b[1]: b[1] = py0
            if px1 > b[2]: b[2] = px1
            if py1 > b[3]: b[3] = py1
    result = (b[0], b[1], b[2], b[3])
    cache[key] = result
    return result


def _convex_hull(points: list[tuple[float, float]]) -> tuple[tuple[float, float], ...]:
    """Andrew's monotone chain 2D convex hull."""
    pts = sorted(set(points))
    if len(pts) <= 2:
        return tuple(pts)
    lower = []
    for p in pts:
        while len(lower) >= 2:
            o, a = lower[-2], lower[-1]
            if (a[0] - o[0]) * (p[1] - o[1]) - (a[1] - o[1]) * (p[0] - o[0]) <= 0:
                lower.pop()
            else:
                break
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2:
            o, a = upper[-2], upper[-1]
            if (a[0] - o[0]) * (p[1] - o[1]) - (a[1] - o[1]) * (p[0] - o[0]) <= 0:
                upper.pop()
            else:
                break
        upper.append(p)
    return tuple(lower[:-1] + upper[:-1])


def _layer_art_hull(doc: BoardDoc, key: str) -> tuple[tuple[float, float], ...]:
    """Cached 2D convex hull of all primitive AABB corners + board bounds for one layer."""
    cache = getattr(doc, "_layer_art_hull_cache", None)
    if cache is None:
        cache = {}
        doc._layer_art_hull_cache = cache
    cached = cache.get(key)
    if cached is not None:
        return cached
    minx, miny, maxx, maxy = layer_board_bounds(doc, key)
    pts = [(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy)]
    for p in getattr(doc, "primitives", ()):
        if p.key == key and p.bounds is not None:
            px0, py0, px1, py1 = p.bounds
            pts.extend(((px0, py0), (px1, py0), (px1, py1), (px0, py1)))
    hull = _convex_hull(pts)
    cache[key] = hull
    return hull


def tile_local_outer_bounds(doc: BoardDoc, key: str,
                            angle_deg: float = 0.0, mirror_x: bool = False,
                            mirror_bottom: bool = True, mirror_alt: bool = False,
                            paired: bool = False,
                            frame_enabled: bool = False, frame_width: float = 0.0,
                            frame_offset: float = 0.0,
                            crosses_enabled: bool = False, cross_size: float = 2.5,
                            cross_offset: float = 2.0, cross_width: float = 0.10,
                            include_primitives: bool = True) -> tuple[float, float, float, float]:
    """Exact transformed outer bounds of one tile at dx=0, dy=0."""
    tr = LayerTransform(0.0, 0.0, angle_deg, mirror_x)
    a, b, tx, c, d, ty = layer_affine_matrix(doc, key, tr, mirror_bottom, mirror_alt, paired)
    minx, miny, maxx, maxy = layer_board_bounds(doc, key)
    xs = []
    ys = []

    def add_pt(x, y):
        xs.append(a * x + b * y + tx)
        ys.append(c * x + d * y + ty)

    for x, y in ((minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy)):
        add_pt(x, y)
    if include_primitives:
        ax0, ay0, ax1, ay1 = _layer_art_bounds(doc, key)
        if ax0 < minx or ay0 < miny or ax1 > maxx or ay1 > maxy:
            for x, y in ((ax0, ay0), (ax1, ay0), (ax1, ay1), (ax0, ay1)):
                add_pt(x, y)
    if frame_enabled and frame_width > 0:
        off = max(0.0, frame_offset) + max(0.0, frame_width)
        for x, y in ((minx - off, miny - off), (maxx + off, miny - off),
                     (maxx + off, maxy + off), (minx - off, maxy + off)):
            add_pt(x, y)
    if crosses_enabled:
        off = max(0.0, cross_offset) + (
            max(0.0, frame_offset) + max(0.0, frame_width)
            if frame_enabled and frame_width > 0 else 0.0
        )
        pad = max(0.02, cross_width) / 2.0
        for cx, cy in ((minx - off, miny - off), (maxx + off, miny - off),
                       (minx - off, maxy + off), (maxx + off, maxy + off)):
            for x1, y1, x2, y2 in _cross_points(cx, cy, cross_size):
                tx1, ty1 = a * x1 + b * y1 + tx, c * x1 + d * y1 + ty
                tx2, ty2 = a * x2 + b * y2 + tx, c * x2 + d * y2 + ty
                xs.extend((tx1 - pad, tx1 + pad, tx2 - pad, tx2 + pad))
                ys.extend((ty1 - pad, ty1 + pad, ty2 - pad, ty2 + pad))
    return min(xs), min(ys), max(xs), max(ys)


def _ordered_selected_keys(doc: BoardDoc, selected) -> list[str]:
    selected_set = set(selected)
    ordered = [k for k in getattr(doc, "layer_labels", {}) if k in selected_set]
    extras = sorted(k for k in selected_set if k not in getattr(doc, "layer_labels", {}))
    return ordered + extras


def compute_sheet_placements(doc: BoardDoc, selected, layer_copies: Optional[dict[str, tuple[int, int]]] = None,
                             gap: float = 5.0, margin: float = 5.0, paper: str = "A4", landscape: bool = False,
                             mirror_bottom: bool = True, mirror_pair: bool = False, mirror_alt: bool = False,
                             mirrored_layers: Optional[set[str]] = None,
                             manual_transforms: Optional[dict[str, LayerTransform]] = None,
                             mirror_transforms: Optional[dict[str, LayerTransform]] = None,
                             grid_copy_transforms: Optional[dict] = None,
                             independent_copies: bool = False,
                             frame_enabled: bool = False, frame_width: float = 0.0, frame_offset: float = 0.0,
                             crosses_enabled: bool = False, cross_size: float = 2.5,
                             cross_offset: float = 2.0, cross_width: float = 0.10) -> list[TilePlacement]:
    """Compute exact 1:1 sheet placements for each selected layer with per-layer copy counts and gap."""
    ordered = _ordered_selected_keys(doc, selected)
    if not ordered:
        return []
    pw, ph = PAPER_MM.get(paper, PAPER_MM["A4"])
    if landscape:
        pw, ph = ph, pw
    gap = max(0.0, float(gap))
    margin = max(0.0, float(margin))
    avail_w = pw - 2.0 * margin
    mirrored_layers = mirrored_layers or set()
    manual_transforms = manual_transforms or {}
    mirror_transforms = mirror_transforms or {}
    grid_copy_transforms = grid_copy_transforms or {}
    layer_copies = layer_copies or {}

    def _manual_for(key, paired, row, col):
        reg = manual_transforms.get(key, LayerTransform())
        base = mirror_transforms.get(key, reg) if paired else reg
        extra = _get_grid_copy_extra(grid_copy_transforms, key, row, col, paired)
        if extra is not None:
            return LayerTransform(base.dx + extra.dx, base.dy + extra.dy,
                                  base.angle_deg + extra.angle_deg, base.mirror_x)
        return base

    lb_cache = {}
    blocks = []
    for key in ordered:
        raw_c, raw_r = layer_copies.get(key, (1, 1))
        cols_k = max(1, min(30, int(raw_c)))
        rows_k = max(1, min(30, int(raw_r)))
        mirror_x = key in mirrored_layers
        cell_specs = {}
        col_widths = [0.0] * cols_k
        row_heights = [0.0] * rows_k
        for r in range(rows_k):
            for c in range(cols_k):
                alt = bool(mirror_alt and (not mirror_pair) and (c % 2 == 1))
                paired_flags = (False, True) if mirror_pair else (False,)
                tiles = []
                for paired in paired_flags:
                    mtr = _manual_for(key, paired, r, c)
                    ckey = (key, round(mtr.angle_deg, 9), mirror_x, alt, paired)
                    lb = lb_cache.get(ckey)
                    if lb is None:
                        lb = tile_local_outer_bounds(
                            doc, key, mtr.angle_deg, mirror_x, mirror_bottom, alt, paired,
                            frame_enabled, frame_width, frame_offset,
                            crosses_enabled, cross_size, cross_offset, cross_width)
                        lb_cache[ckey] = lb
                    tw = lb[2] - lb[0]
                    th = lb[3] - lb[1]
                    tiles.append((paired, mtr, lb, tw, th))
                if mirror_pair:
                    cell_w = tiles[0][3] + gap + tiles[1][3]
                    cell_h = max(tiles[0][4], tiles[1][4])
                else:
                    cell_w = tiles[0][3]
                    cell_h = tiles[0][4]
                col_widths[c] = max(col_widths[c], cell_w)
                row_heights[r] = max(row_heights[r], cell_h)
                cell_specs[(r, c)] = (alt, tiles, cell_w, cell_h)
        block_w = sum(col_widths) + max(0, cols_k - 1) * gap
        block_h = sum(row_heights) + max(0, rows_k - 1) * gap
        blocks.append((key, cols_k, rows_k, mirror_x, col_widths, row_heights, cell_specs, block_w, block_h))

    # Shelf pack layer blocks inside avail_w with exact horizontal & vertical gap.
    shelves = []
    cur_items = []
    cur_w = 0.0
    cur_h = 0.0
    for block in blocks:
        bw = block[7]
        bh = block[8]
        if cur_items and cur_w + gap + bw > avail_w + 1e-6:
            shelves.append((cur_items, cur_w, cur_h))
            cur_items = [(block, 0.0)]
            cur_w = bw
            cur_h = bh
        else:
            bx = 0.0 if not cur_items else cur_w + gap
            cur_items.append((block, bx))
            cur_w = bx + bw
            cur_h = max(cur_h, bh)
    if cur_items:
        shelves.append((cur_items, cur_w, cur_h))

    total_w = max(sw for _, sw, _ in shelves)
    total_h = sum(sh for _, _, sh in shelves) + max(0, len(shelves) - 1) * gap
    origin_x = (pw - total_w) / 2.0
    origin_y = (ph - total_h) / 2.0

    placements = []
    shelf_top = origin_y + total_h
    for items, _sw, sh in shelves:
        for block, bx in items:
            key, cols_k, rows_k, mirror_x, col_widths, row_heights, cell_specs, _bw, _bh = block
            block_left = origin_x + bx
            cell_top = shelf_top
            for r in range(rows_k):
                rh = row_heights[r]
                cell_bottom = cell_top - rh
                cell_left = block_left
                for c in range(cols_k):
                    cw_c = col_widths[c]
                    alt, tiles, cell_w, cell_h = cell_specs[(r, c)]
                    x_start = cell_left + (cw_c - cell_w) / 2.0
                    y_start = cell_bottom + (rh - cell_h) / 2.0
                    cursor_x = x_start
                    for paired, mtr, lb, tw, th in tiles:
                        tile_left = cursor_x
                        tile_bottom = y_start + (cell_h - th) / 2.0
                        slot_dx = tile_left - lb[0]
                        slot_dy = tile_bottom - lb[1]
                        combined = LayerTransform(slot_dx + mtr.dx, slot_dy + mtr.dy,
                                                  mtr.angle_deg, mirror_x)
                        actual_bounds = (lb[0] + combined.dx, lb[1] + combined.dy,
                                         lb[2] + combined.dx, lb[3] + combined.dy)
                        placements.append(TilePlacement(
                            key=key, row=r, col=c, paired=paired,
                            slot_dx=slot_dx, slot_dy=slot_dy,
                            transform=combined, mirror_alt=alt,
                            bounds=actual_bounds))
                        cursor_x += tw + gap
                    cell_left += cw_c + gap
                cell_top = cell_bottom - gap
        shelf_top -= sh + gap
    return placements


def placements_bounds(placements: list[TilePlacement]) -> Optional[tuple[float, float, float, float]]:
    if not placements:
        return None
    return (min(p.bounds[0] for p in placements), min(p.bounds[1] for p in placements),
            max(p.bounds[2] for p in placements), max(p.bounds[3] for p in placements))


def validate_placements(doc: BoardDoc, placements: list[TilePlacement],
                        mirror_bottom: bool, negative_mask: bool,
                        frame_enabled: bool, frame_width: float,
                        crosses_enabled: bool, cross_size: float,
                        cross_offset: float, frame_offset: float,
                        cross_width: float, margin: float, pw: float, ph: float,
                        exact_primitives: bool = True):
    """Reject any placement whose board, artwork, frame, or marks exceed sheet margins."""
    if not placements:
        return
    tolerance = 1e-6
    overall = [1e30, 1e30, -1e30, -1e30]
    lb_cache = {}
    for pl in placements:
        ckey = (pl.key, round(pl.transform.angle_deg, 9), pl.transform.mirror_x, pl.mirror_alt, pl.paired)
        lb = lb_cache.get(ckey)
        if lb is None:
            lb = tile_local_outer_bounds(
                doc, pl.key, pl.transform.angle_deg, pl.transform.mirror_x,
                mirror_bottom, pl.mirror_alt, pl.paired,
                frame_enabled, frame_width, frame_offset,
                crosses_enabled, cross_size, cross_offset, cross_width,
                include_primitives=not exact_primitives)
            lb_cache[ckey] = lb
        left = lb[0] + pl.transform.dx
        bottom = lb[1] + pl.transform.dy
        right = lb[2] + pl.transform.dx
        top = lb[3] + pl.transform.dy
        if exact_primitives:
            if abs(pl.transform.angle_deg % 90.0) < 1e-9:
                ax0, ay0, ax1, ay1 = _layer_art_bounds(doc, pl.key)
                ext_pts = ((ax0, ay0), (ax1, ay0), (ax1, ay1), (ax0, ay1))
            else:
                ext_pts = _layer_art_hull(doc, pl.key)
            a, b, tx, c, d, ty = layer_affine_matrix(
                doc, pl.key, pl.transform, mirror_bottom, pl.mirror_alt, pl.paired)
            for x, y in ext_pts:
                xx = a * x + b * y + tx
                yy = c * x + d * y + ty
                if xx < left: left = xx
                if yy < bottom: bottom = yy
                if xx > right: right = xx
                if yy > top: top = yy
        if left < overall[0]: overall[0] = left
        if bottom < overall[1]: overall[1] = bottom
        if right > overall[2]: overall[2] = right
        if top > overall[3]: overall[3] = top
    if (overall[0] < margin - tolerance or overall[1] < margin - tolerance or
            overall[2] > pw - margin + tolerance or overall[3] > ph - margin + tolerance):
        raise ValueError("The actual template placement or its marks extend beyond "
                         "the sheet margins. Move the template inside the page before exporting or printing "
                         f"(bounds {overall[0]:.2f}, {overall[1]:.2f} to {overall[2]:.2f}, {overall[3]:.2f} mm).")


def _resolve_output_jobs(doc: BoardDoc, selected: set[str], *, cols: int = 1, rows: int = 1,
                         gap: float = 5.0, margin: float = 5.0, paper: Optional[str] = "A4",
                         landscape: bool = False, fit: bool = False, mirror_alt: bool = False,
                         mirror_bottom: bool = True, negative_mask: bool = False,
                         transforms: Optional[dict] = None, frame_enabled: bool = False,
                         frame_width: float = 0.4, frame_offset: float = 1.0,
                         crosses_enabled: bool = False, cross_size: float = 2.5,
                         cross_offset: float = 2.0, cross_width: float = 0.10,
                         mirror_pair_enabled: bool = False, layout_bounds_override=None,
                         layout_origin_shift=(0.0, 0.0), grid_transforms=None,
                         placements: Optional[list[TilePlacement]] = None,
                         default_scale: float = 1.0):
    """Resolve page size (mm), draw scale, and flat tile jobs for PDF, SVG, and GDI output."""
    transforms = transforms or {}
    if placements is not None and paper is not None:
        pwmm, phmm = PAPER_MM.get(paper, PAPER_MM["A4"])
        if landscape:
            pwmm, phmm = phmm, pwmm
        if pwmm - 2 * margin <= 0 or phmm - 2 * margin <= 0:
            raise ValueError("Margins exceed the paper size.")
        validate_placements(
            doc, placements, mirror_bottom, negative_mask,
            frame_enabled, frame_width, crosses_enabled, cross_size, cross_offset, frame_offset,
            cross_width, margin, pwmm, phmm, exact_primitives=True)
        jobs = [(pl.key, pl.paired, 0.0, 0.0, 1.0, pl.mirror_alt, pl.transform) for pl in placements]
        return pwmm, phmm, 1.0, jobs

    layout_bounds = layout_bounds_override or compute_layout_bounds(
        doc, selected, transforms, mirror_bottom, negative_mask,
        frame_enabled, frame_width, crosses_enabled, cross_size, cross_offset, frame_offset,
        mirror_pair_enabled)
    lminx, lminy, lmaxx, lmaxy = layout_bounds
    if paper is None:
        cols = rows = 1
        draw_scale = float(default_scale)
        pwmm = (lmaxx - lminx) * draw_scale
        phmm = (lmaxy - lminy) * draw_scale
        x0mm = -lminx * draw_scale
        y0mm = -lminy * draw_scale
        bw = lmaxx - lminx
        bh = lmaxy - lminy
    else:
        pwmm, phmm, draw_scale, x0mm, y0mm, bw, bh = grid_geometry(
            doc, cols, rows, gap, margin, paper, landscape, fit, layout_bounds)
        validate_output_placement(
            doc, selected, transforms, mirror_bottom, negative_mask,
            frame_enabled, frame_width, crosses_enabled, cross_size, cross_offset, frame_offset,
            mirror_pair_enabled, cols, rows, gap, margin, pwmm, phmm, draw_scale,
            x0mm, y0mm, bw, bh, layout_origin_shift, mirror_alt, cross_width, grid_transforms)
        x0mm += layout_origin_shift[0]
        y0mm += layout_origin_shift[1]

    ordered_keys = sorted(selected)
    paired_flags = (False, True) if mirror_pair_enabled else (False,)
    jobs = []
    for row in range(rows):
        for col in range(cols):
            ox = x0mm + col * (bw + gap) * draw_scale
            oy = y0mm + row * (bh + gap) * draw_scale
            mirror_copy = bool(mirror_alt and (col % 2 == 1))
            cell_transforms = grid_cell_transforms(transforms, grid_transforms, selected, row, col)
            for key in ordered_keys:
                for paired in paired_flags:
                    tr = cell_transforms.get((key, paired), cell_transforms.get(key, LayerTransform()))
                    jobs.append((key, paired, ox, oy, draw_scale, mirror_copy, tr))
    return pwmm, phmm, draw_scale, jobs


def _pdf_circle_ops(ops: list[str], x: float, y: float, r: float):
    k = 0.5522847498 * r
    ops.extend((
        f"{pdf_num(x + r)} {pdf_num(y)} m",
        f"{pdf_num(x + r)} {pdf_num(y + k)} {pdf_num(x + k)} {pdf_num(y + r)} {pdf_num(x)} {pdf_num(y + r)} c",
        f"{pdf_num(x - k)} {pdf_num(y + r)} {pdf_num(x - r)} {pdf_num(y + k)} {pdf_num(x - r)} {pdf_num(y)} c",
        f"{pdf_num(x - r)} {pdf_num(y - k)} {pdf_num(x - k)} {pdf_num(y - r)} {pdf_num(x)} {pdf_num(y - r)} c",
        f"{pdf_num(x + k)} {pdf_num(y - r)} {pdf_num(x + r)} {pdf_num(y - k)} {pdf_num(x + r)} {pdf_num(y)} c",
    ))


PDF_COMPRESS_MIN_BYTES = 32 * 1024   # small streams stay readable plain text


def _pdf_stream_object(stream: bytes) -> bytes:
    """Content-stream object; large streams are Flate-compressed (about 4x smaller)."""
    if len(stream) > PDF_COMPRESS_MIN_BYTES:
        packed = zlib.compress(stream, 6)
        if len(packed) < len(stream):
            return (b"<< /Length " + str(len(packed)).encode("ascii") + b" /Filter /FlateDecode >>\nstream\n"
                    + packed + b"\nendstream")
    return b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream"


def _build_pdf_document(pages: list[tuple[bytes, bytes, bytes]]) -> bytes:
    """Serialize one or more (width_pt_bytes, height_pt_bytes, content_stream) pages into PDF 1.4."""
    objects = [b"", b""]
    page_ids = []
    for width_b, height_b, stream in pages:
        content_id = len(objects) + 1
        objects.append(_pdf_stream_object(stream))
        page_id = len(objects) + 1
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 " + width_b + b" " + height_b +
            b"] /Resources << >> /Contents " + str(content_id).encode("ascii") + b" 0 R >>"
        )
        page_ids.append(page_id)
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = (
        b"<< /Type /Pages /Kids [" + b" ".join(f"{i} 0 R".encode("ascii") for i in page_ids) +
        b"] /Count " + str(len(page_ids)).encode("ascii") + b" >>"
    )
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{index} 0 obj\n".encode("ascii"))
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def write_pdf(doc: BoardDoc, path: str, selected: set[str], cols=1, rows=1, gap=5,
              margin=5, paper="A4", landscape=False, fit=False, mirror_alt=True,
              mirror_bottom=True, invert=False, negative_mask=False,
              transforms: Optional[dict[str, LayerTransform]] = None,
              frame_enabled=False, frame_width=0.4, frame_offset=1.0,
              crosses_enabled=False, cross_size=2.5, cross_offset=2.0, cross_width=0.10,
              layout_bounds_override=None, mirror_pair_enabled=False,
              layout_origin_shift=(0.0, 0.0), grid_transforms=None,
              placements: Optional[list[TilePlacement]] = None):
    """Write 1:1 vector PDF. negative_mask means opaque black field + clear copper artwork."""
    if invert and not negative_mask:
        negative_mask = True
    pwmm, phmm, scale, jobs = _resolve_output_jobs(
        doc, selected, cols=cols, rows=rows, gap=gap, margin=margin,
        paper=paper, landscape=landscape, fit=fit, mirror_alt=mirror_alt,
        mirror_bottom=mirror_bottom, negative_mask=negative_mask,
        transforms=transforms, frame_enabled=frame_enabled, frame_width=frame_width,
        frame_offset=frame_offset, crosses_enabled=crosses_enabled,
        cross_size=cross_size, cross_offset=cross_offset, cross_width=cross_width,
        mirror_pair_enabled=mirror_pair_enabled,
        layout_bounds_override=layout_bounds_override,
        layout_origin_shift=layout_origin_shift,
        grid_transforms=grid_transforms, placements=placements,
    )
    pw, ph = pwmm * MM_TO_PT, phmm * MM_TO_PT
    sx = scale * MM_TO_PT
    prims_by_key = {}
    for p in doc.primitives:
        if p.pts:
            prims_by_key.setdefault(p.key, []).append(p)

    prepared_jobs = []
    flags = _placement_negative_flags(jobs, placements, negative_mask)
    for (key, paired, ox, oy, _jscale, mirror_copy, tr), is_negative in zip(jobs, flags):
        a, b, tx, c, d, ty = layer_affine_matrix(doc, key, tr, mirror_bottom, mirror_copy, paired)
        prepared_jobs.append((key, ox * MM_TO_PT, oy * MM_TO_PT, a, b, tx, c, d, ty, is_negative))

    ops = ["1 J 1 j"]
    if any(flags):
        for key, ox_pt, oy_pt, a, b, tx, c, d, ty, is_negative in prepared_jobs:
            if not is_negative: continue
            minx, miny, maxx, maxy = layer_board_bounds(doc, key)
            bg = [(ox_pt + (a * x + b * y + tx) * sx, oy_pt + (c * x + d * y + ty) * sx)
                  for x, y in ((minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy))]
            ops += ["0 g", f"{pdf_num(bg[0][0])} {pdf_num(bg[0][1])} m"]
            for xx, yy in bg[1:]:
                ops.append(f"{pdf_num(xx)} {pdf_num(yy)} l")
            ops += ["h", "f"]
        art_jobs = sorted(prepared_jobs, key=lambda item: 0 if is_mask_artwork(item[0]) else 1)
    else:
        art_jobs = prepared_jobs

    for key, ox_pt, oy_pt, a, b, tx, c, d, ty, is_negative in art_jobs:
        for p in prims_by_key.get(key, ()):
            white = primitive_is_white(p, is_negative)
            gray = "1" if white else "0"
            if p.kind == "circle":
                cx0, cy0 = p.pts[0]
                X = ox_pt + (a * cx0 + b * cy0 + tx) * sx
                Y = oy_pt + (c * cx0 + d * cy0 + ty) * sx
                R = abs(p.pts[1][0] * sx)
                _pdf_circle_ops(ops, X, Y, R)
                ops.append(f"{gray} g" if p.fill else f"{gray} G {pdf_num(max(0.001, abs(p.width) * sx))} w")
                ops.append("f" if p.fill else "S")
                if p.hole_d > 0:
                    hole_color = "0" if gray == "1" else "1"
                    ops.append(f"{hole_color} g")
                    _pdf_circle_ops(ops, X, Y, p.hole_d / 2.0 * sx)
                    ops.append("f")
                continue
            pts = [(ox_pt + (a * x + b * y + tx) * sx, oy_pt + (c * x + d * y + ty) * sx)
                   for x, y in p.pts]
            ops.append(f"{gray} g" if p.fill else f"{gray} G {pdf_num(max(0.001, abs(p.width) * sx))} w")
            ops.append(f"{pdf_num(pts[0][0])} {pdf_num(pts[0][1])} m")
            for xx, yy in pts[1:]:
                ops.append(f"{pdf_num(xx)} {pdf_num(yy)} l")
            if p.kind == "polygon" or p.key == "outline" or p.key.startswith("pour:"):
                ops.append("h")
            ops.append("f" if p.fill else "S")
            if p.hole_d > 0 and p.kind == "polygon":
                hcx, hcy = _polygon_centroid(p.pts)
                X = ox_pt + (a * hcx + b * hcy + tx) * sx
                Y = oy_pt + (c * hcx + d * hcy + ty) * sx
                hole_color = "0" if gray == "1" else "1"
                ops.append(f"{hole_color} g")
                _pdf_circle_ops(ops, X, Y, p.hole_d / 2.0 * sx)
                ops.append("f")

    if frame_enabled and frame_width > 0:
        fw_pt = max(0.02, frame_width * sx)
        fo = max(0.0, frame_offset) + max(0.0, frame_width) / 2.0
        ops += ["0 G", f"{pdf_num(fw_pt)} w"]
        for key, ox_pt, oy_pt, a, b, tx, c, d, ty, _is_negative in prepared_jobs:
            minx, miny, maxx, maxy = layer_board_bounds(doc, key)
            frame_pts = [(ox_pt + (a * x + b * y + tx) * sx, oy_pt + (c * x + d * y + ty) * sx)
                         for x, y in ((minx - fo, miny - fo), (maxx + fo, miny - fo),
                                      (maxx + fo, maxy + fo), (minx - fo, maxy + fo))]
            ops.append(f"{pdf_num(frame_pts[0][0])} {pdf_num(frame_pts[0][1])} m")
            for xx, yy in frame_pts[1:]:
                ops.append(f"{pdf_num(xx)} {pdf_num(yy)} l")
            ops += ["h", "S"]

    if crosses_enabled:
        off = max(0.0, cross_offset) + (
            max(0.0, frame_offset) + max(0.0, frame_width)
            if frame_enabled and frame_width > 0 else 0.0
        )
        ops += ["0 G", f"{pdf_num(max(0.02, cross_width * sx))} w"]
        for key, ox_pt, oy_pt, a, b, tx, c, d, ty, _is_negative in prepared_jobs:
            minx, miny, maxx, maxy = layer_board_bounds(doc, key)
            for cx, cy in ((minx - off, miny - off), (maxx + off, miny - off),
                           (minx - off, maxy + off), (maxx + off, maxy + off)):
                for x1, y1, x2, y2 in _cross_points(cx, cy, cross_size):
                    X1 = ox_pt + (a * x1 + b * y1 + tx) * sx
                    Y1 = oy_pt + (c * x1 + d * y1 + ty) * sx
                    X2 = ox_pt + (a * x2 + b * y2 + tx) * sx
                    Y2 = oy_pt + (c * x2 + d * y2 + ty) * sx
                    ops += [f"{pdf_num(X1)} {pdf_num(Y1)} m", f"{pdf_num(X2)} {pdf_num(Y2)} l", "S"]

    stream = "\n".join(ops).encode("ascii")
    pdf_bytes = _build_pdf_document([(pdf_num(pw).encode("ascii"), pdf_num(ph).encode("ascii"), stream)])
    Path(path).write_bytes(pdf_bytes)
    return scale


def combine_vector_pdfs(input_paths, path):
    """Combine this application's simple vector PDFs into one multi-page PDF."""
    pages = []
    for source in input_paths:
        data = Path(source).read_bytes()
        media = re.search(rb"/MediaBox \[0 0 ([0-9.]+) ([0-9.]+)\]", data)
        # The stream is located by its declared /Length, not by scanning for "endstream".
        head = re.search(rb"<< /Length (\d+)( /Filter /FlateDecode)? >>\nstream\n", data)
        if not media or not head:
            raise ValueError(f"Could not read generated PDF page: {source}")
        stream = data[head.end():head.end() + int(head.group(1))]
        if head.group(2):
            stream = zlib.decompress(stream)
        pages.append((media.group(1), media.group(2), stream))
    if not pages:
        raise ValueError("No printable pages were selected.")
    Path(path).write_bytes(_build_pdf_document(pages))


def write_svg(doc: BoardDoc, path: str, selected: set[str], scale: float = 1.0,
              mirror_bottom: bool = True, invert: bool = False, negative_mask: bool = False,
              transforms: Optional[dict[str, LayerTransform]] = None,
              frame_enabled=False, frame_width=0.4, frame_offset=1.0,
              crosses_enabled=False, cross_size=2.5, cross_offset=2.0, cross_width=0.10,
              layout_bounds_override=None, mirror_pair_enabled=False,
              paper=None, landscape=False, cols=1, rows=1, gap=5.0, margin=5.0,
              fit=False, mirror_alt=True, layout_origin_shift=(0.0, 0.0), grid_transforms=None,
              placements: Optional[list[TilePlacement]] = None):
    """Export a vector film or, when paper is provided, the actual sheet."""
    if invert and not negative_mask:
        negative_mask = True
    width, height, draw_scale, jobs = _resolve_output_jobs(
        doc, selected, cols=cols, rows=rows, gap=gap, margin=margin,
        paper=paper, landscape=landscape, fit=fit, mirror_alt=mirror_alt,
        mirror_bottom=mirror_bottom, negative_mask=negative_mask,
        transforms=transforms, frame_enabled=frame_enabled, frame_width=frame_width,
        frame_offset=frame_offset, crosses_enabled=crosses_enabled,
        cross_size=cross_size, cross_offset=cross_offset, cross_width=cross_width,
        mirror_pair_enabled=mirror_pair_enabled,
        layout_bounds_override=layout_bounds_override,
        layout_origin_shift=layout_origin_shift,
        grid_transforms=grid_transforms, placements=placements,
        default_scale=scale,
    )
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.4f}mm" height="{height:.4f}mm" viewBox="0 0 {width:.4f} {height:.4f}">']
    prims_by_key = {}
    for p in doc.primitives:
        if p.pts:
            prims_by_key.setdefault(p.key, []).append(p)

    prepared_jobs = []
    flags = _placement_negative_flags(jobs, placements, negative_mask)
    for (key, paired, ox, oy, _jscale, mirror_copy, tr), is_negative in zip(jobs, flags):
        a, b, tx, c, d, ty = layer_affine_matrix(doc, key, tr, mirror_bottom, mirror_copy, paired)
        prepared_jobs.append((key, ox, oy, a, b, tx, c, d, ty, is_negative))

    if any(flags):
        for key, ox, oy, a, b, tx, c, d, ty, is_negative in prepared_jobs:
            if not is_negative: continue
            minx, miny, maxx, maxy = layer_board_bounds(doc, key)
            bg = [(ox + (a * x + b * y + tx) * draw_scale,
                   height - (oy + (c * x + d * y + ty) * draw_scale))
                  for x, y in ((minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy))]
            d_attr = "M " + " L ".join(f"{x:.4f},{y:.4f}" for x, y in bg) + " Z"
            parts.append(f'<path d="{d_attr}" fill="black" stroke="none"/>')
        art_jobs = sorted(prepared_jobs, key=lambda item: 0 if is_mask_artwork(item[0]) else 1)
    else:
        art_jobs = prepared_jobs

    for key, ox, oy, a, b, tx, c, d, ty, is_negative in art_jobs:
        for p in prims_by_key.get(key, ()):
            white = primitive_is_white(p, is_negative)
            color = "white" if white else "black"
            stroke = "none" if p.fill else color
            stroke_width = max(.0001, abs(p.width) * draw_scale)
            if p.kind == "circle":
                cx0, cy0 = p.pts[0]
                x = ox + (a * cx0 + b * cy0 + tx) * draw_scale
                y = height - (oy + (c * cx0 + d * cy0 + ty) * draw_scale)
                radius = abs(p.pts[1][0]) * draw_scale
                parts.append(f'<circle cx="{x:.4f}" cy="{y:.4f}" r="{radius:.4f}" fill="{color if p.fill else "none"}" stroke="{stroke}" stroke-width="{stroke_width:.4f}"/>')
                if p.hole_d > 0:
                    parts.append(f'<circle cx="{x:.4f}" cy="{y:.4f}" r="{p.hole_d / 2 * draw_scale:.4f}" fill="{"black" if white else "white"}" stroke="none"/>')
                continue
            pts = [(ox + (a * x + b * y + tx) * draw_scale,
                    height - (oy + (c * x + d * y + ty) * draw_scale))
                   for x, y in p.pts]
            d_attr = "M " + " L ".join(f"{x:.4f},{y:.4f}" for x, y in pts)
            if p.kind == "polygon" or p.key == "outline" or p.key.startswith("pour:"):
                d_attr += " Z"
            parts.append(f'<path d="{d_attr}" fill="{color if p.fill else "none"}" stroke="{stroke}" stroke-width="{stroke_width:.4f}" stroke-linecap="round" stroke-linejoin="round"/>')
            if p.hole_d > 0 and p.kind == "polygon":
                hcx, hcy = _polygon_centroid(p.pts)
                X = ox + (a * hcx + b * hcy + tx) * draw_scale
                Y = height - (oy + (c * hcx + d * hcy + ty) * draw_scale)
                parts.append(f'<circle cx="{X:.4f}" cy="{Y:.4f}" r="{p.hole_d / 2 * draw_scale:.4f}" fill="{"black" if white else "white"}" stroke="none"/>')

    if frame_enabled and frame_width > 0:
        fo = max(0.0, frame_offset) + max(0.0, frame_width) / 2.0
        for key, ox, oy, a, b, tx, c, d, ty, _is_negative in prepared_jobs:
            minx, miny, maxx, maxy = layer_board_bounds(doc, key)
            frame = [(ox + (a * x + b * y + tx) * draw_scale,
                      height - (oy + (c * x + d * y + ty) * draw_scale))
                     for x, y in ((minx - fo, miny - fo), (maxx + fo, miny - fo),
                                  (maxx + fo, maxy + fo), (minx - fo, maxy + fo))]
            d_attr = "M " + " L ".join(f"{x:.4f},{y:.4f}" for x, y in frame) + " Z"
            parts.append(f'<path d="{d_attr}" fill="none" stroke="black" stroke-width="{max(0.02, frame_width * draw_scale):.4f}"/>')

    if crosses_enabled:
        off = max(0.0, cross_offset) + (
            max(0.0, frame_offset) + max(0.0, frame_width)
            if frame_enabled and frame_width > 0 else 0.0
        )
        for key, ox, oy, a, b, tx, c, d, ty, _is_negative in prepared_jobs:
            minx, miny, maxx, maxy = layer_board_bounds(doc, key)
            for cx, cy in ((minx - off, miny - off), (maxx + off, miny - off),
                           (minx - off, maxy + off), (maxx + off, maxy + off)):
                for x1, y1, x2, y2 in _cross_points(cx, cy, cross_size):
                    X1 = ox + (a * x1 + b * y1 + tx) * draw_scale
                    Y1 = height - (oy + (c * x1 + d * y1 + ty) * draw_scale)
                    X2 = ox + (a * x2 + b * y2 + tx) * draw_scale
                    Y2 = height - (oy + (c * x2 + d * y2 + ty) * draw_scale)
                    parts.append(f'<path d="M {X1:.4f},{Y1:.4f} L {X2:.4f},{Y2:.4f}" stroke="black" stroke-width="{max(0.02, cross_width * draw_scale):.4f}" stroke-linecap="round"/>')

    parts.append('</svg>')
    Path(path).write_text("\n".join(parts), encoding="utf-8")


SIDEBAR_WRAP = 350


class _Tooltip:
    """Small delayed hover tooltip used to keep long explanations out of the sidebar."""

    def __init__(self, widget, text, delay=450, wrap=320):
        self.widget = widget
        self.text = text
        self.delay = delay
        self.wrap = wrap
        self._after = None
        self._tip = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def _schedule(self, _event=None):
        self._cancel()
        try:
            self._after = self.widget.after(self.delay, self._show)
        except tk.TclError:
            self._after = None

    def _cancel(self):
        if self._after is not None:
            try:
                self.widget.after_cancel(self._after)
            except tk.TclError:
                pass
            self._after = None

    def _show(self):
        self._after = None
        if self._tip is not None:
            return
        try:
            if not self.widget.winfo_exists():
                return
            x = self.widget.winfo_rootx() + 12
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            tip.wm_geometry(f"+{x}+{y}")
            tk.Label(tip, text=self.text, justify="left", wraplength=self.wrap, background="#ffffe1",
                     relief="solid", borderwidth=1, padx=6, pady=4).pack()
            self._tip = tip
        except tk.TclError:
            self._tip = None

    def _hide(self, _event=None):
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except tk.TclError:
                pass
            self._tip = None


class PCBPrintApp:
    def __init__(self, root, initial_file=None):
        self.root=root
        self.root.title(APP_NAME)
        self.root.geometry("1200x800")
        self.root.minsize(900,600)
        self.doc: Optional[BoardDoc]=None
        self.vars={}
        self.layer_copy_vars: dict[str, tuple[object, object]] = {}
        self.layer_copies: dict[str, tuple[int, int]] = {}
        self._syncing_copy_vars = False
        self._current_placements: list[TilePlacement] = []
        self.layer_transforms: dict[str, LayerTransform] = {}
        self.mirror_transforms: dict[str, LayerTransform] = {}
        self._suppress_preview_render = False
        self._pending_redraw = None
        self._measurements = []
        self._measure_state = None
        self._layer_display_to_key = {}
        self._drag_state = None
        self._preview_hit_regions = []
        self._preview_primitives_by_layer = {}
        self.preview_scale_mm = 1.0
        self.zoom=1.0
        self.pan_x=0.0
        self.pan_y=0.0
        self._view_geometry=None
        self._pan_state=None
        self._raster_mode=None
        self._raster_restore_after=None
        self._raster_vector_items=[]
        self._raster_photo_refs=[]
        self._raster_item_ids=[]
        self._raster_scene_image=None
        self._raster_rendered_image=None
        self._raster_base_image=None
        self._raster_scene_scale=3.0
        self._raster_scene_cache_scale=3.0
        self._raster_quality_refresh_pending=False
        self._raster_scene_transform=(1.0/3.0,0.0,0.0)
        self._raster_scene_cache=None
        self._raster_scene_cache_size=None
        self._raster_scene_view_size=None
        self._raster_cache_after=None
        self._raster_cache_state=None
        self._raster_instance_cache={}
        self._raster_instance_origins={}
        self._raster_instance_bounds={}
        self._raster_static_cache=None
        self._raster_instance_order=[]
        self._raster_frame_after=None
        self._raster_pending_resample=None
        self._raster_pending_layer_moves={}
        self._raster_pending_rotation=None
        self._raster_rendered_transform=(1.0,0.0,0.0)
        self._raster_layer_items={}
        self._raster_measurement_photo=None
        self._raster_placeholder_photo=None
        self._raster_placeholder_item=None
        self.active_layer_var=tk.StringVar(value="")
        self.printer_var=tk.StringVar(value="")
        self.printer_names=[]
        self._printer_devmodes={}
        self._board_settings_loaded=False
        self.page_preview=True
        self._sheet_pages=[]
        self._active_sheet_page=None
        self._sheet_switching=False
        self._active_source_paths=[]
        self._base_source_paths=[]
        self._removed_source_layers=set()
        self._template_clipboard=None
        self._export_overwrite=None
        self._build_ui()
        self.refresh_printers(silent=True)
        self._load_app_defaults()
        self._update_document_control_state()
        if initial_file and os.path.isfile(initial_file):
            self.load_file(initial_file)

    def _scroll_sidebar_canvas(self,canvas,event):
        if canvas.winfo_height()<=1:
            return "break"
        try:
            first,last=canvas.yview()
            if float(last)-float(first)>=0.999:
                return "break"
        except (tk.TclError,TypeError,ValueError):
            return "break"
        delta=getattr(event,"delta",0)
        step=(-1 if delta>0 else 1) if delta else (-1 if getattr(event,"num",None)==4 else 1)
        canvas.yview_scroll(step*2,"units")
        return "break"

    def _build_ui(self):
        self.measure_mode_var=tk.BooleanVar(value=False)
        self.show_zoom_controls_var=tk.BooleanVar(value=True)
        self._build_menubar()
        self.zoom_label=tk.StringVar(value="100%")
        statusbar=ttk.Frame(self.root,padding=(10,2)); statusbar.pack(side="bottom",fill="x")
        self._statusbar=statusbar
        self.file_label=ttk.Label(statusbar,text="No file open",foreground="#555")
        self.file_label.pack(side="left")

        main=ttk.Panedwindow(self.root,orient="horizontal"); main.pack(fill="both",expand=True,padx=8,pady=(0,8))
        left_host=ttk.Frame(main,width=450); main.add(left_host,weight=0)
        right=ttk.Frame(main); main.add(right,weight=1)

        # Persistent action bar: export/print must never be hidden behind a tab.
        actions=ttk.Frame(left_host,padding=(0,6,0,0)); actions.pack(side="bottom",fill="x")
        ttk.Button(actions,text="Export PDF…",command=self.export_pdf).pack(side="left",fill="x",expand=True)
        ttk.Button(actions,text="Export SVG…",command=self.export_svg).pack(side="left",fill="x",expand=True,padx=4)
        ttk.Button(actions,text="Print…",command=self.print_sheet).pack(side="left",fill="x",expand=True)

        self.settings_notebook=ttk.Notebook(left_host)
        self.settings_notebook.pack(fill="both",expand=True)
        self._tab_scroll_canvases={}
        def _scrollable_tab(title):
            page=ttk.Frame(self.settings_notebook)
            canvas=tk.Canvas(page,highlightthickness=0,borderwidth=0)
            scroll=ttk.Scrollbar(page,orient="vertical",command=canvas.yview)
            content=ttk.Frame(canvas,padding=8)
            window=canvas.create_window((0,0),window=content,anchor="nw")
            content.bind("<Configure>",lambda e,c=canvas:c.configure(scrollregion=c.bbox("all")))
            canvas.bind("<Configure>",lambda e,c=canvas,w=window:c.itemconfigure(w,width=e.width))
            canvas.configure(yscrollcommand=scroll.set)
            canvas.pack(side="left",fill="both",expand=True)
            scroll.pack(side="right",fill="y")
            self.settings_notebook.add(page,text=title)
            self._tab_scroll_canvases[canvas]=page
            return content
        # Everything that belongs to a layer (visibility, copies, print, mirror,
        # position, rotation, negative) lives in one tab; the other tabs hold
        # settings shared by the whole sheet or the whole film.
        layers_tab=_scrollable_tab("Layers")
        frame_tab=_scrollable_tab("Frame & marks")
        sheet_tab=_scrollable_tab("Sheet")
        program_tab=_scrollable_tab("App")

        def _sidebar_wheel(e):
            widget=e.widget
            while widget is not None:
                if widget in self._tab_scroll_canvases:
                    return self._scroll_sidebar_canvas(widget,e)
                if widget is left_host or str(widget)==str(left_host):
                    # The tab strip and fixed controls never scroll the panel.
                    return "break"
                try: widget=widget.master
                except Exception: break
            return None
        for ev in ("<MouseWheel>","<Button-4>","<Button-5>"):
            self.root.bind_all(ev,_sidebar_wheel,add="+")

        wrap=SIDEBAR_WRAP
        def hint(parent,text,**kw):
            lbl=ttk.Label(parent,text=text,wraplength=wrap,justify="left",foreground="#555",**kw)
            lbl.pack(fill="x",pady=(2,2))
            return lbl

        # ------------------------------------------------------------ Layers
        self.layers_frame=lf=ttk.LabelFrame(layers_tab,text="Layers",padding=7); lf.pack(fill="x",expand=False)
        self.layers_hint=ttk.Label(lf,text="",wraplength=wrap,justify="left",foreground="#555")
        self.layers_hint.pack(fill="x",pady=(0,4))
        # A single outer sidebar scrollbar handles both the layer list and settings;
        # avoid nesting another scrollable canvas inside the same panel.
        self.layer_inner=ttk.Frame(lf)
        self.layer_inner.pack(fill="x",expand=False)
        self.quick_group_rows=[]
        self.mirror_pair_var=tk.BooleanVar(value=True)
        self.mirror_alt_var=tk.BooleanVar(value=False)
        self.cols_var=tk.StringVar(value="2"); self.rows_var=tk.StringVar(value="4")
        self.grid_hint=tk.StringVar(value="Each layer has its own cols × rows copy count.")
        ttk.Separator(lf,orient="horizontal").pack(fill="x",pady=(6,4))
        self.mirror_pair_chk=ttk.Checkbutton(lf,text="Print a mirrored pair for each layer",variable=self.mirror_pair_var,command=self._selection_changed)
        self.mirror_pair_chk.pack(anchor="w")
        _Tooltip(self.mirror_pair_chk,"The original and its mirrored copy are placed side by side. Cut them out and align them toner-side to toner-side.")
        self.mirror_alt_check=ttk.Checkbutton(lf,text="Mirror every other column",variable=self.mirror_alt_var,command=self.redraw)
        self.mirror_alt_check.pack(anchor="w",pady=(2,0))
        _Tooltip(self.mirror_alt_check,"Available when pairs are off and a layer has more than one column of copies.")
        ttk.Label(lf,textvariable=self.grid_hint,wraplength=wrap,justify="left",foreground="#555").pack(fill="x",pady=(4,2))
        apply_all=ttk.Button(lf,text="Apply active layer's copies to all checked layers",command=self._apply_copies_to_all_checked)
        apply_all.pack(fill="x",pady=(2,0))

        self.inspector_frame=trans=ttk.LabelFrame(layers_tab,text="Selected layer",padding=8); trans.pack(fill="x",pady=(8,0))
        self.active_mirror_copy_var=tk.BooleanVar(value=False)
        self.independent_copies_var=tk.BooleanVar(value=False)
        self.move_x_var=tk.StringVar(value="0")
        self.move_y_var=tk.StringVar(value="0")
        self.angle_var=tk.StringVar(value="0")
        self.sync_pair_var=tk.BooleanVar(value=False)
        self.drag_group_var=tk.BooleanVar(value=False)
        target_row=ttk.Frame(trans); target_row.pack(fill="x",pady=(0,4))
        ttk.Label(target_row,text="Layer").pack(side="left",padx=(0,6))
        self.transform_layer_combo=ttk.Combobox(target_row,textvariable=self.active_layer_var,state="readonly",width=20)
        self.transform_layer_combo.pack(side="left",fill="x",expand=True)
        self.transform_layer_combo.bind("<<ComboboxSelected>>",self._target_layer_changed)
        _Tooltip(self.transform_layer_combo,"The layer that the position, rotation and negative controls below apply to. You can also pick it with the radio button in the list or by clicking a film on the sheet.")

        pos=ttk.Frame(trans); pos.pack(fill="x",pady=(2,2))
        self._field_grid(pos,[("X (mm)",self.move_x_var),("Y (mm)",self.move_y_var),("Rotation (°)",self.angle_var)],per_row=3)
        btns=ttk.Frame(trans); btns.pack(fill="x",pady=(3,0))
        ttk.Button(btns,text="Apply",command=self.apply_transform).pack(side="left",fill="x",expand=True)
        ttk.Button(btns,text="Reset",command=self.reset_transform).pack(side="left",fill="x",expand=True,padx=(4,0))
        ttk.Button(btns,text="↶ 90°",width=7,command=lambda:self.rotate_active_90(1)).pack(side="left",padx=(4,0))
        ttk.Button(btns,text="↷ 90°",width=7,command=lambda:self.rotate_active_90(-1)).pack(side="left",padx=(4,0))
        hint(trans,"On the sheet: left-drag moves a film, Shift + horizontal drag rotates it.")

        ttk.Separator(trans,orient="horizontal").pack(fill="x",pady=(4,4))
        c1=ttk.Checkbutton(trans,text="Edit mirrored copy independently",variable=self.active_mirror_copy_var,command=self._active_layer_changed)
        c1.pack(anchor="w",pady=1)
        _Tooltip(c1,"Move and rotate the mirrored half of a pair separately from the original.")
        c2=ttk.Checkbutton(trans,text="Edit grid copies independently",variable=self.independent_copies_var,command=self._grid_copy_mode_changed)
        c2.pack(anchor="w",pady=1)
        _Tooltip(c2,"When a layer has several copies, enable this and click a copy to move or rotate it on its own. Disable it to move all copies of the layer together.")
        c3=ttk.Checkbutton(trans,text="Move matching top/bottom layer together",variable=self.sync_pair_var)
        c3.pack(anchor="w",pady=1)
        _Tooltip(c3,"By default X/Y/rotation affect only the selected film. Enable to link the matching top and bottom layer.")
        self.drag_group_chk=ttk.Checkbutton(trans,text="Drag all checked layers together",variable=self.drag_group_var)
        self.drag_group_chk.pack(anchor="w",pady=1)
        ttk.Button(trans,text="Auto-arrange checked layers",command=self.auto_arrange_layers).pack(fill="x",pady=(5,0))

        ttk.Separator(trans,orient="horizontal").pack(fill="x",pady=(8,4))
        self.negative_scope_var=tk.StringVar(value="All films")
        self.negative_var=tk.BooleanVar(value=False)
        scope_row=ttk.Frame(trans); scope_row.pack(fill="x",pady=(0,2))
        ttk.Label(scope_row,text="Negative for").pack(side="left",padx=(0,6))
        self.negative_scope_combo=ttk.Combobox(scope_row,textvariable=self.negative_scope_var,
            values=("All films","Selected layer","Selected copy"),state="readonly")
        self.negative_scope_combo.pack(side="left",fill="x",expand=True)
        self.negative_scope_combo.bind("<<ComboboxSelected>>",self._negative_scope_changed)
        _Tooltip(self.negative_scope_combo,"Choose what the negative switch below affects. For a single copy, enable independent grid-copy editing and click the copy on the sheet.")
        self.negative_check=ttk.Checkbutton(trans,text="Negative for photoresist (clear artwork on black)",variable=self.negative_var)
        self.negative_check.pack(anchor="w")
        self.negative_target_hint=tk.StringVar(value="All films")
        ttk.Label(trans,textvariable=self.negative_target_hint,wraplength=wrap,justify="left",foreground="#555").pack(fill="x",pady=(2,0))
        self.negative_var.trace_add("write",self._negative_value_changed)
        self.active_layer_var.trace_add("write",self._update_inspector_title)

        # ------------------------------------------------------- Frame & marks
        self.frame_var=tk.BooleanVar(value=True)
        self.frame_width_var=tk.StringVar(value="0.25")
        self.frame_offset_var=tk.StringVar(value="1.0")
        self.crosses_var=tk.BooleanVar(value=True)
        self.cross_size_var=tk.StringVar(value="2.5")
        self.cross_offset_var=tk.StringVar(value="2.0")
        self.cross_width_var=tk.StringVar(value="0.10")
        frame_box=ttk.LabelFrame(frame_tab,text="Black frame",padding=8); frame_box.pack(fill="x")
        fc=ttk.Checkbutton(frame_box,text="Unfilled black frame OUTSIDE the board",variable=self.frame_var,command=self.redraw)
        fc.pack(anchor="w")
        fgrid=ttk.Frame(frame_box); fgrid.pack(fill="x",pady=(4,0))
        self._field_grid(fgrid,[("Width (mm)",self.frame_width_var),("Offset (mm)",self.frame_offset_var)])
        hint(frame_box,"The offset is measured to the frame's inner edge. The stroke is placed outside the board and never crosses into it. The black field of a negative belongs to layer inversion, not to the frame.")
        marks_box=ttk.LabelFrame(frame_tab,text="Corner registration marks",padding=8); marks_box.pack(fill="x",pady=(8,0))
        ttk.Checkbutton(marks_box,text="Corner registration marks",variable=self.crosses_var,command=self.redraw).pack(anchor="w")
        mgrid=ttk.Frame(marks_box); mgrid.pack(fill="x",pady=(4,0))
        self._field_grid(mgrid,[("Length (mm)",self.cross_size_var),("Offset (mm)",self.cross_offset_var),("Width (mm)",self.cross_width_var)])
        hint(marks_box,"With a frame enabled, mark offsets are measured from its outer edge; otherwise from the board edge. Use identical settings for both films.")
        for v in [self.frame_width_var,self.frame_offset_var,self.cross_size_var,self.cross_offset_var,self.cross_width_var]:
            v.trace_add("write",lambda *_:self.redraw())

        # ---------------------------------------------------------------- Sheet
        self.sheet_print_var=tk.BooleanVar(value=True)
        self.paper_var=tk.StringVar(value="A4")
        self.orient_var=tk.StringVar(value="Portrait")
        self.gap_var=tk.StringVar(value="5"); self.margin_var=tk.StringVar(value="5")
        self.fit_var=tk.BooleanVar(value=False)
        self.mirror_bottom_var=tk.BooleanVar(value=True)
        self.scale_label=tk.StringVar(value="Scale: 100% (1:1)")
        paper_box=ttk.LabelFrame(sheet_tab,text="Paper and printer",padding=8); paper_box.pack(fill="x")
        ttk.Checkbutton(paper_box,text="Include entire sheet in print/export",variable=self.sheet_print_var,
                        command=self._sheet_print_changed).pack(anchor="w",pady=(0,4))
        self._field(paper_box,"Paper size",self.paper_var,values=list(PAPER_MM.keys()),label_width=14)
        self._field(paper_box,"Orientation",self.orient_var,values=["Portrait","Landscape"],label_width=14)
        printer_row=ttk.Frame(paper_box); printer_row.pack(fill="x",pady=2)
        ttk.Label(printer_row,text="Printer",width=14).pack(side="left")
        self.printer_combo=ttk.Combobox(printer_row,textvariable=self.printer_var,
                                         values=[],state="readonly",width=14)
        self.printer_combo.pack(side="left",fill="x",expand=True)
        self.printer_refresh_button=ttk.Button(printer_row,text="↻",width=3,
                                                command=self.refresh_printers)
        self.printer_refresh_button.pack(side="left",padx=(4,0))
        _Tooltip(self.printer_refresh_button,"Refresh the printer list")
        if os.name=="nt":
            props=ttk.Button(printer_row,text="⚙",width=3,command=self.open_printer_settings)
            props.pack(side="left",padx=(4,0))
            _Tooltip(props,"Printer settings…")
        else:
            self.file_menu.entryconfigure(self.printer_settings_menu_index,state="disabled")
        hint(paper_box,"Print scale is 1:1. When printing an exported PDF, use 100% / Actual size, not Fit to page.")

        layout_box=ttk.LabelFrame(sheet_tab,text="Layout",padding=8); layout_box.pack(fill="x",pady=(8,0))
        lgrid=ttk.Frame(layout_box); lgrid.pack(fill="x")
        self._field_grid(lgrid,[("Tile gap (mm)",self.gap_var),("Margins (mm)",self.margin_var)])
        ttk.Label(layout_box,textvariable=self.scale_label,font=("Segoe UI",9,"bold")).pack(anchor="w",pady=(5,0))
        hint(layout_box,"The layout updates automatically when copy counts, mirrored pairs, frame, marks, gap or margins change. Bottom layers are mirrored automatically; the app reports when a layout does not fit.")

        aids=ttk.LabelFrame(sheet_tab,text="Grid and ruler",padding=8); aids.pack(fill="x",pady=(8,0))
        self.grid_visible_var=tk.BooleanVar(value=False)
        self.grid_spacing_var=tk.StringVar(value="5")
        self.grid_snap_var=tk.BooleanVar(value=False)
        ttk.Checkbutton(aids,text="Show grid on virtual sheet",variable=self.grid_visible_var,command=self.redraw).pack(anchor="w")
        agrid=ttk.Frame(aids); agrid.pack(fill="x",pady=(2,0))
        self._field_grid(agrid,[("Grid spacing (mm)",self.grid_spacing_var)],per_row=1)
        ttk.Checkbutton(aids,text="Snap films to grid while dragging",variable=self.grid_snap_var,command=self.redraw).pack(anchor="w")
        hint(aids,"Ruler: View → Ruler mode (Ctrl+R), drag from A to B. Esc exits; View → Clear measurements removes the marks. Measurements are preview-only.")
        self.grid_spacing_var.trace_add("write",lambda *_:self.redraw())
        for v in [self.paper_var,self.orient_var]:
            v.trace_add("write",self._paper_setting_changed)
        for v in [self.cols_var,self.rows_var]:
            v.trace_add("write",self._sheet_copy_var_changed)
        for v in [self.gap_var,self.margin_var]:
            v.trace_add("write",lambda *_:self.redraw())

        # ------------------------------------------------------------------ App
        app_defaults=ttk.LabelFrame(program_tab,text="Application defaults",padding=8)
        app_defaults.pack(fill="x")
        hint(app_defaults,"Used for projects without a saved board profile. A board-specific profile takes priority.")
        self.show_layer_tooltip_var=tk.BooleanVar(value=True)
        ttk.Checkbutton(app_defaults,text="Show layer-name tooltip when hovering over a film",
                        variable=self.show_layer_tooltip_var,
                        command=self._ui_preferences_changed).pack(anchor="w",pady=(0,3))
        ttk.Checkbutton(app_defaults,text="Show zoom controls on the preview sheet",
                        variable=self.show_zoom_controls_var,
                        command=self._ui_preferences_changed).pack(anchor="w",pady=(0,6))
        quality_row=ttk.Frame(app_defaults); quality_row.pack(fill="x",pady=(0,2))
        ttk.Label(quality_row,text="Raster preview quality").pack(side="left")
        self.raster_quality_var=tk.StringVar(value="3×")
        self.raster_quality_combo=ttk.Combobox(quality_row,textvariable=self.raster_quality_var,
            values=("1×","2×","3×","4×","8×"),state="readonly",width=7)
        self.raster_quality_combo.pack(side="right")
        self.raster_quality_combo.bind("<<ComboboxSelected>>",self._raster_quality_changed)
        _Tooltip(self.raster_quality_combo,"Higher values look sharper when zoomed in, but use more memory and take longer to prepare. 8× uses 16 times the bitmap memory of 2× and may slow down or exhaust memory on large windows or many layers. PDF/SVG and print stay vector.")
        default_buttons=ttk.Frame(app_defaults); default_buttons.pack(fill="x",pady=(6,0))
        ttk.Button(default_buttons,text="Save current values as defaults",command=self._save_app_defaults).pack(fill="x")
        ttk.Button(default_buttons,text="Reset defaults",command=self._reset_app_defaults).pack(fill="x",pady=(4,0))

        self.info_var=tk.StringVar(value="Open a Gerber ZIP, Gerber RS-274X / X2 and Excellon, or Excellon file")
        self.status_var=tk.StringVar(value=("Ready — drop a Gerber ZIP, files, or project folder into the window" if DND_FILES is not None else "Ready — install tkinterdnd2 to enable drag and drop"))
        project_info=ttk.LabelFrame(program_tab,text="Current project",padding=8)
        project_info.pack(fill="x",pady=(8,0))
        ttk.Label(project_info,textvariable=self.info_var,wraplength=wrap,justify="left").pack(fill="x")
        ttk.Label(self._statusbar,textvariable=self.status_var,foreground="#8a4b00").pack(side="right")
        self.import_warnings_var=tk.StringVar(value="")
        ttk.Label(project_info,textvariable=self.import_warnings_var,wraplength=wrap,
                  foreground="#9a3b00",justify="left").pack(fill="x",pady=(4,0))
        ttk.Button(project_info,text="Show import warnings",command=self._show_import_warnings).pack(anchor="w",pady=(2,0))

        sheet_bar=ttk.Frame(right)
        sheet_bar.pack(fill="both",expand=True)
        self.preview_notebook=ttk.Notebook(sheet_bar)
        self.preview_notebook.pack(side="left",fill="both",expand=True)
        self.preview_notebook.bind("<<NotebookTabChanged>>",self._on_sheet_tab_changed)
        self.preview_notebook.bind("<ButtonPress-1>",self._sheet_tab_click,add="+")
        # A small transparent Tk image works with the native ttk themes on
        # Windows/Linux and does not require Pillow for the tab close control.
        self._sheet_close_image=tk.PhotoImage(master=self.root,width=18,height=16)
        for i in range(8):
            for shift in (0,1):
                self._sheet_close_image.put("#505963",(4+i,3+i+shift))
                self._sheet_close_image.put("#505963",(11-i,3+i+shift))
        self._sheet_add_tab=None
        self._create_sheet_page("Sheet 1",blank=True,activate=True)
        self._sheet_add_tab=ttk.Frame(self.preview_notebook)
        self.preview_notebook.add(self._sheet_add_tab,text="  +  ")
        self.zoom_controls=ttk.Frame(right,padding=(5,4),relief="ridge",borderwidth=1)
        ttk.Button(self.zoom_controls,text="−",width=3,
                   command=lambda:self._step_zoom(1/1.25)).pack(side="left")
        ttk.Label(self.zoom_controls,textvariable=self.zoom_label,width=6,anchor="center").pack(side="left",padx=2)
        ttk.Button(self.zoom_controls,text="+",width=3,
                   command=lambda:self._step_zoom(1.25)).pack(side="left")
        ttk.Button(self.zoom_controls,text="Fit view",command=self.fit_view).pack(side="left",padx=(5,0))
        self._apply_zoom_controls_visibility()
        self._document_control_roots=(layers_tab,frame_tab,sheet_tab,program_tab,actions,self.zoom_controls)
        self._bind_preview_canvas(self.canvas)

        self.root.bind("<Control-o>",self._shortcut_open)
        self.root.bind("<Control-n>",self._shortcut_new_sheet)
        self.root.bind("<Control-w>",self._shortcut_close_sheet)
        self.root.bind("<Control-e>",self._shortcut_export)
        self.root.bind("<Control-Shift-E>",lambda e:self._shortcut_result(self.export_all_layers,e))
        self.root.bind("<Control-p>",self._shortcut_print)
        self.root.bind("<Control-s>",self._shortcut_save)
        self.root.bind("<Control-Shift-S>",lambda e:self._shortcut_result(self.export_svg,e))
        self.root.bind("<Control-q>",self._shortcut_exit)
        self.root.bind("<Control-0>",self._shortcut_fit_view)
        for sequence in ("<Control-plus>","<Control-equal>","<Control-KP_Add>"):
            self.root.bind(sequence,self._shortcut_zoom_in)
        for sequence in ("<Control-minus>","<Control-KP_Subtract>"):
            self.root.bind(sequence,self._shortcut_zoom_out)
        self.root.bind("<Control-r>",self._shortcut_ruler)
        self.root.bind("<Control-Shift-R>",lambda e:self._shortcut_result(self.clear_measurement,e))
        self.root.bind("<Escape>",self._escape_measure_mode)
        self.root.protocol("WM_DELETE_WINDOW",self._on_close)
        self._register_drop_targets()

    def _preview_pointer_motion(self,event):
        self._last_canvas_pointer=(event.x,event.y)
        self._last_canvas_pointer_page=getattr(self,"_active_sheet_page",None)
        return self._preview_hover(event)

    def _redraw_if_active_canvas(self,canvas,event=None):
        if event is not None:
            size=(int(getattr(event,"width",0)),int(getattr(event,"height",0)))
            if size==getattr(canvas,"_last_configure_size",None):
                return
            canvas._last_configure_size=size
        if canvas is getattr(self,"canvas",None): self.redraw()

    def _bind_preview_canvas(self,canvas):
        canvas.bind("<Configure>",lambda e,c=canvas:self._redraw_if_active_canvas(c,e))
        canvas.bind("<Motion>",self._preview_pointer_motion)
        canvas.bind("<Leave>",lambda e:self._hide_preview_tooltip())
        canvas.bind("<MouseWheel>",self._mouse_zoom)
        canvas.bind("<Button-4>",lambda e:(self._zoom_at(1.1,e.x,e.y),"break")[1])
        canvas.bind("<Button-5>",lambda e:(self._zoom_at(1/1.1,e.x,e.y),"break")[1])
        canvas.bind("<ButtonPress-1>",self._drag_start)
        canvas.bind("<B1-Motion>",self._drag_motion)
        canvas.bind("<ButtonRelease-1>",self._drag_end)
        canvas.bind("<ButtonPress-2>",self._pan_start)
        canvas.bind("<B2-Motion>",self._pan_motion)
        canvas.bind("<ButtonRelease-2>",self._pan_end)
        canvas.bind("<ButtonPress-3>",self._pan_start)
        canvas.bind("<B3-Motion>",self._pan_motion)
        canvas.bind("<ButtonRelease-3>",self._pan_end)
        canvas.bind("<Control-c>",self._copy_template_event)
        canvas.bind("<Control-x>",self._cut_template_event)
        canvas.bind("<Control-v>",self._paste_template_event)
        canvas.bind("<Delete>",self._delete_template_event)

    def _create_sheet_page(self,title=None,blank=False,activate=True):
        index=len(getattr(self,"_sheet_pages",[]))+1
        title=title or f"Sheet {index}"
        frame=ttk.Frame(self.preview_notebook)
        viewport=ttk.Frame(frame)
        viewport.pack(fill="both",expand=True)
        viewport.grid_rowconfigure(0,weight=1); viewport.grid_columnconfigure(0,weight=1)
        canvas=tk.Canvas(viewport,bg="#d9dde2",highlightthickness=0)
        canvas.grid(row=0,column=0,sticky="nsew")
        hscroll=ttk.Scrollbar(viewport,orient="horizontal",command=lambda *a:self._preview_scroll("x",*a))
        vscroll=ttk.Scrollbar(viewport,orient="vertical",command=lambda *a:self._preview_scroll("y",*a))
        # Overlay scrollbars on the viewport instead of changing its grid size.
        # Showing/hiding a grid-managed scrollbar triggers a Canvas Configure,
        # which used to rebuild every Gerber vector during ordinary zooming.
        self._bind_preview_canvas(canvas)
        record={"frame":frame,"viewport":viewport,"canvas":canvas,"hscroll":hscroll,"vscroll":vscroll,
                "name":title,"doc":None,"settings_key":None,"source_paths":[],"base_source_paths":[],
                "removed_source_layers":[],"print_enabled":True,
                "view":{"zoom":1.0,"pan_x":0.0,"pan_y":0.0,"measurements":[]},
                "raster_refs":[],"measurement_photo":None,"placeholder_photo":None}
        self._sheet_pages.append(record)
        tab_options={"text":title,"image":self._sheet_close_image,"compound":"right"}
        if getattr(self,"_sheet_add_tab",None) is not None:
            self.preview_notebook.insert(self._sheet_add_tab,frame,**tab_options)
        else:
            self.preview_notebook.add(frame,**tab_options)
        if activate:
            self.preview_notebook.select(frame)
            self._activate_sheet_page(record,save_previous=True)
        elif self._active_sheet_page is None:
            self._activate_sheet_page(record,save_previous=False)
        self._register_drop_targets()
        return record

    def _sheet_tab_click(self,event):
        """Handle only the + tab and close glyph; let ttk handle normal tabs."""
        notebook=self.preview_notebook
        try:
            index=notebook.index(f"@{int(event.x)},{int(event.y)}")
            tabs=notebook.tabs()
            tab_id=tabs[index]
        except (tk.TclError,IndexError,ValueError):
            return None
        if tab_id==str(getattr(self,"_sheet_add_tab",None)):
            self.add_empty_sheet()
            return "break"
        page=next((p for p in self._sheet_pages if str(p["frame"])==tab_id),None)
        if page is None:
            return None
        # Notebook has no portable tab-bounds API. Find this tab's right edge
        # using hit tests, so the close region also follows theme/DPI changes.
        lo=int(event.x); hi=max(lo+1,notebook.winfo_width())
        while lo+1<hi:
            middle=(lo+hi)//2
            try: same=notebook.index(f"@{middle},{int(event.y)}")==index
            except tk.TclError: same=False
            if same: lo=middle
            else: hi=middle
        close_width=self._sheet_close_image.width()+6
        if int(event.x)>=hi-close_width:
            self._close_sheet_page(page)
            return "break"
        return None

    def _on_sheet_tab_changed(self,event=None):
        if getattr(self,"_sheet_switching",False): return
        selected=self.preview_notebook.select()
        if selected==str(getattr(self,"_sheet_add_tab",None)):
            # Keyboard navigation can select the + tab without a mouse click.
            self.add_empty_sheet()
            return
        target=next((p for p in self._sheet_pages if str(p["frame"])==selected),None)
        if target and target is not self._active_sheet_page:
            self._activate_sheet_page(target,save_previous=True)

    def _capture_page_raster_state(self):
        self._cancel_raster_restore()
        self._cancel_raster_frame()
        self._cancel_raster_cache()
        if getattr(self,"_raster_quality_refresh_pending",False):
            self._raster_quality_refresh_pending=False
        names=("_raster_mode","_raster_vector_items","_raster_photo_refs","_raster_item_ids",
            "_raster_scene_image","_raster_rendered_image","_raster_base_image",
            "_raster_scene_cache_scale","_raster_scene_transform","_raster_scene_cache",
            "_raster_scene_cache_size","_raster_scene_view_size","_raster_instance_cache",
            "_raster_instance_origins","_raster_instance_bounds","_raster_static_cache","_raster_instance_order",
            "_raster_rendered_transform","_raster_layer_items","_raster_measurement_photo",
            "_raster_placeholder_photo","_raster_placeholder_item","_raster_quality_refresh_pending")
        return {name:getattr(self,name,None) for name in names}

    def _restore_page_raster_state(self,page):
        state=page.get("raster_state")
        if not state:
            return False
        for name,value in state.items(): setattr(self,name,value)
        return bool(getattr(self,"_raster_mode",None))

    def _save_active_sheet_page(self):
        page=getattr(self,"_active_sheet_page",None)
        if page is None: return
        if getattr(self,"doc",None):
            self.save_board_settings(silent=True)
        page["raster_state"]=self._capture_page_raster_state()
        page["doc"]=getattr(self,"doc",None)
        page["settings_key"]=getattr(self,"settings_key",None)
        page["source_paths"]=list(getattr(self,"_active_source_paths",[]))
        page["base_source_paths"]=list(getattr(self,"_base_source_paths",[]))
        page["removed_source_layers"]=sorted(getattr(self,"_removed_source_layers",set()))
        page["print_enabled"]=bool(self.sheet_print_var.get()) if hasattr(self,"sheet_print_var") else page.get("print_enabled",True)
        page["view"]={"zoom":getattr(self,"zoom",1.0),"pan_x":getattr(self,"pan_x",0.0),
                      "pan_y":getattr(self,"pan_y",0.0),"measurements":list(getattr(self,"_measurements",[]))}
        page["view_geometry"]=dict(self._view_geometry) if getattr(self,"_view_geometry",None) else None
        page["hit_regions"]=[(list(poly),key,paired) for poly,key,paired in getattr(self,"_preview_hit_regions",[])]
        page["hit_cells"]=list(getattr(self,"_preview_hit_cells",[]))
        page["current_placements"]=list(getattr(self,"_current_placements",[]))
        page["independent_copies"]=bool(self.independent_copies_var.get())
        page["scrollbar_state"]=getattr(self,"_preview_scrollbar_state",(False,False))
        page["raster_refs"]=list(getattr(self,"_raster_photo_refs",[]))
        page["measurement_photo"]=getattr(self,"_raster_measurement_photo",None)
        page["placeholder_photo"]=getattr(self,"_raster_placeholder_photo",None)
        if self.doc:
            try: self.preview_notebook.tab(page["frame"],text=page["name"])
            except Exception: pass

    def _activate_sheet_page(self,page,save_previous=True):
        if page is getattr(self,"_active_sheet_page",None): return
        if save_previous: self._save_active_sheet_page()
        self._sheet_switching=True
        # Tk variable traces can request redraw while settings still belong to
        # the previous sheet. Suppress those intermediate frames until all of
        # the target sheet's variables have been restored.
        self._suspend_sheet_setting_redraw=True
        try:
            self.preview_notebook.select(page["frame"])
            self._active_sheet_page=page
            # A menu Paste on a newly activated sheet must not reuse the
            # pointer coordinates left behind on the previous sheet's Canvas.
            self._last_canvas_pointer=None
            self._last_canvas_pointer_page=page
            self.preview_viewport=page["viewport"]
            self.canvas=page["canvas"]
            self.preview_hscroll=page["hscroll"]
            self.preview_vscroll=page["vscroll"]
            self._preview_scrollbar_state=tuple(page.get("scrollbar_state",(False,False)))
            view=page.get("view",{})
            self.zoom=float(view.get("zoom",1.0)); self.pan_x=float(view.get("pan_x",0.0)); self.pan_y=float(view.get("pan_y",0.0))
            self._measurements=list(view.get("measurements",[])); self._measure_state=None
            self._drag_state=None; self._pan_state=None
            self.doc=page.get("doc")
            # Restore saved widget states before rebuilding layer rows/redrawing;
            # those routines compute the appropriate per-document states.
            if self.doc:
                self._update_document_control_state()
            self.independent_copies_var.set(bool(page.get("independent_copies",False)))
            self.settings_key=page.get("settings_key")
            self._active_source_paths=list(page.get("source_paths",[]))
            self._base_source_paths=list(page.get("base_source_paths",[]))
            self._removed_source_layers=set(page.get("removed_source_layers",[]))
            self.sheet_print_var.set(bool(page.get("print_enabled",True)))
            if not self.doc:
                self.import_warnings_var.set("")
                self.file_label.configure(text="No file open")
                self.info_var.set("Open a Gerber ZIP or drop files to create a sheet")
                self._suspend_sheet_setting_redraw=False
                self.redraw()
                self.file_menu.entryconfigure(self.save_settings_menu_index,state="disabled")
                self.measure_mode_var.set(False)
                self.canvas.configure(cursor="")
                self._update_document_control_state()
                page["initialized"]=True
                return
            self.file_menu.entryconfigure(self.save_settings_menu_index,state="normal")
            self._preview_primitives_by_layer=_index_preview_primitives(self.doc)
            self._rebuild_layers(redraw=False)
            initialized=bool(page.get("initialized",False))
            if not initialized:
                self._load_app_defaults(redraw=False)
            self._board_settings_loaded=self._load_board_settings(redraw=False)
            self._apply_virtual_sheet_defaults()
            self._sync_virtual_sheet_paper_bounds()
            if not self._board_settings_loaded:
                self.doc._negative_default=bool(self.negative_var.get())
                self.doc._negative_layers={}; self.doc._negative_copies={}
                self.doc._negative_scope="All films"
            self.negative_scope_var.set(getattr(self.doc,"_negative_scope","All films"))
            self._sync_negative_ui()
            self._suspend_sheet_setting_redraw=False
            page["print_enabled"]=bool(self.sheet_print_var.get())
            self.preview_notebook.tab(page["frame"],text=page["name"])
            self.file_label.configure(text=page["name"])
            self.info_var.set(f"Format: {self.doc.source_format}\nBoard size: {self.doc.width:.3f} × {self.doc.height:.3f} mm\nObjects: {len(self.doc.primitives)} · layers: {len(self.doc.layer_labels)}\nUnits: {self.doc.units}")
            warning_count=len(self.doc.warnings)
            self.import_warnings_var.set(f"Import warnings: {warning_count}. Review before output." if warning_count else "")
            # Even during batch output, restore the target page's own raster
            # bookkeeping. Otherwise saving it on the next switch associates
            # the preceding page's image IDs/cache with the wrong canvas.
            restored_raster=self._restore_page_raster_state(page) if initialized else False
            if not getattr(self,"_suppress_preview_render",False) and (not initialized or not restored_raster):
                self.redraw()
            else:
                self._view_geometry=page.get("view_geometry")
                self._preview_hit_regions=[(list(poly),key,paired) for poly,key,paired in page.get("hit_regions",[])]
                self._preview_hit_cells=list(page.get("hit_cells",[]))
                self._current_placements=list(page.get("current_placements",[]))
                if hasattr(self,"zoom_label"):
                    self.zoom_label.set(f"{self.zoom*100:.0f}%")
                # If a quality refresh was interrupted during tab switching,
                # resume it after this sheet becomes active without rebuilding
                # the old raster during the switch itself.
                if (self._raster_mode=="scene" and
                    abs(float(getattr(self,"_raster_scene_cache_scale",0.0))-
                        float(getattr(self,"_raster_scene_scale",3.0)))>1e-9):
                    self._schedule_vector_restore(80)
            page["initialized"]=True
            self._apply_zoom_controls_visibility()
        finally:
            self._suspend_sheet_setting_redraw=False
            self._sheet_switching=False

    def add_empty_sheet(self):
        number=len(self._sheet_pages)+1
        existing_names={page.get("name","").casefold() for page in self._sheet_pages}
        while f"sheet {number}" in existing_names:
            number+=1
        title=f"Sheet {number}"
        page=self._create_sheet_page(title,blank=True,activate=False)
        width,height=PAPER_MM.get(self.paper_var.get(),PAPER_MM["A4"])
        if self.orient_var.get()=="Landscape": width,height=height,width
        page["doc"]=BoardDoc(title,"mm",(0.0,0.0,width,height),[],{}, {},[],"Virtual sheet",set())
        page["settings_key"]=f"virtual-sheet:{time.time_ns()}:{len(self._sheet_pages)}"
        page["source_paths"]=[]; page["base_source_paths"]=[]; page["name"]=title
        page["view"]={"zoom":1.0,"pan_x":0.0,"pan_y":0.0,"measurements":[]}
        self._activate_sheet_page(page,save_previous=True)
        self._sync_virtual_sheet_paper_bounds()
        self.zoom=1.0; self.pan_x=0.0; self.pan_y=0.0
        self.fit_view()

    def close_active_sheet(self):
        return self._close_sheet_page(getattr(self,"_active_sheet_page",None))

    def _close_sheet_page(self,page):
        if page is None or not any(p is page for p in self._sheet_pages):
            return False
        doc=self.doc if page is self._active_sheet_page else page.get("doc")
        if doc and getattr(doc,"primitives",None):
            extra=("\nA virtual sheet and its pasted templates cannot be restored after closing."
                   if doc.source_format=="Virtual sheet" else
                   "\nThe sheet will be removed from this session.")
            if not messagebox.askyesno(APP_NAME,f"Close sheet «{page['name']}»?"+extra):
                return False
        if len(self._sheet_pages)<=1:
            if doc is None: return False  # keep one empty workspace tab
            if not getattr(doc,"primitives",None):
                if not messagebox.askyesno(APP_NAME,"Close this sheet and leave an empty workspace?"):
                    return False
            self.save_board_settings(silent=True)
            page["doc"]=None; page["settings_key"]=None; page["source_paths"]=[]
            page["base_source_paths"]=[]; page["removed_source_layers"]=[]
            page["raster_state"]=None; page["raster_refs"]=[]
            page["measurement_photo"]=None; page["placeholder_photo"]=None
            page["name"]="Sheet 1"; page["print_enabled"]=True
            page["view"]={"zoom":1.0,"pan_x":0.0,"pan_y":0.0,"measurements":[]}
            self.preview_notebook.tab(page["frame"],text=page["name"])
            self._active_sheet_page=None
            self._activate_sheet_page(page,save_previous=False)
            return True
        active=page is self._active_sheet_page
        if active:
            self._save_active_sheet_page()
        index=next(i for i,p in enumerate(self._sheet_pages) if p is page)
        self._sheet_pages.pop(index)
        self.preview_notebook.forget(page["frame"])
        if active:
            target=self._sheet_pages[max(0,index-1)]
            self._active_sheet_page=None
            self._activate_sheet_page(target,save_previous=False)
        # Release canvases and their retained raster images, including references
        # held by the optional drag-and-drop registration set.
        registered=getattr(self,"_registered_drop_widgets",set())
        def forget_widgets(widget):
            for child in widget.winfo_children(): forget_widgets(child)
            registered.discard(widget)
        forget_widgets(page["frame"])
        page["frame"].destroy()
        return True

    def _apply_virtual_sheet_defaults(self):
        if (getattr(self,"doc",None) and self.doc.source_format=="Virtual sheet" and
                not getattr(self,"_board_settings_loaded",False)):
            # A new virtual page is a single white paper sheet, not a
            # negative-film pair inherited from application defaults.
            self.negative_var.set(False)
            self.mirror_pair_var.set(False)
            self._syncing_copy_vars=True
            try:
                self.cols_var.set("1")
                self.rows_var.set("1")
                for k in list(getattr(self,"layer_copies",{})):
                    self.layer_copies[k]=(1,1)
                    if k in self.layer_copy_vars:
                        self.layer_copy_vars[k][0].set("1")
                        self.layer_copy_vars[k][1].set("1")
            finally:
                self._syncing_copy_vars=False

    def _sheet_print_changed(self):
        if self._active_sheet_page is not None:
            self._active_sheet_page["print_enabled"]=bool(self.sheet_print_var.get())
            self.save_board_settings(silent=True)

    def _register_drop_targets(self):
        if DND_FILES is None:
            return
        if not hasattr(self,"_registered_drop_widgets"):
            self._registered_drop_widgets=set()
        if not hasattr(self,"_drop_registration_error"):
            self._drop_registration_error=None
        def register(widget):
            if widget not in self._registered_drop_widgets:
                try:
                    widget.drop_target_register(DND_FILES)
                    widget.dnd_bind("<<DropEnter>>",self._drop_accept_action)
                    widget.dnd_bind("<<DropPosition>>",self._drop_accept_action)
                    widget.dnd_bind("<<Drop>>",self._on_drop_files)
                    self._registered_drop_widgets.add(widget)
                except Exception as exc:
                    if widget is self.root:
                        self._drop_registration_error=str(exc)
            for child in widget.winfo_children():
                register(child)
        register(self.root)
        if not self._registered_drop_widgets and hasattr(self,"status_var"):
            detail=getattr(self,"_drop_registration_error",None)
            self.status_var.set("Drag-and-drop could not initialize"+(f": {detail}" if detail else "."))

    @staticmethod
    def _drop_accept_action(event=None):
        return DND_COPY

    def _on_drop_files(self,event):
        try:
            dropped=[Path(p) for p in self.root.tk.splitlist(event.data)]
            supported={".zip",".gbr",".ger",".art",".drl",".xln",".exc",".txt",".dipxml",".xml"}
            paths=[]
            for item in dropped:
                if item.is_dir():
                    paths.extend(p for p in sorted(item.rglob("*"))
                                 if p.is_file() and p.suffix.lower() in supported)
                elif item.is_file() and item.suffix.lower() in supported:
                    paths.append(item)
            # Preserve order while ignoring duplicate files and directories with no Gerbers.
            paths=list(dict.fromkeys(paths))
            if not paths:
                messagebox.showerror(APP_NAME,"Drop a Gerber ZIP, Gerber/Excellon files, or a folder containing them.")
                return REFUSE_DROP
            self._handle_open_paths([str(p) for p in paths])
            return DND_COPY
        except Exception as exc:
            messagebox.showerror(APP_NAME,f"Could not open the dropped file(s):\n{exc}")
            return REFUSE_DROP

    def _build_menubar(self):
        menubar=tk.Menu(self.root)
        file_menu=tk.Menu(menubar,tearoff=False)
        file_menu.add_command(label="Open Gerber / ZIP…",command=self.open_file,accelerator="Ctrl+O")
        file_menu.add_command(label="New virtual sheet",command=self.add_empty_sheet,accelerator="Ctrl+N")
        file_menu.add_command(label="Close current sheet",command=self.close_active_sheet,accelerator="Ctrl+W")
        file_menu.add_separator()
        file_menu.add_command(label="Export PDF…",command=self.export_pdf,accelerator="Ctrl+E")
        file_menu.add_command(label="Export SVG…",command=self.export_svg,accelerator="Ctrl+Shift+S")
        file_menu.add_command(label="Export each layer to PDF…",command=self.export_all_layers,accelerator="Ctrl+Shift+E")
        file_menu.add_separator()
        file_menu.add_command(label="Print sheet…",command=self.print_sheet,accelerator="Ctrl+P")
        self.printer_settings_menu_index=file_menu.index("end")+1
        file_menu.add_command(label="Printer settings…",command=self.open_printer_settings)
        self.save_settings_menu_index=file_menu.index("end")+1
        file_menu.add_command(label="Save settings",command=self.save_board_settings,accelerator="Ctrl+S",state="disabled")
        file_menu.add_separator()
        file_menu.add_command(label="Exit",command=self._on_close,accelerator="Ctrl+Q")
        menubar.add_cascade(label="File",menu=file_menu)
        self.file_menu=file_menu
        edit_menu=tk.Menu(menubar,tearoff=False)
        edit_menu.add_command(label="Copy active template",command=self.copy_active_template,accelerator="Ctrl+C")
        edit_menu.add_command(label="Cut active template",command=self.cut_active_template,accelerator="Ctrl+X")
        edit_menu.add_command(label="Paste template at cursor",command=self.paste_template,accelerator="Ctrl+V")
        edit_menu.add_command(label="Delete active template…",command=self.delete_active_template,accelerator="Delete")
        edit_menu.add_separator()
        edit_menu.add_command(label="Mirror active template",command=self._mirror_active_template)
        menubar.add_cascade(label="Edit",menu=edit_menu)
        self.edit_menu=edit_menu

        view_menu=tk.Menu(menubar,tearoff=False)
        view_menu.add_command(label="Zoom in",command=lambda:self._step_zoom(1.25),accelerator="Ctrl++")
        view_menu.add_command(label="Zoom out",command=lambda:self._step_zoom(1/1.25),accelerator="Ctrl+-")
        view_menu.add_command(label="Fit view",command=self.fit_view,accelerator="Ctrl+0")
        view_menu.add_checkbutton(label="Show zoom controls",variable=self.show_zoom_controls_var,
                                  command=self._ui_preferences_changed)
        view_menu.add_separator()
        view_menu.add_checkbutton(label="Ruler mode",variable=self.measure_mode_var,
                                  command=self._toggle_measure_mode,accelerator="Ctrl+R")
        view_menu.add_command(label="Clear measurements",command=self.clear_measurement,
                              accelerator="Ctrl+Shift+R")
        menubar.add_cascade(label="View",menu=view_menu)
        self.view_menu=view_menu
        help_menu=tk.Menu(menubar,tearoff=False)
        help_menu.add_command(label="Keyboard shortcuts…",command=self._show_keyboard_shortcuts)
        menubar.add_cascade(label="Help",menu=help_menu)
        self.root.configure(menu=menubar)

    def _update_document_control_state(self):
        """Lock document controls in an empty workspace without losing their states.

        Only mutate disabled, not readonly or other ttk state flags. Per-widget
        snapshots preserve existing contextual restrictions when a document is
        opened again. Open, New sheet, Exit and Help remain available.
        """
        roots=getattr(self,"_document_control_roots",None)
        if roots is None:
            return  # The first empty tab is activated while the UI is built.
        locked=getattr(self,"_document_controls_locked",False)
        if self.doc is not None:
            if not locked:
                return
            for widget,was_disabled in getattr(self,"_document_widget_states",[]):
                try:
                    if widget.winfo_exists():
                        widget.state(["disabled" if was_disabled else "!disabled"])
                except tk.TclError:
                    pass
            for menu,index,old_state in getattr(self,"_document_menu_states",[]):
                try: menu.entryconfigure(index,state=old_state)
                except tk.TclError: pass
            self._document_widget_states=[]
            self._document_menu_states=[]
            self._document_controls_locked=False
            return
        if locked:
            return
        widgets=[]
        def lock_widget(widget):
            if isinstance(widget,(ttk.Button,ttk.Checkbutton,ttk.Radiobutton,
                                  ttk.Entry,ttk.Combobox,ttk.Spinbox)):
                widgets.append((widget,widget.instate(["disabled"])))
                widget.state(["disabled"])
            for child in widget.winfo_children():
                lock_widget(child)
        for root in roots:
            lock_widget(root)
        menu_states=[]
        # File indices 0/1 = Open/New and last = Exit. Separators are skipped.
        for menu,indices in ((self.file_menu,range(2,self.file_menu.index("end"))),
                             (self.edit_menu,range(self.edit_menu.index("end")+1)),
                             (self.view_menu,range(self.view_menu.index("end")+1))):
            for index in indices:
                if menu.type(index)=="separator":
                    continue
                old_state=menu.entrycget(index,"state")
                menu_states.append((menu,index,old_state))
                menu.entryconfigure(index,state="disabled")
        self._document_widget_states=widgets
        self._document_menu_states=menu_states
        self._document_controls_locked=True

    def _show_keyboard_shortcuts(self):
        messagebox.showinfo(APP_NAME,"Keyboard shortcuts\n\n"
            "Ctrl+O — Open Gerber / ZIP / project files\n"
            "Ctrl+N — New virtual sheet\n"
            "Ctrl+W — Close current sheet\n"
            "Ctrl+E — Export PDF\n"
            "Ctrl+Shift+E — Export each layer to PDF\n"
            "Ctrl+Shift+S — Export SVG\n"
            "Ctrl+P — Print sheet\n"
            "Ctrl+S — Save settings\n"
            "Ctrl+Q — Exit\n\n"
            "Ctrl++ / Ctrl+- — Zoom in / out\n"
            "Ctrl+0 — Fit view\n"
            "Ctrl+R — Toggle ruler mode\n"
            "Ctrl+Shift+R — Clear measurements\n"
            "Esc — Exit ruler mode")

    def _shortcut_result(self,callback,event):
        if self.doc is None and callback not in (self.open_file,self.add_empty_sheet,self._on_close):
            return "break"
        callback()
        return "break"

    def _shortcut_open(self,event): return self._shortcut_result(self.open_file,event)
    def _shortcut_new_sheet(self,event): return self._shortcut_result(self.add_empty_sheet,event)
    def _shortcut_close_sheet(self,event): return self._shortcut_result(self.close_active_sheet,event)
    def _shortcut_print(self,event): return self._shortcut_result(self.print_sheet,event)
    def _shortcut_exit(self,event): return self._shortcut_result(self._on_close,event)
    def _shortcut_fit_view(self,event): return self._shortcut_result(self.fit_view,event)
    def _shortcut_zoom_in(self,event): return self._shortcut_result(lambda:self._step_zoom(1.25),event)
    def _shortcut_zoom_out(self,event): return self._shortcut_result(lambda:self._step_zoom(1/1.25),event)

    def _shortcut_export(self,event):
        if getattr(event,"state",0)&0x0001:
            return self._shortcut_result(self.export_all_layers,event)
        return self._shortcut_result(self.export_pdf,event)

    def _shortcut_save(self,event):
        if getattr(event,"state",0)&0x0001:
            return self._shortcut_result(self.export_svg,event)
        return self._shortcut_result(self.save_board_settings,event)

    def _shortcut_ruler(self,event):
        if self.doc is None:
            return "break"
        if getattr(event,"state",0)&0x0001:
            return self._shortcut_result(self.clear_measurement,event)
        self.measure_mode_var.set(not self.measure_mode_var.get())
        self._toggle_measure_mode()
        return "break"

    def _update_inspector_title(self,*_):
        frame=getattr(self,"inspector_frame",None)
        if frame is None:
            return
        name=self.active_layer_var.get()
        try:
            frame.configure(text=f"Selected layer — {name}" if name else "Selected layer")
        except tk.TclError:
            pass

    def _field_grid(self,parent,items,per_row=2):
        """Lay out several 'label + entry' pairs compactly; returns the entry widgets."""
        widgets=[]
        for i,(label,var) in enumerate(items):
            r,c=divmod(i,per_row)
            ttk.Label(parent,text=label).grid(row=r,column=c*2,sticky="w",padx=(0 if c==0 else 10,4),pady=2)
            entry=ttk.Entry(parent,textvariable=var,width=7)
            entry.grid(row=r,column=c*2+1,sticky="ew",pady=2)
            widgets.append(entry)
        for c in range(per_row):
            parent.grid_columnconfigure(c*2+1,weight=1)
        return widgets

    def _field(self,parent,label,var,values=None,label_width=25):
        row=ttk.Frame(parent); row.pack(fill="x",pady=2)
        ttk.Label(row,text=label,width=label_width).pack(side="left")
        if values:
            widget=ttk.Combobox(row,textvariable=var,values=values,state="readonly",width=12)
        else:
            widget=ttk.Entry(row,textvariable=var,width=12)
        widget.pack(side="right",fill="x",expand=True)
        return widget

    def refresh_printers(self, silent=False):
        """Refresh available Windows printers or Linux CUPS destinations."""
        previous=self.printer_var.get()
        names=[]; default=""
        try:
            if os.name=="nt":
                try:
                    from windows_print import list_printers
                except ImportError:
                    from .windows_print import list_printers
                names,default=list_printers()
            else:
                lpstat=shutil.which("lpstat")
                if lpstat:
                    result=subprocess.run([lpstat,"-a"],capture_output=True,text=True,timeout=8,
                                      encoding="utf-8",errors="replace")
                    if result.returncode==0:
                        names=sorted({line.split()[0] for line in result.stdout.splitlines()
                                      if line.strip() and len(line.split())>1})
                    dest=subprocess.run([lpstat,"-d"],capture_output=True,text=True,timeout=8,
                                      encoding="utf-8",errors="replace")
                    if dest.returncode==0 and ":" in dest.stdout:
                        default=dest.stdout.split(":",1)[1].strip()
        except Exception as e:
            if not silent:
                messagebox.showerror(APP_NAME,f"Could not retrieve printer list:\n{e}")
        self.printer_names=list(names)
        self.printer_combo.configure(values=self.printer_names,
                                     state="readonly" if self.printer_names else "disabled")
        if previous in self.printer_names:
            self.printer_var.set(previous)
        elif default in self.printer_names:
            self.printer_var.set(default)
        elif self.printer_names:
            self.printer_var.set(self.printer_names[0])
        else:
            self.printer_var.set("")
            if not silent:
                messagebox.showinfo(APP_NAME,"No printer queues found. The system default printer will be used.")

    def open_printer_settings(self):
        if os.name!="nt":
            messagebox.showinfo(APP_NAME,"The printer driver settings dialog is only available on Windows.")
            return
        printer=self.printer_var.get()
        if not printer:
            messagebox.showinfo(APP_NAME,"Select an installed printer first.")
            return
        try:
            try:
                from windows_print import configure_printer
            except ImportError:
                from .windows_print import configure_printer
            devmode=configure_printer(printer,self.root.winfo_id())
            if devmode is None:
                self.status_var.set("Printer settings were cancelled.")
                return
            self._printer_devmodes[printer]=devmode
            self.status_var.set(f"Driver settings saved for this session: {printer}")
        except Exception as e:
            messagebox.showerror(APP_NAME,f"Could not open printer settings:\n{e}")

    def open_file(self):
        paths=filedialog.askopenfilenames(
            title="Open Gerber or Excellon",
            filetypes=[("Gerber ZIP / Gerber / Excellon","*.zip *.gbr *.ger *.art *.drl *.xln *.exc *.txt"),
                       ("Gerber ZIP archive","*.zip"),
                       ("Gerber / Excellon","*.gbr *.ger *.art *.drl *.xln *.exc *.txt"),
                       ("All files","*.*")])
        if paths: self._handle_open_paths(list(paths))

    def _handle_open_paths(self,paths):
        paths=[str(Path(p)) for p in paths if Path(p).is_file()]
        if not paths: return False
        archives=[p for p in paths if Path(p).suffix.lower()==".zip"]
        raw=[p for p in paths if Path(p).suffix.lower()!=".zip"]
        had_open_sheet=bool(self.doc)
        for index,archive in enumerate(archives):
            self.load_file(archive,force_new=had_open_sheet or index>0)
        if raw:
            choice=self._ask_raw_file_target(raw)
            if choice is None: return bool(archives)
            if choice=="new":
                self.load_file(raw,force_new=bool(self.doc))
            else:
                self._merge_raw_files_into_sheet(raw,choice)
        return True

    def _ask_raw_file_target(self,paths):
        if not any(page.get("doc") for page in self._sheet_pages):
            return "new"
        dialog=tk.Toplevel(self.root)
        dialog.title("Add Gerber template")
        dialog.transient(self.root); dialog.resizable(False,False)
        result={"value":None}
        body=ttk.Frame(dialog,padding=14); body.pack(fill="both",expand=True)
        ttk.Label(body,text=f"Add {len(paths)} Gerber/Excellon file(s) as a template to:",
                  wraplength=390,justify="left").pack(anchor="w",pady=(0,8))
        choices=[f"New sheet — {Path(paths[0]).stem}"]
        candidates=[page for page in self._sheet_pages if page.get("doc")]
        choices.extend(f"{i+1}. {page['name']}" for i,page in enumerate(candidates))
        choice_var=tk.StringVar(value=choices[0])
        ttk.Combobox(body,textvariable=choice_var,values=choices,state="readonly",width=48).pack(fill="x")
        buttons=ttk.Frame(body); buttons.pack(fill="x",pady=(12,0))
        def finish(ok):
            if ok:
                selected=choice_var.get()
                if selected.startswith("New sheet"):
                    result["value"]="new"
                else:
                    index=int(selected.split(".",1)[0])-1
                    result["value"]=candidates[index] if 0<=index<len(candidates) else "new"
            dialog.destroy()
        ttk.Button(buttons,text="Cancel",command=lambda:finish(False)).pack(side="right")
        ttk.Button(buttons,text="Add",command=lambda:finish(True)).pack(side="right",padx=(0,6))
        dialog.protocol("WM_DELETE_WINDOW",lambda:finish(False))
        dialog.grab_set(); self.root.wait_window(dialog)
        return result["value"]

    def _merge_raw_files_into_sheet(self,paths,page):
        if page is not self._active_sheet_page:
            self.preview_notebook.select(page["frame"])
            self._activate_sheet_page(page,save_previous=True)
        try:
            added=parse_gerber_files(paths)
            current=self.doc
            if current is None:
                self.load_file(paths,force_new=False); return
            if current.source_format=="Virtual sheet" and not current.primitives:
                merged=BoardDoc(current.filename,added.units,added.board_bounds,list(added.primitives),
                    dict(added.layer_labels),dict(added.layer_counts),list(added.warnings),added.source_format,
                    set(added.default_on))
            else:
                merged=self._combine_board_documents(current,added,
                    f"{current.source_format} + {len(paths)} added file(s)")
            old_selected=self._selected()
            old_print=self._print_selected()
            old_transforms=dict(self.layer_transforms)
            old_mirror_transforms=dict(self.mirror_transforms)
            old_mirrored=set(self.mirrored_layers)
            old_copies=dict(getattr(self,"layer_copies",{}))
            # Preserve per-sheet polarity when adding files replaces the BoardDoc.
            for attr in ("_negative_default", "_negative_layers", "_negative_copies", "_negative_scope"):
                if hasattr(current,attr):
                    value=getattr(current,attr)
                    setattr(merged,attr,dict(value) if isinstance(value,dict) else value)
            self.doc=merged
            self._removed_source_layers.difference_update(added.layer_labels)
            self._active_source_paths.extend(paths)
            page["doc"]=merged
            self._preview_primitives_by_layer=_index_preview_primitives(merged)
            self._rebuild_layers(redraw=False)
            for key,var in self.vars.items(): var.set(key in old_selected or key in added.default_on)
            for key,var in self.print_vars.items(): var.set(key in old_print or key in added.default_on)
            self.layer_transforms.update({k:v for k,v in old_transforms.items() if k in self.layer_transforms})
            self.mirror_transforms.update({k:v for k,v in old_mirror_transforms.items() if k in self.doc.layer_labels})
            self.mirrored_layers=old_mirrored.intersection(self.doc.layer_labels)
            for key,var in self.layer_mirror_vars.items(): var.set(key in self.mirrored_layers)
            self._restore_layer_copies(old_copies)
            self._sync_active_copy_fields()
            self.redraw()
            self.save_board_settings(silent=True)
            page["name"]=f"{Path(current.filename).stem} + {len(paths)} layer(s)"
            self.preview_notebook.tab(page["frame"],text=page["name"])
            self.file_label.configure(text=page["name"])
            self.info_var.set(f"Format: {merged.source_format}\nBoard size: {merged.width:.3f} × {merged.height:.3f} mm\nObjects: {len(merged.primitives)} · layers: {len(merged.layer_labels)}")
            self.import_warnings_var.set(f"Import warnings: {len(merged.warnings)}. Review before output." if merged.warnings else "")
        except Exception as exc:
            messagebox.showerror(APP_NAME,f"Could not add files to sheet:\n{exc}")

    @staticmethod
    def _combine_board_documents(current,added,source_format=None):
        labels=dict(current.layer_labels); counts=dict(current.layer_counts)
        for key,label in added.layer_labels.items():
            labels.setdefault(key,label)
            counts[key]=counts.get(key,0)+added.layer_counts.get(key,0)
        virtual=current.source_format=="Virtual sheet"
        bounds=(tuple(current.board_bounds) if virtual else
            (min(current.board_bounds[0],added.board_bounds[0]),
             min(current.board_bounds[1],added.board_bounds[1]),
             max(current.board_bounds[2],added.board_bounds[2]),
             max(current.board_bounds[3],added.board_bounds[3])))
        footprints={}
        for key in labels:
            candidates=[]
            if key in current.layer_labels: candidates.append(layer_board_bounds(current,key))
            if key in added.layer_labels: candidates.append(layer_board_bounds(added,key))
            if candidates:
                footprints[key]=(min(b[0] for b in candidates),min(b[1] for b in candidates),
                                 max(b[2] for b in candidates),max(b[3] for b in candidates))
        result=BoardDoc(current.filename,current.units,bounds,
            list(current.primitives)+list(added.primitives),labels,counts,
            list(current.warnings)+list(added.warnings),
            "Virtual sheet" if virtual else (source_format or f"{current.source_format} + {added.source_format}"),
            set(current.default_on)|set(added.default_on),footprints)
        for attr in ("_repeat_layout_bounds","_grid_copy_transforms","_active_grid_copy",
                     "_placement_slots","_placement_slot_geometry"):
            if hasattr(current,attr):
                val=getattr(current,attr)
                setattr(result,attr,dict(val) if isinstance(val,dict) else val)
        return result

    @staticmethod
    def _restore_sheet_template_edits(doc,saved):
        if not isinstance(saved,dict): return doc,set()
        removed=set(saved.get("removed_source_layers",[]))
        if removed:
            doc.primitives=[p for p in doc.primitives if p.key not in removed]
            for key in removed:
                doc.layer_labels.pop(key,None); doc.layer_counts.pop(key,None); doc.default_on.discard(key)
        for template in saved.get("custom_templates",[]):
            if not isinstance(template,dict): continue
            key=template.get("key")
            if not key or key in doc.layer_labels: continue
            items=[]
            for item in template.get("primitives",[]):
                try:
                    items.append(Primitive(key,str(item["kind"]),
                        [tuple(map(float,point)) for point in item["pts"]],
                        float(item.get("width",0.1)),bool(item.get("fill",False)),
                        float(item.get("hole_d",0.0)),str(item.get("polarity","dark"))))
                except (KeyError,TypeError,ValueError):
                    continue
            if items:
                doc.layer_labels[key]=str(template.get("label",key))
                doc.layer_counts[key]=len(items); doc.primitives.extend(items); doc.default_on.add(key)
                try:
                    bounds=tuple(float(value) for value in template.get("bounds",doc.board_bounds))
                    if len(bounds)==4 and bounds[2]>bounds[0] and bounds[3]>bounds[1]:
                        doc.layer_bounds[key]=bounds
                except (TypeError,ValueError):
                    pass
        return doc,removed

    def load_file(self,path,force_new=False):
        if self.doc:
            self.save_board_settings(silent=True)
        source_paths=list(path) if isinstance(path,(list,tuple)) else [path]
        if any(Path(str(p)).suffix.lower() in (".dipxml", ".xml") for p in source_paths):
            messagebox.showerror(APP_NAME,"DipTrace .dipxml/XML is not supported. Export Gerber RS-274X / X2 and Excellon from DipTrace, then open those files.")
            return
        settings_key="|".join(sorted(os.path.normcase(os.path.abspath(str(p))) for p in source_paths))
        self.status_var.set("Loading and analyzing files…")
        self.root.update_idletasks()
        try:
            if isinstance(path,(list,tuple)):
                doc=parse_gerber_files(path)
                display_name=f"Gerber set — {len(path)} files"
            else:
                ext=Path(path).suffix.lower()
                if ext in (".dipxml", ".xml"):
                    raise ValueError("DipTrace .dipxml/XML is not supported. Export Gerber RS-274X / X2 and Excellon from DipTrace, then open those files.")
                if ext==".zip":
                    doc=parse_gerber_zip(path); display_name=Path(path).name
                else:
                    doc=parse_gerber_files([path]); display_name=Path(path).name
        except Exception as e:
            self.status_var.set("Load error")
            messagebox.showerror(APP_NAME,str(e)); return
        base_source_paths=[str(p) for p in source_paths]
        additional=[]; saved_profile={}
        try:
            store=json.loads(self._settings_store_path().read_text(encoding="utf-8"))
            saved_profile=store.get("boards",{}).get(settings_key,{})
            saved=saved_profile
            base_norm={os.path.normcase(os.path.abspath(str(p))) for p in source_paths}
            additional=[p for p in saved.get("additional_sources",[])
                        if Path(p).is_file() and os.path.normcase(os.path.abspath(str(p))) not in base_norm]
        except (OSError,ValueError,TypeError,AttributeError):
            additional=[]
        for extra in additional:
            try:
                doc=self._combine_board_documents(doc,parse_gerber_files([extra]))
                source_paths.append(extra)
            except Exception as exc:
                doc.warnings.append(f"Could not restore added Gerber file {extra}: {exc}")
        doc,removed_layers=self._restore_sheet_template_edits(doc,saved_profile)
        if force_new or (self.doc and self._active_sheet_page is not None):
            page=self._create_sheet_page(display_name,blank=True,activate=False)
        else:
            page=self._active_sheet_page or self._sheet_pages[0]
        page.update({"doc":doc,"settings_key":settings_key,
                     "source_paths":[str(p) for p in source_paths],
                     "base_source_paths":base_source_paths,
                     "removed_source_layers":sorted(removed_layers),"name":display_name,
                     "initialized":False,
                     "view":{"zoom":1.0,"pan_x":0.0,"pan_y":0.0,"measurements":[]}})
        if page is self._active_sheet_page:
            self._active_sheet_page=None
        self._activate_sheet_page(page,save_previous=True)

    def _settings_store_path(self):
        if os.name == "nt":
            base=Path(os.environ.get("APPDATA",str(Path.home()/"AppData"/"Roaming")))
        elif sys.platform == "darwin":
            base=Path.home()/"Library"/"Application Support"
        else:
            base=Path(os.environ.get("XDG_CONFIG_HOME",str(Path.home()/".config")))
        return base/"PCB_Print_Test_Modification"/"settings.json"

    def _read_settings_store(self):
        """Return the settings dict. Corrupt content is kept as settings.json.corrupt-<time>; a file that
        cannot be read at all raises OSError, so nothing is ever replaced by an empty store."""
        path=self._settings_store_path()
        try:
            store=json.loads(path.read_text(encoding="utf-8"))
            if isinstance(store,dict):
                if not isinstance(store.get("boards"),dict): store["boards"]={}
                return store
            raise ValueError("settings root is not an object")
        except FileNotFoundError:
            return {"boards":{}}
        except ValueError:
            # Corrupt content: keep it under a unique name. If that is impossible the OSError propagates,
            # so the caller aborts instead of overwriting the user's data with an empty store.
            path.replace(path.with_name(f"{path.name}.corrupt-{time.time_ns()}"))
            return {"boards":{}}

    def _write_settings_store(self,store):
        """Atomic write: temp file in the same folder, then replace."""
        path=self._settings_store_path()
        path.parent.mkdir(parents=True,exist_ok=True)
        tmp=path.with_suffix(path.suffix+".tmp")
        tmp.write_text(json.dumps(store,ensure_ascii=False,indent=2),encoding="utf-8")
        tmp.replace(path)
        return path

    @staticmethod
    def _raster_quality_multiplier(value):
        try:
            multiplier=float(str(value).replace("×","x").lower().replace("x",""))
        except (TypeError,ValueError):
            multiplier=3.0
        return multiplier if multiplier in (1.0,2.0,3.0,4.0,8.0) else 3.0

    def _factory_app_defaults(self):
        return {
            "paper":"A4", "orientation":"Portrait", "cols":"1", "rows":"1",
            "gap":"5", "margin":"5", "printer_name":"",
            "mirror_pair":True, "negative":False, "frame":True,
            "frame_width":"0.25", "frame_offset":"1.0", "crosses":True,
            "cross_size":"2.5", "cross_offset":"2.0", "cross_width":"0.10",
            "sync_pair":False, "drag_group":False,
            "grid_visible":False, "grid_spacing":"5", "grid_snap":False,
            "show_layer_tooltip":True, "show_zoom_controls":True,
            "raster_quality":"3×", "layer_copies_schema":2,
        }

    def _apply_app_defaults(self,data,redraw=True):
        use_saved_copies=int(data.get("layer_copies_schema",1))>=2
        scalar={"paper":self.paper_var,"orientation":self.orient_var,
                "gap":self.gap_var,"margin":self.margin_var,"frame_width":self.frame_width_var,
                "frame_offset":self.frame_offset_var,"cross_size":self.cross_size_var,
                "grid_spacing":self.grid_spacing_var,
                "cross_offset":self.cross_offset_var,"cross_width":self.cross_width_var}
        self._syncing_copy_vars=True
        try:
            for name,var in scalar.items():
                if name in data:
                    value=str(data[name])
                    if name=="orientation":
                        value={"\u041a\u043d\u0438\u0436\u043d\u0430\u044f":"Portrait",
                               "\u0410\u043b\u044c\u0431\u043e\u043c\u043d\u0430\u044f":"Landscape"}.get(value,value)
                    var.set(value)
            if use_saved_copies:
                try:
                    dc=max(1,min(30,int(data.get("cols","1"))))
                    dr=max(1,min(30,int(data.get("rows","1"))))
                except (TypeError,ValueError):
                    dc,dr=1,1
            else:
                dc,dr=1,1
            self.cols_var.set(str(dc))
            self.rows_var.set(str(dr))
            if getattr(self,"doc",None) and getattr(self,"layer_copies",None) is not None:
                active=self._active_key()
                for key in list(self.layer_copies):
                    val=(dc,dr) if (use_saved_copies and key==active) else (1,1)
                    self.layer_copies[key]=val
                    if key in self.layer_copy_vars:
                        self.layer_copy_vars[key][0].set(str(val[0]))
                        self.layer_copy_vars[key][1].set(str(val[1]))
        finally:
            self._syncing_copy_vars=False
        quality=self._raster_quality_multiplier(data.get("raster_quality", "3×"))
        if hasattr(self,"raster_quality_var"):
            self.raster_quality_var.set(f"{int(quality)}×")
        self._raster_scene_scale=quality
        boolean={"mirror_pair":self.mirror_pair_var,"negative":self.negative_var,
                 "frame":self.frame_var,"crosses":self.crosses_var,
                 "sync_pair":self.sync_pair_var,"drag_group":self.drag_group_var,
                 "grid_visible":self.grid_visible_var,"grid_snap":self.grid_snap_var,
                 "show_layer_tooltip":self.show_layer_tooltip_var,
                 "show_zoom_controls":self.show_zoom_controls_var}
        for name,var in boolean.items():
            if name in data: var.set(bool(data[name]))
        self._apply_zoom_controls_visibility()
        printer=data.get("printer_name","")
        self.printer_var.set(printer if printer in self.printer_names else "")
        self.fit_var.set(False)
        self.mirror_alt_var.set(False)
        self.mirror_bottom_var.set(True)
        if redraw and hasattr(self,"canvas"):
            self.redraw()

    def _load_app_defaults(self,redraw=True):
        # Reset before applying saved preferences: older settings files may
        # contain only UI preferences. Without a factory baseline, omitted
        # board options leaked from the previously active sheet into new sheets.
        self._apply_app_defaults(self._factory_app_defaults(),redraw=False)
        try:
            store=json.loads(self._settings_store_path().read_text(encoding="utf-8"))
            defaults=store.get("defaults")
            if isinstance(defaults,dict):
                self._apply_app_defaults(defaults,redraw=redraw)
                return True
        except (OSError,ValueError,TypeError):
            pass
        if redraw and hasattr(self,"canvas"):
            self.redraw()
        return False

    def _apply_zoom_controls_visibility(self):
        controls=getattr(self,"zoom_controls",None)
        variable=getattr(self,"show_zoom_controls_var",None)
        if controls is None or variable is None:
            return
        if variable.get():
            horizontal,vertical=getattr(self,"_preview_scrollbar_state",(False,False))
            h_extra=self.preview_hscroll.winfo_reqheight() if horizontal and hasattr(self,"preview_hscroll") else 0
            v_extra=self.preview_vscroll.winfo_reqwidth() if vertical and hasattr(self,"preview_vscroll") else 0
            controls.place(relx=1.0,rely=1.0,x=-(12+v_extra),y=-(12+h_extra),anchor="se")
            controls.lift()
        else:
            controls.place_forget()

    def _ui_preferences_changed(self):
        if not self.show_layer_tooltip_var.get():
            self._hide_preview_tooltip()
        self._apply_zoom_controls_visibility()
        try:
            store=self._read_settings_store()
            defaults=store.get("defaults")
            if not isinstance(defaults,dict): defaults={}
            defaults["show_layer_tooltip"]=bool(self.show_layer_tooltip_var.get())
            defaults["show_zoom_controls"]=bool(self.show_zoom_controls_var.get())
            defaults["raster_quality"]=self.raster_quality_var.get()
            store["defaults"]=defaults
            self._write_settings_store(store)
        except Exception as exc:
            self.status_var.set(f"Could not save interface preferences: {exc}")

    def _layer_tooltip_setting_changed(self):
        # Backwards-compatible alias used by old settings profiles and tests.
        self._ui_preferences_changed()

    def _raster_quality_changed(self,event=None):
        multiplier=self._raster_quality_multiplier(self.raster_quality_var.get())
        self.raster_quality_var.set(f"{int(multiplier)}×")
        self._raster_scene_scale=multiplier
        self._ui_preferences_changed()
        if getattr(self,"doc",None):
            if getattr(self,"_raster_mode",None)=="scene":
                self._schedule_vector_restore(80)
            elif not getattr(self,"_raster_mode",None):
                self._schedule_raster_scene_cache()
        return "break"

    def _save_app_defaults(self):
        data={
            "paper":self.paper_var.get(), "orientation":self.orient_var.get(),
            "cols":self.cols_var.get(), "rows":self.rows_var.get(),
            "gap":self.gap_var.get(), "margin":self.margin_var.get(),
            "printer_name":self.printer_var.get(),
            "mirror_pair":bool(self.mirror_pair_var.get()),
            "negative":bool(getattr(getattr(self,"doc",None),"_negative_default",self.negative_var.get())), "frame":bool(self.frame_var.get()),
            "frame_width":self.frame_width_var.get(), "frame_offset":self.frame_offset_var.get(),
            "crosses":bool(self.crosses_var.get()), "cross_size":self.cross_size_var.get(),
            "cross_offset":self.cross_offset_var.get(), "cross_width":self.cross_width_var.get(),
            "sync_pair":bool(self.sync_pair_var.get()), "drag_group":bool(self.drag_group_var.get()),
            "grid_visible":bool(self.grid_visible_var.get()),
            "grid_spacing":self.grid_spacing_var.get(),
            "grid_snap":bool(self.grid_snap_var.get()),
            "show_layer_tooltip":bool(self.show_layer_tooltip_var.get()),
            "show_zoom_controls":bool(self.show_zoom_controls_var.get()),
            "raster_quality":self.raster_quality_var.get(),
            "layer_copies_schema":2,
        }
        try:
            store=self._read_settings_store()
            store["defaults"]=data
            path=self._write_settings_store(store)
            self.status_var.set(f"Application defaults saved: {path}")
            return True
        except Exception as e:
            messagebox.showerror(APP_NAME,f"Could not save application settings:\n{e}")
            return False

    def _reset_app_defaults(self):
        if not messagebox.askyesno(APP_NAME,
                "Delete saved application defaults and restore factory values?\n\n"
                "The open board profile will not be deleted."):
            return False
        try:
            store=self._read_settings_store()
            store.pop("defaults",None)
            self._write_settings_store(store)
            self.show_layer_tooltip_var.set(True)
            self.show_zoom_controls_var.set(True)
            self.raster_quality_var.set("3×")
            self._raster_scene_scale=3.0
            self._raster_scene_cache_scale=3.0
            self._hide_preview_tooltip()
            self._apply_zoom_controls_visibility()
            if not getattr(self,"_board_settings_loaded",False):
                self._apply_app_defaults(self._factory_app_defaults())
            if getattr(self,"doc",None) and hasattr(self,"canvas"):
                if getattr(self,"_raster_mode",None)=="scene":
                    self._schedule_vector_restore(80)
                elif not getattr(self,"_raster_mode",None):
                    self._schedule_raster_scene_cache()
            self.status_var.set("Application defaults reset. The current board profile was not changed.")
            return True
        except Exception as e:
            messagebox.showerror(APP_NAME,f"Could not reset application settings:\n{e}")
            return False

    def _serialized_custom_templates(self):
        if not getattr(self,"doc",None): return []
        result=[]
        for key,label in self.doc.layer_labels.items():
            if not key.startswith("template:"): continue
            primitives=[]
            for primitive in getattr(self.doc,"primitives",[]):
                if primitive.key!=key: continue
                primitives.append({"kind":primitive.kind,"pts":[list(point) for point in primitive.pts],
                    "width":primitive.width,"fill":primitive.fill,"hole_d":primitive.hole_d,
                    "polarity":primitive.polarity})
            result.append({"key":key,"label":label,"bounds":list(layer_board_bounds(self.doc,key)),
                           "primitives":primitives})
        return result

    def _collect_board_settings(self):
        return {
            "schema_version":9,
            "placement_slots":[{"key":key,"row":r,"col":c,"paired":paired,"x":xy[0],"y":xy[1]}
                for (key,r,c,paired),xy in getattr(self.doc,"_placement_slots",{}).items()],
            "placement_slot_geometry":list(getattr(self.doc,"_placement_slot_geometry",())) if getattr(self.doc,"_placement_slot_geometry",None) else None,
            "paper":self.paper_var.get(), "orientation":self.orient_var.get(),
            "cols":self.cols_var.get(), "rows":self.rows_var.get(),
            "layer_copies":{k:[int(v[0]),int(v[1])] for k,v in getattr(self,"layer_copies",{}).items()},
            "gap":self.gap_var.get(), "margin":self.margin_var.get(),
            "fit":False, "mirror_alt":bool(self.mirror_alt_var.get()), "mirror_bottom":True,
            "printer_name":self.printer_var.get(),
            "sheet_print":bool(self.sheet_print_var.get()),
            "additional_sources":[p for p in getattr(self,"_active_source_paths",[])
                                  if p not in getattr(self,"_base_source_paths",[])],
            "custom_templates":self._serialized_custom_templates(),
            "removed_source_layers":sorted(getattr(self,"_removed_source_layers",set())),
            "mirror_pair":bool(self.mirror_pair_var.get()),
            "independent_grid_copies":bool(getattr(self,"independent_copies_var",None) and self.independent_copies_var.get()),
            "grid_copy_transforms":[
                {"key":k[0],"row":k[1],"col":k[2],"paired":bool(k[3]) if len(k)>3 else False,
                 "dx":tr.dx,"dy":tr.dy,"angle":tr.angle_deg}
                for k,tr in getattr(self.doc,"_grid_copy_transforms",{}).items()],
            "active_grid_copy":list(getattr(self.doc,"_active_grid_copy",(0,0))),
            "negative":bool(getattr(self.doc,"_negative_default",self.negative_var.get())),
            "negative_layers":dict(getattr(self.doc,"_negative_layers",{})),
            "negative_copies":[{"key":k,"row":r,"col":c,"paired":p,"negative":v}
                for (k,r,c,p),v in getattr(self.doc,"_negative_copies",{}).items()],
            "negative_scope":self.negative_scope_var.get(),
            "frame":bool(self.frame_var.get()),
            "frame_width":self.frame_width_var.get(), "frame_offset":self.frame_offset_var.get(),
            "crosses":bool(self.crosses_var.get()), "cross_size":self.cross_size_var.get(),
            "cross_offset":self.cross_offset_var.get(), "cross_width":self.cross_width_var.get(),
            "sync_pair":bool(self.sync_pair_var.get()), "drag_group":bool(self.drag_group_var.get()),
            "grid_visible":bool(self.grid_visible_var.get()),
            "grid_spacing":self.grid_spacing_var.get(),
            "grid_snap":bool(self.grid_snap_var.get()),
            "selected_layers":sorted(self._selected()),
            "print_layers":sorted(self._print_selected()),
            "mirror_layers":sorted(getattr(self,"mirrored_layers",set())),
            "active_key":self._active_key(),
            "active_mirror_copy":bool(self.active_mirror_copy_var.get()),
            "transforms":{k:{"dx":v.dx,"dy":v.dy,"angle":v.angle_deg}
                          for k,v in self.layer_transforms.items()},
            "mirror_transforms":{k:{"dx":v.dx,"dy":v.dy,"angle":v.angle_deg}
                                 for k,v in self.mirror_transforms.items()},
        }

    def save_board_settings(self, silent=False):
        if not self.doc or not getattr(self,"settings_key",None):
            if not silent: messagebox.showinfo(APP_NAME,"Open a board or Gerber set first.")
            return False
        try:
            store=self._read_settings_store()
            store["boards"][self.settings_key]=self._collect_board_settings()
            path=self._write_settings_store(store)
            if not silent: self.status_var.set(f"Board settings saved: {path}")
            return True
        except Exception as e:
            if not silent: messagebox.showerror(APP_NAME,f"Could not save board settings:\n{e}")
            return False

    def _load_board_settings(self,redraw=True):
        if not getattr(self,"settings_key",None): return False
        try:
            path=self._settings_store_path()
            store=json.loads(path.read_text(encoding="utf-8"))
            data=store.get("boards",{}).get(self.settings_key)
            if not isinstance(data,dict): return False
            self._syncing_copy_vars=True
            try:
                scalar={"paper":self.paper_var,"orientation":self.orient_var,
                        "cols":self.cols_var,"rows":self.rows_var,"gap":self.gap_var,
                        "margin":self.margin_var,"frame_width":self.frame_width_var,
                        "frame_offset":self.frame_offset_var,"cross_size":self.cross_size_var,
                        "grid_spacing":self.grid_spacing_var,
                        "cross_offset":self.cross_offset_var,"cross_width":self.cross_width_var}
                for name,var in scalar.items():
                    if name in data:
                        value=str(data[name])
                        if name=="orientation":
                            value={"\u041a\u043d\u0438\u0436\u043d\u0430\u044f":"Portrait",
                                   "\u0410\u043b\u044c\u0431\u043e\u043c\u043d\u0430\u044f":"Landscape"}.get(value,value)
                        var.set(value)
                if "printer_name" in data:
                    printer=data.get("printer_name","")
                    self.printer_var.set(printer if printer in self.printer_names else "")
                self.sheet_print_var.set(bool(data.get("sheet_print",True)))
                self._removed_source_layers=set(data.get("removed_source_layers",[]))
                boolean={"mirror_pair":self.mirror_pair_var,
                         "negative":self.negative_var,"frame":self.frame_var,
                         "crosses":self.crosses_var,"sync_pair":self.sync_pair_var,
                         "drag_group":self.drag_group_var,"grid_visible":self.grid_visible_var,
                         "grid_snap":self.grid_snap_var}
                for name,var in boolean.items():
                    if name in data and (name!="mirror_pair" or self.gerber_mode): var.set(bool(data[name]))
                # Printing stays physically 1:1; bottom artwork is always mirrored for film output.
                self.fit_var.set(False)
                self.mirror_alt_var.set(bool(data.get("mirror_alt",False)))
                self.mirror_bottom_var.set(True)
                if int(data.get("schema_version",1))<2:
                    self.sync_pair_var.set(False)
                selected=set(data.get("selected_layers",[]))
                for key,var in self.vars.items(): var.set(key in selected)
                print_selected=set(data.get("print_layers",data.get("selected_layers",[])))
                for key,var in self.print_vars.items(): var.set(key in print_selected)
                self.mirrored_layers=set(data.get("mirror_layers",[])).intersection(self.doc.layer_labels)
                for key,var in self.layer_mirror_vars.items(): var.set(key in self.mirrored_layers)
                active=data.get("active_key")
                if active not in self.doc.layer_labels: active=next(iter(self.doc.layer_labels),None)
                display=next((d for d,k in self._layer_display_to_key.items() if k==active),None)
                if display: self.active_layer_var.set(display)
                restored_copies={k:(1,1) for k in self.doc.layer_labels}
                raw_copies=data.get("layer_copies")
                if isinstance(raw_copies,dict):
                    for key,pair in raw_copies.items():
                        if key in restored_copies and isinstance(pair,(list,tuple)) and len(pair)>=2:
                            try:
                                restored_copies[key]=(max(1,min(30,int(pair[0]))),max(1,min(30,int(pair[1]))))
                            except (TypeError,ValueError):
                                pass
                elif not bool(data.get("mirror_pair",True)) and len(selected)==1:
                    only_key=next(iter(selected))
                    if only_key in restored_copies:
                        try:
                            restored_copies[only_key]=(
                                max(1,min(30,int(data.get("cols",1)))),
                                max(1,min(30,int(data.get("rows",1))))
                            )
                        except (TypeError,ValueError):
                            pass
                self._restore_layer_copies(restored_copies)
            finally:
                self._syncing_copy_vars=False
            transforms={k:LayerTransform() for k in self.doc.layer_labels}
            for key,value in data.get("transforms",{}).items():
                if key in transforms and isinstance(value,dict):
                    transforms[key]=LayerTransform(float(value.get("dx",0)),float(value.get("dy",0)),float(value.get("angle",0)))
            self.layer_transforms=transforms
            mirror_transforms={}
            for key,value in data.get("mirror_transforms",{}).items():
                if key in self.doc.layer_labels and isinstance(value,dict):
                    mirror_transforms[key]=LayerTransform(float(value.get("dx",0)),
                        float(value.get("dy",0)),float(value.get("angle",0)))
            self.mirror_transforms=mirror_transforms
            self.active_mirror_copy_var.set(bool(data.get("active_mirror_copy",False)))
            if hasattr(self,"independent_copies_var"):
                self.independent_copies_var.set(bool(data.get("independent_grid_copies",False)))
            copies={}
            for item in data.get("grid_copy_transforms",[]):
                try:
                    key=item["key"]; row=int(item["row"]); col=int(item["col"])
                    paired=bool(item.get("paired",False))
                    dx=float(item["dx"]);dy=float(item["dy"]);angle=float(item["angle"])
                    if key in self.doc.layer_labels and 0<=row<30 and 0<=col<30 and all(math.isfinite(v) for v in (dx,dy,angle)):
                        copies[(key,row,col,paired)]=LayerTransform(dx,dy,angle)
                except (KeyError,ValueError,TypeError):
                    continue
            self.doc._grid_copy_transforms=copies
            self.doc._negative_default=bool(data.get("negative",False))
            nl=data.get("negative_layers",{})
            self.doc._negative_layers={k:bool(v) for k,v in nl.items() if k in self.doc.layer_labels} if isinstance(nl,dict) else {}
            nc={}
            for item in data.get("negative_copies",[]):
                try:
                    k=item["key"]; r=int(item["row"]); c=int(item["col"])
                    if k in self.doc.layer_labels and 0<=r<30 and 0<=c<30:
                        nc[(k,r,c,bool(item.get("paired",False)))]=bool(item["negative"])
                except (KeyError,TypeError,ValueError): continue
            self.doc._negative_copies=nc
            scope=data.get("negative_scope","All films")
            self.doc._negative_scope=scope if scope in ("All films","Selected layer","Selected copy") else "All films"
            active=data.get("active_grid_copy",[0,0])
            try:
                row,col=int(active[0]),int(active[1])
                self.doc._active_grid_copy=(row,col) if 0<=row<30 and 0<=col<30 else (0,0)
            except (TypeError,ValueError,IndexError):
                self.doc._active_grid_copy=(0,0)
            slots={}
            for item in data.get("placement_slots",[]):
                try:
                    key=item["key"]; row=int(item["row"]); col=int(item["col"])
                    x=float(item["x"]); y=float(item["y"])
                    if key in self.doc.layer_labels and 0<=row<30 and 0<=col<30 and math.isfinite(x) and math.isfinite(y):
                        slots[(key,row,col,bool(item["paired"]))]=(x,y)
                except (KeyError,TypeError,ValueError):
                    continue
            self.doc._placement_slots=slots
            geom=data.get("placement_slot_geometry")
            self.doc._placement_slot_geometry=tuple(geom) if isinstance(geom,list) and len(geom)==4 else None
            self._active_layer_changed(redraw=redraw)
            return True
        except FileNotFoundError:
            return False
        except Exception as e:
            self.status_var.set(f"Could not restore settings: {e}")
            return False

    def copy_active_template(self):
        key=self._active_key()
        if not self.doc or not key:
            self.status_var.set("Select a template on the sheet before copying.")
            return False
        cell=self._active_grid_cell()
        bottom=bool(self.mirror_bottom_var.get() and is_bottom_layer(key))
        manual=bool(key in self.mirrored_layers)
        paired=bool(self.active_mirror_copy_var.get() and self.mirror_pair_var.get())
        alternate=bool(cell is not None and self.mirror_alt_var.get() and not self.mirror_pair_var.get() and cell[1]%2)
        effective_mirror=bool(manual) ^ bool(paired) ^ bool(alternate) ^ bool(bottom)
        self._template_clipboard={
            "label":self.doc.layer_labels.get(key,key),
            "primitives":[replace(p,pts=list(p.pts)) for p in self.doc.primitives if p.key==key],
            "bounds":layer_board_bounds(self.doc,key),
            "transform":self._manual_transform(key,paired,cell),
            # Preserve the effective orientation, including automatic Bottom
            # reflection: the copied template key itself has no Bottom role.
            "mirrored":effective_mirror,
            "paired":paired,
            "print":self.print_vars[key].get() if key in self.print_vars else True,
            "negative":self._negative_for(key,*(cell or (0,0)),paired),
            "copies":self._layer_copies(key),
            # Warnings are project-wide, so keep them conservatively on any copy.
            "warnings":list(self.doc.warnings),
        }
        self.status_var.set(f"Copied template: {self._template_clipboard['label']}")
        return True

    def cut_active_template(self):
        if self._active_grid_cell() is not None:
            self.status_var.set("Individual grid copies cannot be cut or deleted; change the copy count or disable independent mode to remove the whole layer.")
            return False
        key=self._active_key()
        if not self.copy_active_template(): return False
        return self._remove_template(key)

    def delete_active_template(self):
        if self._active_grid_cell() is not None:
            self.status_var.set("Individual grid copies cannot be cut or deleted; change the copy count or disable independent mode to remove the whole layer.")
            return False
        key=self._active_key()
        if not self.doc or not key: return False
        label=self.doc.layer_labels.get(key,key)
        if not messagebox.askyesno(APP_NAME,f"Remove template «{label}» from this sheet?\n\nThis cannot be undone."):
            return False
        return self._remove_template(key)

    def _remove_template(self,key):
        if not self.doc or key not in self.doc.layer_labels: return False
        label=self.doc.layer_labels.pop(key)
        selected=self._selected(); selected.discard(key)
        print_selected=self._print_selected(); print_selected.discard(key)
        old_transforms=dict(self.layer_transforms); old_mirrored=set(self.mirrored_layers)
        old_mirror_transforms=dict(self.mirror_transforms)
        old_copies=dict(self.layer_copies)
        old_copies.pop(key,None)
        self.doc.layer_counts.pop(key,None)
        getattr(self.doc,"_negative_layers",{}).pop(key,None)
        self.doc._negative_copies={k:v for k,v in getattr(self.doc,"_negative_copies",{}).items() if k[0]!=key}
        getattr(self.doc,"layer_bounds",{}).pop(key,None)
        self.doc.primitives=[p for p in self.doc.primitives if p.key!=key]
        self.doc.default_on.discard(key)
        if not key.startswith("template:"):
            self._removed_source_layers.add(key)
        self.layer_transforms.pop(key,None); self.mirror_transforms.pop(key,None)
        self.layer_copies.pop(key,None); self.layer_copy_vars.pop(key,None)
        if getattr(self.doc,"_grid_copy_transforms",None):
            self.doc._grid_copy_transforms={k:v for k,v in self.doc._grid_copy_transforms.items() if k[0]!=key}
        self.mirrored_layers.discard(key)
        if getattr(self.doc,"_placement_slots",None):
            self.doc._placement_slots={k:v for k,v in self.doc._placement_slots.items() if k[0]!=key}
        self._preview_primitives_by_layer=_index_preview_primitives(self.doc)
        self._rebuild_layers(redraw=False)
        for layer,var in self.vars.items(): var.set(layer in selected)
        for layer,var in self.print_vars.items(): var.set(layer in print_selected)
        self.layer_transforms.update({k:v for k,v in old_transforms.items() if k in self.doc.layer_labels})
        self.mirror_transforms={k:v for k,v in old_mirror_transforms.items() if k in self.doc.layer_labels}
        self.mirrored_layers=old_mirrored.intersection(self.doc.layer_labels)
        for layer,var in self.layer_mirror_vars.items(): var.set(layer in self.mirrored_layers)
        self._restore_layer_copies(old_copies)
        self._active_sheet_page["doc"]=self.doc
        self.redraw(); self.save_board_settings(silent=True)
        self.status_var.set(f"Removed template: {label}")
        return True

    def paste_template(self,event=None):
        clip=getattr(self,"_template_clipboard",None)
        if not self.doc or not clip or not clip.get("primitives"):
            self.status_var.set("Copy or cut a template first, then choose a sheet and paste.")
            return False
        base="template:"+re.sub(r"[^A-Za-z0-9_-]+","_",clip["label"]).strip("_")
        key=base; serial=2
        while key in self.doc.layer_labels:
            key=f"{base}_{serial}"; serial+=1
        old_bounds=clip["bounds"]
        source_center=((old_bounds[0]+old_bounds[2])/2,(old_bounds[1]+old_bounds[3])/2)
        virtual_sheet=self.doc.source_format=="Virtual sheet"
        target_bounds=self.doc.board_bounds
        target_center=((target_bounds[0]+target_bounds[2])/2,(target_bounds[1]+target_bounds[3])/2)
        # Keep a virtual sheet's physical paper bounds (A4/A3 etc.). Shrinking
        # them to the copied board bounds hides the page and can make a negative
        # mask occupy the entire preview.
        dx=target_center[0]-source_center[0]; dy=target_center[1]-source_center[1]
        old_selected=self._selected(); old_print=self._print_selected()
        old_transforms=dict(self.layer_transforms); old_mirrored=set(self.mirrored_layers)
        old_mirror_transforms=dict(self.mirror_transforms)
        old_copies=dict(self.layer_copies)
        # Circle pts are [(center_x, center_y), (radius, 0)]: the second
        # tuple is a radius descriptor, not a point in board coordinates.
        # Translating it made flashes enormous in both preview and vector output.
        def translated_points(primitive):
            if primitive.kind == "circle" and primitive.pts:
                x,y=primitive.pts[0]
                return [(x+dx,y+dy), *primitive.pts[1:]]
            return [(x+dx,y+dy) for x,y in primitive.pts]
        cloned=[replace(p,key=key,pts=translated_points(p)) for p in clip["primitives"]]
        self.doc.primitives.extend(cloned)
        for warning in clip.get("warnings",[]):
            if warning not in self.doc.warnings:
                self.doc.warnings.append(warning)
        if hasattr(self,"import_warnings_var"):
            self.import_warnings_var.set(f"Import warnings: {len(self.doc.warnings)}. Review before output." if self.doc.warnings else "")
        if not hasattr(self.doc,"layer_bounds") or self.doc.layer_bounds is None:
            self.doc.layer_bounds={}
        self.doc.layer_bounds[key]=(old_bounds[0]+dx,old_bounds[1]+dy,
                                    old_bounds[2]+dx,old_bounds[3]+dy)
        label=clip['label']
        self.doc.layer_labels[key]=label if label.endswith(" (copy)") else f"{label} (copy)"
        self.doc.layer_counts[key]=len(cloned)
        self.doc.default_on.add(key)
        self._preview_primitives_by_layer=_index_preview_primitives(self.doc)
        self._rebuild_layers(redraw=False)
        for layer,var in self.vars.items(): var.set(layer==key or layer in old_selected)
        for layer,var in self.print_vars.items(): var.set(layer==key or layer in old_print)
        self.layer_transforms.update({k:v for k,v in old_transforms.items() if k in self.doc.layer_labels})
        # The pair copy applies its angle before the reflection, a mirrored template after it: the same
        # visible rotation needs the opposite sign (reflect∘R(θ) = R(-θ)∘reflect).
        pasted_angle=-clip["transform"].angle_deg if clip.get("paired") else clip["transform"].angle_deg
        self.layer_transforms[key]=LayerTransform(angle_deg=pasted_angle)
        if "negative" in clip:
            self.doc._negative_layers=getattr(self.doc,"_negative_layers",{})
            self.doc._negative_layers[key]=bool(clip["negative"])
        self.mirror_transforms={k:v for k,v in old_mirror_transforms.items() if k in self.doc.layer_labels}
        self.mirrored_layers=old_mirrored.intersection(self.doc.layer_labels)
        if clip.get("mirrored"): self.mirrored_layers.add(key)
        self.layer_mirror_vars[key].set(key in self.mirrored_layers)
        self.print_vars[key].set(bool(clip.get("print",True)))
        old_copies[key]=tuple(clip.get("copies",(1,1)))
        self._restore_layer_copies(old_copies)
        display=next((d for d,k0 in self._layer_display_to_key.items() if k0==key),None)
        if display: self.active_layer_var.set(display)
        self._active_layer_changed()
        event_canvas=(event is not None and getattr(event,"widget",None) is self.canvas and
                      hasattr(event,"x") and hasattr(event,"y"))
        last_pointer=(getattr(self,"_last_canvas_pointer",None)
                      if getattr(self,"_last_canvas_pointer_page",None) is
                         getattr(self,"_active_sheet_page",None) else None)
        position=((event.x,event.y) if event_canvas else last_pointer)
        if position is not None and self.preview_scale_mm>1e-9:
            center=next(((sum(x for x,y in poly)/len(poly),sum(y for x,y in poly)/len(poly))
                         for poly,k0,paired in self._preview_hit_regions if k0==key),None)
            if center:
                tr=self.layer_transforms.get(key,LayerTransform())
                paste_dx=(position[0]-center[0])/self.preview_scale_mm
                paste_dy=-(position[1]-center[1])/self.preview_scale_mm
                if virtual_sheet:
                    try: paste_margin=max(0.0,float(self.margin_var.get().replace(",",".")))
                    except (AttributeError,TypeError,ValueError): paste_margin=0.0
                    # Clamp the actual transformed polygon in sheet coordinates,
                    # including the allocated tile offset and rotation.
                    view=self._view_geometry
                    polygon=next((poly for poly,k0,paired in self._preview_hit_regions
                                  if k0==key and not paired),None)
                    if view and polygon:
                        xs=[(x-view["page_x"])/view["pxmm"] for x,y in polygon]
                        ys=[view["ph"]-(y-view["page_y"])/view["pxmm"] for x,y in polygon]
                        fw,fo,cs,co,cw=self._photo_settings()
                        fe,ce=_tile_annotation_extents(self.frame_var.get(),fw,fo,
                                                       self.crosses_var.get(),cs,co,cw)
                        pad=max(fe,ce if self.crosses_var.get() else 0.0)
                        lo_x=paste_margin-(min(xs)-pad);hi_x=view["pw"]-paste_margin-(max(xs)+pad)
                        lo_y=paste_margin-(min(ys)-pad);hi_y=view["ph"]-paste_margin-(max(ys)+pad)
                        if lo_x<=hi_x: paste_dx=max(lo_x,min(hi_x,paste_dx))
                        if lo_y<=hi_y: paste_dy=max(lo_y,min(hi_y,paste_dy))
                self.layer_transforms[key]=LayerTransform(
                    tr.dx+paste_dx,tr.dy+paste_dy,tr.angle_deg)
                self.redraw()
        self.save_board_settings(silent=True)
        self.status_var.set(f"Pasted template: {self.doc.layer_labels[key]}")
        return True

    def _mirror_active_template(self):
        key=self._active_key()
        if not key: return False
        self.layer_mirror_vars[key].set(not self.layer_mirror_vars[key].get())
        self._toggle_layer_mirror(key)
        return True

    def _copy_template_event(self,event=None):
        self.copy_active_template(); return "break"

    def _cut_template_event(self,event=None):
        self.cut_active_template(); return "break"

    def _paste_template_event(self,event=None):
        self.paste_template(event); return "break"

    def _delete_template_event(self,event=None):
        self.delete_active_template(); return "break"

    def _on_close(self):
        self.save_board_settings(silent=True)
        self.root.destroy()

    def _rebuild_layers(self,redraw=True):
        for w in self.layer_inner.winfo_children(): w.destroy()
        self.vars={}
        self.print_vars={}
        self.layer_mirror_vars={}
        self.layer_copy_vars={}
        self.layer_copies={k:(1,1) for k in self.doc.layer_labels}
        self.mirrored_layers=set()
        self._layer_display_to_key={}
        self.layer_transforms={k:LayerTransform() for k in self.doc.layer_labels}
        self.mirror_transforms={}
        self.active_mirror_copy_var.set(False)
        default_on=self.doc.default_on or {"gerber:profile"}
        self.gerber_mode=True
        if hasattr(self,"mirror_pair_chk"):
            self.mirror_pair_chk.state(["!disabled"])
        self.layers_frame.configure(text="Gerber films on sheet")
        self.layers_hint.configure(text="Tick a layer to show it. Copies sets columns × rows, Print includes it in the output, Mirror flips its template. The round button picks the layer edited in «Selected layer» below.")
        self.drag_group_chk.state(["!disabled"])
        labels_seen=set(); display_values=[]
        inner=self.layer_inner
        inner.grid_columnconfigure(1,weight=1)
        for txt,col,span,tip in (("Edit",0,1,"Pick the layer edited in the «Selected layer» panel below."),
                                 ("Layer",1,1,"Tick to show the layer in the preview. The number is the count of drawn objects."),
                                 ("Copies",2,3,"Copies across × down for this layer."),
                                 ("Print",5,1,"Include the layer in print/export independently of preview visibility."),
                                 ("Mirror",6,1,"Mirror this layer's template (applies to every copy; no extra pair is added).")):
            lbl=ttk.Label(inner,text=txt,foreground="#555",font=("TkDefaultFont",8))
            lbl.grid(row=0,column=col,columnspan=span,sticky="w" if col==1 else "",padx=(6,0) if col==1 else 0)
            _Tooltip(lbl,tip)
        ttk.Separator(inner,orient="horizontal").grid(row=1,column=0,columnspan=7,sticky="ew",pady=(1,2))
        initial_on=set(default_on)
        art=[k for k in initial_on if k not in {"gerber:profile","gerber:drill_pth","gerber:drill_npth"}]
        initial_on=set(art or initial_on)
        for key,label in self.doc.layer_labels.items():
            on=(key in initial_on)
            v=tk.BooleanVar(value=on); self.vars[key]=v
            display=label if label not in labels_seen else f"{label} ({key})"
            labels_seen.add(label)
            self._layer_display_to_key[display]=key
            display_values.append(display)
            text=f"{label}  ({self.doc.layer_counts.get(key,0)})"
            gr=1+len(display_values)
            ttk.Radiobutton(inner,variable=self.active_layer_var,value=display,
                            command=self._target_layer_changed).grid(row=gr,column=0,padx=(0,2))
            ttk.Checkbutton(inner,text=text,variable=v,
                            command=self._selection_changed).grid(row=gr,column=1,sticky="w")
            col_v=tk.StringVar(value="1"); row_v=tk.StringVar(value="1")
            self.layer_copy_vars[key]=(col_v,row_v)
            col_e=ttk.Entry(inner,textvariable=col_v,width=3,justify="center")
            col_e.grid(row=gr,column=2,padx=(2,0))
            ttk.Label(inner,text="×").grid(row=gr,column=3,padx=1)
            row_e=ttk.Entry(inner,textvariable=row_v,width=3,justify="center")
            row_e.grid(row=gr,column=4,padx=(0,6))
            for ew in (col_e,row_e):
                ew.bind("<FocusOut>",lambda _e,k=key:self._normalize_layer_copy_inputs(k),add="+")
                ew.bind("<Return>",lambda _e,k=key:self._normalize_layer_copy_inputs(k),add="+")
            col_v.trace_add("write",lambda *_args,k=key:self._layer_copy_var_changed(k))
            row_v.trace_add("write",lambda *_args,k=key:self._layer_copy_var_changed(k))
            pv=tk.BooleanVar(value=on); self.print_vars[key]=pv
            ttk.Checkbutton(inner,variable=pv,command=self._print_selection_changed).grid(row=gr,column=5,padx=4)
            mv=tk.BooleanVar(value=key in self.mirrored_layers); self.layer_mirror_vars[key]=mv
            ttk.Checkbutton(inner,variable=mv,command=lambda k=key:self._toggle_layer_mirror(k)).grid(row=gr,column=6,padx=4)
        if hasattr(self,"transform_layer_combo"):
            self.transform_layer_combo.configure(values=display_values)
        if display_values:
            preferred = next((d for d,k in self._layer_display_to_key.items() if k=="gerber:copper_top"), None)
            if preferred is None:
                preferred = next((d for d,k in self._layer_display_to_key.items() if k in default_on), display_values[0])
            self.active_layer_var.set(preferred)
            if preferred in self._layer_display_to_key:
                self.vars[self._layer_display_to_key[preferred]].set(True)
            self._active_layer_changed(redraw=redraw)

    def _target_layer_changed(self,event=None):
        key=self._active_key()
        if key and not self.vars[key].get():
            self.vars[key].set(True)
        self._active_layer_changed()

    def _active_key(self):
        return self._layer_display_to_key.get(self.active_layer_var.get())

    def _layer_copies(self,key):
        if not key:
            return 1,1
        raw=getattr(self,"layer_copies",{}).get(key,(1,1))
        try:
            return max(1,min(30,int(raw[0]))),max(1,min(30,int(raw[1])))
        except (TypeError,ValueError,IndexError):
            return 1,1

    def _restore_layer_copies(self,copies_map):
        if not getattr(self,"doc",None):
            return
        prev=getattr(self,"_syncing_copy_vars",False)
        self._syncing_copy_vars=True
        try:
            for key in self.doc.layer_labels:
                pair=copies_map.get(key,(1,1))
                try:
                    c=max(1,min(30,int(pair[0]))); r=max(1,min(30,int(pair[1])))
                except (TypeError,ValueError,IndexError):
                    c,r=1,1
                self.layer_copies[key]=(c,r)
                if key in self.layer_copy_vars:
                    self.layer_copy_vars[key][0].set(str(c))
                    self.layer_copy_vars[key][1].set(str(r))
            self._sync_active_copy_fields()
        finally:
            self._syncing_copy_vars=prev

    def _sync_active_copy_fields(self):
        key=self._active_key()
        if not key or not hasattr(self,"cols_var") or not hasattr(self,"rows_var"):
            return
        c,r=self._layer_copies(key)
        prev=getattr(self,"_syncing_copy_vars",False)
        self._syncing_copy_vars=True
        try:
            self.cols_var.set(str(c))
            self.rows_var.set(str(r))
        finally:
            self._syncing_copy_vars=prev

    def _prune_layer_slots(self,key,cols_k,rows_k):
        """Drop only out-of-range cell slots for one layer; keep all existing placements intact."""
        if not getattr(self,"doc",None):
            return
        slots=getattr(self.doc,"_placement_slots",None)
        if isinstance(slots,dict) and slots:
            self.doc._placement_slots={
                ident:xy for ident,xy in slots.items()
                if ident[0]!=key or (ident[1]<rows_k and ident[2]<cols_k)
            }

    def _normalize_layer_copy_inputs(self,key,*_):
        if getattr(self,"_syncing_copy_vars",False) or key not in getattr(self,"layer_copy_vars",{}):
            return
        c,r=self._layer_copies(key)
        col_v,row_v=self.layer_copy_vars[key]
        prev=getattr(self,"_syncing_copy_vars",False)
        self._syncing_copy_vars=True
        try:
            col_v.set(str(c))
            row_v.set(str(r))
            if key==self._active_key():
                self.cols_var.set(str(c))
                self.rows_var.set(str(r))
        finally:
            self._syncing_copy_vars=prev

    def _normalize_active_copy_inputs(self,*_):
        key=self._active_key()
        if key:
            self._normalize_layer_copy_inputs(key)

    def _layer_copy_var_changed(self,key,*_):
        if getattr(self,"_syncing_copy_vars",False) or key not in getattr(self,"layer_copy_vars",{}):
            return
        col_v,row_v=self.layer_copy_vars[key]
        try:
            c=max(1,min(30,int(col_v.get().strip())))
            r=max(1,min(30,int(row_v.get().strip())))
        except (AttributeError,TypeError,ValueError):
            return
        if self.layer_copies.get(key)==(c,r):
            return
        self.layer_copies[key]=(c,r)
        self._prune_layer_slots(key,c,r)
        if key==self._active_key():
            prev=getattr(self,"_syncing_copy_vars",False)
            self._syncing_copy_vars=True
            try:
                self.cols_var.set(str(c))
                self.rows_var.set(str(r))
            finally:
                self._syncing_copy_vars=prev
        if hasattr(self,"canvas") and not getattr(self,"_sheet_switching",False):
            self.redraw()

    def _sheet_copy_var_changed(self,*_):
        if getattr(self,"_syncing_copy_vars",False) or not getattr(self,"doc",None):
            return
        try:
            c=max(1,min(30,int(self.cols_var.get().strip())))
            r=max(1,min(30,int(self.rows_var.get().strip())))
        except (AttributeError,TypeError,ValueError):
            return
        key=self._active_key()
        if not key:
            return
        if self.layer_copies.get(key)==(c,r):
            return
        self.layer_copies[key]=(c,r)
        self._prune_layer_slots(key,c,r)
        if key in self.layer_copy_vars:
            prev=getattr(self,"_syncing_copy_vars",False)
            self._syncing_copy_vars=True
            try:
                self.layer_copy_vars[key][0].set(str(c))
                self.layer_copy_vars[key][1].set(str(r))
            finally:
                self._syncing_copy_vars=prev
        if hasattr(self,"canvas") and not getattr(self,"_sheet_switching",False):
            self.redraw()

    def _apply_copies_to_all_checked(self):
        if not getattr(self,"doc",None):
            return
        try:
            c=max(1,min(30,int(self.cols_var.get().strip())))
            r=max(1,min(30,int(self.rows_var.get().strip())))
        except (AttributeError,TypeError,ValueError):
            c,r=self._layer_copies(self._active_key())
        targets=self._selected()
        if not targets:
            self.status_var.set("Check at least one layer before applying copies to all checked layers.")
            return
        prev=getattr(self,"_syncing_copy_vars",False)
        self._syncing_copy_vars=True
        try:
            for key in targets:
                self.layer_copies[key]=(c,r)
                self._prune_layer_slots(key,c,r)
                if key in self.layer_copy_vars:
                    self.layer_copy_vars[key][0].set(str(c))
                    self.layer_copy_vars[key][1].set(str(r))
        finally:
            self._syncing_copy_vars=prev
        if hasattr(self,"canvas"):
            self.redraw()
        self.save_board_settings(silent=True)
        self.status_var.set(f"Applied {c} × {r} copies to {len(targets)} checked layer(s).")

    def _independent_grid_active(self,key=None):
        flag=getattr(self,"independent_copies_var",None)
        if not flag or not flag.get() or not getattr(self,"doc",None): return False
        target=key or self._active_key()
        if not target: return False
        cols,rows=self._layer_copies(target)
        return cols>1 or rows>1

    def _active_grid_cell(self):
        key=self._active_key()
        if not self._independent_grid_active(key): return None
        cols,rows=self._layer_copies(key)
        row,col=getattr(self.doc,"_active_grid_copy",(0,0))
        if row<0 or col<0 or row>=rows or col>=cols:
            row,col=0,0
            self.doc._active_grid_copy=(row,col)
        return row,col

    def _grid_copy_mode_changed(self):
        if (self.doc and not self.independent_copies_var.get() and
                self.negative_scope_var.get()=="Selected copy"):
            self.negative_scope_var.set("Selected layer")
            self.doc._negative_scope="Selected layer"
            self.status_var.set("Copy selection disabled; negative control now applies to the selected layer.")
        if self.doc and not hasattr(self.doc,"_active_grid_copy"):
            self.doc._active_grid_copy=(0,0)
        self._sync_active_transform_fields()
        self.redraw()
        self.save_board_settings(silent=True)

    def _grid_copy_store(self):
        store=getattr(self.doc,"_grid_copy_transforms",None)
        if store is None:
            store={}; self.doc._grid_copy_transforms=store
        return store

    def _set_grid_manual_transform(self,key,cell,combined,paired=False):
        regular=self.layer_transforms.get(key,LayerTransform())
        base=self.mirror_transforms.get(key,regular) if paired else regular
        self._grid_copy_store()[(key,cell[0],cell[1],bool(paired))]=LayerTransform(
            combined.dx-base.dx,combined.dy-base.dy,combined.angle_deg-base.angle_deg)

    def _negative_for(self,key,row=0,col=0,paired=False):
        doc=getattr(self,"doc",None)
        if not doc:
            return bool(self.negative_var.get())
        default=bool(getattr(doc,"_negative_default",self.negative_var.get()))
        layer=getattr(doc,"_negative_layers",{}).get(key,default)
        return bool(getattr(doc,"_negative_copies",{}).get((key,row,col,bool(paired)),layer))

    def _sync_negative_ui(self):
        if not hasattr(self,"negative_scope_var") or getattr(self,"_sheet_switching",False) and not hasattr(self.doc,"_negative_default"):
            return
        doc=getattr(self,"doc",None)
        scope=self.negative_scope_var.get()
        key=self._active_key() if doc else None
        cell=self._active_grid_cell() if key else None
        row,col=cell or (0,0)
        paired=bool(key and self.active_mirror_copy_var.get() and self.mirror_pair_var.get())
        if scope=="All films":
            value=bool(getattr(doc,"_negative_default",False)) if doc else False
            mixed=bool(doc and (getattr(doc,"_negative_layers",{}) or getattr(doc,"_negative_copies",{})))
            hint="All films on this sheet"+(" (individual settings exist; changing this clears them)" if mixed else "")
        elif key:
            label=doc.layer_labels.get(key,key)
            value=self._negative_for(key,row,col,paired) if scope=="Selected copy" else bool(getattr(doc,"_negative_layers",{}).get(key,getattr(doc,"_negative_default",False)))
            hint=(f"Layer: {label} (all copies)" if scope=="Selected layer" else
                  f"Copy {row+1},{col+1}: {label}"+(" — mirrored" if paired else " — original"))
        else:
            value=False; hint="Select a layer on the sheet first."
        self._syncing_negative=True
        try: self.negative_var.set(value)
        finally: self._syncing_negative=False
        self.negative_target_hint.set(hint)
        self.negative_check.state(["!disabled"] if (doc and (key or scope=="All films")) else ["disabled"])

    def _negative_value_changed(self,*_):
        if getattr(self,"_syncing_negative",False) or getattr(self,"_sheet_switching",False) or not getattr(self,"doc",None):
            return
        doc=self.doc; scope=self.negative_scope_var.get(); key=self._active_key(); value=bool(self.negative_var.get())
        if not hasattr(doc,"_negative_default"):
            doc._negative_default=False; doc._negative_layers={}; doc._negative_copies={}
        if scope=="All films":
            doc._negative_default=value; doc._negative_layers={}; doc._negative_copies={}
        elif not key:
            self._sync_negative_ui();return
        elif scope=="Selected layer":
            doc._negative_layers[key]=value
            doc._negative_copies={k:v for k,v in doc._negative_copies.items() if k[0]!=key}
        else:
            row,col=self._active_grid_cell() or (0,0)
            paired=bool(self.active_mirror_copy_var.get() and self.mirror_pair_var.get())
            doc._negative_copies[(key,row,col,paired)]=value
        self._sync_negative_ui()
        if hasattr(self,"canvas"): self.redraw()
        self.save_board_settings(silent=True)

    def _negative_scope_changed(self,event=None):
        if not getattr(self,"doc",None): return
        scope=self.negative_scope_var.get()
        self.doc._negative_scope=scope
        if scope=="Selected copy" and not self.independent_copies_var.get():
            self.independent_copies_var.set(True)
            self._grid_copy_mode_changed()
        self._sync_negative_ui()
        self.save_board_settings(silent=True)

    def _sync_active_transform_fields(self):
        self._sync_active_copy_fields()
        self._sync_negative_ui()
        key=self._active_key()
        if not key:
            return
        cell=self._active_grid_cell()
        paired=bool(self.active_mirror_copy_var.get() and self.mirror_pair_var.get())
        tr=self._manual_transform(key,paired,cell)
        self.move_x_var.set(f"{tr.dx:.3f}")
        self.move_y_var.set(f"{tr.dy:.3f}")
        self.angle_var.set(f"{tr.angle_deg:.3f}")

    def _active_layer_changed(self,event=None,redraw=True):
        self._sync_active_transform_fields()
        if redraw and hasattr(self,"canvas"):
            self.redraw()

    def _transform_targets(self, active_only=False, clicked_key=None):
        if active_only:
            keys={clicked_key or self._active_key()}
        else:
            keys=set(self._selected())
            active=clicked_key or self._active_key()
            if active:
                keys.add(active)
        keys.discard(None)
        if self.sync_pair_var.get():
            for key in list(keys):
                partner=mirror_partner(key,self.doc.layer_labels)
                if partner: keys.add(partner)
        return keys

    def _transform_preview_hit_regions(self,keys,paired,center=None,angle=0.0,dx=0.0,dy=0.0,cell=None):
        keys=set(keys)
        cosine=math.cos(math.radians(angle)); sine=math.sin(math.radians(angle))
        cx,cy=center or (0.0,0.0)
        cells=getattr(self,"_preview_hit_cells",[])
        for idx,(polygon,key,is_pair) in enumerate(getattr(self,"_preview_hit_regions",())):
            if key not in keys or bool(is_pair)!=bool(paired) or (cell is not None and (idx>=len(cells) or cells[idx]!=cell)):
                continue
            for index,(x,y) in enumerate(polygon):
                rx,ry=x-cx,y-cy
                polygon[index]=(cx+rx*cosine+ry*sine+dx,
                                cy-rx*sine+ry*cosine+dy)

    def _apply_transform_to_raster(self,targets,paired,old_transforms,cell=None):
        targets=list(targets)
        begin=(self._begin_raster_layers(targets,paired,cell) if cell is not None else self._begin_raster_layers(targets,paired)) if targets else False
        if not begin:
            return False
        state={"targets":targets,"paired":bool(paired),"starts":old_transforms,"cell":cell}
        changes=[]
        for key in targets:
            tag=raster_instance_tag(key,paired,cell)
            layer=self._raster_layer_items.get(tag)
            if layer is None:
                continue
            old=old_transforms.get(key,LayerTransform())
            current=self._manual_transform(key,paired,cell)
            layer["base_angle"]=old.angle_deg
            layer["base_transform"]=old
            changes.append((key,layer,current.dx-old.dx,current.dy-old.dy,
                            current.angle_deg-old.angle_deg))
        if any(abs(change[4])>1e-12 for change in changes):
            self._rotate_raster_layers(state)
        for key,layer,dx,dy,angle in changes:
            sx=dx*self.preview_scale_mm; sy=-dy*self.preview_scale_mm
            if sx or sy:
                self.canvas.move(layer["item"],sx,sy)
            self._transform_preview_hit_regions((key,),paired,layer["center"],-angle if paired else angle,sx,sy,cell)
        self._commit_raster_layers()
        self._sync_active_transform_fields()
        return True

    def apply_transform(self):
        if not self.doc: return
        try:
            dx=float(self.move_x_var.get().replace(",","."))
            dy=float(self.move_y_var.get().replace(",","."))
            angle=float(self.angle_var.get().replace(",","."))
        except ValueError:
            messagebox.showerror(APP_NAME,"Offsets and angle must be numeric."); return
        is_paired=bool(self.active_mirror_copy_var.get() and self.mirror_pair_var.get())
        cell=self._active_grid_cell()
        if cell is not None:
            key=self._active_key()
            if not key: return
            old=self._manual_transform(key,is_paired,cell)
            angle_changed=abs(angle-old.angle_deg)>1e-9
            self._set_grid_manual_transform(key,cell,LayerTransform(dx,dy,angle),paired=is_paired)
            if angle_changed or not self._apply_transform_to_raster((key,),is_paired,{key:old},cell):
                self.redraw()
            self._sync_active_transform_fields()
            self.status_var.set(f"Transform applied to copy {cell[0]+1},{cell[1]+1}")
            return
        targets=self._transform_targets(active_only=not self.drag_group_var.get())
        if not targets:
            messagebox.showinfo(APP_NAME,"Select or enable at least one layer."); return
        store=self.mirror_transforms if is_paired else self.layer_transforms
        old={key:store.get(key,self.layer_transforms.get(key,LayerTransform())) for key in targets}
        active_key=self._active_key()
        active_is_bottom=bool(active_key and is_bottom_layer(active_key))
        angle_changed=False
        for key in targets:
            opposite_side=bool(
                self.sync_pair_var.get()
                and mirror_partner(key,self.doc.layer_labels) in targets
                and is_bottom_layer(key)!=active_is_bottom
            )
            layer_angle=-angle if opposite_side else angle
            if abs(layer_angle-old[key].angle_deg)>1e-9:
                angle_changed=True
            store[key]=LayerTransform(dx,dy,layer_angle)
        target_name="mirrored copies" if is_paired else "layers"
        self.status_var.set(f"Transform applied to {target_name}: "+", ".join(self.doc.layer_labels.get(k,k) for k in sorted(targets)))
        if angle_changed or not self._apply_transform_to_raster(targets,is_paired,old):
            self.redraw()
        self._sync_active_transform_fields()

    def rotate_active_90(self,direction):
        """Rotate the active film by a screen-relative quarter turn."""
        key=self._active_key()
        if not self.doc or not key:
            return
        paired=bool(self.active_mirror_copy_var.get() and self.mirror_pair_var.get())
        cell=self._active_grid_cell()
        if cell is not None:
            base=self._manual_transform(key,paired,cell)
            delta=(-90.0 if direction>0 else 90.0) if paired else (90.0 if direction>0 else -90.0)
            self._set_grid_manual_transform(key,cell,LayerTransform(base.dx,base.dy,base.angle_deg+delta),paired=paired)
            self._active_layer_changed()
            self.status_var.set(f"Copy {cell[0]+1},{cell[1]+1} rotated by 90°")
            return
        store=self.mirror_transforms if paired else self.layer_transforms
        base=store.get(key,self.layer_transforms.get(key,LayerTransform()))
        # The mirrored print copy reverses apparent rotation direction.
        delta=(-90.0 if direction>0 else 90.0) if paired else (90.0 if direction>0 else -90.0)
        store[key]=LayerTransform(base.dx,base.dy,base.angle_deg+delta)
        self._active_layer_changed()
        self.status_var.set("Mirrored copy rotated by 90°" if paired else "Film rotated by 90°")

    def reset_transform(self):
        if not self.doc: return
        paired=bool(self.active_mirror_copy_var.get() and self.mirror_pair_var.get())
        cell=self._active_grid_cell()
        if cell is not None:
            key=self._active_key()
            if not key: return
            old=self._manual_transform(key,paired,cell)
            store=self._grid_copy_store()
            store.pop((key,cell[0],cell[1],bool(paired)),None)
            if not paired:
                store.pop((key,cell[0],cell[1]),None)
            if abs(old.angle_deg)>1e-9 or not self._apply_transform_to_raster((key,),paired,{key:old},cell):
                self.redraw()
            self._sync_active_transform_fields()
            return
        targets=self._transform_targets(active_only=not self.drag_group_var.get())
        store=self.mirror_transforms if paired else self.layer_transforms
        old={key:store.get(key,self.layer_transforms.get(key,LayerTransform())) for key in targets}
        angle_changed=any(abs(tr.angle_deg)>1e-9 for tr in old.values())
        if paired:
            for key in targets:
                self.mirror_transforms.pop(key,None)
        else:
            for key in targets:
                self.layer_transforms[key]=LayerTransform()
        if angle_changed or not self._apply_transform_to_raster(targets,paired,old):
            self._active_layer_changed()
            self.redraw()

    def _hit_test_preview_layer(self,x,y):
        """Pick a tile from its transformed board boundary, not from dark pixels."""
        self._last_hit_grid_cell=None
        regions=getattr(self,"_preview_hit_regions",[])
        cells=getattr(self,"_preview_hit_cells",[])
        for idx in range(len(regions)-1,-1,-1):
            polygon,key,paired=regions[idx]
            inside=False
            near_boundary=False
            for i,(x1,y1) in enumerate(polygon):
                x2,y2=polygon[(i+1)%len(polygon)]
                vx,vy=x2-x1,y2-y1
                length2=vx*vx+vy*vy
                if length2>0:
                    t=max(0.0,min(1.0,((x-x1)*vx+(y-y1)*vy)/length2))
                    qx,qy=x1+t*vx,y1+t*vy
                    if (x-qx)*(x-qx)+(y-qy)*(y-qy)<=16.0:
                        near_boundary=True
                if (y1>y)!=(y2>y):
                    cross_x=x1+(y-y1)*(x2-x1)/(y2-y1)
                    if x<cross_x:
                        inside=not inside
            if inside or near_boundary:
                if idx<len(cells): self._last_hit_grid_cell=cells[idx]
                return key,paired
        return None

    def _hide_preview_tooltip(self):
        pending=getattr(self,"_tooltip_after_id",None)
        if pending:
            try: self.root.after_cancel(pending)
            except Exception: pass
        self._tooltip_after_id=None
        tip=getattr(self,"_preview_tooltip",None)
        if tip is not None:
            try: tip.destroy()
            except Exception: pass
        self._preview_tooltip=None
        self._tooltip_target=None

    def _preview_hover(self,event):
        if getattr(self,"_drag_state",None) or getattr(self,"_pan_state",None):
            self._hide_preview_tooltip()
            return
        if not getattr(self,"show_layer_tooltip_var",None) or not self.show_layer_tooltip_var.get():
            self._hide_preview_tooltip()
            return
        hit=self._hit_test_preview_layer(event.x,event.y) if self.doc else None
        if not hit:
            self._hide_preview_tooltip()
            return
        cell=getattr(self,"_last_hit_grid_cell",None) if self._independent_grid_active() else None
        target=(hit,cell)
        if target==getattr(self,"_tooltip_target",None):
            return
        self._hide_preview_tooltip()
        self._tooltip_target=target
        key,paired=hit
        label=self.doc.layer_labels.get(key,key)
        if paired:
            label += " — mirrored copy"
        if cell is not None:
            label += f" — copy {cell[0]+1},{cell[1]+1}"
        self._tooltip_after_id=self.root.after(450,
            lambda:self._show_preview_tooltip(event.x_root,event.y_root,label,target))

    def _show_preview_tooltip(self,x,y,text,target):
        self._tooltip_after_id=None
        if target!=getattr(self,"_tooltip_target",None):
            return
        try:
            tip=tk.Toplevel(self.root)
            tip.wm_overrideredirect(True)
            tip.wm_geometry(f"+{x+14}+{y+18}")
            tk.Label(tip,text=text,justify="left",background="#fffbe6",
                     foreground="#202124",relief="solid",borderwidth=1,
                     padx=7,pady=4,font=("Segoe UI",9)).pack()
            self._preview_tooltip=tip
        except Exception:
            self._preview_tooltip=None

    def _drag_start(self,event):
        measure_mode=getattr(self,"measure_mode_var",None)
        if measure_mode is not None and measure_mode.get():
            return self._measure_drag_start(event)
        if not self.doc or not self.preview_scale_mm: return
        if getattr(self,"_raster_quality_refresh_pending",False):
            # Never drag hidden vectors under a stale placeholder.
            self.redraw()
            self._cancel_raster_cache()
        hit=self._hit_test_preview_layer(event.x,event.y)
        if not hit: return
        # A previously queued zoom/pan refresh must not commit layer mode
        # while the user is holding the mouse down.
        self._cancel_raster_restore()
        clicked,clicked_pair=hit
        cell=getattr(self,"_last_hit_grid_cell",None) if self._independent_grid_active(clicked) else None
        old_active=(self._active_key(),bool(self.active_mirror_copy_var.get()),self._active_grid_cell())
        if cell is not None: self.doc._active_grid_copy=cell
        display=next((d for d,k in self._layer_display_to_key.items() if k==clicked),None)
        if display:
            self.active_layer_var.set(display)
        self.active_mirror_copy_var.set(bool(clicked_pair))
        if old_active!=(clicked,bool(clicked_pair),cell):
            # Only the lightweight selection overlay changes. Rebuilding the
            # artwork here discarded an already-valid raster at mouse-down.
            self._active_layer_changed(redraw=False)
            self._draw_measurement()
        else:
            self._sync_active_transform_fields()
        targets={clicked} if cell is not None else self._transform_targets(active_only=not self.drag_group_var.get(),clicked_key=clicked)
        starts={k:self._manual_transform(k,clicked_pair,cell) for k in targets}
        rotate=bool(getattr(event,"state",0) & 0x0001)  # Shift + left-drag rotates.
        hit_cell=getattr(self,"_last_hit_grid_cell",None)
        center_screen=self._instance_screen_center(clicked,clicked_pair,hit_cell)
        v=getattr(self,"_view_geometry",None) or {}
        anchor_sheet=(
            (center_screen[0]-v.get("page_x",0))/max(v.get("pxmm",1),1e-9),
            v.get("ph",0)-(center_screen[1]-v.get("page_y",0))/max(v.get("pxmm",1),1e-9))
        self._drag_state={"x":event.x,"y":event.y,"active_key":clicked,"targets":targets,"starts":starts,
                          "paired":bool(clicked_pair),"cell":cell,"mode":"rotate" if rotate else "move",
                          "center_sheet":anchor_sheet,"applied_dx":0.0,"applied_dy":0.0,
                          "applied_angles":{k:0.0 for k in targets},"center_screen":center_screen,
                          "centers":{k:self._instance_screen_center(k,clicked_pair,cell) for k in targets}}
        self._hide_preview_tooltip()
        if cell is None: self._begin_raster_layers(targets,bool(clicked_pair))
        else: self._begin_raster_layers(targets,bool(clicked_pair),cell)
        self.canvas.configure(cursor="crosshair" if rotate else "fleur")

    def _drag_motion(self,event):
        if self._measure_drag_motion(event):
            return
        if not self._drag_state or self.preview_scale_mm<=0: return
        state=self._drag_state
        cell=state.get("cell")
        def begin_layers():
            if cell is None: return self._begin_raster_layers(state["targets"],state.get("paired",False))
            return self._begin_raster_layers(state["targets"],state.get("paired",False),cell)
        if getattr(self,"_raster_mode",None)!="layers":
            begin_layers()
        store=self.mirror_transforms if state.get("paired") else self.layer_transforms
        if state["mode"]=="rotate":
            delta_angle=(event.x-state["x"])*0.5
            if state.get("paired"):
                delta_angle=-delta_angle  # mirror reverses the visible rotation direction
            active_is_bottom=is_bottom_layer(state.get("active_key",""))
            for key,base in state["starts"].items():
                direction=-1 if (self.sync_pair_var.get() and is_bottom_layer(key)!=active_is_bottom) else 1
                value=LayerTransform(base.dx,base.dy,base.angle_deg+direction*delta_angle)
                if cell is not None: self._set_grid_manual_transform(key,cell,value,paired=state.get("paired",False))
                else: store[key]=value
            if getattr(self,"_raster_mode",None)!="layers":
                begin_layers()
            if getattr(self,"_raster_mode",None)=="layers":
                for key in state["targets"]:
                    current=self._manual_transform(key,state.get("paired",False),cell).angle_deg-state["starts"][key].angle_deg
                    change=current-state["applied_angles"].get(key,0.0)
                    if abs(change)>1e-12:
                        self._transform_preview_hit_regions((key,),state.get("paired",False),
                            state.get("centers",{}).get(key,state.get("center_screen")),
                            angle=-change if state.get("paired") else change,cell=cell)
                        state["applied_angles"][key]=current
                self._queue_raster_layer_rotation(state)
                self._draw_active_selection()
            else:
                self._schedule_redraw()
            return

        dx=(event.x-state["x"])/self.preview_scale_mm
        dy=-(event.y-state["y"])/self.preview_scale_mm
        if self.grid_visible_var.get() and self.grid_snap_var.get():
            step=self._grid_spacing()
            anchor_x,anchor_y=state["center_sheet"]
            target_x=anchor_x+dx
            target_y=anchor_y+dy
            dx=round(target_x/step)*step-anchor_x
            dy=round(target_y/step)*step-anchor_y
        for key,base in state["starts"].items():
            value=LayerTransform(base.dx+dx,base.dy+dy,base.angle_deg)
            if cell is not None: self._set_grid_manual_transform(key,cell,value,paired=state.get("paired",False))
            else: store[key]=value

        ddx=dx-state["applied_dx"]
        ddy=dy-state["applied_dy"]
        shift_x=ddx*self.preview_scale_mm
        shift_y=-ddy*self.preview_scale_mm
        if getattr(self,"_raster_mode",None)!="layers":
            begin_layers()
        if getattr(self,"_raster_mode",None)=="layers":
            for key in state["targets"]:
                tag=raster_instance_tag(key,state['paired'],cell)
                layer=self._raster_layer_items.get(tag)
                if layer:
                    self._queue_raster_layer_move(layer["item"],shift_x,shift_y)
            self._transform_preview_hit_regions(state["targets"],state.get("paired",False),
                                                dx=shift_x,dy=shift_y,cell=cell)
        else:
            for key in state["targets"]:
                tag=raster_instance_tag(key,state['paired'],cell)
                self.canvas.move(tag,shift_x,shift_y)
            self._transform_preview_hit_regions(state["targets"],state.get("paired",False),
                                                dx=shift_x,dy=shift_y,cell=cell)
        self._draw_active_selection()
        state["applied_dx"]=dx
        state["applied_dy"]=dy

    def _drag_end(self,event):
        if self._measure_drag_end(event):
            return
        if self._drag_state:
            was_rotate=self._drag_state.get("mode")=="rotate"
            self._drag_state=None
            self.canvas.configure(cursor="")
            if self._pending_redraw is not None:
                try: self.root.after_cancel(self._pending_redraw)
                except Exception: pass
                self._pending_redraw=None
            self._cancel_raster_restore()
            self._sync_active_transform_fields()
            if was_rotate:
                self.redraw()
            elif getattr(self,"_raster_mode",None)=="layers":
                self._commit_raster_layers()
            elif getattr(self,"_raster_mode",None) is None:
                self.redraw()

    def auto_arrange_layers(self):
        if not self.doc:
            return
        self.layer_transforms={k:LayerTransform() for k in self.doc.layer_labels}
        self.mirror_transforms={}
        self.doc._grid_copy_transforms={}
        self.doc._placement_slots={}
        self.doc._placement_slot_geometry=None
        self.doc._active_grid_copy=(0,0)
        self._sync_active_transform_fields()
        self.redraw()

    def set_all_layers(self,state):
        for v in self.vars.values(): v.set(state)
        self.redraw()

    def only_copper(self):
        for k,v in self.vars.items():
            v.set(k in ("gerber:profile",) or k.startswith("gerber:copper_"))
        self.redraw()

    def choose_side(self, side: str):
        """Select all layers for one board side plus the common profile/drills."""
        bottom=(side=="bottom")
        side_tag="bottom" if bottom else "top"
        for key,var in self.vars.items():
            common=key in ("gerber:profile","gerber:drill_pth","gerber:drill_npth")
            on=common or key.endswith("_"+side_tag) or key==f"gerber:copper_{side_tag}"
            var.set(on)
        preferred = "gerber:copper_bottom" if bottom else "gerber:copper_top"
        if preferred not in self.doc.layer_labels:
            preferred = next(iter(self.doc.layer_labels), "")
        display=next((d for d,k in self._layer_display_to_key.items() if k==preferred),None)
        if display: self.active_layer_var.set(display); self._active_layer_changed()
        self.redraw()

    def choose_photomask_side(self, side: str):
        """Select copper plus drilling/profile helpers and enable negative-resist mode."""
        bottom=(side=="bottom")
        copper="gerber:copper_bottom" if bottom else "gerber:copper_top"
        for key,var in self.vars.items():
            var.set(key == copper)
        preferred = "gerber:copper_bottom" if bottom else "gerber:copper_top"
        if preferred not in self.doc.layer_labels:
            preferred = next(iter(self.doc.layer_labels), "")
        display=next((d for d,k in self._layer_display_to_key.items() if k==preferred),None)
        if display: self.active_layer_var.set(display)
        self.negative_var.set(True)
        self.frame_var.set(True)
        self.crosses_var.set(True)
        self.status_var.set("Film selected. Check additional layers to place multiple films on this sheet.")
        self._active_layer_changed()

    def _selected(self): return {k for k,v in self.vars.items() if v.get()}

    def _print_selected(self):
        if hasattr(self,"sheet_print_var") and not self.sheet_print_var.get():
            return set()
        return {k for k,var in getattr(self,"print_vars",{}).items() if var.get()}

    def _print_selection_changed(self):
        self.save_board_settings(silent=True)

    def _toggle_layer_mirror(self,key):
        if self.layer_mirror_vars.get(key) and self.layer_mirror_vars[key].get():
            self.mirrored_layers.add(key)
        else:
            self.mirrored_layers.discard(key)
        self._active_layer_changed()
        self.save_board_settings(silent=True)

    def _output_selected(self):
        """Return exactly the checked layers (an empty selection prints nothing)."""
        return self._selected()

    def _selection_changed(self):
        selected=self._selected()
        if selected and self._active_key() not in selected:
            key=next(iter(sorted(selected)))
            display=next((d for d,k in self._layer_display_to_key.items() if k==key),None)
            if display: self.active_layer_var.set(display)
        self._active_layer_changed()

    def _manual_transform(self, key, paired=False, cell=None):
        regular = getattr(self, "layer_transforms", {}).get(key, LayerTransform())
        base = getattr(self, "mirror_transforms", {}).get(key, regular) if paired else regular
        if cell is not None:
            extra = _get_grid_copy_extra(getattr(self.doc, "_grid_copy_transforms", {}), key, cell[0], cell[1], paired)
            if extra is not None:
                return LayerTransform(base.dx + extra.dx, base.dy + extra.dy,
                                      base.angle_deg + extra.angle_deg, base.mirror_x)
        return base

    def _sync_virtual_sheet_paper_bounds(self):
        """Keep a virtual sheet's document bounds synchronized with its paper settings."""
        doc=getattr(self,"doc",None)
        if not doc or getattr(doc,"source_format",None)!="Virtual sheet":
            return False
        paper=getattr(self,"paper_var",None).get() if getattr(self,"paper_var",None) else "A4"
        orientation=getattr(self,"orient_var",None).get() if getattr(self,"orient_var",None) else "Portrait"
        width,height=PAPER_MM.get(paper,PAPER_MM["A4"])
        if orientation=="Landscape":
            width,height=height,width
        bounds=(0.0,0.0,float(width),float(height))
        if tuple(doc.board_bounds)==bounds:
            return False
        doc.board_bounds=bounds
        info=getattr(self,"info_var",None)
        if info is not None:
            try:
                info.set(f"Format: {doc.source_format}\nBoard size: {doc.width:.3f} × {doc.height:.3f} mm\nObjects: {len(doc.primitives)} · layers: {len(doc.layer_labels)}\nUnits: {doc.units}")
            except Exception:
                pass
        return True

    def _paper_setting_changed(self,*_):
        self._sync_virtual_sheet_paper_bounds()
        if hasattr(self,"canvas") and not getattr(self,"_sheet_switching",False):
            self.redraw()

    def _settings(self):
        if not self.doc: return None
        try:
            cols=max(1,min(30,int(self.cols_var.get())))
            rows=max(1,min(30,int(self.rows_var.get())))
            gap=max(0.0,float(self.gap_var.get().replace(",",".")))
            margin=max(0.0,float(self.margin_var.get().replace(",",".")))
        except ValueError:
            raise ValueError("Check the copy count, tile gap, and page margins.") from None
        return cols,rows,gap,margin,self.paper_var.get(),self.orient_var.get()=="Landscape",self.fit_var.get()

    def _photo_settings(self):
        try:
            fw=max(0.0,float(self.frame_width_var.get().replace(",",".")))
            fo=max(0.0,float(self.frame_offset_var.get().replace(",",".")))
            cs=max(0.1,float(self.cross_size_var.get().replace(",",".")))
            co=max(0.0,float(self.cross_offset_var.get().replace(",",".")))
            cw=max(0.02,float(self.cross_width_var.get().replace(",",".")))
        except ValueError:
            raise ValueError("Check the frame and registration mark settings.") from None
        return fw,fo,cs,co,cw

    def _preview_scroll(self,axis,*args):
        view=getattr(self,"_view_geometry",None)
        if not view or not args:
            return "break"
        horizontal=axis=="x"
        dim_key="pw" if horizontal else "ph"
        canvas_key="canvas_w" if horizontal else "canvas_h"
        page_size=view[dim_key]*view["pxmm"]
        canvas_size=view[canvas_key]
        if page_size<=canvas_size:
            return "break"
        current=(view["page_x"] if horizontal else view["page_y"])
        centered=(canvas_size-page_size)/2
        if args[0]=="moveto":
            visible_fraction=canvas_size/page_size
            fraction=max(0.0,min(1.0-visible_fraction,float(args[1])))
            page_origin=-fraction*page_size
        elif args[0]=="scroll":
            units=int(args[1])
            step=42.0 if len(args)<3 or args[2]=="units" else canvas_size*0.85
            page_origin=current-units*step
            page_origin=max(canvas_size-page_size,min(0.0,page_origin))
        else:
            return "break"
        offset=page_origin-centered
        old_page_x=view["page_x"]
        old_page_y=view["page_y"]
        if horizontal:
            self.pan_x=offset
        else:
            self.pan_y=offset
        self._clamp_view_pan()
        if not self._begin_raster_scene():
            self.redraw()
            return "break"
        new_page_x=centered+self.pan_x if horizontal else old_page_x
        new_page_y=centered+self.pan_y if not horizontal else old_page_y
        dx=new_page_x-old_page_x
        dy=new_page_y-old_page_y
        self._move_raster_scene(dx,dy)
        view["page_x"]+=dx
        view["page_y"]+=dy
        self._shift_preview_hit_regions(dx,dy)
        self._draw_measurement()
        if self._raster_mode!="scene":
            self._update_preview_scrollbars()
        self._schedule_vector_restore()
        return "break"

    def _update_preview_scrollbars(self):
        view=getattr(self,"_view_geometry",None)
        if not view or not hasattr(self,"preview_hscroll"):
            return
        page_w=view["pw"]*view["pxmm"]
        page_h=view["ph"]*view["pxmm"]
        horizontal=page_w>view["canvas_w"]+0.5
        vertical=page_h>view["canvas_h"]+0.5
        previous=getattr(self,"_preview_scrollbar_state",(False,False))
        if horizontal:
            vwidth=self.preview_vscroll.winfo_reqwidth() if vertical else 0
            self.preview_hscroll.place(x=0,rely=1,relwidth=1,width=-vwidth,anchor="sw")
        elif previous[0]:
            self.preview_hscroll.place_forget()
        if vertical:
            hheight=self.preview_hscroll.winfo_reqheight() if horizontal else 0
            self.preview_vscroll.place(relx=1,y=0,relheight=1,height=-hheight,anchor="ne")
        elif previous[1]:
            self.preview_vscroll.place_forget()
        self._preview_scrollbar_state=(horizontal,vertical)
        self._apply_zoom_controls_visibility()
        if horizontal:
            fraction=view["canvas_w"]/page_w
            first=max(0.0,min(1.0-fraction,-view["page_x"]/page_w))
            self.preview_hscroll.set(first,first+fraction)
        else:
            self.preview_hscroll.set(0.0,1.0)
        if vertical:
            fraction=view["canvas_h"]/page_h
            first=max(0.0,min(1.0-fraction,-view["page_y"]/page_h))
            self.preview_vscroll.set(first,first+fraction)
        else:
            self.preview_vscroll.set(0.0,1.0)

    def _hide_preview_scrollbars(self):
        if not hasattr(self,"preview_hscroll"):
            return
        if getattr(self,"_preview_scrollbar_state",(False,False))!=(False,False):
            self.preview_hscroll.place_forget()
            self.preview_vscroll.place_forget()
            self._preview_scrollbar_state=(False,False)
        self.preview_hscroll.set(0.0,1.0)
        self.preview_vscroll.set(0.0,1.0)
        self._apply_zoom_controls_visibility()

    def _draw_blank_virtual_sheet(self,settings):
        _cols,_rows,_gap,margin,paper,landscape,_fit=settings
        pw,ph=PAPER_MM.get(paper,PAPER_MM["A4"])
        if landscape: pw,ph=ph,pw
        cw=max(1,int(self.canvas.winfo_width())); ch=max(1,int(self.canvas.winfo_height()))
        base=max(0.05,min((cw-70)/pw,(ch-70)/ph))
        pxmm=base*self.zoom; pagew,pageh=pw*pxmm,ph*pxmm
        page_x=(cw-pagew)/2+self.pan_x; page_y=(ch-pageh)/2+self.pan_y
        self.preview_scale_mm=pxmm
        self._view_geometry={"pw":pw,"ph":ph,"base_pxmm":base,"pxmm":pxmm,
            "page_x":page_x,"page_y":page_y,"canvas_w":cw,"canvas_h":ch}
        self.canvas.create_rectangle(page_x+5,page_y+5,page_x+pagew+5,page_y+pageh+5,
            fill="#c6cbd2",outline="",tags=("sheet_shadow",))
        self.canvas.create_rectangle(page_x,page_y,page_x+pagew,page_y+pageh,
            fill="white",outline="#60666e",width=1,tags=("virtual_page",))
        self.canvas.create_rectangle(page_x+margin*pxmm,page_y+margin*pxmm,
            page_x+(pw-margin)*pxmm,page_y+(ph-margin)*pxmm,
            outline="#d5d8dc",dash=(3,4),tags=("sheet_margin",))
        if self.grid_visible_var.get():
            try: spacing=max(0.1,float(self.grid_spacing_var.get().replace(",",".")))
            except (TypeError,ValueError): spacing=5.0
            spacing*=max(1,math.ceil(6.0/max(spacing*pxmm,0.1)))
            for i in range(min(500,int(pw/spacing)+1)+1):
                x=page_x+i*spacing*pxmm
                if x<=page_x+pagew:
                    self.canvas.create_line(x,page_y,x,page_y+pageh,fill="#edf0f3",width=1,tags=("sheet_grid",))
            for i in range(min(500,int(ph/spacing)+1)+1):
                y=page_y+i*spacing*pxmm
                if y<=page_y+pageh:
                    self.canvas.create_line(page_x,y,page_x+pagew,y,fill="#edf0f3",width=1,tags=("sheet_grid",))
        self.canvas.create_text(page_x+8,page_y+8,anchor="nw",text=f"{paper} virtual sheet",
            fill="#a0a5ab",font=("Segoe UI",8),tags=("sheet_label",))
        self.scale_label.set("Print scale: 100.0% (1:1)")
        if hasattr(self,"zoom_label"): self.zoom_label.set(f"{self.zoom*100:.0f}%")
        self._update_preview_scrollbars()
        self._draw_measurement()
        self._schedule_raster_scene_cache()

    def _compute_placements(self,selected,gap,margin,paper,landscape):
        if not self.doc or not selected:
            return []
        fw,fo,cs,co,cw=self._photo_settings()
        layer_copies={k:self._layer_copies(k) for k in selected}
        proposed=compute_sheet_placements(
            self.doc,
            selected,
            layer_copies=layer_copies,
            gap=gap,
            margin=margin,
            paper=paper,
            landscape=landscape,
            mirror_bottom=bool(self.mirror_bottom_var.get()),
            mirror_pair=bool(self.mirror_pair_var.get()),
            mirror_alt=bool(self.mirror_alt_var.get()),
            mirrored_layers=set(getattr(self,"mirrored_layers",set())),
            manual_transforms=getattr(self,"layer_transforms",{}),
            mirror_transforms=getattr(self,"mirror_transforms",{}),
            grid_copy_transforms=getattr(self.doc,"_grid_copy_transforms",{}),
            independent_copies=bool(getattr(self,"independent_copies_var",None) and self.independent_copies_var.get()),
            frame_enabled=bool(self.frame_var.get()),
            frame_width=fw,
            frame_offset=fo,
            crosses_enabled=bool(self.crosses_var.get()),
            cross_size=cs,
            cross_offset=co,
            cross_width=cw,
        )
        stable=self._stabilize_sheet_placements(proposed,gap,margin,paper,landscape)
        return [replace(p,negative=self._negative_for(p.key,p.row,p.col,p.paired)) for p in stable]

    def _stabilize_sheet_placements(self, proposed, gap, margin, paper, landscape):
        """Keep existing physical slot anchors stable across layer/copy edits.

        New slots are placed relative to known tiles of the same layer (or in a free
        in-sheet position if adding a tile would overlap or spill past sheet margins).
        Changing paper or gap intentionally reflows the automatic placement.
        """
        geometry = (paper, bool(landscape), float(gap), float(margin))
        doc = self.doc
        slots = getattr(doc, "_placement_slots", {})
        if getattr(doc, "_placement_slot_geometry", None) != geometry:
            slots = {}
        slots = dict(slots)

        def ident(p):
            return (p.key, p.row, p.col, p.paired)

        known = [p for p in proposed if ident(p) in slots]
        known_by_pair = {}
        known_by_key = {}
        for p in known:
            known_by_pair.setdefault((p.key, p.paired), p)
            known_by_key.setdefault(p.key, p)

        def shift_for(p):
            ref = known_by_pair.get((p.key, p.paired)) or known_by_key.get(p.key) or (known[0] if known else None)
            if ref is None:
                return 0.0, 0.0
            xref, yref = slots[ident(ref)]
            return xref - ref.slot_dx, yref - ref.slot_dy

        def relocated(p, xy):
            dx = xy[0] - p.slot_dx
            dy = xy[1] - p.slot_dy
            t = p.transform
            return replace(
                p,
                slot_dx=xy[0],
                slot_dy=xy[1],
                transform=replace(t, dx=t.dx + dx, dy=t.dy + dy),
                bounds=(p.bounds[0] + dx, p.bounds[1] + dy, p.bounds[2] + dx, p.bounds[3] + dy),
            )

        placed = [relocated(p, slots[ident(p)]) for p in known]
        pw, ph = PAPER_MM.get(paper, PAPER_MM["A4"])
        if landscape:
            pw, ph = ph, pw
        avail_w = pw - 2.0 * margin
        avail_h = ph - 2.0 * margin

        def free(b):
            return all(
                b[2] + gap <= q.bounds[0] + 1e-7 or q.bounds[2] + gap <= b[0] + 1e-7 or
                b[3] + gap <= q.bounds[1] + 1e-7 or q.bounds[3] + gap <= b[1] + 1e-7
                for q in placed
            )

        def in_sheet(b):
            return (
                b[0] >= margin - 1e-7 and b[1] >= margin - 1e-7 and
                b[2] <= pw - margin + 1e-7 and b[3] <= ph - margin + 1e-7
            )

        for p in proposed:
            key = ident(p)
            if key in slots:
                continue
            sx, sy = shift_for(p)
            guess = (p.slot_dx + sx, p.slot_dy + sy)
            q = relocated(p, guess)
            width = q.bounds[2] - q.bounds[0]
            height = q.bounds[3] - q.bounds[1]
            fits_sheet = (width <= avail_w + 1e-7 and height <= avail_h + 1e-7)
            need_search = (not free(q.bounds)) or (known and fits_sheet and not in_sheet(q.bounds))
            if need_search:
                # Search in-sheet positions adjacent to existing rectangles.
                xs = {q.bounds[0], margin, pw - margin - width}
                ys = {q.bounds[1], margin, ph - margin - height}
                for old in placed:
                    xs.update((old.bounds[2] + gap, old.bounds[0] - gap - width))
                    ys.update((old.bounds[3] + gap, old.bounds[1] - gap - height))
                choices = []
                for x in xs:
                    for y in ys:
                        b = (x, y, x + width, y + height)
                        if in_sheet(b) and free(b):
                            choices.append(((x - q.bounds[0]) ** 2 + (y - q.bounds[1]) ** 2, x, y))
                if choices:
                    _, x, y = min(choices)
                    guess = (guess[0] + x - q.bounds[0], guess[1] + y - q.bounds[1])
                    q = relocated(p, guess)
                elif not free(q.bounds):
                    # Deliberately outside the page if there is no safe free slot;
                    # validation then blocks export rather than silently overlapping.
                    guess = (guess[0] + pw + gap, guess[1])
                    q = relocated(p, guess)
            slots[key] = guess
            placed.append(q)

        doc._placement_slots = slots
        doc._placement_slot_geometry = geometry
        bykey = {ident(p): p for p in placed}
        return [bykey[ident(p)] for p in proposed]

    def redraw(self):
        if (not hasattr(self,"canvas") or getattr(self,"_suppress_preview_render",False)
                or getattr(self,"_suspend_sheet_setting_redraw",False)):
            return
        if self.doc:
            try:
                settings=self._settings()
                fw,fo,cs,co,cw=self._photo_settings()
            except Exception:
                return
        self._cancel_raster_restore()
        self._cancel_raster_frame()
        self._cancel_raster_cache()
        self._raster_scene_cache=None
        self._raster_scene_cache_size=None
        self._raster_scene_view_size=None
        self._raster_rendered_image=None
        self._raster_base_image=None
        self._raster_scene_cache_scale=0.0
        self._raster_quality_refresh_pending=False
        self._raster_placeholder_photo=None
        self._raster_placeholder_item=None
        self._raster_instance_cache={}
        self._raster_instance_origins={}
        self._raster_instance_bounds={}
        self._raster_static_cache=None
        self._raster_instance_order=[]
        self._raster_mode=None
        self._raster_vector_items=[]
        self._raster_photo_refs=[]
        self._raster_item_ids=[]
        self._raster_scene_image=None
        self._raster_layer_items={}
        self.canvas.delete("all")
        self._preview_hit_regions=[]
        self._preview_hit_cells=[]
        self._current_placements=[]
        if not self.doc:
            self._view_geometry=None
            self._hide_preview_scrollbars()
            drop_hint=" or drop files here" if DND_FILES is not None else ""
            self.canvas.create_text(max(1,self.canvas.winfo_width())/2,
                max(1,self.canvas.winfo_height())/2,
                text=f"Open a Gerber file or ZIP with File → Open (Ctrl+O){drop_hint}.\n"
                     "Or create a virtual sheet with File → New (Ctrl+N).",
                fill="#59636d",font=("Segoe UI",11),justify="center",
                width=max(200,self.canvas.winfo_width()-40),tags=("empty_workspace_hint",))
            return
        _cols,_rows,gap,margin,paper,landscape,_fit=settings
        output=self._output_selected()
        if not output:
            if self.doc.source_format=="Virtual sheet":
                self.status_var.set("Empty virtual sheet — paste a template here or add Gerber files.")
                self._draw_blank_virtual_sheet(settings)
                return
            self.scale_label.set("Scale: —")
            self.status_var.set("Select at least one layer for preview and printing.")
            self._view_geometry=None
            self._hide_preview_scrollbars()
            return
        pair_on=bool(self.mirror_pair_var.get())
        mirror_bottom=bool(self.mirror_bottom_var.get())
        frame_enabled=bool(self.frame_var.get())
        crosses_enabled=bool(self.crosses_var.get())
        active_key=self._active_key()
        any_multi_col=any(self._layer_copies(k)[0]>1 for k in output)
        self.mirror_alt_check.state(["!disabled"] if (not pair_on and any_multi_col) else ["disabled"])
        if active_key:
            ac,ar=self._layer_copies(active_key)
            active_label=self.doc.layer_labels.get(active_key,active_key)
            self.grid_hint.set(
                f"Active layer «{active_label}»: {ac} × {ar}."
                +(" Each copy includes a mirrored pair." if pair_on else " Set copy counts in the Copies column.")
            )
        else:
            self.grid_hint.set("Select a layer to configure its copies.")
        pw,ph=PAPER_MM.get(paper,PAPER_MM["A4"])
        if landscape: pw,ph=ph,pw
        scale=1.0
        placements=self._compute_placements(output,gap,margin,paper,landscape)
        self._current_placements=placements
        negative_mode=any(pl.negative for pl in placements)
        overall=placements_bounds(placements)
        margins_ok=(pw-2*margin>0 and ph-2*margin>0)
        layout_fits=margins_ok and (
            overall is None or (
                overall[0]>=margin-1e-6 and overall[1]>=margin-1e-6 and
                overall[2]<=pw-margin+1e-6 and overall[3]<=ph-margin+1e-6
            )
        )
        scale_text=f"Print scale: {scale*100:.1f}% (1:1)"
        if not layout_fits:
            scale_text+=" — layout overflows sheet"
        self.scale_label.set(scale_text)
        if not margins_ok:
            self.status_var.set(f"Margins exceed {paper} dimensions.")
        elif not layout_fits:
            self.status_var.set(f"The layout exceeds {paper} at 1:1. Preview is shown with overflow; printing remains blocked until it fits.")
        elif self.doc.warnings:
            self.status_var.set("\n".join(self.doc.warnings))
        elif len(output)>1:
            self.status_var.set(f"Layers placed: {len(output)} ({len(placements)} film(s), gap {gap:g} mm)")
        else:
            only_key=next(iter(output))
            oc,orow=self._layer_copies(only_key)
            self.status_var.set(f"Photomask film: {self.doc.layer_labels.get(only_key,'')} ({oc} × {orow}, gap {gap:g} mm)")
        cw_canvas=max(1,self.canvas.winfo_width())
        ch_canvas=max(1,self.canvas.winfo_height())
        base_pxmm=max(0.05,min((cw_canvas-70)/pw,(ch_canvas-70)/ph))
        pxmm=base_pxmm*self.zoom
        self.preview_scale_mm=pxmm*scale
        pagew,pageh=pw*pxmm,ph*pxmm
        page_x=(cw_canvas-pagew)/2+self.pan_x
        page_y=(ch_canvas-pageh)/2+self.pan_y
        self._view_geometry={"pw":pw,"ph":ph,"base_pxmm":base_pxmm,"pxmm":pxmm,
                             "page_x":page_x,"page_y":page_y,"canvas_w":cw_canvas,"canvas_h":ch_canvas}
        if hasattr(self,"zoom_label"):
            self.zoom_label.set(f"{self.zoom*100:.0f}%")
        self.canvas.create_rectangle(page_x+5,page_y+5,page_x+pagew+5,page_y+pageh+5,
                                      fill="#c6cbd2",outline="")
        self.canvas.create_rectangle(page_x,page_y,page_x+pagew,page_y+pageh,
                                      fill="white",outline="#60666e",width=1)
        self.canvas.create_rectangle(page_x+margin*pxmm,page_y+margin*pxmm,
                                      page_x+(pw-margin)*pxmm,page_y+(ph-margin)*pxmm,
                                      outline="#d5d8dc",dash=(3,4))
        if self.grid_visible_var.get():
            try:
                grid_mm=max(0.1,float(self.grid_spacing_var.get().replace(",",".")))
                # Decimate only the display at low zoom; snapping retains the exact spacing.
                visible_mm=grid_mm*max(1,math.ceil(6.0/max(grid_mm*pxmm,0.1)))
                nx=min(500,int(pw/visible_mm)+1); ny=min(500,int(ph/visible_mm)+1)
                for i in range(nx+1):
                    gx=page_x+i*visible_mm*pxmm
                    if gx<=page_x+pagew:
                        self.canvas.create_line(gx,page_y,gx,page_y+pageh,fill="#edf0f3",width=1,tags=("sheet_grid",))
                for i in range(ny+1):
                    gy=page_y+i*visible_mm*pxmm
                    if gy<=page_y+pageh:
                        self.canvas.create_line(page_x,gy,page_x+pagew,gy,fill="#edf0f3",width=1,tags=("sheet_grid",))
            except (TypeError,ValueError):
                pass
        primitives_by_layer=getattr(self,"_preview_primitives_by_layer",None)
        if primitives_by_layer is None:
            # Defensive fallback for tests/legacy callers that assign doc directly.
            primitives_by_layer=_index_preview_primitives(self.doc)
            self._preview_primitives_by_layer=primitives_by_layer

        def placement_mapper(pl):
            fn=_make_preview_transform(self.doc,pl.key,pl.transform,
                                       mirror_bottom,pl.mirror_alt,pl.paired)
            def map_pt(x,y):
                tx,ty=fn(x,y)
                return page_x+tx*pxmm,page_y+(ph-ty)*pxmm
            return map_pt

        def placement_raster_tag(pl):
            cell=(pl.row,pl.col) if self._independent_grid_active(pl.key) else None
            return raster_instance_tag(pl.key,pl.paired,cell)

        # Hit-testing follows the transformed board outline/bounds.
        for pl in placements:
            map_pt=placement_mapper(pl)
            minx,miny,maxx,maxy=layer_board_bounds(self.doc,pl.key)
            hit_poly=[map_pt(x,y) for x,y in
                      ((minx,miny),(maxx,miny),(maxx,maxy),(minx,maxy))]
            self._preview_hit_regions.append((hit_poly,pl.key,pl.paired))
            self._preview_hit_cells.append((pl.row,pl.col))
            if frame_enabled and fw>0:
                frame_extent=fo+fw
                frame_poly=[map_pt(x,y) for x,y in
                    ((minx-frame_extent,miny-frame_extent),
                     (maxx+frame_extent,miny-frame_extent),
                     (maxx+frame_extent,maxy+frame_extent),
                     (minx-frame_extent,maxy+frame_extent))]
                self._preview_hit_regions.append((frame_poly,pl.key,pl.paired))
                self._preview_hit_cells.append((pl.row,pl.col))

        # Negative mask backgrounds under all primitives.
        if negative_mode:
            for pl in placements:
                if not pl.negative: continue
                map_pt=placement_mapper(pl)
                minx,miny,maxx,maxy=layer_board_bounds(self.doc,pl.key)
                bg=[map_pt(minx,miny),map_pt(maxx,miny),
                    map_pt(maxx,maxy),map_pt(minx,maxy)]
                self.canvas.create_polygon(*bg,fill="#080808",outline="",
                    tags=("mask_background",f"layer::{pl.key}",placement_raster_tag(pl)))

        ordered_for_prims=(sorted(placements,key=lambda pl:(0 if is_mask_artwork(pl.key) else 1))
                           if negative_mode else placements)
        for pl in ordered_for_prims:
            map_pt=placement_mapper(pl)
            rtag=placement_raster_tag(pl)
            tags=("primitive",f"layer::{pl.key}",rtag)
            for _source_index,p in primitives_by_layer.get(pl.key,()):
                if not p.pts:
                    continue
                white=primitive_is_white(p,bool(pl.negative))
                color="#ffffff" if white else "#080808"
                if p.kind=="circle":
                    cx,cy=p.pts[0]
                    r=abs(p.pts[1][0])
                    x,y=map_pt(cx,cy)
                    rr=r*pxmm
                    self.canvas.create_oval(x-rr,y-rr,x+rr,y+rr,
                        outline=color,fill=color if p.fill else "",
                        width=max(1,p.width*pxmm),tags=tags)
                    if p.hole_d>0:
                        hr=p.hole_d/2*pxmm
                        hole_color="#080808" if color=="#ffffff" else "#ffffff"
                        self.canvas.create_oval(x-hr,y-hr,x+hr,y+hr,
                            outline=hole_color,fill=hole_color,tags=tags)
                else:
                    coords=[]
                    for x,y in p.pts:
                        xx,yy=map_pt(x,y)
                        coords.extend((xx,yy))
                    if len(coords)>=4:
                        if p.fill:
                            self.canvas.create_polygon(*coords,outline=color,fill=color,
                                                       width=1,tags=tags)
                            if p.hole_d>0:
                                cx,cy=_polygon_centroid(p.pts)
                                xx,yy=map_pt(cx,cy)
                                rr=p.hole_d/2*pxmm
                                hole_color="#080808" if color=="#ffffff" else "#ffffff"
                                self.canvas.create_oval(xx-rr,yy-rr,xx+rr,yy+rr,
                                    outline=hole_color,fill=hole_color,tags=tags)
                        else:
                            self.canvas.create_line(*coords,fill=color,
                                width=max(1,p.width*pxmm),joinstyle="round",capstyle="round",tags=tags)

        for pl in placements:
            map_pt=placement_mapper(pl)
            rtag=placement_raster_tag(pl)
            minx,miny,maxx,maxy=layer_board_bounds(self.doc,pl.key)
            if frame_enabled and fw>0:
                frame_off=fo+fw/2
                frame=[map_pt(minx-frame_off,miny-frame_off),map_pt(maxx+frame_off,miny-frame_off),
                       map_pt(maxx+frame_off,maxy+frame_off),map_pt(minx-frame_off,maxy+frame_off)]
                frame.extend([frame[0]])
                coords=[v for xy in frame for v in xy]
                self.canvas.create_line(*coords,fill="#000000",
                    width=max(1,fw*pxmm),joinstyle="miter",tags=("frame",f"layer::{pl.key}",rtag))
            if crosses_enabled:
                mark_off=co+(fo+fw if frame_enabled and fw>0 else 0.0)
                centers=[(minx-mark_off,miny-mark_off),(maxx+mark_off,miny-mark_off),
                         (minx-mark_off,maxy+mark_off),(maxx+mark_off,maxy+mark_off)]
                for cx,cy in centers:
                    for x1,y1,x2,y2 in _cross_points(cx,cy,cs):
                        X1,Y1=map_pt(x1,y1); X2,Y2=map_pt(x2,y2)
                        self.canvas.create_line(X1,Y1,X2,Y2,fill="#000000",
                            width=max(1,cw*pxmm),tags=("registration",f"layer::{pl.key}",rtag))

        self.canvas.create_text(page_x+8,page_y+8,anchor="nw",
            text=f"{paper}  |  {self.doc.width:.2f} × {self.doc.height:.2f} mm  |  {len(output)} layer(s), {len(placements)} film(s)",
            fill="#a0a5ab",font=("Segoe UI",8))
        self._draw_measurement()
        self._update_preview_scrollbars()
        self._schedule_raster_scene_cache()

    def _grid_spacing(self):
        try:
            return max(0.1,float(self.grid_spacing_var.get().replace(",",".")))
        except (AttributeError,ValueError,TypeError):
            return 5.0

    def _toggle_measure_mode(self):
        self._measure_state=None
        if self.measure_mode_var.get():
            self.canvas.configure(cursor="crosshair")
            self.status_var.set("Ruler is on: drag from point A to point B; press Esc to exit.")
        else:
            self.canvas.configure(cursor="")
        self._draw_measurement()

    def _escape_measure_mode(self,event=None):
        if not self.measure_mode_var.get():
            return None
        self.measure_mode_var.set(False)
        self._toggle_measure_mode()
        return "break"

    def _sheet_point_at(self,x,y,clamp=False):
        v=getattr(self,"_view_geometry",None)
        if not v or v.get("pxmm",0)<=0:
            return None
        sx=(x-v["page_x"])/v["pxmm"]
        sy=v["ph"]-(y-v["page_y"])/v["pxmm"]
        if clamp:
            sx=max(0.0,min(v["pw"],sx))
            sy=max(0.0,min(v["ph"],sy))
            return sx,sy
        if 0<=sx<=v["pw"] and 0<=sy<=v["ph"]:
            return sx,sy
        return None

    def _measure_drag_start(self,event):
        point=self._sheet_point_at(event.x,event.y)
        if point is not None:
            self._measure_state={"start":point,"end":point}
            self._draw_measurement()
        return "break"

    def _measure_drag_motion(self,event):
        if getattr(self,"_measure_state",None) is None:
            return False
        point=self._sheet_point_at(event.x,event.y,clamp=True)
        if point is not None:
            self._measure_state["end"]=point
            self._draw_measurement()
        return True

    def _measure_drag_end(self,event):
        if getattr(self,"_measure_state",None) is None:
            return False
        point=self._sheet_point_at(event.x,event.y,clamp=True)
        if point is not None:
            self._measure_state["end"]=point
        start=self._measure_state["start"]
        end=self._measure_state["end"]
        self._measure_state=None
        distance=math.dist(start,end)
        if distance>=0.01:
            self._measurements.append((start,end))
            dx=end[0]-start[0]; dy=end[1]-start[1]
            self.status_var.set(f"Measurement {distance:.3f} mm  |  ΔX {dx:.3f} mm  |  ΔY {dy:.3f} mm")
        else:
            self.status_var.set("Ruler: drag farther to create a measurement.")
        self._draw_measurement()
        self.canvas.configure(cursor="crosshair" if self.measure_mode_var.get() else "")
        return True

    def _draw_active_selection(self):
        """Draw only the small selection UI independently of the artwork cache."""
        if not hasattr(self,"canvas") or not hasattr(self.canvas,"delete"):
            return
        self.canvas.delete("active_selection")
        view=getattr(self,"_view_geometry",None)
        if not view or not getattr(self,"doc",None):
            return
        key=self._active_key()
        paired=bool(self.active_mirror_copy_var.get() and self.mirror_pair_var.get())
        try:
            fw,fo,cs,co,cw=self._photo_settings()
        except (ValueError,AttributeError):
            return
        frame_on=bool(self.frame_var.get() and fw>0)
        frame_clear=(fo+fw) if frame_on else 0.0
        cross_clear=(co+frame_clear+cs/2+cw/2) if self.crosses_var.get() else 0.0
        # Keep the overlay's 5-pixel halo clear of frames/registration marks.
        pad=max(frame_clear,cross_clear,0.6)*self.preview_scale_mm+4.0
        # Each board polygon is followed by its optional frame hit polygon.
        regions=getattr(self,"_preview_hit_regions",())
        cells=getattr(self,"_preview_hit_cells",[])
        active_cell=self._active_grid_cell()
        badge_drawn=False
        for idx in range(0,len(regions),2 if frame_on else 1):
            poly,k,is_pair=regions[idx]
            if active_cell is not None and (idx>=len(cells) or cells[idx]!=active_cell):
                continue
            if k!=key or bool(is_pair)!=paired or len(poly)!=4:
                continue
            p0,p1,p2,p3=poly
            ex=(p1[0]-p0[0],p1[1]-p0[1]); ey=(p3[0]-p0[0],p3[1]-p0[1])
            lx=math.hypot(*ex); ly=math.hypot(*ey)
            if lx<1e-9 or ly<1e-9: continue
            ux,uy=ex[0]/lx,ex[1]/lx; vx,vy=ey[0]/ly,ey[1]/ly
            outline=[(p0[0]-pad*(ux+vx),p0[1]-pad*(uy+vy)),
                     (p1[0]+pad*(ux-vx),p1[1]+pad*(uy-vy)),
                     (p2[0]+pad*(ux+vx),p2[1]+pad*(uy+vy)),
                     (p3[0]+pad*(-ux+vx),p3[1]+pad*(-uy+vy))]
            coords=[v for pt in outline+[outline[0]] for v in pt]
            tags=("active_selection",)
            self.canvas.create_line(*coords,fill="#ffffff",width=5,tags=tags)
            self.canvas.create_line(*coords,fill="#0878e8",width=2,dash=(6,3),tags=tags)
            if not badge_drawn:
                left=min(x for x,y in outline); top=min(y for x,y in outline)
                badge_x=max(view["page_x"]+2,left); badge_y=max(view["page_y"]+2,top-20)
                text="ACTIVE · "+self.doc.layer_labels.get(key,key)+(" · mirrored" if paired else "")
                if active_cell is not None:
                    text+=f" · copy {active_cell[0]+1},{active_cell[1]+1}"
                text_id=self.canvas.create_text(badge_x+5,badge_y+3,anchor="nw",text=text,
                    fill="#ffffff",font=("Segoe UI",8,"bold"),tags=tags)
                box=self.canvas.bbox(text_id)
                if box:
                    bg=self.canvas.create_rectangle(box[0]-4,box[1]-2,box[2]+4,box[3]+2,
                        fill="#0878e8",outline="#0878e8",tags=tags)
                    self.canvas.tag_lower(bg,text_id)
                badge_drawn=True

    def _draw_measurement(self):
        if not hasattr(self,"canvas") or not hasattr(self.canvas,"delete"):
            return
        self.canvas.delete("measurement")
        self.canvas.delete("raster_measurement")
        self._draw_active_selection()
        v=getattr(self,"_view_geometry",None)
        if not v:
            return
        pairs=list(getattr(self,"_measurements",[]))
        live=getattr(self,"_measure_state",None)
        if live is not None:
            pairs.append((live["start"],live["end"]))
        if not pairs:
            self._raster_measurement_photo=None
            return
        if Image is not None and ImageDraw is not None and ImageTk is not None:
            try:
                width=max(1,int(self.canvas.winfo_width()))
                height=max(1,int(self.canvas.winfo_height()))
                scale=2
                overlay=Image.new("RGBA",(width*scale,height*scale),(0,0,0,0))
                draw=ImageDraw.Draw(overlay)
                try: font=ImageFont.load_default(size=20)
                except TypeError: font=ImageFont.load_default()
                for index,(start,end) in enumerate(pairs,1):
                    x1=(v["page_x"]+start[0]*v["pxmm"])*scale
                    y1=(v["page_y"]+(v["ph"]-start[1])*v["pxmm"])*scale
                    x2=(v["page_x"]+end[0]*v["pxmm"])*scale
                    y2=(v["page_y"]+(v["ph"]-end[1])*v["pxmm"])*scale
                    dx=end[0]-start[0]; dy=end[1]-start[1]
                    distance=math.hypot(dx,dy)
                    is_live=live is not None and index==len(pairs)
                    if is_live:
                        length=math.hypot(x2-x1,y2-y1)
                        if length>0:
                            ux=(x2-x1)/length; uy=(y2-y1)/length
                            pos=0.0
                            while pos<length:
                                stop=min(length,pos+10.0)
                                draw.line((x1+ux*pos,y1+uy*pos,x1+ux*stop,y1+uy*stop),
                                          fill=(214,39,40,255),width=4)
                                pos+=16.0
                    else:
                        draw.line((x1,y1,x2,y2),fill=(214,39,40,255),width=4)
                    for x,y,label in ((x1,y1,"A"),(x2,y2,"B")):
                        r=8*scale/2
                        draw.ellipse((x-r,y-r,x+r,y+r),fill=(214,39,40,255),
                                     outline=(255,255,255,255),width=2)
                        draw.text((x+14,y-14),label,font=font,fill=(168,25,25,255),stroke_width=2,
                                  stroke_fill=(255,255,255,230))
                    prefix="" if is_live else f"{index}: "
                    label=f"{prefix}{distance:.3f} mm  (ΔX {dx:.2f}, ΔY {dy:.2f})"
                    lx=(x1+x2)/2; ly=(y1+y2)/2-24*scale
                    draw.text((lx,ly),label,font=font,fill=(168,25,25,255),anchor="ms",
                              stroke_width=2,stroke_fill=(255,255,255,230))
                overlay=overlay.resize((width,height),Image.Resampling.LANCZOS)
                photo=ImageTk.PhotoImage(overlay,master=self.canvas)
                self.canvas.create_image(0,0,anchor="nw",image=photo,tags=("raster_measurement",))
                self._raster_measurement_photo=photo
                return
            except Exception:
                self._raster_measurement_photo=None
        # Keep measurement usable in the dependency-free vector preview.
        for index,(start,end) in enumerate(pairs,1):
            x1=v["page_x"]+start[0]*v["pxmm"]; y1=v["page_y"]+(v["ph"]-start[1])*v["pxmm"]
            x2=v["page_x"]+end[0]*v["pxmm"]; y2=v["page_y"]+(v["ph"]-end[1])*v["pxmm"]
            live_now=live is not None and index==len(pairs)
            self.canvas.create_line(x1,y1,x2,y2,fill="#d62728",width=2,
                                    dash=(5,3) if live_now else (),tags=("measurement",))
            for x,y,label in ((x1,y1,"A"),(x2,y2,"B")):
                self.canvas.create_oval(x-4,y-4,x+4,y+4,fill="#d62728",outline="white",tags=("measurement",))
                self.canvas.create_text(x+7,y-7,text=label,fill="#a81919",anchor="sw",tags=("measurement",))
            dx=end[0]-start[0];dy=end[1]-start[1]
            prefix="" if live_now else f"{index}: "
            self.canvas.create_text((x1+x2)/2,(y1+y2)/2-12,
                text=f"{prefix}{math.hypot(dx,dy):.3f} mm  (ΔX {dx:.2f}, ΔY {dy:.2f})",
                fill="#a81919",tags=("measurement",))

    def clear_measurement(self):
        self._measurements=[]
        self._measure_state=None
        if hasattr(self,"canvas"):
            self.canvas.delete("measurement")
            self.canvas.delete("raster_measurement")

    def _schedule_redraw(self):
        if self._pending_redraw is None:
            self._pending_redraw=self.root.after(20,self._run_scheduled_redraw)

    def _run_scheduled_redraw(self):
        self._pending_redraw=None
        self.redraw()

    def fit_view(self):
        # Reuse the raster when possible; fit is just a zoom and a pan.
        view=getattr(self,"_view_geometry",None)
        if view and getattr(self,"_raster_mode",None)=="scene":
            self._zoom_at(1.0/self.zoom,view["canvas_w"]/2,view["canvas_h"]/2)
            dx=-self.pan_x; dy=-self.pan_y
            self.pan_x=self.pan_y=0.0
            if dx or dy:
                self._move_raster_scene(dx,dy)
                view["page_x"]+=dx; view["page_y"]+=dy
                self._shift_preview_hit_regions(dx,dy)
            self._draw_measurement()
            self._update_preview_scrollbars()
            self._schedule_vector_restore(220)
            return
        self.zoom=1.0
        self.pan_x=0.0
        self.pan_y=0.0
        self.redraw()

    def _clamp_view_pan(self):
        view=getattr(self,"_view_geometry",None)
        if not view:
            return
        page_w=view["pw"]*view["base_pxmm"]*self.zoom
        page_h=view["ph"]*view["base_pxmm"]*self.zoom
        center_x=(view["canvas_w"]-page_w)/2
        center_y=(view["canvas_h"]-page_h)/2
        page_x=center_x+self.pan_x
        page_y=center_y+self.pan_y
        min_x=min(0.0,view["canvas_w"]-page_w)
        max_x=max(0.0,view["canvas_w"]-page_w)
        min_y=min(0.0,view["canvas_h"]-page_h)
        max_y=max(0.0,view["canvas_h"]-page_h)
        page_x=max(min_x,min(max_x,page_x))
        page_y=max(min_y,min(max_y,page_y))
        self.pan_x=page_x-center_x
        self.pan_y=page_y-center_y

    def _step_zoom(self,factor):
        if self.canvas.winfo_width()<=1:
            return
        self._zoom_at(factor,self.canvas.winfo_width()/2,self.canvas.winfo_height()/2)

    def _mouse_zoom(self,event):
        delta=getattr(event,"delta",0)
        if delta:
            self._zoom_at(1.15 if delta>0 else 1/1.15,event.x,event.y)
        return "break"

    def _zoom_at(self,factor,x,y):
        if self.doc is None:
            return
        if self._raster_mode and self._raster_mode!="scene":
            self._restore_vector_preview()
        old=self._view_geometry
        old_zoom=self.zoom
        new_zoom=max(0.10,min(8.0,self.zoom*factor))
        if abs(new_zoom-old_zoom)<1e-12:
            return
        if not old or old.get("pxmm",0)<=0:
            self.zoom=new_zoom
            self.redraw()
            return
        if not self._begin_raster_scene():
            self.zoom=new_zoom
            self.redraw()
            return

        old_page_x,old_page_y=old["page_x"],old["page_y"]
        old_scale=old["pxmm"]
        anchor_x=(x-old_page_x)/old_scale
        anchor_y=(y-old_page_y)/old_scale
        self.zoom=new_zoom
        cw=max(1,self.canvas.winfo_width())
        ch=max(1,self.canvas.winfo_height())
        pw=old["pw"]; ph=old["ph"]
        base=old["base_pxmm"]
        new_scale=base*self.zoom
        centered_x=(cw-pw*new_scale)/2
        centered_y=(ch-ph*new_scale)/2
        self.pan_x=x-anchor_x*new_scale-centered_x
        self.pan_y=y-anchor_y*new_scale-centered_y
        self._clamp_view_pan()
        new_page_x=centered_x+self.pan_x
        new_page_y=centered_y+self.pan_y
        direct_page_x=x+(old_page_x-x)*(new_zoom/old_zoom)
        direct_page_y=y+(old_page_y-y)*(new_zoom/old_zoom)
        correction_x=new_page_x-direct_page_x
        correction_y=new_page_y-direct_page_y
        ratio=new_zoom/old_zoom
        if not self._rescale_raster_scene(ratio,x,y,correction_x,correction_y):
            self.redraw()
            return
        old_hit_regions=getattr(self,"_preview_hit_regions",())
        for polygon,_key,_paired in old_hit_regions:
            for index,(px,py) in enumerate(polygon):
                polygon[index]=(x+(px-x)*ratio+correction_x,
                                y+(py-y)*ratio+correction_y)
        old["pxmm"]=new_scale
        old["page_x"]=new_page_x
        old["page_y"]=new_page_y
        old["canvas_w"]=cw
        old["canvas_h"]=ch
        self.preview_scale_mm*=ratio
        self._draw_measurement()
        if hasattr(self,"zoom_label"):
            self.zoom_label.set(f"{self.zoom*100:.0f}%")
        self._update_preview_scrollbars()
        self._schedule_vector_restore(220)

    def _raster_color(self,value):
        if not value:
            return None
        try:
            return ImageColor.getcolor(value,"RGBA")
        except Exception:
            return None

    def _raster_font(self,item,options,scale=1.0):
        size=9
        bold=False
        family="Arial"
        try:
            import tkinter.font as tkfont
            actual=tkfont.Font(root=self.canvas,font=options.get("font",("TkDefaultFont",9))).actual()
            family=actual.get("family",family)
            size=max(6,int(round(abs(int(actual.get("size",9)))*scale)))
            bold=actual.get("weight")=="bold"
        except Exception:
            pass
        candidates=[]
        family_key=family.lower().replace(" ","")
        if sys.platform.startswith("win"):
            base=Path(os.environ.get("WINDIR",r"C:\\Windows"))/"Fonts"
            candidates += [base/({"segoeui":"segoeui.ttf","arial":"arial.ttf"}.get(family_key,"arial.ttf")),
                           base/("arialbd.ttf" if bold else "arial.ttf")]
        elif sys.platform=="darwin":
            candidates += [Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
                           Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf") if bold else Path("/System/Library/Fonts/Supplemental/Arial.ttf")]
        else:
            candidates += [Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
                           Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf")]
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return ImageFont.truetype(str(candidate),size=size)
            except Exception:
                pass
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()

    def _draw_raster_miter_line(self,draw,points,color,width):
        if len(points)<2:
            return
        closed=len(points)>2 and points[0]==points[-1]
        vertices=points[:-1] if closed else points
        pairs=list(zip(points,points[1:]))
        for first,second in pairs:
            draw.line((first,second),fill=color,width=width)
        # Tk's miter join extends the outside corner to the intersection of the
        # two offset strokes. Add that wedge instead of PIL's rounded default.
        indices=range(len(vertices)) if closed else range(1,len(vertices)-1)
        radius=max(0.5,width/2.0)
        for index in indices:
            vertex=vertices[index]
            previous=vertices[(index-1)%len(vertices)]
            following=vertices[(index+1)%len(vertices)]
            len1=math.dist(previous,vertex); len2=math.dist(vertex,following)
            if len1<1e-9 or len2<1e-9:
                continue
            d1=((vertex[0]-previous[0])/len1,(vertex[1]-previous[1])/len1)
            d2=((following[0]-vertex[0])/len2,(following[1]-vertex[1])/len2)
            cross=d1[0]*d2[1]-d1[1]*d2[0]
            if abs(cross)<1e-9:
                continue
            sign=-1.0 if cross>0 else 1.0
            n1=(-d1[1]*sign,d1[0]*sign)
            n2=(-d2[1]*sign,d2[0]*sign)
            p1=(vertex[0]+n1[0]*radius,vertex[1]+n1[1]*radius)
            p2=(vertex[0]+n2[0]*radius,vertex[1]+n2[1]*radius)
            t=((p2[0]-p1[0])*d2[1]-(p2[1]-p1[1])*d2[0])/cross
            miter=(p1[0]+t*d1[0],p1[1]+t*d1[1])
            if math.dist(vertex,miter)<=max(width*10.0,1.0):
                draw.polygon((vertex,p1,miter,p2),fill=color)

    def _raster_item_options(self,item,kind):
        cget=self.canvas.itemcget
        if kind=="line":
            return {
                "fill":cget(item,"fill"),
                "width":cget(item,"width"),
                "joinstyle":cget(item,"joinstyle"),
                "capstyle":cget(item,"capstyle"),
            }
        if kind in ("polygon","rectangle","oval"):
            return {
                "fill":cget(item,"fill"),
                "outline":cget(item,"outline"),
                "width":cget(item,"width"),
            }
        if kind=="text":
            return {
                "text":cget(item,"text"),
                "fill":cget(item,"fill"),
                "font":cget(item,"font"),
                "justify":cget(item,"justify"),
            }
        return {}

    def _draw_raster_item(self,draw,item,options,kind=None,coords=None,bbox=None,scale=1.0,view=None,origin_offset=(0.0,0.0)):
        if kind is None:
            kind=self.canvas.type(item)
        if coords is None:
            coords=self.canvas.coords(item) or []
        if not coords:
            return
        ox,oy=origin_offset
        pts=[]
        for i in range(0,len(coords)-1,2):
            x,y=float(coords[i]),float(coords[i+1])
            if view is not None:
                zoom,pan_x,pan_y,cw,ch=view
                x=(cw/2.0+(x-cw/2.0-pan_x)/zoom)
                y=(ch/2.0+(y-ch/2.0-pan_y)/zoom)
            pts.append((x*scale-ox,y*scale-oy))
        if not pts:
            return
        fill=self._raster_color(options.get("fill",""))
        outline=self._raster_color(options.get("outline",""))
        try:
            width_scale=scale/(view[0] if view is not None else 1.0)
            width=max(1,int(round(float(options.get("width",1) or 1)*width_scale)))
        except (TypeError,ValueError):
            width=1
        if kind=="line":
            color=fill or outline
            if color:
                join=(options.get("joinstyle","") or "round").lower()
                cap=(options.get("capstyle","") or "butt").lower()
                if join=="miter":
                    self._draw_raster_miter_line(draw,pts,color,width)
                else:
                    try:
                        draw.line(pts,fill=color,width=width,joint="curve" if join in ("round","curve") else None)
                    except TypeError:
                        draw.line(pts,fill=color,width=width)
                if cap=="round" and len(pts)>=2 and pts[0]!=pts[-1]:
                    radius=width/2.0
                    for cx,cy in (pts[0],pts[-1]):
                        draw.ellipse((cx-radius,cy-radius,cx+radius,cy+radius),fill=color)
        elif kind in ("polygon","rectangle","oval"):
            if kind=="polygon":
                if fill: draw.polygon(pts,fill=fill)
                if outline: draw.line(pts+[pts[0]],fill=outline,width=width,joint="curve")
            elif kind=="rectangle":
                box=(min(x for x,y in pts),min(y for x,y in pts),max(x for x,y in pts),max(y for x,y in pts))
                draw.rectangle(box,fill=fill,outline=outline,width=width)
            else:
                box=(min(x for x,y in pts),min(y for x,y in pts),max(x for x,y in pts),max(y for x,y in pts))
                draw.ellipse(box,fill=fill,outline=outline,width=width)
        elif kind=="text":
            text=options.get("text","")
            color=fill or outline
            if not text or not color:
                return
            if bbox is False:
                box=None
            elif bbox is not None:
                box=bbox
            else:
                try:
                    box=self.canvas.bbox(item)
                except Exception:
                    box=None
            if box:
                x,y=float(box[0]),float(box[1])
                if view is not None:
                    zoom,pan_x,pan_y,cw,ch=view
                    x=cw/2.0+(x-cw/2.0-pan_x)/zoom
                    y=ch/2.0+(y-ch/2.0-pan_y)/zoom
                x,y=x*scale-ox,y*scale-oy
            else:
                x,y=pts[0]
            font_scale=scale/(view[0] if view is not None else 1.0)
            font=self._raster_font(item,options,font_scale)
            justify=options.get("justify","left") or "left"
            draw.multiline_text((x,y),text,font=font,fill=color,spacing=1,align=justify)

    def _install_raster_images(self,images,mode):
        if not images:
            return False
        photos=[]
        try:
            for image,_x,_y,_tags in images:
                photos.append(ImageTk.PhotoImage(image,master=self.canvas))
        except Exception as exc:
            self._raster_install_error=repr(exc)
            return False
        # Keep the old Tk PhotoImages alive until their Canvas items have been
        # hidden/deleted. Releasing them before itemconfigure("all") causes a
        # TclError on Tk and retries a full raster build on every mouse event.
        # Deliberately unused name: holds the previous PhotoImage list alive until the canvas items are replaced.
        old_refs=getattr(self,"_raster_photo_refs",[])  # noqa: F841
        old_ids=list(getattr(self,"_raster_item_ids",[]))
        old_mode=getattr(self,"_raster_mode",None)
        previous_items=list(self.canvas.find_all())
        new_ids=[]
        try:
            self.canvas.itemconfigure("all",state="hidden")
            for (image,x,y,tags),photo in zip(images,photos):
                new_ids.append(self.canvas.create_image(x,y,anchor="nw",image=photo,tags=tags))
        except Exception as exc:
            self._raster_install_error=repr(exc)
            for item in new_ids:
                try: self.canvas.delete(item)
                except Exception: pass
            # Restore the previous visible raster, or the vectors when this
            # was the initial scene install. Keep old refs and mode intact.
            if old_mode and old_ids:
                for item in old_ids:
                    try: self.canvas.itemconfigure(item,state="normal")
                    except Exception: pass
            else:
                try: self.canvas.itemconfigure("all",state="normal")
                except Exception: pass
            return False
        for item in old_ids:
            try: self.canvas.delete(item)
            except Exception: pass
        self._raster_vector_items=[item for item in previous_items if item not in old_ids]
        self._raster_photo_refs=photos
        self._raster_item_ids=new_ids
        self._raster_mode=mode
        self._raster_install_error=None
        return True

    def _begin_raster_scene(self):
        if not hasattr(self,"canvas"):
            return False
        if getattr(self,"_raster_mode",None)=="scene":
            if getattr(self,"_raster_quality_refresh_pending",False):
                self._cancel_raster_cache()
                self._raster_quality_refresh_pending=False
            return True
        if Image is None or ImageTk is None:
            return False
        if getattr(self,"_raster_mode",None):
            self._clear_raster_state()
            self.redraw()
        try:
            size=(self.canvas.winfo_width(),self.canvas.winfo_height())
        except Exception:
            return False
        cached=getattr(self,"_raster_scene_cache",None)
        if cached is None or getattr(self,"_raster_scene_view_size",None)!=size:
            # Never serialize thousands of Tk items on mouse-down. Keep the
            # vectors responsive and discard a partial cache that could capture
            # a mixture of pre- and post-motion coordinates.
            self._cancel_raster_cache()
            return False
        self._cancel_raster_cache()
        snapshot=cached.copy()
        transform=getattr(self,"_raster_scene_transform",(0.5,0.0,0.0))
        preview=self._transform_raster_to_view(snapshot,size,transform,Image.Resampling.BICUBIC)
        if not self._install_raster_images([(preview,0,0,("raster_preview",))],"scene"):
            return False
        self._raster_scene_image=snapshot
        self._raster_rendered_image=preview
        self._raster_rendered_transform=transform
        self._raster_pending_resample=None
        self._draw_measurement()
        return True

    def _begin_raster_layers(self,keys,paired,cell=None):
        if Image is None or ImageTk is None or not hasattr(self,"canvas"):
            return False
        try:
            size=(self.canvas.winfo_width(),self.canvas.winfo_height())
        except Exception:
            return False
        scene=getattr(self,"_raster_scene_cache",None)
        if scene is None or getattr(self,"_raster_scene_view_size",None)!=size:
            # A live layer drag changes Canvas coordinates; never finish a
            # partially captured cache from a mixture of positions.
            self._cancel_raster_cache()
            return False
        self._cancel_raster_cache()
        instance_tags=[raster_instance_tag(key,paired,cell) for key in keys]
        transform=getattr(self,"_raster_scene_transform",(0.5,0.0,0.0))
        factor,left_view,top_view=transform
        target_tags=set(instance_tags)
        base_canonical=self._raster_static_cache.copy() if self._raster_static_cache is not None else scene.copy()
        origins=getattr(self,"_raster_instance_origins",{})
        for other_tag in self._raster_instance_order:
            if other_tag not in target_tags:
                other=self._raster_instance_cache.get(other_tag)
                if other is not None:
                    ox,oy=origins.get(other_tag,(0,0))
                    self._paste_raster_clipped(base_canonical,other,ox,oy)
        base=self._transform_raster_to_view(base_canonical,size,transform,Image.Resampling.BICUBIC)
        images=[(base,0,0,("raster_preview","raster_base"))]
        layer_sources={}
        for key,tag in zip(keys,instance_tags):
            source_layer=self._raster_instance_cache.get(tag)
            bbox=self._raster_instance_bounds.get(tag)
            if source_layer is None or bbox is None:
                continue
            inst_ox,inst_oy=origins.get(tag,(0,0))
            pad=max(2,int(math.ceil(3.0/max(factor,0.05))))
            left=max(0,bbox[0]-pad); top=max(0,bbox[1]-pad)
            right=min(source_layer.width,bbox[2]+pad); bottom=min(source_layer.height,bbox[3]+pad)
            canonical_crop=source_layer.crop((left,top,right,bottom))
            out_w=max(1,int(round(canonical_crop.width*factor)))
            out_h=max(1,int(round(canonical_crop.height*factor)))
            cropped=canonical_crop.resize((out_w,out_h),Image.Resampling.LANCZOS)
            canon_x=inst_ox+left; canon_y=inst_oy+top
            screen_left=left_view+canon_x*factor
            screen_top=top_view+canon_y*factor
            current_transform=self._manual_transform(key,paired,cell)
            layer_sources[tag]={"image":cropped,"canonical_image":canonical_crop,
                                "canonical_origin":(canon_x,canon_y),"origin":(screen_left,screen_top),
                                "center":self._instance_screen_center(key,paired,cell),
                                "base_angle":current_transform.angle_deg,
                                "base_transform":current_transform,
                                "view_transform":transform}
            images.append((cropped,screen_left,screen_top,("raster_preview","raster_layer",tag)))
        if len(images)<2:
            return False
        if not self._install_raster_images(images,"layers"):
            return False
        self._raster_base_image=base
        self._raster_layer_items={}
        # Items are created in the same order as images; base occupies index 0.
        for offset,(tag,source) in enumerate(layer_sources.items(),1):
            self._raster_layer_items[tag]={"item":self._raster_item_ids[offset],
                                           "source":source["image"],
                                           "canonical_source":source["canonical_image"],
                                           "canonical_origin":source["canonical_origin"],
                                           "view_transform":source["view_transform"],
                                           "center":source["center"],
                                           "origin":source["origin"],
                                           "base_angle":source["base_angle"],
                                           "base_transform":source["base_transform"],
                                           "current_image":source["image"],
                                           "photo":self._raster_photo_refs[offset]}
        self._draw_measurement()
        return True

    def _instance_screen_center(self,key,paired,cell=None):
        regions=getattr(self,"_preview_hit_regions",())
        cells=getattr(self,"_preview_hit_cells",())
        for idx in range(len(regions)-1,-1,-1):
            polygon,layer,is_pair=regions[idx]
            if layer==key and bool(is_pair)==bool(paired) and polygon and (cell is None or (idx<len(cells) and cells[idx]==cell)):
                return (sum(x for x,y in polygon)/len(polygon),
                        sum(y for x,y in polygon)/len(polygon))
        view=getattr(self,"_view_geometry",None) or {}
        return (view.get("canvas_w",1)/2,view.get("canvas_h",1)/2)

    def _flush_raster_frame(self):
        pending=getattr(self,"_raster_frame_after",None)
        if pending is not None:
            try: self.root.after_cancel(pending)
            except Exception: pass
            self._raster_frame_after=None
            self._render_pending_raster_frame()

    def _cancel_raster_frame(self):
        pending=getattr(self,"_raster_frame_after",None)
        if pending is not None:
            try: self.root.after_cancel(pending)
            except Exception: pass
        self._raster_frame_after=None
        self._raster_pending_resample=None
        self._raster_pending_layer_moves={}
        self._raster_pending_rotation=None

    def _queue_raster_frame(self,resample=None):
        if self._raster_mode=="scene":
            if resample is not None and (self._raster_pending_resample is None or
                    resample==Image.Resampling.BICUBIC):
                self._raster_pending_resample=resample
        if self._raster_frame_after is None:
            # Moving an existing Tk image is cheap; target ~60 Hz. Full-scene
            # resampling and arbitrary rotations stay capped at ~30 Hz.
            delay=16 if self._raster_mode=="layers" and self._raster_pending_rotation is None else 33
            self._raster_frame_after=self.root.after(delay,self._render_pending_raster_frame)

    def _queue_raster_layer_move(self,item,dx,dy):
        old=self._raster_pending_layer_moves.get(item,(0.0,0.0))
        self._raster_pending_layer_moves[item]=(old[0]+dx,old[1]+dy)
        self._queue_raster_frame()

    def _queue_raster_layer_rotation(self,state):
        self._raster_pending_rotation=state
        self._queue_raster_frame()

    def _render_pending_raster_frame(self):
        self._raster_frame_after=None
        if self._raster_mode=="scene":
            factor,left,top=self._raster_scene_transform
            resample=self._raster_pending_resample or Image.Resampling.NEAREST
            self._raster_pending_resample=None
            self._render_raster_scene(factor,left,top,resample)
            self._update_preview_scrollbars()
        elif self._raster_mode=="layers":
            moves=self._raster_pending_layer_moves
            self._raster_pending_layer_moves={}
            for item,(dx,dy) in moves.items():
                self.canvas.move(item,dx,dy)
            state=self._raster_pending_rotation
            self._raster_pending_rotation=None
            if state is not None:
                self._rotate_raster_layers(state)

    def _move_raster_scene(self,dx,dy):
        if self._raster_mode!="scene":
            if not self._begin_raster_scene():
                return False
        factor,left,top=self._raster_scene_transform
        self._raster_scene_transform=(factor,left+dx,top+dy)
        # Coalesce high-rate motion events into a maximum ~30 Hz raster refresh.
        self._queue_raster_frame(Image.Resampling.NEAREST)
        return True

    def _transform_raster_to_view(self,image,size,transform,resample=None):
        if resample is None: resample=Image.Resampling.BICUBIC
        factor,left,top=transform
        inv=1.0/max(factor,1e-12)
        coeffs=(inv,0.0,-left*inv,0.0,inv,-top*inv)
        return image.transform(size,Image.Transform.AFFINE,coeffs,
            resample=resample,fillcolor=(0,0,0,0))

    def _render_raster_scene(self,factor,left,top,resample=None):
        if resample is None: resample=Image.Resampling.BICUBIC
        if self._raster_mode!="scene" or self._raster_scene_image is None:
            return False
        # Re-sample only the viewport from the original (fit-view) snapshot.
        # Thus repeated zooms/pans stay viewport-sized and don't allocate a
        # gigantic bitmap at high magnification.
        width=max(1,int(self.canvas.winfo_width()))
        height=max(1,int(self.canvas.winfo_height()))
        inv=1.0/factor
        coeffs=(inv,0.0,-left*inv,0.0,inv,-top*inv)
        preview=self._raster_scene_image.transform((width,height),Image.Transform.AFFINE,
            coeffs,resample=resample,fillcolor=(0,0,0,0))
        photo=ImageTk.PhotoImage(preview,master=self.canvas)
        # A redraw, interrupted raster install, or stale after() callback may
        # leave scene mode active after its Canvas image item was removed.
        # Recreate the raster item rather than indexing an empty/stale list.
        try:
            item=self._raster_item_ids[0]
            self.canvas.itemconfigure(item,image=photo)
            self.canvas.coords(item,0,0)
            if self._raster_photo_refs:
                self._raster_photo_refs[0]=photo
            else:
                self._raster_photo_refs=[photo]
        except (IndexError,tk.TclError):
            if not self._install_raster_images([(preview,0,0,("raster_preview",))],"scene"):
                return False
            self._draw_measurement()
        self._raster_rendered_image=preview
        self._raster_rendered_transform=(factor,left,top)
        return True

    def _rescale_raster_scene(self,factor,x,y,correction_x=0.0,correction_y=0.0):
        if self._raster_mode!="scene" or self._raster_scene_image is None:
            return False
        old_factor,left,top=self._raster_scene_transform
        new_factor=old_factor*factor
        new_left=x+(left-x)*factor+correction_x
        new_top=y+(top-y)*factor+correction_y
        self._raster_scene_transform=(new_factor,new_left,new_top)
        self._queue_raster_frame(Image.Resampling.BICUBIC)
        return True

    def _rotate_raster_layers(self,state):
        store=self.mirror_transforms if state.get("paired") else self.layer_transforms
        for key in state["targets"]:
            tag=raster_instance_tag(key,state['paired'],state.get('cell'))
            layer=self._raster_layer_items.get(tag)
            if not layer:
                continue
            current=self._manual_transform(key,state.get("paired",False),state.get("cell")) if state.get("cell") is not None else store.get(key,state["starts"][key])
            angle=current.angle_deg-layer["base_angle"]
            if state.get("paired"): angle=-angle
            cx,cy=layer["center"]
            left,top=layer["origin"]
            source=layer["source"]
            cosine=math.cos(math.radians(angle))
            sine=math.sin(math.radians(angle))
            corners=[]
            for px,py in ((left,top),(left+source.width,top),
                          (left+source.width,top+source.height),(left,top+source.height)):
                dx,dy=px-cx,py-cy
                corners.append((cx+dx*cosine+dy*sine,cy-dx*sine+dy*cosine))
            out_left=math.floor(min(x for x,y in corners))-2
            out_top=math.floor(min(y for x,y in corners))-2
            out_right=math.ceil(max(x for x,y in corners))+2
            out_bottom=math.ceil(max(y for x,y in corners))+2
            out_w=max(1,out_right-out_left); out_h=max(1,out_bottom-out_top)
            coeffs=(cosine,-sine,
                    cosine*(out_left-cx)-sine*(out_top-cy)+cx-left,
                    sine,cosine,
                    sine*(out_left-cx)+cosine*(out_top-cy)+cy-top)
            rotated=source.transform((out_w,out_h),Image.Transform.AFFINE,coeffs,
                resample=Image.Resampling.BICUBIC,fillcolor=(0,0,0,0))
            photo=ImageTk.PhotoImage(rotated,master=self.canvas)
            self.canvas.itemconfigure(layer["item"],image=photo)
            self.canvas.coords(layer["item"],out_left,out_top)
            layer["photo"]=photo
            layer["current_image"]=rotated

    @staticmethod
    def _paste_raster_clipped(destination,image,left,top):
        left=int(round(left)); top=int(round(top))
        x0=max(0,left); y0=max(0,top)
        x1=min(destination.width,left+image.width); y1=min(destination.height,top+image.height)
        if x1<=x0 or y1<=y0:
            return
        crop=image.crop((x0-left,y0-top,x1-left,y1-top))
        destination.alpha_composite(crop,(x0,y0))

    @staticmethod
    def _rotate_raster_crop(source,origin,center,angle):
        if abs(angle)<1e-12:
            return source,origin
        left,top=origin; cx,cy=center
        cosine=math.cos(math.radians(angle)); sine=math.sin(math.radians(angle))
        corners=[]
        for px,py in ((left,top),(left+source.width,top),
                      (left+source.width,top+source.height),(left,top+source.height)):
            dx,dy=px-cx,py-cy
            corners.append((cx+dx*cosine+dy*sine,cy-dx*sine+dy*cosine))
        out_left=math.floor(min(x for x,y in corners))-2
        out_top=math.floor(min(y for x,y in corners))-2
        out_right=math.ceil(max(x for x,y in corners))+2
        out_bottom=math.ceil(max(y for x,y in corners))+2
        out_w=max(1,out_right-out_left); out_h=max(1,out_bottom-out_top)
        coeffs=(cosine,-sine,
                cosine*(out_left-cx)-sine*(out_top-cy)+cx-left,
                sine,cosine,
                sine*(out_left-cx)+cosine*(out_top-cy)+cy-top)
        rotated=source.transform((out_w,out_h),Image.Transform.AFFINE,coeffs,
            resample=Image.Resampling.BICUBIC,fillcolor=(0,0,0,0))
        return rotated,(out_left,out_top)

    def _commit_raster_layers(self):
        if self._raster_mode!="layers" or self._raster_static_cache is None:
            return False
        self._flush_raster_frame()
        transform=getattr(self,"_raster_scene_transform",(0.5,0.0,0.0))
        factor,left_view,top_view=transform
        canonical_size=self._raster_static_cache.size
        pending={}
        for tag,layer in self._raster_layer_items.items():
            key,paired,cell=decode_raster_instance_tag(tag)
            current=self._manual_transform(key,paired,cell)
            base=layer["base_transform"]
            center_screen=layer["center"]
            center_source=((center_screen[0]-left_view)/factor,
                           (center_screen[1]-top_view)/factor)
            try:
                canonical_image,origin=self._rotate_raster_crop(
                    layer["canonical_source"],layer["canonical_origin"],center_source,
                    (base.angle_deg-current.angle_deg) if paired else (current.angle_deg-base.angle_deg))
            except MemoryError:
                self.redraw(); self._cancel_raster_cache()
                self._fallback_to_vector_preview("Not enough memory to preserve the moved template")
                return False
            dx=(current.dx-base.dx)*self.preview_scale_mm/factor
            dy=-(current.dy-base.dy)*self.preview_scale_mm/factor
            pending[tag]=(canonical_image,(origin[0]+dx,origin[1]+dy))
        # Expand the shared canonical scene before committing any portion of a
        # film outside it. All instance and background images must move by the
        # same amount, and the viewport transform must compensate for that move.
        minx=miny=0; maxx,maxy=canonical_size
        for image,(x,y) in pending.values():
            box=image.getbbox()
            if box:
                x=int(round(x)); y=int(round(y))
                minx=min(minx,x+box[0]); miny=min(miny,y+box[1])
                maxx=max(maxx,x+box[2]); maxy=max(maxy,y+box[3])
        if minx<0 or miny<0 or maxx>canonical_size[0] or maxy>canonical_size[1]:
            shift_x=-minx; shift_y=-miny
            new_size=(maxx-minx,maxy-miny)
            # Only the static background bitmap expands; cropped instances shift in O(1).
            estimate=(canonical_size[0]*canonical_size[1]+new_size[0]*new_size[1])*4*3
            if estimate>RASTER_CACHE_LIMIT_BYTES:
                # Rebuild from the exact model and let the normal cache budget
                # choose vector fallback rather than silently clipping artwork.
                self.redraw()
                return False
            try:
                new_static=Image.new("RGBA",new_size,(0,0,0,0))
                new_static.alpha_composite(self._raster_static_cache,(shift_x,shift_y))
            except MemoryError:
                self.redraw(); self._cancel_raster_cache()
                self._fallback_to_vector_preview("Not enough memory to preserve the moved template")
                return False
            self._raster_static_cache=new_static
            for otag,(ox,oy) in list(self._raster_instance_origins.items()):
                self._raster_instance_origins[otag]=(ox+shift_x,oy+shift_y)
            canonical_size=new_size
            left_view-=shift_x*factor; top_view-=shift_y*factor
            transform=(factor,left_view,top_view)
            self._raster_scene_transform=transform
            pending={tag:(image,(origin[0]+shift_x,origin[1]+shift_y))
                     for tag,(image,origin) in pending.items()}
        for tag,(image,origin) in pending.items():
            box=image.getbbox()
            if box:
                cx0=max(0,box[0]-2); cy0=max(0,box[1]-2)
                cx1=min(image.width,box[2]+2); cy1=min(image.height,box[3]+2)
                cropped=image.crop((cx0,cy0,cx1,cy1))
                self._raster_instance_cache[tag]=cropped
                self._raster_instance_origins[tag]=(int(round(origin[0]))+cx0,int(round(origin[1]))+cy0)
                self._raster_instance_bounds[tag]=cropped.getbbox()
            else:
                self._raster_instance_cache[tag]=image
                self._raster_instance_origins[tag]=(int(round(origin[0])),int(round(origin[1])))
                self._raster_instance_bounds[tag]=None
        scene=self._raster_static_cache.copy()
        for tag in self._raster_instance_order:
            image=self._raster_instance_cache.get(tag)
            if image is not None:
                ox,oy=self._raster_instance_origins.get(tag,(0,0))
                self._paste_raster_clipped(scene,image,ox,oy)
        self._raster_scene_cache=scene
        self._raster_scene_image=scene
        self._raster_scene_cache_size=scene.size
        view_size=getattr(self,"_raster_scene_view_size",None)
        if view_size is None:
            view_size=(self.canvas.winfo_width(),self.canvas.winfo_height())
        preview=self._transform_raster_to_view(scene,view_size,transform,Image.Resampling.BICUBIC)
        try:
            self.canvas.delete("raster_preview")
            photo=ImageTk.PhotoImage(preview,master=self.canvas)
            # Hide the old vectors with one Tcl command, not thousands of
            # per-item calls after every completed drag.
            self.canvas.itemconfigure("all",state="hidden")
            self._raster_vector_items=list(self.canvas.find_all())
            item=self.canvas.create_image(0,0,anchor="nw",image=photo,tags=("raster_preview",))
            self._raster_photo_refs=[photo]; self._raster_item_ids=[item]
        except Exception:
            self._raster_mode=None
            return False
        self._raster_mode="scene"
        self._raster_base_image=None
        self._raster_layer_items={}
        self._raster_rendered_image=preview
        self._raster_rendered_transform=transform
        self._draw_measurement()
        return True

    def _cancel_raster_restore(self):
        pending=getattr(self,"_raster_restore_after",None)
        if pending is not None:
            try: self.root.after_cancel(pending)
            except Exception: pass
        self._raster_restore_after=None

    def _cancel_raster_cache(self):
        pending=getattr(self,"_raster_cache_after",None)
        if pending is not None:
            try: self.root.after_cancel(pending)
            except Exception: pass
        self._raster_cache_after=None
        self._raster_cache_state=None

    def _schedule_raster_scene_cache(self):
        if Image is None or ImageTk is None or not getattr(self,"doc",None):
            return
        self._cancel_raster_cache()
        self._raster_cache_after=self.root.after(1,self._cache_raster_scene)

    def _fallback_to_vector_preview(self,reason):
        """Recover safely from a failed/over-budget raster cache preparation."""
        self._raster_cache_after=None; self._raster_cache_state=None
        self._raster_mode=None; self._raster_quality_refresh_pending=False
        try:
            self.canvas.delete("raster_preview")
            self.canvas.delete("raster_placeholder")
            self.canvas.itemconfigure("all",state="normal")
        except tk.TclError:
            pass
        self._raster_scene_image=None; self._raster_scene_cache=None
        self._raster_scene_cache_size=None; self._raster_scene_view_size=None
        self._raster_instance_cache={}; self._raster_instance_origins={}; self._raster_instance_bounds={}
        self._raster_static_cache=None; self._raster_instance_order=[]
        self._raster_photo_refs=[]; self._raster_item_ids=[]
        self._raster_placeholder_photo=None; self._raster_placeholder_item=None
        self._raster_cache_error=reason
        if hasattr(self,"status_var"):
            self.status_var.set(reason+"; using vector preview. Reduce quality or window size.")
        self._draw_measurement()

    def _canvas_artwork_bounds(self):
        """Return full Canvas geometry bounds, including off-screen artwork."""
        bounds=[]
        if not hasattr(self.canvas,"bbox"):
            return None
        for tag in ("primitive","frame","registration","mask_background"):
            box=self.canvas.bbox(tag)
            if box: bounds.append(box)
        # When a cache is rebuilt while zoomed in, capture the entire page as
        # well, so a later zoom-out does not reveal a cut-off sheet or grid.
        view=getattr(self,"_view_geometry",None)
        if view:
            x=view["page_x"]; y=view["page_y"]; px=view["pxmm"]
            bounds.append((x-8,y-8,x+view["pw"]*px+8,y+view["ph"]*px+8))
        if not bounds: return None
        return (min(b[0] for b in bounds),min(b[1] for b in bounds),
                max(b[2] for b in bounds),max(b[3] for b in bounds))

    def _cache_raster_scene(self):
        """Start a cooperative, chunked Canvas snapshot; never stall the UI for seconds."""
        self._raster_cache_after=None
        quality_refresh=bool(getattr(self,"_raster_quality_refresh_pending",False))
        if (getattr(self,"_raster_mode",None) and not quality_refresh) or not getattr(self,"doc",None):
            return
        try:
            width=max(1,int(self.canvas.winfo_width()))
            height=max(1,int(self.canvas.winfo_height()))
            scale=float(getattr(self,"_raster_scene_scale",2.0))
            # Include off-screen films as well as the viewport. Otherwise a
            # rebuild captures only their visible part and moving them back
            # later exposes a permanently cropped cached bitmap.
            view=(1.0,0.0,0.0,width,height) if quality_refresh else (
                max(0.01,float(self.zoom)),float(self.pan_x),float(self.pan_y),width,height)
            zoom,pan_x,pan_y,_,_=view
            box=(getattr(self,"_raster_refresh_artwork_bounds",None) if quality_refresh
                 else self._canvas_artwork_bounds())
            left=top=0; right=width; bottom=height
            if box:
                def ux(x): return width/2.0+(x-width/2.0-pan_x)/zoom
                def uy(y): return height/2.0+(y-height/2.0-pan_y)/zoom
                left=min(0,math.floor(ux(box[0]))-4)
                top=min(0,math.floor(uy(box[1]))-4)
                right=max(width,math.ceil(ux(box[2]))+4)
                bottom=max(height,math.ceil(uy(box[3]))+4)
            raster_size=(max(1,int(math.ceil((right-left)*scale))),
                         max(1,int(math.ceil((bottom-top)*scale))))
            cache_view=(zoom,pan_x+zoom*left,pan_y+zoom*top,width,height)
            items=list(self.canvas.find_all())
            instance_tags=set()
            for item in items:
                try: instance_tags.update(t for t in self.canvas.gettags(item) if t.startswith("instance::"))
                except tk.TclError: continue
            pad=max(8,int(math.ceil(8.0*scale)))
            instance_boxes={}
            inst_bytes=0
            for tag in instance_tags:
                raw_box=self.canvas.bbox(tag) if hasattr(self.canvas,"bbox") else None
                if raw_box:
                    cx0=math.floor((width/2.0+(raw_box[0]-width/2.0-pan_x)/zoom-left)*scale)-pad
                    cy0=math.floor((height/2.0+(raw_box[1]-height/2.0-pan_y)/zoom-top)*scale)-pad
                    cx1=math.ceil((width/2.0+(raw_box[2]-width/2.0-pan_x)/zoom-left)*scale)+pad
                    cy1=math.ceil((height/2.0+(raw_box[3]-height/2.0-pan_y)/zoom-top)*scale)+pad
                    ox=max(0,cx0); oy=max(0,cy0)
                    iw=max(1,min(raster_size[0],cx1)-ox)
                    ih=max(1,min(raster_size[1],cy1)-oy)
                    instance_boxes[tag]=(ox,oy,iw,ih)
                    inst_bytes+=iw*ih*4
                else:
                    instance_boxes[tag]=(0,0,raster_size[0],raster_size[1])
                    inst_bytes+=raster_size[0]*raster_size[1]*4
            estimate=raster_size[0]*raster_size[1]*4*3+inst_bytes
            if estimate>RASTER_CACHE_LIMIT_BYTES:
                # Do not silently lower quality. Keep the exact Canvas vectors
                # usable and explain how to re-enable the raster cache.
                self._fallback_to_vector_preview(
                    f"Preview cache estimate {estimate/1048576:.0f} MiB exceeds safety limit")
                return
            scene=Image.new("RGBA",raster_size,(0,0,0,0))
            # Draw the true background independently while traversing the
            # Canvas. Erasing instance bounding boxes from a completed scene
            # also erases the grid, margins and page edges beneath them.
            static=Image.new("RGBA",raster_size,(0,0,0,0))
            self._raster_cache_state={
                "items":items,"index":0,"size":raster_size,"view_size":(width,height),
                "scale":scale,"scene":scene,"quality_refresh":quality_refresh,
                "view_transform":cache_view,
                "scene_draw":ImageDraw.Draw(scene),"static":static,
                "static_draw":ImageDraw.Draw(static),"instances":{},"instance_boxes":instance_boxes,
                "generation":id(items),"item_errors":0,"first_item_error":None,
            }
            self._cache_raster_scene_step()
        except Exception as exc:
            self._fallback_to_vector_preview(f"Could not prepare raster preview: {exc!r}")

    def _cache_raster_scene_step(self):
        state=getattr(self,"_raster_cache_state",None)
        if state is None or (getattr(self,"_raster_mode",None) and not state.get("quality_refresh")):
            self._raster_cache_after=None
            return
        items=state["items"]
        started=time.perf_counter()
        processed=0
        while state["index"]<len(items) and processed<256 and time.perf_counter()-started<0.008:
            item=items[state["index"]]
            state["index"]+=1
            processed+=1
            try:
                tags=set(self.canvas.gettags(item))
                if tags.intersection(("raster_preview","raster_measurement","raster_placeholder","active_selection")):
                    continue
                kind=self.canvas.type(item)
                coords=self.canvas.coords(item) or []
                options=self._raster_item_options(item,kind)
                bbox=self.canvas.bbox(item) if kind=="text" else False
                self._draw_raster_item(state["scene_draw"],item,options,kind,coords,bbox,state["scale"],state["view_transform"])
                if not any(tag.startswith("instance::") for tag in tags):
                    self._draw_raster_item(state["static_draw"],item,options,kind,coords,bbox,state["scale"],state["view_transform"])
                for tag in tags:
                    if not tag.startswith("instance::"):
                        continue
                    ox,oy,iw,ih=state["instance_boxes"].get(tag,(0,0,*state["size"]))
                    entry=state["instances"].get(tag)
                    if entry is None:
                        image=Image.new("RGBA",(iw,ih),(0,0,0,0))
                        entry=(image,ImageDraw.Draw(image),(ox,oy))
                        state["instances"][tag]=entry
                    self._draw_raster_item(entry[1],item,options,kind,coords,bbox,state["scale"],state["view_transform"],(ox,oy))
            except MemoryError:
                self._fallback_to_vector_preview("Not enough memory to prepare raster preview")
                return
            except Exception as exc:
                state["item_errors"]+=1
                if state["first_item_error"] is None:
                    state["first_item_error"]=repr(exc)
                continue
        if state["index"]<len(items):
            self._raster_cache_after=self.root.after(1,self._cache_raster_scene_step)
            return
        if state is not self._raster_cache_state:
            return
        self._raster_cache_error=(f"Raster preview skipped {state['item_errors']} item(s): {state['first_item_error']}"
                                  if state["item_errors"] else None)
        if self._raster_cache_error and hasattr(self,"status_var"):
            self.status_var.set(self._raster_cache_error+"; inspect the vector export.")
        self._raster_scene_cache=state["scene"]
        self._raster_scene_cache_size=state["size"]
        self._raster_scene_view_size=state["view_size"]
        self._raster_instance_cache={tag:image for tag,(image,_draw,_orig) in state["instances"].items()}
        self._raster_instance_origins={tag:orig for tag,(_img,_draw,orig) in state["instances"].items()}
        self._raster_instance_bounds={tag:image.getbbox() for tag,image in self._raster_instance_cache.items()}
        self._raster_instance_order=list(self._raster_instance_cache)
        self._raster_static_cache=state["static"]
        self._raster_cache_state=None
        self._raster_cache_after=None
        try:
            zoom,pan_x,pan_y,width,height=state["view_transform"]
            left=width/2.0+pan_x-width*zoom/2.0
            top=height/2.0+pan_y-height*zoom/2.0
            transform=(zoom/state["scale"],left,top)
            preview=self._transform_raster_to_view(state["scene"],state["view_size"],transform,Image.Resampling.BICUBIC)
            if self._install_raster_images([(preview,0,0,("raster_preview",))],"scene"):
                placeholder=getattr(self,"_raster_placeholder_item",None)
                if placeholder is not None:
                    try: self.canvas.delete(placeholder)
                    except Exception: pass
                    self._raster_vector_items=[item for item in self._raster_vector_items if item!=placeholder]
                self._raster_placeholder_item=None
                self._raster_placeholder_photo=None
                self._raster_scene_image=state["scene"]
                self._raster_rendered_image=preview
                self._raster_scene_transform=transform
                self._raster_rendered_transform=transform
                self._raster_scene_cache_scale=state["scale"]
                self._raster_quality_refresh_pending=False
                self._draw_measurement()
            else:
                self._fallback_to_vector_preview(
                    f"Could not install raster preview: {getattr(self,'_raster_install_error',None)}")
        except Exception as exc:
            self._raster_cache_install_error=repr(exc)
            self._fallback_to_vector_preview(f"Could not install raster preview: {exc!r}")

    def _clear_raster_state(self):
        self._cancel_raster_restore()
        self._cancel_raster_frame()
        self._raster_mode=None
        self._raster_vector_items=[]
        self._raster_photo_refs=[]
        self._raster_item_ids=[]
        self._raster_scene_image=None
        self._raster_layer_items={}

    def _start_raster_quality_refresh(self):
        if getattr(self,"_raster_mode",None)!="scene":
            return False
        cached=float(getattr(self,"_raster_scene_cache_scale",2.0))
        desired=float(getattr(self,"_raster_scene_scale",3.0))
        if abs(cached-desired)<1e-9:
            return False
        old_preview=getattr(self,"_raster_rendered_image",None)
        old_scene=getattr(self,"_raster_scene_image",None)
        old_transform=getattr(self,"_raster_scene_transform",(1.0,0.0,0.0))
        if old_preview is None or old_scene is None:
            return False
        try:
            placeholder_photo=ImageTk.PhotoImage(old_preview,master=self.canvas)
            self.redraw()  # regenerate vector geometry at the current zoom/pan
            self._cancel_raster_cache()  # replace redraw's default-quality cache job
            self._raster_refresh_artwork_bounds=self._canvas_artwork_bounds()
            self.canvas.itemconfigure("all",state="hidden")
            self._raster_placeholder_photo=placeholder_photo
            self._raster_placeholder_item=self.canvas.create_image(
                0,0,anchor="nw",image=placeholder_photo,tags=("raster_placeholder",))
            self._raster_mode="scene"
            self._raster_scene_image=old_scene
            self._raster_scene_transform=old_transform
            self._raster_rendered_image=old_preview
            self._raster_rendered_transform=old_transform
            self._raster_item_ids=[self._raster_placeholder_item]
            self._raster_photo_refs=[placeholder_photo]
            self._raster_quality_refresh_pending=True
            self._raster_cache_after=self.root.after(1,self._cache_raster_scene)
            return True
        except Exception:
            self._raster_quality_refresh_pending=False
            self._raster_placeholder_photo=None
            self._raster_placeholder_item=None
            return False

    def _restore_vector_preview(self):
        mode=getattr(self,"_raster_mode",None)
        if mode=="layers":
            self._commit_raster_layers()
            mode=getattr(self,"_raster_mode",None)
        if mode=="scene":
            if self._start_raster_quality_refresh():
                return
            factor,left,top=self._raster_scene_transform
            self._render_raster_scene(factor,left,top,Image.Resampling.BICUBIC)

    def _schedule_vector_restore(self,delay=180):
        self._cancel_raster_restore()
        if getattr(self,"doc",None) and getattr(self,"_raster_mode",None):
            self._raster_restore_after=self.root.after(delay,self._restore_vector_preview)

    def _shift_preview_hit_regions(self,dx,dy):
        for polygon,_key,_paired in getattr(self,"_preview_hit_regions",()):
            for index,(x,y) in enumerate(polygon):
                polygon[index]=(x+dx,y+dy)

    def _pan_start(self,event):
        if self.doc is None:
            return
        self._hide_preview_tooltip()
        self._begin_raster_scene()
        self._pan_state=(event.x,event.y,self.pan_x,self.pan_y)
        self.canvas.configure(cursor="fleur")

    def _pan_motion(self,event):
        if not self._pan_state:
            return
        x0,y0,px0,py0=self._pan_state
        old_pan_x,old_pan_y=self.pan_x,self.pan_y
        self.pan_x=px0+(event.x-x0)
        self.pan_y=py0+(event.y-y0)
        self._clamp_view_pan()
        dx=self.pan_x-old_pan_x
        dy=self.pan_y-old_pan_y
        if not dx and not dy:
            return

        # The retained raster scene lets pan updates move one cached image,
        # independent of the hidden source-vector Canvas items.
        if getattr(self,"_raster_mode",None)!="scene":
            self._begin_raster_scene()
        if getattr(self,"_raster_mode",None)=="scene":
            self._move_raster_scene(dx,dy)
        else:
            self.canvas.move("all",dx,dy)
        view=getattr(self,"_view_geometry",None)
        if view:
            view["page_x"]+=dx
            view["page_y"]+=dy
        self._shift_preview_hit_regions(dx,dy)
        self._draw_measurement()
        if getattr(self,"_raster_mode",None)!="scene":
            self._update_preview_scrollbars()
        self._schedule_vector_restore()

    def _pan_end(self,event=None):
        self._pan_state=None
        self.canvas.configure(cursor="")
        if not getattr(self,"_raster_mode",None):
            if getattr(self,"doc",None):
                self.redraw()
        else:
            self._schedule_vector_restore(80)

    def _show_import_warnings(self):
        warnings=list(getattr(getattr(self,"doc",None),"warnings",[]) or [])
        if warnings:
            messagebox.showwarning(APP_NAME,"Import warnings:\n\n"+"\n".join(warnings))
        else:
            messagebox.showinfo(APP_NAME,"No import warnings on the current sheet.")

    def _confirm_output_warnings(self,pages):
        warnings=[]
        for page in pages:
            doc=page.get("doc")
            if doc:
                warnings.extend(f"{page.get('name','Sheet')}: {message}" for message in doc.warnings)
        if not warnings:
            return True
        limit=12
        details="\n".join(warnings[:limit])
        if len(warnings)>limit: details+=f"\n... and {len(warnings)-limit} more warning(s)."
        return messagebox.askyesno(APP_NAME,
            "The imported project has warnings; artwork may be incomplete or approximate.\n\n"+
            details+"\n\nContinue output anyway?")

    def _grid_output_transforms(self,selected,cols,rows,pair_on):
        if len(selected)!=1 or pair_on or (cols<=1 and rows<=1): return None
        key=next(iter(selected))
        if not self._independent_grid_active(key): return None
        return getattr(self.doc,"_grid_copy_transforms",None)

    def _output_placements(self,selected,gap,margin,paper,landscape):
        selected=set(selected)
        if not selected:
            raise ValueError("No templates are enabled for output.")
        # Use the same arrangement as the visible sheet; hide unprinted layers
        # only after layout, so enabling Print does not move other films.
        visible=self._output_selected()
        if selected-visible:
            raise ValueError("Show all print-enabled layers in the preview before exporting or printing, "
                             "so their positions can be verified.")
        placements=self._compute_placements(visible,gap,margin,paper,landscape)
        return [p for p in placements if p.key in selected]

    def _write_active_sheet_pdf(self, path):
        _cols, _rows, gap, margin, paper, landscape, fit = self._settings()
        fw, fo, cs, co, cw = self._photo_settings()
        selected = self._print_selected()
        if not selected:
            raise ValueError(f"No templates are enabled for output on {Path(self.doc.filename).name}.")
        placements = self._output_placements(selected, gap, margin, paper, landscape)
        return write_pdf(
            self.doc, str(path), selected, 1, 1, gap, margin, paper, landscape, fit,
            self.mirror_alt_var.get(), self.mirror_bottom_var.get(), False,
            negative_mask=self.negative_var.get(),
            frame_enabled=self.frame_var.get(), frame_width=fw, frame_offset=fo,
            crosses_enabled=self.crosses_var.get(), cross_size=cs, cross_offset=co, cross_width=cw,
            mirror_pair_enabled=bool(self.mirror_pair_var.get()),
            placements=placements,
        )

    def export_pdf(self):
        pages = [p for p in self._sheet_pages if p.get("doc") and p.get("print_enabled", True)]
        if not pages:
            messagebox.showinfo(APP_NAME, "No sheets are enabled for print/export.")
            return
        if not self._confirm_output_warnings(pages):
            return
        p = filedialog.asksaveasfilename(
            title="Save vector PDF", defaultextension=".pdf",
            initialfile=Path(pages[0]["doc"].filename).stem + "_sheets.pdf",
            filetypes=[("PDF", "*.pdf")],
        )
        if not p:
            return
        previous = self._active_sheet_page
        temp_paths = []
        self._suppress_preview_render = True
        try:
            with tempfile.TemporaryDirectory(prefix="gerber-film-pdf-") as temp_dir:
                for index, page in enumerate(pages, 1):
                    self._activate_sheet_page(page, save_previous=True)
                    if not self._print_selected():
                        continue
                    temp = Path(temp_dir) / f"page-{index:03d}.pdf"
                    self._write_active_sheet_pdf(temp)
                    temp_paths.append(temp)
                if not temp_paths:
                    raise ValueError("No templates are enabled for export on the selected sheets.")
                if len(temp_paths) == 1:
                    shutil.copyfile(temp_paths[0], p)
                else:
                    combine_vector_pdfs(temp_paths, p)
        except Exception as exc:
            messagebox.showerror("Could not create PDF", str(exc))
            return
        finally:
            self._suppress_preview_render = False
            if previous in self._sheet_pages:
                self._activate_sheet_page(previous, save_previous=True)
        self.status_var.set(f"Vector PDF created: {Path(p).name} · {len(temp_paths)} page(s)")
        if messagebox.askyesno(APP_NAME, "PDF is ready. Open it for printing?"):
            self._open_external(p)

    def _print_active_sheet(self):
        if not self.doc:
            return
        if not self._print_selected():
            messagebox.showinfo(APP_NAME, "Select at least one layer to print.")
            return
        tmp_path = None
        try:
            _cols, _rows, gap, margin, paper, landscape, fit = self._settings()
            fw, fo, cs, co, cw = self._photo_settings()
            selected = self._print_selected()
            pair_on = bool(self.mirror_pair_var.get())
            placements = self._output_placements(selected, gap, margin, paper, landscape)

            if os.name == "nt":
                try:
                    from windows_print import print_sheet_gdi
                except ImportError:
                    from .windows_print import print_sheet_gdi
                scale = print_sheet_gdi(
                    self.doc, selected, cols=1, rows=1, gap=gap, margin=margin,
                    paper=paper, landscape=landscape, fit=fit,
                    mirror_alt=self.mirror_alt_var.get(), mirror_bottom=self.mirror_bottom_var.get(),
                    negative_mask=self.negative_var.get(), transforms=None,
                    frame_enabled=self.frame_var.get(), frame_width=fw, frame_offset=fo,
                    crosses_enabled=self.crosses_var.get(), cross_size=cs,
                    cross_offset=co, cross_width=cw, mirror_pair_enabled=pair_on,
                    printer_name=self.printer_var.get() or None,
                    devmode=self._printer_devmodes.get(self.printer_var.get()),
                    placements=placements,
                )
                self.status_var.set(f"Sent through GDI: {self.printer_var.get() or 'default printer'} · {paper} · {scale * 100:.1f}%")
                return

            command = shutil.which("lp") or shutil.which("lpr")
            if not command:
                raise RuntimeError("System print command lp/lpr was not found.")
            fd, tmp_name = tempfile.mkstemp(prefix="PCB_Print_", suffix=".pdf")
            os.close(fd)
            tmp_path = Path(tmp_name)
            scale = write_pdf(
                self.doc, str(tmp_path), selected, 1, 1, gap, margin, paper, landscape, fit,
                self.mirror_alt_var.get(), self.mirror_bottom_var.get(), False,
                negative_mask=self.negative_var.get(),
                frame_enabled=self.frame_var.get(), frame_width=fw, frame_offset=fo,
                crosses_enabled=self.crosses_var.get(), cross_size=cs, cross_offset=co, cross_width=cw,
                mirror_pair_enabled=pair_on, placements=placements,
            )
            no_scale = ["-o", "print-scaling=none"]
            printer_flag = "-d" if Path(command).name == "lp" else "-P"
            print_cmd = (
                [command, printer_flag, self.printer_var.get(), *no_scale, str(tmp_path)]
                if self.printer_var.get() else [command, *no_scale, str(tmp_path)]
            )
            result = subprocess.run(print_cmd, capture_output=True, text=True, timeout=30,
                           encoding="utf-8", errors="replace")
            if result.returncode:
                raise RuntimeError((result.stderr or result.stdout or "System printing failed.").strip())
            self.status_var.set(f"Sheet submitted to print queue · {paper} · {scale * 100:.1f}%")
            tmp_path.unlink(missing_ok=True)
            tmp_path = None
        except Exception as e:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            messagebox.showerror(APP_NAME, f"Could not print sheet:\n{e}")

    def print_sheet(self):
        """Print every enabled sheet through the native printer API or CUPS."""
        pages = [p for p in self._sheet_pages if p.get("doc") and p.get("print_enabled", True)]
        if not pages:
            messagebox.showinfo(APP_NAME, "No sheets are enabled for print/export.")
            return
        if not self._confirm_output_warnings(pages):
            return
        labels = "\n".join(f"• {p['name']}" for p in pages)
        backend_note = (
            "On Windows, printing uses Python GDI directly."
            if os.name == "nt" else
            "On Linux, each sheet is sent as a temporary vector PDF to CUPS/lp."
        )
        if not messagebox.askyesno(
            APP_NAME,
            f"Print {len(pages)} enabled sheet(s) to «{self.printer_var.get() or 'system default'}»?\n\n"
            f"{labels}\n\n{backend_note}",
        ):
            return
        previous = self._active_sheet_page
        self._suppress_preview_render = True
        try:
            for page in pages:
                self._activate_sheet_page(page, save_previous=True)
                if self._print_selected():
                    self._print_active_sheet()
        finally:
            self._suppress_preview_render = False
            if previous in self._sheet_pages:
                self._activate_sheet_page(previous, save_previous=True)

    def _open_external(self, path):
        try:
            if hasattr(os, "startfile"):
                os.startfile(path)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception:
            messagebox.showinfo(APP_NAME, f"File saved:\n{path}")

    def _export_active_sheet_layers(self, folder: str, made_all: list[str]):
        if not self.doc:
            return
        try:
            _cols, _rows, gap, margin, paper, landscape, fit = self._settings()
            fw, fo, cs, co, cw = self._photo_settings()
            keys = [k for k in self._print_selected() if self.doc.layer_counts.get(k, 0) > 0]
            if not keys:
                raise ValueError("The set contains no layers with geometry.")
            made = []
            # Unicode-aware names (Cyrillic sheet names used to collapse to an empty prefix) plus the
            # sheet number, so two sheets can never write the same file name.
            page = self._active_sheet_page
            sheet_no = next((i for i, p in enumerate(self._sheet_pages, 1) if p is page), 1)
            sheet_name = re.sub(r"[^\w-]+", "_", page["name"]).strip("_") or "sheet"
            sheet_prefix = f"{sheet_no:02d}_{sheet_name}_"
            taken = {name.casefold() for name in made_all}
            for index, key in enumerate(keys, 1):
                label = self.doc.layer_labels.get(key, key)
                safe = re.sub(r"[^\w-]+", "_", label).strip("_") or f"layer_{index}"
                placements = self._output_placements({key}, gap, margin, paper,landscape)
                neg_flags={bool(p.negative) for p in placements}
                suffix="_NEG" if neg_flags=={True} else ("_MIXED" if len(neg_flags)>1 else "")
                stem = f"{sheet_prefix}{index:02d}_{safe}{suffix}"
                filename, duplicate = f"{stem}.pdf", 1
                while True:
                    on_disk = (Path(folder) / filename).exists()
                    if on_disk and self._export_overwrite is None:
                        self._export_overwrite = messagebox.askyesno(
                            APP_NAME, "Some PDF files with these names already exist in the folder.\n\n"
                            "Yes — overwrite them.\nNo — keep them and save the new files with a numeric suffix.")
                    if filename.casefold() in taken or (on_disk and not self._export_overwrite):
                        duplicate += 1
                        filename = f"{stem}_{duplicate}.pdf"
                    else:
                        break
                taken.add(filename.casefold())
                out = Path(folder) / filename
                write_pdf(
                    self.doc, str(out), {key}, 1, 1, gap, margin, paper, landscape, fit,
                    self.mirror_alt_var.get(), self.mirror_bottom_var.get(), False,
                    negative_mask=self.negative_var.get(),
                    frame_enabled=self.frame_var.get(), frame_width=fw, frame_offset=fo,
                    crosses_enabled=self.crosses_var.get(), cross_size=cs, cross_offset=co, cross_width=cw,
                    mirror_pair_enabled=bool(self.mirror_pair_var.get()),
                    placements=placements,
                )
                made.append(out.name)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not export all layers: {e}")
            return
        made_all.extend(made)
        self.status_var.set(f"Individual film PDFs created: {len(made)} on {self._active_sheet_page['name']}")

    def export_all_layers(self):
        pages = [page for page in self._sheet_pages if page.get("doc") and page.get("print_enabled", True)]
        if not pages:
            messagebox.showinfo(APP_NAME, "No sheets are enabled for print/export.")
            return
        if not self._confirm_output_warnings(pages):
            return
        folder = filedialog.askdirectory(title="Folder for individual layer films")
        if not folder:
            return
        previous = self._active_sheet_page
        made = []
        self._export_overwrite = None   # asked once, on the first name collision with an existing file
        self._suppress_preview_render = True
        try:
            for page in pages:
                self._activate_sheet_page(page, save_previous=True)
                if self._print_selected():
                    self._export_active_sheet_layers(folder, made)
        finally:
            self._export_overwrite = None
            self._suppress_preview_render = False
            if previous in self._sheet_pages:
                self._activate_sheet_page(previous, save_previous=True)
        self.status_var.set(f"Individual film PDFs created: {len(made)}")
        if made:
            messagebox.showinfo(
                APP_NAME,
                "Done. Individual template PDFs were saved:\n\n" + "\n".join(made[:20]) +
                (f"\n… and {len(made) - 20}" if len(made) > 20 else ""),
            )

    def export_svg(self):
        pages = [p for p in self._sheet_pages if p.get("doc") and p.get("print_enabled", True)]
        if not pages:
            messagebox.showinfo(APP_NAME, "No sheets are enabled for print/export.")
            return
        if not self._confirm_output_warnings(pages):
            return
        initial = Path(pages[0]["doc"].filename).stem + "_sheets.svg"
        chosen = filedialog.asksaveasfilename(
            title="Save vector SVG", defaultextension=".svg",
            initialfile=initial, filetypes=[("SVG", "*.svg")],
        )
        if not chosen:
            return
        base = Path(chosen)
        made = []
        previous = self._active_sheet_page
        self._suppress_preview_render = True
        try:
            for index, page in enumerate(pages, 1):
                self._activate_sheet_page(page, save_previous=True)
                selected = self._print_selected()
                if not selected:
                    continue
                if len(pages) == 1:
                    out = base
                else:
                    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", page["name"]).strip("_") or f"sheet_{index}"
                    out = base.with_name(f"{base.stem}_{index:02d}_{safe}.svg")
                fw, fo, cs, co, cw = self._photo_settings()
                _cols, _rows, gap, margin, paper, landscape, fit = self._settings()
                placements = self._output_placements(selected, gap, margin, paper, landscape)
                write_svg(
                    self.doc, str(out), selected, mirror_bottom=self.mirror_bottom_var.get(),
                    negative_mask=self.negative_var.get(),
                    frame_enabled=self.frame_var.get(), frame_width=fw, frame_offset=fo,
                    crosses_enabled=self.crosses_var.get(), cross_size=cs, cross_offset=co, cross_width=cw,
                    mirror_pair_enabled=bool(self.mirror_pair_var.get()), paper=paper, landscape=landscape,
                    cols=1, rows=1, gap=gap, margin=margin, fit=fit,
                    mirror_alt=self.mirror_alt_var.get(),
                    placements=placements,
                )
                made.append(out)
            if not made:
                raise ValueError("No templates are enabled for export on the selected sheets.")
        except Exception as exc:
            messagebox.showerror(APP_NAME, str(exc))
            return
        finally:
            self._suppress_preview_render = False
            if previous in self._sheet_pages:
                self._activate_sheet_page(previous, save_previous=True)
        self.status_var.set(f"Vector SVG export created: {len(made)} file(s)")
        messagebox.showinfo(APP_NAME, "Vector SVG file(s) saved:\n\n" + "\n".join(path.name for path in made))


def _disable_drag_and_drop(reason: str) -> None:
    """Fall back to plain Tk when the bundled tkdnd build cannot load."""
    global TkinterDnD, DND_FILES
    TkinterDnD = None
    DND_FILES = None
    print(f"{APP_NAME}: drag-and-drop unavailable ({reason}); continuing without it.",
          file=sys.stderr)


def _create_root():
    """Create the main window, degrading to plain Tk without tkdnd."""
    if TkinterDnD is not None:
        try:
            return TkinterDnD.Tk()
        except Exception as exc:  # unsupported CPU/OS, Tcl mismatch, missing binary
            _disable_drag_and_drop(f"{type(exc).__name__}: {exc}")
    return tk.Tk()


def main():
    if len(sys.argv)>1 and sys.argv[1] == "--check":
        if len(sys.argv)<3:
            print("Usage: python diptrace_print.py --check gerber.zip|layer.gbr|drill.drl")
            return 2
        check_path=sys.argv[2]
        ext=Path(check_path).suffix.lower()
        if ext in (".dipxml", ".xml"):
            print("DipTrace .dipxml/XML is not supported. Export Gerber RS-274X / X2 and Excellon instead.")
            return 2
        if ext==".zip": doc=parse_gerber_zip(check_path)
        else: doc=parse_gerber_files([check_path])
        print(f"OK: {Path(doc.filename).name}")
        print(f"Format: {doc.source_format}")
        print(f"Board size: {doc.width:.3f} x {doc.height:.3f} mm")
        print(f"Primitives: {len(doc.primitives)}")
        for key,label in doc.layer_labels.items():
            print(f"{label}: {doc.layer_counts.get(key,0)}")
        for warning in doc.warnings: print("WARNING:",warning)
        return 0
    initial=sys.argv[1] if len(sys.argv)>1 else None
    if initial and initial != "--check":
        initial_ext=Path(initial).suffix.lower()
        if initial_ext in (".dipxml", ".xml"):
            print("DipTrace .dipxml/XML is not supported. Export Gerber RS-274X / X2 and Excellon instead.")
            return 2
        if initial_ext not in (".zip", ".gbr", ".ger", ".art", ".drl", ".xln", ".exc", ".txt"):
            print("Supported formats: Gerber ZIP, RS-274X/X2, Excellon")
            return 2
    if tk is None:
        print("Tkinter is not installed. Install Python Tk support to use the graphical interface.",file=sys.stderr)
        return 2
    root=_create_root()
    try:
        style=ttk.Style(root)
        if "vista" in style.theme_names(): style.theme_use("vista")
    except Exception: pass
    _app=PCBPrintApp(root,initial)  # kept referenced for the lifetime of the main loop
    root.mainloop()

if __name__=="__main__":
    raise SystemExit(main() or 0)


