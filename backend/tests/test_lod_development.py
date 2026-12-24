"""LOD development: windows drawn as glazing, door-number tags, door and window schedules, beams, LOD notes."""

import ezdxf

from app.services import imported_models, schedules
from app.services.cad_import import import_dxf


def make_plan(path, *, beam=False):
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    # One 200 mm wall along y = 0 from 0 to 10000, drawn whole; a window is drawn as glazing inside it.
    msp.add_lwpolyline([(0, 0), (10000, 0), (10000, 200), (0, 200)], close=True, dxfattribs={"layer": "A-WALL"})
    for y in (94, 100, 106):
        msp.add_line((2000, y), (6000, y), dxfattribs={"layer": "A-GLAZ"})
    mullion = doc.blocks.new("MULLION")
    mullion.add_lwpolyline([(0, 0), (50, 0), (50, 150), (0, 150)], close=True)
    msp.add_blockref("MULLION", (3975, 25), dxfattribs={"layer": "A-GLAZ"})
    msp.add_text("W01", height=150, dxfattribs={"layer": "A-GLAZ-ID"}).set_placement((4000, 700))
    # A second wall with a door gap 1000 wide and a door-number tag beside it.
    for x0, x1 in [(0, 3000), (4000, 10000)]:
        msp.add_lwpolyline([(x0, 5000), (x1, 5000), (x1, 5200), (x0, 5200)], close=True, dxfattribs={"layer": "A-WALL"})
    tag = doc.blocks.new("DOORNO")
    tag.add_attdef("TYPE", (0, 0), dxfattribs={"height": 100})
    tag.add_attdef("NUMBER", (0, -150), dxfattribs={"height": 100})
    ref = msp.add_blockref("DOORNO", (3500, 5600), dxfattribs={"layer": "DOORNOS"})
    ref.add_auto_attribs({"TYPE": "SD-02", "NUMBER": "DTMZ12"})
    if beam:
        msp.add_lwpolyline([(0, 400), (10000, 400), (10000, 700), (0, 700)], close=True,
                           dxfattribs={"layer": "S-BEAM"})
    for text in ["FLOOR SLAB: SSL +0.000", "ROOF SLAB: SSL +4.000"]:
        msp.add_text(text, height=150).set_placement((12000, 0))
    doc.saveas(path)


def test_glazing_in_a_wall_becomes_a_window_and_cuts_the_wall(tmp_path):
    path = tmp_path / "plan.dxf"
    make_plan(path)
    model = import_dxf(path, model_id="m", title="plan.dxf")
    windows = [e for e in model["elements"] if e["element_type"] == "window"]
    assert len(windows) == 1
    o = windows[0]["opening"]
    assert o["tag"] == "W01" and o["width_mm"] == 4000.0 and o["thickness_mm"] == 200.0
    assert o["mullions_mm"] == [2000]                     # the mullion drawn at x = 4000, 2000 from the start
    walls = sorted(round(min(v[0] for v in e["mesh"]["vertices"])) for e in model["elements"]
                   if e["element_type"] == "wall" and max(-v[1] for v in e["mesh"]["vertices"]) <= 200)
    assert walls == [0, 6000]                             # the wall is cut where the glass is
    assert any("glazing" in n for n in model["notes"])


def test_door_number_tag_names_the_door_and_turns_a_plain_gap_into_a_door(tmp_path):
    path = tmp_path / "plan.dxf"
    make_plan(path)
    model = import_dxf(path, model_id="m", title="plan.dxf")
    door = next(e for e in model["elements"] if (e.get("opening") or {}).get("door_marks"))
    assert door["element_type"] == "door"                 # no door block, but a door number beside the gap
    assert door["opening"]["tag"] == "DTMZ12" and door["opening"]["door_marks"] == ["SD-02", "DTMZ12"]


def test_beam_layer_outline_becomes_a_beam_under_the_slab_above(tmp_path):
    path = tmp_path / "plan.dxf"
    make_plan(path, beam=True)
    model = import_dxf(path, model_id="m", title="plan.dxf")
    beam = next(e for e in model["elements"] if e["element_type"] == "beam")
    zs = [v[2] for v in beam["mesh"]["vertices"]]
    assert max(zs) == 4000.0 and min(zs) == 3400.0        # top at the level above, typical 600 mm deep
    assert beam["lod"]["minimum_lod"] == 100 and beam["height_status"] == "assumed_typical"


def door_schedule_texts():
    texts = [("DOOR | NO.", -100, 600, "T"), ("DOOR | TYPE", 450, 600, "T"), ("ROOM NAME", 1300, 450, "T"),
             ("FRAME", 2600, 700, "T"), ("MATERIAL", 2300, 450, "T"), ("DOOR TYPE", 4000, 450, "T"),
             ("LEAF | THICKNESS | (mm)", 5000, 700, "T"), ("CLEAR OPENING", 6200, 700, "T"),
             ("WIDTH", 5800, 450, "T"), ("HEIGHT", 6500, 450, "T"), ("STRUCTURAL | OPENING", 7900, 900, "T"),
             ("WIDTH", 7600, 450, "T"), ("HEIGHT", 8300, 450, "T"), ("FIRE RATING", 9200, 450, "T"),
             ("FRAME LEGEND", 2400, -3000, "N"), ("MATERIAL", 2300, -3300, "N"),
             ("HW = HARDWOOD TIMBER FRAME | SS = STAINLESS STEEL", 2300, -3500, "N")]
    row = ["SD02", "RVSS ROOM", "SS", "SINGLE DOOR", "55", "0.94", "2.17", "1.00", "2.20", "90 Min"]
    xs = [450, 1300, 2300, 4000, 5000, 5800, 6500, 7600, 8300, 9200]
    texts.append(("DTMZ12", -100, 0, "S"))
    texts += [(v, x, 0, "S") for v, x in zip(row, xs)]
    row2 = ["SD01", "PUMP ROOM", "HW", "DOUBLE DOOR", "55", "1.92", "2.16", "2.00", "2.50", "120 Min"]
    texts.append(("DTBF06", -100, -240, "S"))
    texts += [(v, x, -240, "S") for v, x in zip(row2, xs)]
    return texts


def test_door_schedule_table_reads_rows_by_their_headers_and_legends():
    doors, types = schedules.read_door_table(door_schedule_texts())
    row = doors["DTMZ12"]
    assert row["type"] == "SD02" and row["location"] == "RVSS ROOM" and row["leaves"] == 1
    assert row["structural_opening_mm"] == [1000, 2200] and row["clear_opening_mm"] == [940, 2170]
    assert row["leaf_thickness_mm"] == 55.0 and row["fire_rating"] == "90 Min"
    assert row["facts"]["Frame Material"] == "SS (Stainless Steel)"
    assert doors["DTBF06"]["leaves"] == 2 and types["SD01"]["number"] == "DTBF06"


def test_window_schedule_cells_give_size_and_the_sill_from_the_elevation():
    texts = [("W05", 0, 0, "A-GLAZ-ID"), ("2400 X 2100 mm", 2600, 680, "T"), ("LOCATION", 1000, 250, "T"),
             ("MEETING ROOM", 2600, 250, "T"), ("POWDER COATED ALUMINIUM GLASS WINDOW, DOUBLE GLAZED", 2500, -600, "T"),
             ("W01", 20000, 0, "A-GLAZ-ID"), ("6950 X 3000 mm", 22600, 680, "T")]
    dims = [(2700, 5300, 2800, 6200, 900.0, 90), (2800, 6200, 2800, 8300, 2100.0, 90),   # sill 900 + window 2100
            (22100, 5300, 22100, 8300, 3000.0, 90)]                                      # a floor-to-head window
    windows = schedules.read_window_cells(texts, dims)
    assert windows["W05"]["width_mm"] == 2400 and windows["W05"]["height_mm"] == 2100
    assert windows["W05"]["sill_mm"] == 900 and windows["W05"]["location"] == "MEETING ROOM"
    assert windows["W01"]["sill_mm"] == 0.0


def test_schedules_give_tagged_doors_and_windows_their_heights_and_specification():
    doors, types = schedules.read_door_table(door_schedule_texts())
    schedule = schedules.merge([{"title": "ARC-6000 DOOR SCHEDULE", "doors": doors, "door_types": types, "windows": {
        "W05": {"mark": "W05", "width_mm": 2400.0, "height_mm": 2100.0, "sill_mm": 900, "sill_source": "dim",
                "location": "MEETING ROOM", "description": "glass", "operation": "Fixed"}}}])
    door = {"element_type": "door", "dimensions_mm": {}, "opening": {
        "width_mm": 1000.0, "sill_mm": 0.0, "head_mm": 2100.0, "wall_height_mm": 4000.0, "tag": "DTMZ12",
        "door_marks": ["SD-02", "DTMZ12"], "height_source": "assumed_typical"}}
    typed = {"element_type": "door", "dimensions_mm": {}, "opening": {
        "width_mm": 2000.0, "sill_mm": 0.0, "head_mm": 2100.0, "wall_height_mm": 4000.0, "tag": "X99",
        "door_marks": ["SD-01", "X99"], "height_source": "assumed_typical"}}
    window = {"element_type": "window", "dimensions_mm": {}, "opening": {
        "width_mm": 2400.0, "sill_mm": 900.0, "head_mm": 2100.0, "wall_height_mm": 4000.0, "tag": "W05",
        "height_source": "assumed_typical"}}
    notes = schedules.apply([door, typed, window], schedule)
    assert door["opening"]["head_mm"] == 2200.0 and door["opening"]["schedule"]["Fire rating"] == "90 Min"
    assert door["opening"]["schedule"]["Width check"].endswith("= schedule")
    assert typed["opening"]["head_mm"] == 2500.0 and typed["opening"]["leaves"] == 2     # by its type
    assert window["opening"]["sill_mm"] == 900 and window["opening"]["head_mm"] == 3000
    assert window["height_status"] == "drawing_derived"
    assert any("2 of 2 doors" in n for n in notes) and any("1 of 1 windows" in n for n in notes)


def test_schedule_sheets_are_recognised_by_their_titles():
    assert schedules.schedule_kind("DSP-DCP-DWG-ARC-6000_ DOOR SCHEDULE - SHEETS.dwg") == "door"
    assert schedules.schedule_kind("DSP-DCP-DWG-ARC-7000_ WINDOW SCHEDULE - SHEETS.dwg") == "window"
    assert schedules.schedule_kind("DSP-DCP-DWG-ARC-11000_FINISHES SCHEDULE.dwg") is None
    assert imported_models.cad_sheet_role("ARC-7000_ WINDOW SCHEDULE.dwg")[0] == "reference"


def test_lod_notes_say_what_each_level_shows():
    elements = [{"element_type": "column"}, {"element_type": "door", "opening": {"tag": "D1", "schedule": {"a": 1}}}]
    notes = imported_models.lod_notes(elements, [], [], None)
    assert set(notes) == {"100", "200", "300", "400", "500"}
    assert "no beams" in notes["100"] and "Not verified against a site scan" in notes["500"]
