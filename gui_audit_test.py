#!/usr/bin/env python3
"""Tk regressions for audited copy, output, warnings and memory safety."""
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
import tkinter as tk
import diptrace_print as d

BASE=Path(__file__).resolve().parent
FIXTURE=BASE/'tests'/'fixtures'/'sample_gerber_set.zip'


def pump(root,duration=.2):
    end=time.monotonic()+duration
    while time.monotonic()<end:
        root.update()
        time.sleep(.01)


def wait_scene(root,app,timeout=8):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        root.update()
        if app._raster_mode=='scene' and app._raster_scene_cache is not None:
            return
        time.sleep(.01)
    raise AssertionError(f'No raster scene: {getattr(app,"_raster_cache_error",None)}')


def main():
    with tempfile.TemporaryDirectory(prefix='gerber-audit-gui-') as home:
        os.environ['XDG_CONFIG_HOME']=home
        root=tk.Tk();app=None
        try:
            app=d.PCBPrintApp(root)
            app.load_file(str(FIXTURE));pump(root,.4)
            source_page=app._active_sheet_page
            # Preserve effective mirror orientation through copy/paste for
            # both source sides and both manual checkbox states.
            for key in ('gerber:copper_top','gerber:copper_bottom'):
                for manual in (False,True):
                    if app._active_sheet_page is not source_page:
                        app._activate_sheet_page(source_page)
                    for k,v in app.vars.items(): v.set(k==key)
                    for k,v in app.print_vars.items(): v.set(k==key)
                    app.mirror_pair_var.set(False);app.mirror_bottom_var.set(True)
                    if manual: app.mirrored_layers.add(key)
                    else: app.mirrored_layers.discard(key)
                    app.active_layer_var.set(next(label for label,k in app._layer_display_to_key.items() if k==key))
                    app._active_layer_changed();pump(root,.05)
                    bounds=d.layer_board_bounds(app.doc,key);cx=(bounds[0]+bounds[2])/2;cy=(bounds[1]+bounds[3])/2
                    transforms=app._effective_transforms({key})
                    source=[d.transform_xy(cx+z,cy,app.doc,key,transforms,True)[0] for z in (-3,3)]
                    assert app.copy_active_template()
                    app.add_empty_sheet();assert app.paste_template();pump(root,.05)
                    dest=app._active_sheet_page;copied=next(k for k in app.doc.layer_labels if k.startswith('template:'))
                    bounds=d.layer_board_bounds(app.doc,copied);cx=(bounds[0]+bounds[2])/2;cy=(bounds[1]+bounds[3])/2
                    transforms=app._effective_transforms({copied})
                    target=[d.transform_xy(cx+z,cy,app.doc,copied,transforms,True)[0] for z in (-3,3)]
                    assert abs((source[1]-source[0])-(target[1]-target[0]))<1e-8,(key,manual,source,target)
                    with patch.object(d.messagebox,'askyesno',return_value=True):
                        assert app._close_sheet_page(dest)
                    pump(root,.05)
            assert app._active_sheet_page is source_page
            # Normal output has the same 2x2 sheet in PDF and SVG; shifted
            # output outside the sheet is rejected without writing a file.
            key='gerber:copper_top'
            for k,v in app.vars.items():v.set(k==key)
            for k,v in app.print_vars.items():v.set(k==key)
            app.active_layer_var.set(next(label for label,k in app._layer_display_to_key.items() if k==key))
            app.mirrored_layers.clear();app.mirror_pair_var.set(False)
            app.cols_var.set('2');app.rows_var.set('2');app.frame_var.set(False);app.crosses_var.set(False)
            app.layer_transforms[key]=d.LayerTransform();app._tile_signature=None
            app._active_layer_changed();pump(root,.1)
            pdf=Path(home)/'grid.pdf';svg=Path(home)/'grid.svg'
            app._write_active_sheet_pdf(pdf)
            with patch.object(d.filedialog,'asksaveasfilename',return_value=str(svg)), \
                 patch.object(d.messagebox,'showinfo'),patch.object(d.messagebox,'showerror') as errors:
                app.export_svg()
                assert not errors.called
            assert svg.read_text(encoding='utf8').count('<path ')==8
            assert 'width="210.0000mm" height="297.0000mm"' in svg.read_text(encoding='utf8')
            assert pdf.read_bytes().split(b'stream\n',1)[1].split(b'\nendstream',1)[0].count(b' m\n')==8
            app.cols_var.set('1');app.rows_var.set('1')
            app.layer_transforms[key]=d.LayerTransform(dx=500);app._tile_signature=None;app.redraw()
            try:app._write_active_sheet_pdf(Path(home)/'invalid.pdf')
            except ValueError as exc:assert 'beyond the sheet margins' in str(exc)
            else:raise AssertionError('Off-page output was accepted')
            assert not (Path(home)/'invalid.pdf').exists()
            app.layer_transforms[key]=d.LayerTransform();app._tile_signature=None;app.redraw();pump(root,.3)
            # Warnings cannot silently disappear from output decisions.
            app.doc.warnings.append('example: unsupported geometry was skipped')
            assert app.copy_active_template()
            app.add_empty_sheet();assert app.paste_template()
            assert 'example: unsupported geometry was skipped' in app.doc.warnings
            assert 'Import warnings: 1' in app.import_warnings_var.get()
            with patch.object(d.messagebox,'askyesno',return_value=True):
                assert app._close_sheet_page(app._active_sheet_page)
            with patch.object(d.messagebox,'showwarning') as details:
                app._show_import_warnings();assert details.called
            with patch.object(d.messagebox,'askyesno',return_value=False) as confirm, \
                 patch.object(d.filedialog,'asksaveasfilename') as save_dialog:
                app.export_pdf();assert confirm.called and not save_dialog.called
            app.doc.warnings.clear()
            if d.Image is not None:
                app.redraw();wait_scene(root,app)
                # Also test the more difficult transition from an existing
                # raster to an over-budget quality refresh.
                with patch.object(d,'RASTER_CACHE_LIMIT_BYTES',1):
                    app.raster_quality_var.set('2×');app._raster_quality_changed();pump(root,.6)
                    assert app._raster_mode is None
                    assert 'exceeds safety limit' in app.status_var.get()
                    assert 'vector preview' in app.status_var.get()
                    assert not app.canvas.find_withtag('raster_placeholder')
                    assert any(app.canvas.itemcget(i,'state')!='hidden' for i in app.canvas.find_withtag('primitive'))
                app.raster_quality_var.set('1×');app._raster_quality_changed();wait_scene(root,app)
                assert app._raster_scene_cache_scale==1.0
                with patch.object(d.Image,'new',side_effect=MemoryError('simulated allocation failure')):
                    app.raster_quality_var.set('2×');app._raster_quality_changed();pump(root,.5)
                    assert app._raster_mode is None
                    assert 'vector preview' in app.status_var.get()
                    assert not app.canvas.find_withtag('raster_placeholder')
                app.raster_quality_var.set('1×');app._raster_quality_changed();wait_scene(root,app)
            print('GUI audit regressions OK: mirror copy, PDF/SVG grid, clipping guard, warnings, cache budget')
            return 0
        finally:
            if app is not None:
                app._cancel_raster_cache();app._cancel_raster_restore();app._cancel_raster_frame()
            root.destroy()


if __name__=='__main__':
    raise SystemExit(main())
