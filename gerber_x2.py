#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Small dependency-free Gerber RS-274X / X2 and Excellon importer.

The importer intentionally keeps Gerber layers separate.  It supports the
commands used by DipTrace 5.3 exports and common RS-274X constructs.  Unknown
or geometrically difficult aperture strokes are reported as warnings.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Optional


@dataclass
class GShape:
    kind: str
    pts: list[tuple[float, float]]
    width: float = 0.1
    fill: bool = False
    hole_d: float = 0.0
    polarity: str = "dark"


@dataclass
class GLayer:
    key: str
    label: str
    function: str
    shapes: list[GShape] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source_name: str = ""


@dataclass
class Aperture:
    kind: str
    params: list[float] = field(default_factory=list)
    macro_shapes: list[tuple[str, list[tuple[float, float]], float, bool]] = field(default_factory=list)


_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_COORD = re.compile(r"([XYIJ])([+-]?(?:\d+(?:\.\d*)?|\.\d+))")


def _decode(data: bytes) -> str:
    # Gerber command language is ASCII. Invalid bytes, if any, are filenames
    # from ZIP entries rather than command data.
    return data.decode("ascii", errors="replace").replace("\x00", "")


def _file_function(text: str) -> str:
    # X2 attributes are commonly emitted as G04 comments, while some tools use
    # parameter-style %TF blocks. Accept both forms; plain RS-274X still falls
    # back to filename-based layer identification.
    m = re.search(r"(?:%TF\.FileFunction,|G04\s*#@!\s*TF\.FileFunction,)\s*([^*%]+)", text, re.I)
    return m.group(1).strip() if m else ""


def _infer_function(name: str) -> str:
    s = name.lower().replace(" ", "_")
    rules = [
        (r"(non.?plated|npth|\bnpt\b)", "NonPlated,1,2,NPTH,Drill"),
        (r"(edge.?cuts|outline|profile|board.?outline|\.gko$|\.gm1$)", "Profile"),
        (r"(f[._-]?cu|\.gtl$|top.?copper|copper.?top|\.cmp$|[-_.]gtl\b)", "Copper,L1,Top"),
        (r"(b[._-]?cu|\.gbl$|bottom.?copper|copper.?bottom|\.sol$|[-_.]gbl\b)", "Copper,L2,Bot"),
        (r"(f[._-]?mask|\.gts$|top.?mask|soldermask.?top|[-_.]gts\b)", "Soldermask,Top"),
        (r"(b[._-]?mask|\.gbs$|bottom.?mask|soldermask.?bottom|[-_.]gbs\b)", "Soldermask,Bot"),
        (r"(f[._-]?paste|\.gtp$|top.?paste|[-_.]gtp\b)", "Paste,Top"),
        (r"(b[._-]?paste|\.gbp$|bottom.?paste|[-_.]gbp\b)", "Paste,Bot"),
        (r"(f[._-]?silk|\.gto$|top.?silk|legend.?top|[-_.]gto\b)", "Legend,Top"),
        (r"(b[._-]?silk|\.gbo$|bottom.?silk|legend.?bottom|[-_.]gbo\b)", "Legend,Bot"),
        (r"(plated|pth)", "Plated,1,2,PTH,Drill"),
        (r"(drill|\.drl$|\.xln$)", "Drill"),
    ]
    for pattern, value in rules:
        if re.search(pattern, s):
            return value
    return ""


def _layer_identity(function: str, filename: str) -> tuple[str, str, str]:
    parts = [p.strip() for p in function.split(",") if p.strip()]
    norm = ",".join(parts).lower()
    if parts:
        first = parts[0].lower()
        side = next((p.lower() for p in parts[1:] if p.lower() in ("top", "bot", "bottom")), "")
        side_label = "Top" if side == "top" else ("Bottom" if side in ("bot", "bottom") else "")
        if first == "copper":
            layer_no = next((p for p in parts[1:] if p.upper().startswith("L")), "")
            suffix = f" ({layer_no})" if layer_no else ""
            label = f"Copper — {side_label or 'Layer'}{suffix}"
            key = "gerber:copper_" + ("top" if side == "top" else "bottom" if side else layer_no.lower() or "other")
            return key, label, "copper"
        maps = {
            "soldermask": ("Solder mask", "mask"),
            "paste": ("Solder paste", "paste"),
            "legend": ("Silkscreen", "legend"),
            "drawing": ("Board graphics", "drawing"),
            "assembly": ("Assembly layer", "assembly"),
        }
        if first in maps:
            title, kind = maps[first]
            side_suffix = "_top" if side == "top" else "_bottom" if side in ("bot", "bottom") else ""
            return f"gerber:{kind}{side_suffix}", f"{title} — {side_label}".rstrip(" —"), kind
        if first == "profile":
            return "gerber:profile", "Board outline", "profile"
        if first in ("plated", "nonplated") or "drill" in [p.lower() for p in parts]:
            # NPTH contains the substring PTH; test it before the plated case.
            plated = first == "plated" or ("pth" in norm.lower() and "npth" not in norm.lower() and first != "nonplated")
            return ("gerber:drill_pth", "Plated drill holes", "drill") if plated else ("gerber:drill_npth", "Non-plated drill holes", "drill")
    guessed = _infer_function(filename)
    if guessed and guessed != function:
        return _layer_identity(guessed, filename)
    stem = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    safe = re.sub(r"[^a-z0-9]+", "_", stem.lower()).strip("_") or "unknown"
    return f"gerber:other_{safe}", f"Gerber — {stem}", "other"


def _parse_macros(text: str):
    """Collect %AM...% blocks. A macro ends at the closing '%', not at '0*%'."""
    macros: dict[str, list[str]] = {}
    pat = re.compile(r"%AM([^*%\s]+)\*(.*?)%", re.S)
    for m in pat.finditer(text):
        recs = []
        for rec in m.group(2).split("*"):
            rec = rec.strip()
            if not rec or re.match(r"0(\s|$)", rec):  # empty / comment primitive
                continue
            recs.append(re.sub(r"\s+", "", rec))
        macros[m.group(1)] = recs
    return macros, pat.sub("", text)


def _eval_expr(expr: str, variables: dict[int, float]) -> float:
    """Evaluate a Gerber macro arithmetic expression ($1x2+0.5 ...)."""
    e = expr.replace("X", "*").replace("x", "*")
    e = re.sub(r"\$(\d+)", lambda m: repr(float(variables.get(int(m.group(1)), 0.0))), e)
    if not re.fullmatch(r"[0-9eE.+\-*/() ]*", e) or not e.strip():
        raise ValueError(expr)
    return float(eval(e, {"__builtins__": {}}, {}))  # only digits/operators pass the check above


def _rot(pts, deg):
    if not deg:
        return pts
    a = math.radians(deg); c, s = math.cos(a), math.sin(a)
    return [(x*c-y*s, x*s+y*c) for x, y in pts]


def _macro_instantiate(records: list[str], params: list[float], unit_scale: float, notes: set):
    """Expand a macro with its parameters into local shapes (scaled to mm)."""
    variables = {i+1: v for i, v in enumerate(params)}
    result = []
    for rec in records:
        try:
            if rec.startswith("$"):
                name, expr = rec.split("=", 1)
                variables[int(name[1:])] = _eval_expr(expr, variables)
                continue
            parts = rec.split(",")
            code = int(parts[0])
            v = [_eval_expr(x, variables) for x in parts[1:] if x != ""]
            if code == 1 and len(v) >= 4:        # circle: exp, dia, cx, cy[, rot]
                exp, dia, cx, cy = v[:4]
                (cx, cy), = _rot([(cx, cy)], v[4] if len(v) > 4 else 0.0)
                result.append(("circle", [(cx, cy), (dia/2, 0.0)], bool(exp)))
            elif code in (2, 20) and len(v) >= 7:  # vector line: exp, w, x1,y1,x2,y2, rot
                exp, w, x1, y1, x2, y2, rot = v[:7]
                dx, dy = x2-x1, y2-y1; ln = math.hypot(dx, dy)
                if ln > 0:
                    nx, ny = -dy/ln*w/2, dx/ln*w/2
                    pts = [(x1+nx, y1+ny), (x2+nx, y2+ny), (x2-nx, y2-ny), (x1-nx, y1-ny)]
                    result.append(("polygon", _rot(pts, rot), bool(exp)))
            elif code == 21 and len(v) >= 6:     # center line: exp, w, h, cx, cy, rot
                exp, w, h, cx, cy, rot = v[:6]
                pts = [(cx-w/2, cy-h/2), (cx+w/2, cy-h/2), (cx+w/2, cy+h/2), (cx-w/2, cy+h/2)]
                result.append(("polygon", _rot(pts, rot), bool(exp)))
            elif code == 22 and len(v) >= 6:     # lower-left line: exp, w, h, x, y, rot
                exp, w, h, x0, y0, rot = v[:6]
                pts = [(x0, y0), (x0+w, y0), (x0+w, y0+h), (x0, y0+h)]
                result.append(("polygon", _rot(pts, rot), bool(exp)))
            elif code == 4 and len(v) >= 3:      # outline: exp, n, x0,y0 ... xn,yn, rot
                exp, n = v[0], int(v[1])
                coords = v[2:2+2*(n+1)]
                pts = [(coords[i], coords[i+1]) for i in range(0, len(coords)-1, 2)]
                rot = v[2+2*(n+1)] if len(v) > 2+2*(n+1) else 0.0
                if len(pts) >= 3:
                    result.append(("polygon", _rot(pts, rot), bool(exp)))
            elif code == 5 and len(v) >= 6:      # regular polygon: exp, n, cx, cy, dia, rot
                exp, n, cx, cy, dia, rot = v[:6]
                n = max(3, min(128, int(n)))
                pts = [(dia/2*math.cos(2*math.pi*i/n), dia/2*math.sin(2*math.pi*i/n)) for i in range(n)]
                pts = [(x+cx, y+cy) for x, y in _rot(pts, rot)]
                result.append(("polygon", pts, bool(exp)))
            elif code in (6, 7):
                notes.add(f"macro primitive {code} (moire/thermal) is unsupported and was skipped")
        except (ValueError, IndexError, OverflowError, ZeroDivisionError, SyntaxError):
            notes.add("some macro primitives could not be evaluated and were skipped")
    out = []
    for kind, pts, exp in result:
        if kind == "circle":
            (cx, cy), (r, _) = pts
            out.append(("circle", [(cx*unit_scale, cy*unit_scale), (r*unit_scale, 0.0)], 0.0, exp))
        else:
            out.append(("polygon", [(x*unit_scale, y*unit_scale) for x, y in pts], 0.0, exp))
    return out


def _parse_apertures(text: str, macros, unit_scale: float, notes: set):
    """Aperture dimensions are in file units: convert them to millimetres."""
    apertures: dict[int, Aperture] = {}
    pat = re.compile(r"%ADD(\d+)([A-Za-z0-9_.$-]+?)(?:,([^*%]*))?\*%", re.I)
    for m in pat.finditer(text):
        code = int(m.group(1)); typ = m.group(2); raw = m.group(3) or ""
        nums = []
        for part in re.split(r"[Xx]", raw):
            part = part.strip()
            if part:
                try: nums.append(float(part))
                except ValueError: pass
        if typ in macros:
            apertures[code] = Aperture("MACRO", [], _macro_instantiate(macros[typ], nums, unit_scale, notes))
        elif typ.upper() in ("C", "R", "O"):
            apertures[code] = Aperture(typ.upper(), [n*unit_scale for n in nums])
        elif typ.upper() == "P":
            q = nums[:]
            if q: q[0] *= unit_scale            # diameter
            if len(q) > 3: q[3] *= unit_scale   # hole
            apertures[code] = Aperture("P", q)
    return apertures


def _coord_value(raw: str, decimals: int, zero_mode: str, integer_digits: int, unit_scale: float) -> float:
    if "." in raw:
        v = float(raw)
    else:
        sign = -1 if raw.startswith("-") else 1
        digits = raw.lstrip("+-") or "0"
        if zero_mode == "T":
            total = integer_digits + decimals
            digits = digits.ljust(total, "0")
        v = sign * int(digits) / (10 ** decimals)
    return v * unit_scale


def _arc_points(start, end, i_off, j_off, clockwise: bool, max_step: float = 0.12):
    sx, sy = start; ex, ey = end
    cx, cy = sx + i_off, sy + j_off
    r = math.hypot(sx-cx, sy-cy)
    if r < 1e-9:
        return [start, end]
    a0 = math.atan2(sy-cy, sx-cx); a1 = math.atan2(ey-cy, ex-cx)
    if clockwise:
        sweep = -((a0-a1) % (2*math.pi))
    else:
        sweep = (a1-a0) % (2*math.pi)
    # A same start/end point with nonzero I/J is a full circle.
    if math.hypot(ex-sx, ey-sy) < 1e-8 and abs(sweep) < 1e-8:
        sweep = -2*math.pi if clockwise else 2*math.pi
    n = max(4, min(720, int(abs(sweep)*r/max(max_step,0.02)) + 1))
    pts = [(cx + r*math.cos(a0+sweep*k/n), cy + r*math.sin(a0+sweep*k/n)) for k in range(n+1)]
    pts[0] = start; pts[-1] = end
    return pts


def _aperture_width(ap: Optional[Aperture]) -> float:
    if not ap: return 0.1
    p = ap.params
    if ap.kind == "C" and p: return p[0]
    if ap.kind in ("R", "O") and len(p) >= 2: return max(p[0], p[1])
    if ap.kind == "P" and p: return p[0]
    pts = []
    for kind, poly, _, _ in ap.macro_shapes:
        if kind == "circle":
            (cx, cy), (r, _) = poly
            pts.extend([(cx-r, cy-r), (cx+r, cy+r)])
        else:
            pts.extend(poly)
    if pts:
        return max(max(x for x,y in pts)-min(x for x,y in pts), max(y for x,y in pts)-min(y for x,y in pts))
    return 0.1


def _flash(ap: Aperture, x: float, y: float, polarity: str) -> list[GShape]:
    p = ap.params
    hole = p[1] if ap.kind == "C" and len(p) > 1 else p[2] if ap.kind in ("R", "O") and len(p) > 2 else p[3] if ap.kind == "P" and len(p) > 3 else 0.0
    if ap.kind == "C" and p:
        return [GShape("circle", [(x,y),(p[0]/2,0)], 0.0, True, hole, polarity)]
    if ap.kind == "R" and len(p) >= 2:
        w,h=p[:2]
        pts=[(x-w/2,y-h/2),(x+w/2,y-h/2),(x+w/2,y+h/2),(x-w/2,y+h/2)]
        return [GShape("polygon",pts,0.0,True,hole,polarity)]
    if ap.kind == "O" and len(p) >= 2:
        w,h=p[:2]
        return [GShape("polygon",[(x+a,y+b) for a,b in _capsule(w,h)],0.0,True,hole,polarity)]
    if ap.kind == "P" and len(p) >= 2:
        dia=p[0]; n=max(3,min(128,int(p[1]))); rot=math.radians(p[2] if len(p)>2 else 0)
        pts=[(x+dia/2*math.cos(rot+2*math.pi*i/n),y+dia/2*math.sin(rot+2*math.pi*i/n)) for i in range(n)]
        return [GShape("polygon",pts,0.0,True,hole,polarity)]
    if ap.kind == "MACRO":
        out=[]
        for kind, pts0, _, exposure in ap.macro_shapes:
            pol = polarity if exposure else ("clear" if polarity == "dark" else "dark")
            if kind == "circle":
                (cx,cy),(r,_)=pts0
                out.append(GShape("circle",[(x+cx,y+cy),(r,0)],0.0,True,0.0,pol))
            else:
                out.append(GShape("polygon",[(x+a,y+b) for a,b in pts0],0.0,True,0.0,pol))
        return out
    return []


def _capsule(w: float, h: float, steps: int = 16):
    w=max(w,0.001); h=max(h,0.001)
    out=[]
    if w >= h:
        r=h/2; cx=w/2-r
        for i in range(steps+1):
            a=-math.pi/2+math.pi*i/steps; out.append((cx+r*math.cos(a),r*math.sin(a)))
        for i in range(steps+1):
            a=math.pi/2+math.pi*i/steps; out.append((-cx+r*math.cos(a),r*math.sin(a)))
    else:
        r=w/2; cy=h/2-r
        for i in range(steps+1):
            a=math.pi*i/steps; out.append((r*math.cos(a),cy+r*math.sin(a)))
        for i in range(steps+1):
            a=math.pi+math.pi*i/steps; out.append((r*math.cos(a),-cy+r*math.sin(a)))
    return out


def parse_gerber(data: bytes, filename: str) -> GLayer:
    text = _decode(data)
    function = _file_function(text) or _infer_function(filename) or ""
    key, label, _role = _layer_identity(function, filename)
    macros, stream_text = _parse_macros(text)
    warnings: list[str] = []
    unit_scale = 25.4 if re.search(r"MO(?:IN|INCH)\*", text, re.I) else 1.0
    macro_notes: set = set()
    apertures = _parse_apertures(text, macros, unit_scale, macro_notes)
    warnings.extend(f"{filename}: {n}." for n in sorted(macro_notes))
    if re.search(r"%TF\.FilePolarity,Negative\*%", text, re.I):
        warnings.append(f"{filename}: FilePolarity=Negative; automatic inversion of the whole file is not applied.")

    fs = re.search(r"FS([LT])([AI])X(\d)(\d)Y(\d)(\d)\*", text, re.I)
    zero_mode = fs.group(1).upper() if fs else "L"
    coord_mode = fs.group(2).upper() if fs else "A"
    x_int, x_dec, y_int, y_dec = (int(fs.group(i)) for i in (3,4,5,6)) if fs else (2,5,2,5)
    if not re.search(r"MO(?:MM|IN|INCH)\*", text, re.I):
        warnings.append(f"{filename}: no MO unit was found; millimeters are assumed.")
    if not fs:
        warnings.append(f"{filename}: no FS format was found; 2:5 coordinates with leading zero suppression are assumed.")

    apertures_used_missing=set()
    active_ap=None; cur_x=0.0; cur_y=0.0; have_pos=False
    interpolation=1; polarity="dark"; in_region=False; region_pts=[]; region_pol="dark"
    shapes: list[GShape]=[]
    last_op=2
    saw_unsupported=set()

    def decode_coord(raw, axis):
        dec, integer = (x_dec,x_int) if axis in "XI" else (y_dec,y_int)
        return _coord_value(raw,dec,zero_mode,integer,unit_scale)

    def add_stroke(points):
        nonlocal shapes
        if not active_ap or active_ap not in apertures:
            if active_ap is not None: apertures_used_missing.add(active_ap)
            width=0.1
        else:
            ap=apertures[active_ap]; width=max(0.01,_aperture_width(ap))
            if ap.kind != "C":
                if ap.kind == "MACRO":
                    saw_unsupported.add("Strokes with non-standard macro apertures are approximated by lines of equivalent width; macro flashes are shown by outline.")
                else:
                    saw_unsupported.add("Strokes with rectangular/oval apertures are approximated by lines using the maximum width.")
        if len(points)>=2:
            shapes.append(GShape("line",points,width,False,0.0,polarity))

    sr_state=None

    def close_sr():
        """Expand a finished step-and-repeat block (SR) into explicit copies."""
        nonlocal sr_state
        if not sr_state:
            return
        nx,ny,di,dj,start=sr_state
        block=shapes[start:]
        for ix in range(nx):
            for iy in range(ny):
                if ix==0 and iy==0: continue
                ox,oy=ix*di,iy*dj
                for sh in block:
                    if sh.kind=="circle":
                        pts=[(sh.pts[0][0]+ox,sh.pts[0][1]+oy),sh.pts[1]]
                    else:
                        pts=[(x+ox,y+oy) for x,y in sh.pts]
                    shapes.append(GShape(sh.kind,pts,sh.width,sh.fill,sh.hole_d,sh.polarity))
        sr_state=None

    tokens=[t.strip() for t in stream_text.replace("\r", "").replace("\n", "").split("*") if t.strip()]
    for rawtok in tokens:
        tok=rawtok.strip().strip("%")
        if not tok or tok.startswith("G04") or tok.startswith("TF.") or tok.startswith("TA.") or tok.startswith("TO.") or tok.startswith("TD"):
            continue
        upper=tok.upper()
        if upper.startswith("FS") or upper.startswith("MO") or upper.startswith("ADD") or upper.startswith("LP") or upper.startswith("IN") or upper.startswith("IP"):
            if upper.startswith("LPC"): polarity="clear"
            elif upper.startswith("LPD"): polarity="dark"
            continue
        if upper in ("G01","G1"): interpolation=1; continue
        if upper in ("G02","G2"): interpolation=2; continue
        if upper in ("G03","G3"): interpolation=3; continue
        if upper in ("G36",): in_region=True; region_pts=[]; region_pol=polarity; continue
        if upper in ("G37",):
            if len(region_pts)>=3:
                shapes.append(GShape("polygon",region_pts[:],0.0,True,0.0,region_pol))
            region_pts=[]; in_region=False; continue
        if upper in ("G70",): unit_scale=25.4; continue
        if upper in ("G71",): unit_scale=1.0; continue
        if upper == "G74":
            saw_unsupported.add("G74 single-quadrant arcs may be interpreted incorrectly; verify the artwork against a trusted Gerber viewer.")
            continue
        if upper in ("G75","G04","M00","M01","M02","M30","G54"):
            continue
        if upper.startswith("SR"):
            close_sr()
            sm=re.fullmatch(r"SRX(\d+)Y(\d+)I([+-]?[\d.]+)J([+-]?[\d.]+)",upper)
            if sm and (int(sm.group(1))>1 or int(sm.group(2))>1):
                sr_state=(int(sm.group(1)),int(sm.group(2)),float(sm.group(3))*unit_scale,
                          float(sm.group(4))*unit_scale,len(shapes))
            continue
        if upper.startswith(("LM","LR","LS","AB")):
            saw_unsupported.add("Gerber LM/LR/LS or AB commands were found; complex transformations/blocks were not applied.")
            continue
        if upper.startswith("G54D"):
            dm=re.search(r"D(\d+)$",upper)
            if dm: active_ap=int(dm.group(1))
            continue
        if upper.startswith("M0"):
            break
        if re.fullmatch(r"D\d+",upper):
            d=int(upper[1:])
            if d>=10: active_ap=d
            elif d in (1,2,3): last_op=d
            continue

        # Coordinates and optional G/D commands may share a single record.
        vals={k:v for k,v in _COORD.findall(upper)}
        gm=re.search(r"G0?([123])",upper)
        if gm: interpolation=int(gm.group(1))
        dm=re.search(r"D0?([123])$",upper)
        op=int(dm.group(1)) if dm else (last_op if vals else 0)
        if not vals and not dm:
            continue
        nx=cur_x; ny=cur_y
        if "X" in vals:
            vx=decode_coord(vals["X"],"X")
            nx = (cur_x+vx) if coord_mode=="I" else vx
        if "Y" in vals:
            vy=decode_coord(vals["Y"],"Y")
            ny = (cur_y+vy) if coord_mode=="I" else vy
        if not vals and op in (1,2,3):
            continue
        start=(cur_x,cur_y); end=(nx,ny)
        path=[start,end]
        if op==1 and have_pos and interpolation in (2,3) and ("I" in vals or "J" in vals):
            io=decode_coord(vals.get("I","0"),"I")
            jo=decode_coord(vals.get("J","0"),"J")
            path=_arc_points(start,end,io,jo,interpolation==2)
        elif op==1 and have_pos and interpolation in (2,3) and not ("I" in vals or "J" in vals):
            saw_unsupported.add("An arc without I/J was found and is shown as a straight line.")

        if op==2:
            if in_region and region_pts and len(region_pts)>=3:
                shapes.append(GShape("polygon",region_pts[:],0.0,True,0.0,region_pol))
                region_pts=[]
            if in_region: region_pts=[end]
        elif op==1:
            if in_region:
                if not region_pts: region_pts=[start]
                region_pts.extend(path[1:])
            else:
                add_stroke(path)
        elif op==3:
            if in_region:
                saw_unsupported.add("D03 flashes inside G36/G37 are not processed.")
            elif active_ap in apertures:
                shapes.extend(_flash(apertures[active_ap],nx,ny,polarity))
            else:
                apertures_used_missing.add(active_ap)
        cur_x,cur_y=nx,ny; have_pos=True
        if op in (1,2,3): last_op=op

    if region_pts and len(region_pts)>=3:
        shapes.append(GShape("polygon",region_pts[:],0.0,True,0.0,region_pol))
    close_sr()
    if apertures_used_missing:
        warnings.append(f"{filename}: aperture definitions are missing D{', D'.join(str(x) for x in sorted(apertures_used_missing))}.")
    warnings.extend(f"{filename}: {w}" for w in sorted(saw_unsupported))
    # In a drill-function Gerber file each D03 flash is a hole location.
    # Layers are printed separately, so holes are drawn as solid dark marks
    # (a drill map / centre-mark film), visible when the layer is shown alone.
    if _role == "drill":
        for shape in shapes:
            if shape.kind == "circle":
                shape.fill = True
                shape.width = 0.0
                shape.hole_d = 0.0
                shape.polarity = "dark"
    if not shapes:
        return GLayer(key,label,function,[],warnings,filename)
    return GLayer(key,label,function,shapes,warnings,filename)


def parse_excellon(data: bytes, filename: str) -> GLayer:
    text=_decode(data)
    lines=[x.strip() for x in text.replace("\r","").split("\n") if x.strip()]
    unit_scale=1.0; metric=True
    # Excellon: TZ = trailing zeros kept (leading omitted) == Gerber "L";
    #           LZ = leading zeros kept (trailing omitted) == Gerber "T".
    mode="L"; fmt=None; tool_diams={}; active=None
    shapes=[]; warnings=[]; body=False; cur_x=0.0; cur_y=0.0
    fm=re.search(r"TF\.FileFunction,([^*\r\n%]+)",text)
    function=fm.group(1).strip() if fm else ""
    for line in lines:
        up=line.upper()
        if up.startswith("M48"): continue
        if up.startswith(";"):
            m=re.search(r"FILE_FORMAT=(\d+):(\d+)",up)
            if m: fmt=(int(m.group(1)),int(m.group(2)))
            continue
        if up in ("%","M95"): body=True; continue
        if up.startswith(("METRIC","INCH")):
            metric=up.startswith("METRIC"); unit_scale=1.0 if metric else 25.4
            if "TZ" in up: mode="L"
            elif "LZ" in up: mode="T"
            continue
        if up=="M71": metric=True; unit_scale=1.0; continue
        if up=="M72": metric=False; unit_scale=25.4; continue
        tm=re.match(r"T(\d+).*?C([0-9.]+)",up)
        if tm:
            tool_diams[int(tm.group(1))]=float(tm.group(2)); continue
        if "M30" in up or up=="M00": break
        if re.fullmatch(r"T\d+",up):
            active=int(up[1:]); body=True; continue
        if active is None or active not in tool_diams: continue
        int_d,dec_d=fmt if fmt else ((3,3) if metric else (2,4))
        pts=[]
        slot=re.fullmatch(r"X([+-]?[\d.]+)Y([+-]?[\d.]+)G85X([+-]?[\d.]+)Y([+-]?[\d.]+)",up)
        mx=re.search(r"X([+-]?\d+(?:\.\d+)?)",up); my=re.search(r"Y([+-]?\d+(?:\.\d+)?)",up)
        if not (mx or my): continue
        if mx: cur_x=_coord_value(mx.group(1),dec_d,mode,int_d,unit_scale)
        if my: cur_y=_coord_value(my.group(1),dec_d,mode,int_d,unit_scale)
        d=tool_diams[active]*unit_scale
        if slot:
            x2=_coord_value(slot.group(3),dec_d,mode,int_d,unit_scale)
            y2=_coord_value(slot.group(4),dec_d,mode,int_d,unit_scale)
            shapes.append(GShape("line",[(cur_x,cur_y),(x2,y2)],d,False,0.0,"dark"))
            cur_x,cur_y=x2,y2
        else:
            shapes.append(GShape("circle",[(cur_x,cur_y),(d/2,0)],0.0,True,0.0,"dark"))
    key,label,role=_layer_identity(function,filename) if function else ("","","")
    if role!="drill":
        guess=_infer_function(filename)
        key,label,role=_layer_identity(guess,filename) if "Drill" in guess else ("","","")
    if role!="drill":
        key,label="gerber:drill_pth","Plated drill holes"
    return GLayer(key,label,"Drill",shapes,warnings,filename)
