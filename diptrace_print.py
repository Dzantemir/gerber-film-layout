#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gerber Film Layout: Gerber/Excellon photomask layout and 1:1 vector PDF exporter.

Gerber parsing/export uses the Python standard library; bundled TkinterDnD2 enables file drag-and-drop. Target: Windows 10/11 and Linux with Tkinter.
"""
from __future__ import annotations

import math
import os
import sys
import json
import tempfile
import textwrap
import webbrowser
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

APP_NAME = "Gerber Film Layout"
MM_TO_PT = 72.0 / 25.4


@dataclass
class Primitive:
    key: str
    kind: str                    # line, polyline, polygon, circle
    pts: list[tuple[float,float]]
    width: float = 0.1           # mm
    fill: bool = False
    hole_d: float = 0.0
    polarity: str = "dark"       # Gerber dark/clear image polarity


@dataclass
class LayerTransform:
    """Per-layer placement in board coordinates (mm and degrees)."""
    dx: float = 0.0
    dy: float = 0.0
    angle_deg: float = 0.0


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

    @property
    def width(self): return self.board_bounds[2]-self.board_bounds[0]
    @property
    def height(self): return self.board_bounds[3]-self.board_bounds[1]


def parse_gerber_sources(sources, filename: str, source_format: str = "Gerber RS-274X / X2 and Excellon") -> BoardDoc:
    """Read a set of Gerber files and keep each FileFunction as a print layer."""
    try:
        from gerber_x2 import parse_gerber, parse_excellon
    except ImportError:
        from .gerber_x2 import parse_gerber, parse_excellon

    merged = {}
    warnings = []
    for source_name, raw in sources:
        if not raw:
            continue
        head = raw[:2048].decode("ascii", errors="ignore").upper()
        # RS-274X files need not contain X2 attributes. Detect the core
        # parameter blocks (units, format, apertures, or aperture macros),
        # including files whose first aperture definition occurs much later.
        if any(token in head for token in ("%FS", "%MO", "%ADD", "%AM", "%TF.FILEFUNCTION")):
            layer = parse_gerber(raw, source_name)
        elif b"M48" in raw[:4096].upper() or source_name.lower().endswith((".drl", ".xln", ".exc")):
            layer = parse_excellon(raw, source_name)
        else:
            warnings.append(f"Skipped unsupported file: {source_name}")
            continue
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
            merged[layer.key].shapes.extend(layer.shapes)
            merged[layer.key].warnings.extend(layer.warnings)

    if not merged:
        raise ValueError("No supported Gerber/Excellon geometry was found in the selected files.")

    primitives=[]; labels={}; counts={}; roles={}
    for key, layer in merged.items():
        labels[key]=layer.label
        counts[key]=len(layer.shapes)
        roles[key]=layer.function.lower()
        for shape in layer.shapes:
            primitives.append(Primitive(key,shape.kind,shape.pts,shape.width,shape.fill,
                                        shape.hole_d,shape.polarity))

    # Prefer the explicit board profile. If not present, derive the extent from
    # all artwork including stroke radii and flash radii.
    profile = merged.get("gerber:profile")
    if profile:
        bound_pts=[pt for sh in profile.shapes for pt in sh.pts]
    else:
        bound_pts=[]
        for sh in (s for layer in merged.values() for s in layer.shapes):
            if sh.kind=="circle" and len(sh.pts)>=2:
                x,y=sh.pts[0]; r=abs(sh.pts[1][0]); bound_pts.extend([(x-r,y-r),(x+r,y+r)])
            else:
                bound_pts.extend(sh.pts)
            if sh.width>0 and sh.kind=="line":
                bound_pts.extend([(x-sh.width/2,y-sh.width/2) for x,y in sh.pts])
                bound_pts.extend([(x+sh.width/2,y+sh.width/2) for x,y in sh.pts])
    if not bound_pts:
        raise ValueError("Gerber files contain no coordinates from which to determine board size.")
    xs=[p[0] for p in bound_pts]; ys=[p[1] for p in bound_pts]
    bounds=(min(xs),min(ys),max(xs),max(ys))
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
    sources=[]
    try:
        with zipfile.ZipFile(path,"r") as zf:
            for info in zf.infolist():
                if info.is_dir() or info.file_size > 80*1024*1024:
                    continue
                name=info.filename
                if not (info.flag_bits & 0x800):
                    try: name=name.encode("cp437").decode("cp866")
                    except (UnicodeError, ValueError): pass
                raw=zf.read(info)
                if not raw.strip():
                    continue
                sources.append((name,raw))
    except (zipfile.BadZipFile, OSError) as e:
        raise ValueError(f"Could not open ZIP: {e}")
    return parse_gerber_sources(sources,path)


def parse_gerber_files(paths) -> BoardDoc:
    sources=[]
    for path in paths:
        p=Path(path)
        try: raw=p.read_bytes()
        except OSError as e: raise ValueError(f"Could not read {p.name}: {e}")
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


def _bounds_visible_on_canvas(bounds, origin_x, origin_y, px_per_mm, canvas_w, canvas_h, pad=50):
    minx,miny,maxx,maxy=bounds
    left=origin_x+minx*px_per_mm
    right=origin_x+maxx*px_per_mm
    top=origin_y-maxy*px_per_mm
    bottom=origin_y-miny*px_per_mm
    return not (right < -pad or left > canvas_w+pad or
                bottom < -pad or top > canvas_h+pad)


def pdf_num(x): return f"{x:.4f}".rstrip("0").rstrip(".") or "0"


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


def transform_xy(x: float, y: float, doc: BoardDoc, key: str,
                 transforms: Optional[dict] = None,
                 mirror_bottom: bool = True, mirror_alt: bool = False,
                 mirror_pair: bool = False) -> tuple[float, float]:
    """Apply bottom/alternate reflection, then a group rotation and translation."""
    minx, miny, maxx, maxy = doc.board_bounds
    cx, cy = (minx + maxx) / 2.0, (miny + maxy) / 2.0
    if bool(mirror_alt) ^ bool(mirror_bottom and is_bottom_layer(key)):
        x = minx + maxx - x
    tr = (transforms or {}).get((key, bool(mirror_pair)), (transforms or {}).get(key, LayerTransform()))
    if abs(tr.angle_deg) > 1e-10:
        a = math.radians(tr.angle_deg)
        dx, dy = x - cx, y - cy
        x = cx + dx * math.cos(a) - dy * math.sin(a)
        y = cy + dx * math.sin(a) + dy * math.cos(a)
    x, y = x + tr.dx, y + tr.dy
    if mirror_pair:
        # The duplicate is mirrored in print space, after all layer transforms,
        # so it can be flipped onto the original and the toner sides meet.
        x = 2.0 * (cx + tr.dx) - x
    return x, y


def profile_layer_key(doc: BoardDoc) -> str:
    if "gerber:profile" in doc.layer_labels: return "gerber:profile"
    if "outline" in doc.layer_labels: return "outline"
    return "gerber:profile"


def primary_group_key(doc: BoardDoc, selected: set[str]) -> str:
    """Pick the selected artwork layer whose transform anchors frame/crosses/background."""
    priority=["gerber:copper_top","gerber:copper_bottom"]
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


def profile_primitives(doc: BoardDoc):
    keys={"gerber:profile","outline"}
    return [p for p in doc.primitives if p.key in keys and p.pts]


def compute_layout_bounds(doc: BoardDoc, selected: set[str],
                           transforms: Optional[dict[str, LayerTransform]]=None,
                           mirror_bottom: bool=True, negative_mask: bool=False,
                           frame_enabled: bool=False, frame_width: float=0.0,
                           crosses_enabled: bool=False, cross_size: float=2.5,
                           cross_offset: float=2.0,
                           frame_offset: float=1.0,
                           mirror_pair: bool=False) -> tuple[float,float,float,float]:
    """Page bounds include layer, negative field, registration crosses and outer frame."""
    transforms=transforms or {}
    minx,miny,maxx,maxy=doc.board_bounds
    keys=set(selected)
    gkey=primary_group_key(doc,selected)
    if negative_mask or frame_enabled or crosses_enabled:
        keys.add(gkey)
    if not keys:
        keys.add(profile_layer_key(doc))
    corners=[(minx,miny),(maxx,miny),(maxx,maxy),(minx,maxy)]
    pts=[]
    instances=[(key,paired) for key in sorted(keys)
               for paired in ((False,True) if mirror_pair and key in selected else (False,))]
    for key,paired in instances:
        for x,y in corners:
            pts.append(transform_xy(x,y,doc,key,transforms,mirror_bottom,False,paired))
    annotation_keys=[(key,paired) for key in (sorted(selected) if selected else [gkey])
                     for paired in ((False,True) if mirror_pair and key in selected else (False,))]
    if frame_enabled and frame_width>0:
        off=max(0.0,frame_offset)+max(0.0,frame_width)
        frame_corners=[(minx-off,miny-off),(maxx+off,miny-off),
                       (maxx+off,maxy+off),(minx-off,maxy+off)]
        for key,paired in annotation_keys:
            pts.extend(transform_xy(x,y,doc,key,transforms,mirror_bottom,False,paired) for x,y in frame_corners)
    if crosses_enabled:
        off=max(0.0,cross_offset)+(max(0.0,frame_offset)+max(0.0,frame_width) if frame_enabled and frame_width>0 else 0.0)
        centers=[(minx-off,miny-off),(maxx+off,miny-off),
                 (minx-off,maxy+off),(maxx+off,maxy+off)]
        for key,paired in annotation_keys:
            for cx,cy in centers:
                for x1,y1,x2,y2 in _cross_points(cx,cy,cross_size):
                    pts.append(transform_xy(x1,y1,doc,key,transforms,mirror_bottom,False,paired))
                    pts.append(transform_xy(x2,y2,doc,key,transforms,mirror_bottom,False,paired))
    if not pts:
        return doc.board_bounds
    xs=[x for x,y in pts]; ys=[y for x,y in pts]
    return min(xs),min(ys),max(xs),max(ys)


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


def write_pdf(doc: BoardDoc, path: str, selected: set[str], cols=1, rows=1, gap=5,
              margin=5, paper="A4", landscape=False, fit=False, mirror_alt=True,
              mirror_bottom=True, invert=False, negative_mask=False,
              transforms: Optional[dict[str, LayerTransform]] = None,
              frame_enabled=False, frame_width=0.4, frame_offset=1.0,
              crosses_enabled=False, cross_size=2.5, cross_offset=2.0, cross_width=0.10,
              layout_bounds_override=None, mirror_pair_enabled=False,
              layout_origin_shift=(0.0,0.0)):
    """Write 1:1 vector PDF. negative_mask means opaque black field + clear copper artwork.

    The old `invert` argument remains for compatibility, but new UI uses the
    physically meaningful negative-mask compositor instead of painting white
    geometry onto a white page.
    """
    if invert and not negative_mask:
        negative_mask = True
    transforms = transforms or {}
    layout_bounds=layout_bounds_override or compute_layout_bounds(doc,selected,transforms,mirror_bottom,negative_mask,
                                        frame_enabled,frame_width,crosses_enabled,cross_size,cross_offset,frame_offset,
                                        mirror_pair_enabled)
    pwmm,phmm,scale,x0mm,y0mm,bw,bh=grid_geometry(doc,cols,rows,gap,margin,paper,landscape,fit,layout_bounds)
    x0mm+=layout_origin_shift[0]; y0mm+=layout_origin_shift[1]
    pw,ph=pwmm*MM_TO_PT,phmm*MM_TO_PT
    sx=scale*MM_TO_PT
    minx,miny,maxx,maxy=doc.board_bounds
    ops=["1 J 1 j"]
    instances=[(key,paired) for key in sorted(selected)
               for paired in ((False,True) if mirror_pair_enabled else (False,))]
    selected_prims=[(i,p,paired) for i,p in enumerate(doc.primitives) if p.key in selected
                    for paired in ((False,True) if mirror_pair_enabled else (False,))]
    if negative_mask:
        selected_prims.sort(key=lambda ip: (0 if is_mask_artwork(ip[1].key) else 1, ip[0], ip[2]))
    for row in range(rows):
        for col in range(cols):
            ox=(x0mm+col*(bw+gap)*scale)*MM_TO_PT
            oy=(y0mm+row*(bh+gap)*scale)*MM_TO_PT
            mirror_copy = bool(mirror_alt and (col % 2 == 1))

            # A negative-working dry film hardens where UV passes: copper is
            # transparent, all non-copper board area is opaque black.
            pkey=primary_group_key(doc,selected)
            def map_xy(x, y, key, paired=False):
                tx,ty=transform_xy(x,y,doc,key,transforms,mirror_bottom,mirror_copy,paired)
                return ox+tx*sx, oy+ty*sx

            if negative_mask:
                for bgkey,paired in instances:
                    bg=[map_xy(minx,miny,bgkey,paired),map_xy(maxx,miny,bgkey,paired),
                        map_xy(maxx,maxy,bgkey,paired),map_xy(minx,maxy,bgkey,paired)]
                    ops += ["0 g",f"{pdf_num(bg[0][0])} {pdf_num(bg[0][1])} m"]
                    for xx,yy in bg[1:]: ops.append(f"{pdf_num(xx)} {pdf_num(yy)} l")
                    ops += ["h","f"]

            for _,p,paired in selected_prims:
                if not p.pts: continue
                # Profile is a real, independently printable Gerber layer. The
                # optional registration frame is additional geometry outside it;
                # never replace or suppress the selected Profile artwork.
                # One shared polarity rule keeps PDF, SVG and preview identical.
                white = primitive_is_white(p, negative_mask)
                gray = "1" if white else "0"
                X=Y=0.0
                if p.kind=="circle":
                    cx,cy=p.pts[0]; r=abs(p.pts[1][0])
                    X,Y=map_xy(cx,cy,p.key,paired); R=abs(r*sx)
                    k=0.5522847498*R
                    ops += [f"{pdf_num(X+R)} {pdf_num(Y)} m",
                            f"{pdf_num(X+R)} {pdf_num(Y+k)} {pdf_num(X+k)} {pdf_num(Y+R)} {pdf_num(X)} {pdf_num(Y+R)} c",
                            f"{pdf_num(X-k)} {pdf_num(Y+R)} {pdf_num(X-R)} {pdf_num(Y+k)} {pdf_num(X-R)} {pdf_num(Y)} c",
                            f"{pdf_num(X-R)} {pdf_num(Y-k)} {pdf_num(X-k)} {pdf_num(Y-R)} {pdf_num(X)} {pdf_num(Y-R)} c",
                            f"{pdf_num(X+k)} {pdf_num(Y-R)} {pdf_num(X+R)} {pdf_num(Y-k)} {pdf_num(X+R)} {pdf_num(Y)} c"]
                    ops.append(f"{gray} g" if p.fill else f"{gray} G {pdf_num(max(0.2,p.width*sx))} w")
                    ops.append("f" if p.fill else "S")
                    if p.hole_d>0:
                        hr=p.hole_d/2*sx; hk=0.5522847498*hr
                        hole_color="0" if gray=="1" else "1"
                        ops += [f"{hole_color} g",f"{pdf_num(X+hr)} {pdf_num(Y)} m",
                                f"{pdf_num(X+hr)} {pdf_num(Y+hk)} {pdf_num(X+hk)} {pdf_num(Y+hr)} {pdf_num(X)} {pdf_num(Y+hr)} c",
                                f"{pdf_num(X-hk)} {pdf_num(Y+hr)} {pdf_num(X-hr)} {pdf_num(Y+hk)} {pdf_num(X-hr)} {pdf_num(Y)} c",
                                f"{pdf_num(X-hr)} {pdf_num(Y-hk)} {pdf_num(X-hk)} {pdf_num(Y-hr)} {pdf_num(X)} {pdf_num(Y-hr)} c",
                                f"{pdf_num(X+hk)} {pdf_num(Y-hr)} {pdf_num(X+hr)} {pdf_num(Y-hk)} {pdf_num(X+hr)} {pdf_num(Y)} c","f"]
                    continue

                pts=[map_xy(x,y,p.key,paired) for x,y in p.pts]
                ops.append(f"{gray} g" if p.fill else f"{gray} G {pdf_num(max(0.2,p.width*sx))} w")
                ops.append(f"{pdf_num(pts[0][0])} {pdf_num(pts[0][1])} m")
                for x,y in pts[1:]: ops.append(f"{pdf_num(x)} {pdf_num(y)} l")
                if p.kind=="polygon" or p.key=="outline" or p.key.startswith("pour:"):
                    ops.append("h")
                ops.append("f" if p.fill else "S")
                if p.hole_d>0 and p.kind=="polygon":
                    cx=sum(x for x,y in p.pts)/len(p.pts); cy=sum(y for x,y in p.pts)/len(p.pts)
                    X,Y=map_xy(cx,cy,p.key,paired); R=p.hole_d/2*sx; k=0.5522847498*R
                    hole_color="0" if gray=="1" else "1"
                    ops += [f"{hole_color} g",f"{pdf_num(X+R)} {pdf_num(Y)} m",
                            f"{pdf_num(X+R)} {pdf_num(Y+k)} {pdf_num(X+k)} {pdf_num(Y+R)} {pdf_num(X)} {pdf_num(Y+R)} c",
                            f"{pdf_num(X-k)} {pdf_num(Y+R)} {pdf_num(X-R)} {pdf_num(Y+k)} {pdf_num(X-R)} {pdf_num(Y)} c",
                            f"{pdf_num(X-R)} {pdf_num(Y-k)} {pdf_num(X-k)} {pdf_num(Y-R)} {pdf_num(X)} {pdf_num(Y-R)} c",
                            f"{pdf_num(X+k)} {pdf_num(Y-R)} {pdf_num(X+R)} {pdf_num(Y-k)} {pdf_num(X+R)} {pdf_num(Y)} c","f"]

            # Draw registration marks around each separately placed film tile.
            for pkey,paired in instances:
                if frame_enabled and frame_width>0:
                    fw=max(0.02,frame_width*sx)
                    fo=max(0.0,frame_offset)+max(0.0,frame_width)/2
                    frame_pts=[map_xy(minx-fo,miny-fo,pkey,paired),
                               map_xy(maxx+fo,miny-fo,pkey,paired),
                               map_xy(maxx+fo,maxy+fo,pkey,paired),
                               map_xy(minx-fo,maxy+fo,pkey,paired)]
                    ops += ["0 G",f"{pdf_num(fw)} w",
                            f"{pdf_num(frame_pts[0][0])} {pdf_num(frame_pts[0][1])} m"]
                    for xx,yy in frame_pts[1:]: ops.append(f"{pdf_num(xx)} {pdf_num(yy)} l")
                    ops += ["h","S"]

                if crosses_enabled:
                    off=max(0.0,cross_offset)+(max(0.0,frame_offset)+max(0.0,frame_width) if frame_enabled and frame_width>0 else 0.0)
                    centers=[(minx-off,miny-off),(maxx+off,miny-off),
                             (minx-off,maxy+off),(maxx+off,maxy+off)]
                    ops += ["0 G",f"{pdf_num(max(0.02,cross_width*sx))} w"]
                    for cx,cy in centers:
                        for x1,y1,x2,y2 in _cross_points(cx,cy,cross_size):
                            X1,Y1=map_xy(x1,y1,pkey,paired)
                            X2,Y2=map_xy(x2,y2,pkey,paired)
                            ops += [f"{pdf_num(X1)} {pdf_num(Y1)} m",f"{pdf_num(X2)} {pdf_num(Y2)} l","S"]

    stream=("\n".join(ops)+"\n").encode("ascii")
    objects=[]
    def obj(data: bytes): objects.append(data); return len(objects)
    catalog_id=obj(b""); pages_id=obj(b""); page_id=obj(b"")
    content_id=obj(b"<< /Length "+str(len(stream)).encode()+b" >>\nstream\n"+stream+b"endstream")
    objects[catalog_id-1]=f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode()
    objects[pages_id-1]=f"<< /Type /Pages /Kids [{page_id} 0 R] /Count 1 >>".encode()
    objects[page_id-1]=(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {pdf_num(pw)} {pdf_num(ph)}] /Resources << >> /Contents {content_id} 0 R >>").encode()
    out=bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"); offsets=[0]
    for i,o in enumerate(objects,1):
        offsets.append(len(out)); out.extend(f"{i} 0 obj\n".encode()); out.extend(o); out.extend(b"\nendobj\n")
    xref=len(out); out.extend(f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]: out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer\n<< /Size {len(objects)+1} /Root {catalog_id} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    Path(path).write_bytes(out)
    return scale


def write_svg(doc: BoardDoc, path: str, selected: set[str], scale: float=1.0,
              mirror_bottom: bool=True, invert: bool=False, negative_mask: bool=False,
              transforms: Optional[dict[str, LayerTransform]]=None,
              frame_enabled=False, frame_width=0.4, frame_offset=1.0,
              crosses_enabled=False, cross_size=2.5, cross_offset=2.0, cross_width=0.10,
              layout_bounds_override=None, mirror_pair_enabled=False):
    if invert and not negative_mask: negative_mask=True
    transforms=transforms or {}
    minx,miny,maxx,maxy=doc.board_bounds
    lminx,lminy,lmaxx,lmaxy=layout_bounds_override or compute_layout_bounds(doc,selected,transforms,mirror_bottom,negative_mask,
                                                  frame_enabled,frame_width,crosses_enabled,cross_size,cross_offset,frame_offset,
                                                  mirror_pair_enabled)
    width=(lmaxx-lminx)*scale; height=(lmaxy-lminy)*scale
    parts=[f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.4f}mm" height="{height:.4f}mm" viewBox="0 0 {width:.4f} {height:.4f}">']
    pkey=primary_group_key(doc,selected)
    instances=[(key,paired) for key in sorted(selected)
               for paired in ((False,True) if mirror_pair_enabled else (False,))]
    def xy(x,y,key,paired=False):
        tx,ty=transform_xy(x,y,doc,key,transforms,mirror_bottom,False,paired)
        return (tx-lminx)*scale,(lmaxy-ty)*scale
    if negative_mask:
        for bgkey,paired in instances:
            bg=[xy(minx,miny,bgkey,paired),xy(maxx,miny,bgkey,paired),xy(maxx,maxy,bgkey,paired),xy(minx,maxy,bgkey,paired)]
            d="M "+" L ".join(f"{x:.4f},{y:.4f}" for x,y in bg)+" Z"
            parts.append(f'<path d="{d}" fill="black" stroke="none"/>')
    selected_prims=[(i,p,paired) for i,p in enumerate(doc.primitives) if p.key in selected and p.pts
                    for paired in ((False,True) if mirror_pair_enabled else (False,))]
    if negative_mask:
        selected_prims.sort(key=lambda ip:(0 if is_mask_artwork(ip[1].key) else 1,ip[0],ip[2]))
    for _,p,paired in selected_prims:
        # The selected Profile remains a separate printable layer; the optional
        # frame is extra geometry outside the board, not a replacement.
        white = primitive_is_white(p, negative_mask)
        color = "white" if white else "black"
        if p.kind=="circle":
            x,y=xy(p.pts[0][0],p.pts[0][1],p.key,paired); r=abs(p.pts[1][0])*scale
            parts.append(f'<circle cx="{x:.4f}" cy="{y:.4f}" r="{r:.4f}" fill="{color if p.fill else "none"}" stroke="{color}" stroke-width="{max(.01,p.width)*scale:.4f}"/>')
            if p.hole_d>0:
                parts.append(f'<circle cx="{x:.4f}" cy="{y:.4f}" r="{p.hole_d/2*scale:.4f}" fill="{"black" if color=="white" else "white"}" stroke="none"/>')
            continue
        pts=[xy(x,y,p.key,paired) for x,y in p.pts]
        d="M "+" L ".join(f"{x:.4f},{y:.4f}" for x,y in pts)
        if p.kind=="polygon" or p.key=="outline" or p.key.startswith("pour:"): d+=" Z"
        parts.append(f'<path d="{d}" fill="{color if p.fill else "none"}" stroke="{color}" stroke-width="{max(.01,p.width)*scale:.4f}"/>')
        if p.hole_d>0:
            cx=sum(x for x,y in p.pts)/len(p.pts); cy=sum(y for x,y in p.pts)/len(p.pts)
            X,Y=xy(cx,cy,p.key,paired)
            parts.append(f'<circle cx="{X:.4f}" cy="{Y:.4f}" r="{p.hole_d/2*scale:.4f}" fill="{"black" if color=="white" else "white"}" stroke="none"/>')
    # Independent frame and registration marks for each individual film tile.
    for pkey,paired in instances:
        if frame_enabled and frame_width>0:
            fo=max(0.0,frame_offset)+max(0.0,frame_width)/2
            frame=[xy(minx-fo,miny-fo,pkey,paired),xy(maxx+fo,miny-fo,pkey,paired),
                   xy(maxx+fo,maxy+fo,pkey,paired),xy(minx-fo,maxy+fo,pkey,paired)]
            d="M "+" L ".join(f"{x:.4f},{y:.4f}" for x,y in frame)+" Z"
            parts.append(f'<path d="{d}" fill="none" stroke="black" stroke-width="{frame_width*scale:.4f}"/>')
        if crosses_enabled:
            off=max(0.0,cross_offset)+(max(0.0,frame_offset)+max(0.0,frame_width) if frame_enabled and frame_width>0 else 0.0)
            for cx,cy in [(minx-off,miny-off),(maxx+off,miny-off),(minx-off,maxy+off),(maxx+off,maxy+off)]:
                for x1,y1,x2,y2 in _cross_points(cx,cy,cross_size):
                    X1,Y1=xy(x1,y1,pkey,paired); X2,Y2=xy(x2,y2,pkey,paired)
                    parts.append(f'<path d="M {X1:.4f},{Y1:.4f} L {X2:.4f},{Y2:.4f}" stroke="black" stroke-width="{cross_width*scale:.4f}" fill="none"/>')
    parts.append('</svg>')
    Path(path).write_text("\n".join(parts),encoding="utf-8")


class PCBPrintApp:
    def __init__(self, root, initial_file=None):
        self.root=root
        self.root.title(APP_NAME)
        self.root.geometry("1200x800")
        self.root.minsize(900,600)
        self.doc: Optional[BoardDoc]=None
        self.vars={}
        self.layer_transforms: dict[str, LayerTransform] = {}
        self.mirror_transforms: dict[str, LayerTransform] = {}
        self.tile_offsets: dict[tuple[str,bool], tuple[float,float]] = {}
        self._tile_signature = None
        self._tile_geometry_signature = None
        self._tile_slots = {}
        self._tile_slot_cols = 1
        self._tile_slot_rows = 1
        self._tile_layout_version = 2
        self._tile_slot_origin = (0.0, 0.0)
        self._layout_bounds = None
        self._layout_anchor_center = None
        self._layout_display_shift = [0.0,0.0]
        self._pending_redraw = None
        self._measurements = []
        self._measure_state = None
        self._layer_display_to_key = {}
        self._drag_state = None
        self._preview_hit_regions = []
        self.preview_scale_mm = 1.0
        self.zoom=1.0
        self.pan_x=0.0
        self.pan_y=0.0
        self._view_geometry=None
        self._pan_state=None
        self.active_layer_var=tk.StringVar(value="")
        self.printer_var=tk.StringVar(value="")
        self.printer_names=[]
        self._printer_devmodes={}
        self._board_settings_loaded=False
        self.page_preview=True
        self._build_ui()
        self.refresh_printers(silent=True)
        self._load_app_defaults()
        if initial_file and os.path.isfile(initial_file):
            self.load_file(initial_file)

    def _build_ui(self):
        self.measure_mode_var=tk.BooleanVar(value=False)
        self.show_zoom_controls_var=tk.BooleanVar(value=True)
        self._build_menubar()
        self.zoom_label=tk.StringVar(value="100%")
        statusbar=ttk.Frame(self.root,padding=(10,2)); statusbar.pack(side="bottom",fill="x")
        self.file_label=ttk.Label(statusbar,text="No file open",foreground="#555")
        self.file_label.pack(side="left")

        main=ttk.Panedwindow(self.root,orient="horizontal"); main.pack(fill="both",expand=True,padx=8,pady=(0,8))
        left_host=ttk.Frame(main,width=400); main.add(left_host,weight=0)
        right=ttk.Frame(main); main.add(right,weight=1)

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
        layers_tab=_scrollable_tab("Layers")
        sheet_tab=_scrollable_tab("Sheet")
        photo_tab=_scrollable_tab("Film")
        placement_tab=_scrollable_tab("Placement")
        program_tab=_scrollable_tab("App")

        def _sidebar_wheel(e):
            widget=e.widget
            canvas=None
            while widget is not None:
                if widget in self._tab_scroll_canvases:
                    canvas=widget; break
                try: widget=widget.master
                except Exception: break
            if canvas is None:
                # Keep the notebook tab strip fixed; only the active tab's content scrolls.
                widget=e.widget
                while widget is not None:
                    if widget is left_host or str(widget)==str(left_host):
                        return "break"
                    try: widget=widget.master
                    except Exception: break
                return None
            delta=getattr(e,"delta",0)
            step=(-1 if delta>0 else 1) if delta else (-1 if getattr(e,"num",None)==4 else 1)
            canvas.yview_scroll(step*2,"units")
            return "break"
        for ev in ("<MouseWheel>","<Button-4>","<Button-5>"):
            self.root.bind_all(ev,_sidebar_wheel,add="+")

        self.layers_frame=lf=ttk.LabelFrame(layers_tab,text="Layers",padding=7); lf.pack(fill="x",expand=False)
        self.layers_hint=ttk.Label(lf,text="",wraplength=350,justify="left",foreground="#555")
        self.layers_hint.pack(fill="x",pady=(0,5))
        # A single outer sidebar scrollbar handles both the layer list and settings;
        # avoid nesting another scrollable canvas inside the same panel.
        self.layer_inner=ttk.Frame(lf)
        self.layer_inner.pack(fill="x",expand=False)
        quick=ttk.Frame(lf); quick.pack(fill="x",pady=(5,0))
        quick_row1=ttk.Frame(quick); quick_row1.pack(fill="x")
        self.quick_group_rows=[quick_row1]
        ttk.Button(quick_row1,text="Select all for group",command=lambda:self.set_all_layers(True)).pack(side="left")
        ttk.Button(quick_row1,text="Clear all",command=lambda:self.set_all_layers(False)).pack(side="left",padx=5)
        ttk.Button(quick_row1,text="Copper layers",command=self.only_copper).pack(side="left")
        quick_row2=ttk.Frame(quick); quick_row2.pack(fill="x",pady=(4,0))
        self.quick_group_rows.append(quick_row2)
        ttk.Button(quick_row2,text="Top side",command=lambda:self.choose_side("top")).pack(side="left")
        ttk.Button(quick_row2,text="Bottom side",command=lambda:self.choose_side("bottom")).pack(side="left",padx=5)
        quick_row3=ttk.Frame(quick); quick_row3.pack(fill="x",pady=(4,0))
        ttk.Button(quick_row3,text="Top film",command=lambda:self.choose_photomask_side("top")).pack(side="left")
        ttk.Button(quick_row3,text="Bottom film",command=lambda:self.choose_photomask_side("bottom")).pack(side="left",padx=5)

        setup=ttk.LabelFrame(sheet_tab,text="Print and layout",padding=8); setup.pack(fill="x")
        self.paper_var=tk.StringVar(value="A4")
        self.orient_var=tk.StringVar(value="Portrait")
        self.cols_var=tk.StringVar(value="2"); self.rows_var=tk.StringVar(value="4")
        self.gap_var=tk.StringVar(value="5"); self.margin_var=tk.StringVar(value="5")
        self.fit_var=tk.BooleanVar(value=False)
        self.mirror_alt_var=tk.BooleanVar(value=False)
        self.mirror_bottom_var=tk.BooleanVar(value=True)
        self.negative_var=tk.BooleanVar(value=False)
        self.frame_var=tk.BooleanVar(value=True)
        self.frame_width_var=tk.StringVar(value="0.25")
        self.frame_offset_var=tk.StringVar(value="1.0")
        self.crosses_var=tk.BooleanVar(value=True)
        self.cross_size_var=tk.StringVar(value="2.5")
        self.cross_offset_var=tk.StringVar(value="2.0")
        self.cross_width_var=tk.StringVar(value="0.10")
        self.scale_label=tk.StringVar(value="Scale: 100% (1:1)")
        self._field(setup,"Paper size",self.paper_var,values=list(PAPER_MM.keys()))
        self._field(setup,"Orientation",self.orient_var,values=["Portrait","Landscape"])
        printer_row=ttk.Frame(setup); printer_row.pack(fill="x",pady=2)
        ttk.Label(printer_row,text="Printer",width=25).pack(side="left")
        self.printer_combo=ttk.Combobox(printer_row,textvariable=self.printer_var,
                                         values=[],state="readonly",width=14)
        self.printer_combo.pack(side="left",fill="x",expand=True)
        self.printer_refresh_button=ttk.Button(printer_row,text="↻",width=3,
                                                command=self.refresh_printers)
        self.printer_refresh_button.pack(side="left",padx=(4,0))
        if os.name!="nt":
            self.file_menu.entryconfigure(self.printer_settings_menu_index,state="disabled")
        self.cols_widget=self._field(setup,"Copies across",self.cols_var)
        self.rows_widget=self._field(setup,"Copies down",self.rows_var)
        self._field(setup,"Tile gap (mm)",self.gap_var)
        ttk.Label(setup,text="Auto-spacing measures from the outer frame edge and prevents registration marks from overlapping; extra space is added if marks extend farther.",wraplength=345,justify="left",foreground="#555").pack(fill="x",pady=(2,4))
        self._field(setup,"Page margins (mm)",self.margin_var)
        self.mirror_alt_check=ttk.Checkbutton(setup,text="Mirror every other column",variable=self.mirror_alt_var,command=self.redraw)
        self.mirror_alt_check.pack(anchor="w",pady=(4,0))
        self.grid_hint=tk.StringVar(value="The N×M grid repeats one layer.")
        ttk.Label(setup,textvariable=self.grid_hint,wraplength=345,justify="left",foreground="#555").pack(fill="x",pady=(2,0))
        ttk.Label(setup,text="Bottom layers are mirrored automatically. Print scale is 1:1; the app reports when a layout does not fit.",wraplength=345,justify="left",foreground="#555").pack(fill="x",pady=(3,0))
        ttk.Label(setup,textvariable=self.scale_label,font=("Segoe UI",9,"bold")).pack(anchor="w",pady=(5,0))

        aids=ttk.LabelFrame(sheet_tab,text="Virtual-sheet aids",padding=8); aids.pack(fill="x",pady=(8,0))
        self.grid_visible_var=tk.BooleanVar(value=False)
        self.grid_spacing_var=tk.StringVar(value="5")
        self.grid_snap_var=tk.BooleanVar(value=False)
        ttk.Checkbutton(aids,text="Show grid on virtual sheet",variable=self.grid_visible_var,command=self.redraw).pack(anchor="w")
        self._field(aids,"Grid spacing (mm)",self.grid_spacing_var)
        ttk.Checkbutton(aids,text="Snap films to grid while dragging",variable=self.grid_snap_var,command=self.redraw).pack(anchor="w")
        ttk.Label(aids,text="Ruler usage",font=("TkDefaultFont",9,"bold")).pack(anchor="w",pady=(5,0))
        ttk.Label(aids,text="Choose View → Ruler mode, then drag from point A to point B. Release to keep a measurement; drag again for another. Press Esc to exit ruler mode. Use View → Clear measurements to remove all marks. Measurements are preview-only.",wraplength=345,justify="left",foreground="#555").pack(fill="x",pady=(4,0))
        self.grid_spacing_var.trace_add("write",lambda *_:self.redraw())
        for v in [self.paper_var,self.orient_var,self.cols_var,self.rows_var,self.gap_var,self.margin_var]:
            v.trace_add("write",lambda *_:self.redraw())

        photo=ttk.LabelFrame(photo_tab,text="Photomask film",padding=8); photo.pack(fill="x")
        self.mirror_pair_var=tk.BooleanVar(value=True)
        self.mirror_pair_chk=ttk.Checkbutton(photo,text="Print a mirrored pair for each layer",variable=self.mirror_pair_var,command=self._selection_changed)
        self.mirror_pair_chk.pack(anchor="w")
        ttk.Label(photo,text="The original and mirrored copy are placed side by side. Cut them out and align them toner-side to toner-side.",wraplength=345,justify="left",foreground="#555").pack(fill="x",pady=(0,4))
        ttk.Checkbutton(photo,text="Negative for photoresist (exposed areas harden)",variable=self.negative_var,command=self.redraw).pack(anchor="w")
        ttk.Label(photo,text="Only the selected layer is inverted: dark features become white/transparent and the background becomes black. Black blocks UV; white lets it through.",wraplength=345,justify="left",foreground="#444").pack(fill="x",pady=(2,5))
        ttk.Checkbutton(photo,text="Unfilled black frame OUTSIDE the board",variable=self.frame_var,command=self.redraw).pack(anchor="w")
        self._field(photo,"Frame width (mm)",self.frame_width_var)
        self._field(photo,"Frame offset (mm)",self.frame_offset_var)
        ttk.Label(photo,text="The offset is measured to the frame inner edge. The stroke is placed outside the board and never crosses into it. The black negative field inside the frame belongs to layer inversion, not the frame.",wraplength=345,justify="left",foreground="#555").pack(fill="x",pady=(2,4))
        ttk.Checkbutton(photo,text="Corner registration marks",variable=self.crosses_var,command=self.redraw).pack(anchor="w",pady=(3,0))
        self._field(photo,"Mark length (mm)",self.cross_size_var)
        self._field(photo,"Mark offset (mm)",self.cross_offset_var)
        self._field(photo,"Mark width (mm)",self.cross_width_var)
        ttk.Label(photo,text="With a frame enabled, mark offsets are measured from its outer edge; otherwise they are measured from the board edge. Use identical settings for both films.",wraplength=345,justify="left",foreground="#555").pack(fill="x",pady=(4,0))
        for v in [self.frame_width_var,self.frame_offset_var,self.cross_size_var,self.cross_offset_var,self.cross_width_var]:
            v.trace_add("write",lambda *_:self.redraw())

        trans=ttk.LabelFrame(placement_tab,text="Layer rotation and manual placement",padding=8); trans.pack(fill="x")
        target_row=ttk.Frame(trans); target_row.pack(fill="x",pady=(0,4))
        ttk.Label(target_row,text="Layer to edit",width=25).pack(side="left")
        self.transform_layer_combo=ttk.Combobox(target_row,textvariable=self.active_layer_var,state="readonly",width=20)
        self.transform_layer_combo.pack(side="right",fill="x",expand=True)
        self.transform_layer_combo.bind("<<ComboboxSelected>>",self._target_layer_changed)
        self.active_mirror_copy_var=tk.BooleanVar(value=False)
        ttk.Checkbutton(trans,text="Edit mirrored copy independently",
                        variable=self.active_mirror_copy_var,
                        command=self._active_layer_changed).pack(anchor="w",pady=(2,4))
        trow=ttk.Frame(trans); trow.pack(fill="x")
        self.move_x_var=tk.StringVar(value="0")
        self.move_y_var=tk.StringVar(value="0")
        self.angle_var=tk.StringVar(value="0")
        self._field(trow,"Sheet X offset (mm)",self.move_x_var)
        self._field(trow,"Sheet Y offset (mm)",self.move_y_var)
        self._field(trow,"Rotation (°)",self.angle_var)
        self.sync_pair_var=tk.BooleanVar(value=False)
        ttk.Checkbutton(trans,text="Move matching top/bottom layer together",variable=self.sync_pair_var).pack(anchor="w",pady=(3,0))
        ttk.Label(trans,text="By default, X/Y/rotation affect only the selected film. Top/bottom links can be enabled separately.",wraplength=345,justify="left",foreground="#555").pack(fill="x",pady=(0,3))
        self.drag_group_var=tk.BooleanVar(value=False)
        self.drag_group_chk=ttk.Checkbutton(trans,text="Drag all checked layers together",variable=self.drag_group_var)
        self.drag_group_chk.pack(anchor="w")
        buttons=ttk.Frame(trans); buttons.pack(fill="x",pady=(5,0))
        ttk.Button(buttons,text="Apply to layer / group",command=self.apply_transform).pack(side="left",fill="x",expand=True)
        ttk.Button(buttons,text="Reset layer",command=self.reset_transform).pack(side="left",padx=(5,0))
        rotate_buttons=ttk.Frame(trans); rotate_buttons.pack(fill="x",pady=(5,0))
        ttk.Button(rotate_buttons,text="↶ 90° left",command=lambda:self.rotate_active_90(-1)).pack(side="left",fill="x",expand=True)
        ttk.Button(rotate_buttons,text="↷ 90° right",command=lambda:self.rotate_active_90(1)).pack(side="left",fill="x",expand=True,padx=(5,0))
        ttk.Button(trans,text="Auto-arrange checked layers",command=self.auto_arrange_layers).pack(fill="x",pady=(5,0))
        ttk.Label(trans,text="Click or drag the original and mirrored copy independently: left-drag moves; Shift + horizontal drag rotates. When enabled, the frame is also a drag target. The buttons rotate the active copy by 90°; enter exact X/Y/angle values above.",wraplength=345,justify="left",foreground="#555").pack(fill="x",pady=(5,0))

        app_defaults=ttk.LabelFrame(program_tab,text="Application defaults",padding=8)
        app_defaults.pack(fill="x")
        ttk.Label(app_defaults,text="Used for projects without a saved board profile. A board-specific profile takes priority.",wraplength=345,justify="left",foreground="#555").pack(fill="x",pady=(0,5))
        self.show_layer_tooltip_var=tk.BooleanVar(value=True)
        ttk.Checkbutton(app_defaults,text="Show layer-name tooltip when hovering over a film",
                        variable=self.show_layer_tooltip_var,
                        command=self._ui_preferences_changed).pack(anchor="w",pady=(0,3))
        ttk.Checkbutton(app_defaults,text="Show zoom controls on the preview sheet",
                        variable=self.show_zoom_controls_var,
                        command=self._ui_preferences_changed).pack(anchor="w",pady=(0,6))
        default_buttons=ttk.Frame(app_defaults); default_buttons.pack(fill="x")
        ttk.Button(default_buttons,text="Save current values as defaults",command=self._save_app_defaults).pack(fill="x")
        ttk.Button(default_buttons,text="Reset defaults",command=self._reset_app_defaults).pack(fill="x",pady=(4,0))

        self.info_var=tk.StringVar(value="Open a Gerber ZIP, Gerber RS-274X / X2 and Excellon, or Excellon file")
        self.status_var=tk.StringVar(value=("Ready — drop a Gerber ZIP, files, or project folder into the window" if DND_FILES is not None else "Ready — install tkinterdnd2 to enable drag and drop"))
        project_info=ttk.LabelFrame(program_tab,text="Current project",padding=8)
        project_info.pack(fill="x",pady=(8,0))
        ttk.Label(project_info,textvariable=self.info_var,wraplength=345,justify="left").pack(fill="x")
        ttk.Label(project_info,textvariable=self.status_var,wraplength=345,foreground="#8a4b00",justify="left").pack(fill="x",pady=(4,0))
        ttk.Label(program_tab,text="For true-size output, check printer scaling. When printing an exported PDF, use 100% / Actual size, not Fit to page.",wraplength=345,foreground="#555",justify="left").pack(fill="x",pady=(8,0))

        self.canvas=tk.Canvas(right,bg="#d9dde2",highlightthickness=0)
        self.canvas.pack(fill="both",expand=True)
        self.zoom_controls=ttk.Frame(right,padding=(5,4),relief="ridge",borderwidth=1)
        ttk.Button(self.zoom_controls,text="−",width=3,
                   command=lambda:self._step_zoom(1/1.25)).pack(side="left")
        ttk.Label(self.zoom_controls,textvariable=self.zoom_label,width=6,anchor="center").pack(side="left",padx=2)
        ttk.Button(self.zoom_controls,text="+",width=3,
                   command=lambda:self._step_zoom(1.25)).pack(side="left")
        ttk.Button(self.zoom_controls,text="Fit view",command=self.fit_view).pack(side="left",padx=(5,0))
        self._apply_zoom_controls_visibility()
        self.canvas.bind("<Configure>",lambda e:self.redraw())
        self.canvas.bind("<Motion>",self._preview_hover)
        self.canvas.bind("<Leave>",lambda e:self._hide_preview_tooltip())
        self.canvas.bind("<MouseWheel>",self._mouse_zoom)
        self.canvas.bind("<Button-4>",lambda e:(self._zoom_at(1.1,e.x,e.y),"break")[1])
        self.canvas.bind("<Button-5>",lambda e:(self._zoom_at(1/1.1,e.x,e.y),"break")[1])
        self.canvas.bind("<ButtonPress-1>",self._drag_start)
        self.canvas.bind("<B1-Motion>",self._drag_motion)
        self.canvas.bind("<ButtonRelease-1>",self._drag_end)
        # Middle or right mouse button pans the sheet; left button moves layers.
        self.canvas.bind("<ButtonPress-2>",self._pan_start)
        self.canvas.bind("<B2-Motion>",self._pan_motion)
        self.canvas.bind("<ButtonRelease-2>",self._pan_end)
        self.canvas.bind("<ButtonPress-3>",self._pan_start)
        self.canvas.bind("<B3-Motion>",self._pan_motion)
        self.canvas.bind("<ButtonRelease-3>",self._pan_end)

        self.root.bind("<Control-o>",self._shortcut_open)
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
            zips=[p for p in paths if p.suffix.lower()==".zip"]
            if zips and len(paths)>1:
                messagebox.showerror(APP_NAME,"Drop a Gerber ZIP by itself, or drop the individual Gerber/Excellon files. Do not mix a ZIP with separate layers.")
                return REFUSE_DROP
            self.load_file(str(paths[0]) if len(paths)==1 else [str(p) for p in paths])
            return DND_COPY
        except Exception as exc:
            messagebox.showerror(APP_NAME,f"Could not open the dropped file(s):\n{exc}")
            return REFUSE_DROP

    def _build_menubar(self):
        menubar=tk.Menu(self.root)
        file_menu=tk.Menu(menubar,tearoff=False)
        file_menu.add_command(label="Open Gerber / ZIP…",command=self.open_file,accelerator="Ctrl+O")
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

    def _show_keyboard_shortcuts(self):
        messagebox.showinfo(APP_NAME,"Keyboard shortcuts\n\n"
            "Ctrl+O — Open Gerber / ZIP / project files\n"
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
        callback()
        return "break"

    def _shortcut_open(self,event): return self._shortcut_result(self.open_file,event)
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
        if getattr(event,"state",0)&0x0001:
            return self._shortcut_result(self.clear_measurement,event)
        self.measure_mode_var.set(not self.measure_mode_var.get())
        self._toggle_measure_mode()
        return "break"

    def _field(self,parent,label,var,values=None):
        row=ttk.Frame(parent); row.pack(fill="x",pady=2)
        ttk.Label(row,text=label,width=25).pack(side="left")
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
                import shutil
                lpstat=shutil.which("lpstat")
                if lpstat:
                    result=subprocess.run([lpstat,"-a"],capture_output=True,text=True,timeout=8)
                    if result.returncode==0:
                        names=sorted({line.split()[0] for line in result.stdout.splitlines()
                                      if line.strip() and len(line.split())>1})
                    dest=subprocess.run([lpstat,"-d"],capture_output=True,text=True,timeout=8)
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
        if paths: self.load_file(paths[0] if len(paths)==1 else list(paths))

    def load_file(self,path):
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
        self.doc=doc
        self.settings_key=settings_key
        self.file_label.configure(text=display_name)
        self.file_menu.entryconfigure(self.save_settings_menu_index,state="normal")
        self._rebuild_layers()
        self._register_drop_targets()
        self._load_app_defaults()
        restored=self._load_board_settings()
        self._board_settings_loaded=restored
        self.info_var.set(f"Format: {doc.source_format}\nBoard size: {doc.width:.3f} × {doc.height:.3f} mm\nObjects: {len(doc.primitives)} · layers: {len(doc.layer_labels)}\nUnits: {doc.units}")
        self.status_var.set("\n".join(doc.warnings) if doc.warnings else
                            ("Board settings restored" if restored else f"{doc.source_format}: layers loaded"))
        self.zoom=1.0
        self.fit_view()

    def _settings_store_path(self):
        if os.name == "nt":
            base=Path(os.environ.get("APPDATA",str(Path.home()/"AppData"/"Roaming")))
        elif sys.platform == "darwin":
            base=Path.home()/"Library"/"Application Support"
        else:
            base=Path(os.environ.get("XDG_CONFIG_HOME",str(Path.home()/".config")))
        return base/"PCB_Print"/"settings.json"

    def _factory_app_defaults(self):
        return {
            "paper":"A4", "orientation":"Portrait", "cols":"2", "rows":"4",
            "gap":"5", "margin":"5", "printer_name":"",
            "mirror_pair":True, "negative":False, "frame":True,
            "frame_width":"0.25", "frame_offset":"1.0", "crosses":True,
            "cross_size":"2.5", "cross_offset":"2.0", "cross_width":"0.10",
            "sync_pair":False, "drag_group":False,
            "grid_visible":False, "grid_spacing":"5", "grid_snap":False,
            "show_layer_tooltip":True, "show_zoom_controls":True,
        }

    def _apply_app_defaults(self,data):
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
        if hasattr(self,"canvas"):
            self.redraw()

    def _load_app_defaults(self):
        try:
            store=json.loads(self._settings_store_path().read_text(encoding="utf-8"))
            defaults=store.get("defaults")
            if isinstance(defaults,dict):
                self._apply_app_defaults(defaults)
                return True
        except (OSError,ValueError,TypeError):
            pass
        self._apply_app_defaults(self._factory_app_defaults())
        return False

    def _apply_zoom_controls_visibility(self):
        controls=getattr(self,"zoom_controls",None)
        variable=getattr(self,"show_zoom_controls_var",None)
        if controls is None or variable is None:
            return
        if variable.get():
            controls.place(relx=1.0,rely=1.0,x=-12,y=-12,anchor="se")
            controls.lift()
        else:
            controls.place_forget()

    def _ui_preferences_changed(self):
        if not self.show_layer_tooltip_var.get():
            self._hide_preview_tooltip()
        self._apply_zoom_controls_visibility()
        try:
            path=self._settings_store_path()
            path.parent.mkdir(parents=True,exist_ok=True)
            try:
                store=json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(store,dict): store={}
            except (OSError,ValueError):
                store={"boards":{}}
            defaults=store.get("defaults")
            if not isinstance(defaults,dict): defaults={}
            defaults["show_layer_tooltip"]=bool(self.show_layer_tooltip_var.get())
            defaults["show_zoom_controls"]=bool(self.show_zoom_controls_var.get())
            store["defaults"]=defaults
            tmp=path.with_suffix(path.suffix+".tmp")
            tmp.write_text(json.dumps(store,ensure_ascii=False,indent=2),encoding="utf-8")
            tmp.replace(path)
        except Exception as exc:
            self.status_var.set(f"Could not save interface preferences: {exc}")

    def _layer_tooltip_setting_changed(self):
        # Backwards-compatible alias used by old settings profiles and tests.
        self._ui_preferences_changed()

    def _save_app_defaults(self):
        data={
            "paper":self.paper_var.get(), "orientation":self.orient_var.get(),
            "cols":self.cols_var.get(), "rows":self.rows_var.get(),
            "gap":self.gap_var.get(), "margin":self.margin_var.get(),
            "printer_name":self.printer_var.get(),
            "mirror_pair":bool(self.mirror_pair_var.get()),
            "negative":bool(self.negative_var.get()), "frame":bool(self.frame_var.get()),
            "frame_width":self.frame_width_var.get(), "frame_offset":self.frame_offset_var.get(),
            "crosses":bool(self.crosses_var.get()), "cross_size":self.cross_size_var.get(),
            "cross_offset":self.cross_offset_var.get(), "cross_width":self.cross_width_var.get(),
            "sync_pair":bool(self.sync_pair_var.get()), "drag_group":bool(self.drag_group_var.get()),
            "grid_visible":bool(self.grid_visible_var.get()),
            "grid_spacing":self.grid_spacing_var.get(),
            "grid_snap":bool(self.grid_snap_var.get()),
            "show_layer_tooltip":bool(self.show_layer_tooltip_var.get()),
            "show_zoom_controls":bool(self.show_zoom_controls_var.get()),
        }
        try:
            path=self._settings_store_path()
            path.parent.mkdir(parents=True,exist_ok=True)
            try: store=json.loads(path.read_text(encoding="utf-8"))
            except (OSError,ValueError): store={"boards":{}}
            store["defaults"]=data
            tmp=path.with_suffix(path.suffix+".tmp")
            tmp.write_text(json.dumps(store,ensure_ascii=False,indent=2),encoding="utf-8")
            tmp.replace(path)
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
            path=self._settings_store_path()
            try: store=json.loads(path.read_text(encoding="utf-8"))
            except (OSError,ValueError): store={"boards":{}}
            store.pop("defaults",None)
            path.parent.mkdir(parents=True,exist_ok=True)
            tmp=path.with_suffix(path.suffix+".tmp")
            tmp.write_text(json.dumps(store,ensure_ascii=False,indent=2),encoding="utf-8")
            tmp.replace(path)
            self.show_layer_tooltip_var.set(True)
            self.show_zoom_controls_var.set(True)
            self._hide_preview_tooltip()
            self._apply_zoom_controls_visibility()
            if not getattr(self,"_board_settings_loaded",False):
                self._apply_app_defaults(self._factory_app_defaults())
            self.status_var.set("Application defaults reset. The current board profile was not changed.")
            return True
        except Exception as e:
            messagebox.showerror(APP_NAME,f"Could not reset application settings:\n{e}")
            return False

    def _collect_board_settings(self):
        return {
            "schema_version":5,
            "paper":self.paper_var.get(), "orientation":self.orient_var.get(),
            "cols":self.cols_var.get(), "rows":self.rows_var.get(),
            "gap":self.gap_var.get(), "margin":self.margin_var.get(),
            "fit":False, "mirror_alt":False, "mirror_bottom":True,
            "printer_name":self.printer_var.get(),
            "mirror_pair":bool(self.mirror_pair_var.get()),
            "negative":bool(self.negative_var.get()), "frame":bool(self.frame_var.get()),
            "frame_width":self.frame_width_var.get(), "frame_offset":self.frame_offset_var.get(),
            "crosses":bool(self.crosses_var.get()), "cross_size":self.cross_size_var.get(),
            "cross_offset":self.cross_offset_var.get(), "cross_width":self.cross_width_var.get(),
            "sync_pair":bool(self.sync_pair_var.get()), "drag_group":bool(self.drag_group_var.get()),
            "grid_visible":bool(self.grid_visible_var.get()),
            "grid_spacing":self.grid_spacing_var.get(),
            "grid_snap":bool(self.grid_snap_var.get()),
            "selected_layers":sorted(self._selected()), "active_key":self._active_key(),
            "active_mirror_copy":bool(self.active_mirror_copy_var.get()),
            "transforms":{k:{"dx":v.dx,"dy":v.dy,"angle":v.angle_deg}
                          for k,v in self.layer_transforms.items()},
            "mirror_transforms":{k:{"dx":v.dx,"dy":v.dy,"angle":v.angle_deg}
                                 for k,v in self.mirror_transforms.items()},
            "tile_offsets":{f"{key}::{int(paired)}":[xy[0],xy[1]]
                            for (key,paired),xy in getattr(self,"tile_offsets",{}).items()},
            "tile_slots":{f"{key}::{int(paired)}":slot
                          for (key,paired),slot in getattr(self,"_tile_slots",{}).items()},
            "tile_slot_cols":getattr(self,"_tile_slot_cols",1),
            "tile_slot_rows":getattr(self,"_tile_slot_rows",1),
            "tile_layout_version":getattr(self,"_tile_layout_version",2),
            "tile_slot_origin":list(getattr(self,"_tile_slot_origin",(0.0,0.0))),
            "layout_display_shift":list(getattr(self,"_layout_display_shift",(0.0,0.0))),
        }

    def save_board_settings(self, silent=False):
        if not self.doc or not getattr(self,"settings_key",None):
            if not silent: messagebox.showinfo(APP_NAME,"Open a board or Gerber set first.")
            return False
        try:
            path=self._settings_store_path()
            path.parent.mkdir(parents=True,exist_ok=True)
            try: store=json.loads(path.read_text(encoding="utf-8"))
            except (OSError,ValueError): store={"boards":{}}
            boards=store.setdefault("boards",{})
            boards[self.settings_key]=self._collect_board_settings()
            tmp=path.with_suffix(path.suffix+".tmp")
            tmp.write_text(json.dumps(store,ensure_ascii=False,indent=2),encoding="utf-8")
            tmp.replace(path)
            if not silent: self.status_var.set(f"Board settings saved: {path}")
            return True
        except Exception as e:
            if not silent: messagebox.showerror(APP_NAME,f"Could not save board settings:\n{e}")
            return False

    def _load_board_settings(self):
        if not getattr(self,"settings_key",None): return False
        try:
            path=self._settings_store_path()
            store=json.loads(path.read_text(encoding="utf-8"))
            data=store.get("boards",{}).get(self.settings_key)
            if not isinstance(data,dict): return False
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
            boolean={"mirror_pair":self.mirror_pair_var,
                     "negative":self.negative_var,"frame":self.frame_var,
                     "crosses":self.crosses_var,"sync_pair":self.sync_pair_var,
                     "drag_group":self.drag_group_var,"grid_visible":self.grid_visible_var,
                     "grid_snap":self.grid_snap_var}
            for name,var in boolean.items():
                if name in data and (name!="mirror_pair" or self.gerber_mode): var.set(bool(data[name]))
            # Printing stays physically 1:1; bottom artwork is always mirrored for film output.
            self.fit_var.set(False); self.mirror_alt_var.set(False); self.mirror_bottom_var.set(True)
            if int(data.get("schema_version",1))<2:
                self.sync_pair_var.set(False)
            selected=set(data.get("selected_layers",[]))
            for key,var in self.vars.items(): var.set(key in selected)
            active=data.get("active_key")
            if active not in self.doc.layer_labels: active=next(iter(self.doc.layer_labels),None)
            display=next((d for d,k in self._layer_display_to_key.items() if k==active),None)
            if display: self.active_layer_var.set(display)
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
            self._tile_signature=None; self._tile_geometry_signature=None
            def _decode_tile_map(raw, cast_value):
                result={}
                if isinstance(raw,dict):
                    for name,value in raw.items():
                        try:
                            key,paired=name.rsplit("::",1)
                            if key in self.doc.layer_labels:
                                result[(key,bool(int(paired)))]=cast_value(value)
                        except (ValueError,TypeError,IndexError):
                            continue
                return result
            self.tile_offsets=_decode_tile_map(data.get("tile_offsets",{}),
                lambda value:(float(value[0]),float(value[1])))
            self._tile_slots=_decode_tile_map(data.get("tile_slots",{}),int)
            self._tile_slot_cols=max(1,int(data.get("tile_slot_cols",1)))
            self._tile_slot_rows=max(1,int(data.get("tile_slot_rows",1)))
            self._tile_layout_version=int(data.get("tile_layout_version",1))
            origin=data.get("tile_slot_origin",[0.0,0.0])
            self._tile_slot_origin=(float(origin[0]),float(origin[1])) if len(origin)>=2 else (0.0,0.0)
            self._restore_tile_slots=bool(self.tile_offsets and self._tile_slots)
            self._layout_bounds=None
            self._layout_anchor_center=None
            saved_shift=data.get("layout_display_shift",[0.0,0.0])
            self._layout_display_shift=[float(saved_shift[0]),float(saved_shift[1])] if len(saved_shift)>=2 else [0.0,0.0]
            self._active_layer_changed()
            return True
        except FileNotFoundError:
            return False
        except Exception as e:
            self.status_var.set(f"Could not restore settings: {e}")
            return False

    def _on_close(self):
        self.save_board_settings(silent=True)
        self.root.destroy()

    def _rebuild_layers(self):
        for w in self.layer_inner.winfo_children(): w.destroy()
        self.vars={}
        self._layer_display_to_key={}
        self.layer_transforms={k:LayerTransform() for k in self.doc.layer_labels}
        self.mirror_transforms={}
        self.active_mirror_copy_var.set(False)
        self.tile_offsets={}; self._tile_signature=None; self._tile_geometry_signature=None
        self._tile_slots={}; self._tile_slot_cols=1; self._tile_slot_rows=1; self._tile_layout_version=2; self._tile_slot_origin=(0.0,0.0)
        self._layout_bounds=None
        self._layout_anchor_center=None; self._layout_display_shift=[0.0,0.0]
        default_on=self.doc.default_on or {"gerber:profile"}
        self.gerber_mode=True
        if hasattr(self,"mirror_pair_chk"):
            self.mirror_pair_chk.state(["!disabled"])
        self.layers_frame.configure(text="Gerber films on sheet")
        self.layers_hint.configure(text="Select the layers to print; each is placed in its own tile. Choose the layer to edit in the placement tab.")
        for row in self.quick_group_rows: row.pack_forget()
        self.drag_group_chk.state(["!disabled"])
        labels_seen=set(); display_values=[]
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
            ttk.Checkbutton(self.layer_inner,text=text,variable=v,
                            command=self._selection_changed).pack(anchor="w",fill="x",pady=1)
        if hasattr(self,"transform_layer_combo"):
            self.transform_layer_combo.configure(values=display_values)
        if display_values:
            preferred = next((d for d,k in self._layer_display_to_key.items() if k=="gerber:copper_top"), None)
            if preferred is None:
                preferred = next((d for d,k in self._layer_display_to_key.items() if k in default_on), display_values[0])
            self.active_layer_var.set(preferred)
            if preferred in self._layer_display_to_key:
                self.vars[self._layer_display_to_key[preferred]].set(True)
            self._tile_signature = None
            self._active_layer_changed()

    def _target_layer_changed(self,event=None):
        key=self._active_key()
        if key and not self.vars[key].get():
            self.vars[key].set(True)
            self._tile_signature=None
        self._active_layer_changed()

    def _active_key(self):
        return self._layer_display_to_key.get(self.active_layer_var.get())

    def _active_layer_changed(self, event=None):
        key=self._active_key()
        if not key: return
        tr=(self.mirror_transforms.get(key,self.layer_transforms.get(key,LayerTransform()))
            if self.active_mirror_copy_var.get() else self.layer_transforms.get(key,LayerTransform()))
        self.move_x_var.set(f"{tr.dx:.3f}")
        self.move_y_var.set(f"{tr.dy:.3f}")
        self.angle_var.set(f"{tr.angle_deg:.3f}")
        if hasattr(self,"canvas"):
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

    def apply_transform(self):
        if not self.doc: return
        try:
            dx=float(self.move_x_var.get().replace(",","."))
            dy=float(self.move_y_var.get().replace(",","."))
            angle=float(self.angle_var.get().replace(",","."))
        except ValueError:
            messagebox.showerror(APP_NAME,"Offsets and angle must be numeric."); return
        targets=self._transform_targets(active_only=not self.drag_group_var.get())
        if not targets:
            messagebox.showinfo(APP_NAME,"Select or enable at least one layer."); return
        store=self.mirror_transforms if self.active_mirror_copy_var.get() else self.layer_transforms
        for key in targets:
            paired=bool(self.sync_pair_var.get() and mirror_partner(key,self.doc.layer_labels) in targets)
            layer_angle=-angle if paired and is_bottom_layer(key) else angle
            store[key]=LayerTransform(dx,dy,layer_angle)
        target_name="mirrored copies" if self.active_mirror_copy_var.get() else "layers"
        self.status_var.set(f"Transform applied to {target_name}: "+", ".join(self.doc.layer_labels.get(k,k) for k in sorted(targets)))
        self._tile_signature=None
        self.redraw()

    def rotate_active_90(self,direction):
        """Rotate the active film by a screen-relative quarter turn."""
        key=self._active_key()
        if not self.doc or not key:
            return
        paired=bool(self.active_mirror_copy_var.get())
        store=self.mirror_transforms if paired else self.layer_transforms
        base=store.get(key,self.layer_transforms.get(key,LayerTransform()))
        # The mirrored print copy reverses apparent rotation direction.
        delta=(-90.0 if direction>0 else 90.0) if paired else (90.0 if direction>0 else -90.0)
        store[key]=LayerTransform(base.dx,base.dy,base.angle_deg+delta)
        self._tile_signature=None
        self._active_layer_changed()
        self.status_var.set("Mirrored copy rotated by 90°" if paired else "Film rotated by 90°")

    def reset_transform(self):
        if not self.doc: return
        targets=self._transform_targets(active_only=not self.drag_group_var.get())
        if self.active_mirror_copy_var.get():
            for key in targets:
                self.mirror_transforms.pop(key,None)
        else:
            for key in targets:
                self.layer_transforms[key]=LayerTransform()
        self._tile_signature=None
        self._active_layer_changed()
        self.redraw()

    def _hit_test_preview_layer(self,x,y):
        """Pick a tile from its transformed board boundary, not from dark pixels."""
        for polygon,key,paired in reversed(getattr(self,"_preview_hit_regions",[])):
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
        if not getattr(self,"show_layer_tooltip_var",None) or not self.show_layer_tooltip_var.get():
            self._hide_preview_tooltip()
            return
        hit=self._hit_test_preview_layer(event.x,event.y) if self.doc else None
        if not hit:
            self._hide_preview_tooltip()
            return
        if hit==getattr(self,"_tooltip_target",None):
            return
        self._hide_preview_tooltip()
        self._tooltip_target=hit
        key,paired=hit
        label=self.doc.layer_labels.get(key,key)
        if paired:
            label += " — mirrored copy"
        self._tooltip_after_id=self.root.after(450,
            lambda:self._show_preview_tooltip(event.x_root,event.y_root,label,hit))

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
        hit=self._hit_test_preview_layer(event.x,event.y)
        if not hit: return
        clicked,clicked_pair=hit
        # Make the clicked layer/copy active so the transform fields follow the drag.
        display=next((d for d,k in self._layer_display_to_key.items() if k==clicked),None)
        if display:
            self.active_layer_var.set(display)
        self.active_mirror_copy_var.set(bool(clicked_pair))
        self._active_layer_changed()
        targets=self._transform_targets(active_only=not self.drag_group_var.get(),clicked_key=clicked)
        source=self.mirror_transforms if clicked_pair else self.layer_transforms
        starts={k:LayerTransform(source.get(k,self.layer_transforms.get(k,LayerTransform())).dx,
                                 source.get(k,self.layer_transforms.get(k,LayerTransform())).dy,
                                 source.get(k,self.layer_transforms.get(k,LayerTransform())).angle_deg) for k in targets}
        rotate=bool(getattr(event,"state",0) & 0x0001)  # Shift + left-drag rotates.
        center_screen=next(((sum(x for x,y in poly)/len(poly),sum(y for x,y in poly)/len(poly))
                            for poly,key,pair in self._preview_hit_regions
                            if key==clicked and pair==clicked_pair and len(poly)>=3),
                           (event.x,event.y))
        v=getattr(self,"_view_geometry",None) or {}
        anchor_sheet=(
            (center_screen[0]-v.get("page_x",0))/max(v.get("pxmm",1),1e-9),
            v.get("ph",0)-(center_screen[1]-v.get("page_y",0))/max(v.get("pxmm",1),1e-9))
        self._drag_state={"x":event.x,"y":event.y,"targets":targets,"starts":starts,
                          "paired":bool(clicked_pair),"mode":"rotate" if rotate else "move",
                          "bounds":self._layout_bounds,"signature":self._tile_signature,
                          "center_sheet":anchor_sheet,"applied_dx":0.0,"applied_dy":0.0}
        self.canvas.configure(cursor="crosshair" if rotate else "fleur")

    def _drag_motion(self,event):
        if self._measure_drag_motion(event):
            return
        if not self._drag_state or self.preview_scale_mm<=0: return
        state=self._drag_state
        store=self.mirror_transforms if state.get("paired") else self.layer_transforms
        if state["mode"]=="rotate":
            delta_angle=(event.x-state["x"])*0.5
            if state.get("paired"):
                delta_angle=-delta_angle  # mirror reverses the visible rotation direction
            for key,base in state["starts"].items():
                direction=-1 if self.sync_pair_var.get() and is_bottom_layer(key) else 1
                store[key]=LayerTransform(base.dx,base.dy,
                                          base.angle_deg+direction*delta_angle)
            self._layout_bounds=state.get("bounds")
            self._tile_signature=state.get("signature")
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
            store[key]=LayerTransform(base.dx+dx,base.dy+dy,base.angle_deg)

        # Translation is cheap at the Tk canvas level: move cached vector items
        # instead of rebuilding thousands of primitives for every mouse event.
        ddx=dx-state["applied_dx"]
        ddy=dy-state["applied_dy"]
        shift_x=ddx*self.preview_scale_mm
        shift_y=-ddy*self.preview_scale_mm
        for key in state["targets"]:
            tag=f"instance::{key}::{int(bool(state['paired']))}"
            self.canvas.move(tag,shift_x,shift_y)
        state["applied_dx"]=dx
        state["applied_dy"]=dy
        self._layout_bounds=state.get("bounds")
        self._tile_signature=state.get("signature")

    def _drag_end(self,event):
        if self._measure_drag_end(event):
            return
        if self._drag_state:
            self._drag_state=None
            self.canvas.configure(cursor="")
            if self._pending_redraw is not None:
                try: self.root.after_cancel(self._pending_redraw)
                except Exception: pass
                self._pending_redraw=None
            self._active_layer_changed()

    def auto_arrange_layers(self):
        if not self.doc:
            return
        self.layer_transforms={k:LayerTransform() for k in self.doc.layer_labels}
        self.mirror_transforms={}
        self._tile_signature=None
        self._tile_geometry_signature=None
        self._tile_slots={}; self._tile_slot_cols=1; self._tile_slot_rows=1; self._tile_layout_version=2; self._tile_slot_origin=(0.0,0.0)
        self.tile_offsets={}
        self._layout_bounds=None
        self._layout_anchor_center=None; self._layout_display_shift=[0.0,0.0]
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
        self._tile_signature=None
        self.status_var.set("Film selected. Check additional layers to place multiple films on this sheet.")
        self._active_layer_changed()

    def _selected(self): return {k for k,v in self.vars.items() if v.get()}

    def _output_selected(self):
        """Return exactly the checked layers (an empty selection prints nothing)."""
        return self._selected()

    def _selection_changed(self):
        selected=self._selected()
        if selected and self._active_key() not in selected:
            key=next(iter(sorted(selected)))
            display=next((d for d,k in self._layer_display_to_key.items() if k==key),None)
            if display: self.active_layer_var.set(display)
        self._tile_signature = None
        self._active_layer_changed()

    def _prepare_tile_layout(self, selected, paper=None, landscape=None, margin=None, gap=None):
        """Keep existing films fixed; place new films in the nearest free paper-grid slots."""
        if not self.doc:
            return
        selected=tuple(sorted(selected))
        pair_on=bool(self.mirror_pair_var.get())
        if paper is None:
            try:
                cols,rows,gap,margin,paper,landscape,fit=self._settings()
            except Exception:
                return
        if not selected:
            self._layout_bounds=None
            return
        try:
            fw,fo,cs,co,cw=self._photo_settings()
            frame_on=bool(self.frame_var.get())
            crosses_on=bool(self.crosses_var.get())
            frame_extent,cross_extent=_tile_annotation_extents(
                frame_on,fw,fo,crosses_on,cs,co,cw)
            pw,ph=PAPER_MM.get(paper,PAPER_MM["A4"])
            if landscape: pw,ph=ph,pw
            minx,miny,maxx,maxy=self.doc.board_bounds
            board_w=maxx-minx; board_h=maxy-miny
            # A square clearance covers unrotated and 90-degree films. Unlike
            # the previous circumcircle pitch, this uses sheet area efficiently.
            extent=max(frame_extent,cross_extent if crosses_on else 0.0)
            tile_side=max(board_w,board_h)+2*extent
            pitch=max(tile_side+max(0.0,gap),tile_side+0.5 if crosses_on else 0.0)
            grid_cols=max(1,int((pw-2*margin+max(0.0,gap))/max(pitch,1e-9)))
            grid_rows=max(1,int((ph-2*margin+max(0.0,gap))/max(pitch,1e-9)))
            if pair_on:
                grid_cols=max(2,grid_cols)

            geometry_signature=(paper,landscape,margin,gap,frame_on,fw,fo,
                                crosses_on,cs,co,cw)
            if geometry_signature!=getattr(self,"_tile_geometry_signature",None):
                restore=getattr(self,"_restore_tile_slots",False)
                old_offsets=dict(getattr(self,"tile_offsets",{})) if restore else {}
                old_slots=dict(getattr(self,"_tile_slots",{})) if restore else {}
                old_version=getattr(self,"_tile_layout_version",1)
                old_cols=getattr(self,"_tile_slot_cols",1)
                old_rows=getattr(self,"_tile_slot_rows",1)
                if restore and old_version>=2 and old_cols==grid_cols and old_rows==grid_rows:
                    self.tile_offsets=old_offsets
                    self._tile_slots=old_slots
                elif restore and old_offsets:
                    # Migrate profiles made by the earlier append-only placer:
                    # retain every saved offset, but mark its nearest new grid cell occupied.
                    self.tile_offsets=old_offsets
                    self._tile_slots={}
                    occupied=set()
                    for instance,offset in sorted(old_offsets.items()):
                        dx,dy=offset
                        candidates=sorted(range(grid_cols*grid_rows),key=lambda cell:
                            ((cell%grid_cols-(grid_cols-1)/2)*pitch-dx)**2 +
                            (((grid_rows-1)/2-cell//grid_cols)*pitch-dy)**2)
                        cell=next((c for c in candidates if c not in occupied),None)
                        if cell is None:
                            cell=grid_cols*grid_rows+len(occupied)
                        occupied.add(cell)
                        self._tile_slots[instance]=cell
                        row,col=divmod(cell,grid_cols)
                        self.tile_offsets[instance]=(
                            (col-(grid_cols-1)/2)*pitch,
                            ((grid_rows-1)/2-row)*pitch)
                else:
                    self.tile_offsets={}
                    self._tile_slots={}
                self._tile_slot_cols=grid_cols
                self._tile_slot_rows=grid_rows
                self._tile_layout_version=2
                self._tile_slot_origin=(0.0,0.0)
                self._restore_tile_slots=False
                self._tile_geometry_signature=geometry_signature

            # Profiles without a saved grid map are also safely migrated here.
            if self.tile_offsets and not self._tile_slots:
                occupied=set()
                for instance,offset in sorted(self.tile_offsets.items()):
                    dx,dy=offset
                    candidates=sorted(range(self._tile_slot_cols*self._tile_slot_rows),key=lambda cell:
                        ((cell%self._tile_slot_cols-(self._tile_slot_cols-1)/2)*pitch-dx)**2+
                        (((self._tile_slot_rows-1)/2-cell//self._tile_slot_cols)*pitch-dy)**2)
                    cell=next((c for c in candidates if c not in occupied),None)
                    if cell is None: cell=self._tile_slot_cols*self._tile_slot_rows+len(occupied)
                    occupied.add(cell); self._tile_slots[instance]=cell
                    row,col=divmod(cell,self._tile_slot_cols)
                    self.tile_offsets[instance]=(
                        (col-(self._tile_slot_cols-1)/2)*pitch,
                        ((self._tile_slot_rows-1)/2-row)*pitch)

            def cell_position(cell):
                row,col=divmod(cell,self._tile_slot_cols)
                return ((col-(self._tile_slot_cols-1)/2)*pitch,
                        ((self._tile_slot_rows-1)/2-row)*pitch)

            def free_cells():
                occupied=set(self._tile_slots.values())
                total=self._tile_slot_cols*self._tile_slot_rows
                inside=[c for c in range(total) if c not in occupied]
                inside.sort(key=lambda c:(abs(c//self._tile_slot_cols-(self._tile_slot_rows-1)/2),
                                          abs(c%self._tile_slot_cols-(self._tile_slot_cols-1)/2)))
                return inside,occupied

            def allocate_single(instance,near_cell=None):
                available,occupied=free_cells()
                if near_cell is not None and available:
                    nr,nc=divmod(near_cell,self._tile_slot_cols)
                    available.sort(key=lambda c:(abs(c//self._tile_slot_cols-nr)+abs(c%self._tile_slot_cols-nc),c))
                if available:
                    cell=available[0]
                else:
                    cell=self._tile_slot_cols*self._tile_slot_rows+sum(
                        1 for c in occupied if c>=self._tile_slot_cols*self._tile_slot_rows)
                self._tile_slots[instance]=cell
                self.tile_offsets[instance]=cell_position(cell)

            def allocate_pair(key):
                available,occupied=free_cells()
                candidates=[]
                center_row=(self._tile_slot_rows-1)/2
                center_col=(self._tile_slot_cols-1)/2
                for row in range(self._tile_slot_rows):
                    for col in range(self._tile_slot_cols-1):
                        left=row*self._tile_slot_cols+col
                        right=left+1
                        if left not in occupied and right not in occupied:
                            candidates.append((abs(row-center_row)+abs(col+0.5-center_col),row,col,left,right))
                if candidates:
                    _,row,col,left,right=min(candidates)
                else:
                    row=self._tile_slot_rows+sum(1 for c in occupied if c>=self._tile_slot_cols*self._tile_slot_rows)
                    col=max(0,(self._tile_slot_cols-2)//2)
                    left=row*self._tile_slot_cols+col; right=left+1
                    while left in occupied or right in occupied:
                        row+=1; left=row*self._tile_slot_cols+col; right=left+1
                for paired,cell in ((False,left),(True,right)):
                    instance=(key,paired)
                    self._tile_slots[instance]=cell
                    self.tile_offsets[instance]=cell_position(cell)

            for key in selected:
                regular=(key,False); mirrored=(key,True)
                if pair_on:
                    has_regular=regular in self._tile_slots
                    has_mirror=mirrored in self._tile_slots
                    if not has_regular and not has_mirror:
                        allocate_pair(key)
                    elif has_regular and not has_mirror:
                        allocate_single(mirrored,near_cell=self._tile_slots[regular])
                    elif has_mirror and not has_regular:
                        allocate_single(regular,near_cell=self._tile_slots[mirrored])
                elif regular not in self._tile_slots:
                    allocate_single(regular)

            instances=[(key,paired) for key in selected
                       for paired in ((False,True) if pair_on else (False,))]
            base={(key,paired):LayerTransform(
                        dx=self.tile_offsets.get((key,paired),(0.0,0.0))[0],
                        dy=self.tile_offsets.get((key,paired),(0.0,0.0))[1],
                        angle_deg=self._manual_transform(key,paired).angle_deg)
                  for key,paired in instances}
            self._layout_bounds=compute_layout_bounds(self.doc,set(selected),base,
                self.mirror_bottom_var.get(),self.negative_var.get(),frame_on,fw,
                crosses_on,cs,co,fo,pair_on)
        except Exception:
            self._layout_bounds=None

    def _manual_transform(self,key,paired=False):
        regular=getattr(self,"layer_transforms",{}).get(key,LayerTransform())
        if paired:
            return getattr(self,"mirror_transforms",{}).get(key,regular)
        return regular

    def _effective_transforms(self, selected, include_manual=True):
        pair_on=bool(self.mirror_pair_var.get() and self.doc)
        result={}
        for key in selected:
            for paired in ((False,True) if pair_on else (False,)):
                manual=self._manual_transform(key,paired) if include_manual else LayerTransform()
                base=self.tile_offsets.get((key,paired),(0.0,0.0))
                result[(key,paired)]=LayerTransform(base[0]+manual.dx,base[1]+manual.dy,manual.angle_deg)
        return result

    def _settings(self):
        if not self.doc: return None
        try:
            cols=max(1,min(30,int(self.cols_var.get())))
            rows=max(1,min(30,int(self.rows_var.get())))
            gap=max(0.0,float(self.gap_var.get().replace(",",".")))
            margin=max(0.0,float(self.margin_var.get().replace(",",".")))
        except ValueError:
            raise ValueError("Check the copy count, tile gap, and page margins.")
        return cols,rows,gap,margin,self.paper_var.get(),self.orient_var.get()=="Landscape",self.fit_var.get()

    def _photo_settings(self):
        try:
            fw=max(0.0,float(self.frame_width_var.get().replace(",",".")))
            fo=max(0.0,float(self.frame_offset_var.get().replace(",",".")))
            cs=max(0.1,float(self.cross_size_var.get().replace(",",".")))
            co=max(0.0,float(self.cross_offset_var.get().replace(",",".")))
            cw=max(0.02,float(self.cross_width_var.get().replace(",",".")))
        except ValueError:
            raise ValueError("Check the frame and registration mark settings.")
        return fw,fo,cs,co,cw

    def redraw(self):
        if not hasattr(self,"canvas"):
            return
        self.canvas.delete("all")
        self._preview_hit_regions=[]
        if not self.doc:
            return
        try:
            settings=self._settings()
            fw,fo,cs,co,cw=self._photo_settings()
        except Exception:
            return
        cols,rows,gap,margin,paper,landscape,fit=settings
        output=self._output_selected()
        if not output:
            self.scale_label.set("Scale: —")
            self.status_var.set("Select at least one layer for preview and printing.")
            return
        self._prepare_tile_layout(output,paper,landscape,margin,gap)
        effective=self._effective_transforms(output)
        pair_on=bool(self.mirror_pair_var.get())
        active_key=self._active_key()
        active_pair=bool(self.active_mirror_copy_var.get() and pair_on)
        # Manual X/Y placement is deliberately excluded from the page-centering
        # bounds, but it must be included in viewport culling or a moved film can
        # be incorrectly discarded when zooming in.
        visibility_bounds=compute_layout_bounds(
            self.doc,output,effective,self.mirror_bottom_var.get(),self.negative_var.get(),
            self.frame_var.get(),fw,self.crosses_var.get(),cs,co,fo,pair_on)
        copies_grid_unused=bool(len(output)>1 or pair_on)
        entry_state="disabled" if copies_grid_unused else "normal"
        self.cols_widget.configure(state=entry_state); self.rows_widget.configure(state=entry_state)
        self.mirror_alt_check.state(["disabled"] if copies_grid_unused else ["!disabled"])
        self.grid_hint.set("Grid disabled: checked layers are placed as separate tiles." if len(output)>1
                           else ("Grid disabled: printing the original and mirrored copy." if pair_on
                                 else "The N×M grid repeats one selected layer."))
        layout_bounds=self._layout_bounds or compute_layout_bounds(
            self.doc,output,self._effective_transforms(output,False),
            self.mirror_bottom_var.get(),self.negative_var.get(),
            self.frame_var.get(),fw,self.crosses_var.get(),cs,co,fo,pair_on)
        if len(output)>1 or pair_on:
            cols=rows=1
        center=((layout_bounds[0]+layout_bounds[2])/2,
                (layout_bounds[1]+layout_bounds[3])/2)
        if self._layout_anchor_center is None:
            self._layout_anchor_center=center
        else:
            self._layout_display_shift[0]+=center[0]-self._layout_anchor_center[0]
            self._layout_display_shift[1]+=center[1]-self._layout_anchor_center[1]
            self._layout_anchor_center=center
        try:
            pw,ph,scale,x0,y0,bw,bh=grid_geometry(
                self.doc,cols,rows,gap,margin,paper,landscape,fit,layout_bounds,
                allow_overflow=True)
            # Keep existing films at the same sheet coordinates when the
            # selected layout's bounding box changes (e.g. another layer is enabled).
            x0+=self._layout_display_shift[0]
            y0+=self._layout_display_shift[1]
        except Exception as e:
            self.scale_label.set("Scale: does not fit")
            self.status_var.set(str(e))
            return
        preview_grid_w=cols*bw+(cols-1)*gap
        preview_grid_h=rows*bh+(rows-1)*gap
        layout_fits=(preview_grid_w*scale<=pw-2*margin+1e-7 and
                     preview_grid_h*scale<=ph-2*margin+1e-7)
        scale_text=f"Print scale: {scale*100:.1f}%"+(" (1:1)" if abs(scale-1)<1e-6 else " (scaled down)")
        if not layout_fits:
            scale_text+=" — layout overflows sheet"
        self.scale_label.set(scale_text)
        if not layout_fits:
            self.status_var.set(f"The layout exceeds {paper} at 1:1. Preview is shown with overflow; printing remains blocked until it fits.")
        elif self.doc.warnings:
            self.status_var.set("\n".join(self.doc.warnings))
        elif len(output) > 1:
            self.status_var.set(f"Layers placed in separate tiles: {len(output)}")
        else:
            self.status_var.set(f"Photomask film: {self.doc.layer_labels.get(next(iter(output)), '')}")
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
        key=next(iter(output))
        guide_key=key
        preview_instances=[(k,paired) for k in sorted(output)
                           for paired in ((False,True) if pair_on else (False,))]
        visible_primitives=[(p,paired) for p in self.doc.primitives if p.key in output and p.pts
                            for paired in ((False,True) if pair_on else (False,))]
        minx,miny,maxx,maxy=self.doc.board_bounds
        for row in range(rows):
            for col in range(cols):
                ox=page_x+x0*pxmm+col*(bw+gap)*scale*pxmm
                oy=page_y+ph*pxmm-(y0+row*(bh+gap)*scale)*pxmm
                mirror_copy=self.mirror_alt_var.get() and (col%2==1)
                # Skip a copy only when its actual (manually transformed) bounds
                # are outside the viewport. Page bounds intentionally omit manual offsets.
                if not _bounds_visible_on_canvas(visibility_bounds,ox,oy,
                                                 scale*pxmm,cw_canvas,ch_canvas):
                    continue
                def map_preview(x,y,layer_key=guide_key,paired=False):
                    tx,ty=transform_xy(x,y,self.doc,layer_key,effective,
                                       self.mirror_bottom_var.get(),mirror_copy,paired)
                    return ox+tx*scale*pxmm,oy-ty*scale*pxmm

                # Hit-testing follows the transformed board outline/bounds, so
                # blank areas inside the board remain draggable too.
                for hit_key,hit_pair in preview_instances:
                    hit_poly=[map_preview(x,y,hit_key,hit_pair) for x,y in
                              ((minx,miny),(maxx,miny),(maxx,maxy),(minx,maxy))]
                    self._preview_hit_regions.append((hit_poly,hit_key,hit_pair))
                    if self.frame_var.get() and fw>0:
                        frame_extent=fo+fw
                        frame_poly=[map_preview(x,y,hit_key,hit_pair) for x,y in
                            ((minx-frame_extent,miny-frame_extent),
                             (maxx+frame_extent,miny-frame_extent),
                             (maxx+frame_extent,maxy+frame_extent),
                             (minx-frame_extent,maxy+frame_extent))]
                        self._preview_hit_regions.append((frame_poly,hit_key,hit_pair))

                # For a negative image the background is a separate board-area
                # fill. The optional registration frame is outside this area.
                if self.negative_var.get():
                    for bgkey,paired in preview_instances:
                        bg=[map_preview(minx,miny,bgkey,paired),map_preview(maxx,miny,bgkey,paired),
                            map_preview(maxx,maxy,bgkey,paired),map_preview(minx,maxy,bgkey,paired)]
                        self.canvas.create_polygon(*bg,fill="#080808",outline="",tags=("mask_background",f"layer::{bgkey}",f"instance::{bgkey}::{int(paired)}"))

                for p,paired in visible_primitives:
                    white=primitive_is_white(p,self.negative_var.get())
                    color="#ffffff" if white else "#080808"
                    # In normal preview clear-polarity areas erase to the white page.
                    tags=("primitive",f"layer::{p.key}",f"instance::{p.key}::{int(paired)}")
                    if p.kind=="circle":
                        cx,cy=p.pts[0]
                        r=abs(p.pts[1][0])
                        x,y=map_preview(cx,cy,p.key,paired)
                        rr=r*scale*pxmm
                        self.canvas.create_oval(x-rr,y-rr,x+rr,y+rr,
                            outline=color,fill=color if p.fill else "",
                            width=max(1,p.width*scale*pxmm),tags=tags)
                        if p.hole_d>0:
                            hr=p.hole_d/2*scale*pxmm
                            hole_color="#080808" if color=="#ffffff" else "#ffffff"
                            self.canvas.create_oval(x-hr,y-hr,x+hr,y+hr,
                                outline=hole_color,fill=hole_color,tags=tags)
                    else:
                        coords=[]
                        for x,y in p.pts:
                            xx,yy=map_preview(x,y,p.key,paired)
                            coords.extend((xx,yy))
                        xs_=coords[0::2]; ys_=coords[1::2]
                        if xs_ and (max(xs_)<-20 or min(xs_)>cw_canvas+20 or max(ys_)<-20 or min(ys_)>ch_canvas+20):
                            continue
                        if len(coords)>=4:
                            if p.fill:
                                self.canvas.create_polygon(*coords,outline=color,fill=color,
                                                           width=1,tags=tags)
                                if p.hole_d>0:
                                    cx=sum(x for x,y in p.pts)/len(p.pts)
                                    cy=sum(y for x,y in p.pts)/len(p.pts)
                                    xx,yy=map_preview(cx,cy,p.key,paired)
                                    rr=p.hole_d/2*scale*pxmm
                                    hole_color="#080808" if color=="#ffffff" else "#ffffff"
                                    self.canvas.create_oval(xx-rr,yy-rr,xx+rr,yy+rr,
                                        outline=hole_color,fill=hole_color,tags=tags)
                            else:
                                self.canvas.create_line(*coords,fill=color,
                                    width=max(1,p.width*scale*pxmm),joinstyle="round",capstyle="round",tags=tags)

                # A true outline-only frame outside the board extents. It never
                # fills the interior and remains visible against a negative field.
                for pkey,paired in preview_instances:
                    if self.frame_var.get() and fw>0:
                        frame_off=fo+fw/2
                        frame=[map_preview(minx-frame_off,miny-frame_off,pkey,paired),map_preview(maxx+frame_off,miny-frame_off,pkey,paired),
                               map_preview(maxx+frame_off,maxy+frame_off,pkey,paired),map_preview(minx-frame_off,maxy+frame_off,pkey,paired)]
                        frame.extend([frame[0]])
                        coords=[v for xy in frame for v in xy]
                        self.canvas.create_line(*coords,fill="#000000",
                            width=max(1,fw*scale*pxmm),joinstyle="miter",tags=("frame",f"layer::{pkey}",f"instance::{pkey}::{int(paired)}"))

                    if self.crosses_var.get():
                        mark_off=co+(fo+fw if self.frame_var.get() and fw>0 else 0.0)
                        centers=[(minx-mark_off,miny-mark_off),(maxx+mark_off,miny-mark_off),
                                 (minx-mark_off,maxy+mark_off),(maxx+mark_off,maxy+mark_off)]
                        for cx,cy in centers:
                            for x1,y1,x2,y2 in _cross_points(cx,cy,cs):
                                X1,Y1=map_preview(x1,y1,pkey,paired); X2,Y2=map_preview(x2,y2,pkey,paired)
                                self.canvas.create_line(X1,Y1,X2,Y2,fill="#000000",
                                    width=max(1,cw*scale*pxmm),tags=("registration",f"layer::{pkey}",f"instance::{pkey}::{int(paired)}"))

                    if pkey==active_key and paired==active_pair:
                        frame_clear=(fo+fw) if self.frame_var.get() and fw>0 else 0.0
                        cross_clear=(co+frame_clear+cs/2+cw/2) if self.crosses_var.get() else 0.0
                        selection_extent=max(frame_clear,cross_clear,0.6)
                        outline=[map_preview(minx-selection_extent,miny-selection_extent,pkey,paired),
                                 map_preview(maxx+selection_extent,miny-selection_extent,pkey,paired),
                                 map_preview(maxx+selection_extent,maxy+selection_extent,pkey,paired),
                                 map_preview(minx-selection_extent,maxy+selection_extent,pkey,paired)]
                        outline.append(outline[0])
                        outline_coords=[v for xy in outline for v in xy]
                        selection_tags=("active_selection",f"layer::{pkey}",
                                        f"instance::{pkey}::{int(paired)}")
                        self.canvas.create_line(*outline_coords,fill="#ffffff",width=5,
                                                tags=selection_tags)
                        self.canvas.create_line(*outline_coords,fill="#0878e8",width=2,
                                                dash=(6,3),tags=selection_tags)
                        screen_left=min(x for x,y in outline[:-1])
                        screen_top=min(y for x,y in outline[:-1])
                        badge_x=max(page_x+2,screen_left)
                        badge_y=max(page_y+2,screen_top-20)
                        active_name=self.doc.layer_labels.get(pkey,pkey)
                        badge_text="ACTIVE · "+active_name+(" · mirrored" if paired else "")
                        text_id=self.canvas.create_text(badge_x+5,badge_y+3,anchor="nw",
                            text=badge_text,fill="#ffffff",font=("Segoe UI",8,"bold"),
                            tags=selection_tags)
                        badge_box=self.canvas.bbox(text_id)
                        if badge_box:
                            badge_rect=self.canvas.create_rectangle(
                                badge_box[0]-4,badge_box[1]-2,badge_box[2]+4,badge_box[3]+2,
                                fill="#0878e8",outline="#0878e8",tags=selection_tags)
                            self.canvas.tag_lower(badge_rect,text_id)
        self.canvas.create_text(page_x+8,page_y+8,anchor="nw",
            text=f"{paper}  |  {self.doc.width:.2f} × {self.doc.height:.2f} mm  |  {cols} × {rows}",
            fill="#a0a5ab",font=("Segoe UI",8))
        self._draw_measurement()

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

    def _draw_measurement(self):
        if not hasattr(self,"canvas"):
            return
        self.canvas.delete("measurement")
        v=getattr(self,"_view_geometry",None)
        if not v:
            return
        pairs=list(getattr(self,"_measurements",[]))
        live=getattr(self,"_measure_state",None)
        if live is not None:
            pairs.append((live["start"],live["end"]))
        for index,(start,end) in enumerate(pairs,1):
            x1=v["page_x"]+start[0]*v["pxmm"]
            y1=v["page_y"]+(v["ph"]-start[1])*v["pxmm"]
            x2=v["page_x"]+end[0]*v["pxmm"]
            y2=v["page_y"]+(v["ph"]-end[1])*v["pxmm"]
            dx=end[0]-start[0]; dy=end[1]-start[1]
            distance=math.hypot(dx,dy)
            is_live=live is not None and index==len(pairs)
            line_options={"fill":"#d62728","width":2,"tags":("measurement",)}
            if is_live:
                line_options["dash"]=(5,3)
            self.canvas.create_line(x1,y1,x2,y2,**line_options)
            for x,y,label in ((x1,y1,"A"),(x2,y2,"B")):
                self.canvas.create_oval(x-4,y-4,x+4,y+4,fill="#d62728",outline="white",width=1,tags=("measurement",))
                self.canvas.create_text(x+7,y-7,text=label,fill="#a81919",
                    font=("Segoe UI",9,"bold"),anchor="sw",tags=("measurement",))
            prefix="" if is_live else f"{index}: "
            self.canvas.create_text((x1+x2)/2,(y1+y2)/2-12,
                text=f"{prefix}{distance:.3f} mm  (ΔX {dx:.2f}, ΔY {dy:.2f})",
                fill="#a81919",font=("Segoe UI",9,"bold"),anchor="s",tags=("measurement",))
        self.canvas.tag_raise("measurement")

    def clear_measurement(self):
        self._measurements=[]
        self._measure_state=None
        if hasattr(self,"canvas"):
            self.canvas.delete("measurement")

    def _schedule_redraw(self):
        if self._pending_redraw is None:
            self._pending_redraw=self.root.after(20,self._run_scheduled_redraw)

    def _run_scheduled_redraw(self):
        self._pending_redraw=None
        self.redraw()

    def fit_view(self):
        self.zoom=1.0
        self.pan_x=0.0
        self.pan_y=0.0
        self.redraw()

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
        old=self._view_geometry
        old_zoom=self.zoom
        new_zoom=max(0.10,min(8.0,self.zoom*factor))
        if abs(new_zoom-old_zoom)<1e-12:
            return
        if old:
            old_scale=old["pxmm"]
            if old_scale>0:
                anchor_x=(x-old["page_x"])/old_scale
                anchor_y=(y-old["page_y"])/old_scale
                self.zoom=new_zoom
                cw=max(1,self.canvas.winfo_width())
                ch=max(1,self.canvas.winfo_height())
                pw=old["pw"]; ph=old["ph"]
                base=old["base_pxmm"]
                new_scale=base*self.zoom
                new_page_x=(cw-pw*new_scale)/2
                new_page_y=(ch-ph*new_scale)/2
                self.pan_x=x-anchor_x*new_scale-new_page_x
                self.pan_y=y-anchor_y*new_scale-new_page_y
            else:
                self.zoom=new_zoom
        else:
            self.zoom=new_zoom
        self.redraw()

    def _pan_start(self,event):
        self._pan_state=(event.x,event.y,self.pan_x,self.pan_y)
        self.canvas.configure(cursor="fleur")

    def _pan_motion(self,event):
        if not self._pan_state:
            return
        x0,y0,px0,py0=self._pan_state
        self.pan_x=px0+(event.x-x0)
        self.pan_y=py0+(event.y-y0)
        self.redraw()

    def _pan_end(self,event=None):
        self._pan_state=None
        self.canvas.configure(cursor="")

    def export_pdf(self):
        if not self.doc:
            messagebox.showinfo(APP_NAME,"Open a Gerber/Excellon set first."); return
        p=filedialog.asksaveasfilename(title="Save vector PDF",defaultextension=".pdf",initialfile=Path(self.doc.filename).stem+("_photomask_negative" if self.negative_var.get() else "_print")+".pdf",filetypes=[("PDF","*.pdf")])
        if not p: return
        try:
            cols,rows,gap,margin,paper,landscape,fit=self._settings()
            fw,fo,cs,co,cw=self._photo_settings()
            selected=self._output_selected()
            if not selected:
                messagebox.showinfo(APP_NAME,"Select at least one layer to print."); return
            self._prepare_tile_layout(selected,paper,landscape,margin,gap)
            if len(selected)>1: cols=rows=1
            effective=self._effective_transforms(selected)
            fw0,fo0,cs0,co0,cw0=self._photo_settings()
            pair_on=bool(self.mirror_pair_var.get())
            layout=self._layout_bounds or compute_layout_bounds(self.doc,selected,self._effective_transforms(selected,False),
                self.mirror_bottom_var.get(),self.negative_var.get(),self.frame_var.get(),fw0,self.crosses_var.get(),cs0,co0,fo0,pair_on)
            scale=write_pdf(self.doc,p,selected,cols,rows,gap,margin,paper,landscape,fit,
                            self.mirror_alt_var.get(),self.mirror_bottom_var.get(),False,
                            negative_mask=self.negative_var.get(),transforms=effective,
                            frame_enabled=self.frame_var.get(),frame_width=fw,frame_offset=fo,
                            crosses_enabled=self.crosses_var.get(),cross_size=cs,cross_offset=co,cross_width=cw,
                            layout_bounds_override=layout,mirror_pair_enabled=pair_on,
                            layout_origin_shift=tuple(self._layout_display_shift))
        except Exception as e:
            messagebox.showerror("Could not create PDF",str(e)); return
        mode="negative for photoresist" if self.negative_var.get() else "positive polarity"
        self.status_var.set(f"PDF created: {Path(p).name} — {scale*100:.1f}% — {mode}")
        if messagebox.askyesno(APP_NAME,"PDF is ready. Open it for printing?"):
            self._open_external(p)

    def print_sheet(self):
        """Print directly through the native printer API on Windows; use CUPS elsewhere."""
        if not self.doc:
            messagebox.showinfo(APP_NAME,"Open a board or Gerber set first.")
            return
        if not self._output_selected():
            messagebox.showinfo(APP_NAME,"Select at least one layer to print.")
            return
        backend_note=("On Windows, printing uses Python GDI directly."
                      if os.name=="nt" else
                      "On Linux, a temporary PDF will be sent to the CUPS/lp queue.")
        if not messagebox.askyesno(APP_NAME,
                f"Send the current sheet to printer «{self.printer_var.get() or 'system default'}»?\n\n"
                f"{backend_note}"):
            return
        tmp_path=None
        try:
            cols,rows,gap,margin,paper,landscape,fit=self._settings()
            fw,fo,cs,co,cw=self._photo_settings()
            selected=self._output_selected()
            self._prepare_tile_layout(selected,paper,landscape,margin,gap)
            pair_on=bool(self.mirror_pair_var.get())
            if len(selected)>1 or pair_on:
                cols=rows=1
            transforms=self._effective_transforms(selected)
            bounds=self._layout_bounds or compute_layout_bounds(
                self.doc,selected,transforms,self.mirror_bottom_var.get(),self.negative_var.get(),
                self.frame_var.get(),fw,self.crosses_var.get(),cs,co,fo,pair_on)

            if os.name=="nt":
                try:
                    from windows_print import print_sheet_gdi
                except ImportError:
                    from .windows_print import print_sheet_gdi
                scale=print_sheet_gdi(
                    self.doc,selected,cols=cols,rows=rows,gap=gap,margin=margin,
                    paper=paper,landscape=landscape,fit=fit,
                    mirror_alt=self.mirror_alt_var.get(),mirror_bottom=self.mirror_bottom_var.get(),
                    negative_mask=self.negative_var.get(),transforms=transforms,
                    frame_enabled=self.frame_var.get(),frame_width=fw,frame_offset=fo,
                    crosses_enabled=self.crosses_var.get(),cross_size=cs,
                    cross_offset=co,cross_width=cw,mirror_pair_enabled=pair_on,
                    printer_name=self.printer_var.get() or None,
                    devmode=self._printer_devmodes.get(self.printer_var.get()),
                    layout_bounds_override=bounds,
                    layout_origin_shift=tuple(self._layout_display_shift))
                self.status_var.set(f"Sent through GDI: {self.printer_var.get() or 'default printer'} · {paper} · {scale*100:.1f}%")
                return

            # Unix-like systems: submit the generated vector PDF straight to CUPS/lpr.
            import shutil
            command=shutil.which("lp") or shutil.which("lpr")
            if not command:
                raise RuntimeError("System print command lp/lpr was not found.")
            fd,tmp_name=tempfile.mkstemp(prefix="PCB_Print_",suffix=".pdf")
            os.close(fd); tmp_path=Path(tmp_name)
            scale=write_pdf(self.doc,str(tmp_path),selected,cols,rows,gap,margin,paper,landscape,fit,
                self.mirror_alt_var.get(),self.mirror_bottom_var.get(),False,
                negative_mask=self.negative_var.get(),transforms=transforms,
                frame_enabled=self.frame_var.get(),frame_width=fw,frame_offset=fo,
                crosses_enabled=self.crosses_var.get(),cross_size=cs,cross_offset=co,cross_width=cw,
                layout_bounds_override=bounds,mirror_pair_enabled=pair_on,
                layout_origin_shift=tuple(self._layout_display_shift))
            # CUPS defaults may fit a PDF to the selected media. Request no
            # scaling so the board artwork remains 1:1; printer margins can
            # still clip page edges on some devices.
            no_scale=["-o","print-scaling=none"]
            if Path(command).name=="lp":
                print_cmd=([command,"-d",self.printer_var.get(),*no_scale,str(tmp_path)]
                           if self.printer_var.get() else [command,*no_scale,str(tmp_path)])
            else:
                print_cmd=([command,"-P",self.printer_var.get(),*no_scale,str(tmp_path)]
                           if self.printer_var.get() else [command,*no_scale,str(tmp_path)])
            result=subprocess.run(print_cmd,capture_output=True,text=True,timeout=30)
            if result.returncode:
                raise RuntimeError((result.stderr or result.stdout or "System printing failed.").strip())
            self.status_var.set(f"Sheet submitted to print queue · {paper} · {scale*100:.1f}%")
            tmp_path.unlink(missing_ok=True)
            tmp_path=None
        except Exception as e:
            if tmp_path is not None:
                try: tmp_path.unlink(missing_ok=True)
                except OSError: pass
            messagebox.showerror(APP_NAME,f"Could not print sheet:\n{e}")

    def _open_external(self,path):
        try:
            if hasattr(os,"startfile"): os.startfile(path)
            elif sys.platform=="darwin": subprocess.Popen(["open",path])
            else: subprocess.Popen(["xdg-open",path])
        except Exception:
            messagebox.showinfo(APP_NAME,f"File saved:\n{path}")

    def export_all_layers(self):
        if not self.doc:
            messagebox.showinfo(APP_NAME,"Open a Gerber ZIP or project first.")
            return
        folder=filedialog.askdirectory(title="Folder for individual layer films")
        if not folder:
            return
        try:
            cols,rows,gap,margin,paper,landscape,fit=self._settings()
            fw,fo,cs,co,cw=self._photo_settings()
            keys=[k for k in self.doc.layer_labels if self.doc.layer_counts.get(k,0)>0]
            if not keys:
                raise ValueError("The set contains no layers with geometry.")
            from re import sub
            made=[]
            for index,key in enumerate(keys,1):
                label=self.doc.layer_labels.get(key,key)
                safe=sub(r"[^A-Za-z0-9_-]+","_",label).strip("_") or f"layer_{index}"
                filename=f"{index:02d}_{safe}{'_NEG' if self.negative_var.get() else ''}.pdf"
                out=Path(folder)/filename
                pair_on=bool(self.mirror_pair_var.get())
                if pair_on:
                    cols=rows=1
                    manual=self.layer_transforms.get(key,LayerTransform())
                    mirror_manual=self.mirror_transforms.get(key,manual)
                    angle=math.radians(manual.angle_deg)
                    mirror_angle=math.radians(mirror_manual.angle_deg)
                    rotated_w=max(self.doc.width*abs(math.cos(a))+self.doc.height*abs(math.sin(a))
                                  for a in (angle,mirror_angle))
                    frame_extent,cross_extent=_tile_annotation_extents(
                        self.frame_var.get(),fw,fo,self.crosses_var.get(),cs,co,cw)
                    pitch=max(rotated_w+2*frame_extent+max(0.0,gap),
                              rotated_w+2*cross_extent+0.5 if self.crosses_var.get() else 0.0)
                    transforms={(key,False):LayerTransform(dx=manual.dx-pitch/2,dy=manual.dy,angle_deg=manual.angle_deg),
                                (key,True):LayerTransform(dx=mirror_manual.dx+pitch/2,dy=mirror_manual.dy,angle_deg=mirror_manual.angle_deg)}
                    bounds=compute_layout_bounds(self.doc,{key},transforms,self.mirror_bottom_var.get(),
                        self.negative_var.get(),self.frame_var.get(),fw,self.crosses_var.get(),cs,co,fo,True)
                else:
                    transforms=self.layer_transforms
                    bounds=None
                scale=write_pdf(self.doc,str(out),{key},cols,rows,gap,margin,paper,landscape,fit,
                    self.mirror_alt_var.get(),self.mirror_bottom_var.get(),False,
                    negative_mask=self.negative_var.get(),transforms=transforms,
                    frame_enabled=self.frame_var.get(),frame_width=fw,frame_offset=fo,
                    crosses_enabled=self.crosses_var.get(),cross_size=cs,cross_offset=co,cross_width=cw,
                    layout_bounds_override=bounds,mirror_pair_enabled=pair_on)
                made.append(out.name)
        except Exception as e:
            messagebox.showerror(APP_NAME,f"Could not export all layers: {e}")
            return
        self.status_var.set(f"Individual film PDFs created: {len(made)}")
        messagebox.showinfo(APP_NAME,"Done. Each Gerber layer was saved as a separate PDF:\n\n"+"\n".join(made[:12])+
                            (f"\n… and {len(made)-12}" if len(made)>12 else ""))

    def export_svg(self):
        if not self.doc:
            messagebox.showinfo(APP_NAME,"Open a Gerber/Excellon set first."); return
        p=filedialog.asksaveasfilename(title="Save vector SVG",defaultextension=".svg",initialfile=Path(self.doc.filename).stem+("_photomask_negative" if self.negative_var.get() else "_board")+".svg",filetypes=[("SVG","*.svg")])
        if not p:return
        try:
            fw,fo,cs,co,cw=self._photo_settings()
            selected=self._output_selected()
            if not selected:
                messagebox.showinfo(APP_NAME,"Select at least one layer to export."); return
            self._prepare_tile_layout(selected)
            effective=self._effective_transforms(selected)
            write_svg(self.doc,p,selected,mirror_bottom=self.mirror_bottom_var.get(),
                      negative_mask=self.negative_var.get(),transforms=effective,
                      frame_enabled=self.frame_var.get(),frame_width=fw,frame_offset=fo,
                      crosses_enabled=self.crosses_var.get(),cross_size=cs,cross_offset=co,cross_width=cw,
                      layout_bounds_override=self._layout_bounds,
                      mirror_pair_enabled=bool(self.mirror_pair_var.get()))
        except Exception as e: messagebox.showerror(APP_NAME,str(e)); return
        self.status_var.set(f"SVG created: {Path(p).name}")
        messagebox.showinfo(APP_NAME,"Vector SVG saved.")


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
    root=TkinterDnD.Tk() if TkinterDnD is not None else tk.Tk()
    try:
        style=ttk.Style(root)
        if "vista" in style.theme_names(): style.theme_use("vista")
    except Exception: pass
    app=PCBPrintApp(root,initial)
    root.mainloop()

if __name__=="__main__":
    raise SystemExit(main() or 0)
