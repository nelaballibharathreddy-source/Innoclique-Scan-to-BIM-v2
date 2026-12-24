# Innoclique (merged)

One page with both Innoclique tools, in the CAD vs Revit checker's look:

| Part | Folder | What it does |
|---|---|---|
| CAD vs Revit checker | `cad-revit/` | Compare, Deliverables, Contact |
| 3D model generator | `generator/` | Upload PDF, DWG, DXF or IFC files and get a 3D BIM model from LOD 100 to LOD 500 |

Both were brought in with their full Git history. The original repositories
(`innoclique-cad-revit-checker` and `Innoclique-2.0-Development`) were not changed.

## Run it

In VS Code: open this folder, run `.\setup_innoclique.ps1` once, then press F5 (see `RUN_IN_VSCODE.md`).

```powershell
.\start_innoclique.ps1
```

This starts **one server** in its own window (keep it open) and opens the site at **http://localhost:8000**:
the CAD vs Revit page, with the 3D model generator in its "3D model" section.

The menu's **3D Model** link scrolls to the generator's section, below Compare. The section shows the
generator's page (`/3d/?embed=1`) inside the CAD vs Revit page. The generator also opens on its own at `/3d/`.

## One server

`generator/backend` (FastAPI) is the only server.

| Address | Comes from |
|---|---|
| `/api/projects/...` | The 3D model generator: projects, uploads, models |
| `/api/convert-dwg`, `/api/dwg-engine`, `/api/ai/status`, `/api/ai/classify-layers` | The CAD vs Revit page's tools; `app/merged_site.py` calls `cad-revit/innoclique_site.py`'s own functions |
| Everything else (`/`, `/3d/`, `/vendor/...`) | The files in `cad-revit/` |

The server listens on this computer only (127.0.0.1). `cad-revit/innoclique_site.py` still runs on its own, as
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
  - its page is built into `cad-revit/3d/`;
  - it has the CAD vs Revit site's header, menu, footer, font and colours.

  Its features are unchanged.

## Scan check (Phase 10)

On the 3D model page, under the viewer: **Scan check**. Upload a site scan (E57, LAS, LAZ, PLY, PCD, PTS or XYZ;
scans added with "Add files" are taken too) and press **Compare with the model**. The server reads the scan
(`generator/backend/app/services/scan_io.py`), works out its units and up direction, places it on the model
automatically (or uses the file's own coordinates) and checks every element (`scan_validation.py`): matches,
off its drawn position or size, partly seen, not found, or outside the scanned area; and it lists what the scan
shows that the model does not have. The result can colour the model and show the scan points coloured by their
distance to the model, and comes as a validation report (HTML) and a CSV.

- E57, LAS, PLY, PCD and text scans need nothing extra. LAZ (compressed LAS) needs `laspy` and `lazrs`:
  double-click **Install scan support** once (it also installs `pye57`, used for E57 files when present).
- `cad-revit/samples/synthetic-test-scan_1-Architectural.e57` is a test scan made from the 1-Architectural model
  with planted errors (not a real survey), to try the check.
- Results are kept in `generator/backend/data/projects/<id>/artifacts/scan_check/<scan id>/`.
- The check runs in a separate process, so the site stays usable while it works. The 3D views draw only while
  you use them (and when something in them changes) and pause when scrolled out of sight, so they do not hold
  the processor while a check or a model build is running.

## First-time setup (on a new computer)

Needs **Python 3.11** and **Node.js 18 or newer** (and Git to download the project). In PowerShell:

```powershell
git clone https://github.com/Rishiram8566/Innoclique-Merged.git
cd Innoclique-Merged
.\setup_innoclique.ps1
.\start_innoclique.ps1
```

Without Git: on the GitHub page choose **Code > Download ZIP**, unzip it, and run the two scripts in that folder.

- `setup_innoclique.ps1` (once) creates the server's Python environment (`generator\backend\.venv`), installs
  the packages, and builds the 3D model generator's page. It takes a few minutes the first time.
- If Windows says *running scripts is disabled*, run each script as
  `powershell -ExecutionPolicy Bypass -File .\setup_innoclique.ps1` (and the same for `start_innoclique.ps1`).
- Uploading `.dwg` files needs the free [ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter)
  (both tools use it). DXF, PDF and IFC need nothing extra.
- A new computer starts with no projects: each computer keeps its own (see *Project data*).

## Test drawings

`test-drawings/` holds 12 test buildings drawn for Innoclique (no client drawings): one folder per building
(DWG, DXF, PDF, IFC, and one office in mixed formats), and the same as one `.zip` each in
`Zips (one per building)`. Upload one folder or one `.zip` per new project; `READ ME FIRST.txt` lists the
project type to choose and what each model should show. The scripts that draw them are in
`generator/test_drawings`.

## After changing code

- **Generator page** (`generator/frontend/src`): rebuild it into the site, then reload the browser.

  ```powershell
  cd generator\frontend
  npm run build
  ```

- **Server** (`generator/backend`, or the CAD vs Revit functions it uses): close its window and run
  `.\start_innoclique.ps1` again.
- **CAD vs Revit page:** change `cad-revit/index.html` and the same text in `cad-revit/innoclique_site.py`,
  as before. See `cad-revit/README.md`.

## Tests

```powershell
cd cad-revit
node test_alignment_transform.js
node test_registration.js
node test_layer_selection.js
node test_calibration.js
node test_v29_precision.js
node test_3d_blueprint.js
cd ..\generator\backend
.venv\Scripts\python -m pytest -q
```

## Project data

The generator keeps its projects in `generator/backend/data` (not in Git, so client drawings never leave the
computer they were uploaded on). The server creates the folder on its first start. On the computer where the
project was merged, that folder is a link to the original project's data, so the same projects appear there.

## If "Extract vector geometry" is slow or seems stuck

Each PDF is now extracted in its own process, and the page shows which PDF it is on ("Batch 1: 7 of 25 PDF(s) done").
A PDF that crashes or runs too long is stopped, listed as failed with the reason, and the build carries on with the
rest; press Generate again to retry just those. Two optional settings (set them in the PowerShell window before
starting the server, e.g. `$env:INNOCLIQUE_EXTRACTION_WORKERS = 2`):

* `INNOCLIQUE_EXTRACTION_WORKERS` - PDFs extracted at the same time (default 6). Use 1-2 on a computer with little
  memory: one heavy plant drawing can need several GB.
* `INNOCLIQUE_PDF_TIMEOUT_SECONDS` - longest one PDF may take (default 1800 = 30 minutes).

The server window also logs one line per PDF with its time, which shows where the time goes.
