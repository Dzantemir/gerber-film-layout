#!/usr/bin/env python3
"""Real Tk regressions: zoom, scrollbars and changing the active raster film."""
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
import tkinter as tk
import diptrace_print as d

FIXTURE=Path(__file__).resolve().parent/'tests'/'fixtures'/'sample_gerber_set.zip'

def pump(root,seconds=.12):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        root.update(); time.sleep(.005)

def wait_scene(root,app):
    end=time.monotonic()+15
    while time.monotonic()<end:
        root.update()
        if app._raster_mode=='scene' and app._raster_scene_cache is not None:
            return
        time.sleep(.005)
    raise AssertionError(f'No scene: {getattr(app,"_raster_cache_error",None)}')

def mouse(app,x,y):
    return SimpleNamespace(x=x,y=y,state=0,widget=app.canvas)

def center(app,key,paired):
    poly=next(p for p,k,flag in app._preview_hit_regions if k==key and flag==paired)
    return sum(x for x,y in poly)/len(poly),sum(y for x,y in poly)/len(poly)

def overlay_texts(app):
    return [app.canvas.itemcget(i,'text') for i in app.canvas.find_withtag('active_selection')
            if app.canvas.type(i)=='text']

def main():
    if d.Image is None:
        print('GUI raster interaction test skipped: Pillow is required')
        return
    with tempfile.TemporaryDirectory(prefix='raster-interactions-') as home:
        os.environ['XDG_CONFIG_HOME']=home
        root=tk.Tk();root.geometry('1200x800');app=None
        try:
            app=d.PCBPrintApp(root);app.load_file(str(Path(sys.argv[1]) if len(sys.argv)>1 else FIXTURE));pump(root,.4)
            app.mirror_pair_var.set(True); app.grid_visible_var.set(True);app.redraw()
            wait_scene(root,app);pump(root,.2)
            assert app._raster_mode=='scene'
            initial_size=(app.canvas.winfo_width(),app.canvas.winfo_height())
            initial_cache=app._raster_scene_cache
            before_pdf=Path(home)/'before.pdf';app._write_active_sheet_pdf(before_pdf)
            original=app.redraw; redraws=[]
            def counted():
                redraws.append((app.zoom,app._raster_mode))
                return original()
            app.redraw=counted
            scroll_states=set()
            # Cross both scrollbar thresholds in both directions repeatedly.
            for factor in ([1.25]*4+[1/1.25]*4)*2:
                app._step_zoom(factor);pump(root,.08)
                assert app._raster_mode=='scene', (app.zoom,app._raster_mode)
                assert app._raster_scene_cache is initial_cache
                assert (app.canvas.winfo_width(),app.canvas.winfo_height())==initial_size
                assert app.canvas.find_withtag('raster_preview')
                assert all(app.canvas.itemcget(i,'state')=='hidden' for i in app.canvas.find_withtag('primitive'))
                hs,vs=app._preview_scrollbar_state
                assert bool(app.preview_hscroll.winfo_ismapped())==hs
                assert bool(app.preview_vscroll.winfo_ismapped())==vs
                scroll_states.add(app._preview_scrollbar_state)
            assert (False,False) in scroll_states and (True,True) in scroll_states, scroll_states
            app._step_zoom(1.7);pump(root,.1)
            # Selecting and moving at a non-default zoom stays in raster mode.
            key=app._active_key();x,y=center(app,key,True)
            app._drag_start(mouse(app,x,y));assert app._raster_mode=='layers'
            app._drag_motion(mouse(app,x+3,y+2));app._drag_end(mouse(app,x+3,y+2));pump(root,.1)
            assert app._raster_mode=='scene' and not redraws,redraws
            initial_cache=app._raster_scene_cache  # a move updates the cache
            # Set the original active again so that the later click really switches.
            x,y=center(app,key,False);app._drag_start(mouse(app,x,y));app._drag_end(mouse(app,x,y));pump(root,.1)
            initial_cache=app._raster_scene_cache
            app.fit_view();pump(root,.2)
            assert abs(app.zoom-1)<1e-9 and app.pan_x==0 and app.pan_y==0
            assert app._raster_mode=='scene' and app._raster_scene_cache is initial_cache
            assert not redraws,redraws
            # Clicking the non-active mirrored film must retain the existing
            # instance caches, update the selection, and start a raster drag.
            key=app._active_key();assert key
            x,y=center(app,key,True)
            app._drag_start(mouse(app,x,y))
            assert app._raster_mode=='layers',getattr(app,'_raster_install_error',None)
            assert app.active_mirror_copy_var.get() is True
            assert any('mirrored' in text for text in overlay_texts(app)),overlay_texts(app)
            assert not redraws,redraws
            app._drag_motion(mouse(app,x+20,y+10));pump(root,.08)
            app._drag_end(mouse(app,x+20,y+10));pump(root,.08)
            assert app._raster_mode=='scene'
            assert any('mirrored' in text for text in overlay_texts(app))
            assert not redraws,redraws
            # Switch back to original and also exercise a second real drag.
            x,y=center(app,key,False)
            app._drag_start(mouse(app,x,y))
            assert app._raster_mode=='layers'
            assert not app.active_mirror_copy_var.get()
            assert all('mirrored' not in text for text in overlay_texts(app))
            app._drag_motion(mouse(app,x-8,y+4));app._drag_end(mouse(app,x-8,y+4));pump(root,.08)
            assert app._raster_mode=='scene' and not redraws,redraws
            # Shift-drag rotation also keeps the selection following the film.
            x,y=center(app,key,False)
            event=mouse(app,x,y);event.state=1
            app._drag_start(event);assert app._raster_mode=='layers'
            app._drag_motion(mouse(app,x+20,y));pump(root,.08)
            assert app.canvas.find_withtag('active_selection')
            app._drag_end(mouse(app,x+20,y));pump(root,.08)
            assert app._raster_mode=='scene' and not redraws,redraws
            # The static grid still exists independently of the moving template.
            assert app.canvas.find_withtag('sheet_grid')
            assert app._raster_static_cache is not None
            after_pdf=Path(home)/'after.pdf';app._write_active_sheet_pdf(after_pdf)
            assert before_pdf.read_bytes()!=after_pdf.read_bytes()
            # Switching between two different layers is also selection-only;
            # no vector rebuild or cache capture is allowed on mouse-down.
            app.redraw=original
            app.mirror_pair_var.set(False)
            for k,v in app.vars.items(): v.set(k in {'gerber:copper_top','gerber:copper_bottom'})
            for k,v in app.print_vars.items(): v.set(k in {'gerber:copper_top','gerber:copper_bottom'})
            app._tile_signature=None;app._tile_geometry_signature=None;app.redraw();wait_scene(root,app)
            redraws.clear();app.redraw=counted
            other=next(k for k in ('gerber:copper_top','gerber:copper_bottom') if k!=app._active_key())
            x,y=center(app,other,False)
            app._drag_start(mouse(app,x,y))
            assert app._active_key()==other and app._raster_mode=='layers'
            assert any(app.doc.layer_labels[other] in text for text in overlay_texts(app))
            assert not redraws,redraws
            app._drag_end(mouse(app,x,y));pump(root,.08)
            assert app._raster_mode=='scene' and not redraws,redraws
            print('GUI raster interaction test OK: repeated zoom, scrollbars, fit, select and drag without full redraw')
        finally:
            if app is not None:
                app._cancel_raster_cache();app._cancel_raster_restore();app._cancel_raster_frame()
            root.destroy()

if __name__=='__main__':
    main()
