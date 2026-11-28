#!/usr/bin/env python3
"""Optional real-Tk regression test for copy/paste and per-sheet raster scenes.

On Linux run with: xvfb-run -a python3 gui_smoke_test.py
"""
from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

try:
    import tkinter as tk
except ImportError:
    tk = None

import diptrace_print


BASE = Path(__file__).resolve().parent
FIXTURE = BASE / "tests" / "fixtures" / "sample_gerber_set.zip"


def pump(root: tk.Tk, duration: float = 0.35) -> None:
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        root.update()
        time.sleep(0.01)


def wait_for_scene(root: tk.Tk, app, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if getattr(app, "_raster_mode", None) == "scene" and getattr(app, "_raster_instance_order", None):
            return
        time.sleep(0.02)
    raise AssertionError("Raster scene was not generated before timeout")


def main() -> int:
    if not FIXTURE.is_file():
        raise FileNotFoundError(FIXTURE)
    if tk is None or diptrace_print.tk is None:
        print("GUI smoke test skipped: Tkinter is unavailable")
        return 0

    with tempfile.TemporaryDirectory(prefix="gerber-film-gui-smoke-") as temp_home:
        os.environ["XDG_CONFIG_HOME"] = temp_home
        root = tk.Tk()
        app = None
        try:
            app = diptrace_print.PCBPrintApp(root)
            app.load_file(str(FIXTURE))
            pump(root)

            source_key = "gerber:copper_top"
            assert source_key in app.doc.layer_labels
            # A real circular flash is essential: pts[1] is its radius, not a
            # position. A line-only fixture would miss radius corruption.
            circle = diptrace_print.Primitive(source_key, "circle",
                [(10.0, 12.0), (0.75, 0.0)], width=0.1, fill=True, hole_d=0.4)
            app.doc.primitives.append(circle)
            app._preview_primitives_by_layer = diptrace_print._index_preview_primitives(app.doc)
            for key, variable in app.vars.items():
                variable.set(key == source_key)
            for key, variable in app.print_vars.items():
                variable.set(key == source_key)
            display = next(name for name, key in app._layer_display_to_key.items() if key == source_key)
            app.active_layer_var.set(display)
            app._active_layer_changed()
            pump(root, 0.1)
            assert app.copy_active_template()

            app.add_empty_sheet()
            pump(root, 0.1)
            page2 = app._active_sheet_page
            assert app.doc.source_format == "Virtual sheet"
            assert app.doc.board_bounds == (0.0, 0.0, 210.0, 297.0)
            assert app.cols_var.get() == "1" and app.rows_var.get() == "1"
            assert not app.mirror_pair_var.get() and not app.negative_var.get()
            app.paper_var.set("A3")
            app.orient_var.set("Landscape")
            assert app.doc.board_bounds == (0.0, 0.0, 420.0, 297.0)
            app.paper_var.set("A4")
            app.orient_var.set("Portrait")
            assert app.doc.board_bounds == (0.0, 0.0, 210.0, 297.0)

            # Move the pointer to a deliberate off-centre position, then paste
            # through the same stored-pointer path used by Ctrl+V/menu Paste.
            view = app._view_geometry
            pxmm = view["pxmm"]
            pointer_x = int(view["page_x"] + 75.0 * pxmm)
            pointer_y = int(view["page_y"] + 220.0 * pxmm)
            app._preview_pointer_motion(SimpleNamespace(x=pointer_x, y=pointer_y))
            assert app.paste_template()
            pump(root, 0.1)

            pasted = [key for key in app.doc.layer_labels if key.startswith("template:")]
            assert len(pasted) == 1, pasted
            pasted_key = pasted[0]
            assert app._selected() == {pasted_key}
            assert app._print_selected() == {pasted_key}
            assert app.doc.board_bounds == (0.0, 0.0, 210.0, 297.0)
            assert app.doc.layer_bounds[pasted_key][2] - app.doc.layer_bounds[pasted_key][0] > 0
            pasted_circle = next(p for p in app.doc.primitives if p.key == pasted_key and p.kind == "circle")
            assert pasted_circle.pts[1] == (0.75, 0.0), pasted_circle.pts
            assert pasted_circle.hole_d == 0.4
            assert pasted_circle.pts[0] != circle.pts[0]
            assert circle.pts == [(10.0, 12.0), (0.75, 0.0)]
            assert not app.mirror_pair_var.get() and not app.negative_var.get()
            assert (pasted_key, False) in app._effective_transforms({pasted_key})

            regions = [poly for poly, key, paired in app._preview_hit_regions if key == pasted_key and not paired]
            assert regions, "The pasted template has no preview hit region"
            # The first region is the template footprint; a second one may be
            # present for the optional frame outside the board.
            hit = regions[0]
            hit_x = sum(x for x, _ in hit) / len(hit)
            hit_y = sum(y for _, y in hit) / len(hit)
            assert abs(hit_x - pointer_x) < 5 and abs(hit_y - pointer_y) < 5, (hit_x, hit_y, pointer_x, pointer_y)

            if diptrace_print.Image is not None:
                wait_for_scene(root, app)
                assert len(app._raster_instance_order) == 1, app._raster_instance_order
                assert len(app._raster_instance_cache) == 1, list(app._raster_instance_cache)

            # Exercise the production PDF path, not just the standalone writer.
            with tempfile.TemporaryDirectory(prefix="gerber-film-vector-") as output_dir:
                pdf = Path(output_dir) / "sheet2.pdf"
                scale = app._write_active_sheet_pdf(pdf)
                assert abs(scale - 1.0) < 1e-9, scale
                pdf_data = pdf.read_bytes()
                assert b"/MediaBox [0 0 595.2756 841.8898]" in pdf_data
                stream = pdf_data.split(b"stream\n", 1)[1].split(b"\nendstream", 1)[0]
                assert stream.count(b" m\n") == 13, stream.count(b" m\n")
                svg = Path(output_dir) / "sheet2.svg"
                diptrace_print.write_svg(app.doc, str(svg), {pasted_key}, mirror_bottom=False)
                svg_text = svg.read_text(encoding="utf-8")
                assert svg_text.count('<circle ') == 2  # flash and its hole
                assert 'r="0.7500"' in svg_text and 'r="0.2000"' in svg_text

            # The sheet grid beneath the film is part of the static scene and
            # must survive extracting and moving the raster instance.
            if diptrace_print.Image is not None:
                from PIL import ImageDraw
                app.grid_visible_var.set(True)
                app.redraw()
                wait_for_scene(root, app)
                size = app._raster_scene_cache_size
                width, height = app._raster_scene_view_size
                raster_scale = app._raster_scene_cache_scale
                view = (max(0.01, float(app.zoom)), float(app.pan_x), float(app.pan_y), width, height)
                grid_mask = diptrace_print.Image.new("RGBA", size, (0, 0, 0, 0))
                grid_draw = ImageDraw.Draw(grid_mask)
                for item in app.canvas.find_withtag("sheet_grid"):
                    options = {k: v[-1] if isinstance(v, (tuple, list)) and v else v
                               for k, v in app.canvas.itemconfigure(item).items()}
                    app._draw_raster_item(grid_draw, item, options, app.canvas.type(item),
                                          app.canvas.coords(item), False, raster_scale, view)
                tag = f"instance::{pasted_key}::0"
                old_bbox = app._raster_instance_bounds[tag]
                grid_pixels = [(x, y) for y in range(old_bbox[1], old_bbox[3])
                               for x in range(old_bbox[0], old_bbox[2])
                               if grid_mask.getpixel((x, y))[3] and
                                  grid_mask.getpixel((x, y))[:3] == (237, 240, 243)]
                assert len(grid_pixels) > 10, "No grid pixels found beneath the original template"
                # This assertion fails in 1.4.53: the static background was
                # formed by painting the entire instance bounding box white.
                assert all(app._raster_static_cache.getpixel(p) == grid_mask.getpixel(p)
                           for p in grid_pixels), "The cached grid was erased beneath the film"
                expected_base = app._transform_raster_to_view(
                    app._raster_static_cache, app._raster_scene_view_size,
                    app._raster_scene_transform, diptrace_print.Image.Resampling.BICUBIC)

            # A ready scene must really switch to movable raster layers, not
            # silently fail with a TclError and rebuild on every mouse motion.
            if diptrace_print.Image is not None:
                def center_for(key):
                    poly = next(poly for poly, k, paired in app._preview_hit_regions
                                if k == key and not paired)
                    return (sum(x for x, _ in poly) / len(poly),
                            sum(y for _, y in poly) / len(poly))
                def mouse(x, y):
                    return SimpleNamespace(x=x, y=y, state=0, widget=app.canvas)
                before = app.layer_transforms[pasted_key]
                x, y = center_for(pasted_key)
                app._schedule_vector_restore(80)  # pending refresh from an earlier zoom/pan
                app._drag_start(mouse(x, y))
                assert app._raster_mode == "layers", getattr(app, "_raster_install_error", None)
                assert app._raster_base_image.tobytes() == expected_base.tobytes()
                tag = f"instance::{pasted_key}::0"
                item = app._raster_layer_items[tag]["item"]
                orig_coords = app.canvas.coords(item)
                app._drag_motion(mouse(x + 20, y + 10))
                pump(root, 0.35)  # pause while holding: must not commit mid-drag
                assert app._raster_mode == "layers"
                assert app.canvas.coords(item) == [orig_coords[0] + 20, orig_coords[1] + 10]
                app._drag_motion(mouse(x + 30, y + 15))
                app._drag_end(mouse(x + 30, y + 15))
                assert app._raster_mode == "scene"
                moved_instance = app._raster_instance_cache[tag]
                exposed = [p for p in grid_pixels if not moved_instance.getpixel(p)[3]]
                assert len(exposed) > 10
                assert all(app._raster_scene_cache.getpixel(p) == grid_mask.getpixel(p)
                           for p in exposed), "Grid missing after the film was moved"
                after = app.layer_transforms[pasted_key]
                assert abs(after.dx - before.dx - 30/app.preview_scale_mm) < 1e-6
                assert abs(after.dy - before.dy + 15/app.preview_scale_mm) < 1e-6
                assert len(app.canvas.find_withtag("raster_preview")) == 1
                # The cached scene must support another drag, including the
                # move queued immediately before release.
                x, y = center_for(pasted_key)
                app._drag_start(mouse(x, y))
                assert app._raster_mode == "layers", getattr(app, "_raster_install_error", None)
                app._drag_motion(mouse(x - 8, y + 6))
                app._drag_end(mouse(x - 8, y + 6))
                assert app._raster_mode == "scene"
                after_again = app.layer_transforms[pasted_key]
                assert abs(after_again.dx - after.dx + 8/app.preview_scale_mm) < 1e-6
                assert abs(after_again.dy - after.dy + 6/app.preview_scale_mm) < 1e-6
                assert len(app.canvas.find_withtag("raster_preview")) == 1

            assert app.copy_active_template()
            app.add_empty_sheet()
            pump(root, 0.1)
            page3 = app._active_sheet_page
            page3_view = app._view_geometry
            center_x = page3_view["page_x"] + page3_view["pw"] * page3_view["pxmm"] / 2.0
            center_y = page3_view["page_y"] + page3_view["ph"] * page3_view["pxmm"] / 2.0
            assert app._last_canvas_pointer is None  # never reuse the Sheet 2 pointer
            assert app.paste_template()
            root.update_idletasks()  # switch while the new raster cache may still be pending
            page3_keys = [key for key in app.doc.layer_labels if key.startswith("template:")]
            assert len(page3_keys) == 1
            page3_key = page3_keys[0]
            page3_regions = [poly for poly, key, paired in app._preview_hit_regions
                             if key == page3_key and not paired]
            assert page3_regions
            page3_hit = page3_regions[0]
            page3_hit_x = sum(x for x, _ in page3_hit) / len(page3_hit)
            page3_hit_y = sum(y for _, y in page3_hit) / len(page3_hit)
            assert abs(page3_hit_x - center_x) < 5 and abs(page3_hit_y - center_y) < 5, (
                page3_hit_x, page3_hit_y, center_x, center_y)

            app._activate_sheet_page(page2)
            pump(root, 0.1)
            assert app.doc is page2["doc"]
            assert pasted_key in app.doc.layer_labels and page3_key not in app.doc.layer_labels
            if diptrace_print.Image is not None:
                wait_for_scene(root, app)
                assert len(app._raster_instance_order) == 1
                assert all(pasted_key in tag for tag in app._raster_instance_order)
                # The background restored after changing sheet must still have
                # grid beneath every now-exposed part of the original position.
                moved_instance = app._raster_instance_cache[f"instance::{pasted_key}::0"]
                exposed_after_switch = [p for p in grid_pixels if not moved_instance.getpixel(p)[3]]
                assert len(exposed_after_switch) > 10
                assert all(app._raster_scene_cache.getpixel(p) == grid_mask.getpixel(p)
                           for p in exposed_after_switch)

            app._activate_sheet_page(page3)
            pump(root, 0.1)
            assert app.doc is page3["doc"]
            assert page3_key in app.doc.layer_labels and pasted_key not in app.doc.layer_labels
            if diptrace_print.Image is not None:
                wait_for_scene(root, app)
                assert len(app._raster_instance_order) == 1
                assert all(page3_key in tag for tag in app._raster_instance_order)

            app._activate_sheet_page(page2)
            pump(root, 0.1)
            if diptrace_print.Image is not None:
                wait_for_scene(root, app)
                assert len(app._raster_instance_order) == 1
                assert all(pasted_key in tag for tag in app._raster_instance_order)
            app._activate_sheet_page(page3)
            pump(root, 0.1)
            if diptrace_print.Image is not None:
                wait_for_scene(root, app)
                assert len(app._raster_instance_order) == 1
                assert all(page3_key in tag for tag in app._raster_instance_order)

            # Exercise the actual UI selection and raster refresh for both new
            # extremes. Use a compact viewport so 8x is realistic in CI memory.
            assert tuple(app.raster_quality_combo.cget("values")) == ("1×", "2×", "3×", "4×", "8×")
            if diptrace_print.Image is not None:
                import json
                root.minsize(650, 450)
                root.geometry("680x480")
                pump(root, 0.5)
                with tempfile.TemporaryDirectory(prefix="gerber-quality-test-") as output_dir:
                    before_pdf = Path(output_dir) / "before.pdf"
                    app._write_active_sheet_pdf(before_pdf)
                    before_bytes = before_pdf.read_bytes()
                    for label, multiplier in (("1×", 1), ("8×", 8), ("1×", 1)):
                        app.raster_quality_var.set(label)
                        app._raster_quality_changed()
                        deadline = time.monotonic() + 15.0
                        while time.monotonic() < deadline:
                            root.update()
                            if (app._raster_mode == "scene" and
                                    app._raster_scene_cache_scale == multiplier and
                                    not app._raster_quality_refresh_pending and
                                    app._raster_cache_state is None):
                                break
                            time.sleep(0.01)
                        else:
                            raise AssertionError(f"Quality {label} did not finish raster refresh")
                        w, h = app._raster_scene_view_size
                        assert app._raster_scene_cache.size == (w * multiplier, h * multiplier)
                        store = json.loads(app._settings_store_path().read_text(encoding="utf-8"))
                        assert store["defaults"]["raster_quality"] == label
                        pdf = Path(output_dir) / f"quality-{multiplier}.pdf"
                        app._write_active_sheet_pdf(pdf)
                        assert pdf.read_bytes() == before_bytes, "Raster quality changed vector output"

            # Test the real tab-bar controls, not just direct method calls.
            from unittest.mock import patch
            root.geometry("1200x800")
            pump(root, 0.35)
            notebook = app.preview_notebook
            def click_tab(frame, close=False):
                target = notebook.index(frame)
                y = 10
                xs = []
                for x in range(notebook.winfo_width()):
                    try:
                        if notebook.index(f"@{x},{y}") == target: xs.append(x)
                    except tk.TclError:
                        pass
                assert xs, f"Tab {target} has no visible hit area"
                x = xs[-1] - 9 if close else (xs[0] + xs[-1]) // 2
                notebook.event_generate("<ButtonPress-1>", x=x, y=y)
                notebook.event_generate("<ButtonRelease-1>", x=x, y=y)
                pump(root, 0.15)
            assert notebook.tabs()[-1] == str(app._sheet_add_tab)
            count = len(app._sheet_pages)
            click_tab(app._sheet_add_tab)
            assert len(app._sheet_pages) == count + 1
            page4 = app._active_sheet_page
            assert page4["doc"].source_format == "Virtual sheet"
            assert not page4["doc"].primitives
            assert notebook.tabs()[-1] == str(app._sheet_add_tab)
            # Cancel and then close an inactive populated page; the active
            # sheet must not switch, and its Canvas must stay intact.
            with patch.object(diptrace_print.messagebox, "askyesno", return_value=False) as confirm:
                click_tab(page2["frame"], close=True)
                assert confirm.called and any(p is page2 for p in app._sheet_pages)
                assert app._active_sheet_page is page4
            with patch.object(diptrace_print.messagebox, "askyesno", return_value=True) as confirm:
                click_tab(page2["frame"], close=True)
                assert confirm.called and not any(p is page2 for p in app._sheet_pages)
                assert app._active_sheet_page is page4 and app.canvas is page4["canvas"]
                assert not page2["frame"].winfo_exists()
            # A normal click selects a tab. Ctrl+W must use the same guarded
            # close operation as the X, including cancellation.
            click_tab(page3["frame"])
            assert app._active_sheet_page is page3
            assert app.file_menu.entrycget(1, "accelerator") == "Ctrl+N"
            assert app.file_menu.entrycget(2, "accelerator") == "Ctrl+W"
            with patch.object(diptrace_print.messagebox, "showinfo") as help_box:
                app._show_keyboard_shortcuts()
                help_text = help_box.call_args.args[1]
                assert "Ctrl+N" in help_text and "Ctrl+W" in help_text
            app.canvas.focus_force()
            root.update()
            with patch.object(diptrace_print.messagebox, "askyesno", return_value=False) as confirm:
                app.canvas.event_generate("<Control-KeyPress-w>")
                pump(root, 0.1)
                assert confirm.called and app._active_sheet_page is page3
            with patch.object(diptrace_print.messagebox, "askyesno", return_value=True) as confirm:
                app.canvas.event_generate("<Control-KeyPress-w>")
                pump(root, 0.1)
                assert confirm.called
            assert not any(p is page3 for p in app._sheet_pages)
            assert app._active_sheet_page is not page3
            # Shortcuts also reach the window when a text input has focus and
            # Ctrl+W must not alter the text while closing a blank sheet.
            entry = diptrace_print.ttk.Entry(root)
            entry.pack()
            entry.insert(0, "some text")
            entry.focus_force()
            root.update()
            count = len(app._sheet_pages)
            entry.event_generate("<Control-KeyPress-n>")
            pump(root, 0.15)
            assert len(app._sheet_pages) == count + 1
            assert app._active_sheet_page["doc"].source_format == "Virtual sheet"
            entry.focus_force()
            root.update()
            entry.event_generate("<Control-KeyPress-w>")
            pump(root, 0.15)
            assert len(app._sheet_pages) == count
            assert entry.get() == "some text"
            entry.destroy()
            # Keyboard selection of the + tab creates one page too.
            count = len(app._sheet_pages)
            notebook.select(app._sheet_add_tab)
            pump(root, 0.2)
            assert len(app._sheet_pages) == count + 1
            assert notebook.select() == str(app._active_sheet_page["frame"])
            # Close every blank sheet, then check the final populated tab can
            # be cancelled or reset to one empty workspace.
            for page in list(app._sheet_pages)[1:]:
                click_tab(page["frame"], close=True)
            assert len(app._sheet_pages) == 1 and app.doc is not None
            with patch.object(diptrace_print.messagebox, "askyesno", return_value=False):
                click_tab(app._active_sheet_page["frame"], close=True)
                assert app.doc is not None
            with patch.object(diptrace_print.messagebox, "askyesno", return_value=True):
                click_tab(app._active_sheet_page["frame"], close=True)
                assert app.doc is None and len(app._sheet_pages) == 1
            assert notebook.tabs()[-1] == str(app._sheet_add_tab)

            print("GUI smoke test OK: copy/paste, raster drag, grid, tab controls and shortcuts, quality and vector PDF")
            return 0
        finally:
            if app is not None:
                try:
                    app._cancel_raster_cache()
                    app._cancel_raster_restore()
                    app._cancel_raster_frame()
                except Exception:
                    pass
            try:
                root.destroy()
            except tk.TclError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
