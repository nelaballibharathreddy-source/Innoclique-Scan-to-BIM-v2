# Old tests

One-off checks from the stage-5 development. Most need data files that are not in the project, so they are not
part of the test run (the server's tests are in `backend/tests`). To run one, from the `backend` folder:

```powershell
cd backend
.venv\Scripts\python -m pytest old_tests\test_stage5_3_builder.py -q
```
