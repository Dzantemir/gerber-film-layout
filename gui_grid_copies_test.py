#!/usr/bin/env python3
"""Test independently editing repeated grid copies, including vector output."""
import os,re,sys,tempfile,time,tkinter as tk, xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import diptrace_print as d
FIXTURE=Path(__file__).resolve().parent/'tests'/'fixtures'/'sample_gerber_set.zip'

def pump(root,t=.1):
    until=time.monotonic()+t
    while time.monotonic()<until:root.update();time.sleep(.005)

def wait(root,app):
    until=time.monotonic()+20
    while time.monotonic()<until:
        root.update();time.sleep(.004)
        if app._raster_mode=='scene' and app._raster_scene_cache is not None:return
    raise AssertionError(f'No raster scene: {getattr(app,"_raster_cache_error",None)}')

def center(app,cell):
    for (poly,key,paired),tile in zip(app._preview_hit_regions,app._preview_hit_cells):
        if key=='gerber:copper_top' and not paired and tile==cell:
            return (sum(p[0] for p in poly)/4,sum(p[1] for p in poly)/4)
    raise AssertionError(('missing cell',cell))

def event(app,x,y,state=0):return SimpleNamespace(x=x,y=y,state=state,widget=app.canvas)

def main():
    if d.Image is None:
        print('GUI grid copies skipped: Pillow is required');return
    with tempfile.TemporaryDirectory(prefix='grid-copies-') as home:
        os.environ['XDG_CONFIG_HOME']=home
        root=tk.Tk();root.geometry('1200x800');app=None
        try:
            app=d.PCBPrintApp(root);app.load_file(str(Path(sys.argv[1]) if len(sys.argv)>1 else FIXTURE));pump(root,.3)
            if len(sys.argv)>1: app.paper_var.set('A3')
            key='gerber:copper_top'
            for k,v in app.vars.items():v.set(k==key)
            for k,v in app.print_vars.items():v.set(k==key)
            if os.environ.get('GRID_TEST_MANUAL_MIRROR'):app.mirrored_layers.add(key)
            app.mirror_pair_var.set(False);app.frame_var.set(False);app.crosses_var.set(False)
            app.negative_var.set(False);app.grid_snap_var.set(False)
            app.cols_var.set('2');app.rows_var.set('2');app.redraw();wait(root,app)
            # Unchecked keeps the original grouped behaviour.
            assert not app._independent_grid_active()
            app.independent_copies_var.set(True);app._grid_copy_mode_changed();wait(root,app)
            assert app._independent_grid_active()
            assert len(app._raster_instance_cache)==4
            assert len(app.canvas.find_withtag('active_selection'))==4 # two lines, badge and text for one copy
            initial={cell:center(app,cell) for cell in ((0,0),(0,1),(1,0),(1,1))}
            redraw=app.redraw;redraws=[]
            def record(): redraws.append(1);return redraw()
            app.redraw=record
            x,y=initial[(0,1)];app._drag_start(event(app,x,y))
            assert app._raster_mode=='layers' and app.doc._active_grid_copy==(0,1)
            app._drag_motion(event(app,x+20,y+10));app._drag_end(event(app,x+20,y+10));pump(root)
            assert app._raster_mode=='scene' and not redraws,redraws
            for cell,old in initial.items():
                new=center(app,cell)
                expected=(old[0]+20,old[1]+10) if cell==(0,1) else old
                assert max(abs(a-b) for a,b in zip(new,expected))<1e-6,(cell,new,expected)
            moved=center(app,(0,1));tr=app.doc._grid_copy_transforms[(key,0,1)]
            assert abs(tr.dx-20/app.preview_scale_mm)<1e-8
            assert abs(tr.dy+10/app.preview_scale_mm)<1e-8
            # Shift-drag and 90 degree control affect only the selected copy.
            app._drag_start(event(app,*moved,state=1));app._drag_motion(event(app,moved[0]+20,moved[1],state=1));app._drag_end(event(app,moved[0]+20,moved[1],state=1));pump(root)
            assert abs(app.doc._grid_copy_transforms[(key,0,1)].angle_deg-10)<1e-6
            assert not redraws
            app.rotate_active_90(1);pump(root)
            assert abs(app.doc._grid_copy_transforms[(key,0,1)].angle_deg-100)<1e-6
            assert all(center(app,c)==initial[c] for c in ((0,0),(1,0),(1,1)))
            # Applying numeric values and resetting are copy-specific.
            app.move_x_var.set('7');app.move_y_var.set('-6');app.angle_var.set('30');app.apply_transform();pump(root)
            tr=app._manual_transform(key,False,(0,1))
            assert (tr.dx,tr.dy,tr.angle_deg)==(7,-6,30)
            assert all(center(app,c)==initial[c] for c in ((0,0),(1,0),(1,1)))
            # The live rotated/moved hit polygon must agree with an exact
            # rebuilt preview, not merely with the vector output.
            live=[list(poly) for (poly,k,pair),c in zip(app._preview_hit_regions,app._preview_hit_cells) if c==(0,1)][0]
            app.redraw=redraw;app.redraw();wait(root,app);app.redraw=record
            fresh=[list(poly) for (poly,k,pair),c in zip(app._preview_hit_regions,app._preview_hit_cells) if c==(0,1)][0]
            for old,new in zip(live,fresh):assert max(abs(a-b) for a,b in zip(old,new))<1e-5,(live,fresh)
            app.reset_transform();pump(root)
            assert (key,0,1) not in app.doc._grid_copy_transforms
            assert max(abs(a-b) for a,b in zip(center(app,(0,1)),initial[(0,1)]))<1e-6
            # Move the last copy to an asymmetric printable location for
            # coordinate checks and persistence.
            x,y=center(app,(1,1));app._drag_start(event(app,x,y));app._drag_motion(event(app,x+18,y-12));app._drag_end(event(app,x+18,y-12));pump(root)
            app.rotate_active_90(1);pump(root)
            assert app.doc._active_grid_copy==(1,1)
            assert not redraws
            app.redraw=redraw
            before={cell:center(app,cell) for cell in initial}
            app.mirror_alt_var.set(True)
            app.redraw();wait(root,app)
            for cell in before:
                assert max(abs(a-b) for a,b in zip(before[cell],center(app,cell)))<1e-5,(cell,before[cell],center(app,cell))
            pdf=Path(home)/'copies.pdf';svg=Path(home)/'copies.svg'
            app._write_active_sheet_pdf(pdf)
            with patch.object(d.filedialog,'asksaveasfilename',return_value=str(svg)),patch.object(d.messagebox,'showinfo'),patch.object(d.messagebox,'showerror') as errors:
                app.export_svg();assert not errors.called,errors.call_args
            # Separate-layer PDF export must not discard per-copy changes.
            export_dir=Path(home)/'individual';export_dir.mkdir()
            with patch.object(d.filedialog,'askdirectory',return_value=str(export_dir)), \
                 patch.object(d.messagebox,'showinfo'),patch.object(d.messagebox,'showerror') as errors:
                app.export_all_layers();assert not errors.called,errors.call_args
            individual=list(export_dir.glob('*.pdf'));assert len(individual)==1
            assert individual[0].read_bytes()==pdf.read_bytes()
            # For the small fixture, all path starts in PDF and SVG correspond.
            if len(sys.argv)==1:
                stream=pdf.read_bytes().split(b'stream\n',1)[1].split(b'\nendstream',1)[0]
                pdf_pts=[(float(x)/d.MM_TO_PT,297-float(y)/d.MM_TO_PT) for x,y in re.findall(rb'([+-]?[\d.]+) ([+-]?[\d.]+) m\n',stream)]
                paths=ET.fromstring(svg.read_text()).findall('{http://www.w3.org/2000/svg}path')
                svg_pts=[]
                for path in paths:
                    match=re.match(r'M ([+-]?[\d.]+),([+-]?[\d.]+)',path.get('d'))
                    svg_pts.append(tuple(map(float,match.groups())))
                assert len(pdf_pts)==len(svg_pts)==8,(len(pdf_pts),len(svg_pts))
                for a,b in zip(pdf_pts,svg_pts):assert max(abs(x-y) for x,y in zip(a,b))<.001,(a,b)
                # Compare vector output against the actual transformed hit
                # polygons in the preview, independently for every copy.
                p=next(p for p in app.doc.primitives if p.key==key)
                assert p.kind=='line'
                minx,miny,maxx,maxy=d.layer_board_bounds(app.doc,key)
                u=(p.pts[0][0]-minx)/(maxx-minx);v=(p.pts[0][1]-miny)/(maxy-miny)
                view=app._view_geometry
                for i,cell in enumerate(((0,0),(0,1),(1,0),(1,1))):
                    poly=next(poly for (poly,k,pair),c in zip(app._preview_hit_regions,app._preview_hit_cells) if k==key and not pair and c==cell)
                    x=poly[0][0]+u*(poly[1][0]-poly[0][0])+v*(poly[3][0]-poly[0][0])
                    y=poly[0][1]+u*(poly[1][1]-poly[0][1])+v*(poly[3][1]-poly[0][1])
                    screen_mm=((x-view['page_x'])/view['pxmm'],(y-view['page_y'])/view['pxmm'])
                    assert max(abs(a-b) for a,b in zip(screen_mm,pdf_pts[2*i]))<.001,(cell,screen_mm,pdf_pts[2*i])
            # Copying an individually edited alternating-mirror cell must
            # carry its effective orientation and rotation to the clipboard.
            assert app.copy_active_template()
            assert app._template_clipboard['mirrored'] is True
            assert abs(app._template_clipboard['transform'].angle_deg-90)<1e-8
            assert not app.cut_active_template()
            assert key in app.doc.layer_labels
            saved=dict(app.doc._grid_copy_transforms)
            assert app.save_board_settings(silent=True)
            app.doc._grid_copy_transforms={};assert app._load_board_settings();wait(root,app)
            assert app.doc._grid_copy_transforms==saved
            assert app.independent_copies_var.get() and app.doc._active_grid_copy==(1,1)
            original_page=app._active_sheet_page
            app.add_empty_sheet();pump(root,.1)
            assert app.paste_template();pump(root,.1)
            pasted=next(k for k in app.doc.layer_labels if k.startswith('template:'))
            assert pasted in app.mirrored_layers
            assert abs(app.layer_transforms[pasted].angle_deg-90)<1e-8
            app._activate_sheet_page(original_page);pump(root,.1);wait(root,app)
            assert app.doc._grid_copy_transforms==saved and app.independent_copies_var.get()
            # Shrink and grow the grid: hidden cells retain their saved moves,
            # while an active cell removed from view returns to the first copy.
            app.cols_var.set('1');app.redraw();wait(root,app)
            assert app._active_grid_cell()==(0,0) and app.doc._grid_copy_transforms==saved
            app.cols_var.set('2');app.redraw();wait(root,app)
            assert app.doc._grid_copy_transforms==saved
            # Disabling the mode retains individual adjustments; dragging the
            # grid as a whole should shift every copy equally.
            app.independent_copies_var.set(False);app._grid_copy_mode_changed();wait(root,app)
            before={cell:center(app,cell) for cell in initial}
            x,y=before[(0,0)];app._drag_start(event(app,x,y));app._drag_motion(event(app,x+10,y+5));app._drag_end(event(app,x+10,y+5));pump(root)
            for cell in before:
                now=center(app,cell);assert abs(now[0]-before[cell][0]-10)<1e-6 and abs(now[1]-before[cell][1]-5)<1e-6,(cell,before[cell],now)
            assert app.doc._grid_copy_transforms==saved
            # Low memory falls back to vector drawing, but selection and
            # independent movement must still target just one grid copy.
            with patch.object(d,'RASTER_CACHE_LIMIT_BYTES',1):
                app.independent_copies_var.set(True);app._grid_copy_mode_changed();pump(root,.5)
                assert app._raster_mode is None and 'vector preview' in app.status_var.get()
                a=center(app,(0,0));b=center(app,(0,1))
                app._drag_start(event(app,*b));app._drag_motion(event(app,b[0]+10,b[1]+5));app._drag_end(event(app,b[0]+10,b[1]+5));pump(root,.4)
                assert max(abs(i-j) for i,j in zip(center(app,(0,0)),a))<1e-6
                moved=center(app,(0,1));assert abs(moved[0]-b[0]-10)<1e-6 and abs(moved[1]-b[1]-5)<1e-6
            app.redraw();wait(root,app)
            # Out-of-sheet per-copy transform must stop output before file creation.
            app.doc._grid_copy_transforms[(key,1,1)]=d.LayerTransform(dx=500)
            bad=Path(home)/'bad.pdf'
            try:app._write_active_sheet_pdf(bad)
            except ValueError as ex:assert 'beyond the sheet margins' in str(ex)
            else:raise AssertionError('Out-of-sheet copy was accepted')
            assert not bad.exists()
            print('GUI grid copies OK: independent move/rotation/fields, PDF/SVG, persistence, grouped mode, clipping')
        finally:
            if app:
                app._cancel_raster_cache();app._cancel_raster_restore();app._cancel_raster_frame()
            root.destroy()
if __name__=='__main__':main()
