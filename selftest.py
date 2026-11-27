from pathlib import Path
import tempfile, math, zipfile
import diptrace_print
import gerber_x2

base = Path(__file__).resolve().parent

# DipTrace XML import has intentionally been removed; keep this explicit.
assert not hasattr(diptrace_print, "parse_dipxml")

# Small synthetic Gerber X2 fixture; it contains no user board design.
gerber_zip = base / "tests" / "fixtures" / "sample_gerber_set.zip"
if gerber_zip.exists():
    gdoc = diptrace_print.parse_gerber_zip(str(gerber_zip))
    assert abs(gdoc.width - 32.0) < 0.001, gdoc.width
    assert abs(gdoc.height - 28.0) < 0.001, gdoc.height
    assert gdoc.layer_counts.get("gerber:copper_top") == 2
    assert gdoc.layer_counts.get("gerber:copper_bottom") == 1
    assert gdoc.layer_counts.get("gerber:profile") == 4
    assert gdoc.layer_counts.get("gerber:drill_pth") == 1
    assert gdoc.layer_counts.get("gerber:drill_npth") is None
    assert diptrace_print.mirror_partner("gerber:copper_top", gdoc.layer_labels) == "gerber:copper_bottom"
    assert {"gerber:copper_top", "gerber:profile"}.issubset(gdoc.default_on)
    assert "gerber:drill_pth" not in gdoc.default_on  # drilling remains opt-in and separate

    # Drop parsing accepts Tcl-quoted paths, ZIP projects, file sets, and project folders.
    if diptrace_print.tk is not None:
        class _DropRoot:
            def __init__(self): self.tk=diptrace_print.tk.Tcl()
        _drop_app=object.__new__(diptrace_print.PCBPrintApp)
        _drop_app.root=_DropRoot()
        _dropped=[]
        _drop_app.load_file=lambda value:_dropped.append(value)
        _drop_data=str(gerber_zip)
        assert _drop_app._on_drop_files(type("E",(),{"data":_drop_data})())==diptrace_print.DND_COPY
        assert _dropped[-1]==str(gerber_zip)
        with tempfile.TemporaryDirectory() as _drop_tmp:
            _drop_dir=Path(_drop_tmp)/"project with spaces"
            _drop_dir.mkdir()
            (_drop_dir/"top.gbr").write_text("dummy",encoding="ascii")
            (_drop_dir/"bottom.gbr").write_text("dummy",encoding="ascii")
            (_drop_dir/"notes.md").write_text("not a layer",encoding="ascii")
            _drop_data="{"+str(_drop_dir)+"}"
            _drop_app._on_drop_files(type("E",(),{"data":_drop_data})())
            assert _dropped[-1]==[str(_drop_dir/"bottom.gbr"),str(_drop_dir/"top.gbr")]
            _drop_data="{"+str(_drop_dir/"top.gbr")+"} {"+str(_drop_dir/"bottom.gbr")+"}"
            _drop_app._on_drop_files(type("E",(),{"data":_drop_data})())
            assert _dropped[-1]==[str(_drop_dir/"top.gbr"),str(_drop_dir/"bottom.gbr")]

    # Mirrored tiles must keep a full requested gap outside very thick frames,
    # and changing frame parameters must trigger a fresh automatic layout.
    from types import SimpleNamespace as _NS
    _layout_app=object.__new__(diptrace_print.PCBPrintApp)
    _layout_app.doc=gdoc
    _layout_app.mirror_pair_var=_NS(get=lambda:True)
    _layout_app.mirror_bottom_var=_NS(get=lambda:True)
    _layout_app.negative_var=_NS(get=lambda:False)
    _layout_app.frame_var=_NS(get=lambda:True)
    _layout_app.crosses_var=_NS(get=lambda:True)
    _layout_app.layer_transforms={"gerber:copper_top":diptrace_print.LayerTransform()}
    _layout_app.tile_offsets={}
    _layout_app._tile_slots={}
    _layout_app._tile_slot_cols=1
    _layout_app._tile_slot_rows=1
    _layout_app._tile_layout_version=2
    _layout_app._tile_slot_origin=(0.0,0.0)
    _layout_app._tile_signature=None
    _layout_app._tile_geometry_signature=None
    _layout_app.mirror_transforms={}
    _layout_app._layout_bounds=None
    _photo=[20.0,1.0,2.5,2.0,0.1]
    _layout_app._photo_settings=lambda:tuple(_photo)
    _layout_app._prepare_tile_layout({"gerber:copper_top"},"A4",False,5.0,5.0)
    _offsets=list(_layout_app.tile_offsets.values())
    _wide_pitch=math.dist(*_offsets)
    _frame_edge=_photo[1]+_photo[0]
    _cross_edge=_photo[3]+_frame_edge+_photo[2]/2+_photo[4]/2
    _expected_pitch=max(gdoc.width,gdoc.height)+2*max(_frame_edge,_cross_edge)+5.0
    assert abs(_wide_pitch-_expected_pitch)<1e-6, _wide_pitch
    _wide_signature=_layout_app._tile_geometry_signature
    _photo[0]=0.25
    _layout_app._prepare_tile_layout({"gerber:copper_top"},"A4",False,5.0,5.0)
    assert _layout_app._tile_geometry_signature!=_wide_signature
    assert math.dist(*_layout_app.tile_offsets.values())<_wide_pitch
    # The subsequent layer is assigned an adjacent open cell, not a remote append slot.
    _old={k:v for k,v in _layout_app.tile_offsets.items()}
    _layout_app._prepare_tile_layout({"gerber:copper_top","gerber:copper_bottom"},"A4",False,5.0,5.0)
    assert all(_layout_app.tile_offsets[k]==v for k,v in _old.items())
    _bottom=_layout_app.tile_offsets[("gerber:copper_bottom",False)]
    assert math.dist(_old[("gerber:copper_top",False)],_bottom)<=_wide_pitch+1e-6

    # Enabling another Gerber layer must not repack or displace already placed films.
    _existing_offsets={k:v for k,v in _layout_app.tile_offsets.items()}
    _layout_app._prepare_tile_layout({"gerber:copper_top","gerber:copper_bottom"},"A4",False,5.0,5.0)
    assert all(_layout_app.tile_offsets[k]==v for k,v in _existing_offsets.items())
    assert ("gerber:copper_bottom",False) in _layout_app.tile_offsets

    # Preview scrollbars map fractions and step scrolling back to sheet pan offsets.
    _scroll_probe=object.__new__(diptrace_print.PCBPrintApp)
    _scroll_probe._view_geometry={"pw":300.0,"ph":225.0,"base_pxmm":4.0,"pxmm":4.0,
                                  "page_x":-300.0,"page_y":-150.0,
                                  "canvas_w":600.0,"canvas_h":450.0}
    _scroll_probe.zoom=1.0
    _scroll_probe.pan_x=0.0; _scroll_probe.pan_y=0.0
    _scroll_redraw=[]
    _scroll_probe.redraw=lambda:_scroll_redraw.append(True)
    assert _scroll_probe._preview_scroll("x","moveto","0.0")=="break"
    assert abs(_scroll_probe.pan_x-300.0)<1e-6
    _scroll_probe._view_geometry["page_x"]=0.0
    assert _scroll_probe._preview_scroll("x","scroll","1","units")=="break"
    assert abs(_scroll_probe.pan_x-258.0)<1e-6
    assert len(_scroll_redraw)==2
    _scroll_probe._view_geometry={"pw":300.0,"ph":225.0,"base_pxmm":4.0,
                                  "page_x":-300.0,"page_y":-225.0,
                                  "canvas_w":600.0,"canvas_h":450.0}
    _scroll_probe.zoom=1.0; _scroll_probe.pan_x=1000.0; _scroll_probe.pan_y=-1000.0
    _scroll_probe._clamp_view_pan()
    assert abs(_scroll_probe.pan_x-300.0)<1e-6 and abs(_scroll_probe.pan_y+225.0)<1e-6
    class _ScrollBarProbe:
        def __init__(self): self.visible=False; self.range=(0.0,1.0)
        def grid(self): self.visible=True
        def grid_remove(self): self.visible=False
        def set(self,a,b): self.range=(float(a),float(b))
    _scroll_probe.preview_hscroll=_ScrollBarProbe()
    _scroll_probe.preview_vscroll=_ScrollBarProbe()
    _scroll_probe._preview_scrollbar_state=(False,False)
    _scroll_probe._view_geometry={"pw":300.0,"ph":225.0,"pxmm":4.0,
                                  "page_x":-300.0,"page_y":-225.0,
                                  "canvas_w":600.0,"canvas_h":450.0}
    _scroll_probe._update_preview_scrollbars()
    assert _scroll_probe.preview_hscroll.visible and _scroll_probe.preview_vscroll.visible
    assert _scroll_probe.preview_hscroll.range==(0.25,0.75)
    _scroll_probe._view_geometry.update(pw=100.0,ph=100.0,page_x=100.0,page_y=100.0)
    _scroll_probe._update_preview_scrollbars()
    assert not _scroll_probe.preview_hscroll.visible and not _scroll_probe.preview_vscroll.visible
    class _SidebarCanvasProbe:
        def __init__(self,visible_range): self.visible_range=visible_range; self.height=600; self.scrolled=[]
        def winfo_height(self): return self.height
        def yview(self): return self.visible_range
        def yview_scroll(self,*args): self.scrolled.append(args)
    _sidebar_probe=object.__new__(diptrace_print.PCBPrintApp)
    _fixed_sidebar=_SidebarCanvasProbe((0.0,1.0))
    assert _sidebar_probe._scroll_sidebar_canvas(_fixed_sidebar,type("E",(),{"delta":-120,"num":0})())=="break"
    assert _fixed_sidebar.scrolled==[]
    _long_sidebar=_SidebarCanvasProbe((0.0,0.65))
    assert _sidebar_probe._scroll_sidebar_canvas(_long_sidebar,type("E",(),{"delta":-120,"num":0})())=="break"
    assert _long_sidebar.scrolled==[(2,"units")]

    # Plain legacy RS-274X without X2 attributes is accepted and layer role is inferred.
    _legacy=bytes([10]).join((
        b"G04 Legacy RS-274X sample*",b"%FSLAX24Y24*%",b"%MOMM*%",
        b"%ADD10C,0.2*%",b"D10*",b"X000000Y000000D02*",
        b"X320000Y000000D01*",b"X320000Y280000D01*",
        b"X000000Y280000D01*",b"X000000Y000000D01*",b"M02*"))
    _legacy_layer=gerber_x2.parse_gerber(_legacy,"TopCopper.gbr")
    assert _legacy_layer.key=="gerber:copper_top" and len(_legacy_layer.shapes)>=4
    with tempfile.TemporaryDirectory() as _legacy_dir:
        _legacy_zip=Path(_legacy_dir)/"legacy_rs274x.zip"
        with zipfile.ZipFile(_legacy_zip,"w",zipfile.ZIP_DEFLATED) as _zf:
            _zf.writestr("TopCopper.gbr",_legacy)
        _legacy_doc=diptrace_print.parse_gerber_zip(str(_legacy_zip))
        assert abs(_legacy_doc.width-32.2)<0.001
        assert _legacy_doc.layer_labels.get("gerber:copper_top"," ").startswith("Copper — Top")

    inner_key, inner_label, inner_role = gerber_x2._layer_identity("Copper,L3,Inr", "inner.gbr")
    assert inner_key == "gerber:copper_l3" and "L3" in inner_label and inner_role == "copper"

    # Negative inversion is generic: each layer gets its own positive/negative polarity.
    top_dark = next(p for p in gdoc.primitives if p.key == "gerber:copper_top" and p.polarity == "dark")
    legend_dark = next(p for p in gdoc.primitives if p.key == "gerber:legend_top" and p.polarity == "dark")
    pth_clear = next(p for p in gdoc.primitives if p.key == "gerber:drill_pth")
    assert diptrace_print.primitive_is_white(top_dark, True) is True
    assert diptrace_print.primitive_is_white(legend_dark, True) is True
    assert diptrace_print.primitive_is_white(pth_clear, True) is True
    assert diptrace_print.primitive_is_white(pth_clear, False) is False  # drill map is visible on its own film

    # Layout frame is a separate outline outside the board, with no interior fill.
    base_bounds = diptrace_print.compute_layout_bounds(gdoc, {"gerber:copper_top"})
    try:
        diptrace_print.grid_geometry(gdoc,1,1,0,5,"A4",False,False,(-100,-100,400,400))
    except ValueError:
        pass
    else:
        raise AssertionError("Print geometry must still reject an oversized 1:1 layout")
    _preview_geometry=diptrace_print.grid_geometry(
        gdoc,1,1,0,5,"A4",False,False,(-100,-100,400,400),allow_overflow=True)
    assert _preview_geometry[2]==1.0  # preview remains 1:1 and can show overflow
    framed_bounds = diptrace_print.compute_layout_bounds(
        gdoc, {"gerber:copper_top"}, frame_enabled=True,
        frame_width=0.25, frame_offset=1.0)
    assert framed_bounds[0] < base_bounds[0] - 1.0
    assert framed_bounds[1] < base_bounds[1] - 1.0
    assert framed_bounds[2] > base_bounds[2] + 1.0
    assert framed_bounds[3] > base_bounds[3] + 1.0
    _moved_bounds=diptrace_print.compute_layout_bounds(
        gdoc,{"gerber:copper_top"},{"gerber:copper_top":diptrace_print.LayerTransform(dx=1000)})
    assert _moved_bounds[0]>base_bounds[0]+900
    assert diptrace_print._bounds_visible_on_canvas(_moved_bounds,-950,50,1,100,100)
    assert not diptrace_print._bounds_visible_on_canvas(base_bounds,-950,50,1,100,100)

    # Separate layer PDF exports have their own page/image and never combine copper + legend.
    _td = Path(tempfile.mkdtemp())
    tmp_pdf = _td / "one_layer.pdf"
    scale = diptrace_print.write_pdf(
        gdoc, str(tmp_pdf), {"gerber:copper_top"}, cols=1, rows=1, gap=0,
        margin=5, paper="A4", landscape=False, fit=False,
        mirror_alt=False, mirror_bottom=True, negative_mask=True,
        frame_enabled=True, frame_width=0.25, frame_offset=1.0,
        crosses_enabled=True, cross_size=2.5, cross_offset=2.0,
        cross_width=0.10)
    assert abs(scale - 1.0) < 1e-9
    pdf_bytes = tmp_pdf.read_bytes()
    assert b"0 g" in pdf_bytes and b"1 G" in pdf_bytes and b"0 G" in pdf_bytes
    # The PDF content contains a stroked closing path for the frame; it does not fill it.
    assert b"h\nS" in pdf_bytes
    assert tmp_pdf.stat().st_size > 1000
    tmp_pdf.unlink(missing_ok=True)

    # Multiple FileFunction layers are placed side-by-side on one physical sheet.
    multi = {"gerber:copper_top", "gerber:copper_bottom", "gerber:mask_top"}
    multi_offsets = {
        "gerber:copper_top": (-45.0, 32.0),
        "gerber:copper_bottom": (0.0, -32.0),
        "gerber:mask_top": (45.0, 32.0),
    }
    multi_transforms = {k: diptrace_print.LayerTransform(dx=x, dy=y)
                        for k, (x, y) in multi_offsets.items()}
    multi_bounds = diptrace_print.compute_layout_bounds(gdoc, multi, multi_transforms)
    multi_pdf = _td / "three_layers_one_sheet.pdf"
    multi_scale = diptrace_print.write_pdf(
        gdoc, str(multi_pdf), multi, cols=1, rows=1, gap=5, margin=5,
        paper="A4", landscape=False, fit=False, mirror_alt=False,
        mirror_bottom=True, transforms=multi_transforms,
        layout_bounds_override=multi_bounds)
    multi_bytes = multi_pdf.read_bytes()
    assert abs(multi_scale - 1.0) < 1e-9
    assert multi_bytes.count(b" m\n") >= 5
    # A negative multi-layer sheet gets a distinct black field for every tile.
    multi_neg = _td / "three_layers_negative.pdf"
    diptrace_print.write_pdf(
        gdoc, str(multi_neg), multi, cols=1, rows=1, gap=5, margin=5,
        paper="A4", landscape=False, fit=False, mirror_alt=False,
        mirror_bottom=True, negative_mask=True, transforms=multi_transforms,
        layout_bounds_override=multi_bounds)
    assert multi_neg.read_bytes().count(b"0 g\n") >= 3
    multi_svg = _td / "three_layers.svg"
    diptrace_print.write_svg(gdoc, str(multi_svg), multi,
        transforms=multi_transforms, layout_bounds_override=multi_bounds)
    assert multi_svg.read_text(encoding="utf-8").count("<path ") >= 3

    # Mirrored pair: two separate copies per selected film, each with its own negative field.
    pair_key = "gerber:copper_top"
    pair_offsets = {(pair_key, False): (-20.0, 0.0), (pair_key, True): (20.0, 0.0)}
    pair_transforms = {k: diptrace_print.LayerTransform(dx=x, dy=y)
                       for k, (x, y) in pair_offsets.items()}
    pair_bounds = diptrace_print.compute_layout_bounds(
        gdoc, {pair_key}, pair_transforms, negative_mask=True,
        frame_enabled=True, frame_width=0.25, crosses_enabled=True,
        mirror_pair=True)
    pair_pdf = _td / "mirrored_pair.pdf"
    diptrace_print.write_pdf(
        gdoc, str(pair_pdf), {pair_key}, cols=1, rows=1, margin=5,
        paper="A4", negative_mask=True, transforms=pair_transforms,
        frame_enabled=True, frame_width=0.25, crosses_enabled=True,
        layout_bounds_override=pair_bounds, mirror_pair_enabled=True)
    assert pair_pdf.read_bytes().count(b"0 g\n") == 2
    a = diptrace_print.transform_xy(4.0, 5.0, gdoc, pair_key, pair_transforms,
                                    mirror_bottom=False, mirror_pair=False)
    b = diptrace_print.transform_xy(4.0, 5.0, gdoc, pair_key, pair_transforms,
                                    mirror_bottom=False, mirror_pair=True)
    assert a != b and abs((a[0] + b[0]) / 2 - (gdoc.board_bounds[0] + gdoc.board_bounds[2]) / 2) < 1e-9

    # SVG frame must use fill=none and the selected output contains only one FileFunction.
    photo_svg = _td / "one_layer.svg"
    diptrace_print.write_svg(
        gdoc, str(photo_svg), {"gerber:legend_top"}, mirror_bottom=True,
        negative_mask=True, frame_enabled=True, frame_width=0.25,
        frame_offset=1.0, crosses_enabled=True, cross_size=2.5,
        cross_offset=2.0, cross_width=0.10)
    svg_text = photo_svg.read_text(encoding="utf-8")
    assert 'fill="none" stroke="black"' in svg_text
    assert 'viewBox="0 0 ' in svg_text
    assert 'fill="black" stroke="none"' in svg_text  # negative background separate from border
    photo_svg.unlink(missing_ok=True)

    # When Profile itself is selected, the real profile is retained and the
    # optional registration frame is added as a separate unfilled path.
    profile_svg = _td / "profile_with_frame.svg"
    diptrace_print.write_svg(
        gdoc, str(profile_svg), {"gerber:profile"}, mirror_bottom=True,
        negative_mask=False, frame_enabled=True, frame_width=0.25,
        frame_offset=1.0, crosses_enabled=False)
    profile_text = profile_svg.read_text(encoding="utf-8")
    assert profile_text.count("<path ") >= gdoc.layer_counts["gerber:profile"] + 1
    assert 'fill="none" stroke="black"' in profile_text
    profile_svg.unlink(missing_ok=True)

    # Paired layer group transforms remain synchronized in geometry calculations.
    selected = {"gerber:copper_top"}
    transforms = {k: diptrace_print.LayerTransform() for k in gdoc.layer_labels}
    group = diptrace_print.LayerTransform(dx=1.25, dy=-0.75, angle_deg=90.0)
    for key in ("gerber:copper_top", "gerber:copper_bottom"):
        transforms[key] = group
    top_point = diptrace_print.transform_xy(4, 5, gdoc, "gerber:copper_top", transforms, True, False)
    bottom_point = diptrace_print.transform_xy(4, 5, gdoc, "gerber:copper_bottom", transforms, True, False)
    assert top_point != bottom_point

    # Preview transform closure must match the canonical transform order and invert it.
    for _key in ("gerber:copper_top", "gerber:copper_bottom", "gerber:profile"):
        for _bottom in (False, True):
            for _alt in (False, True):
                for _paired in (False, True):
                    _tr=diptrace_print.LayerTransform(2.25,-1.75,37.0)
                    _fast=diptrace_print._make_preview_transform(
                        gdoc,_key,_tr,_bottom,_alt,_paired)
                    for _point in ((0.0,0.0),(4.0,5.0),(gdoc.width,gdoc.height)):
                        _expected=diptrace_print.transform_xy(
                            *_point,gdoc,_key,{(_key,_paired):_tr},_bottom,_alt,_paired)
                        _actual=_fast(*_point)
                        assert math.dist(_expected,_actual)<1e-9, (_key,_expected,_actual)
                        assert math.dist(_point,_fast.inverse(*_actual))<1e-9
    _circle=diptrace_print.Primitive("drill","circle",[(4.0,5.0),(1.5,0.0)],
                                     width=0.2,hole_d=4.0,fill=True)
    assert _circle.bounds==(1.9,2.9,6.1,7.1)
    _stroke=diptrace_print.Primitive("copper","line",[(0.0,2.0),(4.0,2.0)],width=0.4)
    assert _stroke.bounds==(-0.2,1.8,4.2,2.2)
    _index=diptrace_print._index_preview_primitives(gdoc)
    assert sum(map(len,_index.values()))==len(gdoc.primitives)
    assert all(p.key==_layer for _layer,_items in _index.items() for _i,p in _items)

# ---- Regression tests for parser fixes (synthetic Gerber / Excellon) ----
import gerber_x2 as gx

def _g(text, name="t.gbr"):
    return gx.parse_gerber(text.encode(), name)

# 1. inch units: apertures must be scaled too (0.1 in circle = 2.54 mm)
L = _g("%FSLAX24Y24*%\n%MOIN*%\n%TF.FileFunction,Copper,L1,Top*%\n%ADD10C,0.1*%\nD10*\nX10000Y10000D03*\nM02*\n")
assert abs(L.shapes[0].pts[1][0] - 1.27) < 1e-6 and abs(L.shapes[0].pts[0][0] - 25.4) < 1e-6, L.shapes[0]

# 2. macro with variables, off-origin circle, not terminated by '0*%'
L = _g("%FSLAX24Y24*%\n%MOMM*%\n%AMPAD*1,1,$1x2,$2,0*21,1,$1,$1,0,0,45*%\n%ADD11PAD,0.5X1.0*%\nD11*\nX100000Y0D03*\nM02*\n")
circ = next(sh for sh in L.shapes if sh.kind == "circle")
assert abs(circ.pts[0][0] - 11.0) < 1e-6 and abs(circ.pts[1][0] - 0.5) < 1e-6, circ.pts

# 3. open arc in Profile must not be closed by a chord
doc = gx.parse_gerber("%FSLAX24Y24*%\n%MOMM*%\n%TF.FileFunction,Profile,NP*%\n%ADD10C,0.1*%\nD10*\nG75*\nX0Y0D02*\nG03*\nX10000Y10000I0J10000D01*\nM02*\n".encode(), "p.gbr")
assert len(doc.shapes) == 1 and len(doc.shapes[0].pts) > 10
d_arc = diptrace_print.BoardDoc("x", "mm", (0, 0, 2, 2), [diptrace_print.Primitive("gerber:profile", "line", doc.shapes[0].pts, 0.1)],
                              {"gerber:profile": "p"}, {"gerber:profile": 1})
_p = Path(tempfile.mkdtemp()) / "arc.pdf"
diptrace_print.write_pdf(d_arc, str(_p), {"gerber:profile"}, fit=True)
assert b"\nh\n" not in _p.read_bytes().split(b"stream")[1]

# 4. step-and-repeat expands to copies
L = _g("%FSLAX24Y24*%\n%MOMM*%\n%ADD10C,0.5*%\nD10*\n%SRX3Y2I5.0J4.0*%\nX0Y0D03*\n%SR*%\nM02*\n")
assert len(L.shapes) == 6, len(L.shapes)

# 5. NPTH file names must not be classified as PTH
assert "NPTH" in gx._infer_function("board-NPTH.drl") and "NPTH" in gx._infer_function("non_plated.gbr")

# 6. Excellon: TZ (leading zeros omitted) and LZ, plus modal Y
E = gx.parse_excellon(b"M48\nMETRIC,TZ\nT1C0.8\n%\nT1\nX10000Y20000\nX30000\nM30\n", "a.drl")
assert abs(E.shapes[0].pts[0][0] - 10.0) < 1e-6 and abs(E.shapes[1].pts[0][1] - 20.0) < 1e-6, [s.pts for s in E.shapes]
E = gx.parse_excellon(b"M48\nMETRIC,LZ\nT1C0.8\n%\nT1\nX010Y020\nM30\n", "a.drl")
assert abs(E.shapes[0].pts[0][0] - 10.0) < 1e-6, E.shapes[0].pts

print("Regression tests OK")

print("SELFTEST OK")
if gerber_zip.exists():
    print(f"Gerber X2: {gdoc.width:.3f} x {gdoc.height:.3f} mm; {len(gdoc.primitives)} objects; {len(gdoc.layer_labels)} layers")
    print("Photomask: multi-layer sheet, mirrored duplicate pairs, separate negative fields, frame and registration marks")

# ---- Per-board settings persistence without constructing a GUI ----
import json
from types import SimpleNamespace

class _TestVar:
    def __init__(self, value=None): self.value=value
    def get(self): return self.value
    def set(self, value): self.value=value

_settings_app = object.__new__(diptrace_print.PCBPrintApp)
_settings_app.doc = SimpleNamespace(layer_labels={"gerber:copper_top":"Copper — Top"})
_settings_app.settings_key = "fixture-board-path"
_settings_app.vars = {"gerber:copper_top":_TestVar(True)}
_settings_app._layer_display_to_key = {"Copper — Top":"gerber:copper_top"}
_settings_app.active_layer_var = _TestVar("Copper — Top")
_settings_app.printer_names = ["Test Printer"]
_settings_app.printer_var = _TestVar("Test Printer")
_settings_app.layer_transforms = {"gerber:copper_top":diptrace_print.LayerTransform(2.5,-1.0,90)}
_settings_app.mirror_transforms = {"gerber:copper_top":diptrace_print.LayerTransform(14.0,2.0,45)}
_settings_app.active_mirror_copy_var = _TestVar(True)
_settings_app.status_var = _TestVar("")
_settings_app.gerber_mode = True
_settings_app.tile_offsets = {("gerber:copper_top",False):(-12.0,0.0),
                              ("gerber:copper_top",True):(12.0,0.0)}
_settings_app._tile_slots = {("gerber:copper_top",False):0,
                             ("gerber:copper_top",True):1}
_settings_app._tile_slot_cols = 2
_settings_app._tile_slot_origin = (0.0,0.0)
_settings_app._tile_signature = None
_settings_app._layout_bounds = None
_settings_app.root=SimpleNamespace(after_cancel=lambda *_:None)
for _name,_value in {
    "paper_var":"A3", "orient_var":"Landscape", "cols_var":"3", "rows_var":"2",
    "gap_var":"4", "margin_var":"6", "fit_var":False, "mirror_alt_var":False,
    "mirror_bottom_var":True, "mirror_pair_var":True, "printer_var":"Test Printer", "negative_var":True,
    "frame_var":True, "frame_width_var":"0.3", "frame_offset_var":"1.2",
    "crosses_var":True, "cross_size_var":"3", "cross_offset_var":"2.5",
    "cross_width_var":"0.1", "sync_pair_var":True, "drag_group_var":False,
    "grid_visible_var":False, "grid_spacing_var":"5", "grid_snap_var":False,
    "show_layer_tooltip_var":True, "show_zoom_controls_var":True, "raster_preview_var":True,
    "move_x_var":"", "move_y_var":"", "angle_var":"",
}.items(): setattr(_settings_app,_name,_TestVar(_value))
_settings_path=Path(tempfile.mkdtemp())/"PCB_Print"/"settings.json"
_settings_app._settings_store_path=lambda:_settings_path
assert _settings_app.save_board_settings(silent=True)
_saved=json.loads(_settings_path.read_text(encoding="utf-8"))
assert _saved["boards"]["fixture-board-path"]["schema_version"]==5
assert _saved["boards"]["fixture-board-path"]["tile_offsets"]["gerber:copper_top::0"]==[-12.0,0.0]
assert _saved["boards"]["fixture-board-path"]["paper"]=="A3"
assert _saved["boards"]["fixture-board-path"]["printer_name"]=="Test Printer"
assert _saved["boards"]["fixture-board-path"]["transforms"]["gerber:copper_top"]["angle"]==90
assert _saved["boards"]["fixture-board-path"]["mirror_transforms"]["gerber:copper_top"]["angle"]==45
assert _saved["boards"]["fixture-board-path"]["active_mirror_copy"] is True
# Older saved preferences may have coupled the two board sides by default.
_saved["boards"]["fixture-board-path"]["schema_version"]=1
_saved["boards"]["fixture-board-path"]["sync_pair"]=True
_settings_path.write_text(json.dumps(_saved),encoding="utf-8")
_settings_app.paper_var.set("A4")
_settings_app.printer_var.set("")
_settings_app.vars["gerber:copper_top"].set(False)
_settings_app.mirror_transforms={}
_settings_app.active_mirror_copy_var.set(False)
assert _settings_app._load_board_settings()
assert _settings_app.paper_var.get()=="A3" and _settings_app.vars["gerber:copper_top"].get() is True
assert _settings_app.printer_var.get()=="Test Printer"
assert _settings_app.move_x_var.get()=="14.000" and _settings_app.angle_var.get()=="45.000"
assert _settings_app.mirror_transforms["gerber:copper_top"].dy==2.0
assert _settings_app.active_mirror_copy_var.get() is True
assert _settings_app.tile_offsets[("gerber:copper_top",False)]==(-12.0,0.0)
assert _settings_app._tile_slots[("gerber:copper_top",True)]==1
assert _settings_app.sync_pair_var.get() is False  # independent Top/Bottom by default after migration
# App-wide defaults are stored beside board profiles; tooltip preference persists immediately.
_settings_app.paper_var.set("A5")
_settings_app.show_layer_tooltip_var.set(False)
_settings_app._layer_tooltip_setting_changed()
_ui_defaults=json.loads(_settings_path.read_text(encoding="utf-8"))["defaults"]
assert _ui_defaults["show_layer_tooltip"] is False and _ui_defaults["raster_preview"] is True
assert _settings_app._save_app_defaults()
_settings_app.paper_var.set("A4")
_settings_app.show_layer_tooltip_var.set(True)
_settings_app.show_zoom_controls_var.set(False)
_settings_app.raster_preview_var.set(False)
assert _settings_app._load_app_defaults()
assert _settings_app.paper_var.get()=="A5"
assert _settings_app.show_layer_tooltip_var.get() is False
assert _settings_app.show_zoom_controls_var.get() is True
assert _settings_app.raster_preview_var.get() is True
assert "defaults" in json.loads(_settings_path.read_text(encoding="utf-8"))
from unittest.mock import patch as _patch
with _patch.object(diptrace_print,"messagebox",SimpleNamespace(askyesno=lambda *_:True)):
    assert _settings_app._reset_app_defaults()
_reset_store=json.loads(_settings_path.read_text(encoding="utf-8"))
assert "defaults" not in _reset_store and "fixture-board-path" in _reset_store["boards"]
assert _settings_app.paper_var.get()=="A4"
assert _settings_app.show_layer_tooltip_var.get() is True
print("Per-board and app-default settings persistence/reset OK")

# Shift + left-drag rotates a hovered layer directly on the preview sheet.
_drag_app=object.__new__(diptrace_print.PCBPrintApp)
_drag_app.doc=SimpleNamespace(layer_labels={"gerber:copper_top":"Copper — Top"})
_drag_app._layer_display_to_key={"Copper — Top":"gerber:copper_top"}
_drag_app.active_layer_var=_TestVar("Copper — Top")
_drag_app.layer_transforms={"gerber:copper_top":diptrace_print.LayerTransform()}
_drag_app.mirror_transforms={}
_drag_app.active_mirror_copy_var=_TestVar(False)
_drag_app.drag_group_var=_TestVar(False)
_drag_app.sync_pair_var=_TestVar(False)
_drag_app.preview_scale_mm=2.0
_drag_app._layout_bounds=None
_drag_app._tile_signature=None
_drag_app._pending_redraw=None
_drag_app.root=SimpleNamespace(after=lambda *_:"timer",after_cancel=lambda *_:None)
_drag_app.grid_visible_var=_TestVar(False)
_drag_app.grid_snap_var=_TestVar(False)
_drag_app.measure_mode_var=_TestVar(False)
_drag_app._preview_hit_regions=[
    ([(80,80),(160,80),(160,160),(80,160)],"gerber:copper_top",False),
    ([(180,80),(260,80),(260,160),(180,160)],"gerber:copper_top",True),
    ([(70,70),(170,70),(170,170),(70,170)],"gerber:copper_top",False),  # frame grip region
]
_drag_app._active_layer_changed=lambda:None
_drag_redraws=[0]; _canvas_moves=[]
_drag_app.redraw=lambda:_drag_redraws.__setitem__(0,_drag_redraws[0]+1)
_drag_app.canvas=SimpleNamespace(find_withtag=lambda _tag:(1,),
    gettags=lambda _item:("primitive","layer::gerber:copper_top"),configure=lambda **_kw:None,
    move=lambda *args:_canvas_moves.append(args))
_drag_app._drag_start(SimpleNamespace(x=100,y=100,state=0x0001))
_drag_app._drag_motion(SimpleNamespace(x=140,y=100))
_drag_app._drag_end(SimpleNamespace(x=140,y=100))
assert abs(_drag_app.layer_transforms["gerber:copper_top"].angle_deg-20.0)<1e-9
_drag_app._drag_start(SimpleNamespace(x=100,y=100,state=0))
_drag_app._drag_motion(SimpleNamespace(x=110,y=90))
_drag_app._drag_end(SimpleNamespace(x=110,y=90))
_dragged=_drag_app.layer_transforms["gerber:copper_top"]
assert abs(_dragged.dx-5.0)<1e-9 and abs(_dragged.dy-5.0)<1e-9
assert _drag_redraws[0]==0 and _canvas_moves  # motion reuses canvas vectors, no full redraw
_drag_app.grid_visible_var.set(True); _drag_app.grid_snap_var.set(True)
_drag_app.grid_spacing_var=_TestVar("10")
_drag_app._view_geometry={"page_x":0.0,"page_y":0.0,"pxmm":2.0,"ph":300.0,"pw":210.0}
_before_snap=_drag_app.layer_transforms["gerber:copper_top"].dx
_drag_app._drag_start(SimpleNamespace(x=100,y=100,state=0))
_drag_app._drag_motion(SimpleNamespace(x=130,y=100))
_drag_app._drag_end(SimpleNamespace(x=130,y=100))
assert abs(_drag_app.layer_transforms["gerber:copper_top"].dx-(_before_snap+20.0))<1e-9
_drag_app.layer_transforms["gerber:copper_top"]=_dragged
_drag_app.grid_visible_var.set(False); _drag_app.grid_snap_var.set(False)
_drag_app._drag_start(SimpleNamespace(x=300,y=200,state=0))
assert _drag_app._drag_state is None  # outside board/frame is not a grab target
_drag_app._drag_start(SimpleNamespace(x=200,y=100,state=0))
assert _drag_app._drag_state is not None  # the mirrored copy has its own grab region
_drag_app._drag_motion(SimpleNamespace(x=210,y=100))
_drag_app._drag_end(SimpleNamespace(x=210,y=100))
assert abs(_drag_app.layer_transforms["gerber:copper_top"].dx-5.0)<1e-9
assert abs(_drag_app.mirror_transforms["gerber:copper_top"].dx-10.0)<1e-9
_drag_app._drag_start(SimpleNamespace(x=200,y=100,state=0x0001))
_drag_app._drag_motion(SimpleNamespace(x=240,y=100))
_drag_app._drag_end(SimpleNamespace(x=240,y=100))
assert abs(_drag_app.layer_transforms["gerber:copper_top"].angle_deg-20.0)<1e-9
assert abs(_drag_app.mirror_transforms["gerber:copper_top"].angle_deg-0.0)<1e-9
assert _drag_app._hit_test_preview_layer(100,120)==("gerber:copper_top",False)  # blank board interior
assert _drag_app._hit_test_preview_layer(75,120)==("gerber:copper_top",False)  # frame region
assert _drag_app._hit_test_preview_layer(300,200) is None  # outside board/frame
_drag_app.status_var=_TestVar("")
_drag_app._tile_signature=None
_drag_app.active_mirror_copy_var.set(False)
_drag_app.rotate_active_90(1)
assert abs(_drag_app.layer_transforms["gerber:copper_top"].angle_deg-110.0)<1e-9
_drag_app.active_mirror_copy_var.set(True)
_drag_app.rotate_active_90(-1)
assert abs(_drag_app.mirror_transforms["gerber:copper_top"].angle_deg-90.0)<1e-9
_drag_app.mirror_pair_var=_TestVar(True)
_drag_app.tile_offsets={("gerber:copper_top",False):(-10.0,0.0),
                        ("gerber:copper_top",True):(10.0,0.0)}
_pair_effective=_drag_app._effective_transforms({"gerber:copper_top"})
assert _pair_effective[("gerber:copper_top",False)].angle_deg==110.0
assert _pair_effective[("gerber:copper_top",True)].angle_deg==90.0
assert _pair_effective[("gerber:copper_top",False)].dx!=_pair_effective[("gerber:copper_top",True)].dx
print("Independent original/mirror dragging, frame grab, and rotations OK")

# Temporary raster proxy can reproduce basic Canvas geometry with transparency and tags.
if diptrace_print.Image is not None:
    class _RasterCanvasProbe:
        def find_all(self): return (1,2,3,4)
        def winfo_width(self): return 24
        def winfo_height(self): return 20
        def type(self,item): return {1:"line",2:"rectangle",3:"polygon",4:"line"}[item]
        def coords(self,item):
            return {1:(1,2,20,2),2:(4,4,9,9),3:(12,5,18,5,18,11,12,11),
                    4:(13,5,21,5,21,13,13,13,13,5)}[item]
        def gettags(self,item):
            return {1:("primitive",),2:("frame",),3:("primitive","instance::k::0"),
                    4:("frame",)}[item]
        def itemconfigure(self,item):
            def opt(value): return ("","","","",value)
            return {"fill":opt({1:"#ff0000",2:"",3:"#0000ff",4:"#000000"}[item]),
                    "outline":opt({1:"",2:"#00ff00",3:"",4:""}[item]),
                    "width":opt(4 if item==4 else 2),
                    "joinstyle":opt("miter" if item==4 else "round"),
                    "capstyle":opt("butt")}
    _raster_app=object.__new__(diptrace_print.PCBPrintApp)
    _raster_app.canvas=_RasterCanvasProbe()
    _raster_image=_raster_app._snapshot_canvas()
    assert _raster_image.size==(24,20)
    assert _raster_image.getpixel((2,2))[0]>200
    assert _raster_image.getpixel((4,4))[1]>200
    assert _raster_image.getpixel((11,3))[3]>0  # mitered frame corner, not a rounded join
    _layer_image=_raster_app._snapshot_canvas(include_instances=("instance::k::0",))
    assert _layer_image.getpixel((14,7))[2]>200
    assert _layer_image.getpixel((6,6))[3]==0

    # Raster layer rotation is centered on the board anchor and uses a cropped image.
    from PIL import Image as _PILImage
    _rotate_probe=object.__new__(diptrace_print.PCBPrintApp)
    _rotate_probe.layer_transforms={"k":diptrace_print.LayerTransform(angle_deg=90.0)}
    _rotate_probe.mirror_transforms={}
    _rot_src=_PILImage.new("RGBA",(20,20),(0,0,0,0)); _rot_src.putpixel((15,5),(255,0,0,255))
    _rotate_probe._raster_layer_items={"instance::k::0":{"item":1,"source":_rot_src,
        "center":(50.0,40.0),"origin":(45,35),"base_angle":0.0}}
    _rotate_probe.canvas=SimpleNamespace(itemconfigure=lambda *_a,**_k:None,
        coords=lambda *_a:None)
    _original_photo=diptrace_print.ImageTk.PhotoImage
    try:
        diptrace_print.ImageTk.PhotoImage=lambda image,master:image
        _rotate_probe._rotate_raster_layers({"targets":["k"],"paired":False,
            "starts":{"k":diptrace_print.LayerTransform()}})
    finally:
        diptrace_print.ImageTk.PhotoImage=_original_photo
    _rotated=_rotate_probe._raster_layer_items["instance::k::0"]["photo"]
    assert _rotated.getpixel((7,6))[0]>100

# Zoom keeps the cursor's sheet point anchored in the temporary image transform.
_zoom_probe=object.__new__(diptrace_print.PCBPrintApp)
_zoom_probe._raster_mode="scene"; _zoom_probe.zoom=1.0
_zoom_probe.pan_x=0.0; _zoom_probe.pan_y=0.0; _zoom_probe.preview_scale_mm=2.0
_zoom_probe._view_geometry={"pw":100.0,"ph":100.0,"base_pxmm":2.0,"pxmm":2.0,
    "page_x":200.0,"page_y":150.0,"canvas_w":600.0,"canvas_h":500.0}
_zoom_probe._preview_hit_regions=[([(300.0,250.0),(320.0,250.0),(320.0,270.0)],"k",False)]
_zoom_probe.canvas=SimpleNamespace(winfo_width=lambda:600,winfo_height=lambda:500)
_zoom_probe._rescale_raster_scene=lambda *args:True
_zoom_probe._update_preview_scrollbars=lambda:None
_zoom_probe._schedule_vector_restore=lambda *_a:None
_zoom_probe._zoom_at(2.0,300.0,250.0)
assert _zoom_probe._view_geometry["page_x"]+50*_zoom_probe._view_geometry["pxmm"]==300.0
assert _zoom_probe._view_geometry["page_y"]+(100-50)*_zoom_probe._view_geometry["pxmm"]==250.0
print("Temporary raster renderer, zoom anchor, and layer rotation OK")

# Raster frames are coalesced to one scheduled update at the 30-ish FPS target.
_frame_probe=object.__new__(diptrace_print.PCBPrintApp)
_frame_callbacks=[]
_frame_probe.root=SimpleNamespace(after=lambda delay,callback:(_frame_callbacks.append((delay,callback)) or "frame"),
    after_cancel=lambda *_:None)
_frame_probe._raster_frame_after=None
_frame_probe._raster_mode="scene"
_frame_probe._raster_scene_transform=(1.0,0.0,0.0)
_frame_probe._raster_pending_resample=None
_frame_probe._raster_pending_layer_moves={}
_frame_probe._raster_pending_rotation=None
_frame_updates=[]
_frame_probe._render_raster_scene=lambda *args:_frame_updates.append(args)
_frame_probe._update_preview_scrollbars=lambda:None
_frame_probe._queue_raster_frame(diptrace_print.Image.Resampling.NEAREST)
_frame_probe._raster_scene_transform=(1.0,12.0,7.0)
_frame_probe._queue_raster_frame(diptrace_print.Image.Resampling.BICUBIC)
assert len(_frame_callbacks)==1 and _frame_callbacks[0][0]==33
_frame_callbacks.pop()[1]()
assert _frame_updates[-1][:3]==(1.0,12.0,7.0)
assert _frame_updates[-1][3]==diptrace_print.Image.Resampling.BICUBIC

# Panning translates the scene proxy and hit regions without rebuilding geometry.
_pan=object.__new__(diptrace_print.PCBPrintApp)
_pan.zoom=1.0; _pan.pan_x=0.0; _pan.pan_y=0.0
_pan._view_geometry={"pw":600.0,"ph":400.0,"base_pxmm":2.0,"pxmm":2.0,
                     "page_x":-100.0,"page_y":-50.0,"canvas_w":1000.0,"canvas_h":700.0}
_pan._preview_hit_regions=[([(10.0,20.0),(30.0,20.0),(30.0,40.0)],"k",False)]
_pan._pan_state=(0.0,0.0,0.0,0.0)
_pan_calls=[]; _pan_updates=[]
_pan.canvas=SimpleNamespace(move=lambda *args:_pan_calls.append(args),configure=lambda **kwargs:None)
_pan._update_preview_scrollbars=lambda:_pan_updates.append(True)
_pan._pan_motion(SimpleNamespace(x=20.0,y=15.0))
assert _pan_calls==[("all",20.0,15.0)]
assert _pan.pan_x==20.0 and _pan.pan_y==15.0
assert _pan._view_geometry["page_x"]==-80.0 and _pan._view_geometry["page_y"]==-35.0
assert _pan._preview_hit_regions[0][0][0]==(30.0,35.0)
_pan._pan_motion(SimpleNamespace(x=200.0,y=200.0))  # clamp at the sheet edge
assert _pan.pan_x==100.0 and _pan.pan_y==50.0
assert _pan_calls[-1]==("all",80.0,35.0) and len(_pan_updates)==2
print("Fast Canvas pan without scene redraw OK")

# Drag-to-measure ruler records physical millimeters and supports persistent marks.
_ruler=object.__new__(diptrace_print.PCBPrintApp)
_ruler.measure_mode_var=_TestVar(True)
_ruler._view_geometry={"page_x":0.0,"page_y":0.0,"pxmm":2.0,"ph":100.0,"pw":100.0}
_ruler._measurements=[]
_ruler._measure_state=None
_ruler.status_var=_TestVar("")
_ruler.canvas=SimpleNamespace(delete=lambda *_:None,create_line=lambda *_,**__:None,
    create_oval=lambda *_,**__:None,create_text=lambda *_,**__:None,
    tag_raise=lambda *_:None,configure=lambda **_:None)
_ruler._measure_drag_start(SimpleNamespace(x=20,y=160))
_ruler._measure_drag_motion(SimpleNamespace(x=60,y=120))
assert not _ruler._measurements and _ruler._measure_state is not None
assert _ruler._measure_drag_end(SimpleNamespace(x=60,y=120))
assert len(_ruler._measurements)==1
assert abs(math.dist(*_ruler._measurements[0])-math.sqrt(800))<1e-9
assert "28.284 mm" in _ruler.status_var.get()
print("Drag-to-measure ruler and millimeter readout OK")

# Windows GDI print backend is importable without loading optional Win32 extensions on non-Windows.
import windows_print
assert callable(windows_print.print_sheet_gdi)
print("Windows GDI backend module syntax/import OK (printer itself requires Windows + pywin32)")

# Exercise the Windows GDI path with mocked Win32 calls so the drawing logic is covered on Linux too.
if 'gdoc' in globals():
    import sys
    from unittest.mock import patch
    from types import SimpleNamespace as NS
    _gdi_collected=[]
    class _GdiObject:
        def __del__(self): _gdi_collected.append(True)
    class _FakePrinterDC:
        def __init__(self): self.calls=[]
        def GetDeviceCaps(self,key):
            return {88:300,90:300,110:2480,111:3508,112:35,113:35}.get(key,0)
        def StartDoc(self,name): self.calls.append(('doc',name))
        def StartPage(self): self.calls.append(('start_page',))
        def EndPage(self): self.calls.append(('end_page',))
        def EndDoc(self): self.calls.append(('end_doc',))
        def AbortDoc(self): self.calls.append(('abort',))
        def DeleteDC(self): self.calls.append(('delete_dc',))
        def SelectObject(self,obj): return _GdiObject()
        def Polygon(self,pts):
            assert isinstance(pts,list) and all(isinstance(p,tuple) and len(p)==2 for p in pts)
            self.calls.append(('polygon',len(pts)))
        def MoveTo(self,pt): self.calls.append(('move',pt))
        def LineTo(self,pt): self.calls.append(('line',pt))
        def Ellipse(self,rect): self.calls.append(('ellipse',rect))
    _fake_dc=_FakePrinterDC()
    _dm=NS(Fields=0,Orientation=1,PaperSize=9,PrintQuality=0)
    _printer_handle=NS(name='Test Printer')
    _hdc=object()
    _printer_closed=[]
    def _fake_get_printer(handle,level):
        assert handle is _printer_handle and level==2
        return {'pDevMode':_dm}
    def _fake_create_dc(driver,name,dm):
        assert driver=='WINSPOOL' and name=='Test Printer' and dm is _dm
        assert dm.PaperSize==9 and dm.Orientation==1 and dm.PrintQuality==600
        return _hdc
    def _fake_wrap_dc(handle):
        assert handle is _hdc
        return _fake_dc
    def _fake_document_properties(hwnd,handle,name,dm_out,dm_in,flags):
        assert hwnd==123 and handle is _printer_handle and name=='Test Printer'
        assert dm_out is _dm and dm_in is _dm and flags==14
        _dm.PrintQuality=600
        return 1
    _fake_modules={
        'win32con':NS(DM_ORIENTATION=1,DM_PAPERSIZE=2,DMORIENT_PORTRAIT=1,DMORIENT_LANDSCAPE=2,
                      DM_IN_BUFFER=8,DM_OUT_BUFFER=2,DM_IN_PROMPT=4,IDOK=1,IDCANCEL=2,
                      LOGPIXELSX=88,LOGPIXELSY=90,PHYSICALWIDTH=110,PHYSICALHEIGHT=111,
                      PHYSICALOFFSETX=112,PHYSICALOFFSETY=113,PS_SOLID=0,BS_NULL=1,BS_SOLID=0),
        'win32print':NS(PRINTER_ENUM_LOCAL=2,PRINTER_ENUM_CONNECTIONS=4,
                        EnumPrinters=lambda *_:[(0,'Test','Test Printer','')],
                        GetDefaultPrinter=lambda:'Test Printer',
                        OpenPrinter=lambda name:_printer_handle,
                        GetPrinter=_fake_get_printer,
                        DocumentProperties=_fake_document_properties,
                        ClosePrinter=lambda handle:_printer_closed.append(handle)), 
        'win32ui':NS(CreateDCFromHandle=_fake_wrap_dc,CreatePen=lambda *_:_GdiObject(),
                     CreateBrush=lambda *_:_GdiObject()),
        'win32gui':NS(CreateDC=_fake_create_dc,DeleteDC=lambda handle:None),
        'win32api':NS(RGB=lambda r,g,b:(r,g,b)),
    }
    _key='gerber:copper_top'
    _trans={(_key,False):diptrace_print.LayerTransform(dx=-19.75),
            (_key,True):diptrace_print.LayerTransform(dx=19.75)}
    with patch.dict(sys.modules,_fake_modules):
        _printer_names,_default_printer=windows_print.list_printers()
        assert _printer_names==['Test Printer'] and _default_printer=='Test Printer'
        _configured_dm=windows_print.configure_printer('Test Printer',123)
        assert _configured_dm is _dm and _dm.PrintQuality==600
        _direct_scale=windows_print.print_sheet_gdi(
            gdoc,{_key},cols=1,rows=1,gap=5,margin=5,paper='A4',landscape=False,fit=False,
            mirror_alt=False,mirror_bottom=True,negative_mask=True,transforms=_trans,
            frame_enabled=True,frame_width=.25,frame_offset=1,crosses_enabled=True,
            cross_size=2.5,cross_offset=2,cross_width=.1,mirror_pair_enabled=True,
            printer_name='Test Printer',devmode=_configured_dm)
    assert abs(_direct_scale-1.0)<1e-9
    assert any(c[0]=='end_doc' for c in _fake_dc.calls)
    assert _printer_closed==[_printer_handle,_printer_handle]
    assert len(_gdi_collected)>0
    assert sum(c[0]=='polygon' for c in _fake_dc.calls)>3
    print('Mocked direct GDI print pipeline OK')

# Exercise the Linux/CUPS print branch without a physical queue or printer.
if 'gdoc' in globals() and __import__('os').name!='nt':
    import shutil
    from types import SimpleNamespace as NS
    _linux_app=object.__new__(diptrace_print.PCBPrintApp)
    _linux_app.doc=gdoc
    _linux_app.printer_var=_TestVar('Test CUPS Queue')
    _linux_app.status_var=_TestVar('')
    _linux_app._output_selected=lambda:{'gerber:copper_top'}
    _linux_app._settings=lambda:(1,1,5.0,5.0,'A4',False,False)
    _linux_app._photo_settings=lambda:(0.25,1.0,2.5,2.0,0.1)
    _linux_app._prepare_tile_layout=lambda *_args:setattr(_linux_app,'_layout_bounds',None)
    _linux_app._effective_transforms=lambda _selected:{}
    _linux_app._layout_bounds=None
    _linux_app._layout_display_shift=[0.0,0.0]
    _linux_app.mirror_pair_var=_TestVar(False)
    _linux_app.mirror_bottom_var=_TestVar(True)
    _linux_app.negative_var=_TestVar(False)
    _linux_app.frame_var=_TestVar(True)
    _linux_app.crosses_var=_TestVar(True)
    _linux_app.mirror_alt_var=_TestVar(False)
    _linux_commands=[]
    _confirm_text=[]
    def _fake_lp_run(command,**_kwargs):
        _linux_commands.append(command)
        if command[0]=='/usr/bin/lp':
            assert command[:3]==['/usr/bin/lp','-d','Test CUPS Queue']
            assert command[3:5]==['-o','print-scaling=none']
        else:
            assert command[:3]==['/usr/bin/lpr','-P','Test CUPS Queue']
            assert command[3:5]==['-o','print-scaling=none']
        _pdf=Path(command[-1])
        assert _pdf.exists() and _pdf.read_bytes().startswith(b'%PDF-')
        return NS(returncode=0,stdout='',stderr='')
    _fake_messagebox=NS(
        askyesno=lambda _title,message:(_confirm_text.append(message) or True),
        showerror=lambda *_args:(_ for _ in ()).throw(AssertionError('CUPS print should succeed')))
    with _patch.object(diptrace_print,'messagebox',_fake_messagebox), \
         _patch.object(diptrace_print.subprocess,'run',_fake_lp_run), \
         _patch.object(shutil,'which',lambda name:'/usr/bin/lp' if name in ('lp','lpr') else None):
        _linux_app.print_sheet()
    assert _linux_commands and 'temporary PDF' in _confirm_text[0]
    assert 'submitted to print queue' in _linux_app.status_var.get()
    assert not Path(_linux_commands[0][-1]).exists()  # temporary print artifact was cleaned
    with _patch.object(diptrace_print,'messagebox',_fake_messagebox), \
         _patch.object(diptrace_print.subprocess,'run',_fake_lp_run), \
         _patch.object(shutil,'which',lambda name:None if name=='lp' else '/usr/bin/lpr'):
        _linux_app.print_sheet()
    assert _linux_commands[1][0]=='/usr/bin/lpr'
    assert not Path(_linux_commands[1][-1]).exists()
    print('Mocked Linux CUPS lp/lpr print pipelines OK')
