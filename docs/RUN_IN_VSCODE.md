# Run Innoclique in VS Code (any Windows 10 or 11 laptop)

1. Unzip the project. In VS Code: **File > Open Folder** and pick the `Innoclique-Merged` folder (the one that
   holds `backend`, `frontend`, `scripts` and `README.md`). If VS Code asks whether you trust the folder, choose **Yes**.
2. Press **F5** (Run > Start Debugging, entry "Innoclique: run site"), or **Ctrl+Shift+B**.
   - **The first time** it sets everything up by itself in the terminal: Python 3.11 (installed if missing), the
     server's packages in the exact tested versions (about 300 MB, 5-10 minutes, needs the internet), a check that
     everything loads, and an offer to install the free ODA File Converter for DWG drawings (answer Y; Windows asks
     for permission).
   - It stops an Innoclique server that is already running (another copy, "Start Innoclique.bat").
   - It starts the server in the terminal and opens **http://localhost:8000** when it is ready
     (wait for `Uvicorn running on http://127.0.0.1:8000`).
3. Keep the terminal open while you use the site. **Ctrl+C** in the terminal (or the red square) stops it.

Scan to BIM: on the site open **3D Model**, create a project and upload the drawings (PDF, DWG, DXF or IFC; a whole
folder or a .zip works), press **Generate 3D model**, then under the 3D view: **Scan check > Upload a scan**. The scan
is placed on the model by itself and shown in **Scan + model** (not compared); press **Compare with the model** to
compare it (colours, pipes, report). The toolbar's **Scan** shows the point cloud, **Scan + model** the see-through model with
the scan, **Model** the solid model; the scan check panel lists the 7 steps and opens the validation report;
**BIM export and delivery** gives the IFC model, schedules and the delivery package.

**The ready-made Scan to BIM example:** the zip comes with the project **spurthi**, already made: its 3D model (from
43 DWG/DXF drawings, with the basement piping) and two scan checks (the plant-room scan and the architectural scan).
On the site open **3D Model** and click **spurthi**: the 3D view opens in **Scan + model** with the plant-room scan
(the see-through model, the pipes, the scan's points and the check's colours: Matches the scan, Off position, Not
found, Outside scanned area). Pick the architectural scan in the Scan check panel to see the whole building checked.
Its drawings are not in the zip, so it cannot be generated again (make a new project for your own files). The server
adds it the first time it starts; if you delete it, it stays deleted (delete
`backend\data\demo_projects_installed.json` and restart to get it back).

In your own projects an uploaded scan is placed on the model by itself and shown in Scan + model; Compare with the
model gives the results. Pipes in the model need the MEP piping drawing.
Test files: `samples\test-drawings` (12 test buildings), `samples\scans-and-photos` (test scans, the MEP piping drawing used for
pipes, test room photos). Projects stay on the computer they were made on (`backend\data`).

If Windows asks "The publisher could not be verified" when you double-click a .bat file, click Run (it is the
project's own file; Windows asks this for files unzipped from a downloaded ZIP; the first setup stops it asking).

Other ways to run it:
- **Start Innoclique.bat** / **Stop Innoclique.bat** (double-click): the same, with the server in the background.
- **Set up Innoclique.bat**: sets the server up again from scratch if something is broken.
- Terminal > Run Task: *Innoclique: run site*, *set up / repair*, *stop the server*, *run all tests*.

Do not use VS Code's Run button on a .py file, and do not use the second F5 entry ("debug the Python server") unless
you want to debug the server's code: under the Python debugger the scan check cannot start its worker process on
some computers. See *Troubleshooting* in README.md (in the project folder).
