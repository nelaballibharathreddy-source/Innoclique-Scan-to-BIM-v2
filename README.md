# Innoclique (merged)

One page with both Innoclique tools, in the CAD vs Revit checker's look: the **CAD vs Revit checker** (Compare,
Deliverables, Contact) and the **3D model generator** (upload PDF, DWG, DXF or IFC files and get a 3D BIM model from
LOD 100 to LOD 500, with the scan check, BIM export and room from photos).

## Folders

| Folder | What is in it |
|---|---|
| `backend/` | The server (Python, FastAPI). `app/`: the server code (`main.py`, `merged_site.py`, `services/`). `tests/`: its tests. `demo_projects/`: the ready-made example. `stage_scripts/`: the older stage-5 command-line tools. `old_tests/`: old one-off checks |
| `frontend/website/` | The site the server shows at http://localhost:8000: the CAD vs Revit page (`index.html`, made by `innoclique_site.py`), the DWG reader (`vendor/`) and the 3D model generator's built page (`3d/`) |
| `frontend/viewer-source/` | The source of the 3D model generator's page (React, TypeScript, Vite), built into `frontend/website/3d` |
| `frontend/website-tests/` | The CAD vs Revit page's JavaScript tests |
| `frontend/old-versions/` | Earlier versions of the CAD vs Revit page (`1.py` ... `34.py`), kept for reference |
| `scripts/` | The PowerShell behind the .bat files (setup, start, stop, run), and **Run all tests.bat** / **Make Project Zip.bat** |
| `samples/` | Test files: `test-drawings/` (12 test buildings), `scans-and-photos/` (test scans, the piping DXF, test room photos), `drawing-generators/` (the scripts that drew the test buildings) |
| `docs/` | The project documentation (Word, PDF), `RUN_IN_VSCODE.md`, notes on the website (`website/`) and the generator (`developer-notes/`) |
| `archive/` | Older copies of the project from before big changes, kept for reference (not used) |

The top folder keeps only what you start with: **START HERE.txt**, this README and the three .bat files.

Both were brought in with their full Git history. The original repositories
(`innoclique-cad-revit-checker` and `Innoclique-2.0-Development`) were not changed.

## Run it (any Windows 10 or 11 laptop)

1. Unzip the project and open the `Innoclique-Merged` folder in **VS Code** (File > Open Folder: the folder that
   holds `backend`, `frontend`, `scripts` and this README).
2. Press **F5** (or **Ctrl+Shift+B**). The first time this **sets everything up by itself**: it finds Python 3.11 or
   installs it, installs the server's packages in the exact tested versions, checks that they all load, and offers to
   install the free ODA File Converter for DWG drawings. That takes 5-10 minutes and needs the internet; later starts
   take seconds.
3. The site opens at **http://localhost:8000** when the server is ready. Keep VS Code's terminal open while you use it;
   **Ctrl+C** in that terminal (or the red square) stops it.

Without VS Code: double-click **Start Innoclique.bat** (it sets up the first time too, then runs the server in the
background with no window; its messages go to `backend\server_log.txt` and `server_errors.txt`) and
**Stop Innoclique.bat** to stop it. **Set up Innoclique.bat** repairs a broken setup (sets it up again from scratch).

| File | What it does |
|---|---|
| `scripts\run_innoclique.ps1` | What F5 / Ctrl+Shift+B run: set up if needed, stop an old server, run the site in this terminal |
| `scripts\start_innoclique.ps1` / `Start Innoclique.bat` | The same, with the server in the background (`-Window`: in its own window) |
| `scripts\stop_innoclique.ps1` / `Stop Innoclique.bat` | Stops the server on port 8000 |
| `scripts\setup_innoclique.ps1` / `Set up Innoclique.bat` | The setup (`-Repair`: from scratch; `-BuildPage`: rebuild the 3D page, needs Node.js) |
| `backend\requirements-lock.txt` | The exact package versions the setup installs |
| `backend\check_install.py` | Checks that every package and the server load on this computer (the setup runs it) |

If something does not work, see *Troubleshooting* at the end of this file.

### The ready-made Scan to BIM example (spurthi)

The zip comes with one project already made, **spurthi** (`backend/demo_projects/spurthi`): an industrial
plant whose 3D model was made from 43 DWG/DXF drawings (with the basement piping layout), checked against two site
scans. On the site open **3D Model** and click **spurthi**: the 3D view opens in **Scan + model** with the plant-room
scan, as on the computer it was made on (the see-through model, the pipes, the scan's points, the check's colours:
115 match the scan, 3 off position, 1 partly, 140 not found, 1061 outside the scanned area, 51 not checked). The scan
check panel also has the architectural scan (the whole building: 1261 match). Reports, CSVs and BIM export work.

- The server copies it into `data/projects` the first time it starts (before the page opens), and only once: a
  project you delete stays deleted (delete `data/demo_projects_installed.json` and restart to get it back). On a
  computer that already has the original project (same id) nothing is copied. `INNOCLIQUE_NO_EXAMPLES=1` turns it off.
- It carries the model's imported drawings and the scan checks, not the drawings themselves (71 PDFs and 43 DWG/DXF,
  about 1 GB), so **Generate 3D model** is refused for it with a message: make a new project for your own files. The
  plant-room scan comes from `samples/scans-and-photos`, so it can be checked again; the 76 MB architectural scan is not
  included (its check results are), so checking it again asks for the scan file.
- It holds geometry from the client's drawings: share the zip only with people who may see that project.

In a project of your own, a scan you upload (Scan check > Upload a scan) is placed on the model by itself and shown in
Scan + model; press Compare with the model to get the results (colours, report). Pipes in the model come from the MEP piping drawing (DXF), e.g. the one in
`samples/scans-and-photos`.

The menu's **3D Model** link scrolls to the generator's section, below Compare. The section shows the
generator's page (`/3d/?embed=1`) inside the CAD vs Revit page. The generator also opens on its own at `/3d/`.

## One server

`backend` (FastAPI) is the only server.

| Address | Comes from |
|---|---|
| `/api/projects/...` | The 3D model generator: projects, uploads, models |
| `/api/convert-dwg`, `/api/dwg-engine`, `/api/ai/status`, `/api/ai/classify-layers` | The CAD vs Revit page's tools; `app/merged_site.py` calls `frontend/website/innoclique_site.py`'s own functions |
| Everything else (`/`, `/3d/`, `/vendor/...`) | The files in `frontend/website/` |

The server listens on this computer only (127.0.0.1). `frontend/website/innoclique_site.py` still runs on its own, as
before, if ever needed.

## What changed to join them

- **CAD vs Revit checker:** added to `index.html` and to `innoclique_site.py` (which still rebuilds
  `index.html` byte for byte):
  - a menu link, "3D Model";
  - a "3D model" section that shows the generator.

  `3d-embed.js` sizes that section to the generator's content.

  The checker's own "Plan to 3D" section (2D plan to a simple 3D model) was removed, with its menu link and
  styles; the hero's second button now goes to the 3D model section. Its script stays, because the Compare tool
  uses the DWG converter and image helpers in it; that script now stops before building the removed viewer.
- **3D model generator:**
  - its server also serves the CAD vs Revit page and its tools (`app/merged_site.py`, added at the end of
    `app/main.py`);
  - its page calls the same server (`/api`);
  - its page is built into `frontend/website/3d/`;
  - it has the CAD vs Revit site's header, menu, footer, font and colours.

  Its features are unchanged.

## Scan check (Phase 10)

On the 3D model page, under the viewer: **Scan check**. Upload a site scan (E57, LAS, LAZ, PLY, PCD, PTS or XYZ;
scans added with "Add files" are taken too): it is placed on the model by itself and shown, not compared. The
server runs only steps 1 to 3 (read, units / up / thinning, placement: `POST .../scans/{id}/preview`,
`run_check(..., {"mode": "preview"})`) and the view opens in **Scan + model**: the see-through model, uncoloured, with
the scan's points that are off it; the legend says "Scan on the model, not compared yet". The toolbar has
**Scan / Scan + model / Model** as soon as the model shows (with no scan yet, Scan opens the upload). Press
**Compare with the model** to compare: when it is done the elements turn green / orange / red by the result and what
the model does not have is outlined ("Not in model #n"). A scan compared before opens see-through again
("Colour elements by result" shows its colours). The server reads the scan
(`backend/app/services/scan_io.py`), works out its units and up direction, places it on the model
automatically (or uses the file's own coordinates) and checks every element (`scan_validation.py`): matches,
off its drawn position or size, partly seen, not found, or outside the scanned area; and it lists what the scan
shows that the model does not have. The result can colour the model and show the scan points coloured by their
distance to the model, and comes as a validation report (HTML) and a CSV.

- E57, LAS, LAZ, PLY, PCD and text scans all work after the setup (it installs `laspy`, `lazrs` and `pye57`).
- `samples/scans-and-photos/synthetic-test-scan_1-Architectural.e57` is a test scan made from the 1-Architectural model
  with planted errors (not a real survey), to try the check.
- Results are kept in `backend/data/projects/<id>/artifacts/scan_check/<scan id>/`.
- The check runs in a separate process, so the site stays usable while it works. The 3D views draw only while
  you use them (and when something in them changes) and pause when scrolled out of sight, so they do not hold
  the processor while a check or a model build is running.

## BIM export and delivery (Phase 11)

On the 3D model page, under the scan check: **Export and delivery**.

- **Download IFC**: the model at the chosen LOD as IFC4 (Revit 2022 and later, current BIM software) or IFC2x3
  (older Revit, most viewers). Storeys with their elevations, rooms as spaces, walls, slabs, columns, doors and
  windows (with the wall above and below them), stairs, railings, lifts, furniture and equipment in their IFC
  classes; each element with its quantities, the IFC common properties and `Innoclique_Source` (the drawing,
  CAD layer, entity and handle it came from). GlobalIds stay the same in every export of a project.
  In Revit: File > Open > IFC, or Insert > Link IFC to coordinate with your own model.
- **Project report** (opens in a new tab; print it to save a PDF) and **Component schedule** (CSV, one row per
  element with its IFC GlobalId).
- **Delivery package** (ZIP): the IFC file(s), the report, component / door / window / room schedules, the scan
  check reports, `sources/source-files.csv` (every uploaded file, what it was used for and its SHA-256) and the
  source drawings themselves if chosen, with `manifest.json` listing every file and its checksum.
- **Save project file**: the whole project in one `.innoclique.zip`, to keep it or move it to another computer.
  **Open a saved project file** (under the tabs at the top of the page) opens one as a new project. DWG files are
  saved without the DXF copies made from them; those are made again if the model is regenerated.
- Code: `backend/app/services/ifc_export.py`, `delivery.py`, `delivery_router.py`; packages and project
  files are kept in `backend/data/deliveries/<project id>/` (the last two of each).

## Scan and model view, pipes from the scan (Phase 12)

The 3D view of a checked scan works like a scan-to-BIM viewer:

- **Scan / Scan + model / Model** (toolbar, once a scan has been checked): **Scan** is the points alone, of every
  scan of the project that has been checked (each is placed on the model, so together they show the whole building;
  **Scans: All / This one** narrows it to the scan open in the scan check). **Scan + model** is the model see-through,
  with only the scan points that are clearly off it (90 mm or more, or 3 × the tolerance, and only where they gather:
  stray points along edges are left out), so what the model lacks (pipes, equipment, changes) shows inside the
  building. **Model** is the model alone, solid. **Point size** sets how big the points are drawn; **Points:
  Scan colours / Distance to model** shows the scanner's own colours (when the scan has them) or green / yellow /
  orange / violet by distance to the model. The **View** presets (Overview, Front, Back, Plan) and **Floor** work
  as before; a floor picked also leaves out the scan's ceiling above it, so the room is seen from above.
- **Pipes found in the scan**: the scan check looks for straight pipe runs in the scan points the model does not
  explain (`backend/app/services/scan_pipes.py`): level, plumb and laid to a fall (up to 3 %), from
  about DN15 to DN800. Each run gets its measured outside diameter, the nearest standard steel size (DN), length,
  how much of it the scan saw, direction and fall, level and height above the floor, fit quality, confidence and
  the equipment it connects to; elbows and tees are inferred where runs meet. The pipes are drawn in the view
  (hover one for its data, click it for all of it), listed in the scan check panel (Show goes to one) and in
  **Elements > Show / hide** (now "Elements in the model", which also gives how much of each group the scan saw),
  and come as `pipes.csv`, a section of the validation report and its plans, and as `IfcPipeSegment` /
  `IfcPipeFitting` (IFC2x3: `IfcFlowSegment` / `IfcFlowFitting`) in the IFC export and the delivery package.
- **Pipes in the model, from piping drawings**: a DWG / DXF whose title names it a piping, plumbing, MEP, HVAC, fire
  protection or drainage drawing (e.g. "... PIPING LAYOUT") is not read as a floor: its pipes are added to the floor it
  is drawn for (same printed level, else the floor named in both titles) (`backend/app/services/cad_pipes.py`).
  Pipes are the lines and polylines on pipe layers (M-PIPE-CHWS, P-DRAIN, FP-SPRINKLER ...); the labels beside them give
  the size (DN150, 150NB, Ø150, 6"), the service (CHWS, CDWR, CWS, HWS, DRAIN, FIRE ...), the centre-line level above the
  floor (CL +3000; BOP / TOP / IL turned into the centre line; EL / RL absolute) and a fall (FALL 1:100). A circle on a pipe
  layer labelled "DROP TO CL +1250" or "RISER FROM CL +200 TO CL +3900" is a vertical pipe; a line drawn in 3D keeps its
  own heights. Elbows and tees are added where runs meet. A pipe with nothing written beside it takes its neighbour's
  size and level, else DN50 at CL +2.700 (marked assumed). The pipes are model elements (group **Pipes**, coloured by
  service at LOD 500), in the IFC export as `IfcPipeSegment` / `IfcPipeFitting`, and the scan check compares each one
  with the pipes found in the scan: matches, off its drawn position or size (how far, which way), partly found, not
  found, or outside the scan; pipes found in the scan that are not drawn are listed as not in the model.
- **Pipes: Show / Hide** (toolbar): the pipes found in the scan that are not in the model. Pipes are never drawn
  through the walls and floors in front of them: pick a floor (or walk into a room) to see the pipes inside.
- `samples/scans-and-photos/DSP-DCP-DWG-MEP-2001_BASEMENT FLOOR - LOWER LEVEL - PIPING LAYOUT.dxf` is a TEST piping drawing for
  the 1-Architectural basement plant room (made for testing, not a design): it matches the test scan except where it
  differs on purpose (condenser water header drawn 300 mm east of where it was built, a DN80 riser drawn as DN100, a
  DN50 line not drawn, a DN200 line drawn but not built).
- `samples/scans-and-photos/plant-room-test-scan.e57` is a synthetic test scan of the 1-Architectural basement plant room
  with 25 pipes that are not in the model (not a real survey; its room surfaces are thinned more than its pipes to
  keep the file small).
- Lagged (insulated) pipes are measured over the lagging; pipes hidden behind others, flexible hoses, cable trays
  and ducts are not found. Check a real scan's pipe list before relying on it.

## Room from photos (Phase 13)

Photos of a room, taken from one spot in it while turning round, become the room's 3D model, its point cloud and its
floor plan.

- **Upload:** drop the photos (JPG, PNG, HEIC, WEBP; or a .zip of them) in the upload box as a new project and press
  **Generate 3D model**. The first step, *Build the room from the photos*, stitches them into a 360-degree panorama,
  finds the room's walls, floor and ceiling on it, and writes a DXF floor plan of the room (walls, room name, floor
  and ceiling levels) and an E57 point cloud (the panorama's colours on the room's surfaces). The floor plan becomes
  the model (walls, floor, ceiling; LOD 100-500, IFC export) and the point cloud is checked against it at once, so
  **Scan**, **Scan + model** and **Model** work as for a laser scan.
- **The Room from photos panel** (above the scan check) shows the panorama with the walls found on it (yellow: where
  the walls meet the floor, blue: the ceiling, red: corners), the room's size and how well the lines were found, and
  downloads: point cloud (E57, PLY), floor plan (DXF) and the panorama. **Camera height** and **Ceiling height**:
  enter them (a tape measure, once) and press *Build again*; the ceiling height makes the size exact. Without them a
  1.5 m camera height is assumed (sizes within a few per cent).
- **How it works** (`backend/app/services/photo_room.py`): photos in the order taken (EXIF time, else file
  name); each matched with the others (SIFT on contrast-enhanced grey) and the turn between them found from the
  matched view rays alone (the camera only turns); the lens from EXIF, corrected so the turns add up to one full turn;
  level from the vertical edges in the photos, the wall directions from the horizontal ones; the room box whose floor
  and ceiling lines sit on the panorama's strongest edges. A 2:1 360-degree photo (360 camera, phone photo sphere) is
  used as it is.
- **Taking the photos:** stand in the middle and turn on the spot (turn the phone round its lens), phone upright at
  eye height, 10-16 photos each overlapping the last by a third. Every photo must show where the wall meets the floor
  and the ceiling: use the phone's 0.5x lens, or take two rounds (tilted up, tilted down). Landscape photos with the
  normal lens show too little of the floor: the size then comes from the ceiling height.
- **Limits:** one rectangular room from one spot; furniture is not modelled (it shows as colour in the point cloud);
  doors and windows are not found; a wall whose floor and ceiling lines are both out of the photos is placed by its
  corners only.
- **Needs OpenCV:** the setup installs it.
- `samples/scans-and-photos/room-photos-test/` holds 12 synthetic test photos of a 5.20 x 3.80 m room, 2.75 m high (camera at
  1.48 m): uploaded as a new project they give about 5.3 x 3.9 x 2.8 m with the assumed 1.5 m camera height, and
  within 1 % with the ceiling height entered.

## First-time setup (on a new computer)

Nothing to do by hand: F5 in VS Code (or **Start Innoclique.bat**) runs `scripts\setup_innoclique.ps1` the first time. It:

- uses **Python 3.11** (the tested version), and installs it when it is missing (with `winget`, or from python.org,
  for this user only: no administrator rights needed);
- creates the server's Python environment `backend\.venv` (made again if it is broken, for example after
  copying the folder from another computer) and installs `requirements-lock.txt`, the exact tested package versions
  (OpenCV for room from photos, laspy/lazrs/pye57 for scans, ifcopenshell for IFC, PyMuPDF for PDF included);
- checks that every package and the server load (`check_install.py`); installs the Microsoft Visual C++ runtime if a
  library needs it;
- offers to download and install the free [ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter),
  needed only for `.dwg` files (Windows asks for permission). DXF, PDF and IFC need nothing extra.

It needs the internet the first time (about 300 MB of packages). The 3D model generator's page comes built in
`frontend\website\3d`; `.\scripts\setup_innoclique.ps1 -BuildPage` rebuilds it from `frontend\viewer-source\src` (needs Node.js 18+).
From GitHub: `git clone https://github.com/nelaballibharathreddy-source/Innoclique-Merged.git`, open the folder in VS Code, press F5.
A new computer starts with no projects: each computer keeps its own (see *Project data*).

## Test drawings

`samples/test-drawings/` holds 12 test buildings drawn for Innoclique (no client drawings): one folder per building
(DWG, DXF, PDF, IFC, and one office in mixed formats), and the same as one `.zip` each in
`Zips (one per building)`. Upload one folder or one `.zip` per new project; `READ ME FIRST.txt` lists the
project type to choose and what each model should show. The scripts that draw them are in
`samples/drawing-generators`.

## After changing code

- **Generator page** (`frontend/viewer-source/src`): the page in `frontend\website\3d` is the tested build. After changing the
  source, rebuild it into the site with `.\scripts\setup_innoclique.ps1 -BuildPage` (needs Node.js), then reload the browser.

- **Server** (`backend`, or the CAD vs Revit functions it uses): press F5 again (or run
  `.\scripts\start_innoclique.ps1`): it stops the running server first.
- **CAD vs Revit page:** change `frontend/website/index.html` and the same text in `frontend/website/innoclique_site.py`,
  as before. See `docs/website/README.md`.

## Tests

In VS Code: Terminal > Run Task > **Innoclique: run all tests**, or double-click `scripts\Run all tests.bat`. The results
go to `scripts\test_log.txt` (the JavaScript tests run when Node.js is installed). By hand:

```powershell
cd backend
.venv\Scripts\python -m pytest tests -q
```

## Project data

The generator keeps its projects in `backend/data` (not in Git, so client drawings never leave the
computer they were uploaded on; the one exception is the ready-made example above, from `demo_projects`). The server creates the folder on its first start. On the computer where the
project was merged, that folder is a link to the original project's data, so the same projects appear there.

## If "Extract vector geometry" is slow or seems stuck

Each PDF is now extracted in its own process, and the page shows which PDF it is on ("Batch 1: 7 of 25 PDF(s) done").
A PDF that crashes or runs too long is stopped, listed as failed with the reason, and the build carries on with the
rest; press Generate again to retry just those. Two optional settings (set them in the PowerShell window before
starting the server, e.g. `$env:INNOCLIQUE_EXTRACTION_WORKERS = 2`):

* `INNOCLIQUE_EXTRACTION_WORKERS` - PDFs extracted at the same time (default 6). Use 1-2 on a computer with little
  memory: one heavy plant drawing can need several GB.
* `INNOCLIQUE_PDF_TIMEOUT_SECONDS` - longest one PDF may take (default 1800 = 30 minutes).

The server's log (`backend\server_errors.txt`, or its window with `-Window`) also has one line per PDF
with its time, which shows where the time goes.

## Troubleshooting

- **F5 does nothing / "Configured debug type is not supported":** use **Ctrl+Shift+B** instead (or Terminal > Run Task >
  *Innoclique: run site*). F5's first entry ("Innoclique: run site") needs nothing but VS Code itself.
- **"The publisher could not be verified. Are you sure you want to run this software?"** when you double-click a
  .bat file: Windows asks this for files unzipped from a downloaded ZIP. Click **Run**. The first setup removes that
  mark from the project's files, so it asks only once (F5 in VS Code never asks). To avoid it completely: before
  unzipping, right-click the ZIP > Properties > tick **Unblock** > OK.
- **"running scripts is disabled on this system":** the VS Code entries and the .bat files already get round this; by
  hand use `powershell -ExecutionPolicy Bypass -File .\scripts\run_innoclique.ps1`.
- **The browser says "localhost refused to connect":** the server is still starting (wait for *Uvicorn running on
  http://127.0.0.1:8000* in the terminal, then refresh) or was stopped (press F5 again).
- **"Port 8000 is used by another program":** close that program, or restart the computer.
- **"An Application Control policy has blocked this file":** Windows Smart App Control blocked a library of the fresh
  copy. The server still starts (PDF drawings are then off). Turn Smart App Control off in Windows Security >
  App & browser control, then double-click **Set up Innoclique.bat**.
- **DWG files are not read:** install the free ODA File Converter (the setup offers it), or save the DWG as DXF.
- **The scan check stops at "Read the scan" when run under the Python debugger:** use the first F5 entry
  ("Innoclique: run site"), not the advanced debugger entry.
- **Anything else:** double-click **Set up Innoclique.bat** (sets the server up again from scratch), then press F5.
