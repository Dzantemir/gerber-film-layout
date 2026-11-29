"""Direct Windows GDI printer output for Gerber Film Layout (optional pywin32 dependency)."""
from __future__ import annotations


def list_printers():
    """Return installed printer names and the system default printer."""
    try:
        import win32print
    except ImportError as exc:
        raise RuntimeError("Install pywin32 to list Windows printers.") from exc
    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    entries = win32print.EnumPrinters(flags, None, 1)
    names = sorted({entry[2] for entry in entries if len(entry) > 2 and entry[2]})
    try:
        default = win32print.GetDefaultPrinter()
    except Exception:
        default = ""
    if default and default not in names:
        names.append(default)
        names.sort(key=str.casefold)
    return names, default


def configure_printer(printer_name, parent_hwnd=0):
    """Open the driver's document-properties dialog and return its DEVMODE."""
    try:
        import win32con
        import win32print
    except ImportError as exc:
        raise RuntimeError("Install pywin32 to open Windows printer settings.") from exc
    handle = win32print.OpenPrinter(printer_name)
    try:
        dm = win32print.GetPrinter(handle, 2).get("pDevMode")
        if dm is None:
            raise RuntimeError("The printer driver did not provide DEVMODE settings.")
        flags = win32con.DM_IN_BUFFER | win32con.DM_OUT_BUFFER | win32con.DM_IN_PROMPT
        result = win32print.DocumentProperties(parent_hwnd, handle, printer_name, dm, dm, flags)
        if result == win32con.IDCANCEL:
            return None
        if result != win32con.IDOK:
            raise RuntimeError(f"The printer settings dialog returned code {result}.")
        return dm
    finally:
        win32print.ClosePrinter(handle)


def print_sheet_gdi(doc, selected, *, cols, rows, gap, margin, paper, landscape, fit,
                    mirror_alt, mirror_bottom, negative_mask, transforms,
                    frame_enabled, frame_width, frame_offset,
                    crosses_enabled, cross_size, cross_offset, cross_width,
                    mirror_pair_enabled, printer_name=None, devmode=None,
                    layout_bounds_override=None, layout_origin_shift=(0.0, 0.0),
                    grid_transforms=None, placements=None):
    """Render the vector artwork directly to the Windows printer DC (no PDF viewer)."""
    try:
        import win32con
        import win32print
        import win32ui
        import win32gui
        import win32api
    except ImportError as exc:
        raise RuntimeError(
            "Install the Windows component for direct printing from Python: "
            "py -3 -m pip install pywin32. Then restart the application.") from exc

    try:
        from diptrace_print import (
            _cross_points, _polygon_centroid, _resolve_output_jobs, _placement_negative_flags,
            is_mask_artwork, layer_affine_matrix, layer_board_bounds, primitive_is_white,
        )
    except ImportError:
        from .diptrace_print import (
            _cross_points, _polygon_centroid, _resolve_output_jobs, _placement_negative_flags,
            is_mask_artwork, layer_affine_matrix, layer_board_bounds, primitive_is_white,
        )

    printer_name = printer_name or win32print.GetDefaultPrinter()
    if not printer_name:
        raise RuntimeError("No default Windows printer is selected and no printer was specified.")

    paper_codes = {"Letter": 1, "Legal": 5, "A3": 8, "A4": 9, "A5": 11}
    printer_handle = win32print.OpenPrinter(printer_name)
    try:
        pinfo = win32print.GetPrinter(printer_handle, 2)
        dm = devmode if devmode is not None else pinfo.get("pDevMode")
        if dm is not None:
            dm.Fields |= win32con.DM_ORIENTATION | win32con.DM_PAPERSIZE
            dm.Orientation = win32con.DMORIENT_LANDSCAPE if landscape else win32con.DMORIENT_PORTRAIT
            dm.PaperSize = paper_codes.get(paper, paper_codes["A4"])
        hdc = win32gui.CreateDC("WINSPOOL", printer_name, dm)
        try:
            dc = win32ui.CreateDCFromHandle(hdc)
        except Exception:
            win32gui.DeleteDC(hdc)
            raise
    finally:
        win32print.ClosePrinter(printer_handle)

    job_started = False
    pen_cache = {}
    brush_cache = {}
    try:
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
        dpi_x = dc.GetDeviceCaps(win32con.LOGPIXELSX)
        dpi_y = dc.GetDeviceCaps(win32con.LOGPIXELSY)
        physical_w = dc.GetDeviceCaps(win32con.PHYSICALWIDTH)
        physical_h = dc.GetDeviceCaps(win32con.PHYSICALHEIGHT)
        offset_x = dc.GetDeviceCaps(win32con.PHYSICALOFFSETX)
        offset_y = dc.GetDeviceCaps(win32con.PHYSICALOFFSETY)
        actual_w_mm = physical_w * 25.4 / dpi_x
        actual_h_mm = physical_h * 25.4 / dpi_y
        if abs(actual_w_mm - pwmm) > 4.0 or abs(actual_h_mm - phmm) > 4.0:
            raise RuntimeError(
                f"The printer is configured for approximately {actual_w_mm:.1f} × {actual_h_mm:.1f} mm, "
                f"but the application has selected {paper} ({pwmm:.0f} × {phmm:.0f} mm). "
                "Check the paper size in the printer properties.")

        pxmm_x = dpi_x / 25.4 * scale
        pxmm_y = dpi_y / 25.4 * scale
        min_pxmm = min(pxmm_x, pxmm_y)
        full_px_x = dpi_x / 25.4
        full_px_y = dpi_y / 25.4
        page_mm_h = phmm

        black = win32api.RGB(0, 0, 0)
        white = win32api.RGB(255, 255, 255)
        null_pen_style = getattr(win32con, "PS_NULL", win32con.PS_SOLID)

        def get_pen(color, width_mm, filled=False):
            if filled:
                key = ("null", color)
                pen = pen_cache.get(key)
                if pen is None:
                    pen = win32ui.CreatePen(null_pen_style, 0 if null_pen_style != win32con.PS_SOLID else 1, color)
                    pen_cache[key] = pen
                return pen
            width_px = max(1, round(width_mm * min_pxmm))
            key = (color, width_px)
            pen = pen_cache.get(key)
            if pen is None:
                pen = win32ui.CreatePen(win32con.PS_SOLID, width_px, color)
                pen_cache[key] = pen
            return pen

        def get_brush(color, filled):
            key = (color if filled else 0, bool(filled))
            brush = brush_cache.get(key)
            if brush is None:
                brush = (win32ui.CreateBrush(win32con.BS_SOLID, color, 0) if filled
                         else win32ui.CreateBrush(win32con.BS_NULL, color, 0))
                brush_cache[key] = brush
            return brush

        def to_device(x_mm, y_mm):
            return (
                round(x_mm * full_px_x - offset_x),
                round((page_mm_h - y_mm) * full_px_y - offset_y),
            )

        def draw_poly(pts, color, filled=False, width_mm=0.1, close=True):
            if len(pts) < 2:
                return
            pen = get_pen(color, width_mm, filled=filled)
            brush = get_brush(color, filled)
            old_pen = dc.SelectObject(pen)
            old_brush = dc.SelectObject(brush)
            try:
                if (filled or close) and len(pts) >= 3:
                    dc.Polygon(pts)
                elif len(pts) == 2 and pts[0] == pts[1]:
                    r = max(1, round(width_mm * min_pxmm / 2.0))
                    px, py = pts[0]
                    if not filled:
                        dc.SelectObject(get_pen(color, width_mm, filled=True))
                        dc.SelectObject(get_brush(color, True))
                    dc.Ellipse((px - r, py - r, px + r, py + r))
                else:
                    dc.MoveTo(pts[0])
                    for point in pts[1:]:
                        dc.LineTo(point)
            finally:
                dc.SelectObject(old_brush)
                dc.SelectObject(old_pen)

        def draw_circle(cx_mm, cy_mm, radius_mm, color, filled, width_mm=0.1):
            cx_px, cy_px = to_device(cx_mm, cy_mm)
            rx = max(1, round(radius_mm * pxmm_x))
            ry = max(1, round(radius_mm * pxmm_y))
            pen = get_pen(color, width_mm, filled=filled)
            brush = get_brush(color, filled)
            old_pen = dc.SelectObject(pen)
            old_brush = dc.SelectObject(brush)
            try:
                dc.Ellipse((cx_px - rx, cy_px - ry, cx_px + rx, cy_px + ry))
            finally:
                dc.SelectObject(old_brush)
                dc.SelectObject(old_pen)

        prims_by_key = {}
        for p in doc.primitives:
            if p.pts:
                prims_by_key.setdefault(p.key, []).append(p)

        prepared_jobs = []
        flags = _placement_negative_flags(jobs, placements, negative_mask)
        for (key, paired, ox, oy, _job_scale, mirror_copy, tr), is_negative in zip(jobs, flags):
            a, b, tx, c, d, ty = layer_affine_matrix(doc, key, tr, mirror_bottom, mirror_copy, paired)
            prepared_jobs.append((key, ox, oy, a, b, tx, c, d, ty, is_negative))

        dc.StartDoc("Gerber Film Layout / PCB Photomask")
        job_started = True
        dc.StartPage()

        if any(flags):
            for key, ox, oy, a, b, tx, c, d, ty, is_negative in prepared_jobs:
                if not is_negative: continue
                minx, miny, maxx, maxy = layer_board_bounds(doc, key)
                corners = [
                    to_device(ox + (a * x + b * y + tx) * scale, oy + (c * x + d * y + ty) * scale)
                    for x, y in ((minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy))
                ]
                draw_poly(corners, black, filled=True, close=True)
            art_jobs = sorted(prepared_jobs, key=lambda item: 0 if is_mask_artwork(item[0]) else 1)
        else:
            art_jobs = prepared_jobs

        for key, ox, oy, a, b, tx, c, d, ty, is_negative in art_jobs:
            for p in prims_by_key.get(key, ()):
                color = white if primitive_is_white(p, is_negative) else black
                if p.kind == "circle":
                    cx0, cy0 = p.pts[0]
                    radius = abs(p.pts[1][0])
                    cx_mm = ox + (a * cx0 + b * cy0 + tx) * scale
                    cy_mm = oy + (c * cx0 + d * cy0 + ty) * scale
                    draw_circle(cx_mm, cy_mm, radius, color, p.fill, p.width)
                    if p.hole_d > 0:
                        draw_circle(cx_mm, cy_mm, p.hole_d / 2.0,
                                    black if color == white else white, True)
                    continue
                points = [
                    to_device(ox + (a * x + b * y + tx) * scale, oy + (c * x + d * y + ty) * scale)
                    for x, y in p.pts
                ]
                closed = p.kind == "polygon" or key == "outline" or key.startswith("pour:")
                draw_poly(points, color, filled=bool(p.fill), width_mm=p.width, close=closed)
                if p.hole_d > 0 and p.kind == "polygon":
                    hcx, hcy = _polygon_centroid(p.pts)
                    hx_mm = ox + (a * hcx + b * hcy + tx) * scale
                    hy_mm = oy + (c * hcx + d * hcy + ty) * scale
                    draw_circle(hx_mm, hy_mm, p.hole_d / 2.0,
                                black if color == white else white, True)

        if frame_enabled and frame_width > 0:
            inner = max(0.0, frame_offset)
            outer = inner + max(0.0, frame_width)
            for key, ox, oy, a, b, tx, c, d, ty, _is_negative in prepared_jobs:
                minx, miny, maxx, maxy = layer_board_bounds(doc, key)
                frame_bands = (
                    ((minx - outer, miny - outer), (maxx + outer, miny - outer),
                     (maxx + outer, miny - inner), (minx - outer, miny - inner)),
                    ((minx - outer, maxy + inner), (maxx + outer, maxy + inner),
                     (maxx + outer, maxy + outer), (minx - outer, maxy + outer)),
                    ((minx - outer, miny - inner), (minx - inner, miny - inner),
                     (minx - inner, maxy + inner), (minx - outer, maxy + inner)),
                    ((maxx + inner, miny - inner), (maxx + outer, miny - inner),
                     (maxx + outer, maxy + inner), (maxx + inner, maxy + inner)),
                )
                for band in frame_bands:
                    frame = [
                        to_device(ox + (a * x + b * y + tx) * scale, oy + (c * x + d * y + ty) * scale)
                        for x, y in band
                    ]
                    draw_poly(frame, black, filled=True, width_mm=0.02, close=True)

        if crosses_enabled:
            off = max(0.0, cross_offset) + (
                max(0.0, frame_offset) + max(0.0, frame_width)
                if frame_enabled and frame_width > 0 else 0.0
            )
            for key, ox, oy, a, b, tx, c, d, ty, _is_negative in prepared_jobs:
                minx, miny, maxx, maxy = layer_board_bounds(doc, key)
                centers = (
                    (minx - off, miny - off), (maxx + off, miny - off),
                    (minx - off, maxy + off), (maxx + off, maxy + off),
                )
                for cx, cy in centers:
                    for x1, y1, x2, y2 in _cross_points(cx, cy, cross_size):
                        pa = to_device(ox + (a * x1 + b * y1 + tx) * scale, oy + (c * x1 + d * y1 + ty) * scale)
                        pb = to_device(ox + (a * x2 + b * y2 + tx) * scale, oy + (c * x2 + d * y2 + ty) * scale)
                        draw_poly((pa, pb), black, filled=False, width_mm=cross_width, close=False)

        dc.EndPage()
        dc.EndDoc()
        job_started = False
        return scale
    except Exception:
        if job_started:
            try:
                dc.AbortDoc()
            except Exception:
                pass
        raise
    finally:
        pen_cache.clear()
        brush_cache.clear()
        try:
            dc.DeleteDC()
        except Exception:
            pass
