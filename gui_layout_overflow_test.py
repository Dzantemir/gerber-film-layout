#!/usr/bin/env python3
"""Regression for stable film positions and off-screen raster preservation."""
import os,sys,tempfile,time,tkinter as tk
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import diptrace_print as d
FIXTURE=Path(__file__).resolve().parent/'tests'/'fixtures'/'sample_gerber_set.zip'

def pump(root,t=.08):
    end=time.monotonic()+t
    while time.monotonic()<end: root.update();time.sleep(.004)

def wait(root,app):
    end=time.monotonic()+20
    while time.monotonic()<end:
        root.update()
        if app._raster_mode=='scene' and app._raster_scene_cache is not None:return
        time.sleep(.004)
    raise AssertionError(f'Raster did not settle: {getattr(app,"_raster_cache_error",None)}')

def location(app,key):
    poly=next(p for p,k,paired in app._preview_hit_regions if k==key and not paired)
    view=app._view_geometry
    x=sum(x for x,y in poly)/len(poly);y=sum(y for x,y in poly)/len(poly)
    return ((x-view['page_x'])/view['pxmm'],(y-view['page_y'])/view['pxmm'])

def drag(app,x,y,dx,dy):
    def event(x,y): return SimpleNamespace(x=x,y=y,state=0,widget=app.canvas)
    app._drag_start(event(x,y));assert app._raster_mode=='layers',app._raster_mode
    app._drag_motion(event(x+dx,y+dy));app._drag_end(event(x+dx,y+dy))
    assert app._raster_mode=='scene',app._raster_mode

def crop(app,key):
    img=app._raster_instance_cache[f'instance::{key}::0']
    box=img.getbbox();assert box
    return img.crop(box)

def visible_opaque(image):
    return sum(image.getchannel('A').histogram()[1:])

def main():
    if d.Image is None:
        print('GUI layout/overflow test skipped: Pillow is required')
        return
    with tempfile.TemporaryDirectory(prefix='layout-overflow-') as home:
        os.environ['XDG_CONFIG_HOME']=home
        root=tk.Tk();root.geometry('1200x800');app=None
        try:
            app=d.PCBPrintApp(root);app.load_file(str(Path(sys.argv[1]) if len(sys.argv)>1 else FIXTURE));pump(root,.3)
            top='gerber:copper_top';bottom='gerber:copper_bottom'
            app.mirror_pair_var.set(False);app.frame_var.set(False);app.crosses_var.set(False)
            app.negative_var.set(False);app.frame_width_var.set('10');app.frame_offset_var.set('0')
            for k,v in app.vars.items():v.set(k in {top,bottom})
            for k,v in app.print_vars.items():v.set(k in {top,bottom})
            app._tile_signature=None;app._tile_geometry_signature=None;app.tile_offsets={};app._tile_slots={}
            app.redraw();wait(root,app)
            # Place each film by hand, then toggle frame, marks and negative.
            app.layer_transforms[top]=d.LayerTransform(4,-6)
            app.layer_transforms[bottom]=d.LayerTransform(-8,9)
            app.redraw();wait(root,app)
            before={k:location(app,k) for k in (top,bottom)}
            # With frame and marks off/on, the artwork coordinates in PDF
            # must also stay fixed; annotations are appended after the artwork.
            if len(sys.argv)==1:
                pdf0=Path(home)/'no-frame.pdf';app._write_active_sheet_pdf(pdf0)
                stream0=pdf0.read_bytes().split(b'stream\n',1)[1].split(b'\nendstream',1)[0]
            for var,val in ((app.frame_var,True),(app.crosses_var,True),(app.negative_var,True),
                            (app.frame_var,False),(app.crosses_var,False),(app.negative_var,False)):
                var.set(val);app.redraw();wait(root,app)
                after={k:location(app,k) for k in before}
                for k in before:
                    assert abs(before[k][0]-after[k][0])<1e-6 and abs(before[k][1]-after[k][1])<1e-6,(k,before,after,var,val)
                if len(sys.argv)==1 and var is app.frame_var and val:
                    pdf1=Path(home)/'frame.pdf';app._write_active_sheet_pdf(pdf1)
                    stream1=pdf1.read_bytes().split(b'stream\n',1)[1].split(b'\nendstream',1)[0]
                    assert stream1.startswith(stream0.rstrip()+b'\n'), 'Frame setting shifted PDF artwork'
            # Compare the full raster of a framed film before and after moving
            # it well beyond the viewport, rebuilding, and bringing it back.
            for k,v in app.vars.items():v.set(k==top)
            for k,v in app.print_vars.items():v.set(k==top)
            app.frame_var.set(True);app.crosses_var.set(False);app.negative_var.set(False)
            app._tile_signature=None;app.redraw();wait(root,app)
            baseline=crop(app,top);baseline_count=visible_opaque(baseline)
            poly=next(p for p,k,paired in app._preview_hit_regions if k==top and not paired)
            x=sum(q[0] for q in poly)/4;y=sum(q[1] for q in poly)/4
            # Move most of the film off the top of the canvas, let go, and
            # then rebuild via the same settings path as a checkbox toggle.
            delta=-int(y+(max(q[1] for q in poly)-y)*0.65)
            drag(app,x,y,0,delta);pump(root,.1)
            outside=crop(app,top)
            assert visible_opaque(outside)==baseline_count,('clipped on release',baseline.size,outside.size)
            app.crosses_var.set(True);app.redraw();wait(root,app)
            off_with_marks=crop(app,top)
            # Move it back using its still-visible lower part.
            poly=next(p for p,k,paired in app._preview_hit_regions if k==top and not paired)
            x=sum(q[0] for q in poly)/4
            y=max(1,min(app.canvas.winfo_height()-1,max(q[1] for q in poly)-4))
            assert 0<=y<app.canvas.winfo_height(),('no clickable piece',poly)
            drag(app,x,y,0,-delta);pump(root,.1)
            back_with_marks=crop(app,top)
            assert visible_opaque(off_with_marks)==visible_opaque(back_with_marks),('clipped after settings change',off_with_marks.size,back_with_marks.size)
            app.crosses_var.set(False);app.redraw();wait(root,app)
            final=crop(app,top); count=visible_opaque(final)
            assert abs(count-baseline_count)<=max(20,baseline_count*.03),(baseline_count,count,baseline.size,final.size)
            assert abs(final.height-baseline.height)<=4 and abs(final.width-baseline.width)<=4,(baseline.size,final.size)
            # Exercise all viewport edges. At each release, source bitmap
            # content must remain intact, even outside the Canvas itself.
            for edge in ('left','right','bottom'):
                poly=next(p for p,k,paired in app._preview_hit_regions if k==top and not paired)
                x=sum(q[0] for q in poly)/4;y=sum(q[1] for q in poly)/4
                left=min(q[0] for q in poly);right=max(q[0] for q in poly)
                top_edge=min(q[1] for q in poly);bottom_edge=max(q[1] for q in poly)
                dx=dy=0
                if edge=='left':dx=-int(x+(right-x)*.6)
                if edge=='right':dx=int(app.canvas.winfo_width()-x+(x-left)*.6)
                if edge=='bottom':dy=int(app.canvas.winfo_height()-y+(y-top_edge)*.6)
                img0=crop(app,top);n=visible_opaque(img0)
                drag(app,x,y,dx,dy)
                assert visible_opaque(crop(app,top))==n,(edge,'out')
                poly=next(p for p,k,paired in app._preview_hit_regions if k==top and not paired)
                left=min(q[0] for q in poly);right=max(q[0] for q in poly)
                top_edge=min(q[1] for q in poly);bottom_edge=max(q[1] for q in poly)
                x=(max(0,left)+min(app.canvas.winfo_width()-1,right))/2
                y=(max(0,top_edge)+min(app.canvas.winfo_height()-1,bottom_edge))/2
                drag(app,x,y,-dx,-dy)
                assert visible_opaque(crop(app,top))==n,(edge,'back')
            # A quality rebuild at zoomed-in view must retain the complete
            # sheet; zooming back out should not reveal a truncated page.
            app._step_zoom(2.0);pump(root,.2)
            app.raster_quality_var.set('2×');app._raster_quality_changed()
            end=time.monotonic()+20
            while time.monotonic()<end:
                root.update();time.sleep(.004)
                if app._raster_mode=='scene' and app._raster_scene_cache_scale==2 and not app._raster_quality_refresh_pending:break
            else:raise AssertionError('Quality refresh failed')
            app.fit_view();pump(root,.2)
            view=app._view_geometry;img=app._raster_rendered_image
            for sx,sy in ((.05,.05),(.95,.05),(.05,.95),(.95,.95)):
                x=int(view['page_x']+view['pw']*view['pxmm']*sx)
                y=int(view['page_y']+view['ph']*view['pxmm']*sy)
                pixel=img.getpixel((x,y))
                assert pixel[3]>0,(sx,sy,pixel)
            # Repeated 2x2 copies keep their individual centres when a
            # frame or marks change, rather than spreading/recentering.
            app.fit_view();app.mirror_pair_var.set(False);app.frame_var.set(False);app.crosses_var.set(False)
            app.cols_var.set('2');app.rows_var.set('2');app.doc._repeat_layout_bounds={}
            app._tile_geometry_signature=None;app.redraw();wait(root,app)
            def repeated_centres():
                v=app._view_geometry
                regions=app._preview_hit_regions[::2 if app.frame_var.get() else 1]
                return [((sum(x for x,y in poly)/4-v['page_x'])/v['pxmm'],
                         (sum(y for x,y in poly)/4-v['page_y'])/v['pxmm'])
                        for poly,key,paired in regions if key==top and not paired]
            centers0=repeated_centres();assert len(centers0)==4,centers0
            saved=app._collect_board_settings()
            assert any(r['key']==top and r['cols']==2 and r['rows']==2 for r in saved['repeat_layout_bounds'])
            for var,val in ((app.frame_var,True),(app.crosses_var,True),(app.frame_var,False),(app.crosses_var,False)):
                var.set(val);app.redraw();wait(root,app)
                centers1=repeated_centres()
                assert len(centers1)==4 and all(abs(a-c)<1e-6 and abs(b-e)<1e-6
                    for (a,b),(c,e) in zip(centers0,centers1)),(centers0,centers1)
            app.frame_var.set(True);app.redraw();wait(root,app)
            assert 'may overlap' in app.status_var.get(),app.status_var.get()
            centers_before_save=repeated_centres()
            assert app.save_board_settings(silent=True)
            app.doc._repeat_layout_bounds={}
            assert app._load_board_settings();wait(root,app)
            restored=repeated_centres()
            assert len(restored)==4 and all(abs(a-c)<1e-6 and abs(b-e)<1e-6
                for (a,b),(c,e) in zip(centers_before_save,restored)),(centers_before_save,restored)
            page=app._active_sheet_page
            app.add_empty_sheet();pump(root,.1)
            app._activate_sheet_page(page);pump(root,.1);wait(root,app)
            switched=repeated_centres()
            assert len(switched)==4 and all(abs(a-c)<1e-6 and abs(b-e)<1e-6
                for (a,b),(c,e) in zip(centers_before_save,switched)),(centers_before_save,switched)
            app.auto_arrange_layers();wait(root,app)
            assert not app._repeat_overlap_warning
            # At the RAM limit, moving beyond the raster extent falls back to
            # intact vectors rather than keeping a clipped bitmap.
            app.cols_var.set('1');app.rows_var.set('1');app.frame_var.set(False);app.redraw();wait(root,app)
            poly=next(p for p,k,paired in app._preview_hit_regions if k==top and not paired)
            x=sum(q[0] for q in poly)/4;y=sum(q[1] for q in poly)/4
            event=lambda x,y:SimpleNamespace(x=x,y=y,state=0,widget=app.canvas)
            with patch.object(d,'RASTER_CACHE_LIMIT_BYTES',1):
                app._drag_start(event(x,y));assert app._raster_mode=='layers'
                app._drag_motion(event(x,-100));app._drag_end(event(x,-100));pump(root,.4)
                assert app._raster_mode is None
                assert 'vector preview' in app.status_var.get(),app.status_var.get()
                assert any(app.canvas.itemcget(i,'state')!='hidden' for i in app.canvas.find_withtag('primitive'))
            print('GUI layout/overflow OK: stable templates and repeats, PDF, all edges, quality and memory fallback')
        finally:
            if app:
                app._cancel_raster_cache();app._cancel_raster_restore();app._cancel_raster_frame()
            root.destroy()
if __name__=='__main__':main()
