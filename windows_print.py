"""Direct Windows GDI printer output for Gerber Film Layout (optional pywin32 dependency)."""
from __future__ import annotations

import math


def list_printers():
    """Return installed printer names and the system default printer."""
    try:
        import win32print
    except ImportError as exc:
        raise RuntimeError("Install pywin32 to list Windows printers.") from exc
    flags=win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    entries=win32print.EnumPrinters(flags,None,1)
    names=sorted({entry[2] for entry in entries if len(entry)>2 and entry[2]})
    try:
        default=win32print.GetDefaultPrinter()
    except Exception:
        default=""
    if default and default not in names:
        names.append(default)
        names.sort(key=str.casefold)
    return names,default


def configure_printer(printer_name, parent_hwnd=0):
    """Open the driver's document-properties dialog and return its DEVMODE."""
    try:
        import win32con
        import win32print
    except ImportError as exc:
        raise RuntimeError("Install pywin32 to open Windows printer settings.") from exc
    handle=win32print.OpenPrinter(printer_name)
    try:
        dm=win32print.GetPrinter(handle,2).get("pDevMode")
        if dm is None:
            raise RuntimeError("The printer driver did not provide DEVMODE settings.")
        flags=win32con.DM_IN_BUFFER | win32con.DM_OUT_BUFFER | win32con.DM_IN_PROMPT
        result=win32print.DocumentProperties(parent_hwnd,handle,printer_name,dm,dm,flags)
        if result==win32con.IDCANCEL:
            return None
        if result!=win32con.IDOK:
            raise RuntimeError(f"The printer settings dialog returned code {result}.")
        return dm
    finally:
        win32print.ClosePrinter(handle)


def print_sheet_gdi(doc, selected, *, cols, rows, gap, margin, paper, landscape, fit,
                    mirror_alt, mirror_bottom, negative_mask, transforms,
                    frame_enabled, frame_width, frame_offset,
                    crosses_enabled, cross_size, cross_offset, cross_width,
                    mirror_pair_enabled, printer_name=None, devmode=None,
                    layout_bounds_override=None, layout_origin_shift=(0.0,0.0), grid_transforms=None):
    """Render the vector artwork directly to the Windows printer DC (no PDF viewer)."""
    try:
        import win32con
        import win32print
        import win32ui
        import win32gui
    except ImportError as exc:
        raise RuntimeError(
            "Install the Windows component for direct printing from Python: "
            "py -3 -m pip install pywin32. Then restart the application.") from exc

    try:
        from diptrace_print import (PAPER_MM, compute_layout_bounds, grid_geometry,
                                    transform_xy, primitive_is_white, is_bottom_layer,
                                    _cross_points, layer_board_bounds, validate_output_placement, grid_cell_transforms)
    except ImportError:
        from .diptrace_print import (PAPER_MM, compute_layout_bounds, grid_geometry,
                                     transform_xy, primitive_is_white, is_bottom_layer,
                                     _cross_points, layer_board_bounds, validate_output_placement, grid_cell_transforms)
    import win32api

    printer_name = printer_name or win32print.GetDefaultPrinter()
    if not printer_name:
        raise RuntimeError("No default Windows printer is selected and no printer was specified.")

    # Build the printer DC with a DEVMODE that carries the requested paper
    # format/orientation. PyCDC does not expose ResetDC consistently across
    # PyWin32 releases, so configure the DC before creating it.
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
    try:
        pwmm, phmm = PAPER_MM.get(paper, PAPER_MM["A4"])
        if landscape:
            pwmm, phmm = phmm, pwmm
        dpi_x = dc.GetDeviceCaps(win32con.LOGPIXELSX)
        dpi_y = dc.GetDeviceCaps(win32con.LOGPIXELSY)
        physical_w = dc.GetDeviceCaps(win32con.PHYSICALWIDTH)
        physical_h = dc.GetDeviceCaps(win32con.PHYSICALHEIGHT)
        offset_x = dc.GetDeviceCaps(win32con.PHYSICALOFFSETX)
        offset_y = dc.GetDeviceCaps(win32con.PHYSICALOFFSETY)
        actual_w_mm = physical_w * 25.4 / dpi_x
        actual_h_mm = physical_h * 25.4 / dpi_y
        if abs(actual_w_mm-pwmm) > 4.0 or abs(actual_h_mm-phmm) > 4.0:
            raise RuntimeError(
                f"The printer is configured for approximately {actual_w_mm:.1f} × {actual_h_mm:.1f} mm, "
                f"but the application has selected {paper} ({pwmm:.0f} × {phmm:.0f} mm). "
                "Check the paper size in the printer properties.")

        layout_bounds = layout_bounds_override or compute_layout_bounds(
            doc, selected, transforms, mirror_bottom, negative_mask,
            frame_enabled, frame_width, crosses_enabled, cross_size,
            cross_offset, frame_offset, mirror_pair_enabled)
        page_w, page_h, scale, x0, y0, bw, bh = grid_geometry(
            doc, cols, rows, gap, margin, paper, landscape, fit, layout_bounds)
        validate_output_placement(doc,selected,transforms,mirror_bottom,negative_mask,
            frame_enabled,frame_width,crosses_enabled,cross_size,cross_offset,frame_offset,
            mirror_pair_enabled,cols,rows,gap,margin,page_w,page_h,scale,x0,y0,bw,bh,layout_origin_shift,mirror_alt,cross_width,grid_transforms)
        x0+=layout_origin_shift[0]; y0+=layout_origin_shift[1]
        pxmm_x = dpi_x / 25.4 * scale
        pxmm_y = dpi_y / 25.4 * scale
        instances = [(key, paired) for key in sorted(selected)
                     for paired in ((False, True) if mirror_pair_enabled else (False,))]
        page_mm_h = page_h

        def to_device(x_mm, y_mm):
            # GDI's printer-DC origin is the top-left of the printable area.
            x_px = round(x_mm * dpi_x / 25.4 - offset_x)
            y_px = round((page_mm_h-y_mm) * dpi_y / 25.4 - offset_y)
            return x_px, y_px

        def map_xy(x, y, key, ox, oy, mirror_copy, paired=False):
            tx, ty = transform_xy(x, y, doc, key, cell_transforms,
                                  mirror_bottom, mirror_copy, paired)
            return to_device(ox + tx*scale, oy + ty*scale)

        black = win32api.RGB(0, 0, 0)
        white = win32api.RGB(255, 255, 255)

        def draw_poly(points, color, filled=False, width_mm=0.1, close=True):
            # PyCDC.Polygon requires a Python list of (x, y) tuples; a tuple
            # silently returns NULL in some PyWin32 builds.
            pts = [(int(x), int(y)) for x, y in points]
            if len(pts) < 2:
                return
            pen = win32ui.CreatePen(win32con.PS_SOLID,
                                    max(1, round(width_mm*min(pxmm_x,pxmm_y))), color)
            brush = (win32ui.CreateBrush(win32con.BS_SOLID, color, 0) if filled else
                     win32ui.CreateBrush(win32con.BS_NULL, color, 0))
            old_pen = dc.SelectObject(pen)
            old_brush = dc.SelectObject(brush)
            try:
                if filled and len(pts) >= 3:
                    dc.Polygon(pts)
                elif close and len(pts) >= 3:
                    dc.Polygon(pts)
                else:
                    dc.MoveTo(pts[0])
                    for point in pts[1:]:
                        dc.LineTo(point)
            finally:
                dc.SelectObject(old_brush)
                dc.SelectObject(old_pen)
                # PyWin32's PyCPen/PyCBrush wrappers own their handles and
                # release them when these local references are dropped. They
                # do not expose DeleteObject() or Close() methods.
                del brush, pen

        def draw_circle(cx, cy, radius, color, filled, width_mm=0.1):
            center = to_device(cx, cy)
            rx = max(1, round(radius*pxmm_x))
            ry = max(1, round(radius*pxmm_y))
            pen = win32ui.CreatePen(win32con.PS_SOLID,
                                    max(1, round(width_mm*min(pxmm_x,pxmm_y))), color)
            brush = (win32ui.CreateBrush(win32con.BS_SOLID, color, 0) if filled else
                     win32ui.CreateBrush(win32con.BS_NULL, color, 0))
            old_pen = dc.SelectObject(pen)
            old_brush = dc.SelectObject(brush)
            try:
                dc.Ellipse((center[0]-rx, center[1]-ry, center[0]+rx, center[1]+ry))
            finally:
                dc.SelectObject(old_brush)
                dc.SelectObject(old_pen)
                # PyWin32's PyCPen/PyCBrush wrappers own their handles and
                # release them when these local references are dropped. They
                # do not expose DeleteObject() or Close() methods.
                del brush, pen

        dc.StartDoc("Gerber Film Layout / PCB Photomask")
        job_started = True
        dc.StartPage()
        for row in range(rows):
            for col in range(cols):
                ox = x0 + col*(bw+gap)*scale
                oy = y0 + row*(bh+gap)*scale
                mirror_copy = bool(mirror_alt and col % 2 == 1)
                cell_transforms=grid_cell_transforms(transforms,grid_transforms,selected,row,col)
                for key, paired in instances:
                    minx, miny, maxx, maxy = layer_board_bounds(doc,key)
                    if negative_mask:
                        corners = [map_xy(x,y,key,ox,oy,mirror_copy,paired) for x,y in
                                   ((minx,miny),(maxx,miny),(maxx,maxy),(minx,maxy))]
                        draw_poly(corners, black, filled=True, close=True)

                    for p in doc.primitives:
                        if p.key != key or not p.pts:
                            continue
                        color = white if primitive_is_white(p, negative_mask) else black
                        if p.kind == "circle":
                            cx, cy = p.pts[0]
                            radius = abs(p.pts[1][0])
                            center_mm = transform_xy(cx,cy,doc,key,cell_transforms,
                                                     mirror_bottom,mirror_copy,paired)
                            center_mm = (ox+center_mm[0]*scale, oy+center_mm[1]*scale)
                            draw_circle(*center_mm,radius,color,p.fill,p.width)
                            if p.hole_d > 0:
                                draw_circle(*center_mm,p.hole_d/2,
                                            black if color==white else white,True)
                            continue
                        points = [map_xy(x,y,key,ox,oy,mirror_copy,paired) for x,y in p.pts]
                        closed = p.kind == "polygon" or key == "outline" or key.startswith("pour:")
                        draw_poly(points,color,filled=bool(p.fill),width_mm=p.width,close=closed)
                        if p.hole_d > 0 and p.kind == "polygon":
                            cx = sum(x for x,y in p.pts)/len(p.pts)
                            cy = sum(y for x,y in p.pts)/len(p.pts)
                            center = map_xy(cx,cy,key,ox,oy,mirror_copy,paired)
                            cx_mm = (center[0]+offset_x)*25.4/dpi_x
                            cy_mm = page_mm_h-(center[1]+offset_y)*25.4/dpi_y
                            draw_circle(cx_mm,cy_mm,p.hole_d/2,
                                        black if color==white else white,True)

                    if frame_enabled and frame_width > 0:
                        inner=max(0.0,frame_offset)
                        outer=inner+max(0.0,frame_width)
                        # Draw the frame as four filled bands instead of one
                        # thick stroked polygon. GDI's wide-pen joins can round
                        # the corners; filled bands keep them square like PDF/SVG.
                        frame_bands=(
                            ((minx-outer,miny-outer),(maxx+outer,miny-outer),
                             (maxx+outer,miny-inner),(minx-outer,miny-inner)),
                            ((minx-outer,maxy+inner),(maxx+outer,maxy+inner),
                             (maxx+outer,maxy+outer),(minx-outer,maxy+outer)),
                            ((minx-outer,miny-inner),(minx-inner,miny-inner),
                             (minx-inner,maxy+inner),(minx-outer,maxy+inner)),
                            ((maxx+inner,miny-inner),(maxx+outer,miny-inner),
                             (maxx+outer,maxy+inner),(maxx+inner,maxy+inner)),
                        )
                        for band in frame_bands:
                            frame=[map_xy(x,y,key,ox,oy,mirror_copy,paired) for x,y in band]
                            draw_poly(frame,black,filled=True,width_mm=0.02,close=True)
                    if crosses_enabled:
                        off=max(0.0,cross_offset)+(max(0.0,frame_offset)+max(0.0,frame_width) if frame_enabled and frame_width>0 else 0.0)
                        centers=((minx-off,miny-off),(maxx+off,miny-off),
                                 (minx-off,maxy+off),(maxx+off,maxy+off))
                        for cx,cy in centers:
                            for x1,y1,x2,y2 in _cross_points(cx,cy,cross_size):
                                a=map_xy(x1,y1,key,ox,oy,mirror_copy,paired)
                                b=map_xy(x2,y2,key,ox,oy,mirror_copy,paired)
                                draw_poly((a,b),black,filled=False,width_mm=cross_width,close=False)
        dc.EndPage()
        dc.EndDoc()
        job_started = False
        return scale
    except Exception:
        if job_started:
            try: dc.AbortDoc()
            except Exception: pass
        raise
    finally:
        try: dc.DeleteDC()
        except Exception: pass
