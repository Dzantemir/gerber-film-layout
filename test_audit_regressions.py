#!/usr/bin/env python3
"""Regression tests for the 1.4.57 project audit (no printer required)."""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
import xml.etree.ElementTree as ET

import diptrace_print as d
import gerber_x2
import windows_print


class AuditRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir=Path(self.tmp.name)
        self.key='gerber:copper_top'
        self.doc=d.BoardDoc('test','mm',(0.,0.,20.,16.),
            [d.Primitive(self.key,'line',[(2.,3.),(10.,3.)],width=.01)],
            {self.key:'Copper top'},{self.key:1})

    def test_g54_aperture_selection(self):
        gerber=(b'%FSLAX24Y24*%\n%MOMM*%\n%ADD10C,1.0*%\n'
                b'G54D10*\nX010000Y010000D03*\nM02*\n')
        old=gerber_x2.parse_gerber(gerber,'top.gtl')
        normal=gerber_x2.parse_gerber(gerber.replace(b'G54D10*',b'D10*'),'top.gtl')
        self.assertEqual(len(old.shapes),1)
        self.assertEqual(old.shapes,normal.shapes)
        self.assertFalse(old.warnings)

    def test_single_quadrant_warns(self):
        data=(b'%FSLAX24Y24*%%MOMM*%%ADD10C,0.1*%D10*G74*'
              b'X000000Y000000D02*G02X010000Y010000I010000J000000D01*M02*')
        result=gerber_x2.parse_gerber(data,'single.gtl')
        self.assertTrue(any('G74' in warning for warning in result.warnings))

    def test_cross_stroke_width_is_validated(self):
        # Endpoints fit but a thick registration line would cross the margin.
        args=dict(layout_bounds_override=self.doc.board_bounds,crosses_enabled=True,
                  cross_size=2,cross_offset=0,cross_width=20,margin=5,
                  layout_origin_shift=(86,0),mirror_bottom=False,paper='A4')
        for writer,extension in ((d.write_pdf,'pdf'),(d.write_svg,'svg')):
            with self.assertRaisesRegex(ValueError,'beyond the sheet margins'):
                writer(self.doc,str(self.dir/('cross.'+extension)),{self.key},**args)

    def test_circular_profile_bounds(self):
        g=(b'%FSLAX24Y24*%\n%MOMM*%\n%TF.FileFunction,Profile,NP*%\n'
           b'%ADD10C,2.0*%\nD10*\nX100000Y100000D03*\nX200000Y200000D03*\nM02*\n')
        result=d.parse_gerber_sources([('board.gko',g)],'circles.zip')
        self.assertEqual(result.board_bounds,(9.,9.,21.,21.))

    def test_pdf_preserves_thin_width_and_no_pillow_import(self):
        pdf=self.dir/'thin.pdf'
        d.write_pdf(self.doc,str(pdf),{self.key},cols=1,rows=1,mirror_bottom=False)
        stream=pdf.read_bytes().split(b'stream\n',1)[1].split(b'\nendstream',1)[0]
        width=float(re.search(rb'0 G ([0-9.]+) w',stream).group(1))
        self.assertAlmostEqual(width,.01*d.MM_TO_PT,places=4)
        result=subprocess.run([sys.executable,'-S','-c','import diptrace_print; assert diptrace_print.TkinterDnD is not None'],
                              cwd=Path(__file__).resolve().parent,capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_svg_grid_matches_pdf_physical_coordinates(self):
        pdf=self.dir/'grid.pdf'; svg=self.dir/'grid.svg'
        args=dict(cols=2,rows=2,gap=5,margin=5,paper='A4',landscape=False,
                  fit=False,mirror_alt=True,mirror_bottom=False)
        d.write_pdf(self.doc,str(pdf),{self.key},**args)
        d.write_svg(self.doc,str(svg),{self.key},**args)
        data=svg.read_text(encoding='utf8')
        self.assertIn('width="210.0000mm" height="297.0000mm"',data)
        root=ET.fromstring(data)
        paths=root.findall('{http://www.w3.org/2000/svg}path')
        self.assertEqual(len(paths),4)
        stream=pdf.read_bytes().split(b'stream\n',1)[1].split(b'\nendstream',1)[0]
        pdf_starts=[(float(x)/d.MM_TO_PT,297-float(y)/d.MM_TO_PT)
                    for x,y in re.findall(rb'([+-]?[\d.]+) ([+-]?[\d.]+) m\n',stream)]
        svg_starts=[]
        for path in paths:
            m=re.match(r'M ([+-]?[\d.]+),([+-]?[\d.]+)',path.get('d'))
            svg_starts.append(tuple(map(float,m.groups())))
        self.assertEqual(len(pdf_starts),4)
        for (x,y),(sx,sy) in zip(pdf_starts,svg_starts):
            self.assertAlmostEqual(x,sx,places=3)
            self.assertAlmostEqual(y,sy,places=3)
        # Alternative columns must reflect: original line runs right, next left.
        self.assertLess(float(paths[0].get('d').split(' L ')[0].split(',')[0][2:]),
                        float(paths[0].get('d').split(' L ')[1].split(',')[0]))
        self.assertGreater(float(paths[1].get('d').split(' L ')[0].split(',')[0][2:]),
                           float(paths[1].get('d').split(' L ')[1].split(',')[0]))

    def test_offpage_rejected_in_pdf_svg(self):
        transforms={self.key:d.LayerTransform(dx=500)}
        kwargs=dict(transforms=transforms,layout_bounds_override=self.doc.board_bounds,
                    paper='A4',mirror_bottom=False)
        for writer,ext in ((d.write_pdf,'pdf'),(d.write_svg,'svg')):
            output=self.dir/('out.'+ext)
            with self.assertRaisesRegex(ValueError,'beyond the sheet margins'):
                writer(self.doc,str(output),{self.key},**kwargs)
            self.assertFalse(output.exists())
        # Return inside the sheet: do not unexpectedly recenter the manual move.
        transforms[self.key]=d.LayerTransform(dx=10)
        d.write_pdf(self.doc,str(self.dir/'inside.pdf'),{self.key},**kwargs)
        self.assertEqual(transforms[self.key].dx,10)

    def test_grid_copy_pdf_svg_and_gdi_match(self):
        # Compare physically rendered coordinates, including per-copy rotation
        # and alternate-column mirroring, without using an actual printer.
        class DC:
            def __init__(self):self.lines=[];self.started=False
            def GetDeviceCaps(self,k):return {88:600,90:600,110:4961,111:7016,112:60,113:60}[k]
            def StartDoc(self,*a):self.started=True
            def StartPage(self):pass
            def EndPage(self):pass
            def EndDoc(self):pass
            def AbortDoc(self):pass
            def DeleteDC(self):pass
            def SelectObject(self,obj):return object()
            def MoveTo(self,*p):self.lines.append([p[0] if len(p)==1 else p])
            def LineTo(self,*p):self.lines[-1].append(p[0] if len(p)==1 else p)
            def Polygon(self,p):pass
            def Ellipse(self,*a):pass
        dc=DC();dm=NS(Fields=0,Orientation=1,PaperSize=9)
        wincon=NS(DM_ORIENTATION=1,DM_PAPERSIZE=2,DMORIENT_PORTRAIT=1,DMORIENT_LANDSCAPE=2,
            LOGPIXELSX=88,LOGPIXELSY=90,PHYSICALWIDTH=110,PHYSICALHEIGHT=111,
            PHYSICALOFFSETX=112,PHYSICALOFFSETY=113,PS_SOLID=0,BS_NULL=1,BS_SOLID=0)
        modules={'win32con':wincon,
            'win32print':NS(GetDefaultPrinter=lambda:'printer',OpenPrinter=lambda n:object(),
                GetPrinter=lambda *_:{'pDevMode':dm},ClosePrinter=lambda *_:None),
            'win32gui':NS(CreateDC=lambda *_:object(),DeleteDC=lambda *_:None),
            'win32ui':NS(CreateDCFromHandle=lambda *_:dc,CreatePen=lambda *_:object(),CreateBrush=lambda *_:object()),
            'win32api':NS(RGB=lambda *v:v)}
        grid={(self.key,0,1):d.LayerTransform(7,-4,90),
              (self.key,1,0):d.LayerTransform(-3,6,-30)}
        kw=dict(cols=2,rows=2,gap=5,margin=5,paper='A4',landscape=False,fit=False,
                mirror_alt=True,mirror_bottom=False,grid_transforms=grid)
        pdf=self.dir/'copies.pdf';svg=self.dir/'copies.svg'
        d.write_pdf(self.doc,str(pdf),{self.key},**kw)
        d.write_svg(self.doc,str(svg),{self.key},**kw)
        stream=pdf.read_bytes().split(b'stream\n',1)[1].split(b'\nendstream',1)[0]
        starts=[(float(x)/d.MM_TO_PT,297-float(y)/d.MM_TO_PT)
                for x,y in re.findall(rb'([+-]?[\d.]+) ([+-]?[\d.]+) m\n',stream)]
        svgpaths=ET.fromstring(svg.read_text()).findall('{http://www.w3.org/2000/svg}path')
        self.assertEqual(len(starts),4)
        for start,path in zip(starts,svgpaths):
            match=re.match(r'M ([+-]?[\d.]+),([+-]?[\d.]+)',path.get('d'))
            for a,b in zip(start,map(float,match.groups())):self.assertAlmostEqual(a,b,places=3)
        gdi_args=dict(kw,negative_mask=False,transforms={},frame_enabled=False,frame_width=.25,
                      frame_offset=1,crosses_enabled=False,cross_size=2.5,cross_offset=2,cross_width=.1,
                      mirror_pair_enabled=False,printer_name='printer')
        with patch.dict(sys.modules,modules):
            windows_print.print_sheet_gdi(self.doc,{self.key},**gdi_args)
            self.assertEqual(len(dc.lines),4)
            for start,line in zip(starts,dc.lines):
                x,y=line[0]
                actual=((x+60)*25.4/600,(y+60)*25.4/600)
                for a,b in zip(start,actual):self.assertAlmostEqual(a,b,delta=.03)
            dc.started=False
            grid[(self.key,0,1)]=d.LayerTransform(500,0,0)
            with self.assertRaisesRegex(ValueError,'beyond the sheet margins'):
                windows_print.print_sheet_gdi(self.doc,{self.key},**gdi_args)
            self.assertFalse(dc.started)

    def test_grid_placement_validation_checks_single_cell(self):
        moved={(self.key,0,0):d.LayerTransform(500,0,0)}
        with self.assertRaisesRegex(ValueError,'beyond the sheet margins'):
            d.validate_output_placement(self.doc,{self.key},{},False,False,False,.25,
                False,2,2,1,False,1,1,5,5,210,297,1,95,138.5,20,20,
                grid_transforms=moved)

    def test_grid_copy_bottom_alternate_reflection_and_rotation(self):
        key='gerber:copper_bottom'
        doc=d.BoardDoc('bottom','mm',(0,0,20,16),
            [d.Primitive(key,'line',[(2,3),(10,3)],width=.1)],{key:'Bottom'},{key:1})
        grid={(key,0,1):d.LayerTransform(7,-4,90)}
        pdf=self.dir/'bottom.pdf';svg=self.dir/'bottom.svg'
        kw=dict(cols=2,rows=1,gap=5,margin=5,paper='A4',fit=False,
                mirror_alt=True,mirror_bottom=True,grid_transforms=grid)
        d.write_pdf(doc,str(pdf),{key},**kw);d.write_svg(doc,str(svg),{key},**kw)
        stream=pdf.read_bytes().split(b'stream\n',1)[1].split(b'\nendstream',1)[0]
        points=[(float(x)/d.MM_TO_PT,float(y)/d.MM_TO_PT) for x,y in
                re.findall(rb'([+-]?[\d.]+) ([+-]?[\d.]+) m\n',stream)]
        # Grid origin is computed from the unmodified board bounds. For the
        # second cell, bottom+alternate cancel, then (2,3) rotates 90° about
        # (10,8) to (15,0), then moves by (+7,-4).
        _,_,scale,x0,y0,bw,bh=d.grid_geometry(doc,2,1,5,5,'A4',False,False,doc.board_bounds)
        expected=(x0+(bw+5)*scale+22*scale,y0-4*scale)
        self.assertAlmostEqual(points[1][0],expected[0],places=3)
        self.assertAlmostEqual(points[1][1],expected[1],places=3)
        paths=ET.fromstring(svg.read_text()).findall('{http://www.w3.org/2000/svg}path')
        match=re.match(r'M ([+-]?[\d.]+),([+-]?[\d.]+)',paths[1].get('d'))
        a,b=map(float,match.groups())
        self.assertAlmostEqual(a,expected[0],places=3)
        self.assertAlmostEqual(b,297-expected[1],places=3)

    def test_virtual_template_bounds_in_mocked_windows_gdi(self):
        key='template:copied'
        doc=d.BoardDoc('sheet','mm',(0,0,210,297),
            [d.Primitive(key,'line',[(90,140),(110,140)],width=.1)],
            {key:'copy'},{key:1},[], 'Virtual sheet',{key},{key:(90,140,110,156)})
        class DC:
            def __init__(self): self.polygons=[]; self.started=False
            def GetDeviceCaps(self,k): return {88:300,90:300,110:2480,111:3508,112:35,113:35}[k]
            def StartDoc(self,*a): self.started=True
            def StartPage(self): pass
            def EndPage(self): pass
            def EndDoc(self): pass
            def AbortDoc(self): pass
            def DeleteDC(self): pass
            def SelectObject(self,obj): return object()
            def Polygon(self,p): self.polygons.append(p[:])
            def MoveTo(self,*a): pass
            def LineTo(self,*a): pass
            def Ellipse(self,*a): pass
        dc=DC(); dm=NS(Fields=0,Orientation=1,PaperSize=9)
        wincon=NS(DM_ORIENTATION=1,DM_PAPERSIZE=2,DMORIENT_PORTRAIT=1,DMORIENT_LANDSCAPE=2,
            LOGPIXELSX=88,LOGPIXELSY=90,PHYSICALWIDTH=110,PHYSICALHEIGHT=111,
            PHYSICALOFFSETX=112,PHYSICALOFFSETY=113,PS_SOLID=0,BS_NULL=1,BS_SOLID=0)
        modules={'win32con':wincon,
            'win32print':NS(GetDefaultPrinter=lambda:'printer',OpenPrinter=lambda n:object(),
                             GetPrinter=lambda *_:{'pDevMode':dm},ClosePrinter=lambda *_:None),
            'win32gui':NS(CreateDC=lambda *_:object(),DeleteDC=lambda *_:None),
            'win32ui':NS(CreateDCFromHandle=lambda *_:dc,CreatePen=lambda *_:object(),CreateBrush=lambda *_:object()),
            'win32api':NS(RGB=lambda *v:v)}
        args=dict(cols=1,rows=1,gap=5,margin=5,paper='A4',landscape=False,fit=False,
            mirror_alt=False,mirror_bottom=False,negative_mask=True,transforms={},
            frame_enabled=True,frame_width=.25,frame_offset=1,crosses_enabled=True,
            cross_size=2.5,cross_offset=2,cross_width=.1,mirror_pair_enabled=False,printer_name='printer')
        with patch.dict(sys.modules,modules):
            windows_print.print_sheet_gdi(doc,{key},**args)
            polygon=dc.polygons[0]
            width=(max(x for x,y in polygon)-min(x for x,y in polygon))*25.4/300
            height=(max(y for x,y in polygon)-min(y for x,y in polygon))*25.4/300
            self.assertAlmostEqual(width,20,delta=.1)
            self.assertAlmostEqual(height,16,delta=.1)
            dc.started=False
            args['transforms']={key:d.LayerTransform(dx=500)}
            args['layout_bounds_override']=doc.layer_bounds[key]
            with self.assertRaisesRegex(ValueError,'beyond the sheet margins'):
                windows_print.print_sheet_gdi(doc,{key},**args)
            self.assertFalse(dc.started)


if __name__=='__main__':
    unittest.main(verbosity=2)
