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


@dataclass(slots=True)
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


@dataclass(slots=True)
class Aperture:
    kind: str
    params: list[float] = field(default_factory=list)
    macro_shapes: list[tuple[str, list[tuple[float, float]], float, bool]] = field(default_factory=list)


_COORD = re.compile(r"([XYIJ])([+-]?(?:\d+(?:\.\d*)?|\.\d+))")
_FILE_FUNCTION_RE = re.compile(r"(?:%TF\.FileFunction,|G04\s*#@!\s*TF\.FileFunction,)\s*([^*%]+)", re.I)
_FILE_POLARITY_NEG_RE = re.compile(r"%TF\.FilePolarity,Negative\*%", re.I)
_MACRO_BLOCK_RE = re.compile(r"%AM([^*%\s]+)\*(.*?)%", re.S)
_ADD_TOKEN_RE = re.compile(r"^ADD(\d+)([A-Za-z0-9_.$-]+?)(?:,(.*))?$", re.I)
_ADD_PARAM_SPLIT_RE = re.compile(r"[Xx]")
_FS_RE = re.compile(r"^FS([LT])([AI])X(\d)(\d)Y(\d)(\d)$", re.I)
_MO_RE = re.compile(r"^MO(MM|IN|INCH)$", re.I)
_SR_RE = re.compile(r"^SRX(\d+)Y(\d+)I([+-]?[\d.]+)J([+-]?[\d.]+)$", re.I)
_G54D_RE = re.compile(r"^G54D0*(\d+)$")
_D_ONLY_RE = re.compile(r"^D0*(\d+)$")
_G_INTERP_RE = re.compile(r"(?<![A-Z])G0*([123])(?![0-9])")
_D_OP_RE = re.compile(r"(?<![A-Z])D0*([123])(?![0-9])")
_D_AP_RE = re.compile(r"(?<![A-Z])D0*([1-9]\d+)(?![0-9])")
_SAFE_NAME_RE = re.compile(r"[^a-z0-9]+")

_EXCELLON_FILE_FORMAT_RE = re.compile(r"FILE_FORMAT=(\d+):(\d+)")
_EXCELLON_FORMAT_ALT_RE = re.compile(r"FORMAT=\{(\d+):(\d+)")
_EXCELLON_MASK_RE = re.compile(r"(?:^|,)\s*(0+)\.(0+)(?=\s*(?:,|$))")
_EXCELLON_TOOL_DEF_RE = re.compile(r"T0*(\d+).*?C([0-9.]+)")
_EXCELLON_TOOL_SEL_RE = re.compile(r"^T0*(\d+)$")
_EXCELLON_COORD_RE = re.compile(r"([XY])([+-]?(?:\d+(?:\.\d*)?|\.\d+))")
_EXCELLON_ROUTE_RE = re.compile(r"^G0*([0-35])(?!\d)(.*)$")
_EXCELLON_MODAL_PREFIX_RE = re.compile(r"(?<![A-Z])G0*[015](?![0-9])|(?<![A-Z])G9[01](?![0-9])")

_INFER_RULES = [
    (re.compile(r"(non.?plated|npth|\bnpt\b)"), "NonPlated,1,2,NPTH,Drill"),
    (re.compile(r"(edge.?cuts|outline|profile|board.?outline|\.gko$|\.gm1$)"), "Profile"),
    (re.compile(r"(f[._-]?cu|\.gtl$|top.?copper|copper.?top|\.cmp$|[-_.]gtl\b)"), "Copper,L1,Top"),
    (re.compile(r"(b[._-]?cu|\.gbl$|bottom.?copper|copper.?bottom|\.sol$|[-_.]gbl\b)"), "Copper,L2,Bot"),
    (re.compile(r"(f[._-]?mask|\.gts$|top.?mask|soldermask.?top|[-_.]gts\b)"), "Soldermask,Top"),
    (re.compile(r"(b[._-]?mask|\.gbs$|bottom.?mask|soldermask.?bottom|[-_.]gbs\b)"), "Soldermask,Bot"),
    (re.compile(r"(f[._-]?paste|\.gtp$|top.?paste|[-_.]gtp\b)"), "Paste,Top"),
    (re.compile(r"(b[._-]?paste|\.gbp$|bottom.?paste|[-_.]gbp\b)"), "Paste,Bot"),
    (re.compile(r"(f[._-]?silk|\.gto$|top.?silk|legend.?top|[-_.]gto\b)"), "Legend,Top"),
    (re.compile(r"(b[._-]?silk|\.gbo$|bottom.?silk|legend.?bottom|[-_.]gbo\b)"), "Legend,Bot"),
    (re.compile(r"(plated|pth)"), "Plated,1,2,PTH,Drill"),
    (re.compile(r"(drill|\.drl$|\.xln$)"), "Drill"),
]

_LAYER_MAPS = {
    "soldermask": ("Solder mask", "mask"),
    "paste": ("Solder paste", "paste"),
    "legend": ("Silkscreen", "legend"),
    "drawing": ("Board graphics", "drawing"),
    "assembly": ("Assembly layer", "assembly"),
}


def _decode(data: bytes) -> str:
    return data.decode("ascii", errors="replace").replace("\x00", "")


def _file_function(text: str) -> str:
    m = _FILE_FUNCTION_RE.search(text)
    return m.group(1).strip() if m else ""


def _infer_function(name: str) -> str:
    s = name.lower().replace(" ", "_")
    for pattern, value in _INFER_RULES:
        if pattern.search(s):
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
        if first in _LAYER_MAPS:
            title, kind = _LAYER_MAPS[first]
            side_suffix = "_top" if side == "top" else "_bottom" if side in ("bot", "bottom") else ""
            return f"gerber:{kind}{side_suffix}", f"{title} — {side_label}".rstrip(" —"), kind
        if first == "profile":
            return "gerber:profile", "Board outline", "profile"
        if first in ("plated", "nonplated") or "drill" in [p.lower() for p in parts]:
            plated = first == "plated" or ("pth" in norm and "npth" not in norm and first != "nonplated")
            return ("gerber:drill_pth", "Plated drill holes", "drill") if plated else ("gerber:drill_npth", "Non-plated drill holes", "drill")
    guessed = _infer_function(filename)
    if guessed and guessed != function:
        return _layer_identity(guessed, filename)
    stem = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    safe = _SAFE_NAME_RE.sub("_", stem.lower()).strip("_") or "unknown"
    return f"gerber:other_{safe}", f"Gerber — {stem}", "other"


def _parse_macros(text: str):
    """Collect %AM...% blocks. A macro ends at the closing '%', not at '0*%'."""
    macros: dict[str, list[str]] = {}
    for m in _MACRO_BLOCK_RE.finditer(text):
        recs = []
        for rec in m.group(2).split("*"):
            rec = rec.strip()
            if not rec or (rec[0] == "0" and (len(rec) == 1 or rec[1].isspace())):
                continue
            recs.append("".join(rec.split()))
        macros[m.group(1)] = recs
    return macros, _MACRO_BLOCK_RE.sub("", text)


def _eval_expr(expr: str, variables: dict[int, float]) -> float:
    """Safely evaluate a Gerber macro arithmetic expression without eval()."""
    s = expr.strip()
    if not s:
        raise ValueError(expr)
    # Fast path for plain numeric literals
    if "$" not in s and "x" not in s and "X" not in s:
        try:
            return float(s)
        except ValueError:
            pass

    n = len(s)
    pos = 0

    def skip_ws():
        nonlocal pos
        while pos < n and s[pos].isspace():
            pos += 1

    def parse_expr() -> float:
        nonlocal pos
        val = parse_term()
        while True:
            skip_ws()
            if pos >= n:
                return val
            ch = s[pos]
            if ch == "+":
                pos += 1
                val += parse_term()
            elif ch == "-":
                pos += 1
                val -= parse_term()
            else:
                return val

    def parse_term() -> float:
        nonlocal pos
        val = parse_factor()
        while True:
            skip_ws()
            if pos >= n:
                return val
            ch = s[pos]
            if ch in ("*", "x", "X"):
                pos += 1
                val *= parse_factor()
            elif ch == "/":
                pos += 1
                denom = parse_factor()
                val /= denom
            else:
                return val

    def parse_factor() -> float:
        nonlocal pos
        skip_ws()
        if pos >= n:
            raise ValueError(expr)
        ch = s[pos]
        if ch == "+":
            pos += 1
            return parse_factor()
        if ch == "-":
            pos += 1
            return -parse_factor()
        if ch == "(":
            pos += 1
            val = parse_expr()
            skip_ws()
            if pos >= n or s[pos] != ")":
                raise ValueError(expr)
            pos += 1
            return val
        if ch == "$":
            pos += 1
            start = pos
            while pos < n and s[pos].isdigit():
                pos += 1
            if start == pos:
                raise ValueError(expr)
            return float(variables.get(int(s[start:pos]), 0.0))
        start = pos
        saw_digit = False
        while pos < n and (s[pos].isdigit() or s[pos] == "."):
            if s[pos].isdigit():
                saw_digit = True
            pos += 1
        if saw_digit and pos < n and s[pos] in ("e", "E"):
            pos += 1
            if pos < n and s[pos] in ("+", "-"):
                pos += 1
            exp_start = pos
            while pos < n and s[pos].isdigit():
                pos += 1
            if exp_start == pos:
                raise ValueError(expr)
        if not saw_digit:
            raise ValueError(expr)
        return float(s[start:pos])

    result = parse_expr()
    skip_ws()
    if pos != n:
        raise ValueError(expr)
    return result


def _rot(pts, deg):
    if not deg:
        return pts
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    return [(x * c - y * s, x * s + y * c) for x, y in pts]


def _macro_instantiate(records: list[str], params: list[float], unit_scale: float, notes: set):
    """Expand a macro with its parameters into local shapes (scaled to mm)."""
    variables = {i + 1: v for i, v in enumerate(params)}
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
                result.append(("circle", [(cx, cy), (dia / 2, 0.0)], bool(exp)))
            elif code in (2, 20) and len(v) >= 7:  # vector line: exp, w, x1,y1,x2,y2, rot
                exp, w, x1, y1, x2, y2, rot = v[:7]
                dx, dy = x2 - x1, y2 - y1
                ln = math.hypot(dx, dy)
                if ln > 0:
                    nx, ny = -dy / ln * w / 2, dx / ln * w / 2
                    pts = [(x1 + nx, y1 + ny), (x2 + nx, y2 + ny), (x2 - nx, y2 - ny), (x1 - nx, y1 - ny)]
                    result.append(("polygon", _rot(pts, rot), bool(exp)))
            elif code == 21 and len(v) >= 6:     # center line: exp, w, h, cx, cy, rot
                exp, w, h, cx, cy, rot = v[:6]
                pts = [(cx - w / 2, cy - h / 2), (cx + w / 2, cy - h / 2), (cx + w / 2, cy + h / 2), (cx - w / 2, cy + h / 2)]
                result.append(("polygon", _rot(pts, rot), bool(exp)))
            elif code == 22 and len(v) >= 6:     # lower-left line: exp, w, h, x, y, rot
                exp, w, h, x0, y0, rot = v[:6]
                pts = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)]
                result.append(("polygon", _rot(pts, rot), bool(exp)))
            elif code == 4 and len(v) >= 3:      # outline: exp, n, x0,y0 ... xn,yn, rot
                exp, n = v[0], int(round(v[1]))
                coords = v[2:2 + 2 * (n + 1)]
                pts = [(coords[i], coords[i + 1]) for i in range(0, len(coords) - 1, 2)]
                rot = v[2 + 2 * (n + 1)] if len(v) > 2 + 2 * (n + 1) else 0.0
                if len(pts) >= 3:
                    result.append(("polygon", _rot(pts, rot), bool(exp)))
            elif code == 5 and len(v) >= 6:      # regular polygon: exp, n, cx, cy, dia, rot
                exp, n, cx, cy, dia, rot = v[:6]
                n = max(3, min(128, int(round(n))))
                pts = [(cx + dia / 2 * math.cos(2 * math.pi * i / n), cy + dia / 2 * math.sin(2 * math.pi * i / n)) for i in range(n)]
                result.append(("polygon", _rot(pts, rot), bool(exp)))
            elif code in (6, 7):
                notes.add(f"macro primitive {code} (moire/thermal) is unsupported and was skipped")
        except (ValueError, IndexError, OverflowError, ZeroDivisionError):
            notes.add("some macro primitives could not be evaluated and were skipped")
    out = []
    for kind, pts, exp in result:
        if kind == "circle":
            (cx, cy), (r, _) = pts
            out.append(("circle", [(cx * unit_scale, cy * unit_scale), (r * unit_scale, 0.0)], 0.0, exp))
        else:
            out.append(("polygon", [(x * unit_scale, y * unit_scale) for x, y in pts], 0.0, exp))
    return out


def _build_aperture(typ: str, raw_params: str, macros: dict[str, list[str]], unit_scale: float, notes: set) -> Optional[Aperture]:
    nums = []
    for part in _ADD_PARAM_SPLIT_RE.split(raw_params or ""):
        part = part.strip()
        if part:
            try:
                nums.append(float(part))
            except ValueError:
                pass
    if typ in macros:
        return Aperture("MACRO", [], _macro_instantiate(macros[typ], nums, unit_scale, notes))
    utyp = typ.upper()
    if utyp in ("C", "R", "O"):
        return Aperture(utyp, [n * unit_scale for n in nums])
    if utyp == "P":
        q = nums[:]
        if q:
            q[0] *= unit_scale
        if len(q) > 3:
            q[3] *= unit_scale
        return Aperture("P", q)
    return None


def _coord_value(raw: str, decimals: int, zero_mode: str, integer_digits: int, unit_scale: float) -> float:
    if "." in raw:
        return float(raw) * unit_scale
    sign = -1 if raw[0] == "-" else 1
    digits = raw.lstrip("+-") or "0"
    if zero_mode == "T":
        total = integer_digits + decimals
        if len(digits) < total:
            digits = digits.ljust(total, "0")
    return sign * int(digits) / (10 ** decimals) * unit_scale


def _resolve_single_quadrant_ij(start, end, io_abs, jo_abs, clockwise: bool):
    sx, sy = start
    ex, ey = end
    ax, ay = abs(io_abs), abs(jo_abs)
    best = None
    best_err = float("inf")
    for si in (1.0, -1.0):
        for sj in (1.0, -1.0):
            io, jo = si * ax, sj * ay
            cx, cy = sx + io, sy + jo
            r0 = math.hypot(sx - cx, sy - cy)
            r1 = math.hypot(ex - cx, ey - cy)
            if r0 < 1e-9:
                continue
            a0 = math.atan2(sy - cy, sx - cx)
            a1 = math.atan2(ey - cy, ex - cx)
            sweep = -((a0 - a1) % (2 * math.pi)) if clockwise else ((a1 - a0) % (2 * math.pi))
            if abs(sweep) <= math.pi / 2 + 1e-4:
                err = abs(r0 - r1)
                if err < best_err:
                    best_err = err
                    best = (io, jo)
    return best if best is not None else (io_abs, jo_abs)


def _arc_points(start, end, i_off, j_off, clockwise: bool, max_step: float = 0.12):
    sx, sy = start
    ex, ey = end
    cx, cy = sx + i_off, sy + j_off
    r = math.hypot(sx - cx, sy - cy)
    if r < 1e-9:
        return [start, end]
    a0 = math.atan2(sy - cy, sx - cx)
    a1 = math.atan2(ey - cy, ex - cx)
    if clockwise:
        sweep = -((a0 - a1) % (2 * math.pi))
    else:
        sweep = (a1 - a0) % (2 * math.pi)
    if math.hypot(ex - sx, ey - sy) < 1e-8 and abs(sweep) < 1e-8:
        sweep = -2 * math.pi if clockwise else 2 * math.pi
    n = max(4, min(720, int(abs(sweep) * r / max(max_step, 0.02)) + 1))
    cos_step = math.cos(sweep / n)
    sin_step = math.sin(sweep / n)
    vx, vy = sx - cx, sy - cy
    pts = [start]
    for _ in range(n - 1):
        vx, vy = vx * cos_step - vy * sin_step, vx * sin_step + vy * cos_step
        pts.append((cx + vx, cy + vy))
    pts.append(end)
    return pts


def _aperture_width(ap: Optional[Aperture]) -> float:
    if not ap:
        return 0.1
    p = ap.params
    if ap.kind == "C" and p:
        return p[0]
    if ap.kind in ("R", "O") and len(p) >= 2:
        return max(p[0], p[1])
    if ap.kind == "P" and p:
        return p[0]
    pts = []
    for kind, poly, _, _ in ap.macro_shapes:
        if kind == "circle":
            (cx, cy), (r, _) = poly
            pts.extend([(cx - r, cy - r), (cx + r, cy + r)])
        else:
            pts.extend(poly)
    if pts:
        return max(max(x for x, _ in pts) - min(x for x, _ in pts),
                   max(y for _, y in pts) - min(y for _, y in pts))
    return 0.1


def _capsule(w: float, h: float, steps: int = 16):
    w = max(w, 0.001)
    h = max(h, 0.001)
    out = []
    if w >= h:
        r = h / 2
        cx = w / 2 - r
        for i in range(steps + 1):
            a = -math.pi / 2 + math.pi * i / steps
            out.append((cx + r * math.cos(a), r * math.sin(a)))
        for i in range(steps + 1):
            a = math.pi / 2 + math.pi * i / steps
            out.append((-cx + r * math.cos(a), r * math.sin(a)))
    else:
        r = w / 2
        cy = h / 2 - r
        for i in range(steps + 1):
            a = math.pi * i / steps
            out.append((r * math.cos(a), cy + r * math.sin(a)))
        for i in range(steps + 1):
            a = math.pi + math.pi * i / steps
            out.append((r * math.cos(a), -cy + r * math.sin(a)))
    return out


def _flash(ap: Aperture, x: float, y: float, polarity: str) -> list[GShape]:
    p = ap.params
    hole = (
        p[1] if ap.kind == "C" and len(p) > 1
        else p[2] if ap.kind in ("R", "O") and len(p) > 2
        else p[3] if ap.kind == "P" and len(p) > 3
        else 0.0
    )
    if ap.kind == "C" and p:
        return [GShape("circle", [(x, y), (p[0] / 2, 0)], 0.0, True, hole, polarity)]
    if ap.kind == "R" and len(p) >= 2:
        w, h = p[:2]
        pts = [(x - w / 2, y - h / 2), (x + w / 2, y - h / 2), (x + w / 2, y + h / 2), (x - w / 2, y + h / 2)]
        return [GShape("polygon", pts, 0.0, True, hole, polarity)]
    if ap.kind == "O" and len(p) >= 2:
        w, h = p[:2]
        return [GShape("polygon", [(x + a, y + b) for a, b in _capsule(w, h)], 0.0, True, hole, polarity)]
    if ap.kind == "P" and len(p) >= 2:
        dia = p[0]
        n = max(3, min(128, int(round(p[1]))))
        rot = math.radians(p[2] if len(p) > 2 else 0)
        pts = [(x + dia / 2 * math.cos(rot + 2 * math.pi * i / n), y + dia / 2 * math.sin(rot + 2 * math.pi * i / n)) for i in range(n)]
        return [GShape("polygon", pts, 0.0, True, hole, polarity)]
    if ap.kind == "MACRO":
        out = []
        for kind, pts0, _, exposure in ap.macro_shapes:
            pol = polarity if exposure else ("clear" if polarity == "dark" else "dark")
            if kind == "circle":
                (cx, cy), (r, _) = pts0
                out.append(GShape("circle", [(x + cx, y + cy), (r, 0)], 0.0, True, 0.0, pol))
            else:
                out.append(GShape("polygon", [(x + a, y + b) for a, b in pts0], 0.0, True, 0.0, pol))
        return out
    return []


def parse_gerber(data: bytes, filename: str) -> GLayer:
    text = _decode(data)
    function = _file_function(text) or _infer_function(filename) or ""
    key, label, _role = _layer_identity(function, filename)
    macros, stream_text = _parse_macros(text)
    warnings: list[str] = []
    macro_notes: set[str] = set()
    if _FILE_POLARITY_NEG_RE.search(text):
        warnings.append(f"{filename}: FilePolarity=Negative; automatic inversion of the whole file is not applied.")

    zero_mode = "L"
    coord_mode = "A"
    x_int, x_dec, y_int, y_dec = 2, 5, 2, 5
    unit_scale = 1.0
    saw_fs = False
    saw_mo = False
    apertures: dict[int, Aperture] = {}

    apertures_used_missing: set[int] = set()
    active_ap: Optional[int] = None
    cur_x = 0.0
    cur_y = 0.0
    have_pos = False
    interpolation = 1
    quadrant_mode = 75
    polarity = "dark"
    in_region = False
    region_pts: list[tuple[float, float]] = []
    region_pol = "dark"
    shapes: list[GShape] = []
    last_op = 2
    saw_unsupported: set[str] = set()

    def decode_coord(raw: str, axis: str) -> float:
        if axis in ("X", "I"):
            return _coord_value(raw, x_dec, zero_mode, x_int, unit_scale)
        return _coord_value(raw, y_dec, zero_mode, y_int, unit_scale)

    def add_stroke(points: list[tuple[float, float]]):
        if not active_ap or active_ap not in apertures:
            if active_ap is not None:
                apertures_used_missing.add(active_ap)
            width = 0.1
        else:
            ap = apertures[active_ap]
            width = max(0.01, _aperture_width(ap))
            if ap.kind != "C":
                if ap.kind == "MACRO":
                    saw_unsupported.add("Strokes with non-standard macro apertures are approximated by lines of equivalent width; macro flashes are shown by outline.")
                else:
                    saw_unsupported.add("Strokes with rectangular/oval apertures are approximated by lines using the maximum width.")
        if len(points) >= 2:
            shapes.append(GShape("line", points, width, False, 0.0, polarity))

    flash_cache: dict = {}

    def flash(ap: Aperture, x: float, y: float, pol: str) -> list[GShape]:
        """Flash an aperture; the origin-centred geometry is built once per aperture."""
        entry = flash_cache.get((id(ap), pol))
        if entry is None or entry[0] is not ap:
            entry = (ap, _flash(ap, 0.0, 0.0, pol))
            flash_cache[(id(ap), pol)] = entry
        out = []
        for tpl in entry[1]:
            if tpl.kind == "circle":
                (px, py), radius = tpl.pts
                pts = [(x + px, y + py), radius]
            else:
                pts = [(x + a, y + b) for a, b in tpl.pts]
            out.append(GShape(tpl.kind, pts, tpl.width, tpl.fill, tpl.hole_d, tpl.polarity))
        return out

    sr_state = None

    def close_sr():
        """Expand a finished step-and-repeat block (SR) into explicit copies."""
        nonlocal sr_state
        if not sr_state:
            return
        nx, ny, di, dj, start = sr_state
        block = shapes[start:]
        for ix in range(nx):
            for iy in range(ny):
                if ix == 0 and iy == 0:
                    continue
                ox, oy = ix * di, iy * dj
                for sh in block:
                    if sh.kind == "circle":
                        pts = [(sh.pts[0][0] + ox, sh.pts[0][1] + oy), sh.pts[1]]
                    else:
                        pts = [(x + ox, y + oy) for x, y in sh.pts]
                    shapes.append(GShape(sh.kind, pts, sh.width, sh.fill, sh.hole_d, sh.polarity))
        sr_state = None

    tokens = stream_text.replace("\r", "").replace("\n", "").split("*")
    for rawtok in tokens:
        tok = rawtok.strip().strip("%").strip()
        if not tok:
            continue
        upper = tok.upper()
        if upper.startswith(("G04", "TF.", "TA.", "TO.", "TD")):
            continue
        if upper.startswith("FS"):
            fsm = _FS_RE.match(upper)
            if fsm:
                zero_mode = fsm.group(1)
                coord_mode = fsm.group(2)
                x_int, x_dec, y_int, y_dec = int(fsm.group(3)), int(fsm.group(4)), int(fsm.group(5)), int(fsm.group(6))
                saw_fs = True
            continue
        if upper.startswith("MO"):
            mom = _MO_RE.match(upper)
            if mom:
                unit_scale = 25.4 if mom.group(1) in ("IN", "INCH") else 1.0
                saw_mo = True
            continue
        if upper.startswith("ADD"):
            am = _ADD_TOKEN_RE.match(tok)
            if am:
                code = int(am.group(1))
                ap = _build_aperture(am.group(2), am.group(3) or "", macros, unit_scale, macro_notes)
                if ap is not None:
                    apertures[code] = ap
            continue
        if upper.startswith(("LP", "IN", "IP")):
            if upper.startswith("LPC"):
                polarity = "clear"
            elif upper.startswith("LPD"):
                polarity = "dark"
            elif upper.startswith("IPNEG"):
                saw_unsupported.add("Legacy %IPNEG% image polarity was found and is NOT applied; the artwork is not inverted. Check polarity before making a film")
            continue
        if upper in ("G01", "G1"):
            interpolation = 1
            continue
        if upper in ("G02", "G2"):
            interpolation = 2
            continue
        if upper in ("G03", "G3"):
            interpolation = 3
            continue
        if upper == "G36":
            in_region = True
            region_pts = []
            region_pol = polarity
            continue
        if upper == "G37":
            if len(region_pts) >= 3:
                shapes.append(GShape("polygon", region_pts[:], 0.0, True, 0.0, region_pol))
            region_pts = []
            in_region = False
            continue
        if upper == "G70":
            unit_scale = 25.4
            saw_mo = True
            continue
        if upper == "G71":
            unit_scale = 1.0
            saw_mo = True
            continue
        if upper == "G74":
            quadrant_mode = 74
            continue
        if upper == "G75":
            quadrant_mode = 75
            continue
        if upper == "G90":
            coord_mode = "A"
            continue
        if upper == "G91":
            coord_mode = "I"
            continue
        if upper in ("M00", "M02", "M30"):
            break
        if upper == "M01":  # optional stop: must not truncate the artwork
            continue
        if upper == "G54":
            continue
        if upper.startswith("SR"):
            close_sr()
            sm = _SR_RE.match(upper)
            if sm and (int(sm.group(1)) > 1 or int(sm.group(2)) > 1):
                sr_state = (int(sm.group(1)), int(sm.group(2)),
                            float(sm.group(3)) * unit_scale,
                            float(sm.group(4)) * unit_scale, len(shapes))
            continue
        if upper.startswith(("LM", "LR", "LS", "AB")):
            saw_unsupported.add("Gerber LM/LR/LS or AB commands were found; complex transformations/blocks were not applied.")
            continue
        g54m = _G54D_RE.match(upper)
        if g54m:
            active_ap = int(g54m.group(1))
            continue
        dm_only = _D_ONLY_RE.match(upper)
        if dm_only:
            dnum = int(dm_only.group(1))
            if dnum >= 10:
                active_ap = dnum
                continue

        # Handle G36 combined with coordinates on the same record (e.g. G36X...D02*)
        if upper.startswith("G36"):
            in_region = True
            region_pts = []
            region_pol = polarity

        # Inline aperture change combined with G/coords if present
        dap = _D_AP_RE.search(upper)
        if dap:
            dnum = int(dap.group(1))
            if dnum >= 10:
                active_ap = dnum

        vals = dict(_COORD.findall(upper))
        gm = _G_INTERP_RE.search(upper)
        if gm:
            interpolation = int(gm.group(1))
        dm = _D_OP_RE.search(upper)
        op = int(dm.group(1)) if dm else (last_op if vals else 0)
        if not vals and not dm:
            continue
        nx, ny = cur_x, cur_y
        if "X" in vals:
            vx = decode_coord(vals["X"], "X")
            nx = (cur_x + vx) if coord_mode == "I" else vx
        if "Y" in vals:
            vy = decode_coord(vals["Y"], "Y")
            ny = (cur_y + vy) if coord_mode == "I" else vy
        if not vals and not have_pos:
            saw_unsupported.add("An operation without coordinates has no defined current point and was skipped.")
            continue
        start = (cur_x, cur_y)
        end = (nx, ny)
        path = [start, end]
        if op == 1 and have_pos and interpolation in (2, 3):
            if "I" in vals or "J" in vals:
                io = decode_coord(vals.get("I", "0"), "I")
                jo = decode_coord(vals.get("J", "0"), "J")
                clockwise = (interpolation == 2)
                if quadrant_mode == 74:
                    io, jo = _resolve_single_quadrant_ij(start, end, io, jo, clockwise)
                    saw_unsupported.add("G74 single-quadrant arcs are resolved heuristically; verify arc centres against the source CAD data")
                path = _arc_points(start, end, io, jo, clockwise)
            else:
                saw_unsupported.add("An arc without I/J was found and is shown as a straight line.")

        if op == 2:
            if in_region and len(region_pts) >= 3:
                shapes.append(GShape("polygon", region_pts[:], 0.0, True, 0.0, region_pol))
                region_pts = []
            if in_region:
                region_pts = [end]
        elif op == 1:
            if in_region:
                if not region_pts:
                    region_pts = [start]
                region_pts.extend(path[1:])
            elif len(path) == 2 and math.hypot(end[0] - start[0], end[1] - start[1]) < 1e-9:
                # Zero-length D01 is physically a single aperture dot.
                if active_ap in apertures:
                    shapes.extend(flash(apertures[active_ap], nx, ny, polarity))
                else:
                    add_stroke(path)
            else:
                add_stroke(path)
        elif op == 3:
            if in_region:
                saw_unsupported.add("D03 flashes inside G36/G37 are not processed.")
            elif active_ap in apertures:
                shapes.extend(flash(apertures[active_ap], nx, ny, polarity))
            elif active_ap is not None:
                apertures_used_missing.add(active_ap)
        cur_x, cur_y = nx, ny
        have_pos = True
        if op in (1, 2, 3):
            last_op = op

    if len(region_pts) >= 3:
        shapes.append(GShape("polygon", region_pts[:], 0.0, True, 0.0, region_pol))
    close_sr()
    if not saw_mo:
        warnings.append(f"{filename}: no MO unit was found; millimeters are assumed.")
    if not saw_fs:
        warnings.append(f"{filename}: no FS format was found; 2:5 coordinates with leading zero suppression are assumed.")
    warnings.extend(f"{filename}: {n}." for n in sorted(macro_notes))
    if apertures_used_missing:
        warnings.append(f"{filename}: aperture definitions are missing D{', D'.join(str(x) for x in sorted(apertures_used_missing))}.")
    warnings.extend(f"{filename}: {w}" for w in sorted(saw_unsupported))

    if _role == "drill":
        for shape in shapes:
            if shape.kind == "circle":
                shape.fill = True
                shape.width = 0.0
                shape.hole_d = 0.0
                shape.polarity = "dark"
    return GLayer(key, label, function, shapes, warnings, filename)


def _extract_excellon_coords(segment: str) -> Optional[dict[str, str]]:
    cleaned = _EXCELLON_MODAL_PREFIX_RE.sub("", segment)
    values = _EXCELLON_COORD_RE.findall(cleaned)
    remainder = _EXCELLON_COORD_RE.sub("", cleaned).strip()
    if remainder or len({axis for axis, _ in values}) != len(values):
        return None
    return dict(values)


def parse_excellon(data: bytes, filename: str) -> GLayer:
    text = _decode(data)
    lines = [x.strip() for x in text.replace("\r", "").split("\n") if x.strip()]
    unit_scale = 1.0
    metric = True
    # Excellon: TZ = trailing zeros kept (leading omitted) == Gerber "L";
    #           LZ = leading zeros kept (trailing omitted) == Gerber "T".
    mode = "L"
    fmt: Optional[tuple[int, int]] = None
    coord_mode = "A"
    tool_diams: dict[int, float] = {}
    active: Optional[int] = None
    shapes: list[GShape] = []
    warnings: list[str] = []
    cur_x = 0.0
    cur_y = 0.0
    route_mode = False   # G00/G01 routing records follow instead of drill hits
    route_down = False   # M15 tool-down: G01 moves cut a slot, M16 lifts the tool
    fm = _FILE_FUNCTION_RE.search(text)
    if not fm:
        m_ff = re.search(r"TF\.FileFunction,([^*\r\n%]+)", text, re.I)
        function = m_ff.group(1).strip() if m_ff else ""
    else:
        function = fm.group(1).strip()

    for line in lines:
        up = line.upper()
        if up.startswith("M48"):
            continue
        if up.startswith(";"):
            m = _EXCELLON_FILE_FORMAT_RE.search(up) or _EXCELLON_FORMAT_ALT_RE.search(up)
            if m:
                fmt = (int(m.group(1)), int(m.group(2)))
            continue
        if up in ("%", "M95"):
            continue
        if up.startswith(("METRIC", "INCH")):
            metric = up.startswith("METRIC")
            unit_scale = 1.0 if metric else 25.4
            if "TZ" in up:
                mode = "L"
            elif "LZ" in up:
                mode = "T"
            mask = _EXCELLON_MASK_RE.search(up)
            if mask:
                fmt = (len(mask.group(1)), len(mask.group(2)))
            continue
        if up == "M71":
            metric = True
            unit_scale = 1.0
            continue
        if up == "M72":
            metric = False
            unit_scale = 25.4
            continue
        if up == "G90":
            coord_mode = "A"
            continue
        if up == "G91":
            coord_mode = "I"
            continue
        if up == "M15":
            route_down = True
            continue
        if up == "M16":
            route_down = False
            continue
        rm = _EXCELLON_ROUTE_RE.match(up)
        if rm:
            gcode = int(rm.group(1))
            up = rm.group(2).strip()
            if gcode == 5:
                route_mode = route_down = False
            else:
                route_mode = True
                if gcode == 0:
                    route_down = False
            if gcode in (2, 3) and up:
                # Routed arc: approximated by its chord, never silently.
                warnings.append(f"{filename}: routed arc record {line!r} is approximated by a straight segment.")
                up = " ".join(f"{axis}{val}" for axis, val in _EXCELLON_COORD_RE.findall(up)
                              if axis in "XY").replace(" ", "")
            if not up:
                continue
        tm = _EXCELLON_TOOL_DEF_RE.match(up)
        if tm:
            tool_diams[int(tm.group(1))] = float(tm.group(2))
            continue
        if "M30" in up or up == "M00":
            break
        tsel = _EXCELLON_TOOL_SEL_RE.match(up)
        if tsel:
            tnum = int(tsel.group(1))
            active = None if tnum == 0 else tnum
            continue
        if active is None or active not in tool_diams:
            continue

        int_d, dec_d = fmt if fmt else ((3, 3) if metric else (2, 4))
        # G90/G91 is modal and may share a line with the coordinates, including G85 slot records.
        if "G91" in up:
            coord_mode = "I"
        elif "G90" in up:
            coord_mode = "A"
        if "G85" in up:
            parts = up.split("G85")
            before = _extract_excellon_coords(parts[0]) if len(parts) == 2 else None
            after = _extract_excellon_coords(parts[1]) if len(parts) == 2 else None
            if before is None or after is None or not after:
                warnings.append(f"{filename}: unsupported G85 slot record {line!r}; slot skipped.")
                continue
            if "X" in before:
                vx = _coord_value(before["X"], dec_d, mode, int_d, unit_scale)
                cur_x = (cur_x + vx) if coord_mode == "I" else vx
            if "Y" in before:
                vy = _coord_value(before["Y"], dec_d, mode, int_d, unit_scale)
                cur_y = (cur_y + vy) if coord_mode == "I" else vy
            if "X" in after:
                vx2 = _coord_value(after["X"], dec_d, mode, int_d, unit_scale)
                x2 = (cur_x + vx2) if coord_mode == "I" else vx2
            else:
                x2 = cur_x
            if "Y" in after:
                vy2 = _coord_value(after["Y"], dec_d, mode, int_d, unit_scale)
                y2 = (cur_y + vy2) if coord_mode == "I" else vy2
            else:
                y2 = cur_y
            d = tool_diams[active] * unit_scale
            shapes.append(GShape("line", [(cur_x, cur_y), (x2, y2)], d, False, 0.0, "dark"))
            cur_x, cur_y = x2, y2
            continue

        values = _extract_excellon_coords(up)
        if values is None:
            if "X" in up or "Y" in up:
                warnings.append(f"{filename}: unsupported drill coordinate record {line!r}; record skipped.")
            continue
        if not values:
            continue
        if "G91" in up:
            coord_mode = "I"
        elif "G90" in up:
            coord_mode = "A"
        prev_x, prev_y = cur_x, cur_y
        if "X" in values:
            vx = _coord_value(values["X"], dec_d, mode, int_d, unit_scale)
            cur_x = (cur_x + vx) if coord_mode == "I" else vx
        if "Y" in values:
            vy = _coord_value(values["Y"], dec_d, mode, int_d, unit_scale)
            cur_y = (cur_y + vy) if coord_mode == "I" else vy
        d = tool_diams[active] * unit_scale
        if route_mode:
            # Routed record: G00 positions the bit, G01 with M15 cuts a slot (round-ended).
            if route_down and (prev_x, prev_y) != (cur_x, cur_y):
                shapes.append(GShape("line", [(prev_x, prev_y), (cur_x, cur_y)], d, False, 0.0, "dark"))
            continue
        shapes.append(GShape("circle", [(cur_x, cur_y), (d / 2, 0)], 0.0, True, 0.0, "dark"))

    key, label, role = _layer_identity(function, filename) if function else ("", "", "")
    if role != "drill":
        guess = _infer_function(filename)
        key, label, role = _layer_identity(guess, filename) if "Drill" in guess else ("", "", "")
    if role != "drill":
        key, label = "gerber:drill_pth", "Plated drill holes"
    return GLayer(key, label, "Drill", shapes, warnings, filename)
