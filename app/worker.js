/* BCA Test Model IFC Check & Repair – background worker.
   Loads Python (Pyodide) + ifcopenshell from this site, then checks/repairs one file per message. */
const V = (new URL(self.location.href)).searchParams.get('v') || '0';
const BASE = new URL('../', self.location.href).href;
const WHEELS = ["iniconfig-2.3.1-py3-none-any.whl", "micropip-0.11.1-py3-none-any.whl",
  "packaging-26.2-py3-none-any.whl", "pluggy-1.7.0-py3-none-any.whl", "pygments-2.21.0-py3-none-any.whl",
  "pytest-9.2.0-py3-none-any.whl", "typing_extensions-4.16.0-py3-none-any.whl"];
const IOS = "ifcopenshell-0.8.5-cp313-cp313-pyodide_2025_0_wasm32.whl";
let py = null;

async function fetchBytes(u) {
  const r = await fetch(u);
  if (!r.ok) throw new Error('Could not load ' + u.split('/').pop() + ' (' + r.status + ')');
  return new Uint8Array(await r.arrayBuffer());
}

async function init() {
  importScripts(BASE + 'pyodide/pyodide.js');
  py = await loadPyodide({ indexURL: BASE + 'pyodide/' });
  for (const w of WHEELS) py.unpackArchive(await fetchBytes(BASE + 'wheels/' + w), 'wheel');
  py.FS.writeFile('/tmp/' + IOS, await fetchBytes(BASE + 'wheels/' + IOS));
  await py.runPythonAsync(`
import sys, types
_sql = types.ModuleType('ifcopenshell.sql')
class sqlite:
    def __init__(self, *a, **k): raise RuntimeError('SQLite IFC files are not supported in this tool')
class sqlite_entity: pass
_sql.sqlite = sqlite; _sql.sqlite_entity = sqlite_entity
sys.modules['ifcopenshell.sql'] = _sql
import micropip
await micropip.install('emfs:/tmp/${IOS}', deps=False)
`);
  py.FS.mkdirTree('/home/pyodide/app');
  py.FS.writeFile('/home/pyodide/app/bca_ifc_repair.py', await fetchBytes(BASE + 'app/bca_ifc_repair.py?v=' + V));
  await py.runPythonAsync(`
import sys, json, os, shutil
sys.path.insert(0, '/home/pyodide/app')
import bca_ifc_repair as R
def run_file(name, repair):
    d = open('/tmp/in.ifc', 'rb').read()
    work = '/tmp/work'
    shutil.rmtree(work, ignore_errors=True); os.makedirs(work)
    try:
        r = R.process(d, name, repair, work)
    except Exception as e:
        r = {'file': name, 'status': 'error', 'output': None, 'manual': [('', 'The tool could not check this file: ' + str(e)[:200], 'Please contact the BCA team.')], 'log': [], 'before': None, 'after': None, 'counts': {}}
    out = r.pop('output', None)
    if out:
        open('/tmp/out.ifc', 'wb').write(out)
    elif os.path.exists('/tmp/out.ifc'):
        os.remove('/tmp/out.ifc')
    r['has_output'] = bool(out)
    return json.dumps(r, default=str)
`);
  return py.runPython('R.ENGINE_VERSION');
}

self.onmessage = async (ev) => {
  const m = ev.data;
  try {
    if (m.cmd === 'init') {
      const t = performance.now();
      const ver = await init();
      self.postMessage({ cmd: 'ready', engine: ver, seconds: (performance.now() - t) / 1000 });
    } else if (m.cmd === 'file') {
      py.FS.writeFile('/tmp/in.ifc', new Uint8Array(m.bytes));
      const res = JSON.parse(py.globals.get('run_file')(m.name, m.repair));
      let out = null;
      if (res.has_output) out = py.FS.readFile('/tmp/out.ifc');
      self.postMessage({ cmd: 'done', id: m.id, res, out }, out ? [out.buffer] : []);
    }
  } catch (e) {
    self.postMessage({ cmd: 'error', id: m.id, message: String(e).slice(0, 500) });
  }
};
