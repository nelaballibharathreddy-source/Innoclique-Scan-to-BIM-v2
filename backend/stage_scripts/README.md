# Stage scripts

The older stage-5 command-line tools of the 3D model generator (geometry extraction, evidence, heights). The site
does not need you to run them: **Generate 3D model** runs the steps itself (it calls
`run_stage5_3_3_source_evidence_project.py` from here).

Run one by hand from the `backend` folder, with the server's Python:

```powershell
cd backend
.venv\Scripts\python stage_scripts\run_stage5_2_17_evidence_geometry_association.py --project-id <project id>
```

`stage_script_args.py` holds the arguments they share. `run_stage5_extraction.ps1` calls the extraction route of a
running server in batches.
