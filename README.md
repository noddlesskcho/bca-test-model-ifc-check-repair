# BCA Test Model IFC Check & Repair (BETA)

For BCA work only. Runs fully in the browser; IFC files are not uploaded.

Current page: feasibility test (full IFC4 check in the browser).

Bundled (self-hosted, no CDN):
- `pyodide/` – Pyodide 0.29.5 core (Python 3.13), from npm package `pyodide@0.29.5` (MPL-2.0)
- `wheels/ifcopenshell-0.8.5-cp313-cp313-pyodide_2025_0_wasm32.whl` – IfcOpenShell 0.8.5 browser build, from github.com/IfcOpenShell/wasm-wheels (LGPL-3.0)
- `wheels/` other files – micropip, packaging, typing_extensions, pytest (+ iniconfig, pluggy, pygments) from PyPI; pytest is used by the IFC4 rule check

Questions: ho_kah_chun@bca.gov.sg
