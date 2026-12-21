# BCA Test Model IFC Check & Repair (BETA)

Provided by BCA for CORENET X test models. Checks IFC4 test models for CORENET X test scenarios and common concepts, repairs known Revit export problems, and lists what must be fixed in the model. Everything runs in the browser; IFC files are not uploaded or stored anywhere.

Use it in Chrome or Edge (other browsers get the results as a zip download).

## What it does per file
1. IFC4 check (full IFC4 schema and where-rules, IfcOpenShell 0.8.5).
2. Repairs, planned in this order and written once:
   - **B** – removes empty container elements (IfcStair, IfcRamp, IfcRoof, IfcCurtainWall, IfcElementAssembly with no shape and no parts with shape), with their links, property sets and type if unused.
   - **C** – removes space boundaries with no related element, with their connection geometry.
   - **D** – element linked to a type of a different kind (any IFC class): the type follows the element, e.g. IfcSlab → IfcSlabType (keeps name, Tag, property sets); adds a new type if the original type is shared. Not applied when the element or type line itself is malformed – those are listed for a manual fix.
   - **A** – removes shape data not used by any element, type or shape aspect.
3. IFC4 check again. If any new error appears, or either check could not finish, the file is left unchanged.
4. Before/after check: every object and type is compared before and after the repair (class, name, type, property sets and quantities including those from the type, materials, containment, parts, groups, placement and shape). Only the intended changes are allowed: empty elements removed (B, checked again on their own: no shape, an empty container or part of one), space boundaries removed (C), a type changing class (D) and unused shape data removed (A). Anything else, and the file is left unchanged.
5. Untouched lines of the file stay byte-for-byte the same.

## Safety
- Each saved file is checked for its full size; a file that cannot be saved is removed (never left empty) and shown as "Not saved".
- A file that stops the tool, or takes longer than 15 minutes, is marked "Not checked (tool stopped)"; the tool restarts and carries on with the rest.
- Files over 50 MB run last, one at a time, with a single worker, so two large models are never held in memory together.

## Output
- `<Folder>_repaired` – complete set: repaired files end with `_repaired.ifc`, files with nothing to repair are copied unchanged. Existing folders are never overwritten.
- `<Folder> - To fix manually.xlsx` – what must be fixed in the model and exported again.
- `<Folder> - Repair log.xlsx` – what the tool changed in each file.
- Both reports start with a line naming the tool version and run time; the table header is on row 3.

## Changes
- 0.4.0 (engine 0.3.0) – before/after check of every object and type, removals re-checked on their own; large files (over 50 MB) run last, one at a time.
- 0.3.2 (engine 0.2.1) – a file is never repaired or called clean unless the IFC4 check finished before and after; a repaired file is kept only after every step passed (otherwise nothing is saved and the file is left unchanged); a repair step that fails is undone completely; a split type keeps its property sets; nested parts are checked before an empty element is removed; an empty property outside any property set is reported instead of stopping the check; output names never clash; the Repair log counts only repairs that were applied and saved, and shows the engine version; memory freed after each file.
- 0.3.1 – safe save (retry, size check, no empty files); recovery when a file stops the tool, with a 15-minute limit per file; "left unchanged" files counted under "Needs manual fix"; report tool line moved above the table.

## Files
- `index.html` – the tool; `feasibility.html` – the earlier browser test page
- `app/bca_ifc_repair.py` – check/repair engine; `app/worker.js` – background worker
- `pyodide/` – Pyodide 0.29.5 core (Python 3.13), from npm `pyodide@0.29.5` (MPL-2.0)
- `wheels/ifcopenshell-0.8.5-…wasm32.whl` – IfcOpenShell browser build, from github.com/IfcOpenShell/wasm-wheels (LGPL-3.0)
- `wheels/` others – micropip, packaging, typing_extensions, pytest (+ iniconfig, pluggy, pygments) from PyPI; pytest is used by the IFC4 rule check
- `vendor/` – SheetJS 0.18.5 (Apache-2.0), JSZip 3.10.1 (MIT), IBM Plex Sans / Mono fonts (SIL OFL 1.1)

Questions: ho_kah_chun@bca.gov.sg
