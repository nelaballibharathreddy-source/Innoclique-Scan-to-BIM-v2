
import { useEffect, useMemo, useRef, useState } from 'react';
import type { DragEvent } from 'react';
import ModelViewer3D, { OpenSavedProject, ShowcaseModel } from './ModelViewer3D';
import type { LOD, ShowcaseSummary } from './ModelViewer3D';
import AutoModelPanel from './AutoModelPanel';
import {
  ArrowRight,
  Boxes,
  Building2,
  Check,
  ChevronDown,
  CloudUpload,
  Droplets,
  Factory,
  FolderOpen,
  Landmark,
  Plus,
  RadioTower,
  Search,
  Waves,
  X,
  Zap
} from 'lucide-react';

const API = '/api';               // the same server as the page
// Innoclique's own sample: an office building it generated from an IFC file (samples/drawing-generators/make_office_ifc.py).
const SHOWCASE_URL = 'showcase/sample-building.json';
// Files the upload takes (the server unpacks a .zip, and explains why .rvt / .rfa cannot be read).
// drawings, CAD/BIM files, a .zip, site scans, and photos of a room (built into the room's model)
const DRAWING_FILE = /\.(pdf|dwg|dxf|ifc|zip|rvt|rfa|jpe?g|png|heic|heif|webp|tiff?|e57|las|laz|ply|pcd|pts|xyz)$/i;

// A file's path inside the folder it came from: chosen folders carry it, dropped folders get it from their entries.
const DROPPED_PATH = new WeakMap<File, string>();
const relativePath = (file: File) => file.webkitRelativePath || DROPPED_PATH.get(file) || file.name;

// Every file in a dropped folder, its subfolders included.
async function readEntry(entry: FileSystemEntry): Promise<File[]> {
  if (entry.isFile) {
    return new Promise(resolve => (entry as FileSystemFileEntry).file(file => {
      DROPPED_PATH.set(file, entry.fullPath.replace(/^\//, ''));
      resolve([file]);
    }, () => resolve([])));
  }
  const reader = (entry as FileSystemDirectoryEntry).createReader();
  const children: FileSystemEntry[] = [];
  for (;;) {        // readEntries gives at most about 100 entries a call: read until it gives none
    const batch = await new Promise<FileSystemEntry[]>(resolve => reader.readEntries(resolve, () => resolve([])));
    if (!batch.length) break;
    children.push(...batch);
  }
  return (await Promise.all(children.map(readEntry))).flat();
}

type Project = {
  id: string;
  name: string;
  project_type: string;
  status: string;
  drawings: {
    id: string;
    filename: string;
    size_bytes: number;
    processing_status: string;
  }[];
  models?: { id: string; filename: string; model_type: string }[];
  photos?: { id: string; filename: string; size_bytes?: number }[];   // photos of a room (room from photos)
};

const PROJECT_TYPES: { value: string; label: string }[] = [
  { value: 'building', label: 'Building' },
  { value: 'industrial_plant', label: 'Industrial plant' },
  { value: 'power_station', label: 'Power station' },
  { value: 'water_dam', label: 'Water dam' },
  { value: 'telecom_tower', label: 'Cell / telecom tower' },
  { value: 'bridge', label: 'Bridge / infrastructure' },
  { value: 'water_treatment', label: 'Water treatment plant' },
  { value: 'other_civil', label: 'Other civil project' },
];

const typeIcon = (type: string, size = 18) => {
  const Icon = { industrial_plant: Factory, power_station: Zap, water_dam: Waves, telecom_tower: RadioTower,
    bridge: Landmark, water_treatment: Droplets, other_civil: Boxes }[type] ?? Building2;
  return <Icon size={size} />;
};

const fileCount = (p: Project) => (p.drawings?.length ?? 0) + (p.models?.length ?? 0) + (p.photos?.length ?? 0);
const describe = (p: Project) =>
  `${p.project_type.replace(/_/g, ' ')} · ${p.drawings?.length ?? 0} PDF(s)`
  + (p.models?.length ? ` · ${p.models.length} CAD/BIM file(s)` : '')
  + (p.photos?.length ? ` · ${p.photos.length} photo(s)` : '');

const LODS: LOD[] = ['100', '200', '300', '400', '500'];
const LOD_CAPTION: Record<LOD, string> = {
  '100': 'Structure: the column grid of every floor.',
  '200': 'Floor slabs and the roof are added.',
  '300': 'Walls, glazing and doors: the building as drawn.',
  '400': 'Facade detail: mullions, fins and trims.',
  '500': 'Fit-out: desks, roof-top plant and real materials.',
};

// The Senoryx logo, as on the CAD/Revit site (served next to this page).
const LOGO = 'senoryx-logo.webp';

// Shown inside the CAD/Revit page (its "3D model" section): that page gives the header, title and footer.
const EMBEDDED = new URLSearchParams(window.location.search).has('embed');

// In the CAD/Revit page, ask it to scroll to a point of this view (the page scrolls, not this frame).
function scrollInPage(element: HTMLElement | null) {
  if (!element) return;
  if (EMBEDDED) {
    window.parent.postMessage({ type: 'innoclique-3d-scroll', top: element.getBoundingClientRect().top + window.scrollY },
      window.location.origin);
  } else {
    element.scrollIntoView({ behavior: 'smooth' });
  }
}

// Opened from the CAD vs Revit page's "Generate 3D model" button (3d/?embed=1&project=<id>): that project is opened
// as soon as the project list has loaded, and its model (or the run building it) is shown.
let OPEN_PROJECT = new URLSearchParams(window.location.search).get('project');

const formatDetail = (detail: unknown) =>
  typeof detail === 'string' ? detail : detail ? JSON.stringify(detail) : '';

export default function App() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [active, setActive] = useState<Project | null>(null);
  const [mode, setMode] = useState<'new' | 'existing'>('new');
  const [name, setName] = useState('');
  const [projectType, setProjectType] = useState('building');
  const [files, setFiles] = useState<File[] | null>(null);
  // Where the files came from: a folder or .zip names the new project; files in a folder that are not drawings
  // are left out and counted.
  // `subfolders`: how many folders directly inside the chosen one hold drawings (more than one may mean several
  // buildings, which belong in separate projects).
  const [source, setSource] = useState<{ name: string; skipped: number; subfolders: number } | null>(null);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [stage, setStage] = useState('');
  // Bumped when the automatic pipeline finishes so the 3D model reloads.
  const [modelVersion, setModelVersion] = useState(0);
  // Bumped when this page starts a run, so the progress panel picks it up.
  const [runNonce, setRunNonce] = useState(0);
  const [engine, setEngine] = useState<'checking' | 'online' | 'offline'>('checking');
  const [menuOpen, setMenuOpen] = useState(false);
  const [search, setSearch] = useState('');
  const [dragging, setDragging] = useState(false);
  const [showcaseLod, setShowcaseLod] = useState<LOD>('500');
  const [showcase, setShowcase] = useState<ShowcaseSummary | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);

  // Inside the CAD/Revit page: tell it this view's height, so its section always fits the content.
  useEffect(() => {
    if (!EMBEDDED) return;
    document.body.classList.add('embedded');
    const send = () => window.parent.postMessage(
      { type: 'innoclique-3d-height', height: document.body.scrollHeight }, window.location.origin);
    const observer = new ResizeObserver(send);
    observer.observe(document.body);
    send();
    return () => observer.disconnect();
  }, []);

  // Set when the project list could not be loaded, so the list never claims there are no projects
  // just because the server was busy or down; the list is retried until it loads.
  const [listError, setListError] = useState<string | null>(null);
  const retryTimer = useRef<number | null>(null);

  async function refresh(): Promise<Project[] | null> {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(`${API}/projects`, { signal: controller.signal });
      if (!response.ok) throw new Error('API unavailable');
      const all: Project[] = await response.json();
      setProjects(all);
      setListError(null);
      setEngine('online');
      return all;
    } catch {
      setEngine('offline');
      setListError('Could not load your projects: the server is busy or not running. Retrying automatically…');
      if (retryTimer.current === null) {
        retryTimer.current = window.setTimeout(() => {
          retryTimer.current = null;
          refresh();
        }, 5000);
      }
      return null;
    } finally {
      window.clearTimeout(timeout);
    }
  }

  useEffect(() => {
    refresh();
    return () => {
      if (retryTimer.current !== null) window.clearTimeout(retryTimer.current);
    };
  }, []);

  // The project named in the page address (see OPEN_PROJECT), once the list has it.
  useEffect(() => {
    if (!OPEN_PROJECT) return;
    const project = projects.find(p => p.id === OPEN_PROJECT);
    if (project) {
      OPEN_PROJECT = null;
      openProject(project);
    }
  }, [projects]);

  // Close the projects menu on a click outside it or on Escape.
  useEffect(() => {
    if (!menuOpen) return;
    const onDown = (event: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(event.target as Node)) setMenuOpen(false);
    };
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setMenuOpen(false); };
    window.addEventListener('mousedown', onDown);
    window.addEventListener('keydown', onKey);
    return () => { window.removeEventListener('mousedown', onDown); window.removeEventListener('keydown', onKey); };
  }, [menuOpen]);

  const scrollToWorkspace = () => window.setTimeout(() => scrollInPage(document.getElementById('workspace')), 120);

  function openProject(project: Project) {
    setActive(project);
    setMode('existing');
    setMenuOpen(false);
    scrollToWorkspace();
  }

  // The one action: create the project (or use the chosen one), upload the files, and start building the model.
  async function uploadAndGenerate() {
    if (!files?.length) {
      setMessage('Choose or drop your drawings first.');
      return;
    }
    setBusy(true);
    setMessage('');
    try {
      let project = mode === 'existing' ? active : null;
      if (mode === 'existing' && !project) throw new Error('Pick the project to add these files to.');
      if (!project) {
        setStage('Creating the project…');
        const first = (source?.name || files[0].name).replace(/\.[^.]+$/, '').replace(/[_-]+/g, ' ').trim();
        const response = await fetch(`${API}/projects`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: name.trim() || first || 'New project', project_type: projectType })
        });
        if (!response.ok) throw new Error('Could not create the project.');
        project = (await response.json()) as Project;
      }

      setStage(`Uploading ${files.length} file(s)…`);
      const body = new FormData();
      Array.from(files).forEach(file => body.append('files', file));
      const uploaded = await fetch(`${API}/projects/${project.id}/drawings`, { method: 'POST', body });
      const result = await uploaded.json();
      if (!uploaded.ok) throw new Error(formatDetail(result.detail ?? result) || 'Upload failed.');
      const rejected = result.rejected?.length
        ? ` Not added: ${result.rejected.map((r: { filename: string; reason: string }) => `${r.filename} (${r.reason})`).join('; ')}`
        : '';
      if (!result.accepted?.length) throw new Error(`No file was added.${rejected}`);

      setStage('Starting the 3D model…');
      const started = await fetch(`${API}/projects/${project.id}/auto-model`, { method: 'POST' });
      if (!started.ok && started.status !== 409) {
        const detail = await started.json().catch(() => ({}));
        throw new Error(formatDetail(detail?.detail) || 'Could not start the model.');
      }

      const all = await refresh();
      setActive(all?.find(p => p.id === project!.id) ?? project);
      setMode('existing');
      setRunNonce(n => n + 1);
      setFiles(null);
      setSource(null);
      setName('');
      ['file-input', 'folder-input'].forEach(id => {
        const input = document.getElementById(id) as HTMLInputElement | null;
        if (input) input.value = '';
      });
      setMessage(`${result.accepted.length} file(s) added.${rejected}`);
      scrollToWorkspace();
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'Something went wrong.');
    } finally {
      setBusy(false);
      setStage('');
    }
  }

  // Take chosen or dropped files: the drawings among them (a .zip is unpacked by the server). A folder, or a
  // single .zip, also gives the new project its name.
  function choose(list: File[], folder?: string) {
    const kept = list.filter(file => DRAWING_FILE.test(file.name));
    const zip = kept.length === 1 && /\.zip$/i.test(kept[0].name) ? kept[0].name : undefined;
    const subfolders = new Set(kept.map(file => {
      const parts = relativePath(file).split('/');
      return parts.length >= 3 ? parts[1] : '';
    })).size;
    setFiles(kept.length ? kept : null);
    setSource(kept.length ? { name: folder || zip || '', skipped: list.length - kept.length, subfolders } : null);
    setMessage(list.length && !kept.length
      ? `No drawings among the ${list.length} file(s): choose PDF, DWG, DXF or IFC files, photos of a room, a folder of them, or a .zip.` : '');
    // A folder or .zip is one building: start a new project named after it, unless a project to add to is chosen.
    if (kept.length && (folder || zip)) {
      if (mode === 'existing' && !active) setMode('new');
      if (!name.trim()) setName((folder || zip || '').replace(/\.zip$/i, '').replace(/_+/g, ' ').trim());
    }
  }

  // Files or folders dropped on the upload area are taken like files chosen with the buttons.
  const onDrop = async (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragging(false);
    // Entries must be read during the event itself, before any await.
    const entries = Array.from(event.dataTransfer.items ?? [])
      .map(item => (item.kind === 'file' ? item.webkitGetAsEntry?.() : null))
      .filter((entry): entry is FileSystemEntry => !!entry);
    const dropped = Array.from(event.dataTransfer.files ?? []);
    if (entries.some(entry => entry.isDirectory)) {
      const found = (await Promise.all(entries.map(readEntry))).flat();
      choose(found, entries.length === 1 ? entries[0].name : undefined);
    } else if (dropped.length) {
      choose(dropped);
    }
  };
  const pickedTypes = useMemo(() => {
    const counts = new Map<string, number>();
    Array.from(files ?? []).forEach(file => {
      const ext = (file.name.split('.').pop() ?? 'file').toUpperCase();
      counts.set(ext, (counts.get(ext) ?? 0) + 1);
    });
    return [...counts.entries()];
  }, [files]);

  const shown = useMemo(() => {
    const words = search.trim().toLowerCase();
    return words
      ? projects.filter(p => `${p.name} ${p.project_type.replace(/_/g, ' ')}`.toLowerCase().includes(words))
      : projects;
  }, [projects, search]);

  return (
    <>
      <header className="site-header">
        <div className="shell header-inner">
          <a className="brand" href="/#top" aria-label="Senoryx home">
            <img src={LOGO} alt="Senoryx" height={38} />
          </a>

          <nav className="site-links" aria-label="Innoclique">
            <a href="/#compare">Compare</a>
            <a href="/3d/" className="on" aria-current="page">3D Model</a>
            <a href="/#deliverables">Deliverables</a>
          </nav>

          <div className="header-right">
            <span className={`engine ${engine}`} title={engine === 'offline'
              ? 'The model engine (server on port 8000) is not answering' : 'Connected to the model engine'}>
              <i /> <span>{engine === 'offline' ? 'Offline' : engine === 'online' ? 'Online' : 'Connecting'}</span>
            </span>

            <div className="menu" ref={menuRef}>
              <button className="btn-quiet" onClick={() => setMenuOpen(open => !open)} aria-expanded={menuOpen}>
                <FolderOpen size={16} /> My projects <b>{projects.length}</b> <ChevronDown size={15} />
              </button>
              {menuOpen && (
                <div className="menu-panel" role="dialog" aria-label="Your projects">
                  <div className="search">
                    <Search size={15} />
                    <input autoFocus value={search} onChange={e => setSearch(e.target.value)} placeholder="Search projects" />
                  </div>
                  <div className="menu-list">
                    {projects.length === 0 ? (
                      <div className="empty small">{listError ?? 'No projects yet. Upload drawings to create one.'}</div>
                    ) : shown.length === 0 ? (
                      <div className="empty small">No project matches “{search}”.</div>
                    ) : shown.map(project => (
                      <button key={project.id} className={`menu-item ${active?.id === project.id ? 'on' : ''}`}
                        onClick={() => openProject(project)}>
                        <span className="menu-icon">{typeIcon(project.project_type, 16)}</span>
                        <span className="menu-text"><strong>{project.name}</strong><small>{describe(project)}</small></span>
                        {active?.id === project.id && <Check size={16} />}
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
            <a className="scan-btn" href="/#contact">Send us a scan</a>
          </div>
        </div>
      </header>

      <main className="shell" id="top">
        <section className="hero">
          <div className="hero-copy">
            <span className="kicker">PDF · DWG · DXF · IFC <ArrowRight size={13} /> 3D BIM</span>
            <h1>
              Upload your drawings.
              <br />
              <span className="accent">Get a 3D model.</span>
            </h1>
            <p className="lead">
              Innoclique reads floor plans, CAD files and Revit exports and builds the BIM model for you,
              from LOD 100 to LOD 500.
            </p>

            <div className="upload-card">
              <div className="tabs" role="tablist">
                <button role="tab" aria-selected={mode === 'new'} className={mode === 'new' ? 'on' : ''}
                  onClick={() => setMode('new')}><Plus size={15} /> New project</button>
                <button role="tab" aria-selected={mode === 'existing'} className={mode === 'existing' ? 'on' : ''}
                  onClick={() => setMode('existing')} disabled={!projects.length}><FolderOpen size={15} /> Add to a project</button>
              </div>
              <OpenSavedProject />

              <div
                className={`dropzone ${dragging ? 'drag' : ''} ${files?.length ? 'has-files' : ''}`}
                onDragOver={e => { e.preventDefault(); setDragging(true); }}
                onDragLeave={() => setDragging(false)}
                onDrop={onDrop}
                // A click anywhere in the box opens the file window, not only on the "browse" link.
                onClick={e => {
                  if (!(e.target as HTMLElement).closest('label, input, button')) {
                    (document.getElementById('file-input') as HTMLInputElement | null)?.click();
                  }
                }}
              >
                <input id="file-input" type="file" multiple
                  accept="application/pdf,.pdf,.dxf,.dwg,.ifc,.zip,application/zip,application/x-zip-compressed,.rvt,image/*,.jpg,.jpeg,.png,.heic,.heif,.webp,.e57,.las,.laz,.ply,.pcd,.pts,.xyz"
                  onChange={e => choose(Array.from(e.target.files ?? []))} />
                {/* a whole folder, for example one building's plans (webkitdirectory is not in React's types) */}
                <input id="folder-input" type="file" multiple ref={el => el?.setAttribute('webkitdirectory', '')}
                  onChange={e => {
                    const list = Array.from(e.target.files ?? []);
                    choose(list, list[0]?.webkitRelativePath.split('/')[0] || undefined);
                  }} />
                <span className="drop-icon"><CloudUpload size={24} /></span>
                {files?.length ? (
                  <div className="drop-text">
                    <strong>{/\.zip$/i.test(source?.name ?? '') ? `${source?.name} ready (unpacked on upload)`
                      : `${files.length} file(s) ready${source?.name ? ` from ${source.name}` : ''}`}</strong>
                    <span className="picked">{pickedTypes.map(([ext, n]) => <em key={ext}>{n} × {ext}</em>)}</span>
                    <span className="names">
                      {files.slice(0, 4).map(file => file.name).join(' · ')}{files.length > 4 ? ` and ${files.length - 4} more` : ''}
                    </span>
                    {source?.skipped ? <span>{source.skipped} other file(s) left out (not drawings)</span> : null}
                    {source && source.subfolders > 1 ? (
                      <span className="warn-line">
                        These come from {source.subfolders} different subfolders. One project is one building: if they
                        are different buildings, choose one subfolder (or one .zip) per project.
                      </span>
                    ) : null}
                  </div>
                ) : (
                  <div className="drop-text">
                    <strong>{dragging ? 'Drop them here' : 'Drop your drawings, a folder or a .zip here'}</strong>
                    <span>
                      or <label htmlFor="file-input" className="link">choose files</label> (pick several with Ctrl)
                      {' · '}<label htmlFor="folder-input" className="link">choose a folder</label> · PDF, DWG, DXF, IFC, ZIP · or 10-16 photos of a room taken from its middle
                    </span>
                  </div>
                )}
                {files?.length ? (
                  <button className="icon-btn" onClick={() => { setFiles(null); setSource(null); }}
                    aria-label="Clear the chosen files"><X size={16} /></button>
                ) : null}
              </div>

              {mode === 'new' ? (
                <div className="fields">
                  <input value={name} onChange={e => setName(e.target.value)}
                    placeholder="Project name (optional)" aria-label="Project name" />
                  <select value={projectType} onChange={e => setProjectType(e.target.value)} aria-label="Project type">
                    {PROJECT_TYPES.map(t => <option key={t.value} value={t.value}>{t.label}</option>)}
                  </select>
                </div>
              ) : (
                <div className="fields one">
                  <select value={active?.id ?? ''} aria-label="Project"
                    onChange={e => setActive(projects.find(p => p.id === e.target.value) ?? null)}>
                    <option value="">Add these files to which of your projects?</option>
                    {projects.map(p => <option key={p.id} value={p.id}>{p.name} · {fileCount(p)} file(s)</option>)}
                  </select>
                </div>
              )}

              {mode === 'existing' && !active && files?.length ? (
                <div className="note small">
                  Pick the project to add these files to, or switch to <b>New project</b> to make a new one from them.
                </div>
              ) : null}
              <button className="cta" onClick={uploadAndGenerate} disabled={busy || !files?.length || (mode === 'existing' && !active)}>
                {busy ? <><span className="loader light" /> {stage || 'Working…'}</> : <>Generate 3D model <ArrowRight size={18} /></>}
              </button>
              {message && <div className="message">{message}</div>}
              <p className="fine">A Revit .rvt file cannot be read directly: export it to IFC first (File › Export › IFC).</p>
            </div>

            <ul className="checks">
              <li><Check size={15} /> PDF, DWG, DXF and IFC</li>
              <li><Check size={15} /> Many files, a folder or a .zip</li>
              <li><Check size={15} /> LOD 100 to 500</li>
            </ul>
          </div>

          <figure className="showcase">
            <div className="showcase-stage">
              <span className="showcase-tag">Sample · office building · generated from IFC</span>
              <ShowcaseModel url={SHOWCASE_URL} lod={showcaseLod} onLoaded={setShowcase} />
            </div>
            <div className="showcase-bar">
              <div className="seg" role="group" aria-label="Level of detail">
                <span className="seg-label">LOD</span>
                {LODS.map(level => (
                  <button key={level} className={showcaseLod === level ? 'on' : ''} aria-pressed={showcaseLod === level}
                    onClick={() => setShowcaseLod(level)}>{level}</button>
                ))}
              </div>
              <figcaption>
                {LOD_CAPTION[showcaseLod]}
                {showcase ? <span className="count"> · {showcase.elements} elements</span> : null}
              </figcaption>
            </div>
          </figure>
        </section>

        {active && (
          <section className="workspace" id="workspace">
            <div className="project-bar">
              <span className="project-icon">{typeIcon(active.project_type, 20)}</span>
              <div className="project-title">
                <h2>{active.name}</h2>
                <small>{describe(active)}</small>
              </div>
              <div className="project-actions">
                <button className="btn-quiet" onClick={() => {
                  setMode('existing');
                  scrollInPage(document.getElementById('top'));
                }}><Plus size={15} /> Add files</button>
                <button className="icon-btn" onClick={() => setActive(null)} aria-label="Close this project"><X size={17} /></button>
              </div>
            </div>

            <AutoModelPanel
              key={`${active.id}-${runNonce}`}
              projectId={active.id}
              drawingCount={fileCount(active)}
              onFinished={() => setModelVersion(version => version + 1)}
            />

            <div className="viewer-card">
              <ModelViewer3D
                key={`${active.id}-${modelVersion}`}
                projectId={active.id}
                drawings={active.drawings ?? []}
              />
            </div>
          </section>
        )}
      </main>

      <footer>
        <div className="shell">
          <div className="fgrid">
            <div>
              <img src={LOGO} alt="Senoryx" height={35} className="footer-logo" />
              <p>We turn scans into BIM models, counts, measurements, and answers for
              anyone who needs to know what is in a space.</p>
            </div>
            <div><h4>Company</h4><a href="/#compare">Compare</a><a href="/#deliverables">Deliverables</a></div>
            <div><h4>Contact</h4><a href="/#contact">Send us a scan</a><a href="/#contact">Ask for a quote</a></div>
          </div>
          <p>&copy; 2026 Innoclique</p>
        </div>
      </footer>
    </>
  );
}
