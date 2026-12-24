"""Room from photos: synthetic photos of a known room, taken from one spot while turning round."""
import json
import math
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
cv2 = pytest.importorskip("cv2")

from app.services import photo_room  # noqa: E402


@pytest.fixture(scope="module")
def shots(tmp_path_factory):
    import photo_room_scene
    folder = tmp_path_factory.mktemp("shots")
    truth = photo_room_scene.shoot(str(folder), 8, 900, 1200, 14.0)     # a phone's 0.5x lens, held upright
    return folder, truth


def _project(tmp_path, shots, settings=None):
    folder, _ = shots
    (tmp_path / "photos").mkdir()
    records = []
    for k, f in enumerate(sorted(Path(folder).glob("IMG_*.jpg"))):
        shutil.copy(f, tmp_path / "photos" / f"p{k}.jpg")
        records.append({"id": f"p{k}", "filename": f.name, "stored_filename": f"p{k}.jpg", "size_bytes": f.stat().st_size})
    return {"name": "Living room", "photos": records, "photo_room_settings": settings or {}}


def test_room_from_photos(tmp_path, shots):
    truth = shots[1]
    room_t = truth["room"]
    project = _project(tmp_path, shots, {"ceiling_height_m": room_t["h"]})
    result = photo_room.run(tmp_path, project)
    stitch, room = result["stitch"], result["room"]
    assert stitch["loop_closes"] and not stitch["dropped"], stitch
    assert stitch["focal_35mm"] == pytest.approx(14.0 / 36.0 * 1200 * 43.27 / 1500, abs=0.8), stitch
    width, length = sorted([room["width_mm"], room["length_mm"]])
    true_w, true_l = sorted([(room_t["x1"] - room_t["x0"]) * 1000, (room_t["y1"] - room_t["y0"]) * 1000])
    assert width == pytest.approx(true_w, rel=0.05)
    assert length == pytest.approx(true_l, rel=0.05)
    assert room["ceiling_height_mm"] == pytest.approx(room_t["h"] * 1000, rel=0.01)       # given
    assert result["confidence"]["level"] in ("good", "fair")
    out = tmp_path / "artifacts" / photo_room.OUTPUT_DIR
    for name in ("points.e57", "points.ply", "room.dxf", "panorama.jpg", "overlay.jpg", "result.json"):
        assert (out / name).is_file(), name
    # the point cloud reads back with its colours, inside the room
    from app.services import scan_io
    cloud = scan_io.read_scan(out / "points.e57")
    assert cloud.colors is not None and len(cloud.points) > 100_000
    assert cloud.points.max(axis=0)[2] == pytest.approx(room["ceiling_height_mm"] / 1000, abs=0.01)
    # the floor plan imports as one storey of four walls, floor to ceiling
    from app.services import cad_import
    sheet = cad_import.import_dxf(out / "room.dxf", model_id="m", title="ROOM FROM PHOTOS - FLOOR PLAN")
    assert sum(e["element_type"] == "wall" for e in sheet["elements"]) == 4
    assert [r["name"] for r in sheet["rooms"]] == ["LIVING ROOM"]
    assert "+2.750" in sheet["notes"][0] or "+2.75" in sheet["notes"][0]


def test_heights_change_without_stitching_again(tmp_path, shots):
    project = _project(tmp_path, shots)
    first = photo_room.run(tmp_path, project)
    project["photo_room_settings"] = {"camera_height_m": 1.6}
    second = photo_room.run(tmp_path, project)
    assert second["room"]["width_mm"] == pytest.approx(first["room"]["width_mm"] * 1.6 / 1.5, rel=1e-4)
    assert second["seconds"] < first["seconds"]


def test_too_few_photos(tmp_path, shots):
    project = _project(tmp_path, shots)
    project["photos"] = project["photos"][:2]
    with pytest.raises(photo_room.PhotoRoomError, match="at least 3 photos"):
        photo_room.run(tmp_path, project)


def test_order_and_lens():
    photos = [{"name": "b.jpg", "time": "2026:12:09 10:00:02"}, {"name": "a.jpg", "time": "2026:12:09 10:00:01"}]
    ordered, how = photo_room.order_photos(photos)
    assert [p["name"] for p in ordered] == ["a.jpg", "b.jpg"] and "time" in how
    ordered, how = photo_room.order_photos([{"name": "IMG_10.jpg"}, {"name": "IMG_9.jpg"}])
    assert [p["name"] for p in ordered] == ["IMG_9.jpg", "IMG_10.jpg"] and "file names" in how
    # 26 mm equivalent on a 4000 x 3000 photo
    assert photo_room.focal_px({"width": 4000, "height": 3000, "f35": 26}) == pytest.approx(26 * 5000 / 43.27)
