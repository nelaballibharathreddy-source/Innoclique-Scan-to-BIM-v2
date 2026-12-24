import { Component, Fragment, Suspense, createContext, memo, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { Canvas, useFrame, useLoader, useThree } from '@react-three/fiber';
import { Bounds, ContactShadows, Html, OrbitControls, useBounds } from '@react-three/drei';
import * as THREE from 'three';
import { mergeGeometries } from 'three/examples/jsm/utils/BufferGeometryUtils.js';

const API = '/api';               // the same server as the page
const PAGE_NUMBER = 1;
const MM_PER_M = 1000;

export type LOD = '100' | '200' | '300' | '400' | '500';
const LODS: LOD[] = ['100', '200', '300', '400', '500'];

type MeshElement = {
  element_id: string;
  component?: string;
  element_type?: string;
  detected_by?: string;
  wall_type?: string;
  joined_mesh?: { vertices: number[][]; faces: number[][] };
  joins?: { end: string; to: string; join: string; extended_mm: number }[];
  review_flags?: string[];
  color?: string | null;
  name?: string | null;
  mesh_parts?: { color: string | null; opacity: number; faces: number[][] }[] | null;
  element_type_label?: string;
  host_component?: string | null;
  is_external?: boolean | null;
  roof?: { form: string; pitch_deg: number; ridge_axis: 'x' | 'y'; overhang_mm: number; sheet: string; colour?: string | null };
  stair?: { risers?: number; rise_mm?: number; going_mm?: number; width_mm?: number; landing_level_mm?: number } | null;
  lift?: { capacity_kg?: number | null; stops?: string[]; door_ids?: string[] } | null;
  lift_door?: boolean;
  furniture?: { room: string; room_type: string } | null;
  source_note?: string | null;
  cad?: CadFacts | null;
  height_status?: string;
  exterior_basis?: string;
  drawing_title?: string | null;
  between?: string[];
  opening?: {
    axis: 'h' | 'v'; width_mm: number; thickness_mm: number; sill_mm: number; head_mm: number;
    wall_height_mm: number; tag: string | null; height_source: string; symbol_evidence: string[];
    /** Mullions drawn in the plan, as distances from the window's start (mm). */
    mullions_mm?: number[];
    /** From the door schedule: number of leaves, leaf thickness, door type. */
    leaves?: number; leaf_thickness_mm?: number; door_type?: string | null; door_marks?: string[];
    /** What the door / window schedule states about it (label -> value). */
    schedule?: Record<string, string>;
  };
  beam?: { width_mm: number; depth_mm: number; depth_source: string; position: string } | null;
  dimensions_mm: { length: number | null; thickness: number | null; height: number | null; volume?: number };
  mesh: { vertices: number[][]; faces: number[][] };
  lod?: { minimum_lod: number; maximum_lod?: number };
  envelope?: boolean;
  height_verification?: {
    verification_id: string;
    reviewer?: string;
    verified_at?: string;
    printed_measurements?: string[];
  };
  provenance?: {
    source_lines?: Record<string, { path_index: number; item_index: number }>;
    millimetres_per_pdf_point?: number;
    [key: string]: unknown;
  };
};

type MeshResponse = {
  stage: string;
  drawing_title?: string;
  page?: { size_mm: number[] | null };
  calibration?: { millimetres_per_pdf_point: number; verification_required?: boolean };
  elements: MeshElement[];
  withheld_elements: { element_id: string | null; reasons: string[] }[];
  serving_gate: { served: number; withheld: number; elements_in_artifact: number };
  limitations?: string[];
};

const LOD_NOTES: Record<LOD, string> = {
  '100': 'LOD 100 — concept: each storey’s massing (see-through) with the structure the drawings show: columns, beams where drawn, stair and lift cores.',
  '200': 'LOD 200 — approximate geometry: floor slabs at each storey level, columns, and the walls as solid approximate volumes (openings not yet cut).',
  '300': 'LOD 300 — design model: walls with their door and window openings cut, door leaves and glazing (heights from the schedules, or typical values marked assumed), stairs and room names.',
  '400': 'LOD 400 — construction model: walls joined at corners, tees and columns; door and window frames, mullions as drawn, handrails and parapets; construction edges.',
  '500': 'LOD 500 — complete building: walls in their finishes (brick outside, plaster inside, concrete or block where the drawing says so), the roof with the parapet the drawing specifies, doors and windows with frames, furniture in each named room, and room names (pick a floor, or hide the roof, to look inside). Hover or click any element for its details.',
};

const COMPONENT_COLORS: Record<string, string> = {
  parapet: '#e2c799',
  'stair flight': '#b9b2a3',
  'stair landing': '#b9b2a3',
  'stair handrail': '#3d4148',
  'lift shaft': '#8fb3cf',
  'lift car': '#b7bcc2',
  'full-height wall': '#c3cdd8',
  column: '#7d8793',
  beam: '#9aa5b1',
  wall: '#cfcac0',
  furniture: '#b98c5c',
};
const STOREY_COLORS = ['#5b8def', '#e8a33d', '#4fb286', '#c86dd7', '#e06666', '#3fb8c9'];

/** Colour by component; legend-hatch walls are matched by material keywords. */
function componentColor(component: string): string {
  if (COMPONENT_COLORS[component]) return COMPONENT_COLORS[component];
  const c = component.toLowerCase();
  if (c.includes('thermal')) return '#d9a066';
  if (c.includes('fire')) return '#c8584f';
  if (c.includes('hollow')) return '#93b45c';
  if (c === 'door') return '#8a5a33';
  if (c === 'window') return '#8fc9ef';
  if (c === 'opening') return '#cbd5e1';
  if (c.includes('concrete')) return '#a9adb3';
  if (c.includes('partition')) return '#e3b59b';
  if (c.includes('brick')) return '#c27a58';
  if (c.includes('block')) return '#d8c9a8';
  return COMPONENT_COLORS.wall;
}
const CONCRETE = '#c9c3b6';
const COLUMN_GREY = '#8e98a3';
const REVIEW = '#f59e0b';
const SELECTED = '#f97316';

function formatDetail(detail: unknown): string {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map(d => (d as { msg?: string })?.msg ?? String(d)).join('; ');
  return '';
}

function mm(value: number | null | undefined) {
  return value == null ? '—' : `${Math.round(value).toLocaleString()} mm`;
}

/** Page-local mm (x right, y down, z up) -> three.js metres (x, up, toward viewer). */
function toThree([x, y, z]: number[]): [number, number, number] {
  return [x / MM_PER_M, z / MM_PER_M, y / MM_PER_M];
}

/** Box-projected UVs in metres, so a texture keeps its real size on every face. */
function addWorldUVs(geometry: THREE.BufferGeometry) {
  const pos = geometry.getAttribute('position');
  const normal = geometry.getAttribute('normal');
  const uv = new Float32Array(pos.count * 2);
  for (let i = 0; i < pos.count; i += 1) {
    const ax = Math.abs(normal.getX(i)), ay = Math.abs(normal.getY(i)), az = Math.abs(normal.getZ(i));
    const [u, v] = ax >= ay && ax >= az ? [pos.getZ(i), pos.getY(i)] : ay >= az ? [pos.getX(i), pos.getZ(i)] : [pos.getX(i), pos.getY(i)];
    uv[i * 2] = u; uv[i * 2 + 1] = v;
  }
  geometry.setAttribute('uv', new THREE.BufferAttribute(uv, 2));
}

function useWallGeometry(element: MeshElement, joined: boolean) {
  const mesh = joined && element.joined_mesh ? element.joined_mesh : element.mesh;
  return useMemo(() => {
    const positions = new Float32Array(mesh.vertices.flatMap(v => toThree(v)));
    const indexed = new THREE.BufferGeometry();
    indexed.setAttribute('position', new THREE.BufferAttribute(positions, 3));
    indexed.setIndex(mesh.faces.flat());
    const flat = indexed.toNonIndexed();
    flat.computeVertexNormals();
    addWorldUVs(flat);
    indexed.dispose();
    return flat;
  }, [mesh]);
}

/**
 * Brick in running bond, drawn once: 4 bricks x 12 courses per 0.9 m tile (215 x 65 mm bricks, 10 mm joints),
 * tinted from the wall's own colour with a little variation per brick.
 */
const brickTextures = new Map<string, THREE.CanvasTexture>();
function brickTexture(base: string): THREE.CanvasTexture {
  const cached = brickTextures.get(base);
  if (cached) return cached;
  const size = 512;
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext('2d')!;
  ctx.fillStyle = '#cfc8bd';                              // mortar
  ctx.fillRect(0, 0, size, size);
  const courses = 12, bricks = 4;
  const ch = size / courses, bw = size / bricks, joint = size * (10 / 900);
  const colour = new THREE.Color(base);
  let seed = 7;
  const random = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
  for (let row = 0; row < courses; row += 1) {
    const offset = row % 2 ? bw / 2 : 0;
    for (let b = -1; b <= bricks; b += 1) {
      const shade = colour.clone().offsetHSL(0, (random() - 0.5) * 0.06, (random() - 0.5) * 0.08);
      ctx.fillStyle = `#${shade.getHexString()}`;
      ctx.fillRect(b * bw + offset + joint / 2, row * ch + joint / 2, bw - joint, ch - joint);
    }
  }
  const texture = new THREE.CanvasTexture(canvas);
  texture.wrapS = texture.wrapT = THREE.RepeatWrapping;
  texture.repeat.set(1 / 0.9, 1 / 0.9);                    // UVs are metres; one tile is 0.9 m
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.anisotropy = 8;
  brickTextures.set(base, texture);
  return texture;
}

const isBrick = (component: string, material?: string | null) =>
  /brick/i.test(component) || /brick/i.test(material ?? '');

type Look = 'realistic' | 'type' | 'storey';

/** Whether a wall faces outside: the model's IsExternal flag, else its type name, else a brick material. */
function isExteriorWall(element: MeshElement): boolean {
  const e = element as any;
  if (e.is_external === true) return true;
  if (e.is_external === false) return false;
  const text = `${element.name ?? ''} ${element.component ?? ''} ${e.material ?? ''}`;
  if (/interior|internal|partition/i.test(text)) return false;
  return /exterior|external|brick/i.test(text);
}

const REAL = {
  brick: '#9a4a3c', plaster: '#ece6da', render: '#e4dccd', timber: '#8a5a33', white: '#f1f0ec', metal: '#3d4148',
  roof: '#8f2f2b', concrete: '#a9adb3', floor: '#cfc8bb', ceiling: '#f4f1ea', other: '#b8b2a7',
  stone: '#7f7b74', band: '#e7e3da', stair: '#d6cfc2',
};

/**
 * The building's facade at LOD 500, from the model: 'glass' for an office building (its outside walls read as a
 * curtain wall), else the drawing's wall finish (brick when the drawings are silent). Display only.
 */
const FacadeContext = createContext<string | null>(null);
const CURTAIN = { mullion: '#3a424e', panel: '#c9d0d8', spandrel: '#6788ae', membrane: '#c3c8ce' };
let curtainTexture: THREE.CanvasTexture | null = null;
/** Curtain wall: tinted glass in 1.5 m modules with dark aluminium mullions and transoms, drawn once. */
function curtainWallTexture(): THREE.CanvasTexture {
  if (curtainTexture) return curtainTexture;
  const size = 256;
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext('2d')!;
  const sky = ctx.createLinearGradient(0, 0, size, size);
  sky.addColorStop(0, '#b2cbe4');
  sky.addColorStop(0.55, '#7fa2c7');
  sky.addColorStop(1, '#5d80a8');
  ctx.fillStyle = sky;
  ctx.fillRect(0, 0, size, size);
  ctx.fillStyle = 'rgba(255,255,255,0.12)';                        // a soft reflection across each pane
  ctx.beginPath();
  ctx.moveTo(size * 0.18, 0); ctx.lineTo(size * 0.48, 0); ctx.lineTo(size * 0.22, size); ctx.lineTo(0, size);
  ctx.closePath();
  ctx.fill();
  ctx.fillStyle = CURTAIN.mullion;
  ctx.fillRect(0, 0, 9, size);                                     // mullion
  ctx.fillRect(0, 0, size, 7);                                     // transom
  const texture = new THREE.CanvasTexture(canvas);
  texture.wrapS = texture.wrapT = THREE.RepeatWrapping;
  texture.repeat.set(1 / 1.5, 1 / 1.5);                            // UVs are metres: one 1.5 m module
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.anisotropy = 8;
  curtainTexture = texture;
  return texture;
}

/** Standing-seam roof sheet: a raised seam every 450 mm down the slope, drawn once per colour and direction. */
const seamTextures = new Map<string, THREE.CanvasTexture>();
function seamTexture(base: string, ridgeAxis: 'x' | 'y'): THREE.CanvasTexture {
  const key = `${base}:${ridgeAxis}`;
  const cached = seamTextures.get(key);
  if (cached) return cached;
  const size = 128;
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext('2d')!;
  const colour = new THREE.Color(base);
  ctx.fillStyle = `#${colour.getHexString()}`;
  ctx.fillRect(0, 0, size, size);
  ctx.fillStyle = `#${colour.clone().offsetHSL(0, -0.05, 0.12).getHexString()}`;   // lit side of the seam
  ctx.fillRect(size / 2 - 5, 0, 4, size);
  ctx.fillStyle = `#${colour.clone().offsetHSL(0, 0, -0.14).getHexString()}`;      // shadow side
  ctx.fillRect(size / 2 - 1, 0, 4, size);
  const texture = new THREE.CanvasTexture(canvas);
  texture.wrapS = texture.wrapT = THREE.RepeatWrapping;
  texture.repeat.set(1 / 0.45, 1 / 0.45);                 // UVs are metres; one seam every 450 mm
  if (ridgeAxis === 'y') { texture.center.set(0.5, 0.5); texture.rotation = Math.PI / 2; }
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.anisotropy = 8;
  seamTextures.set(key, texture);
  return texture;
}

/**
 * LOD 500 'Realistic' finish of a wall line: the drawing's material where it names one
 * (concrete; block is rendered outside), plaster inside, brick outside otherwise. null = brick texture.
 */
function wallFinish(material: string, external: boolean): string | null {
  if (/concrete|\brcc\b/i.test(material)) return REAL.concrete;
  if (/plaster|paint/i.test(material)) return REAL.plaster;     // e.g. a room measured from photos
  if (!external) return REAL.plaster;
  if (/block/i.test(material)) return REAL.render;
  return null;
}

/** Roof finish: square clay tiles (300 mm), drawn once per colour. */
const tileTextures = new Map<string, THREE.CanvasTexture>();
function roofTileTexture(base: string): THREE.CanvasTexture {
  const cached = tileTextures.get(base);
  if (cached) return cached;
  const size = 256, tiles = 4;
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext('2d')!;
  ctx.fillStyle = '#5a2a24';
  ctx.fillRect(0, 0, size, size);
  const step = size / tiles, joint = 3;
  const colour = new THREE.Color(base);
  let seed = 11;
  const random = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
  for (let i = 0; i < tiles; i += 1) {
    for (let j = 0; j < tiles; j += 1) {
      const shade = colour.clone().offsetHSL(0, (random() - 0.5) * 0.05, (random() - 0.5) * 0.07);
      ctx.fillStyle = `#${shade.getHexString()}`;
      ctx.fillRect(j * step + joint / 2, i * step + joint / 2, step - joint, step - joint);
    }
  }
  const texture = new THREE.CanvasTexture(canvas);
  texture.wrapS = texture.wrapT = THREE.RepeatWrapping;
  texture.repeat.set(1 / 1.2, 1 / 1.2);                    // UVs are metres; one tile of 4 x 4 is 1.2 m
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.anisotropy = 8;
  tileTextures.set(base, texture);
  return texture;
}

/** Presentation colour for LOD 500 'Realistic'; null means 'use the brick texture'. */
function realisticColor(element: MeshElement): string | null {
  const type = element.element_type ?? 'wall';
  const component = element.component ?? '';
  const material = `${component} ${element.host_component ?? ''} ${(element as any).material ?? ''}`;
  // A BIM (IFC) model states the material of its trims, mullions, columns and slabs: keep that colour
  // (e.g. dark aluminium fins) instead of the generic finish used for drawings.
  if (element.detected_by === 'ifc' && element.color
      && ['window muntin', 'trim', 'fascia', 'column', 'beam', 'slab', 'member'].includes(type)) return element.color;
  // Its walls keep their own material too: brick shows as brick, any other material in its own colour.
  if (element.detected_by === 'ifc' && element.color && (type === 'wall' || type === 'parapet')) {
    return /brick/i.test(material) ? null : element.color;
  }
  if (type === 'wall' || type === 'parapet') return wallFinish(material, isExteriorWall(element));
  if (type === 'column' && element.host_component) return wallFinish(element.host_component, isExteriorWall(element));
  if (type === 'chimney') return null;
  if (type === 'door') return REAL.timber;
  if (type === 'window' || type === 'window muntin' || type === 'trim' || type === 'fascia') return REAL.white;
  if (type === 'gutter' || type === 'downpipe' || type === 'railing' || type === 'ridge') return REAL.metal;
  if (type === 'plinth') return REAL.stone;
  if (type === 'stair') return REAL.stair;
  if (type === 'lift car') return LIFT_STEEL;
  if (type === 'lift shaft') return LIFT_GLASS;
  if (type === 'roof' || type === 'roof seam') return element.color ?? REAL.roof;
  if (type === 'column' || type === 'beam') return REAL.concrete;
  if (type === 'slab') return REAL.floor;
  if (type === 'ceiling') return REAL.ceiling;
  if (isBrick(component, (element as any).material)) return null;
  return element.color ?? REAL.other;
}

const Wall = memo(function Wall({
  element,
  lod,
  selected,
  onSelect,
  hovered = false,
  onHover,
  colorOverride,
  onFocus,
  showLabel = true,
  look = 'type',
  inward,
}: {
  element: MeshElement;
  lod: LOD;
  selected: boolean;
  onSelect: (id: string) => void;
  hovered?: boolean;
  onHover?: (id: string | null) => void;
  colorOverride?: string;
  onFocus?: (point: THREE.Vector3) => void;
  showLabel?: boolean;
  look?: Look;
  /** Centre of the storey (three.js units): faces of an outside wall that look towards it are its inner side. */
  inward?: [number, number, number];
}) {
  const geometry = useWallGeometry(element, lod === '400' || lod === '500');
  // An outside wall is brick on its outer face and plaster on its inner face: split its triangles into two groups.
  const twoFaced = useMemo(() => {
    if (!inward) return null;
    const g = geometry.clone();
    const pos = g.getAttribute('position'), nor = g.getAttribute('normal');
    g.computeBoundingBox();
    const mid = g.boundingBox!.getCenter(new THREE.Vector3());
    const size = g.boundingBox!.getSize(new THREE.Vector3());
    // Judge only across the wall's thickness: which of its two long faces a triangle lies on (from the wall's
    // middle, not its winding), and whether that face is on the side of the storey's centre.
    const acrossX = size.x <= size.z;
    const thickness = acrossX ? size.x : size.z;
    const toward = acrossX ? inward[0] - mid.x : inward[2] - mid.z;
    const kinds: number[] = [];
    for (let t = 0; t < pos.count / 3; t += 1) {
      const i = t * 3;
      const d = acrossX
        ? (pos.getX(i) + pos.getX(i + 1) + pos.getX(i + 2)) / 3 - mid.x
        : (pos.getZ(i) + pos.getZ(i + 1) + pos.getZ(i + 2)) / 3 - mid.z;
      kinds.push(Math.abs(nor.getY(i)) < 0.5 && Math.abs(d) > thickness * 0.25 && d * toward > 0 ? 1 : 0);
    }
    let start = 0;
    for (let t = 1; t <= kinds.length; t += 1) {
      if (t === kinds.length || kinds[t] !== kinds[start]) {
        g.addGroup(start * 3, (t - start) * 3, kinds[start]);
        start = t;
      }
    }
    return g;
  }, [geometry, inward]);
  // Models with materials (IFC) keep each surface's own colour and opacity, e.g. a window's frame and glass.
  const partGeometries = useMemo(() => (element.mesh_parts ?? []).map(part => {
    const positions = new Float32Array(element.mesh.vertices.flatMap(v => toThree(v)));
    const indexed = new THREE.BufferGeometry();
    indexed.setAttribute('position', new THREE.BufferAttribute(positions, 3));
    indexed.setIndex(part.faces.flat());
    const flat = indexed.toNonIndexed();
    flat.computeVertexNormals();
    indexed.dispose();
    return { geometry: flat, color: part.color, opacity: part.opacity };
  }), [element]);
  const edges = useMemo(() => new THREE.EdgesGeometry(geometry), [geometry]);
  const component = element.component ?? 'wall';
  const flagged = !!element.review_flags?.length;
  const type = element.element_type;
  // Doors read as timber and windows as glass at every LOD; at LOD 500 models with materials (IFC) show them.
  const steel = /tower|antenna|platform|ladder|gate|steel|gantry|transformer|pipe|hoist|stack/.test(type ?? '');
  const byType = type === 'door' ? '#8a5a33' : type === 'window' ? '#8fc9ef'
    : type === 'column' || type === 'beam' || steel ? COLUMN_GREY
    : type === 'slab' || type === 'roof' ? '#d9dee4' : type === 'water' ? '#5b8fb9' : CONCRETE;
  const realistic = lod === '500' && look === 'realistic' && !colorOverride;
  const realColor = realistic ? realisticColor(element) : undefined;
  // An office building's outside walls read as glass curtain wall; its parapets as aluminium panels and the
  // columns in its facade as mullions.
  const facade = useContext(FacadeContext);
  // (An IFC element with its own material keeps it; only elements the files leave without one get this look.)
  const curtain = realistic && facade === 'glass' && !(element.detected_by === 'ifc' && element.color)
    && isExteriorWall(element) && (type === 'wall' || type === 'parapet' || type === 'column');
  const curtainWall = curtain && type === 'wall';
  const curtainTrim = curtain && !curtainWall ? (type === 'parapet' ? CURTAIN.panel : CURTAIN.mullion)
    : realistic && facade === 'glass' && type === 'roof' && !element.color ? CURTAIN.membrane : null;
  // At LOD 500 a selected element keeps its finish and glows orange; below 500 it turns solid orange.
  const glow = selected && lod === '500';
  const glowProps = { emissive: glow ? SELECTED : '#000000', emissiveIntensity: glow ? 0.45 : 0 };
  const color = selected && !glow
    ? SELECTED
    : lod === '500'
      ? (flagged ? REVIEW : colorOverride ?? (realistic ? curtainTrim ?? realColor ?? REAL.brick : element.color ?? componentColor(component)))
      : colorOverride ?? byType;
  const seamLook = lod === '500' && !flagged && !colorOverride && type === 'roof' && !!element.roof
    && /standing seam/i.test(element.roof.sheet ?? '');
  const brickLook = lod === '500' && !flagged && !colorOverride && !curtain
    && (realistic ? realColor === null : isBrick(component, (element as any).material));
  const glass = type === 'window' || component.includes('glass') || component.includes('curtain');
  const shaft = type === 'lift shaft';
  const seeThrough = !!element.envelope;
  // Thin members (tower steel, gantries, pipes) and curved shells read better without construction edges.
  // (Shapes rebuilt from a laser scan, other than walls, slabs, roofs and members, are smooth or many small
  // plates: construction edges would draw them as a wireframe.)
  const slender = (element.detected_by === 'structure_parameters' && !/dam block|building|terrain/.test(type ?? ''))
    || (element.detected_by === 'scan' && !/^(wall|slab|roof|column|beam|door|window|opening)$/.test(type ?? ''));

  const { top, coping } = useMemo(() => {
    const box = new THREE.Box3().setFromBufferAttribute(
      geometry.getAttribute('position') as THREE.BufferAttribute,
    );
    const center = box.getCenter(new THREE.Vector3());
    const size = box.getSize(new THREE.Vector3());
    // Presentation only: a light cap along the top of a parapet (no dimension is claimed for it).
    const cap = { position: [center.x, box.max.y + 0.03, center.z] as [number, number, number],
                  size: [size.x + 0.06, 0.06, size.z + 0.06] as [number, number, number] };
    return { top: [center.x, box.max.y + 0.6, center.z] as [number, number, number], coping: cap };
  }, [geometry]);

  const handlers = {
    onClick: (event: any) => {
      event.stopPropagation();
      if ((event.delta ?? 0) <= CLICK_SLOP_PX) onSelect(element.element_id);
    },
    onDoubleClick: (event: any) => { event.stopPropagation(); onFocus?.(event.point); },
    onPointerOver: (event: any) => {
      event.stopPropagation();
      document.body.style.cursor = 'pointer';
      onHover?.(element.element_id);
    },
    onPointerOut: () => { document.body.style.cursor = ''; onHover?.(null); },
  };
  const usesParts = partGeometries.length > 0 && lod !== '100' && lod !== '200';

  return (
    <group>
      {usesParts ? partGeometries.map((part, i) => {
        const clear = part.opacity < 1;
        const partColor = selected && !glow ? SELECTED : clear ? (lod === '500' ? part.color ?? '#8fc9ef' : '#8fc9ef')
          : lod === '500' ? (realistic && type === 'door' ? (part.color ?? REAL.timber) : part.color ?? color) : byType;
        return (
          <mesh key={i} geometry={part.geometry} castShadow={!clear} receiveShadow {...handlers}>
            <meshStandardMaterial color={partColor} roughness={clear ? 0.1 : 0.8} metalness={clear ? 0.1 : 0.02}
              side={THREE.DoubleSide} transparent={clear} opacity={clear ? Math.min(part.opacity, 0.45) : 1}
              depthWrite={!clear} {...glowProps} />
          </mesh>
        );
      }) : curtainWall ? (
        <mesh geometry={geometry} receiveShadow {...handlers}>
          <meshStandardMaterial map={curtainWallTexture()} roughness={0.12} metalness={0.45} side={THREE.DoubleSide}
            transparent opacity={0.86} depthWrite={false} {...glowProps} />
        </mesh>
      ) : brickLook && twoFaced && realistic ? (
        <mesh geometry={twoFaced} castShadow receiveShadow {...handlers}>
          <meshStandardMaterial attach="material-0" map={brickTexture(REAL.brick)} roughness={0.9} metalness={0}
            side={THREE.DoubleSide} {...glowProps} />
          <meshStandardMaterial attach="material-1" color={REAL.plaster} roughness={0.9} metalness={0}
            side={THREE.DoubleSide} {...glowProps} />
        </mesh>
      ) : (
        <mesh geometry={geometry} castShadow receiveShadow {...handlers}>
          {seamLook ? (
            <meshStandardMaterial map={seamTexture(element.color ?? REAL.roof, element.roof!.ridge_axis)}
              roughness={0.55} metalness={0.35} side={THREE.DoubleSide} {...glowProps} />
          ) : brickLook && twoFaced && realistic ? null : brickLook ? (
            <meshStandardMaterial map={brickTexture(realistic ? REAL.brick : element.color ?? componentColor(component))}
              roughness={0.9} metalness={0} side={THREE.DoubleSide} {...glowProps} />
          ) : seeThrough ? (
            // A LOD 100 envelope: the structure's overall volume, see-through.
            <meshStandardMaterial color={selected ? SELECTED : '#9fb3c8'} roughness={0.6} side={THREE.DoubleSide}
              transparent opacity={0.3} depthWrite={false} />
          ) : shaft ? (
            // The lift shaft reads as a light glass volume at every LOD, so the car and floors show through it.
            <meshStandardMaterial color={selected ? SELECTED : LIFT_GLASS} roughness={0.1} metalness={0.1}
              side={THREE.DoubleSide} transparent opacity={0.16} depthWrite={false} />
          ) : (
            <meshStandardMaterial color={type === 'lift car' && !selected ? LIFT_STEEL : color}
              roughness={glass ? 0.2 : type === 'lift car' ? 0.35 : 0.85} metalness={type === 'lift car' ? 0.6 : 0.02}
              side={THREE.DoubleSide} transparent={glass} opacity={glass ? 0.5 : 1} depthWrite={!glass} {...glowProps} />
          )}
        </mesh>
      )}
      {shaft && lod !== '400' && lod !== '500' && (
        <lineSegments geometry={edges}>
          <lineBasicMaterial color="#5f86a6" />
        </lineSegments>
      )}
      {lod === '500' && type === 'parapet' && (
        <mesh position={coping.position} castShadow receiveShadow {...handlers}>
          <boxGeometry args={coping.size} />
          <meshStandardMaterial color={selected ? SELECTED : REAL.white} roughness={0.6} />
        </mesh>
      )}
      {(lod === '400' || lod === '500') && type !== 'furniture' && !slender && (
        <lineSegments geometry={edges}>
          <lineBasicMaterial color={lod === '500' ? '#475569' : '#334155'} transparent opacity={0.85} />
        </lineSegments>
      )}
      {showLabel && lod === '500' && (hovered || selected) && (
        <Html position={top} center style={{ pointerEvents: 'none' }}>
          <div style={{
            background: 'rgba(15,23,42,.85)', color: '#f8fafc', fontSize: 10,
            padding: '2px 6px', borderRadius: 4, whiteSpace: 'nowrap',
          }}>
            {component} · {mm(element.dimensions_mm.height)}
          </div>
        </Html>
      )}
    </group>
  );
});

type ViewPreset = 'overview' | 'front' | 'back' | 'plan' | 'interior';
const WORLD_UP = new THREE.Vector3(0, 1, 0);
/** Pixels the pointer may move between press and release and still count as a click (not an orbit). */
const CLICK_SLOP_PX = 4;

/** Camera presets and double-click focus, driven through drei Bounds (animated). */
function CameraRig({ preset, nonce, focusRef, roomRef }: {
  preset: ViewPreset; nonce: number; focusRef: { current: ((p: THREE.Vector3) => void) | null };
  roomRef: { current: ((eye: THREE.Vector3, look: THREE.Vector3) => void) | null };
}) {
  const api = useBounds();
  const camera = useThree(state => state.camera);
  const controls = useThree(state => state.controls) as (THREE.EventDispatcher<any> & { update: () => void }) | null;
  useEffect(() => {
    focusRef.current = (point: THREE.Vector3) => { api.lookAt({ target: point, up: WORLD_UP }); };
    // Standing in a room: the orbit target sits 5 cm ahead of the eye, so dragging turns the view round 360 degrees.
    roomRef.current = (eye: THREE.Vector3, look: THREE.Vector3) => {
      const ahead = eye.clone().add(look.clone().sub(eye).normalize().multiplyScalar(0.05));
      api.moveTo(eye).lookAt({ target: ahead, up: WORLD_UP });
    };
    return () => { focusRef.current = null; roomRef.current = null; };
  }, [api, focusRef, roomRef]);
  // A camera move (preset, double-click, LOD change) tilts camera.up while it animates; if the user grabs the
  // model mid-move that tilt would stay and every orbit would roll the building. Level it on every grab.
  useEffect(() => {
    if (!controls) return;
    const level = () => {
      if (camera.up.distanceTo(WORLD_UP) > 1e-6) {
        camera.up.copy(WORLD_UP);
        controls.update();
      }
    };
    controls.addEventListener('start', level);
    return () => controls.removeEventListener('start', level);
  }, [camera, controls]);
  useEffect(() => {
    if (!nonce) return;
    api.refresh();
    const { center, distance } = api.getSize();
    const d = distance * 1.05;
    const position: [number, number, number] =
      preset === 'front' ? [center.x, center.y + d * 0.12, center.z + d]
        : preset === 'back' ? [center.x, center.y + d * 0.12, center.z - d]
          // Almost straight down, a touch to the south, so world up still gives north at the top of the screen.
          : preset === 'plan' ? [center.x, center.y + d * 1.3, center.z + d * 0.03]
          // Looking down into an opened floor: steep enough to see over the walls into every room.
          : preset === 'interior' ? [center.x - d * 0.35, center.y + d * 1.0, center.z + d * 0.5]
            : [center.x - d * 0.7, center.y + d * 0.55, center.z + d * 0.75];
    api.moveTo(position).lookAt({ target: center, up: WORLD_UP });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [nonce]);
  return null;
}

const TYPE_LABEL: Record<string, string> = {
  wall: 'Wall', column: 'Column', beam: 'Beam', slab: 'Floor', roof: 'Roof', door: 'Door', window: 'Window',
  opening: 'Opening', ceiling: 'Ceiling', 'roof seam': 'Roof', 'window muntin': 'Window', trim: 'Trim',
  gutter: 'Gutter', downpipe: 'Downpipe', fascia: 'Fascia', chimney: 'Chimney', stair: 'Stair', railing: 'Railing',
  parapet: 'Parapet', ridge: 'Ridge', plinth: 'Plinth', 'lift shaft': 'Lift shaft', 'lift car': 'Lift car',
  furniture: 'Furniture',
};

/** Elements hidden by 'Roof: Hide' at LOD 500, so the rooms underneath can be seen. */
const ROOF_TYPES = new Set(['roof', 'roof seam', 'ridge', 'fascia', 'gutter', 'parapet', 'ceiling']);

/** Walls, doors, windows and openings show from LOD 200: solid approximate walls there, cut from LOD 300. */
const WALL_LIKE = new Set(['wall', 'door', 'window', 'opening']);
// Lowest / highest of many numbers (a scan-built model has hundreds of thousands of vertices: Math.min(...list)
// would overflow the call stack).
function minOf(list: number[]): number { let m = Infinity; for (const v of list) if (v < m) m = v; return m; }
function maxOf(list: number[]): number { let m = -Infinity; for (const v of list) if (v > m) m = v; return m; }
function minLod(e: MeshElement): number {
  const own = e.lod?.minimum_lod ?? 300;
  return WALL_LIKE.has(e.element_type ?? '') ? Math.min(200, own) : own;
}

/** What the CAD file says about the entity an element was read from (cad_import._cad_info). */
type CadFacts = {
  layer?: string; layer_description?: string; entity?: string; handle?: string; block?: string; colour?: string;
  linetype?: string; hatch_pattern?: string | null; material?: string; material_basis?: string; basis?: string;
};

const HEIGHT_BASIS: Record<string, string> = {
  drawing_derived: 'from the levels printed on the plans',
  assumed_typical: 'assumed (typical; not on the drawing)',
  display_only: 'display only (not on the drawing)',
  drawing_note: 'from a note on the drawing',
  storey_height_over_risers: 'storey height over the risers drawn',
  lowest_stop_to_top_storey: 'lowest stop to the top storey',
  verified: 'confirmed by a reviewer',
};

/** "SSL@-7600mm" -> "SSL -7.600 m". */
function levelText(key: string | undefined, elevation: number | undefined): string | null {
  const m = /^([A-Z]+)@([+-]?\d+(?:\.\d+)?)mm$/.exec(key ?? '');
  if (m) return `${m[1]} ${Number(m[2]) >= 0 ? '+' : ''}${(Number(m[2]) / 1000).toFixed(3)} m`;
  if (elevation != null) return `${elevation >= 0 ? '+' : ''}${(elevation / 1000).toFixed(3)} m`;
  return key ?? null;
}

/** The rows of the hover card: [label, value, note under the value]. */
function elementFacts(element: BuildingElement, rooms: RoomLabel[] | undefined): [string, string, string?][] {
  const rows: [string, string, string?][] = [];
  const add = (label: string, value: unknown, note?: string | null) => {
    if (value === null || value === undefined || value === '') return;
    rows.push([label, String(value), note ?? undefined]);
  };
  const type = element.element_type ?? 'element';
  const cad: CadFacts = (element as any).cad ?? {};
  const prov: Record<string, any> = (element.provenance as any) ?? {};
  const d = element.dimensions_mm ?? { length: null, thickness: null, height: null };
  const m = (v: number | null | undefined) => (v == null ? null : (v / 1000).toFixed(2));

  const label = TYPE_LABEL[type] ?? type.replace(/^./, c => c.toUpperCase());
  add('Type', element.component && element.component !== type ? `${label} · ${element.component}` : label);
  if (cad.material) add('Material', cad.material, cad.material_basis);
  else if (type === 'wall' || type === 'column') add('Material', 'Not stated in the CAD file');

  if (element.opening) {
    const o = element.opening;
    add('Opening', `${m(o.width_mm)} m wide × ${m(o.head_mm - o.sill_mm)} m high`,
      `sill ${m(o.sill_mm)} m · head ${m(o.head_mm)} m${o.height_source === 'assumed_typical' ? ' (heights assumed: not on the plan)' : ''}`);
    if (o.tag) add('Tag', o.tag);
    add('Wall thickness', m(o.thickness_mm) ? `${m(o.thickness_mm)} m` : null);
    if (o.mullions_mm?.length) add('Mullions', `${o.mullions_mm.length} as drawn`, `at ${o.mullions_mm.map(v => m(v)).join(', ')} m along it`);
    // What the door / window schedule says (the main rows here; all of them in the asset register).
    const sched = o.schedule ?? {};
    const main = ['Door number', 'Door type', 'Mark', 'Size (schedule)', 'Room (schedule)', 'Location', 'Configuration',
      'Operation', 'Leaf thickness', 'Clear opening', 'Structural opening', 'Fire rating', 'Frame Material', 'Leaf Material',
      'Glazing', 'Ironmongery set', 'Width check'];
    for (const key of main) {
      const value = sched[key];
      if (value) add(key, value.length > 90 ? `${value.slice(0, 88)}…` : value);
    }
    const more = Object.keys(sched).filter(k => !main.includes(k) && k !== 'Schedule sheet').length;
    if (sched['Schedule sheet']) add('Schedule', sched['Schedule sheet'], more ? `${more} more rows in the asset register (LOD 500)` : null);
  } else if (element.beam) {
    add('Beam', `${m(element.beam.width_mm)} m wide × ${m(element.beam.depth_mm)} m deep`,
      element.beam.depth_source === 'assumed_typical' ? `depth typical (not on the plans); ${element.beam.position}` : element.beam.position);
  } else if (element.stair?.risers) {
    const s = element.stair;
    add('Stair', `${s.risers} risers × ${Math.round(s.rise_mm ?? 0)} mm`, `going ${Math.round(s.going_mm ?? 0)} mm · ${m(s.width_mm)} m wide`);
  } else if (element.lift) {
    add('Lift', element.lift.capacity_kg ? `${element.lift.capacity_kg} kg` : 'capacity not stated',
      element.lift.stops?.length ? `${element.lift.stops.length} stops: ${element.lift.stops.map(k => levelText(k, undefined)).join(', ')}` : null);
  }
  const size = [m(d.length), m(d.thickness), m(d.height)];
  if (size.some(v => v != null)) {
    add('Size (L × W × H)', `${size.map(v => v ?? '–').join(' × ')} m`,
      d.length && d.thickness && d.height ? `volume ≈ ${((d.length * d.thickness * d.height) / 1e9).toFixed(2)} m³` : null);
  }

  const storey = (element as any).storey as BuildingElement['storey'] | undefined;
  if (storey) add('Level', levelText(storey.base_level_key, storey.base_elevation_mm));
  const room = roomOf(element, rooms);
  if (room) add('Room', room);
  else if (element.furniture?.room) add('Room', element.furniture.room);
  if (element.is_external != null) add('Position', element.is_external ? 'Exterior' : 'Interior');

  // From the CAD file itself.
  add('CAD file', element.drawing_title ?? prov.file ?? null);
  add('Layer', cad.layer ?? prov.layer ?? null, cad.layer_description ?? null);
  const entity = cad.entity ?? (prov.block ? 'INSERT (block reference)' : null);
  add('Entity', entity && cad.hatch_pattern ? `${entity} · pattern ${cad.hatch_pattern}` : entity, cad.basis ?? null);
  add('Block', cad.block ?? prov.block ?? null);
  add('Colour / line', [cad.colour, cad.linetype].filter(Boolean).join(' · '));
  add('Handle', cad.handle ?? null);
  if (element.source_note) add('Drawing note', `“${element.source_note}”`);
  if (prov.room_label) add('Label', prov.room_label);
  if (prov.lift_label) add('Label', prov.lift_label);

  const status = (element as any).height_status as string | undefined;
  if (element.opening && element.opening.height_source !== 'assumed_typical' && /schedule/.test(element.opening.height_source))
    add('Height from', 'the door / window schedule', element.opening.height_source);
  else if (status) add('Height from', HEIGHT_BASIS[status] ?? status.replace(/_/g, ' '),
    typeof prov.storey_height === 'string' ? prov.storey_height : typeof prov.basis === 'string' ? prov.basis : null);
  add('ID', element.element_id);
  return rows;
}

/** The labelled room the element stands in (its plan centre inside the room's walls, on the same floor). */
function roomOf(element: BuildingElement, rooms: RoomLabel[] | undefined): string | null {
  const v = element.mesh?.vertices;
  const storey = (element as any).storey?.placement_id;
  if (!v?.length || !rooms?.length || !storey) return null;
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const p of v) {
    if (p[0] < x0) x0 = p[0];
    if (p[0] > x1) x1 = p[0];
    if (p[1] < y0) y0 = p[1];
    if (p[1] > y1) y1 = p[1];
  }
  const cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
  let best: RoomLabel | null = null, bestArea = Infinity;
  for (const r of rooms) {
    const b = r.bounds_mm;
    if (!b || r.storey?.placement_id !== storey) continue;
    if (cx >= b[0] && cx <= b[2] && cy >= b[1] && cy <= b[3]) {
      const area = (b[2] - b[0]) * (b[3] - b[1]);
      if (area < bestArea) { best = r; bestArea = area; }
    }
  }
  return best?.name ?? null;
}

/**
 * The hovered element's details - type, material, size, level, room and what the CAD file says about it (file,
 * layer, entity, block, hatch, colour, linetype, handle) - in a card beside the cursor. It follows the cursor
 * while an element is hovered and stays where it was for a clicked one.
 */
function HoverCard({ element, rooms, follow = true }: { element: BuildingElement | null; rooms?: RoomLabel[]; follow?: boolean }) {
  const ref = useRef<HTMLDivElement>(null);
  const cursor = useRef<{ x: number; y: number } | null>(null);
  const placed = useRef(false);
  const followRef = useRef(follow);
  followRef.current = follow;
  const place = () => {
    const card = ref.current;
    const host = card?.offsetParent as HTMLElement | null;
    if (!card || !host) return;
    if (!cursor.current) {
      card.style.left = '14px';
      card.style.top = '14px';
      return;
    }
    const r = host.getBoundingClientRect();
    const w = card.offsetWidth, h = card.offsetHeight, gap = 18, edge = 8;
    let x = cursor.current.x - r.left + gap;
    let y = cursor.current.y - r.top + gap;
    if (x + w > r.width - edge) x = cursor.current.x - r.left - w - gap;      // flip to the cursor's left
    if (y + h > r.height - edge) y = Math.max(edge, r.height - h - edge);    // keep it inside the view
    card.style.left = `${Math.max(edge, x)}px`;
    card.style.top = `${Math.max(edge, y)}px`;
    placed.current = true;
  };
  useEffect(() => {
    const move = (e: PointerEvent) => {
      cursor.current = { x: e.clientX, y: e.clientY };
      if (followRef.current) place();
    };
    window.addEventListener('pointermove', move, { passive: true });
    return () => window.removeEventListener('pointermove', move);
  }, []);
  // Beside the cursor while an element is hovered; a clicked one's card stays where it was.
  useLayoutEffect(() => {
    if (followRef.current || !placed.current) place();
    if (!element) placed.current = false;
  });
  const rows = useMemo(() => (element ? elementFacts(element, rooms) : []), [element, rooms]);
  if (!element) return null;
  const type = element.element_type ?? 'element';
  const block: string | undefined = (element as any).cad?.block ?? (element.provenance as any)?.block;
  const kind = (element.component ?? type).replace(/^./, c => c.toUpperCase());
  const number = /:(\d+)$/.exec(element.element_id)?.[1];
  const title = element.name ? element.name.split(':')[0] : element.opening?.tag ? `${kind} ${element.opening.tag}`
    : block ? `${kind} · ${block}` : number != null ? `${kind} ${Number(number) + 1}` : kind;
  return (
    <div ref={ref} role="tooltip" style={{
      position: 'absolute', left: 14, top: 14, zIndex: 16777300, pointerEvents: 'none', width: 'max-content', maxWidth: 340,
      background: 'rgba(12,14,20,.94)', color: '#f1f5f9', borderRadius: 10, padding: '9px 12px 10px',
      border: '1px solid rgba(255,255,255,.12)', fontSize: 12, lineHeight: 1.35, boxShadow: '0 8px 28px rgba(0,0,0,.45)',
    }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, color: '#9aa6b8', fontSize: 11 }}>
        <span style={{ width: 8, height: 8, borderRadius: 2, background: element.color ?? componentColor(element.component ?? type) }} />
        {TYPE_LABEL[type] ?? type}
      </div>
      <div style={{ fontWeight: 700, fontSize: 13, margin: '2px 0 6px' }}>{title}</div>
      <div style={{ display: 'grid', gridTemplateColumns: 'auto 1fr', columnGap: 10, rowGap: 3 }}>
        {rows.map(([label, value, note], i) => (
          <Fragment key={i}>
            <div style={{ color: '#9aa6b8', whiteSpace: 'nowrap' }}>{label}</div>
            <div style={{ wordBreak: 'break-word' }}>
              {value}
              {note && <div style={{ color: '#9aa6b8', fontSize: 11 }}>{note}</div>}
            </div>
          </Fragment>
        ))}
      </div>
    </div>
  );
}

const DOOR_WOOD = '#8a5a33';
const DOOR_WOOD_PANEL = '#77492a';
const LIFT_STEEL = '#b7bcc2';
const LIFT_GLASS = '#8fb3cf';
const DOOR_PAINT = '#ece8df';
const DOOR_PAINT_PANEL = '#ddd7ca';
const HANDLE = '#9aa0a6';
const SILL_STONE = '#e6e1d6';
// LOD 500 presentation details (typical joinery sizes; the drawings give only the openings' sizes).
const TRIM_MM = 70;
const TRIM_PROUD_MM = 20;
const PANEL_PROUD_MM = 12;
const HANDLE_MM = 55;
const MUNTIN_MM = 30;
const SILL_OVERHANG_MM = 50;
const SILL_HEIGHT_MM = 40;
const DOOR_FRAME = '#4b3423';
const GLASS = '#8fc9ef';
const WINDOW_FRAME = '#e2e8f0';
const FRAME_MM = 50;

type Part = { from: number[]; to: number[]; color: string; opacity?: number; brick?: boolean };

/** One box between two corners given in model mm (x, y plan; z up). */
function PartBox({ part, onClick, onOver, onOut }: {
  part: Part; onClick: (e: any) => void; onOver: (e: any) => void; onOut: () => void;
}) {
  const [x0, y0, z0] = part.from;
  const [x1, y1, z1] = part.to;
  const size: [number, number, number] = [
    Math.max(Math.abs(x1 - x0), 1) / MM_PER_M, Math.max(Math.abs(z1 - z0), 1) / MM_PER_M, Math.max(Math.abs(y1 - y0), 1) / MM_PER_M,
  ];
  const position = toThree([(x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2]);
  const geometry = useMemo(() => {
    const box = new THREE.BoxGeometry(...size);
    if (part.brick) addWorldUVs(box);
    return box;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [size[0], size[1], size[2], part.brick]);
  return (
    <mesh geometry={geometry} position={position} castShadow receiveShadow onClick={onClick} onPointerOver={onOver} onPointerOut={onOut}>
      {part.brick ? (
        <meshStandardMaterial map={brickTexture(part.color)} roughness={0.9} />
      ) : (
        <meshStandardMaterial color={part.color} roughness={0.7} transparent={part.opacity !== undefined}
          opacity={part.opacity ?? 1} depthWrite={part.opacity === undefined} />
      )}
    </mesh>
  );
}

/**
 * A door, window or plain opening in a wall gap: the wall above (lintel) and below (sill) in the
 * wall's material, the door leaf or glass from LOD 300, frames from LOD 400, details on hover at 500.
 */
const Opening = memo(function Opening({
  element, lod, selected, onSelect, hovered = false, onHover, hostColor, inward,
}: {
  element: MeshElement; lod: LOD; selected: boolean; onSelect: (id: string) => void;
  hovered?: boolean; onHover?: (id: string | null) => void; hostColor: string;
  /** Storey centre (three.js units): the half of a brick lintel or sill towards it is plastered. */
  inward?: [number, number, number];
}) {
  const o = element.opening!;
  // A window in an office building's glass facade has dark aluminium frames, like the curtain wall round it.
  const facade = useContext(FacadeContext);
  const windowFrame = facade === 'glass' && element.is_external ? CURTAIN.mullion : WINDOW_FRAME;
  const parts = useMemo(() => {
    const vs = element.mesh.vertices;
    const xs = vs.map(v => v[0]), ys = vs.map(v => v[1]), zs = vs.map(v => v[2]);
    const [x0, x1, y0, y1, z0, z1] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys), Math.min(...zs), Math.max(...zs)];
    const sill = z0 + o.sill_mm, head = z0 + o.head_mm;
    const alongX = o.axis === 'h';
    // Slices across the wall thickness and along the gap.
    const across = (frac: number) => {
      const lo = alongX ? y0 : x0, hi = alongX ? y1 : x1, mid = (lo + hi) / 2, half = ((hi - lo) * frac) / 2;
      return [mid - half, mid + half];
    };
    const box = (a0: number, a1: number, c: number[], za: number, zb: number, color: string, opacity?: number): Part =>
      alongX ? { from: [a0, c[0], za], to: [a1, c[1], zb], color, opacity } : { from: [c[0], a0, za], to: [c[1], a1, zb], color, opacity };
    const a0 = alongX ? x0 : y0, a1 = alongX ? x1 : y1;
    const full = across(1);
    const list: Part[] = [];
    const color = selected ? SELECTED : hostColor;
    const brick = !selected && lod === '500' && hostColor === REAL.brick;
    // Wall above (lintel) and below (sill): brick outside; with a storey centre, the inner half is plaster.
    const wallPart = (za: number, zb: number) => {
      if (!brick || !inward) return [{ ...box(a0, a1, full, za, zb, color), brick }];
      const middle = (full[0] + full[1]) / 2;
      const centreAcross = (alongX ? inward[2] : inward[0]) * MM_PER_M;
      const innerHigh = centreAcross > middle;
      return [{ ...box(a0, a1, innerHigh ? [full[0], middle] : [middle, full[1]], za, zb, color), brick },
        box(a0, a1, innerHigh ? [middle, full[1]] : [full[0], middle], za, zb, REAL.plaster)];
    };
    if (lod === '100' || lod === '200') {
      // LOD 200: the wall as one approximate solid; the opening is cut from LOD 300.
      list.push(box(a0, a1, full, z0, z1, color));
      return { list, top: toThree([(x0 + x1) / 2, (y0 + y1) / 2, head + 400]) };
    }
    if (head < z1 - 1) list.push(...wallPart(head, z1));
    if (element.element_type === 'window' && sill > z0 + 1) list.push(...wallPart(z0, sill));
    // A door leaf as thick as the schedule says (else a typical share of the wall).
    const leafBand = o.leaf_thickness_mm && o.thickness_mm
      ? across(Math.min(0.9, Math.max(0.05, o.leaf_thickness_mm / o.thickness_mm))) : across(0.18);
    const drawnMullions = o.mullions_mm ?? [];
    const framed = lod === '400' || lod === '500';
    const inset = framed ? FRAME_MM : 0;
    const detailed = lod === '500';
    // LOD 500 trims: a board round the opening on both wall faces (presentation detail, not a drawing size).
    const trims = (bottom: number, color: string) => {
      const [lo, hi] = full;
      for (const [f0, f1] of [[hi, hi + TRIM_PROUD_MM], [lo - TRIM_PROUD_MM, lo]]) {
        list.push(box(a0 - TRIM_MM, a0, [f0, f1], bottom, head + TRIM_MM, color),
          box(a1, a1 + TRIM_MM, [f0, f1], bottom, head + TRIM_MM, color),
          box(a0 - TRIM_MM, a1 + TRIM_MM, [f0, f1], head, head + TRIM_MM, color));
      }
    };
    if (element.lift_door && lod !== '100' && lod !== '200') {
      const doorHead = Math.min(head, z0 + 2100);
      const mid = (a0 + a1) / 2;
      const leaf = across(0.2);
      list.push(box(a0 + inset, mid - 3, leaf, z0, doorHead - inset, selected ? SELECTED : LIFT_STEEL),
        box(mid + 3, a1 - inset, leaf, z0, doorHead - inset, selected ? SELECTED : LIFT_STEEL));
      if (doorHead < head - 1) list.push(box(a0, a1, full, doorHead, head, selected ? SELECTED : hostColor));
      if (framed) {
        const depth = across(0.6);
        list.push(box(a0, a0 + FRAME_MM, depth, z0, doorHead, HANDLE), box(a1 - FRAME_MM, a1, depth, z0, doorHead, HANDLE),
          box(a0, a1, depth, doorHead - FRAME_MM, doorHead, HANDLE));
      }
    } else if (element.element_type === 'door' && detailed) {
      const exterior = !!element.is_external;
      const leafColor = selected ? SELECTED : exterior ? DOOR_PAINT : DOOR_WOOD;
      const panelColor = selected ? SELECTED : exterior ? DOOR_PAINT_PANEL : DOOR_WOOD_PANEL;
      const frameColor = exterior ? windowFrame : DOOR_FRAME;
      const leaves = o.leaves ?? (a1 - a0 >= 1100 ? 2 : 1);
      const leafWidth = (a1 - a0 - 2 * FRAME_MM) / leaves;
      const leaf = leafBand;
      for (let n = 0; n < leaves; n += 1) {
        const l0 = a0 + FRAME_MM + n * leafWidth, l1 = l0 + leafWidth;
        list.push(box(l0 + 2, l1 - 2, leaf, z0 + 10, head - FRAME_MM, leafColor));
        // Raised panels on both faces: 2 x 3 on a single leaf, 1 x 3 on each of a pair.
        const cols = leaves === 1 ? 2 : 1, rows = 3, margin = 110, gap = 90;
        const pw = (leafWidth - 2 * margin - (cols - 1) * gap) / cols;
        const ph = (head - FRAME_MM - z0 - 2 * margin - (rows - 1) * gap) / rows;
        for (let c = 0; c < cols; c += 1) {
          for (let r = 0; r < rows; r += 1) {
            const p0 = l0 + margin + c * (pw + gap), q0 = z0 + margin + r * (ph + gap);
            list.push(box(p0, p0 + pw, [leaf[1], leaf[1] + PANEL_PROUD_MM], q0, q0 + ph, panelColor),
              box(p0, p0 + pw, [leaf[0] - PANEL_PROUD_MM, leaf[0]], q0, q0 + ph, panelColor));
          }
        }
        // Handle at the latch side, on both faces.
        const latch = leaves === 1 ? l1 - 90 : (n === 0 ? l1 - 70 : l0 + 40);
        list.push(box(latch, latch + 30, [leaf[0] - HANDLE_MM, leaf[1] + HANDLE_MM], z0 + 1000, z0 + 1030, HANDLE));
      }
      const depth = across(0.7);
      list.push(box(a0, a0 + FRAME_MM, depth, z0, head, frameColor), box(a1 - FRAME_MM, a1, depth, z0, head, frameColor),
        box(a0, a1, depth, head - FRAME_MM, head, frameColor));
      trims(z0, frameColor);
    } else if (element.element_type === 'window' && detailed) {
      const glass = across(0.1);
      list.push(box(a0 + FRAME_MM, a1 - FRAME_MM, glass, sill + FRAME_MM, head - FRAME_MM, selected ? SELECTED : GLASS, 0.4));
      const depth = across(0.5);
      list.push(box(a0, a0 + FRAME_MM, depth, sill, head, windowFrame), box(a1 - FRAME_MM, a1, depth, sill, head, windowFrame),
        box(a0, a1, depth, head - FRAME_MM, head, windowFrame), box(a0, a1, depth, sill, sill + FRAME_MM, windowFrame));
      // Mullions where the plan draws them; otherwise glazing bars about every 600 mm. A bar across the middle.
      const bars = across(0.25);
      const bays = Math.max(2, Math.round((a1 - a0) / 600));
      if (drawnMullions.length) {
        for (const at of drawnMullions) list.push(box(a0 + at - 25, a0 + at + 25, across(0.5), sill, head, windowFrame));
      } else {
        for (let k = 1; k < bays; k += 1) {
          const at = a0 + ((a1 - a0) * k) / bays;
          list.push(box(at - MUNTIN_MM / 2, at + MUNTIN_MM / 2, bars, sill + FRAME_MM, head - FRAME_MM, windowFrame));
        }
      }
      if (head - sill > 700) {
        const mid = (sill + head) / 2;
        list.push(box(a0 + FRAME_MM, a1 - FRAME_MM, bars, mid - MUNTIN_MM / 2, mid + MUNTIN_MM / 2, windowFrame));
      }
      // Sill projecting from both wall faces, and trims round the opening.
      const [lo, hi] = full;
      list.push(box(a0 - SILL_OVERHANG_MM, a1 + SILL_OVERHANG_MM, [lo - SILL_OVERHANG_MM, hi + SILL_OVERHANG_MM],
        sill - SILL_HEIGHT_MM, sill, SILL_STONE));
      trims(sill, windowFrame);
    } else if (element.element_type === 'door') {
      const wood = selected ? SELECTED : DOOR_WOOD;
      if (o.leaves === 2) {                          // a pair of leaves, as the door schedule says
        const mid = (a0 + a1) / 2;
        list.push(box(a0 + inset, mid - 4, leafBand, z0, head - inset, wood), box(mid + 4, a1 - inset, leafBand, z0, head - inset, wood));
      } else {
        list.push(box(a0 + inset, a1 - inset, leafBand, z0, head - inset, wood));
      }
      if (framed) {
        const depth = across(0.7);
        list.push(box(a0, a0 + FRAME_MM, depth, z0, head, DOOR_FRAME), box(a1 - FRAME_MM, a1, depth, z0, head, DOOR_FRAME),
          box(a0, a1, depth, head - FRAME_MM, head, DOOR_FRAME));
      }
    } else if (element.element_type === 'window') {
      list.push(box(a0 + inset, a1 - inset, across(0.1), sill + inset, head - inset, selected ? SELECTED : GLASS, 0.45));
      if (framed) {
        const depth = across(0.5);
        list.push(box(a0, a0 + FRAME_MM, depth, sill, head, windowFrame), box(a1 - FRAME_MM, a1, depth, sill, head, windowFrame),
          box(a0, a1, depth, head - FRAME_MM, head, windowFrame), box(a0, a1, depth, sill, sill + FRAME_MM, windowFrame));
        if (drawnMullions.length) {
          for (const at of drawnMullions) list.push(box(a0 + at - 25, a0 + at + 25, depth, sill, head, windowFrame));
        } else if (a1 - a0 > 1200) {
          const mid = (a0 + a1) / 2;
          list.push(box(mid - FRAME_MM / 2, mid + FRAME_MM / 2, depth, sill, head, windowFrame));
        }
      }
    }
    return { list, top: toThree([(x0 + x1) / 2, (y0 + y1) / 2, head + 400]) };
  }, [element, lod, selected, hostColor, o, inward, windowFrame]);

  const click = (event: any) => {
    event.stopPropagation();
    if ((event.delta ?? 0) <= CLICK_SLOP_PX) onSelect(element.element_id);
  };
  const over = (event: any) => { event.stopPropagation(); document.body.style.cursor = 'pointer'; onHover?.(element.element_id); };
  const out = () => { document.body.style.cursor = ''; onHover?.(null); };
  const kind = element.element_type === 'opening' ? 'Opening' : element.element_type === 'door' ? 'Door' : 'Window';
  return (
    <group>
      {parts.list.map((part, i) => <PartBox key={i} part={part} onClick={click} onOver={over} onOut={out} />)}
      {lod === '500' && (hovered || selected) && (
        <Html position={parts.top} center style={{ pointerEvents: 'none' }}>
          <div style={{ background: 'rgba(15,23,42,.85)', color: '#f8fafc', fontSize: 10, padding: '2px 6px', borderRadius: 4, whiteSpace: 'nowrap' }}>
            {kind}{o.tag ? ` ${o.tag}` : ''} · {Math.round(o.width_mm)} × {Math.round(o.head_mm - o.sill_mm)} mm
            {o.height_source === 'assumed_typical' ? ' (height assumed)' : ''}
          </div>
        </Html>
      )}
    </group>
  );
});

const isOpening = (e: MeshElement) => e.detected_by === 'wall_gap';

/** If the plan image cannot load, show a grid instead of crashing the page. */
class GroundFallback extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed
      ? <gridHelper args={[200, 40, '#94a3b8', '#cbd5e1']} />
      : this.props.children;
  }
}

function PlanGround({ url, sizeMm }: { url: string; sizeMm: number[] }) {
  const texture = useLoader(THREE.TextureLoader, url);
  useEffect(() => {
    texture.colorSpace = THREE.SRGBColorSpace;
    texture.anisotropy = 8;
    texture.needsUpdate = true;
  }, [texture]);
  const width = sizeMm[0] / MM_PER_M;
  const depth = sizeMm[1] / MM_PER_M;
  return (
    <mesh rotation={[-Math.PI / 2, 0, 0]} position={[width / 2, -0.01, depth / 2]} receiveShadow>
      <planeGeometry args={[width, depth]} />
      <meshStandardMaterial map={texture} roughness={1} />
    </mesh>
  );
}

function DrawingModelView({
  projectId,
  drawingId,
}: {
  projectId: string;
  drawingId: string;
}) {
  const [model, setModel] = useState<MeshResponse | null>(null);
  const [status, setStatus] = useState<'loading' | 'none' | 'ready' | 'error'>('loading');
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [lod, setLod] = useState<LOD>('300');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  // Frame the confirmed walls by default; the whole sheet is one click away.
  const [frame, setFrame] = useState<'walls' | 'sheet'>('walls');
  const [showDrawing, setShowDrawing] = useState(true);
  const [frameNonce, setFrameNonce] = useState(0);

  const load = useCallback(async () => {
    setStatus('loading');
    setSelectedId(null);
    try {
      const response = await fetch(`${API}/projects/${projectId}/drawings/${drawingId}/meshes`);
      const body = await response.json().catch(() => ({}));
      if (response.status === 404) {
        setModel(null);
        setStatus('none');
        return;
      }
      if (!response.ok) throw new Error(formatDetail(body?.detail) || `Request failed (${response.status})`);
      setModel(body as MeshResponse);
      setStatus('ready');
    } catch (err) {
      setMessage(err instanceof Error ? err.message : 'Could not load the model.');
      setStatus('error');
    }
  }, [projectId, drawingId]);

  useEffect(() => {
    setMessage('');
    load();
  }, [load]);

  async function generate() {
    setBusy(true);
    setMessage('');
    try {
      const response = await fetch(
        `${API}/projects/${projectId}/geometry/stage5-4/generate?drawing_id=${drawingId}&page_number=${PAGE_NUMBER}`,
        { method: 'POST' },
      );
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(formatDetail(body?.detail) || `Generation failed (${response.status})`);
      const { meshes_built, failed } = body.summary;
      setMessage(`Generated ${meshes_built} wall mesh(es)${failed ? `; ${failed} failed checks` : ''}.`);
      await load();
    } catch (err) {
      setMessage(err instanceof Error ? err.message : 'Generation failed.');
    } finally {
      setBusy(false);
    }
  }

  const visible = useMemo(
    () => (model?.elements ?? []).filter(e => Number(lod) >= (e.lod?.minimum_lod ?? 300)),
    [model, lod],
  );
  const selected = model?.elements.find(e => e.element_id === selectedId) ?? null;
  const sizeMm = model?.page?.size_mm ?? null;
  const previewUrl = `${API}/projects/${projectId}/phase6/preview/${drawingId}?page_number=${PAGE_NUMBER}`;
  // With no walls visible (LOD 100/200) there is nothing to frame but the sheet.
  // Without the drawing underlay there is no sheet to frame: frame the model.
  const effectiveFrame = !showDrawing ? 'walls' : visible.length > 0 ? frame : 'sheet';
  const modelOnly = (
    <>
      <gridHelper args={[300, 60, '#b6c2cf', '#dbe2ea']} position={[30, -0.01, 40]} />
      <ContactShadows position={[30, 0, 40]} scale={200} blur={2.5} far={40} opacity={0.35} frames={1} resolution={1024} />
    </>
  );
  const ground = !showDrawing ? modelOnly : sizeMm ? (
    <GroundFallback>
      <Suspense fallback={null}>
        <PlanGround url={previewUrl} sizeMm={sizeMm} />
      </Suspense>
    </GroundFallback>
  ) : (
    <gridHelper args={[200, 40, '#94a3b8', '#cbd5e1']} />
  );

  const generateButton = (
    <button className="primary" disabled={busy} onClick={generate}>
      {busy ? 'Generating…' : model ? 'Regenerate from confirmed walls' : 'Generate 3D model from confirmed walls'}
    </button>
  );

  if (status === 'loading') return <div className="message">Loading 3D model...</div>;

  if (status !== 'ready' || !model) {
    return (
      <div style={{ display: 'grid', gap: 12 }}>
        <div className="message">
          {status === 'error'
            ? message
            : "No 3D model has been made from this PDF drawing yet: confirm its walls in section 04, then generate. If the project's 3D model comes from its CAD/BIM files (DXF, DWG, IFC), see it under Whole building and use the Floor buttons to show one floor."}
        </div>
        <div>{generateButton}</div>
        {status === 'none' && message && <div className="message" style={{ color: 'var(--warn)' }}>{message}</div>}
      </div>
    );
  }

  return (
    <div style={{ display: 'grid', gap: 14, color: 'var(--ink-2)', fontSize: 13 }}>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 18, alignItems: 'center' }}>
        <span>Walls in model: {model.serving_gate.served}</span>
        <span style={{ color: model.serving_gate.withheld ? 'var(--warn)' : undefined }}>
          Withheld: {model.serving_gate.withheld}
        </span>
        <span>Stage {model.stage}</span>
        <div style={{ marginLeft: 'auto' }}>{generateButton}</div>
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <span style={{ color: 'var(--muted)', fontSize: 12 }}>Level of detail</span>
        {LODS.map(level => (
          <button key={level} onClick={() => setLod(level)} style={lodButton(lod === level)}>
            LOD {level}
          </button>
        ))}
        <span style={{ color: 'var(--muted)', fontSize: 12, marginLeft: 12 }}>Frame</span>
        <button
          onClick={() => { setFrame('walls'); setFrameNonce(n => n + 1); }}
          disabled={visible.length === 0}
          style={lodButton(effectiveFrame === 'walls')}
        >
          Walls
        </button>
        <button
          onClick={() => { setFrame('sheet'); setFrameNonce(n => n + 1); }}
          disabled={!showDrawing}
          style={lodButton(effectiveFrame === 'sheet')}
        >
          Whole sheet
        </button>
        <span style={{ color: 'var(--muted)', fontSize: 12, marginLeft: 12 }}>Drawing underlay</span>
        <button onClick={() => { setShowDrawing(true); setFrameNonce(n => n + 1); }} style={lodButton(showDrawing)}>
          Show
        </button>
        <button onClick={() => { setShowDrawing(false); setFrameNonce(n => n + 1); }} style={lodButton(!showDrawing)}>
          Hide (model only)
        </button>
      </div>

      <div style={noteStyle}>{LOD_NOTES[lod]}</div>

      <div style={{
        height: 560, width: '100%', overflow: 'hidden', borderRadius: 14,
        border: '1px solid var(--line)', background: 'radial-gradient(circle at 50% 28%, #1B2A55 0%, #111B38 52%, #0A1022 100%)',
      }}>
        <Canvas shadows camera={{ position: [60, 90, 140], fov: 45, near: 0.1, far: 5000 }}>
          <RenderBudget idle={5000} />
          <hemisphereLight args={['#ffffff', '#b0a998', 0.6]} />
          <ambientLight intensity={0.35} />
          <directionalLight
            position={[120, 180, 60]}
            intensity={1.4}
            castShadow
            shadow-mapSize-width={2048}
            shadow-mapSize-height={2048}
            shadow-camera-left={-200}
            shadow-camera-right={200}
            shadow-camera-top={200}
            shadow-camera-bottom={-200}
            shadow-camera-far={600}
          />
          <Suspense fallback={null}>
            {/* Bounds frames only what is inside it: the walls by default, or the whole sheet.
                The key remounts it so switching target or LOD re-frames the camera. */}
            <Bounds
              key={`${effectiveFrame}-${frameNonce}`}
              fit
              clip
              observe
              margin={effectiveFrame === 'walls' ? 1.6 : 1.15}
            >
              <group onPointerMissed={() => setSelectedId(null)}>
                {effectiveFrame === 'sheet' && ground}
                {visible.map(element => isOpening(element) ? (
                  <Opening
                    key={element.element_id}
                    element={element}
                    lod={lod}
                    selected={element.element_id === selectedId}
                    onSelect={setSelectedId}
                    hostColor={lod === '500' ? componentColor(element.host_component ?? 'wall') : CONCRETE}
                  />
                ) : (
                  <Wall
                    key={element.element_id}
                    element={element}
                    lod={lod}
                    selected={element.element_id === selectedId}
                    onSelect={setSelectedId}
                  />
                ))}
              </group>
            </Bounds>
            {effectiveFrame === 'walls' && ground}
          </Suspense>
          <OrbitControls makeDefault maxPolarAngle={Math.PI / 2.05} />
        </Canvas>
      </div>

      <small style={{ color: 'var(--muted)' }}>
        {model.drawing_title} · Page {PAGE_NUMBER} · page-local metres from a calibration that still
        requires verification
        {model.calibration ? ` (${model.calibration.millimetres_per_pdf_point.toFixed(3)} mm per PDF point)` : ''}
        {' '}· wall bases at page-local zero; floor levels not yet associated · drag to orbit, right-drag to pan,
        scroll to zoom, click a wall to inspect.
      </small>

      {message && <div className="message">{message}</div>}

      {selected && (
        <div style={{ ...noteStyle, display: 'grid', gap: 6 }}>
          <strong style={{ color: 'var(--ink)' }}>
            {(selected.component ?? 'wall').replace(/^./, c => c.toUpperCase())} · {selected.element_id}
          </strong>
          <span>
            Length {mm(selected.dimensions_mm.length)} · Thickness {mm(selected.dimensions_mm.thickness)} ·
            Height {mm(selected.dimensions_mm.height)} · Volume{' '}
            {selected.dimensions_mm.volume == null ? '—' : (selected.dimensions_mm.volume / 1e9).toFixed(2)} m³
          </span>
          {selected.height_verification && (
            <span>
              Height confirmed by {selected.height_verification.reviewer ?? 'reviewer'} from “
              {(selected.height_verification.printed_measurements ?? []).join(', ')}” · verification{' '}
              {selected.height_verification.verification_id}
            </span>
          )}
          {selected.provenance?.source_lines && (
            <span>
              Source lines:{' '}
              {Object.entries(selected.provenance.source_lines)
                .map(([key, ref]) => `${key} (${ref.path_index}, ${ref.item_index})`)
                .join(' · ')}
            </span>
          )}
        </div>
      )}

      {model.withheld_elements.length > 0 && (
        <details>
          <summary>{model.withheld_elements.length} element(s) withheld by the height gate</summary>
          <ul>
            {model.withheld_elements.map((item, index) => (
              <li key={index}>
                {item.element_id ?? 'unknown element'}: {item.reasons.join(' ')}
              </li>
            ))}
          </ul>
        </details>
      )}

      {model.limitations && (
        <details>
          <summary>Model limitations</summary>
          <ul>{model.limitations.map((item, index) => <li key={index}>{item}</li>)}</ul>
        </details>
      )}
    </div>
  );
}

const noteStyle: React.CSSProperties = {
  padding: '10px 12px',
  border: '1px solid var(--line)',
  borderRadius: 12,
  background: 'var(--surface-2)',
  fontSize: 12,
  lineHeight: 1.6,
};

// Innoclique brand: the chosen option is outlined in orange on a warm tint, the others sit on navy.
function lodButton(active: boolean): React.CSSProperties {
  return {
    padding: '8px 13px',
    borderRadius: 999,
    border: `1px solid ${active ? 'var(--orange)' : 'var(--line-2)'}`,
    background: active ? 'var(--orange-soft)' : 'var(--surface)',
    color: active ? 'var(--ink)' : 'var(--ink-2)',
    fontWeight: active ? 700 : 500,
    cursor: 'pointer',
    fontSize: 12,
    transition: 'background .15s, border-color .15s',
  };
}

type BuildingElement = MeshElement & {
  drawing_id: string;
  drawing_title: string | null;
  storey: { placement_id: string; base_level_key: string; base_elevation_mm: number };
};

type BuildingResponse = {
  facade?: { style: string; basis: string } | null;
  summary: {
    placed_plans: number; plans_in_model: number; walls_served: number; walls_withheld: number; plans_excluded: number;
    walls_superseded?: number; walls_joined?: number; columns_to_review?: number;
    doors?: number; windows?: number; openings?: number; rooms?: number;
  };
  storeys: {
    placement_id: string;
    drawing_title: string | null;
    base_level_key: string;
    base_elevation_mm: number;
    top_level_key: string | null;
    storey_height_mm: number | null;
    reference_label: string;
    walls_served: number;
    walls_withheld: number;
  }[];
  elements: BuildingElement[];
  superseded_elements?: { element_id: string; superseded_by: string; reason: string }[];
  rooms?: RoomLabel[];
  source?: { type: string; files: string[]; structure?: string };
  parameters?: { name: string; value: unknown; text: string | null; drawing?: string | null; assumed?: string }[];
  lod_notes?: Record<string, string>;
  slabs?: SlabData[];
  summary_note?: string;
  withheld_elements: { element_id: string | null; drawing_id: string; reasons: string[] }[];
  excluded_plans: { drawing_id: string; drawing_title: string | null; reason: string }[];
  limitations: string[];
};

/** A short floor name from the plan's title ("GROUND FLOOR", "BASEMENT - UPPER LEVEL"), else its level. */
function floorName(storey: { drawing_title: string | null; base_level_key: string; base_elevation_mm: number }) {
  const title = `${storey.drawing_title ?? ''} ${storey.base_level_key ?? ''}`.toUpperCase()
    .replace(/\.(PDF|DXF|IFC)\b/g, ' ').replace(/[_]+/g, ' ');
  const match = title.match(
    /\b(?:LOWER |UPPER )?(?:BASEMENT|GROUND|FIRST|SECOND|THIRD|FOURTH|FIFTH|SIXTH|MEZZANINE|TERRACE|ROOF|TYPICAL|PODIUM)(?: FLOOR)?(?: PLAN)?(?: - (?:UPPER|LOWER) LEVEL)?/);
  const name = match ? match[0].replace(' PLAN', '') : `Level ${elevation(storey.base_elevation_mm)}`;
  return name.toLowerCase().replace(/(^|\s|-)\w/g, c => c.toUpperCase());
}

type RoomLabel = {
  name: string; size_mm: number[] | null; position_mm: number[]; storey: { placement_id: string };
  bounds_mm?: number[];
};

const ROOM_FOV = 85;
const ROOM_FOV_RANGE: [number, number] = [45, 100];

/**
 * Inside a room the lens widens (85 degrees, like a wide-angle photo) and the near plane comes in. The mouse
 * wheel widens or narrows the view (45-100 degrees) instead of moving the camera.
 */
function RoomLens({ inside }: { inside: boolean }) {
  const camera = useThree(state => state.camera) as THREE.PerspectiveCamera;
  const element = useThree(state => state.gl.domElement);
  useEffect(() => {
    const saved = { fov: camera.fov, near: camera.near };
    if (!inside) return undefined;
    camera.fov = ROOM_FOV;
    camera.near = 0.05;
    camera.updateProjectionMatrix();
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      camera.fov = Math.min(ROOM_FOV_RANGE[1], Math.max(ROOM_FOV_RANGE[0], camera.fov + event.deltaY * 0.04));
      camera.updateProjectionMatrix();
    };
    element.addEventListener('wheel', onWheel, { passive: false });
    return () => {
      element.removeEventListener('wheel', onWheel);
      camera.fov = saved.fov;
      camera.near = saved.near;
      camera.updateProjectionMatrix();
    };
  }, [inside, camera, element]);
  return null;
}

function elevation(mmValue: number) {
  const sign = mmValue >= 0 ? '+' : '−';
  return `${sign}${Math.abs(mmValue / 1000).toFixed(2)} m`;
}

type SlabData = {
  element_id: string;
  level_key: string;
  elevation_mm: number;
  outline_mm: number[][];
  outline_method?: string;
  // polygons_mm: the same cells, cut along slanted walls (present only where a cut was needed).
  footprint?: { rects_mm: number[][]; edges_mm: number[][]; area_m2: number; method: string;
    polygons_mm?: number[][][] } | null;
  approximate: boolean;
  thickness_mm?: number | null;
  role?: 'roof' | 'floor' | 'ceiling';
  lod: { minimum_lod: number };
};

/**
 * Approximate slab: a flat plate at the slab level (thickness not established),
 * over the area enclosed by the storey's walls and columns, with its outline.
 */
function SlabBand({ slab, finish }: { slab: SlabData; finish: 'floor' | 'ceiling' }) {
  // Slab edge from the noted thickness, standing a hair proud of the wall faces so it reads as a band.
  const t = (slab.thickness_mm ?? 0) / MM_PER_M, proud = 0.05, top = slab.elevation_mm / MM_PER_M;
  const materials = useMemo(() => {
    const side = new THREE.MeshStandardMaterial({ color: REAL.band, roughness: 0.8 });
    const upper = new THREE.MeshStandardMaterial({ color: finish === 'floor' ? REAL.floor : REAL.ceiling, roughness: 0.9 });
    const lower = new THREE.MeshStandardMaterial({ color: REAL.ceiling, roughness: 0.9 });
    return [side, side, upper, lower, side, side];
  }, [finish]);
  // Cells cut along a slanted wall: extruded as drawn (no proud edge), so they end at the wall's face.
  const cut = useMemo(() => {
    const polygons = slab.footprint?.polygons_mm;
    if (!polygons?.length) return null;
    const geometries = polygons.map(poly => {
      const shape = new THREE.Shape(poly.map(([x, y]) => new THREE.Vector2(x / MM_PER_M, y / MM_PER_M)));
      const g = new THREE.ExtrudeGeometry(shape, { depth: t, bevelEnabled: false });
      g.rotateX(Math.PI / 2);                       // shape (x, plan y) -> three (x, z); extrusion goes down
      g.translate(0, top, 0);
      return g;
    });
    // One mesh for the whole slab: a slab cut along slanted walls has a thousand or more pieces.
    const merged = mergeGeometries(geometries, false);
    geometries.forEach(g => g.dispose());
    return merged;
  }, [slab, t, top]);
  if (cut) {
    return (
      <mesh geometry={cut} castShadow receiveShadow>
        <meshStandardMaterial color={finish === 'floor' ? REAL.floor : REAL.ceiling} roughness={0.9} />
      </mesh>
    );
  }
  return (
    <group>
      {(slab.footprint?.rects_mm ?? []).map(([x0, y0, x1, y1], i) => (
        <mesh key={i} material={materials} castShadow receiveShadow
          position={[(x0 + x1) / 2 / MM_PER_M, top - t / 2, (y0 + y1) / 2 / MM_PER_M]}>
          <boxGeometry args={[(x1 - x0) / MM_PER_M + 2 * proud, t, (y1 - y0) / MM_PER_M + 2 * proud]} />
        </mesh>
      ))}
    </group>
  );
}

function Slab({ slab, opacity, finish }: { slab: SlabData; opacity: number; finish?: 'roof' | 'floor' | 'ceiling' }) {
  if ((finish === 'floor' || finish === 'ceiling') && slab.thickness_mm && slab.footprint?.rects_mm?.length) {
    return <SlabBand slab={slab} finish={finish} />;
  }
  return <SlabPlate slab={slab} opacity={opacity} finish={finish} />;
}

function SlabPlate({ slab, opacity, finish }: { slab: SlabData; opacity: number; finish?: 'roof' | 'floor' | 'ceiling' }) {
  // An office building's flat roof is a grey membrane, not clay tiles.
  const facade = useContext(FacadeContext);
  // At LOD 500 the roof sits a hair above the wall tops so their outlines do not show through it.
  const y = slab.elevation_mm / MM_PER_M + (finish === 'roof' ? 0.02 : 0);
  const { plate, outline } = useMemo(() => {
    const positions: number[] = [];
    const lines: number[] = [];
    if (slab.footprint?.polygons_mm?.length) {
      // Cells cut along slanted walls: convex, so a fan from the first corner covers each.
      for (const poly of slab.footprint.polygons_mm) {
        for (let i = 1; i + 1 < poly.length; i += 1) {
          positions.push(poly[0][0] / MM_PER_M, y, poly[0][1] / MM_PER_M,
            poly[i][0] / MM_PER_M, y, poly[i][1] / MM_PER_M,
            poly[i + 1][0] / MM_PER_M, y, poly[i + 1][1] / MM_PER_M);
        }
      }
      for (const [x0, y0, x1, y1] of slab.footprint.edges_mm) {
        lines.push(x0 / MM_PER_M, y + 0.02, y0 / MM_PER_M, x1 / MM_PER_M, y + 0.02, y1 / MM_PER_M);
      }
    } else if (slab.footprint) {
      for (const [x0, y0, x1, y1] of slab.footprint.rects_mm) {
        const a = [x0 / MM_PER_M, y, y0 / MM_PER_M];
        const b = [x1 / MM_PER_M, y, y0 / MM_PER_M];
        const c = [x1 / MM_PER_M, y, y1 / MM_PER_M];
        const d = [x0 / MM_PER_M, y, y1 / MM_PER_M];
        positions.push(...a, ...b, ...c, ...a, ...c, ...d);
      }
      for (const [x0, y0, x1, y1] of slab.footprint.edges_mm) {
        lines.push(x0 / MM_PER_M, y + 0.02, y0 / MM_PER_M, x1 / MM_PER_M, y + 0.02, y1 / MM_PER_M);
      }
    } else {
      const pts = slab.outline_mm;
      for (let i = 1; i + 1 < pts.length; i += 1) {
        positions.push(pts[0][0] / MM_PER_M, y, pts[0][1] / MM_PER_M,
          pts[i][0] / MM_PER_M, y, pts[i][1] / MM_PER_M,
          pts[i + 1][0] / MM_PER_M, y, pts[i + 1][1] / MM_PER_M);
      }
      pts.forEach((p, i) => {
        const q = pts[(i + 1) % pts.length];
        lines.push(p[0] / MM_PER_M, y + 0.02, p[1] / MM_PER_M, q[0] / MM_PER_M, y + 0.02, q[1] / MM_PER_M);
      });
    }
    const plateGeometry = new THREE.BufferGeometry();
    plateGeometry.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3));
    plateGeometry.setAttribute('uv', new THREE.Float32BufferAttribute(
      positions.flatMap((v, i) => (i % 3 === 1 ? [] : [v])), 2));
    plateGeometry.computeVertexNormals();
    const outlineGeometry = new THREE.BufferGeometry();
    outlineGeometry.setAttribute('position', new THREE.Float32BufferAttribute(lines, 3));
    return { plate: plateGeometry, outline: outlineGeometry };
  }, [slab, y]);
  if (finish) {
    return (
      <mesh geometry={plate} receiveShadow castShadow={finish === 'roof'}>
        {finish === 'roof' && facade === 'glass' ? (
          <meshStandardMaterial color={CURTAIN.membrane} roughness={0.95} side={THREE.DoubleSide} />
        ) : finish === 'roof' ? (
          <meshStandardMaterial map={roofTileTexture(REAL.roof)} roughness={0.85} side={THREE.DoubleSide} />
        ) : (
          <meshStandardMaterial color={finish === 'ceiling' ? REAL.ceiling : REAL.floor} roughness={0.9}
            side={THREE.DoubleSide} polygonOffset polygonOffsetFactor={1} polygonOffsetUnits={1} />
        )}
      </mesh>
    );
  }
  return (
    <group>
      <mesh geometry={plate} receiveShadow>
        <meshStandardMaterial color="#d9dee4" transparent opacity={opacity} side={THREE.DoubleSide}
          depthWrite={false} polygonOffset polygonOffsetFactor={1} polygonOffsetUnits={1} />
      </mesh>
      <lineSegments geometry={outline}>
        <lineBasicMaterial color="#64748b" />
      </lineSegments>
    </group>
  );
}

// Plan centre of each storey (three.js units), to tell an outside wall's inner face from its outer face.
function storeyCentres(elements: BuildingElement[]): Record<string, [number, number, number]> {
  const boxes: Record<string, number[]> = {};
  elements.forEach(e => {
    if (e.element_type !== 'wall' || !e.is_external) return;
    const b = boxes[e.storey.placement_id] ?? [Infinity, Infinity, -Infinity, -Infinity];
    e.mesh.vertices.forEach(v => { b[0] = Math.min(b[0], v[0]); b[1] = Math.min(b[1], v[1]); b[2] = Math.max(b[2], v[0]); b[3] = Math.max(b[3], v[1]); });
    boxes[e.storey.placement_id] = b;
  });
  const centres: Record<string, [number, number, number]> = {};
  Object.entries(boxes).forEach(([id, b]) => { centres[id] = toThree([(b[0] + b[2]) / 2, (b[1] + b[3]) / 2, 0]); });
  return centres;
}

export type ShowcaseSummary = { elements: number; storeys: number; rooms: number; furniture: number };

/**
 * The landing page's showcase: a built model turning slowly at the chosen LOD, with the same look as the
 * viewer but no editing tools. Drag to turn it; it keeps turning by itself unless the visitor prefers less motion.
 */
export function ShowcaseModel({ url, lod = '500', onLoaded }: {
  url: string; lod?: LOD; onLoaded?: (summary: ShowcaseSummary) => void;
}) {
  const [data, setData] = useState<BuildingResponse | null>(null);
  const [failed, setFailed] = useState(false);
  const loaded = useRef(onLoaded);
  loaded.current = onLoaded;
  useEffect(() => {
    let cancelled = false;
    fetch(url)
      .then(response => { if (!response.ok) throw new Error(String(response.status)); return response.json(); })
      .then((body: BuildingResponse) => {
        if (cancelled) return;
        setData(body);
        loaded.current?.({
          elements: body.elements.length, storeys: body.storeys.length, rooms: (body.rooms ?? []).length,
          furniture: body.elements.filter(e => e.element_type === 'furniture').length,
        });
      })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [url]);

  const visible = useMemo(() => (data?.elements ?? []).filter(
    e => Number(lod) >= (e.lod?.minimum_lod ?? 300) && Number(lod) <= (e.lod?.maximum_lod ?? 500)), [data, lod]);
  const centres = useMemo(() => storeyCentres(data?.elements ?? []), [data]);
  // Where the model stands and how big it is (three.js units), for the ground shadow and the light.
  const ground = useMemo(() => {
    const vs = (data?.elements ?? []).flatMap(e => e.mesh.vertices);
    if (!vs.length) return { centre: [0, 0, 0] as [number, number, number], size: 20 };
    const xs = vs.map(v => v[0]), ys = vs.map(v => v[1]), zs = vs.map(v => v[2]);
    const [x0, x1, y0, y1] = [minOf(xs), maxOf(xs), minOf(ys), maxOf(ys)];
    return {
      centre: toThree([(x0 + x1) / 2, (y0 + y1) / 2, minOf(zs)]),
      size: Math.max(x1 - x0, y1 - y0) / MM_PER_M,
    };
  }, [data]);
  const calm = useMemo(() => typeof window !== 'undefined'
    && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches, []);
  const noop = useCallback(() => {}, []);

  if (failed) return <div className="showcase-state">The sample model could not be loaded.</div>;
  if (!data) return <div className="showcase-state"><span className="loader" /> Loading the sample model…</div>;

  const [cx, gy, cz] = ground.centre;
  const reach = ground.size * 1.5 + 10;
  return (
    <Canvas shadows dpr={[1, 1.75]} gl={{ alpha: true, antialias: true }}
      camera={{ position: [cx - 40, gy + 26, cz + 58], fov: 34, near: 0.1, far: 3000 }}>
      <RenderBudget />
      <hemisphereLight args={['#ffffff', '#9fb3d6', 0.8]} />
      <ambientLight intensity={0.25} />
      <directionalLight position={[cx - 30, gy + 60, cz + 40]} intensity={1.6} castShadow shadow-bias={-0.0004}
        shadow-mapSize-width={2048} shadow-mapSize-height={2048}
        shadow-camera-left={-reach} shadow-camera-right={reach} shadow-camera-top={reach} shadow-camera-bottom={-reach}
        shadow-camera-far={400} />
      <directionalLight position={[cx + 50, gy + 25, cz - 40]} intensity={0.45} color="#ffd9b8" />
      <Suspense fallback={null}>
        <Bounds key={`showcase-${lod}`} fit clip margin={1.22}>
          <group>
            {visible.map(element => isOpening(element) ? (
              <Opening key={element.element_id} element={element} lod={lod} selected={false} onSelect={noop}
                inward={lod === '500' && element.is_external ? centres[element.storey.placement_id] : undefined}
                hostColor={lod !== '500' ? CONCRETE
                  : (wallFinish(element.host_component ?? '',
                      element.is_external ?? /brick|exterior|external/i.test(element.host_component ?? '')) ?? REAL.brick)} />
            ) : (
              <Wall key={element.element_id} element={element} lod={lod} selected={false} onSelect={noop}
                showLabel={false} look="realistic"
                inward={lod === '500' && element.is_external ? centres[element.storey.placement_id] : undefined} />
            ))}
            {(data.slabs ?? []).filter(slab => Number(lod) >= slab.lod.minimum_lod).map(slab => (
              <Slab key={slab.element_id} slab={slab} opacity={lod === '200' ? 0.8 : 0.4}
                finish={lod === '500' ? slab.role ?? 'floor' : undefined} />
            ))}
          </group>
        </Bounds>
        <ContactShadows position={[cx, gy + 0.01, cz]} scale={ground.size * 2.2 + 10} blur={2.4} far={20}
          opacity={0.55} frames={1} resolution={1024} color="#020817" />
      </Suspense>
      <OrbitControls makeDefault autoRotate={!calm} autoRotateSpeed={0.8} enableDamping dampingFactor={0.08}
        enableZoom={false} enablePan={false} minPolarAngle={Math.PI * 0.18} maxPolarAngle={Math.PI * 0.46} />
    </Canvas>
  );
}

/** LOD 100 massing: each storey's floor outline raised to its storey height, see-through. */
function StoreyMassing({ slabs, storeys, hidden }: {
  slabs: SlabData[]; storeys: BuildingResponse['storeys']; hidden: Set<string>;
}) {
  const blocks = useMemo(() => {
    const out: { key: string; position: [number, number, number]; size: [number, number, number] }[] = [];
    storeys.forEach(s => {
      if (hidden.has(s.placement_id)) return;
      const slab = slabs.find(x => x.element_id === `slab:${s.placement_id}:base`);
      const height = s.storey_height_mm ?? 3000;
      (slab?.footprint?.rects_mm ?? []).forEach(([x0, y0, x1, y1], i) => {
        out.push({
          key: `${s.placement_id}-${i}`,
          position: [(x0 + x1) / 2 / MM_PER_M, (s.base_elevation_mm + height / 2) / MM_PER_M, (y0 + y1) / 2 / MM_PER_M],
          size: [(x1 - x0) / MM_PER_M, height / MM_PER_M - 0.02, (y1 - y0) / MM_PER_M],
        });
      });
    });
    return out;
  }, [slabs, storeys, hidden]);
  return (
    <group>
      {blocks.map(b => (
        <mesh key={b.key} position={b.position} renderOrder={1}>
          <boxGeometry args={b.size} />
          <meshStandardMaterial color="#7dd3fc" transparent opacity={0.14} depthWrite={false} />
        </mesh>
      ))}
    </group>
  );
}

/** The equipment worth a label at LOD 500 (plant, not every panel or chair). */
const TAGGED_EQUIPMENT = /cooling tower|chiller|transformer|generator|pump|air handling|tank|switchgear|ups|battery/i;

/** LOD 500 component labels: door and window marks and the main plant, on the floor shown. */
function ComponentTags({ elements, storey }: { elements: BuildingElement[]; storey: string | null }) {
  const tags = useMemo(() => elements
    .filter(e => e.storey.placement_id === storey && (e.opening?.tag
      || (e.element_type === 'furniture' && e.detected_by === 'cad_block' && TAGGED_EQUIPMENT.test(e.component ?? ''))))
    .map(e => {
      const v = e.mesh.vertices;
      const xs = v.map(p => p[0]), ys = v.map(p => p[1]), zs = v.map(p => p[2]);
      const top = e.opening ? Math.min(...zs) + e.opening.head_mm + 300 : Math.max(...zs) + 300;
      return {
        id: e.element_id, kind: e.element_type ?? '',
        text: e.opening?.tag ?? (e.component ?? '').replace(/^./, c => c.toUpperCase()),
        position: toThree([(Math.min(...xs) + Math.max(...xs)) / 2, (Math.min(...ys) + Math.max(...ys)) / 2, top]),
      };
    }), [elements, storey]);
  return (
    <>
      {tags.map(t => (
        <Html key={t.id} position={t.position} center style={{ pointerEvents: 'none' }}>
          <div style={{
            background: t.kind === 'window' ? 'rgba(14,116,144,.92)' : t.kind === 'door' ? 'rgba(120,53,15,.92)' : 'rgba(30,41,59,.92)',
            color: '#f8fafc', fontSize: 9.5, padding: '1px 5px', borderRadius: 3, whiteSpace: 'nowrap',
            fontFamily: 'ui-monospace, monospace',
          }}>{t.text}</div>
        </Html>
      ))}
    </>
  );
}

type AssetRow = { id: string; tag: string; kind: string; level: string; room: string; spec: string; element: BuildingElement };

/** The model's tagged doors and windows and its drawn equipment, one row each (LOD 500 asset data). */
function assetRows(elements: BuildingElement[], rooms: RoomLabel[] | undefined): AssetRow[] {
  const rows: AssetRow[] = [];
  const mm = (v: number) => `${(v / 1000).toFixed(2)}`;
  for (const e of elements) {
    const o = e.opening;
    const level = levelText(e.storey.base_level_key, e.storey.base_elevation_mm) ?? '';
    if (o?.tag && (e.element_type === 'door' || e.element_type === 'window')) {
      const s = o.schedule ?? {};
      const spec = e.element_type === 'door'
        ? [s['Configuration'], s['Structural opening'], s['Fire rating'], s['Frame Material'] && `frame ${s['Frame Material']}`]
        : [s['Size (schedule)'], s['Operation'], s['Glazing'] && s['Glazing'].split(' | ')[0]];
      const fallback = `${Math.round(o.width_mm)} × ${Math.round(o.head_mm - o.sill_mm)} mm (plan)`;
      rows.push({
        id: e.element_id, tag: o.tag, element: e, level,
        kind: e.element_type === 'door' ? `Door${o.door_type ? ` ${o.door_type}` : ''}` : 'Window',
        room: roomOf(e, rooms) ?? s['Room (schedule)'] ?? s['Location'] ?? '',
        spec: spec.filter(Boolean).join(' · ') || fallback,
      });
    } else if (e.element_type === 'furniture' && e.detected_by === 'cad_block') {
      const d = e.dimensions_mm;
      const block = String((e.provenance as any)?.block ?? '');
      rows.push({
        id: e.element_id, tag: block || (e.component ?? 'equipment'), element: e, level,
        kind: (e.component ?? 'equipment').replace(/^./, c => c.toUpperCase()),
        room: roomOf(e, rooms) ?? '',
        spec: d.length && d.thickness ? `${mm(d.length)} × ${mm(d.thickness)} m as drawn · height typical` : 'as drawn',
      });
    }
  }
  return rows.sort((a, b) => a.element.storey.base_elevation_mm - b.element.storey.base_elevation_mm
    || a.kind.localeCompare(b.kind) || a.tag.localeCompare(b.tag, undefined, { numeric: true }));
}

/** LOD 500 asset register: filter, show an item in the model, download as CSV. */
function AssetRegister({ elements, rooms, onShow }: {
  elements: BuildingElement[]; rooms?: RoomLabel[]; onShow: (element: BuildingElement) => void;
}) {
  const [filter, setFilter] = useState('');
  const rows = useMemo(() => assetRows(elements, rooms), [elements, rooms]);
  const needle = filter.trim().toLowerCase();
  const shown = needle ? rows.filter(r => `${r.tag} ${r.kind} ${r.level} ${r.room} ${r.spec}`.toLowerCase().includes(needle)) : rows;
  if (!rows.length) return null;
  const download = () => {
    const quote = (v: string) => `"${v.replace(/"/g, '""')}"`;
    const lines = [['Tag', 'Type', 'Level', 'Room', 'Specification', 'Element ID'].join(',')]
      .concat(rows.map(r => [r.tag, r.kind, r.level, r.room, r.spec, r.id].map(quote).join(',')));
    const url = URL.createObjectURL(new Blob([lines.join('\r\n')], { type: 'text/csv' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = 'asset-register.csv';
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const cell = { padding: '5px 8px', verticalAlign: 'top' as const };
  return (
    <details className="more" open>
      <summary>Asset register: {rows.length} tagged doors, windows and equipment items</summary>
      <div className="more-body" style={{ display: 'grid', gap: 8 }}>
        <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
          <input value={filter} onChange={event => setFilter(event.target.value)} placeholder="Filter by tag, type, level or room"
            style={{ flex: '1 1 240px', padding: '6px 10px', borderRadius: 8, border: '1px solid var(--line)',
              background: 'var(--surface)', color: 'var(--ink)' }} />
          <button onClick={download} style={lodButton(false)}>Download CSV</button>
          <span style={{ color: 'var(--muted)', fontSize: 12 }}>
            From the plans and the door / window schedules; not yet verified on site.
          </span>
        </div>
        <div style={{ maxHeight: 320, overflow: 'auto', border: '1px solid var(--line)', borderRadius: 10 }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr>
                {['Tag', 'Type', 'Level', 'Room', 'Specification', ''].map(h => (
                  <th key={h} style={{ ...cell, textAlign: 'left', position: 'sticky', top: 0, background: 'var(--surface-2)',
                    borderBottom: '1px solid var(--line)' }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {shown.map(r => (
                <tr key={r.id} style={{ borderBottom: '1px solid var(--line)' }}>
                  <td style={cell}><strong>{r.tag}</strong></td>
                  <td style={cell}>{r.kind}</td>
                  <td style={{ ...cell, whiteSpace: 'nowrap' }}>{r.level}</td>
                  <td style={cell}>{r.room}</td>
                  <td style={cell}>{r.spec}</td>
                  <td style={cell}><button onClick={() => onShow(r.element)} style={lodButton(false)}>Show</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </details>
  );
}

// ─────────────────────────── Phase 9: model viewer and interaction ───────────────────────────
// Select and inspect one element (properties, dimensions, where it comes from in the drawings), show it with
// dimension lines, hide / show / isolate elements or whole groups, find an element by its tag, layer or handle,
// and compare two levels of detail side by side.

/** The element groups of the Elements panel (show, hide, isolate). */
const CATEGORIES: { key: string; label: string }[] = [
  { key: 'walls', label: 'Walls' }, { key: 'columns', label: 'Columns' }, { key: 'beams', label: 'Beams' },
  { key: 'doors', label: 'Doors' }, { key: 'windows', label: 'Windows' }, { key: 'openings', label: 'Openings' },
  { key: 'slabs', label: 'Floors & slabs' }, { key: 'roof', label: 'Roof' }, { key: 'stairs', label: 'Stairs' },
  { key: 'railings', label: 'Railings & parapets' }, { key: 'lifts', label: 'Lifts' },
  { key: 'furniture', label: 'Furniture & equipment' }, { key: 'pipes', label: 'Pipes' }, { key: 'other', label: 'Other' },
];
const CATEGORY_OF_TYPE: Record<string, string> = {
  wall: 'walls', column: 'columns', beam: 'beams', door: 'doors', window: 'windows', 'window muntin': 'windows',
  opening: 'openings', slab: 'slabs', ceiling: 'slabs', plinth: 'slabs', stair: 'stairs', railing: 'railings',
  parapet: 'railings', 'lift shaft': 'lifts', 'lift car': 'lifts', furniture: 'furniture', roof: 'roof',
  'roof seam': 'roof', ridge: 'roof', fascia: 'roof', gutter: 'roof', downpipe: 'roof', chimney: 'roof',
  pipe: 'pipes', 'pipe fitting': 'pipes',
};
function categoryOf(e: { element_type?: string | null; wall_type?: string | null }): string {
  if (e.wall_type === 'gable') return 'roof';
  return CATEGORY_OF_TYPE[e.element_type ?? 'wall'] ?? 'other';
}
function categoryLabel(key: string): string {
  return CATEGORIES.find(c => c.key === key)?.label ?? key;
}

/** What the user isolated: some elements, or whole groups. */
type Isolation = { label: string; ids?: Set<string>; cats?: Set<string> };

/** False when the user hid the element (one by one or its group) or isolated something else. */
function shownByUser(e: BuildingElement, hiddenIds: Set<string>, hiddenCats: Set<string>, iso: Isolation | null): boolean {
  if (hiddenIds.has(e.element_id)) return false;
  const cat = categoryOf(e as any);
  if (hiddenCats.has(cat)) return false;
  return !iso || !!iso.ids?.has(e.element_id) || !!iso.cats?.has(cat);
}
function slabShown(slab: SlabData, hiddenCats: Set<string>, iso: Isolation | null): boolean {
  const cat = slab.role === 'roof' ? 'roof' : 'slabs';
  return !hiddenCats.has(cat) && (!iso || !!iso.cats?.has(cat));
}

type OrientedBox = {
  ux: number; uy: number; length: number; width: number; z0: number; z1: number;
  centre: [number, number]; corners: [number, number][];
};

/** Convex hull of plan points (monotone chain), points within 0.5 mm merged. */
function convexHull(points: [number, number][]): [number, number][] {
  const pts = [...new Map(points.map(p => [`${Math.round(p[0] * 2)},${Math.round(p[1] * 2)}`, p] as [string, [number, number]])).values()]
    .sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  if (pts.length < 3) return pts;
  const cross = (o: number[], a: number[], b: number[]) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);
  const lower: [number, number][] = [];
  const upper: [number, number][] = [];
  for (const p of pts) {
    while (lower.length >= 2 && cross(lower[lower.length - 2], lower[lower.length - 1], p) <= 0) lower.pop();
    lower.push(p);
  }
  for (let i = pts.length - 1; i >= 0; i--) {
    const p = pts[i];
    while (upper.length >= 2 && cross(upper[upper.length - 2], upper[upper.length - 1], p) <= 0) upper.pop();
    upper.push(p);
  }
  return lower.slice(0, -1).concat(upper.slice(0, -1));
}

/**
 * The element's smallest plan rectangle (its long side first, pointing along +x or +y) and its height range,
 * measured from its 3D mesh in millimetres. An opening is measured along its wall.
 */
function orientedBox(vertices: number[][] | undefined, axis?: string | null): OrientedBox | null {
  if (!vertices?.length) return null;
  let z0 = Infinity, z1 = -Infinity;
  for (const v of vertices) {
    if (v[2] < z0) z0 = v[2];
    if (v[2] > z1) z1 = v[2];
  }
  const hull = convexHull(vertices.map(v => [v[0], v[1]] as [number, number]));
  const dirs: [number, number][] = axis === 'h' ? [[1, 0]] : axis === 'v' ? [[0, 1]] : [];
  if (!dirs.length) {
    for (let i = 0; i < hull.length; i++) {
      const [x0, y0] = hull[i];
      const [x1, y1] = hull[(i + 1) % hull.length];
      const len = Math.hypot(x1 - x0, y1 - y0);
      if (len > 1) dirs.push([(x1 - x0) / len, (y1 - y0) / len]);
    }
    if (!dirs.length) dirs.push([1, 0]);
  }
  let best: { ux: number; uy: number; a0: number; a1: number; b0: number; b1: number; area: number } | null = null;
  for (const [ux, uy] of dirs) {
    let a0 = Infinity, a1 = -Infinity, b0 = Infinity, b1 = -Infinity;
    for (const [x, y] of hull) {
      const a = x * ux + y * uy, b = -x * uy + y * ux;
      if (a < a0) a0 = a;
      if (a > a1) a1 = a;
      if (b < b0) b0 = b;
      if (b > b1) b1 = b;
    }
    const area = (a1 - a0) * (b1 - b0);
    if (!best || area < best.area - 1e-3) best = { ux, uy, a0, a1, b0, b1, area };
  }
  let { ux, uy, a0, a1, b0, b1 } = best!;
  if (!axis && b1 - b0 > a1 - a0) {            // the long side first
    [ux, uy] = [-uy, ux];
    [a0, a1, b0, b1] = [b0, b1, -a1, -a0];
  }
  if (ux < -1e-9 || (Math.abs(ux) < 1e-9 && uy < 0)) {   // along +x (or +y), so every label reads the same way
    [ux, uy] = [-ux, -uy];
    [a0, a1, b0, b1] = [-a1, -a0, -b1, -b0];
  }
  const at = (a: number, b: number): [number, number] => [a * ux - b * uy, a * uy + b * ux];
  return {
    ux, uy, length: a1 - a0, width: b1 - b0, z0, z1, centre: at((a0 + a1) / 2, (b0 + b1) / 2),
    corners: [at(a0, b0), at(a1, b0), at(a1, b1), at(a0, b1)],
  };
}

/** "4250" -> "4 250 mm". */
function formatMm(value: number): string {
  return `${Math.round(value).toLocaleString('en-US').replace(/,/g, ' ')} mm`;
}
/** "-7600" -> "-7.600 m". */
function formatLevel(value: number): string {
  return `${value >= 0 ? '+' : ''}${(value / 1000).toFixed(3)} m`;
}

/** The element's name as the hover card shows it ("Door DTBF09", "Wall 41", "Equipment · A$C6..."). */
function elementTitle(element: BuildingElement): string {
  const type = element.element_type ?? 'element';
  const block = (element as any).cad?.block ?? (element.provenance as any)?.block;
  const kind = (element.component ?? type).replace(/^./, c => c.toUpperCase());
  const number = /:(\d+)$/.exec(element.element_id)?.[1];
  return element.name ? element.name.split(':')[0] : element.opening?.tag ? `${kind} ${element.opening.tag}`
    : block ? `${kind} · ${block}` : number != null ? `${kind} ${Number(number) + 1}` : kind;
}

/** "DSP-DCP-DWG-ARC-1003_ GROUND FLOOR PLAN.dwg" -> { number: "ARC-1003", name: "GROUND FLOOR PLAN" }. */
function sheetOf(title: string | null | undefined): { number: string | null; name: string } {
  const file = (title ?? '').replace(/\.(dwg|dxf|ifc|pdf|rvt)$/i, '');
  const m = /([A-Z]{2,5}-\d{3,5})[_\s-]*(.*)$/.exec(file);
  return m ? { number: m[1], name: m[2].trim() || file } : { number: null, name: file };
}

/** How the model reader found the element (BuildingElement.detected_by). */
const DETECTED_BY: Record<string, string> = {
  dxf: 'an entity in the CAD drawing',
  ifc: 'an element of the IFC model',
  wall_gap: 'a gap between two walls in the plan',
  cad_block: 'a block inserted in the CAD drawing',
  stair_lines: 'the stair tread lines in the plan',
  legend_hatch: 'a hatch matched to the sheet legend',
  room_furnishing: 'the room name (typical furniture for that room)',
  parapet_note: 'a parapet note on the roof plan',
  lift_label: 'the lift label in the plan',
};

/** Types whose overall box is a fair volume (not stairs, furniture or openings). */
const SOLID_TYPES = new Set(['wall', 'column', 'beam', 'parapet', 'slab']);

/** Text the Find box searches: names, tags, door numbers, layer, handle, block, sheet and ID. */
function searchText(e: BuildingElement): string {
  const cad: any = (e as any).cad ?? {};
  const prov: any = e.provenance ?? {};
  const o: any = e.opening ?? {};
  return [elementTitle(e), e.element_type, e.component, o.tag, ...(o.door_marks ?? []), o.door_type,
    o.schedule?.['Door number'], o.schedule?.['Mark'], cad.layer, cad.handle, cad.block, prov.block, prov.layer,
    prov.room_label, (e as any).furniture?.room, sheetOf(e.drawing_title).number, e.element_id]
    .filter(Boolean).join(' ').toLowerCase();
}

const DIM_COLOR = '#22d3ee';
/** Elements the right-hand view adds in Compare (shown in green). */
const NEW_COLOR = '#34d399';

/**
 * Dimension lines on the selected element: length, width and height (an opening: its width, height and sill),
 * with extension lines, 45° ticks and the value in millimetres, drawn over the model.
 */
function DimensionLines({ element }: { element: BuildingElement }) {
  const built = useMemo(() => {
    const o = element.opening;
    const box = orientedBox(element.mesh?.vertices, o?.axis ?? null);
    if (!box) return null;
    const { ux, uy, length, width, z0, z1, corners } = box;
    const vx = -uy, vy = ux;
    const off = Math.min(900, Math.max(220, Math.max(length, width, z1 - z0) * 0.08));
    const tick = off * 0.35;
    const pts: number[] = [];
    const labels: { key: string; at: [number, number, number]; text: string }[] = [];
    const seg = (p: number[], q: number[]) => { pts.push(...toThree(p), ...toThree(q)); };
    const dim = (key: string, p: number[], q: number[], n: number[], value: number) => {
      if (value < 1) return;
      const shift = (r: number[], by: number) => r.map((c, i) => c + n[i] * by);
      const P = shift(p, off), Q = shift(q, off);
      seg(shift(p, Math.min(60, off * 0.2)), shift(p, off + tick * 0.6));
      seg(shift(q, Math.min(60, off * 0.2)), shift(q, off + tick * 0.6));
      seg(P, Q);
      const len = Math.hypot(Q[0] - P[0], Q[1] - P[1], Q[2] - P[2]) || 1;
      const t = [(Q[0] - P[0]) / len + n[0], (Q[1] - P[1]) / len + n[1], (Q[2] - P[2]) / len + n[2]];
      const tl = Math.hypot(t[0], t[1], t[2]) || 1;
      const d = t.map(c => (c / tl) * tick * 0.5);
      seg(P.map((c, i) => c - d[i]), P.map((c, i) => c + d[i]));
      seg(Q.map((c, i) => c - d[i]), Q.map((c, i) => c + d[i]));
      labels.push({ key, at: toThree(P.map((c, i) => (c + Q[i]) / 2 + n[i] * tick)), text: formatMm(value) });
    };
    const [c0, c1, c2] = corners;
    if (o) {
      const sill = z0 + o.sill_mm, head = z0 + o.head_mm;
      dim('width', [c0[0], c0[1], head], [c1[0], c1[1], head], [-vx, -vy, 0], length);
      dim('height', [c1[0], c1[1], sill], [c1[0], c1[1], head], [ux, uy, 0], o.head_mm - o.sill_mm);
      if (o.sill_mm > 1) dim('sill', [c1[0], c1[1], z0], [c1[0], c1[1], sill], [ux, uy, 0], o.sill_mm);
    } else {
      const k = Math.SQRT1_2;
      dim('length', [c0[0], c0[1], z1], [c1[0], c1[1], z1], [-vx, -vy, 0], length);
      dim('width', [c1[0], c1[1], z1], [c2[0], c2[1], z1], [ux, uy, 0], width);
      dim('height', [c1[0], c1[1], z0], [c1[0], c1[1], z1], [(ux - vx) * k, (uy - vy) * k, 0], z1 - z0);
    }
    return { positions: new Float32Array(pts), labels };
  }, [element]);
  if (!built) return null;
  return (
    <group>
      <lineSegments renderOrder={1000} frustumCulled={false}>
        <bufferGeometry key={element.element_id}>
          <bufferAttribute attach="attributes-position" args={[built.positions, 3]} />
        </bufferGeometry>
        <lineBasicMaterial color={DIM_COLOR} depthTest={false} depthWrite={false} transparent opacity={0.95} />
      </lineSegments>
      {built.labels.map(label => (
        <Html key={label.key} position={label.at} center style={{ pointerEvents: 'none' }}>
          <div style={{
            background: 'rgba(8,47,73,.92)', color: '#a5f3fc', fontSize: 10.5, padding: '1px 6px', borderRadius: 4,
            whiteSpace: 'nowrap', fontFamily: 'ui-monospace, monospace', border: '1px solid rgba(34,211,238,.55)',
          }}>{label.text}</div>
        </Html>
      ))}
    </group>
  );
}

type ZoomTo = (centreMm: number[], sizeMm: number, face?: [number, number] | null) => void;
/**
 * Lets the page move the camera close to one element (Find, asset register, "Zoom to"): from the side the camera is
 * already on, about 50° above it so the walls in front do not hide it; a door or window square-on.
 */
function ZoomRig({ zoomRef }: { zoomRef: { current: ZoomTo | null } }) {
  const api = useBounds();
  const camera = useThree(state => state.camera);
  useEffect(() => {
    zoomRef.current = (centreMm: number[], sizeMm: number, face?: [number, number] | null) => {
      const target = new THREE.Vector3(...toThree(centreMm));
      let hx = camera.position.x - target.x, hz = camera.position.z - target.z;
      if (face) {
        const side = face[0] * hx + face[1] * hz >= 0 ? 1 : -1;
        hx = face[0] * side;
        hz = face[1] * side;
      }
      if (Math.hypot(hx, hz) < 1e-6) { hx = -0.6; hz = 0.8; }
      const h = Math.hypot(hx, hz), up = 0.85;
      const dir = new THREE.Vector3((hx / h) * Math.cos(up), Math.sin(up), (hz / h) * Math.cos(up));
      const distance = Math.max(8, (sizeMm / MM_PER_M) * 2.2);
      api.moveTo(target.clone().add(dir.multiplyScalar(distance))).lookAt({ target, up: WORLD_UP });
    };
    return () => { zoomRef.current = null; };
  }, [api, camera, zoomRef]);
  return null;
}

/** The camera both Compare views share: the view being dragged leads, the other follows. */
type CameraLink = { owner: string | null; pos: THREE.Vector3; target: THREE.Vector3; stamp: number; seen: Record<string, number> };
function CameraSync({ link, side }: { link: CameraLink; side: string }) {
  const camera = useThree(state => state.camera);
  const controls = useThree(state => state.controls) as (THREE.EventDispatcher<any> & { target: THREE.Vector3; update: () => void }) | null;
  useEffect(() => {
    if (!controls) return;
    const lead = () => { link.owner = side; };
    controls.addEventListener('start', lead);
    return () => controls.removeEventListener('start', lead);
  }, [controls, link, side]);
  useFrame(() => {
    if (!controls || !link.owner) return;
    if (link.owner === side) {
      link.pos.copy(camera.position);
      link.target.copy(controls.target);
      link.stamp += 1;
    } else if (link.seen[side] !== link.stamp) {
      link.seen[side] = link.stamp;
      camera.position.copy(link.pos);
      controls.target.copy(link.target);
      controls.update();
    }
  });
  return null;
}

/** Where the element is on its plan: the storey's walls and columns as drawn, the element in orange. */
function PlanLocator({ element, elements }: { element: BuildingElement; elements: BuildingElement[] }) {
  const storey = element.storey.placement_id;
  const base = useMemo(() => {
    const shapes: string[] = [];
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const e of elements) {
      if (e.storey.placement_id !== storey) continue;
      const t = e.element_type ?? 'wall';
      if (!['wall', 'column', 'stair', 'lift shaft', 'door', 'window', 'opening'].includes(t)) continue;
      const hull = convexHull((e.mesh?.vertices ?? []).map(v => [v[0], v[1]] as [number, number]));
      if (hull.length < 3) continue;
      for (const [x, y] of hull) {
        if (x < x0) x0 = x;
        if (x > x1) x1 = x;
        if (y < y0) y0 = y;
        if (y > y1) y1 = y;
      }
      shapes.push(hull.map(([x, y]) => `${Math.round(x)},${Math.round(-y)}`).join(' '));
    }
    return { shapes, box: [x0, y0, x1, y1] };
  }, [elements, storey]);
  const own = useMemo(() => convexHull((element.mesh?.vertices ?? []).map(v => [v[0], v[1]] as [number, number])), [element]);
  if (!own.length) return null;
  let [x0, y0, x1, y1] = base.box;
  for (const [x, y] of own) {
    x0 = Math.min(x0, x); x1 = Math.max(x1, x); y0 = Math.min(y0, y); y1 = Math.max(y1, y);
  }
  const span = Math.max(x1 - x0, y1 - y0, 1000);
  const pad = span * 0.04;
  const cx = own.reduce((s, p) => s + p[0], 0) / own.length;
  const cy = own.reduce((s, p) => s + p[1], 0) / own.length;
  const r = span * 0.03;
  return (
    <svg viewBox={`${x0 - pad} ${-y1 - pad} ${x1 - x0 + 2 * pad} ${y1 - y0 + 2 * pad}`} preserveAspectRatio="xMidYMid meet"
      style={{ width: '100%', height: 'auto', maxHeight: 210, display: 'block', background: '#0b1220', borderRadius: 8 }}>
      <g fill="#64748b" fillOpacity={0.75}>
        {base.shapes.map((points, i) => <polygon key={i} points={points} />)}
      </g>
      <line x1={cx} y1={-y1 - pad} x2={cx} y2={-y0 + pad} stroke="#f97316" strokeOpacity={0.45} strokeWidth={span * 0.003} />
      <line x1={x0 - pad} y1={-cy} x2={x1 + pad} y2={-cy} stroke="#f97316" strokeOpacity={0.45} strokeWidth={span * 0.003} />
      <polygon points={own.map(([x, y]) => `${Math.round(x)},${Math.round(-y)}`).join(' ')} fill="#f97316" stroke="#fdba74" strokeWidth={span * 0.004} />
      <circle cx={cx} cy={-cy} r={r} fill="none" stroke="#f97316" strokeWidth={span * 0.005} />
    </svg>
  );
}

const PANEL_STYLE: React.CSSProperties = {
  position: 'absolute', zIndex: 16777280, maxHeight: 'calc(100% - 24px)', overflowY: 'auto',
  background: 'rgba(12,14,20,.95)', color: '#f1f5f9', borderRadius: 12, border: '1px solid rgba(255,255,255,.12)',
  boxShadow: '0 10px 32px rgba(0,0,0,.5)', fontSize: 12, lineHeight: 1.4, padding: '10px 12px 12px',
};
function pill(active: boolean): React.CSSProperties {
  return {
    background: active ? 'rgba(34,211,238,.16)' : 'rgba(255,255,255,.07)', color: active ? '#a5f3fc' : '#e2e8f0',
    border: `1px solid ${active ? 'rgba(34,211,238,.6)' : 'rgba(255,255,255,.14)'}`, borderRadius: 7,
    padding: '3px 9px', fontSize: 11.5, cursor: 'pointer', whiteSpace: 'nowrap',
  };
}
const SECTION: React.CSSProperties = {
  color: '#8b97ab', fontSize: 10.5, textTransform: 'uppercase', letterSpacing: '.06em', margin: '12px 0 5px', fontWeight: 600,
};
function factGrid(rows: [string, string, string?][]) {
  return (
    <div style={{ display: 'grid', gridTemplateColumns: 'auto 1fr', columnGap: 10, rowGap: 3 }}>
      {rows.map(([label, value, note], i) => (
        <Fragment key={i}>
          <div style={{ color: '#9aa6b8', whiteSpace: 'nowrap' }}>{label}</div>
          <div style={{ wordBreak: 'break-word' }}>
            {value}
            {note && <div style={{ color: '#9aa6b8', fontSize: 11 }}>{note}</div>}
          </div>
        </Fragment>
      ))}
    </div>
  );
}

/**
 * The clicked element's panel: its dimensions (measured from the model), the drawing it was read from (sheet,
 * file, layer, entity, handle, schedule), where it is on that plan, every property, and Zoom / Hide / Isolate.
 */
function ElementInspector({ element, data, dims, onDims, onClose, onHide, onIsolate, onZoom, onSelect, scan }: {
  element: BuildingElement; data: BuildingResponse; dims: boolean; onDims: (on: boolean) => void; onClose: () => void;
  scan?: ScanElementResult | null;
  onHide: (element: BuildingElement) => void; onIsolate: (element: BuildingElement) => void;
  onZoom: (element: BuildingElement) => void; onSelect: (id: string) => void;
}) {
  const [copied, setCopied] = useState(false);
  const [more, setMore] = useState(false);
  useEffect(() => { setCopied(false); }, [element]);
  const facts = useMemo(() => elementFacts(element, data.rooms), [element, data.rooms]);
  const o = element.opening;
  const box = useMemo(() => orientedBox(element.mesh?.vertices, o?.axis ?? null), [element, o]);
  const cad: any = (element as any).cad ?? {};
  const prov: any = element.provenance ?? {};
  const type = element.element_type ?? 'element';
  const sheet = sheetOf(element.drawing_title ?? prov.file);

  const size: [string, string, string?][] = [];
  if (o) {
    size.push(['Opening width', formatMm(o.width_mm), 'as drawn in the plan']);
    size.push(['Opening height', formatMm(o.head_mm - o.sill_mm)]);
    size.push(['Sill / head', `${formatMm(o.sill_mm)} / ${formatMm(o.head_mm)}`, 'above the floor']);
    if (o.thickness_mm) size.push(['Wall thickness', formatMm(o.thickness_mm)]);
    const sched = o.schedule ?? {};
    if (sched['Structural opening']) size.push(['Structural opening', sched['Structural opening'], 'door schedule']);
    if (sched['Clear opening']) size.push(['Clear opening', sched['Clear opening'], 'door schedule']);
    if (sched['Size (schedule)']) size.push(['Size', sched['Size (schedule)'], 'window schedule']);
  } else if (box) {
    size.push(['Length', formatMm(box.length)]);
    if (box.width >= 1) size.push([type === 'wall' ? 'Thickness' : 'Width', formatMm(box.width)]);
    size.push(['Height', formatMm(box.z1 - box.z0)]);
    if (box.width >= 1) size.push(['Plan area', `${((box.length * box.width) / 1e6).toFixed(2)} m²`]);
    if (SOLID_TYPES.has(type) && box.width >= 1) {
      size.push(['Volume', `${((box.length * box.width * (box.z1 - box.z0)) / 1e9).toFixed(2)} m³`, 'overall size']);
    }
  }
  if (box) {
    const storeyLevel = levelText(element.storey.base_level_key, element.storey.base_elevation_mm);
    size.push(['Bottom / top', `${formatLevel(box.z0)} / ${formatLevel(box.z1)}`, storeyLevel ? `storey ${storeyLevel}` : undefined]);
    size.push(['Plan position', `x ${(box.centre[0] / 1000).toFixed(2)} m · y ${(box.centre[1] / 1000).toFixed(2)} m`, 'its centre, in model coordinates']);
  }

  const source: [string, string, string?][] = [];
  if (sheet.number) source.push(['Sheet', `${sheet.number} · ${sheet.name}`]);
  source.push(['File', element.drawing_title ?? prov.file ?? '—']);
  if (element.detected_by) source.push(['Read from', DETECTED_BY[element.detected_by] ?? element.detected_by.replace(/_/g, ' ')]);
  if (cad.layer ?? prov.layer) source.push(['Layer', cad.layer ?? prov.layer, cad.layer_description]);
  const entity = cad.entity ?? (prov.block ? 'INSERT (block reference)' : null);
  if (entity) source.push(['Entity', entity, cad.basis]);
  if (cad.block ?? prov.block) source.push(['Block', cad.block ?? prov.block]);
  if (cad.handle) source.push(['Handle', cad.handle, 'the object’s ID inside the CAD file']);
  if (o?.symbol_evidence?.length) source.push(['Symbol', o.symbol_evidence.join(', ')]);
  if (o?.schedule?.['Schedule sheet']) {
    const row = o.schedule['Door number'] ?? o.schedule['Mark'];
    source.push(['Schedule', o.schedule['Schedule sheet'], row ? `row ${row}` : undefined]);
  }
  if (prov.room_label) source.push(['Label', prov.room_label]);
  if (element.source_note) source.push(['Drawing note', `“${element.source_note}”`]);
  const heights = facts.find(row => row[0] === 'Height from');
  if (heights) source.push(['Heights', heights[1], heights[2]]);
  if (element.detected_by === 'legend_hatch' && element.wall_type) source.push(['Wall type', element.wall_type, 'from the sheet hatch legend']);
  if (element.joins?.length) {
    source.push(['Joins (LOD 400)', element.joins.map(j => `${j.end} ${j.join} (+${Math.round(j.extended_mm)} mm)`).join('; ')]);
  }
  if (element.height_verification) {
    source.push(['Confirmed by', element.height_verification.reviewer ?? 'reviewer', `verification ${element.height_verification.verification_id}`]);
  }

  const command = cad.handle ? `(command "_.ZOOM" "_O" (handent "${cad.handle}") "")` : null;
  const copy = () => {
    if (!command) return;
    const done = () => setCopied(true);
    if (navigator.clipboard?.writeText) navigator.clipboard.writeText(command).then(done).catch(() => setCopied(false));
  };
  const hosts = (element.between ?? []).map(id => data.elements.find(e => e.element_id === id)).filter(Boolean) as BuildingElement[];
  const schedule = Object.entries(o?.schedule ?? {});

  return (
    <div role="dialog" aria-label="Element properties" style={{ ...PANEL_STYLE, top: 12, right: 12, width: 'min(330px, 46%)' }}
      onPointerDown={event => event.stopPropagation()}>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8 }}>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, color: '#9aa6b8', fontSize: 11 }}>
            <span style={{ width: 8, height: 8, borderRadius: 2, background: element.color ?? componentColor(element.component ?? type) }} />
            {TYPE_LABEL[type] ?? type}{sheet.number ? ` · ${sheet.number}` : ''}
          </div>
          <div style={{ fontWeight: 700, fontSize: 14, marginTop: 2 }}>{elementTitle(element)}</div>
        </div>
        <button onClick={onClose} aria-label="Close" title="Close (Esc)" style={{ ...pill(false), padding: '1px 8px', fontSize: 14 }}>×</button>
      </div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 9 }}>
        <button onClick={() => onZoom(element)} style={pill(false)} title="Move the camera to it (F)">Zoom to</button>
        <button onClick={() => onHide(element)} style={pill(false)} title="Hide this element (H)">Hide</button>
        <button onClick={() => onIsolate(element)} style={pill(false)} title="Show only this element (I)">Isolate</button>
        <button onClick={() => onDims(!dims)} style={pill(dims)} title="Dimension lines in the 3D view">Dimensions {dims ? 'on' : 'off'}</button>
      </div>
      {element.review_flags?.map(flag => (
        <div key={flag} style={{ color: '#fbbf24', fontSize: 11.5, marginTop: 7 }}>{flag}</div>
      ))}

      {scan && (
        <>
          <div style={{ ...SECTION, display: 'flex', alignItems: 'center', gap: 6 }}>
            <span style={{ width: 9, height: 9, borderRadius: 2, background: SCAN_COLORS[scan.status] }} />Scan check
          </div>
          {factGrid(scanRows(scan))}
        </>
      )}

      <div style={SECTION}>Dimensions</div>
      {factGrid(size)}
      <div style={{ color: '#7f8ba0', fontSize: 10.5, marginTop: 4 }}>Measured from the 3D model (from the drawing), to the nearest mm.</div>

      <div style={SECTION}>Source drawing</div>
      {factGrid(source)}
      {command && (
        <div style={{ marginTop: 7, display: 'grid', gap: 5 }}>
          <div style={{ color: '#9aa6b8', fontSize: 11 }}>Find it in AutoCAD: paste this on the command line with {sheet.number ?? 'the drawing'} open.</div>
          <code style={{
            display: 'block', background: '#0b1220', color: '#a5f3fc', padding: '5px 7px', borderRadius: 6, fontSize: 10.5,
            userSelect: 'all', wordBreak: 'break-all',
          }}>{command}</code>
          <div><button onClick={copy} style={pill(copied)}>{copied ? 'Copied' : 'Copy command'}</button></div>
        </div>
      )}
      {hosts.length > 0 && (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center', marginTop: 7 }}>
          <span style={{ color: '#9aa6b8' }}>In the wall:</span>
          {hosts.map(h => <button key={h.element_id} onClick={() => onSelect(h.element_id)} style={pill(false)}>{elementTitle(h)}</button>)}
        </div>
      )}

      <div style={SECTION}>Where it is on {sheet.number ?? 'the plan'}</div>
      <PlanLocator element={element} elements={data.elements} />

      <div style={SECTION}>Properties</div>
      {factGrid(more ? facts : facts.slice(0, 8))}
      {facts.length > 8 && (
        <button onClick={() => setMore(m => !m)} style={{ ...pill(false), marginTop: 6 }}>
          {more ? 'Fewer properties' : `All ${facts.length} properties`}
        </button>
      )}
      {schedule.length > 0 && (
        <details style={{ marginTop: 8 }}>
          <summary style={{ cursor: 'pointer', color: '#9aa6b8' }}>Schedule row ({schedule.length} values)</summary>
          <div style={{ marginTop: 5 }}>{factGrid(schedule.map(([k, v]) => [k, String(v)] as [string, string]))}</div>
        </details>
      )}
    </div>
  );
}

/** The Elements panel: find an element, and show, hide or isolate each group. */
function ElementsPanel({ counts, hiddenCats, hiddenIds, iso, elements, onToggle, onIsolate, onShowAll, onUnhide, onFind, onClose, seen, pipes }: {
  counts: Record<string, number>; hiddenCats: Set<string>; hiddenIds: Set<string>; iso: Isolation | null;
  elements: BuildingElement[]; onToggle: (key: string) => void; onIsolate: (key: string) => void; onShowAll: () => void;
  onUnhide: () => void; onFind: (element: BuildingElement) => void; onClose: () => void;
  /** With a scan check: for each group, how much of its elements' faces the scan saw, and how many it saw only partly. */
  seen?: Record<string, { share: number; partly: number; scanned: number }>;
  pipes?: { count: number; length_m: number; fittings: number; shown: boolean; onToggle: () => void };
}) {
  const [query, setQuery] = useState('');
  const index = useMemo(() => elements.map(e => ({ e, text: searchText(e) })), [elements]);
  const needle = query.trim().toLowerCase();
  const results = useMemo(() => (needle.length < 2 ? [] : index.filter(r => r.text.includes(needle)).slice(0, 12).map(r => r.e)),
    [index, needle]);
  const groups = CATEGORIES.filter(c => counts[c.key]);
  return (
    <div role="dialog" aria-label="Show, hide and isolate" style={{ ...PANEL_STYLE, top: 12, left: 12, width: 292 }}
      onPointerDown={event => event.stopPropagation()}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <strong style={{ flex: 1, fontSize: 13 }}>Elements in the model</strong>
        <button onClick={onClose} aria-label="Close" style={{ ...pill(false), padding: '1px 8px', fontSize: 14 }}>×</button>
      </div>
      <input value={query} onChange={event => setQuery(event.target.value)} placeholder="Find: tag, door no., layer, handle, block…"
        style={{
          width: '100%', boxSizing: 'border-box', marginTop: 9, padding: '6px 9px', borderRadius: 8, fontSize: 12,
          border: '1px solid rgba(255,255,255,.18)', background: '#0b1220', color: '#f1f5f9',
        }} />
      {needle.length >= 2 && (
        <div style={{ display: 'grid', gap: 3, marginTop: 6 }}>
          {results.length === 0 && <div style={{ color: '#9aa6b8' }}>Nothing matches “{query.trim()}”.</div>}
          {results.map(e => (
            <button key={e.element_id} onClick={() => onFind(e)} style={{
              textAlign: 'left', background: 'rgba(255,255,255,.05)', border: '1px solid rgba(255,255,255,.08)', color: '#f1f5f9',
              borderRadius: 7, padding: '4px 8px', cursor: 'pointer', fontSize: 12,
            }}>
              <strong>{elementTitle(e)}</strong>
              <span style={{ color: '#9aa6b8' }}>
                {' '}· {levelText(e.storey.base_level_key, e.storey.base_elevation_mm)}{sheetOf(e.drawing_title).number ? ` · ${sheetOf(e.drawing_title).number}` : ''}
              </span>
            </button>
          ))}
        </div>
      )}
      <div style={SECTION}>Groups at this level of detail{seen ? ' · seen in the scan' : ''}</div>
      <div style={{ display: 'grid', gap: 3 }}>
        {groups.map(c => {
          const isolated = !!iso?.cats?.has(c.key) && iso.cats.size === 1;
          const s = seen?.[c.key];
          return (
            <div key={c.key} style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <label style={{ flex: 1, display: 'flex', alignItems: 'center', gap: 7, cursor: 'pointer', minWidth: 0 }}>
                <input type="checkbox" checked={!hiddenCats.has(c.key)} onChange={() => onToggle(c.key)} />
                <span>{c.label}</span>
                <span style={{ color: '#8b97ab' }}>{counts[c.key]}</span>
                {s && (
                  <span title={`${s.scanned} inside the scanned area; ${s.partly} of them seen only in part`} style={{
                    marginLeft: 'auto', color: s.share >= 0.6 ? '#86efac' : s.share >= 0.3 ? '#fde68a' : '#fca5a5', fontSize: 11,
                    whiteSpace: 'nowrap',
                  }}>{Math.round(s.share * 100)}% observed{s.partly ? ` · ${s.partly} partly` : ''}</span>
                )}
              </label>
              <button onClick={() => onIsolate(c.key)} style={pill(isolated)} title={`Show only the ${c.label.toLowerCase()}`}>
                {isolated ? 'Isolated' : 'Isolate'}
              </button>
            </div>
          );
        })}
      </div>
      {pipes && pipes.count > 0 && (
        <>
          <div style={SECTION}>Found in the scan</div>
          <label style={{ display: 'flex', alignItems: 'center', gap: 7, cursor: 'pointer' }}>
            <input type="checkbox" checked={pipes.shown} onChange={pipes.onToggle} />
            <span style={{ width: 9, height: 9, borderRadius: 5, background: PIPE_COLOR }} />
            <span>Pipes</span>
            <span style={{ color: '#8b97ab' }}>{pipes.count}</span>
            <span style={{ marginLeft: 'auto', color: '#8b97ab', fontSize: 11 }}>{pipes.length_m.toFixed(1)} m
              {pipes.fittings ? ` · ${pipes.fittings} joins inferred` : ''}</span>
          </label>
        </>
      )}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center', marginTop: 10 }}>
        <button onClick={onShowAll} style={pill(false)}>Show all</button>
        {hiddenIds.size > 0 && <button onClick={onUnhide} style={pill(false)}>Unhide {hiddenIds.size} hidden one by one</button>}
      </div>
      <div style={{ color: '#7f8ba0', fontSize: 10.5, marginTop: 8 }}>
        Click an element in the model to inspect it. Keys: F zoom · H hide · I isolate · U show all · Esc deselect.
      </div>
    </div>
  );
}

/** "Isolated: Doors · 3 elements hidden  [Show all]" over the model while anything is hidden. */
function FilterStatus({ iso, hiddenIds, hiddenCats, onShowAll }: {
  iso: Isolation | null; hiddenIds: Set<string>; hiddenCats: Set<string>; onShowAll: () => void;
}) {
  const parts: string[] = [];
  if (iso) parts.push(`Isolated: ${iso.label}`);
  if (hiddenCats.size) parts.push(`Hidden: ${[...hiddenCats].map(categoryLabel).join(', ')}`);
  if (hiddenIds.size) parts.push(`${hiddenIds.size} element${hiddenIds.size === 1 ? '' : 's'} hidden`);
  if (!parts.length) return null;
  return (
    <div style={{
      position: 'absolute', top: 12, left: '50%', transform: 'translateX(-50%)', zIndex: 16777280, display: 'flex',
      alignItems: 'center', gap: 10, background: 'rgba(67,20,7,.92)', color: '#ffedd5', padding: '4px 5px 4px 12px',
      borderRadius: 999, fontSize: 12, border: '1px solid rgba(251,146,60,.5)', maxWidth: '60%',
    }}>
      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{parts.join(' · ')}</span>
      <button onClick={onShowAll} style={{ ...pill(false), borderRadius: 999 }}>Show all</button>
    </div>
  );
}

/** One Compare view's LOD buttons and element count (bottom left of that view). */
function CompareSide({ side, lod, count, onLod }: { side: 'a' | 'b'; lod: LOD; count: number; onLod: (lod: LOD) => void }) {
  return (
    <div style={{
      position: 'absolute', left: 12, bottom: 12, zIndex: 16777280, display: 'flex', alignItems: 'center', gap: 5,
      flexWrap: 'wrap', maxWidth: 'calc(100% - 24px)', boxSizing: 'border-box',
      background: 'rgba(12,14,20,.9)', color: '#f1f5f9', padding: '5px 8px', borderRadius: 10, fontSize: 12,
      border: '1px solid rgba(255,255,255,.12)',
    }}>
      <strong style={{ marginRight: 3 }}>{side === 'a' ? 'Left' : 'Right'} · LOD</strong>
      {LODS.map(level => <button key={level} onClick={() => onLod(level)} style={pill(level === lod)}>{level}</button>)}
      <span style={{ color: '#9aa6b8', marginLeft: 3, whiteSpace: 'nowrap' }}>{count} elements</span>
    </div>
  );
}

/** Compare: what each level of detail shows, group by group, and what the right-hand view adds. */
function CompareSummary({ a, b, listA, listB, slabs, notes, added, highlight }: {
  a: LOD; b: LOD; listA: BuildingElement[]; listB: BuildingElement[]; slabs: SlabData[];
  notes: Record<string, string>; added: number; highlight: boolean;
}) {
  const rows = useMemo(() => {
    const count = (list: BuildingElement[], lod: LOD) => {
      const out: Record<string, number> = {};
      list.forEach(e => { const k = categoryOf(e as any); out[k] = (out[k] ?? 0) + 1; });
      slabs.filter(s => Number(lod) >= s.lod.minimum_lod).forEach(s => {
        const k = s.role === 'roof' ? 'roof' : 'slabs';
        out[k] = (out[k] ?? 0) + 1;
      });
      return out;
    };
    const A = count(listA, a), B = count(listB, b);
    return CATEGORIES.filter(c => A[c.key] || B[c.key]).map(c => ({ key: c.key, label: c.label, a: A[c.key] ?? 0, b: B[c.key] ?? 0 }));
  }, [a, b, listA, listB, slabs]);
  const cell: React.CSSProperties = { padding: '5px 10px', borderBottom: '1px solid var(--line)', textAlign: 'right' };
  const change = (x: number, y: number) => (y === x ? '—' : y > x ? `+${y - x}` : `−${x - y}`);
  const total = rows.reduce((s, r) => ({ a: s.a + r.a, b: s.b + r.b }), { a: 0, b: 0 });
  const dropped = useMemo(() => {
    const inB = new Set(listB.map(e => e.element_id));
    return listA.filter(e => !inB.has(e.element_id)).length;
  }, [listA, listB]);
  const lines: string[] = [];
  if (added) lines.push(`${added} element${added === 1 ? '' : 's'} appear only in the right view${highlight ? ' (in green)' : ''}.`);
  if (dropped) lines.push(`${dropped} element${dropped === 1 ? '' : 's'} of the left view are not drawn in the right one.`);
  if (!added && !dropped) lines.push('Both views draw the same elements, in more or less detail.');
  return (
    <details className="more" open>
      <summary>Compare LOD {a} with LOD {b}</summary>
      <div className="more-body" style={{ display: 'grid', gap: 10 }}>
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10 }}>
          <div style={{ fontSize: 12 }}><strong>LOD {a} (left)</strong><div style={{ color: 'var(--muted)' }}>{notes[a]}</div></div>
          <div style={{ fontSize: 12 }}><strong>LOD {b} (right)</strong><div style={{ color: 'var(--muted)' }}>{notes[b]}</div></div>
        </div>
        <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
          <thead>
            <tr>
              {['Group', `LOD ${a}`, `LOD ${b}`, 'Change'].map((h, i) => (
                <th key={h} style={{ ...cell, textAlign: i ? 'right' : 'left', color: 'var(--muted)' }}>{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.key}>
                <td style={{ ...cell, textAlign: 'left' }}>{r.label}</td>
                <td style={cell}>{r.a || '—'}</td>
                <td style={cell}>{r.b || '—'}</td>
                <td style={{ ...cell, color: r.b > r.a ? 'var(--ok)' : r.b < r.a ? 'var(--warn)' : 'var(--muted)' }}>{change(r.a, r.b)}</td>
              </tr>
            ))}
            <tr>
              <td style={{ ...cell, textAlign: 'left', fontWeight: 700 }}>Total</td>
              <td style={{ ...cell, fontWeight: 700 }}>{total.a}</td>
              <td style={{ ...cell, fontWeight: 700 }}>{total.b}</td>
              <td style={{ ...cell, fontWeight: 700 }}>{change(total.a, total.b)}</td>
            </tr>
          </tbody>
        </table>
        <div style={{ color: 'var(--muted)', fontSize: 12 }}>
          {lines.join(' ')} Both views move together: drag either one.
        </div>
      </div>
    </details>
  );
}

// ─────────────────────────── Phase 10: scan comparison and validation ───────────────────────────
// Upload a site scan (point cloud), compare it with the model on the server (scan_validation.py), then see the
// result: every element coloured by what the scan shows, the scan points coloured by their distance to the model,
// objects the model does not have, and the validation report.

/** Draws a 3D view only when it is worth it: never while it is scrolled out of sight or the page is hidden and, with
 *  `idle` (ms), only on a change (a camera move, new colours) once nobody has touched the page for that long. Views
 *  drawn sixty times a second kept a laptop's processor busy, which slowed the scan check and everything else. */
function RenderBudget({ idle = 0 }: { idle?: number }) {
  const gl = useThree(state => state.gl);
  const get = useThree(state => state.get);
  const setFrameloop = useThree(state => state.setFrameloop);
  const invalidate = useThree(state => state.invalidate);
  const frameloop = useThree(state => state.frameloop);
  const mode = useRef<'always' | 'demand' | 'never'>('always');
  // The Canvas puts back its own setting ('always') whenever the view around it re-renders: set ours again.
  useEffect(() => {
    if (frameloop !== mode.current) setFrameloop(mode.current);
  }, [frameloop, setFrameloop]);
  useEffect(() => {
    let onScreen = true, awake = true, timer = 0;
    const apply = () => {
      const want = !onScreen || document.hidden ? 'never' : idle && !awake ? 'demand' : 'always';
      if (want === mode.current && get().frameloop === want) return;
      mode.current = want;
      setFrameloop(want);
      if (want !== 'never') invalidate();
    };
    const wake = () => {
      awake = true;
      window.clearTimeout(timer);
      if (idle) timer = window.setTimeout(() => { awake = false; apply(); }, idle);
      apply();
    };
    const seen = typeof IntersectionObserver === 'function'
      ? new IntersectionObserver(entries => { onScreen = entries.some(e => e.isIntersecting); apply(); }) : null;
    seen?.observe(gl.domElement);
    const events = ['pointerdown', 'pointermove', 'wheel', 'keydown', 'touchstart', 'resize'];
    events.forEach(name => window.addEventListener(name, wake, { passive: true, capture: true }));
    document.addEventListener('visibilitychange', apply);
    wake();
    return () => {
      seen?.disconnect();
      events.forEach(name => window.removeEventListener(name, wake, { capture: true }));
      document.removeEventListener('visibilitychange', apply);
      window.clearTimeout(timer);
    };
  }, [gl, get, setFrameloop, invalidate, idle]);
  return null;
}

type ScanStatus = 'matches' | 'deviates' | 'partial' | 'missing' | 'not_scanned' | 'not_checked';
const SCAN_COLORS: Record<ScanStatus, string> = {
  matches: '#22c55e', deviates: '#f59e0b', partial: '#eab308', missing: '#ef4444', not_scanned: '#64748b',
  not_checked: '#94a3b8',
};
const SCAN_LABELS: Record<ScanStatus, string> = {
  matches: 'Matches the scan', deviates: 'Off the drawn position or size', partial: 'Partly seen',
  missing: 'Not found in the scan', not_scanned: 'Outside the scanned area', not_checked: 'Not checked',
};
const SCAN_ORDER: ScanStatus[] = ['matches', 'deviates', 'partial', 'missing', 'not_scanned', 'not_checked'];
/** Points the model does not explain, and boxes around objects the model does not have. */
const EXTRA_COLOR = '#e879f9';

type ScanElementResult = {
  element_id: string; title: string; type: string; level: string | null; sheet: string | null; status: ScanStatus;
  reason: string; coverage: number; coverage_tight: number; scanned_area: number; points: number;
  median_mm?: number; p90_mm?: number; signed_median_mm?: number; uncertain_geometry: boolean;
  faces?: { faces: number; centre_offset_mm?: number; thickness_mm?: number; drawn_thickness_mm: number; face_offset_mm?: number };
  /** A pipe of the model (from a piping drawing): what was found for it in the scan. */
  pipe?: { nominal?: string; diameter_mm: number; found: string[]; offset_mm?: number[]; measured_diameter_mm?: number;
           measured_nominal?: string };
};
type ScanExtraObject = {
  id: string; guess: string; points: number; centre_mm: number[]; size_mm: number[]; min_mm: number[]; max_mm: number[];
  level: string | null; room: string | null; volume_m3: number;
};
type ScanSummary = {
  /** The scan is placed on the model and not compared: no element results. */
  preview?: boolean;
  elements: number; counts: Record<ScanStatus, number>; verified_share: number; scanned_share: number;
  deviation_mm: { median: number | null; p95: number | null }; extra_objects: number; outside_building_share?: number;
  uncertain_geometry: number;
  pipes?: { runs: number; length_m: number; fittings: number; high_confidence: number;
            by_size: Record<string, { runs: number; length_m: number }>;
            modelled?: Partial<Record<ScanStatus, number>> & { pipes: number }; not_in_model?: number };
};
/** A straight pipe run found in the scan (drawing coordinates: x east, y north, z up, mm). */
type ScanPipe = {
  id: string; start_mm: number[]; end_mm: number[]; diameter_mm: number; nominal: string; nominal_match: boolean;
  orientation: 'horizontal' | 'vertical' | 'falling'; slope_pct: number | null; length_mm: number; seen_length_mm: number;
  arc_deg: number; observed_fraction: number; fit_rms_mm: number; level: string | null;
  height_above_floor_mm: number | null; confidence: 'high' | 'medium' | 'low'; inferred_mm: number; connects_to: string[];
  /** The model's pipe (from a piping drawing) this run was matched to, and how far apart they are. */
  model_element?: string | null; model_title?: string | null; model_offset_mm?: number | null;
};
/** Where pipe runs meet: an elbow or a tee, inferred (the scan seldom shows the fitting itself). */
type ScanFitting = { kind: string; point_mm: number[]; pipes: string[]; diameter_mm: number; inferred: boolean };
/** What the view shows of a scan check: the points only, the points over a see-through model, or the model only. */
type ScanView = 'scan' | 'both' | 'model';
const SCAN_VIEW_LABEL: Record<ScanView, string> = { scan: 'Scan', both: 'Scan + model', model: 'Model' };
type ScanAlignment = {
  method: string; rotation_deg: number; shift_mm: number[]; mirrored: boolean; units: string; units_reason: string;
  up: string; within_50mm_share: number; rms_mm: number | null; quality: 'good' | 'fair' | 'poor';
};
type ScanResult = {
  created_at: string;
  /** Placed on the model, not compared (shown at once after the upload): no element results, pipes or report. */
  preview?: boolean;
  scan: { filename: string; format: string; points_in_file: number; points_compared: number; voxel_mm: number; colors?: boolean };
  pipes?: ScanPipe[]; fittings?: ScanFitting[];
  settings: { tolerance_mm: number; units: string; alignment: string };
  alignment: ScanAlignment; summary: ScanSummary; elements: ScanElementResult[]; extra_objects: ScanExtraObject[];
  model: { fingerprint: string }; seconds?: number;
};
type ScanCheckStatus = {
  state: 'not_started' | 'running' | 'done' | 'failed' | 'interrupted'; error?: string | null; preview?: boolean;
  steps: { key: string; label: string; status: string; detail: string; fraction?: number }[];
};
type ScanRecord = {
  id: string; filename: string; size_bytes: number; format: string; uploaded_at: string;
  check?: { state: string; finished_at?: string | null; error?: string | null; summary?: ScanSummary;
            alignment?: ScanAlignment; model_changed?: boolean; preview?: boolean };
  /** A comparison was undone and can be brought back. */
  undone?: boolean;
};

const UNIT_NAMES: Record<string, string> = { m: 'metres', cm: 'centimetres', mm: 'millimetres', ft: 'feet', in: 'inches' };

function formatBytes(n: number): string {
  if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(1)} GB`;
  if (n >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(0)} MB`;
  return `${Math.max(1, Math.round(n / 1024))} KB`;
}

/**
 * The scan's points, in the scan's own colours (when it has them and they are asked for; ``plain`` grey for a scan
 * without colours shown with ones that have them) or coloured by their distance to the model; points of hidden floors
 * left out, and with them the ceiling under each (the slab's soffit, ``cut`` mm below the floor above), so a floor
 * picked is seen from above. With ``minDistance`` only the points that far or further from the model are drawn (over
 * a solid model: what the scan shows that the model does not). They are not picked by the pointer.
 */
/** Off-model points drawn over the model: only cells of this size (mm) holding at least this many of them. */
const OFF_CELL_MM = 400;
const OFF_MIN_POINTS = 8;

function ScanPoints({ data, tolerance, hiddenBands, rgb, size = 2.2, cut = 400, minDistance = 0, plain = false }: {
  data: Float32Array; tolerance: number; hiddenBands: [number, number][]; rgb?: Uint8Array | null; size?: number; cut?: number;
  minDistance?: number; plain?: boolean;
}) {
  const built = useMemo(() => {
    const n = data.length / 4;
    const pos = new Float32Array(n * 3);
    const col = new Float32Array(n * 3);
    // Off-model points only: kept where they gather (an object, a pipe, a changed wall), not stray ones along edges
    const cell = (i: number) => (Math.floor(data[i * 4] / OFF_CELL_MM) + 50000) * 1e10
      + (Math.floor(data[i * 4 + 1] / OFF_CELL_MM) + 50000) * 1e5 + Math.floor(data[i * 4 + 2] / OFF_CELL_MM) + 50000;
    const crowd = new Map<number, number>();
    if (minDistance > 0) {
      for (let i = 0; i < n; i += 1) {
        if (Math.abs(data[i * 4 + 3]) >= minDistance) { const c = cell(i); crowd.set(c, (crowd.get(c) ?? 0) + 1); }
      }
    }
    let k = 0;
    for (let i = 0; i < n; i += 1) {
      const x = data[i * 4], y = data[i * 4 + 1], z = data[i * 4 + 2], d = Math.abs(data[i * 4 + 3]);
      if (hiddenBands.some(([lo, hi]) => z >= lo - cut && z < hi)) continue;
      if (minDistance > 0 && (d < minDistance || (crowd.get(cell(i)) ?? 0) < OFF_MIN_POINTS)) continue;
      pos[k * 3] = x / MM_PER_M; pos[k * 3 + 1] = z / MM_PER_M; pos[k * 3 + 2] = y / MM_PER_M;
      if (rgb && rgb.length === n * 3) {
        col[k * 3] = rgb[i * 3] / 255; col[k * 3 + 1] = rgb[i * 3 + 1] / 255; col[k * 3 + 2] = rgb[i * 3 + 2] / 255;
      } else if (plain) {
        col[k * 3] = 0.8; col[k * 3 + 1] = 0.82; col[k * 3 + 2] = 0.85;
      } else {
        // green within the tolerance, yellow within 3x, orange to 250 mm, violet beyond (not in the model)
        const [r, g, b] = d <= tolerance ? [0.13, 0.77, 0.37] : d <= tolerance * 3 ? [0.92, 0.7, 0.03]
          : d <= 250 ? [0.98, 0.45, 0.09] : [0.91, 0.47, 0.98];
        col[k * 3] = r; col[k * 3 + 1] = g; col[k * 3 + 2] = b;
      }
      k += 1;
    }
    return { pos: pos.slice(0, k * 3), col: col.slice(0, k * 3), key: `${n}-${k}-${rgb ? 'rgb' : plain ? 'p' : 'd'}-${minDistance}` };
  }, [data, tolerance, hiddenBands, rgb, minDistance, plain, cut]);
  return (
    <points frustumCulled={false} renderOrder={5} raycast={() => null} userData={{ noGhost: true }}>
      <bufferGeometry key={built.key}>
        <bufferAttribute attach="attributes-position" args={[built.pos, 3]} />
        <bufferAttribute attach="attributes-color" args={[built.col, 3]} />
      </bufferGeometry>
      <pointsMaterial size={size} sizeAttenuation={false} vertexColors depthWrite={false} transparent opacity={0.9} />
    </points>
  );
}

/** Boxes around the objects the scan shows and the model does not have (model frame), each with its number. */
function ExtraObjectBoxes({ objects, flip, hiddenBands }: { objects: ScanExtraObject[]; flip: number; hiddenBands: [number, number][] }) {
  return (
    <group>
      {objects.filter(o => !hiddenBands.some(([lo, hi]) => o.centre_mm[2] >= lo && o.centre_mm[2] < hi)).map(o => {
        const [x0, y0, z0] = o.min_mm;
        const [x1, y1, z1] = o.max_mm;
        const ya = flip < 0 ? -y1 : y0, yb = flip < 0 ? -y0 : y1;
        const centre = toThree([(x0 + x1) / 2, (ya + yb) / 2, (z0 + z1) / 2]);
        const size: [number, number, number] = [Math.max(x1 - x0, 50) / MM_PER_M, Math.max(z1 - z0, 50) / MM_PER_M, Math.max(yb - ya, 50) / MM_PER_M];
        // the box's 12 edges
        const c = [[x0, ya, z0], [x1, ya, z0], [x1, yb, z0], [x0, yb, z0], [x0, ya, z1], [x1, ya, z1], [x1, yb, z1], [x0, yb, z1]]
          .map(p => toThree(p));
        const edges = new Float32Array([0, 1, 1, 2, 2, 3, 3, 0, 4, 5, 5, 6, 6, 7, 7, 4, 0, 4, 1, 5, 2, 6, 3, 7].flatMap(k => c[k]));
        return (
          <group key={o.id}>
            <mesh position={centre} renderOrder={6} userData={{ noGhost: true }} raycast={() => null}>
              <boxGeometry args={size} />
              <meshBasicMaterial color={EXTRA_COLOR} transparent opacity={0.16} depthWrite={false} />
            </mesh>
            <lineSegments renderOrder={7} frustumCulled={false} userData={{ noGhost: true }}>
              <bufferGeometry key={`${o.id}-edges`}>
                <bufferAttribute attach="attributes-position" args={[edges, 3]} />
              </bufferGeometry>
              <lineBasicMaterial color={EXTRA_COLOR} depthTest={false} transparent opacity={0.95} />
            </lineSegments>
            <Html position={toThree([(x0 + x1) / 2, (ya + yb) / 2, z1 + 250])} center style={{ pointerEvents: 'none' }}>
              <div style={{
                background: 'rgba(88,28,135,.92)', color: '#fae8ff', fontSize: 10, padding: '1px 6px', borderRadius: 4,
                whiteSpace: 'nowrap', fontFamily: 'ui-monospace, monospace',
              }}>{o.id.replace('extra-', 'Not in model #')}</div>
            </Html>
          </group>
        );
      })}
    </group>
  );
}

/** The colour key over the model while it is coloured by the scan check. */
function ScanLegend({ summary, points, trueColour = false, pipes = 0, offOnly = 0 }: {
  summary: ScanSummary; points: boolean; trueColour?: boolean; pipes?: number; offOnly?: number;
}) {
  return (
    <div style={{
      position: 'absolute', left: 12, bottom: 34, zIndex: 16777280, background: 'rgba(12,14,20,.9)', color: '#e2e8f0',
      border: '1px solid rgba(255,255,255,.12)', borderRadius: 10, padding: '7px 10px', fontSize: 11, display: 'grid', gap: 3,
      pointerEvents: 'none',
    }}>
      <strong style={{ fontSize: 11.5 }}>{summary.preview ? 'Scan on the model' : 'Scan check'}</strong>
      {summary.preview && <span style={{ color: '#8b97ab' }}>Not compared yet: “Compare with the model” colours the elements</span>}
      {SCAN_ORDER.filter(k => (summary.counts ?? {})[k]).map(k => (
        <span key={k} style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <span style={{ width: 9, height: 9, borderRadius: 2, background: SCAN_COLORS[k] }} />
          {SCAN_LABELS[k]} <span style={{ color: '#8b97ab' }}>{summary.counts[k]}</span>
        </span>
      ))}
      {summary.extra_objects > 0 && (
        <span style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <span style={{ width: 9, height: 9, borderRadius: 2, border: `1px solid ${EXTRA_COLOR}` }} />
          Not in the model <span style={{ color: '#8b97ab' }}>{summary.extra_objects}</span>
        </span>
      )}
      {pipes > 0 && (
        <span style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <span style={{ width: 9, height: 9, borderRadius: 5, background: PIPE_COLOR }} />
          Pipes found in the scan, not in the model <span style={{ color: '#8b97ab' }}>{pipes}</span>
        </span>
      )}
      {points && offOnly > 0 && <span style={{ color: '#8b97ab' }}>Points: only what is {offOnly} mm or more off the model</span>}
      {points && (trueColour
        ? <span style={{ color: '#8b97ab' }}>Points in the scan's own colours</span>
        : <span style={{ color: '#8b97ab' }}>Points: green on the model · yellow / orange off it · violet not in it</span>)}
    </div>
  );
}

const PIPE_COLOR = '#22d3ee';
const PIPE_PICKED = '#fbbf24';

/** A pipe run's two ends in three.js space (the pipes are in drawing coordinates; the model's plan y may run down). */
function pipeEnds(pipe: ScanPipe, flip: number): [THREE.Vector3, THREE.Vector3] {
  return [new THREE.Vector3(...toThree([pipe.start_mm[0], pipe.start_mm[1] * flip, pipe.start_mm[2]])),
    new THREE.Vector3(...toThree([pipe.end_mm[0], pipe.end_mm[1] * flip, pipe.end_mm[2]]))];
}

/** One pipe run: a cylinder of its measured outside diameter from end to end. */
function PipeRun({ pipe, flip, picked, hovered, onPick, onHover }: {
  pipe: ScanPipe; flip: number; picked: boolean; hovered: boolean;
  onPick: (id: string) => void; onHover: (id: string | null) => void;
}) {
  const g = useMemo(() => {
    const [a, b] = pipeEnds(pipe, flip);
    const dir = b.clone().sub(a);
    const length = Math.max(dir.length(), 0.01);
    const quaternion = new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 1, 0), dir.normalize());
    return { position: a.clone().add(b).multiplyScalar(0.5), length, quaternion };
  }, [pipe, flip]);
  const r = Math.max(pipe.diameter_mm / 2, 10) / MM_PER_M;
  return (
    <mesh position={g.position} quaternion={g.quaternion} userData={{ noGhost: true }} renderOrder={8}
      onPointerOver={event => { event.stopPropagation(); onHover(pipe.id); }}
      onPointerOut={() => onHover(null)}
      onClick={event => { event.stopPropagation(); onPick(pipe.id); }}>
      <cylinderGeometry args={[r, r, g.length, 24, 1]} />
      <meshStandardMaterial color={picked ? PIPE_PICKED : hovered ? '#a5f3fc' : PIPE_COLOR} roughness={0.35} metalness={0.4}
        emissive={picked || hovered ? '#155e75' : '#0b3b46'} emissiveIntensity={0.6} />
    </mesh>
  );
}

/** The pipes found in the scan, and the elbows and tees inferred where they meet (see-through: inferred). */
function ScanPipes({ pipes, fittings, flip, hiddenBands, picked, hovered, onPick, onHover }: {
  pipes: ScanPipe[]; fittings: ScanFitting[]; flip: number; hiddenBands: [number, number][]; picked: string | null;
  hovered: string | null; onPick: (id: string) => void; onHover: (id: string | null) => void;
}) {
  const inBand = (z: number) => hiddenBands.some(([lo, hi]) => z >= lo && z < hi);
  return (
    <group>
      {pipes.filter(p => !inBand(Math.min(p.start_mm[2], p.end_mm[2]))).map(p => (
        <PipeRun key={p.id} pipe={p} flip={flip} picked={picked === p.id} hovered={hovered === p.id} onPick={onPick} onHover={onHover} />
      ))}
      {fittings.filter(f => !inBand(f.point_mm[2])).map((f, i) => (
        <mesh key={`fit-${i}`} position={toThree([f.point_mm[0], f.point_mm[1] * flip, f.point_mm[2]])}
          userData={{ noGhost: true }} raycast={() => null}>
          <sphereGeometry args={[Math.max(f.diameter_mm / 2, 12) / MM_PER_M * 1.12, 20, 14]} />
          <meshStandardMaterial color={PIPE_COLOR} transparent opacity={f.inferred ? 0.5 : 0.95} roughness={0.4}
            metalness={0.3} depthWrite={false} />
        </mesh>
      ))}
    </group>
  );
}

/**
 * Makes the model see-through (Scan + model): every material under it, except the scan's own points, pipes and
 * boxes (userData.noGhost), is drawn at a fraction of its opacity; switched off, each gets its own values back.
 */
function Ghost({ opacity, children }: { opacity: number | null; children: ReactNode }) {
  const ref = useRef<THREE.Group>(null);
  const frame = useRef(0);
  const apply = () => {
    ref.current?.traverse(obj => {
      if (obj.userData?.noGhost) return;
      const mats = (obj as THREE.Mesh).material as THREE.Material | THREE.Material[] | undefined;
      if (!mats) return;
      (Array.isArray(mats) ? mats : [mats]).forEach(m => {
        const ud = m.userData;
        if (opacity == null) {
          if (ud.ghost != null) {
            m.transparent = ud.ghostTransparent; m.opacity = ud.ghostOpacity; m.depthWrite = ud.ghostDepth;
            ud.ghost = null; m.needsUpdate = true;
          }
        } else if (ud.ghost !== opacity) {
          if (ud.ghost == null) { ud.ghostTransparent = m.transparent; ud.ghostOpacity = m.opacity; ud.ghostDepth = m.depthWrite; }
          m.transparent = true; m.opacity = ud.ghostOpacity * opacity; m.depthWrite = false;
          ud.ghost = opacity; m.needsUpdate = true;
        }
      });
    });
  };
  useEffect(() => { apply(); });
  // elements drawn later (a floor shown again, a level of detail changed) get the same treatment
  useFrame(() => { frame.current = (frame.current + 1) % 15; if (frame.current === 0) apply(); });
  return <group ref={ref}>{children}</group>;
}

/** The rows of a pipe's card and inspector: [label, value, note]. */
function pipeFacts(p: ScanPipe, fittings: ScanFitting[]): [string, string, string?][] {
  const rows: [string, string, string?][] = [
    ['Size', p.nominal, `outside Ø ${p.diameter_mm.toFixed(1)} mm${p.nominal_match ? '' : ' · not a standard steel size'}`],
    ['Length', `${(p.length_mm / 1000).toFixed(2)} m`, `${Math.round(p.observed_fraction * 100)}% of it seen in the scan (${(p.seen_length_mm / 1000).toFixed(2)} m)`],
    ['Runs', p.orientation === 'vertical' ? 'Vertical (riser or drop)'
      : p.orientation === 'falling' ? `Falling ${p.slope_pct} %` : 'Level'],
    ['Level', levelText(p.level ?? undefined, undefined) ?? '—',
      p.height_above_floor_mm != null ? `${(p.height_above_floor_mm / 1000).toFixed(2)} m above the floor (centre line)` : undefined],
    ['Fit', `${p.arc_deg}° of the circumference seen`, `circle fitted to within ${p.fit_rms_mm} mm RMS`],
    ['Confidence', p.confidence[0].toUpperCase() + p.confidence.slice(1)],
  ];
  rows.push(p.model_element
    ? ['In the model', p.model_title ?? p.model_element, `the drawn pipe is ${Math.round(p.model_offset_mm ?? 0)} mm from this one`]
    : ['In the model', 'No', 'not on the piping drawings (new, or not drawn)']);
  if (p.connects_to.length) rows.push(['Connects to', p.connects_to.join(', ')]);
  const joins = fittings.filter(f => f.pipes.includes(p.id));
  if (joins.length) {
    rows.push(['Joins', joins.map(f => `${f.kind} with ${f.pipes.filter(id => id !== p.id).join(', ') || '—'}`).join(' · '),
      'inferred where the runs meet']);
  }
  if (p.inferred_mm > 0) rows.push(['Inferred', `${Math.round(p.inferred_mm)} mm`, 'drawn on to meet a fitting the scan does not show']);
  rows.push(['Start', p.start_mm.map(v => (v / 1000).toFixed(3)).join(' / '), 'x / y / z, m (drawing coordinates)']);
  rows.push(['End', p.end_mm.map(v => (v / 1000).toFixed(3)).join(' / ')]);
  return rows;
}

/** A small card beside the cursor (the pipe under it). */
function CursorCard({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const move = (e: PointerEvent) => {
      const card = ref.current;
      const host = card?.offsetParent as HTMLElement | null;
      if (!card || !host) return;
      const r = host.getBoundingClientRect();
      const w = card.offsetWidth, h = card.offsetHeight, gap = 18, edge = 8;
      let x = e.clientX - r.left + gap;
      let y = e.clientY - r.top + gap;
      if (x + w > r.width - edge) x = e.clientX - r.left - w - gap;
      if (y + h > r.height - edge) y = Math.max(edge, r.height - h - edge);
      card.style.left = `${Math.max(edge, x)}px`;
      card.style.top = `${Math.max(edge, y)}px`;
    };
    window.addEventListener('pointermove', move, { passive: true });
    return () => window.removeEventListener('pointermove', move);
  }, []);
  return (
    <div ref={ref} role="tooltip" style={{
      position: 'absolute', left: 14, top: 14, zIndex: 16777300, pointerEvents: 'none', width: 'max-content', maxWidth: 340,
      background: 'rgba(12,14,20,.94)', color: '#f1f5f9', borderRadius: 10, padding: '9px 12px 10px',
      border: '1px solid rgba(255,255,255,.12)', fontSize: 12, lineHeight: 1.35, boxShadow: '0 8px 28px rgba(0,0,0,.45)',
    }}>{children}</div>
  );
}

function PipeTitle({ pipe }: { pipe: ScanPipe }) {
  return (
    <>
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, color: '#9aa6b8', fontSize: 11 }}>
        <span style={{ width: 8, height: 8, borderRadius: 4, background: PIPE_COLOR }} />
        Pipe found in the scan · {pipe.id}
      </div>
      <div style={{ fontWeight: 700, fontSize: 13.5, margin: '2px 0 6px' }}>
        {pipe.nominal} pipe · {(pipe.length_mm / 1000).toFixed(2)} m
      </div>
    </>
  );
}

/** The data of a clicked pipe (where the element inspector goes). */
function PipeInspector({ pipe, fittings, pipes, onClose, onZoom, onPick, onHide }: {
  pipe: ScanPipe; fittings: ScanFitting[]; pipes: ScanPipe[]; onClose: () => void; onZoom: (p: ScanPipe) => void;
  onPick: (id: string) => void; onHide: () => void;
}) {
  const linked = [...new Set(fittings.filter(f => f.pipes.includes(pipe.id)).flatMap(f => f.pipes))]
    .filter(id => id !== pipe.id).map(id => pipes.find(q => q.id === id)).filter(Boolean) as ScanPipe[];
  return (
    <div role="dialog" aria-label="Pipe properties" style={{ ...PANEL_STYLE, top: 12, right: 12, width: 'min(330px, 46%)' }}
      onPointerDown={event => event.stopPropagation()}>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8 }}>
        <div style={{ flex: 1, minWidth: 0 }}><PipeTitle pipe={pipe} /></div>
        <button onClick={onClose} aria-label="Close" title="Close (Esc)" style={{ ...pill(false), padding: '1px 8px', fontSize: 14 }}>×</button>
      </div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 4 }}>
        <button onClick={() => onZoom(pipe)} style={pill(false)}>Zoom to</button>
        <button onClick={onHide} style={pill(false)} title="Hide the pipes found in the scan">Hide pipes</button>
      </div>
      <div style={SECTION}>Measured from the scan</div>
      {factGrid(pipeFacts(pipe, fittings))}
      {linked.length > 0 && (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center', marginTop: 8 }}>
          <span style={{ color: '#9aa6b8' }}>Meets:</span>
          {linked.map(q => <button key={q.id} onClick={() => onPick(q.id)} style={pill(false)}>{q.nominal} {q.id}</button>)}
        </div>
      )}
      <div style={{ color: '#7f8ba0', fontSize: 10.5, marginTop: 8 }}>
        Found in the scan points the model does not explain: the outside diameter from circles fitted to the pipe's surface,
        the size as the nearest standard steel pipe. A lagged (insulated) pipe measures over its lagging. Elbows and tees are
        inferred where runs meet.
      </div>
    </div>
  );
}

type ScanViewArgs = {
  projectId: string; scanId: string | null; scanResult: ScanResult | null; data: BuildingResponse | null;
  scanView: ScanView; setScanView: (v: ScanView) => void; selectedId: string | null;
  setSelectedId: (id: string | null) => void; pickFloor: (placementId: string) => void;
  zoomRef: { current: ZoomTo | null }; cameraLink: { current: CameraLink }; planFlip: number;
  /** Selects and goes to a model element (a scan pipe that is in the model shows the model's pipe). */
  showElement?: (id: string) => void;
};
type ScanViewState = ReturnType<typeof useScanView>;

/**
 * The scan check in the 3D view, beyond the element colours: the points' size and colours (the scan's own, fetched
 * when first shown), the pipes found in the scan (shown, hovered, picked, gone to) and how much of each group of
 * elements the scan saw.
 */
function useScanView({ projectId, scanId, scanResult, data, scanView, setScanView, selectedId, setSelectedId, pickFloor,
  zoomRef, cameraLink, planFlip, showElement }: ScanViewArgs) {
  const [pointSize, setPointSize] = useState(2.2);
  // The points of every scan of the project checked against the model (each placed on it), or of this scan only
  const [scope, setScope] = useState<'all' | 'this'>('all');
  const [otherIds, setOtherIds] = useState<string[]>([]);
  const [others, setOthers] = useState<{ id: string; data: Float32Array; rgb: Uint8Array | null; stamp: string }[]>([]);
  const [otherStamps, setOtherStamps] = useState<Record<string, string>>({});
  const [pointColours, setPointColours] = useState<'scan' | 'distance'>('scan');
  const [rgb, setRgb] = useState<Uint8Array | null>(null);
  const [showPipes, setShowPipes] = useState(true);
  const [pickedPipe, setPickedPipe] = useState<string | null>(null);
  const [hoveredPipe, setHoveredPipe] = useState<string | null>(null);
  const hasColours = !!scanResult?.scan.colors;
  const points = scanView !== 'model';
  useEffect(() => { setRgb(null); setPickedPipe(null); setHoveredPipe(null); }, [scanId, scanResult]);
  useEffect(() => {
    if (!points || !scanId || !hasColours || pointColours !== 'scan' || rgb) return;
    let cancelled = false;
    fetch(`${API}/projects/${projectId}/scans/${scanId}/colors.bin`, { cache: 'no-cache' })
      .then(response => (response.ok ? response.arrayBuffer() : null))
      .then(buffer => { if (!cancelled && buffer) setRgb(new Uint8Array(buffer)); })
      .catch(() => undefined);
    return () => { cancelled = true; };
  }, [points, scanId, hasColours, pointColours, rgb, projectId]);
  useEffect(() => { if (selectedId) setPickedPipe(null); }, [selectedId]);
  // the other checked scans of the project (their points are placed on the model too)
  useEffect(() => {
    let cancelled = false;
    if (!scanId) { setOtherIds([]); return; }
    fetch(`${API}/projects/${projectId}/scans`)
      .then(response => (response.ok ? response.json() : { scans: [] }))
      .then(body => {
        if (cancelled) return;
        const ids = ((body.scans ?? []) as ScanRecord[]).filter(r => r.id !== scanId && r.check?.state === 'done').map(r => r.id);
        setOtherIds(ids);
        const stamps = Object.fromEntries(((body.scans ?? []) as ScanRecord[]).map(r => [r.id, r.check?.finished_at ?? '']));
        setOthers(prev => prev.filter(o => ids.includes(o.id) && o.stamp === stamps[o.id]));
        setOtherStamps(stamps);
      })
      .catch(() => undefined);
    return () => { cancelled = true; };
  }, [projectId, scanId, scanResult]);
  useEffect(() => {
    if (!points || scope !== 'all') return;
    const missing = otherIds.filter(id => !others.some(o => o.id === id));
    if (!missing.length) return;
    let cancelled = false;
    Promise.all(missing.map(async id => {
      const base = `${API}/projects/${projectId}/scans/${id}`;
      const pts = await fetch(`${base}/points.bin`, { cache: 'no-cache' }).then(r => (r.ok ? r.arrayBuffer() : null)).catch(() => null);
      if (!pts) return null;
      const col = await fetch(`${base}/colors.bin`, { cache: 'no-cache' }).then(r => (r.ok ? r.arrayBuffer() : null)).catch(() => null);
      const data = new Float32Array(pts);
      const rgb = col && col.byteLength === (data.length / 4) * 3 ? new Uint8Array(col) : null;
      return { id, data, rgb, stamp: otherStamps[id] ?? '' };
    })).then(found => {
      const loaded = found.filter(Boolean) as typeof others;
      // (a scan whose points cannot be read is not asked for again: nothing changes)
      if (!cancelled && loaded.length) setOthers(prev => [...prev, ...loaded].filter(o => otherIds.includes(o.id)));
    });
    return () => { cancelled = true; };
  }, [points, scope, otherIds, others, otherStamps, projectId]);
  const tolerance = scanResult?.settings.tolerance_mm ?? 30;
  /**
   * Scan + model: the model (see-through), and of the scan only what is clearly off it (pipes, equipment, changes):
   * points beyond the near band of the distance colours (3 x the tolerance), so surfaces a few cm out stay hidden.
   */
  const minDistance = scanView === 'both' ? Math.round(Math.max(90, 3 * tolerance)) : 0;
  const shownOthers = points && scope === 'all' ? others : [];
  const anyColours = hasColours || shownOthers.some(o => o.rgb);
  const pipes = scanResult?.pipes ?? [];
  const fittings = scanResult?.fittings ?? [];
  /** The scan's pipes that are not in the model (the others are drawn as the model's own pipes). */
  const newPipes = useMemo(() => pipes.filter(p => !p.model_element), [pipes]);
  /** The model's own pipes (from piping drawings), as runs in drawing coordinates (for drawing them see-through). */
  const modelPipes = useMemo(() => (data?.elements ?? []).filter(e => e.element_type === 'pipe' && (e as any).pipe)
    .map(e => {
      const info = (e as any).pipe;
      return { id: e.element_id, start_mm: [info.start_mm[0], info.start_mm[1] * planFlip, info.start_mm[2]],
        end_mm: [info.end_mm[0], info.end_mm[1] * planFlip, info.end_mm[2]], diameter_mm: info.diameter_mm,
        color: (e as any).color as string | undefined } as Pick<ScanPipe, 'id' | 'start_mm' | 'end_mm' | 'diameter_mm'> & { color?: string };
    }), [data, planFlip]);
  const pickPipe = (id: string) => { setSelectedId(null); setPickedPipe(id); };
  /** Scan or Scan + model before a scan is on the model: go to the scan check, and with no scan yet open its upload. */
  const askForScan = () => {
    const panel = document.getElementById('scan-check') as HTMLDetailsElement | null;
    if (panel) { panel.open = true; panel.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
    if (!panel || panel.dataset.scans === '0') (document.getElementById('scan-check-file') as HTMLInputElement | null)?.click();
  };
  const zoomToPipe = (p: ScanPipe, delay = 50) => {
    cameraLink.current.owner = 'a';
    const centre = [(p.start_mm[0] + p.end_mm[0]) / 2, (p.start_mm[1] + p.end_mm[1]) / 2 * planFlip, (p.start_mm[2] + p.end_mm[2]) / 2];
    window.setTimeout(() => zoomRef.current?.(centre, Math.max(p.length_mm, 1500), null), delay);
  };
  /** The scan check's pipe list: open its floor, show the pipes, select it and go to it (a pipe the model has: the
   *  model's pipe). */
  const showPipe = (p: ScanPipe) => {
    if (p.model_element && showElement) {
      if (scanView === 'scan') setScanView('both');
      showElement(p.model_element);
      return;
    }
    const storey = (data?.storeys ?? []).find(st => st.base_level_key === p.level);
    if (storey) pickFloor(storey.placement_id);
    setShowPipes(true);
    if (scanView === 'scan') setScanView('both');
    pickPipe(p.id);
    zoomToPipe(p, storey ? 1100 : 50);
  };
  /** For each group of the Elements panel: how much of its elements the scan saw (those inside the scanned area). */
  const seen = useMemo(() => {
    if (!scanResult) return undefined;
    const byId = new Map((data?.elements ?? []).map(e => [e.element_id, e]));
    const acc: Record<string, { sum: number; n: number; partly: number }> = {};
    scanResult.elements.forEach(r => {
      if (r.status === 'not_checked' || r.status === 'not_scanned') return;
      const element = byId.get(r.element_id);
      if (!element) return;
      const key = categoryOf(element as any);
      const a = acc[key] ?? (acc[key] = { sum: 0, n: 0, partly: 0 });
      a.sum += r.coverage;
      a.n += 1;
      if (r.status === 'partial') a.partly += 1;
    });
    return Object.fromEntries(Object.entries(acc).map(([k, a]) => [k, { share: a.sum / a.n, partly: a.partly, scanned: a.n }]));
  }, [scanResult, data]);
  const panelPipes = newPipes.length ? {
    count: newPipes.length, length_m: Math.round(newPipes.reduce((t, p) => t + p.length_mm, 0) / 100) / 10,
    fittings: fittings.filter(f => f.pipes.every(id => newPipes.some(p => p.id === id))).length, shown: showPipes,
    onToggle: () => setShowPipes(v => !v),
  } : undefined;
  return {
    scanView, setScanView, points, pointSize, setPointSize, pointColours, setPointColours, hasColours,
    rgb: pointColours === 'scan' ? rgb : null, showPipes, setShowPipes, pickedPipe, setPickedPipe, hoveredPipe,
    setHoveredPipe, pipes, fittings, pickPipe, zoomToPipe, showPipe, seen, panelPipes, newPipes, modelPipes,
    hasResult: !!scanResult, askForScan, scope, setScope, otherIds, others: shownOthers, tolerance, minDistance, anyColours,
    /** This scan has no colours of its own but another shown with it has: drawn plain grey. */
    plainSelected: pointColours === 'scan' && !hasColours && anyColours,
    /** The scan's pipes not in the model, drawn in the view (not in Scan, which shows the scan alone). */
    pipesShown: showPipes && scanView !== 'scan' && newPipes.length > 0,
  };
}

/** Toolbar: Scan / Scan + model / Model, the points' size and colours, the pipes. */
function ScanViewControls({ sv }: { sv: ScanViewState }) {
  return (
    <>
      <div className="seg" role="group" aria-label="Scan view"
        title={sv.hasResult
          ? "Scan: the scan's points only · Scan + model: the model see-through with the scan (once compared: the scan's points that are off it) · Model: the model only, solid"
          : 'No scan on the model yet: Scan or Scan + model opens the scan upload (Scan check, below the view). The scan is placed on the model and shown here at once, without comparing.'}>
        <span className="seg-label">Scan</span>
        {(['scan', 'both', 'model'] as ScanView[]).map(v => (
          <button key={v} className={sv.scanView === v ? 'on' : ''}
            onClick={() => (sv.hasResult || v === 'model' ? sv.setScanView(v) : sv.askForScan())}>{SCAN_VIEW_LABEL[v]}</button>
        ))}
      </div>
      {sv.points && (
        <div className="seg" role="group" aria-label="Point size">
          <span className="seg-label">Point size</span>
          <input type="range" min={1} max={8} step={0.5} value={sv.pointSize} aria-label="Point size"
            onChange={event => sv.setPointSize(Number(event.target.value))} style={{ width: 96, accentColor: '#22d3ee' }} />
        </div>
      )}
      {sv.points && sv.otherIds.length > 0 && (
        <div className="seg" role="group" aria-label="Scans" title="The points of every scan of the project checked against the model, or of this one only">
          <span className="seg-label">Scans</span>
          <button className={sv.scope === 'all' ? 'on' : ''} onClick={() => sv.setScope('all')}>All ({sv.otherIds.length + 1})</button>
          <button className={sv.scope === 'this' ? 'on' : ''} onClick={() => sv.setScope('this')}>This one</button>
        </div>
      )}
      {sv.points && sv.anyColours && (
        <div className="seg" role="group" aria-label="Point colours">
          <span className="seg-label">Points</span>
          <button className={sv.pointColours === 'scan' ? 'on' : ''} onClick={() => sv.setPointColours('scan')}>Scan colours</button>
          <button className={sv.pointColours === 'distance' ? 'on' : ''} onClick={() => sv.setPointColours('distance')}
            title="Green on the model, yellow / orange off it, violet not in it">Distance to model</button>
        </div>
      )}
      {sv.newPipes.length > 0 && (
        <div className="seg" role="group" aria-label="Pipes" title="The pipe runs found in the scan that are not in the model">
          <span className="seg-label">Pipes</span>
          <button className={sv.showPipes ? 'on' : ''}
            onClick={() => { sv.setShowPipes(true); if (sv.scanView === 'scan') sv.setScanView('both'); }}>Show</button>
          <button className={!sv.showPipes ? 'on' : ''} onClick={() => sv.setShowPipes(false)}
            title="Hides the pipes found in the scan (the model's own pipes: Elements > Show / hide)">Hide</button>
        </div>
      )}
    </>
  );
}

/** Inside the scene: the other scans' points (Scans: All) and the pipes found in the scan that the model does not have. */
function ScanPipeLayer({ sv, flip, hiddenBands }: {
  sv: ScanViewState; flip: number; hiddenBands: [number, number][]; elements?: { element_id: string }[]; inside?: boolean;
}) {
  const fittings = useMemo(() => sv.fittings.filter(f => f.pipes.every(id => sv.newPipes.some(p => p.id === id))),
    [sv.fittings, sv.newPipes]);
  return (
    <>
      {sv.others.map(o => (
        <ScanPoints key={`scan-${o.id}`} data={o.data} tolerance={sv.tolerance} hiddenBands={hiddenBands}
          rgb={sv.pointColours === 'scan' ? o.rgb : null} plain={sv.pointColours === 'scan' && sv.anyColours && !o.rgb}
          size={sv.pointSize} minDistance={sv.minDistance} />
      ))}
      {sv.pipesShown && (
        <ScanPipes pipes={sv.newPipes} fittings={fittings} flip={flip} hiddenBands={hiddenBands} picked={sv.pickedPipe}
          hovered={sv.hoveredPipe} onPick={sv.pickPipe} onHover={sv.setHoveredPipe} />
      )}
    </>
  );
}

/** Over the view: the card of the pipe under the cursor, and the clicked pipe's data (unless an element is open). */
function PipeOverlays({ sv, elementOpen }: { sv: ScanViewState; elementOpen: boolean }) {
  const hovered = sv.hoveredPipe ? sv.pipes.find(q => q.id === sv.hoveredPipe) : undefined;
  const picked = sv.pickedPipe ? sv.pipes.find(q => q.id === sv.pickedPipe) : undefined;
  return (
    <>
      {hovered && <CursorCard><PipeTitle pipe={hovered} />{factGrid(pipeFacts(hovered, sv.fittings).slice(0, 6))}</CursorCard>}
      {picked && !elementOpen && (
        <PipeInspector pipe={picked} fittings={sv.fittings} pipes={sv.pipes} onClose={() => sv.setPickedPipe(null)}
          onZoom={q => sv.zoomToPipe(q)} onPick={sv.pickPipe}
          onHide={() => { sv.setShowPipes(false); sv.setPickedPipe(null); }} />
      )}
    </>
  );
}

/** The inspector's scan check rows for one element. */
function scanRows(r: ScanElementResult): [string, string, string?][] {
  const rows: [string, string, string?][] = [['Result', SCAN_LABELS[r.status], r.reason]];
  if (r.status !== 'not_checked' && r.status !== 'not_scanned') {
    rows.push(r.pipe ? ['Length seen', `${Math.round(r.coverage * 100)}%`, 'of the drawn run, in the pipes found in the scan']
      : ['Faces seen', `${Math.round(r.coverage * 100)}%`, `${Math.round(r.coverage_tight * 100)}% within the tolerance`]);
  }
  if (r.median_mm != null) rows.push(r.pipe ? ['Distance', `${Math.round(r.median_mm)} mm`, 'between the drawn and the scanned centre lines']
    : ['Distance', `median ${Math.round(r.median_mm)} mm`, r.p90_mm != null ? `90% within ${Math.round(r.p90_mm)} mm` : undefined]);
  const seen = r.status === 'matches' || r.status === 'deviates' || r.status === 'partial';
  if (seen && r.faces?.faces === 2) {
    rows.push(['Real faces', `${r.faces.thickness_mm} mm apart (drawn ${r.faces.drawn_thickness_mm} mm)`,
      `centre line ${r.faces.centre_offset_mm! >= 0 ? '+' : ''}${r.faces.centre_offset_mm} mm across the wall`]);
  } else if (seen && r.faces?.faces === 1) {
    rows.push(['Seen face', `${r.faces.face_offset_mm! >= 0 ? '+' : ''}${r.faces.face_offset_mm} mm from the drawn face`]);
  }
  if (r.pipe) {
    rows.push(['Found in the scan', r.pipe.found.length ? r.pipe.found.join(', ') : 'no pipe along it',
      r.pipe.measured_nominal ? `measures ${r.pipe.measured_nominal} (Ø ${Math.round(r.pipe.measured_diameter_mm ?? 0)} mm); drawn ${r.pipe.nominal} (Ø ${Math.round(r.pipe.diameter_mm)} mm)` : undefined]);
  } else {
    rows.push(['Scan points', String(r.points)]);
  }
  if (r.uncertain_geometry) rows.push(['Note', 'its geometry is partly assumed (not all on the drawings)']);
  return rows;
}

/** The room built from the project's photos (GET /photo-room). */
type PhotoRoomInfo = {
  photos: { id: string; filename: string; size_bytes?: number }[];
  settings: { camera_height_m: number | null; ceiling_height_m: number | null };
  stale: boolean; missing_support: string | null; downloads: Record<string, string>;
  result: null | {
    finished_at: string; points: number; seconds: number;
    room: { width_mm: number; length_mm: number; ceiling_height_mm: number; camera_height_mm: number; floor_area_m2: number;
      scale_source: string; basis?: string; notes?: string[] };
    confidence: { level: 'good' | 'fair' | 'poor'; floor_lines_found: number; ceiling_lines_found: number };
    stitch: { source: string; photos: string[]; order: string; focal_35mm?: number; focal_source?: string; loop_closes?: boolean;
      level_source?: string; notes?: string[]; dropped?: string[] };
    limits: string[];
  };
};

const PHOTO_TIPS = [
  'Stand in the middle of the room and turn on the spot: turn the phone round its own lens, not round yourself.',
  'Hold the phone upright (portrait) at eye height; use its 0.5x (wide) lens if it has one.',
  'Each photo must show where the wall meets the floor and where it meets the ceiling. Without a wide lens, take two rounds: one tilted up, one tilted down.',
  'Take 10 to 16 photos all the way round, each overlapping the one before by about a third. Do not zoom or move between photos.',
  'Keep the lights on and the doors as they are; people and things that move spoil the matching.',
  'Upload the photos in one go (or a .zip of them) into a new project and press Generate 3D model.',
];

/**
 * Room from photos: the panorama with the walls found on it, the room's size and how sure it is, the heights that
 * scale it (set them and build again), and the point cloud and floor plan made from the photos.
 */
function PhotoRoomPanel({ projectId }: { projectId: string }) {
  const [info, setInfo] = useState<PhotoRoomInfo | null>(null);
  const [camera, setCamera] = useState('');
  const [ceiling, setCeiling] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const base = `${API}/projects/${projectId}/photo-room`;
  const load = async () => {
    try {
      const response = await fetch(base, { cache: 'no-cache' });
      if (!response.ok) { setInfo(null); return; }
      const body = await response.json() as PhotoRoomInfo;
      setInfo(body);
      setCamera(body.settings.camera_height_m ? String(body.settings.camera_height_m) : '');
      setCeiling(body.settings.ceiling_height_m ? String(body.settings.ceiling_height_m) : '');
    } catch { setInfo(null); }
  };
  useEffect(() => { load(); }, [projectId]);
  if (!info) return null;
  const r = info.result;
  const m = (mm: number) => (mm / 1000).toFixed(2);
  const rebuild = async () => {
    setBusy(true); setMessage('Building the room again…');
    try {
      const response = await fetch(`${base}/settings`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ camera_height_m: camera.trim() || null, ceiling_height_m: ceiling.trim() || null }),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : 'Could not build the room again.');
      for (let k = 0; k < 600; k += 1) {
        await new Promise(done => setTimeout(done, 2000));
        const status = await fetch(`${API}/projects/${projectId}/auto-model`, { cache: 'no-cache' }).then(x => x.json()).catch(() => null);
        if (!status || status.state === 'running') {
          const step = status?.steps?.find((st: { status: string }) => st.status === 'running');
          if (step) setMessage(`${step.label}${step.detail ? ` — ${step.detail}` : ''}`);
          continue;
        }
        if (status.state === 'failed') throw new Error(status.error || 'The model could not be built.');
        setMessage('Done: reloading the model…');
        window.location.reload();
        return;
      }
    } catch (err) {
      setMessage(err instanceof Error ? err.message : 'Could not build the room again.');
      setBusy(false);
    }
  };
  const badge = (level: string) => ({ good: '#22c55e', fair: '#eab308', poor: '#f97316' } as Record<string, string>)[level] ?? '#94a3b8';
  const notes = r ? [...(r.stitch.notes ?? []), ...(r.room.notes ?? [])] : [];
  const field: React.CSSProperties = { width: 70, marginLeft: 4, padding: '4px 6px', borderRadius: 6, border: '1px solid var(--line)',
    background: 'var(--surface)', color: 'var(--ink)' };
  return (
    <details className="more" open>
      <summary>Room from photos{r ? `: ${m(r.room.width_mm)} × ${m(r.room.length_mm)} m, ceiling ${m(r.room.ceiling_height_mm)} m` : ''}</summary>
      <div className="more-body" style={{ display: 'grid', gap: 12 }}>
        {info.missing_support && <div className="note warn" style={{ fontSize: 12 }}>{info.missing_support}</div>}
        {!r && (
          <div style={{ fontSize: 13 }}>
            {info.photos.length} photo(s) uploaded. Press <b>Generate 3D model</b> to build the room from them: the photos are
            stitched into a 360° panorama, the walls, floor and ceiling are found on it, and you get the room's 3D model,
            its point cloud (E57) and its floor plan (DXF).
          </div>
        )}
        {r && (
          <>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px 16px', alignItems: 'baseline', fontSize: 13 }}>
              <span><b>{m(r.room.width_mm)} × {m(r.room.length_mm)} m</b> · {r.room.floor_area_m2.toFixed(1)} m² floor</span>
              <span>ceiling <b>{m(r.room.ceiling_height_mm)} m</b></span>
              <span style={{ color: badge(r.confidence.level), fontWeight: 600 }}>
                {r.confidence.level === 'good' ? 'Good fit' : r.confidence.level === 'fair' ? 'Fair fit' : 'Poor fit: check it'}
              </span>
              <span style={{ color: 'var(--muted)', fontSize: 12 }}>
                from {r.stitch.photos.length} photo(s) · {r.points.toLocaleString()} points · {r.seconds} s
              </span>
            </div>
            {info.downloads.overlay && (
              <a href={info.downloads.panorama ?? info.downloads.overlay} target="_blank" rel="noreferrer" title="Open the panorama">
                <img src={`${info.downloads.overlay}?v=${encodeURIComponent(r.finished_at)}`} alt="The 360° panorama from the photos, with the walls found"
                  style={{ width: '100%', borderRadius: 10, border: '1px solid var(--line)', display: 'block' }} />
              </a>
            )}
            <div style={{ fontSize: 12, color: 'var(--muted)' }}>
              The 360° panorama stitched from the photos, with the room found on it: <span style={{ color: '#ffc400' }}>where the
              walls meet the floor</span>, <span style={{ color: '#00c8ff' }}>where they meet the ceiling</span> and <span
              style={{ color: '#ff5050' }}>the corners</span>. The lines should sit on the room's edges; if they do not, see the tips below.
            </div>
            <div style={{ fontSize: 12, display: 'grid', gap: 3 }}>
              {r.stitch.source === 'photos' ? (
                <span>Photos put in order by {r.stitch.order}; lens {r.stitch.focal_35mm} mm (35 mm equivalent,
                  {' '}{r.stitch.focal_source}{r.stitch.loop_closes ? ', checked by the photos going all the way round' : ''});
                  {' '}level from {r.stitch.level_source}.</span>
              ) : <span>One 360° panorama photo, used as it is; level from {r.stitch.level_source}.</span>}
              <span>Sizes from the {r.room.basis ?? 'floor and ceiling lines'}, scaled by {r.room.scale_source}.
                Lines found: floor {Math.round(r.confidence.floor_lines_found * 100)}%, ceiling {Math.round(r.confidence.ceiling_lines_found * 100)}% of the way round.</span>
            </div>
            {notes.map((n, k) => <div key={k} className="note warn" style={{ fontSize: 12 }}>{n}</div>)}
            {info.stale && <div className="note warn" style={{ fontSize: 12 }}>The photos or heights changed since the room was built: press Generate 3D model (or Build again) to use them.</div>}
          </>
        )}
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '8px 14px', alignItems: 'center', fontSize: 12 }}>
          <label title="How high the phone was held (to the lens). Sets the room's size when the ceiling height is not given.">
            Camera height <input type="number" min={0.3} max={3} step={0.05} placeholder="1.50" value={camera}
              onChange={event => setCamera(event.target.value)} style={field} /> m</label>
          <label title="Floor to ceiling. When given it sets the room's size (most exact): measure it once with a tape.">
            Ceiling height <input type="number" min={1.8} max={12} step={0.05} placeholder="work it out" value={ceiling}
              onChange={event => setCeiling(event.target.value)} style={{ ...field, width: 96 }} /> m</label>
          <button className="primary" onClick={rebuild} disabled={busy}>{busy ? 'Building…' : 'Build again with these heights'}</button>
        </div>
        {message && <div className="note" style={{ fontSize: 12 }}>{message}</div>}
        {r && (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
            {([['e57', 'Point cloud (E57)'], ['ply', 'Point cloud (PLY)'], ['dxf', 'Floor plan (DXF)'], ['panorama', 'Panorama (JPG)']] as [string, string][])
              .filter(([k]) => info.downloads[k]).map(([k, label]) => (
                <a key={k} href={`${info.downloads[k]}?v=${encodeURIComponent(r.finished_at)}`} download={k !== 'panorama' ? '' : undefined}
                  target={k === 'panorama' ? '_blank' : undefined} rel="noreferrer" style={{ ...lodButton(false), textDecoration: 'none' }}>{label}</a>
              ))}
          </div>
        )}
        <details>
          <summary style={{ fontSize: 12, cursor: 'pointer' }}>How to take the photos</summary>
          <ul style={{ fontSize: 12, margin: '6px 0 0', paddingLeft: 18, display: 'grid', gap: 3 }}>
            {PHOTO_TIPS.map((t, k) => <li key={k}>{t}</li>)}
          </ul>
          {r && <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 6 }}>{r.limits.join(' ')}</div>}
        </details>
      </div>
    </details>
  );
}

/**
 * The scan check: upload a scan, compare it with the model, and the result (counts, placement, the elements to look
 * at, the objects the model does not have, the report). The colours and points in the 3D view are switched here.
 */
/** The steps of a scan check, as the server runs them (scan_validation.STEPS). */
const SCAN_STEPS: [string, string][] = [
  ['read', 'Read the scan'], ['prepare', 'Units, up direction and thinning'], ['align', 'Place the scan on the model'],
  ['compare', 'Compare every element'], ['pipes', 'Find pipes the drawings do not show'],
  ['extra', 'Find what the model does not have'], ['report', 'Write the validation report'],
];

/** A turn in degrees between -180 and 180, rounded to 0.01 (so 359.999 reads 0.00). */
function turnDeg(r: number): number {
  const t = ((r % 360) + 540) % 360 - 180;
  return (Math.round(t * 100) / 100) || 0;
}

/** What a finished step found, from the check's result. */
function stepSummary(key: string, r: ScanResult): string {
  const a = r.alignment;
  const s = r.summary;
  const n = (v: number) => v.toLocaleString();
  const words: Record<ScanStatus, string> = {
    matches: 'match', deviates: 'off position or size', partial: 'partly seen', missing: 'not found',
    not_scanned: 'outside the scanned area', not_checked: 'not checked',
  };
  switch (key) {
    case 'read':
      return `${n(r.scan.points_in_file)} points read from ${r.scan.filename} (${r.scan.format}${r.scan.colors ? ', with colours' : ''})`;
    case 'prepare':
      return `${UNIT_NAMES[a.units] ?? a.units} (${a.units_reason}); ${a.up.toUpperCase()} is up; ` +
        `${n(r.scan.points_compared)} points kept for the comparison, one per ${Math.round(r.scan.voxel_mm)} mm`;
    case 'align':
      return `${a.quality} fit (${a.method}): turned ${turnDeg(a.rotation_deg).toFixed(2)}°, moved ` +
        `${a.shift_mm.map(v => (v / 1000).toFixed(3)).join(' / ')} m${a.mirrored ? ', mirrored' : ''}; ` +
        `${Math.round(a.within_50mm_share * 100)}% of the points within 50 mm of the model${a.rms_mm != null ? ` (RMS ${a.rms_mm} mm)` : ''}`;
    case 'compare':
      return `${n(s.elements)} elements: ` + SCAN_ORDER.filter(k => s.counts[k]).map(k => `${s.counts[k]} ${words[k]}`).join(', ');
    case 'pipes': {
      const p = s.pipes;
      if (!p || !p.runs) return 'No pipe runs in this scan (or the pipe search was off)';
      const m = p.modelled;
      return `${p.runs} pipe runs (${p.length_m} m) and ${p.fittings} elbows and tees` +
        `${m && m.pipes ? `; ${m.matches ?? 0} of the ${m.pipes} drawn pipes match` : ''}` +
        `${p.not_in_model ? `; ${p.not_in_model} not in the model` : ''}`;
    }
    case 'extra':
      return s.extra_objects ? `${s.extra_objects} object(s) in the scan that the model does not have (outlined in the 3D view)`
        : 'Nothing sizeable in the scan that the model does not have';
    case 'report':
      return 'The validation report, the element list and the pipe list are ready (buttons below)';
  }
  return '';
}

/**
 * The Scan to BIM steps of a check, one row each: live while it runs (from the server's status), and what each step
 * found once it is done (from the result), so the whole process can be followed.
 */
function ScanSteps({ status, result, running }: { status: ScanCheckStatus | null; result: ScanResult | null; running: boolean }) {
  const live = running || status?.state === 'failed' ? status : null;
  /** Placed on the model, not compared: steps 1 to 3 done, 4 to 7 wait for "Compare with the model". */
  const placedOnly = !live && !!result?.preview;
  const rows = SCAN_STEPS.map(([key, label], index) => {
    const st = live?.steps.find(x => x.key === key);
    const waiting = placedOnly && index >= 3;
    const state = live ? (st?.status ?? 'pending') : result && !waiting ? 'done' : 'pending';
    const detail = live ? (state === 'pending' ? '' : st?.detail ?? '') : result && !waiting ? stepSummary(key, result) : '';
    return { key, label: st?.label ?? label, state, detail, fraction: st?.fraction };
  });
  const done = rows.filter(row => row.state === 'done').length;
  const failed = (state: string) => state === 'failed' || state === 'error';
  return (
    <div style={{ display: 'grid', gap: 7, padding: '10px 12px', border: '1px solid var(--line)', borderRadius: 10 }}>
      <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', gap: 8, fontSize: 12 }}>
        <strong>Scan to BIM: the steps</strong>
        <span style={{ color: 'var(--muted)' }}>
          {live ? (running ? (live.preview ? `placing the scan on the model: ${done} of 3 done` : `${done} of ${rows.length} done`) : 'stopped')
            : placedOnly ? `3 of ${rows.length} done: on the model, not compared yet`
              : result ? `all ${rows.length} done${result.seconds ? ` in ${Math.round(result.seconds)} s` : ''}` : ''}
        </span>
      </div>
      {rows.map((row, i) => {
        const tone = row.state === 'done' ? { background: '#16a34a', color: '#fff', border: '1px solid #16a34a' }
          : row.state === 'running' ? { background: 'var(--accent, #22d3ee)', color: '#04222a', border: '1px solid var(--accent, #22d3ee)' }
            : failed(row.state) ? { background: 'transparent', color: 'var(--warn)', border: '1px solid var(--warn)' }
              : { background: 'transparent', color: 'var(--muted)', border: '1px solid var(--line)' };
        return (
          <div key={row.key} style={{ display: 'grid', gridTemplateColumns: '22px 1fr', gap: 8, alignItems: 'start', fontSize: 12,
            opacity: row.state === 'pending' ? 0.55 : 1 }}>
            <span style={{ ...tone, width: 20, height: 20, borderRadius: 10, display: 'inline-flex', alignItems: 'center',
              justifyContent: 'center', fontSize: 11, fontWeight: 700 }}>
              {row.state === 'done' ? '✓' : failed(row.state) ? '!' : i + 1}
            </span>
            <div style={{ display: 'grid', gap: 1 }}>
              <span>
                <strong>{i + 1}. {row.label}</strong>
                {row.state === 'running' ? ` · working${row.fraction ? ` ${Math.round(row.fraction * 100)}%` : '…'}` : ''}
              </span>
              {row.detail && <span style={{ color: failed(row.state) ? 'var(--warn)' : 'var(--muted)' }}>{row.detail}</span>}
            </div>
          </div>
        );
      })}
      {placedOnly && (
        <div style={{ fontSize: 12, color: 'var(--muted)', borderTop: '1px solid var(--line)', paddingTop: 7 }}>
          Next: <strong style={{ color: 'var(--ink)' }}>Compare with the model</strong> checks every element against the
          scan (steps 4 to 7: the colours, the pipes, what the model does not have and the validation report).
        </div>
      )}
      {result && !live && !placedOnly && (
        <div style={{ fontSize: 12, color: 'var(--muted)', borderTop: '1px solid var(--line)', paddingTop: 7 }}>
          Next: <strong style={{ color: 'var(--ink)' }}>BIM export and delivery</strong>. The checked model goes out as IFC
          with the reports, schedules and the delivery package (“Export and delivery” below).
        </div>
      )}
    </div>
  );
}

function ScanCheckPanel({ projectId, data, result, onResult, colours, setColours, points, setPoints, onShowElement, onShowObject, onShowPipe }: {
  projectId: string; data: BuildingResponse; result: ScanResult | null;
  onResult: (scanId: string | null, result: ScanResult | null, fresh?: boolean) => void;
  colours: boolean; setColours: (on: boolean) => void; points: boolean; setPoints: (on: boolean) => void;
  onShowElement: (id: string) => void; onShowObject: (o: ScanExtraObject) => void; onShowPipe: (p: ScanPipe) => void;
}) {
  const [scans, setScans] = useState<ScanRecord[]>([]);
  const [scanId, setScanId] = useState<string | null>(null);
  const [upload, setUpload] = useState<{ name: string; fraction: number } | null>(null);
  const [status, setStatus] = useState<ScanCheckStatus | null>(null);
  const [message, setMessage] = useState('');
  const [units, setUnits] = useState('auto');
  const [alignment, setAlignment] = useState('auto');
  const [tolerance, setTolerance] = useState(30);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [showAllIssues, setShowAllIssues] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const base = `${API}/projects/${projectId}/scans`;
  /** Scans this page asked the server to place on the model (asked once each). */
  const placing = useRef<Set<string>>(new Set());

  const loadResult = async (id: string, fresh = false) => {
    try {
      const response = await fetch(`${base}/${id}/result`, { cache: 'no-cache' });
      if (!response.ok) { onResult(id, null); return; }
      onResult(id, await response.json(), fresh);
    } catch { onResult(id, null); }
  };
  const refresh = async (select?: string) => {
    try {
      const response = await fetch(base);
      const body = await response.json();
      const list: ScanRecord[] = body.scans ?? [];
      setScans(list);
      const pick = select ?? scanId ?? [...list].reverse().find(s => s.check?.state === 'done')?.id ?? list[list.length - 1]?.id ?? null;
      setScanId(pick);
      show(pick, list);
    } catch (err) {
      setMessage(err instanceof Error ? err.message : 'Could not list the scans.');
    }
  };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { refresh(); }, [projectId]);

  /** Show one scan: its check or placement on the model; a scan neither placed nor compared is placed now. */
  const show = (id: string | null, list: ScanRecord[]) => {
    const record = list.find(s => s.id === id);
    if (record?.check?.state === 'done') loadResult(record.id); else onResult(id, null);
    if (record?.check?.state === 'running') poll(record.id);
    if (record && !record.check && !placing.current.has(record.id)) place(record.id);
  };
  /** Place the scan on the model without comparing it (steps 1 to 3), so it shows at once in Scan + model. */
  const place = async (id: string) => {
    placing.current.add(id);
    try {
      const response = await fetch(`${base}/${id}/preview`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ units, alignment }),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(formatDetail(body?.detail) || `Could not place the scan on the model (${response.status}).`);
      setStatus(body);
      refresh(id);
    } catch (err) {
      setMessage(err instanceof Error ? err.message : 'Could not place the scan on the model.');
    }
  };

  const pollTimer = useRef<number | null>(null);
  const polling = useRef<string | null>(null);
  useEffect(() => () => { if (pollTimer.current) window.clearTimeout(pollTimer.current); polling.current = null; }, []);
  const poll = (id: string) => {
    if (polling.current === id) return;          // already followed
    polling.current = id;
    const tick = async () => {
      if (polling.current !== id) return;        // another scan was picked
      try {
        const response = await fetch(`${base}/${id}/check`);
        const body: ScanCheckStatus = await response.json();
        setStatus(body);
        if (body.state === 'running') { pollTimer.current = window.setTimeout(tick, 1500); return; }
        polling.current = null;
        if (body.state === 'done') { await loadResult(id, !body.preview); setMessage(''); }
        if (body.state === 'failed') setMessage(body.error ?? 'The scan check failed.');
        refresh(id);
      } catch {
        pollTimer.current = window.setTimeout(tick, 3000);
      }
    };
    tick();
  };

  const send = (file: File) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `${base}/upload?filename=${encodeURIComponent(file.name)}`);
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = event => { if (event.lengthComputable) setUpload({ name: file.name, fraction: event.loaded / event.total }); };
    xhr.onload = () => {
      setUpload(null);
      if (xhr.status >= 200 && xhr.status < 300) {
        const record = JSON.parse(xhr.responseText) as ScanRecord;
        setMessage('');
        onResult(record.id, null);
        setScanId(record.id);
        place(record.id);
      } else {
        let detail = `Upload failed (${xhr.status}).`;
        try { detail = formatDetail(JSON.parse(xhr.responseText).detail) || detail; } catch { /* keep */ }
        setMessage(detail);
      }
    };
    xhr.onerror = () => { setUpload(null); setMessage('The upload was interrupted.'); };
    setUpload({ name: file.name, fraction: 0 });
    setMessage('');
    xhr.send(file);
  };

  const run = async () => {
    if (!scanId) return;
    setMessage('');
    setStatus(null);
    try {
      const response = await fetch(`${base}/${scanId}/check`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ units, alignment, tolerance_mm: tolerance }),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(formatDetail(body?.detail) || `Request failed (${response.status})`);
      setStatus(body);
      poll(scanId);
    } catch (err) {
      setMessage(err instanceof Error ? err.message : 'Could not start the scan check.');
    }
  };
  const remove = async () => {
    if (!scanId) return;
    setConfirmDelete(false);
    const response = await fetch(`${base}/${scanId}`, { method: 'DELETE' });
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      setMessage(formatDetail(body?.detail) || 'Could not delete the scan.');
      return;
    }
    // show the next scan (the latest one checked) instead of none
    const rest = scans.filter(s => s.id !== scanId);
    const next = [...rest].reverse().find(s => s.check?.state === 'done')?.id ?? rest[rest.length - 1]?.id;
    setScanId(next ?? null);
    setColours(false);                       // the next scan shows see-through, as when it is picked
    onResult(null, null);
    refresh(next);
  };

  const current = scans.find(s => s.id === scanId) ?? null;
  const running = status?.state === 'running' || current?.check?.state === 'running';
  const runningStep = status?.steps.find(s => s.status === 'running');
  const stepIndex = status ? status.steps.findIndex(s => s.status === 'running') : -1;
  const overall = status && stepIndex >= 0 ? (stepIndex + (runningStep?.fraction ?? 0)) / status.steps.length : 0;
  const issues = (result?.elements ?? []).filter(e => e.status === 'deviates' || e.status === 'missing' || e.status === 'partial')
    .sort((a, b) => ['deviates', 'missing', 'partial'].indexOf(a.status) - ['deviates', 'missing', 'partial'].indexOf(b.status));
  const shownIssues = showAllIssues ? issues : issues.slice(0, 12);
  const a = result?.alignment;
  const cell: React.CSSProperties = { padding: '5px 8px', borderBottom: '1px solid var(--line)', verticalAlign: 'top', fontSize: 12 };
  const level = (key: string | null) => (key ? levelText(key, undefined) ?? key : '—');

  return (
    <details className="more" open id="scan-check" data-scans={scans.length}>
      <summary>Scan check: compare the model with a site scan</summary>
      <div className="more-body" style={{ display: 'grid', gap: 12 }}>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
          <input ref={fileRef} id="scan-check-file" type="file" accept=".e57,.las,.laz,.ply,.pcd,.pts,.xyz,.txt,.csv" style={{ display: 'none' }}
            onChange={event => { const f = event.target.files?.[0]; if (f) send(f); event.target.value = ''; }} />
          <button className="primary" onClick={() => fileRef.current?.click()} disabled={!!upload || running}>Upload a scan</button>
          {scans.length > 0 && (
            <select value={scanId ?? ''} onChange={event => { setScanId(event.target.value); setStatus(null); setMessage(''); setColours(false); show(event.target.value, scans); }}
              style={{ padding: '6px 10px', borderRadius: 8, border: '1px solid var(--line)', background: 'var(--surface)', color: 'var(--ink)', maxWidth: 360 }}>
              {scans.map(s => <option key={s.id} value={s.id}>{s.filename} · {formatBytes(s.size_bytes)}{s.check?.state === 'done'
                ? (s.check.preview ? ' · on the model' : ' · checked') : s.check?.state === 'running' ? (s.check.preview ? ' · placing…' : ' · checking…') : ''}</option>)}
            </select>
          )}
          <span style={{ color: 'var(--muted)', fontSize: 12 }}>E57, LAS, LAZ, PLY, PCD, PTS, XYZ (or TXT / CSV with x y z)</span>
        </div>
        {upload && (
          <div style={{ display: 'grid', gap: 4 }}>
            <span style={{ fontSize: 12 }}>Uploading {upload.name}: {Math.round(upload.fraction * 100)}%</span>
            <div style={{ height: 6, borderRadius: 3, background: 'var(--line)' }}>
              <div style={{ width: `${upload.fraction * 100}%`, height: '100%', borderRadius: 3, background: 'var(--accent, #22d3ee)' }} />
            </div>
          </div>
        )}
        {current && (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '8px 14px', alignItems: 'center', fontSize: 12 }}>
            <label>Units <select value={units} onChange={event => setUnits(event.target.value)} style={{ marginLeft: 4 }}>
              <option value="auto">Work them out</option><option value="m">metres</option><option value="mm">millimetres</option>
              <option value="cm">centimetres</option><option value="ft">feet</option><option value="in">inches</option>
            </select></label>
            <label>Placement <select value={alignment} onChange={event => setAlignment(event.target.value)} style={{ marginLeft: 4 }}>
              <option value="auto">Find it automatically</option><option value="as_is">Use the file's coordinates</option>
            </select></label>
            <label>Tolerance <input type="number" min={5} max={200} step={5} value={tolerance}
              onChange={event => setTolerance(Math.min(200, Math.max(5, Number(event.target.value) || 30)))} style={{ width: 64, marginLeft: 4 }} /> mm</label>
            <button className="primary" onClick={run} disabled={running || !!upload}>
              {running ? ((status ? status.preview : current?.check?.preview) ? 'Placing the scan…' : 'Comparing…')
                : result && !result.preview ? 'Compare again' : 'Compare with the model'}</button>
            {!confirmDelete
              ? <button onClick={() => setConfirmDelete(true)} disabled={running} style={lodButton(false)}>Delete this scan</button>
              : <button onClick={remove} style={{ ...lodButton(false), color: 'var(--warn)' }}>Confirm: delete {current.filename}</button>}
          </div>
        )}
        {running && status && (
          <div style={{ display: 'grid', gap: 5 }}>
            <div style={{ height: 6, borderRadius: 3, background: 'var(--line)' }}>
              <div style={{ width: `${Math.max(3, overall * 100)}%`, height: '100%', borderRadius: 3, background: 'var(--accent, #22d3ee)', transition: 'width .6s' }} />
            </div>
            {!runningStep && <span style={{ fontSize: 12, color: 'var(--muted)' }}>Starting…</span>}
          </div>
        )}
        {(running || result || status?.state === 'failed') && (
          <ScanSteps status={status} result={running ? null : result} running={running} />
        )}
        {message && <div className="note warn" style={{ fontSize: 12 }}>{message}</div>}
        {!scans.length && !upload && (
          <div style={{ color: 'var(--muted)', fontSize: 12 }}>
            No scan yet. Upload the laser scan or photogrammetry point cloud of the building: it is placed on the model
            automatically (units, up direction, rotation and position) and shown at once (Scan, Scan + model); “Compare
            with the model” then checks every element against it and writes a validation report. Scans can also be added
            with “Add files” above.
          </div>
        )}
        {result?.preview && a && (
          <>
            <div style={{ ...noteStyle, fontSize: 12, borderColor: a.quality === 'good' ? undefined : 'var(--warn)' }}>
              <strong>On the model, not compared yet.</strong> The scan is shown in the 3D view (Scan, Scan + model).
              {' '}Placement ({a.quality}): {UNIT_NAMES[a.units] ?? a.units}; turned {turnDeg(a.rotation_deg).toFixed(2)}°, shifted
              {' '}{(a.shift_mm[0] / 1000).toFixed(3)} / {(a.shift_mm[1] / 1000).toFixed(3)} / {(a.shift_mm[2] / 1000).toFixed(3)} m
              {a.mirrored ? ', mirrored' : ''}; {Math.round(a.within_50mm_share * 100)}% of the points within 50 mm of the model
              {a.rms_mm != null ? ` (RMS ${a.rms_mm} mm)` : ''}. {result.scan.points_in_file.toLocaleString()} points in
              {' '}{result.scan.filename} ({result.scan.format}).
              {a.quality !== 'good' && ' The scan does not fit the model well: set the units or “Use the file’s coordinates”, then compare.'}
              {' '}<strong>Compare with the model</strong> checks every element against it.
            </div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
              <span style={{ color: 'var(--muted)', fontSize: 12 }}>In the 3D view</span>
              <button onClick={() => setPoints(!points)} style={lodButton(points)}>Show the scan points</button>
            </div>
          </>
        )}
        {result && a && !result.preview && (
          <>
            {current?.check?.model_changed && (
              <div className="note warn" style={{ fontSize: 12 }}>The model has been regenerated since this check: compare again to update it.</div>
            )}
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              {SCAN_ORDER.filter(k => result.summary.counts[k]).map(k => (
                <span key={k} style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12, padding: '3px 10px',
                  borderRadius: 999, border: '1px solid var(--line)' }}>
                  <span style={{ width: 10, height: 10, borderRadius: 3, background: SCAN_COLORS[k] }} />
                  <strong>{result.summary.counts[k]}</strong> {SCAN_LABELS[k]}
                </span>
              ))}
              {result.summary.extra_objects > 0 && (
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12, padding: '3px 10px', borderRadius: 999, border: '1px solid var(--line)' }}>
                  <span style={{ width: 10, height: 10, borderRadius: 3, border: `2px solid ${EXTRA_COLOR}` }} />
                  <strong>{result.summary.extra_objects}</strong> in the scan, not in the model
                </span>
              )}
              {(result.pipes?.length ?? 0) > 0 && (
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12, padding: '3px 10px', borderRadius: 999, border: '1px solid var(--line)' }}>
                  <span style={{ width: 10, height: 10, borderRadius: 5, background: PIPE_COLOR }} />
                  <strong>{result.pipes!.length}</strong> pipes found ({result.summary.pipes?.length_m ?? 0} m)
                </span>
              )}
            </div>
            <div className="model-stats">
              <span><strong>{Math.round(result.summary.verified_share * 100)}%</strong> of the elements seen match</span>
              <span><strong>{result.summary.deviation_mm.median ?? '—'} mm</strong> median distance (95% within {result.summary.deviation_mm.p95 ?? '—'} mm)</span>
              <span><strong>{Math.round(result.summary.scanned_share * 100)}%</strong> of the elements inside the scanned area</span>
              <span>tolerance {result.settings.tolerance_mm} mm</span>
            </div>
            <div style={{ ...noteStyle, fontSize: 12, borderColor: a.quality === 'good' ? undefined : 'var(--warn)' }}>
              <strong>Placement ({a.quality}).</strong>{' '}
              {a.quality === 'good' ? 'The scan sits well on the model.'
                : a.quality === 'fair' ? 'The scan fits only part of the model: check the placement before relying on the results.'
                  : 'The scan does not fit the model well: try “Use the file’s coordinates” or set the units.'}{' '}
              {UNIT_NAMES[a.units] ?? a.units}; turned {turnDeg(a.rotation_deg).toFixed(2)}°, shifted {(a.shift_mm[0] / 1000).toFixed(3)} /{' '}
              {(a.shift_mm[1] / 1000).toFixed(3)} / {(a.shift_mm[2] / 1000).toFixed(3)} m{a.mirrored ? ', mirrored' : ''};{' '}
              {Math.round(a.within_50mm_share * 100)}% of the points within 50 mm of the model{a.rms_mm != null ? ` (RMS ${a.rms_mm} mm)` : ''}.
              {' '}{result.scan.points_in_file.toLocaleString()} points in {result.scan.filename} ({result.scan.format}).
            </div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
              <span style={{ color: 'var(--muted)', fontSize: 12 }}>In the 3D view</span>
              <button onClick={() => setColours(!colours)} style={lodButton(colours)}>Colour elements by result</button>
              <button onClick={() => setPoints(!points)} style={lodButton(points)}>Show the scan points</button>
              {(result.pipes?.length ?? 0) > 0 && (
                <a href={`${base}/${scanId}/pipes.csv`} style={{ ...lodButton(false), textDecoration: 'none' }}>Pipe list (CSV)</a>
              )}
              <span style={{ flex: 1 }} />
              <a href={`${base}/${scanId}/report.html`} target="_blank" rel="noreferrer" style={{ ...lodButton(false), textDecoration: 'none' }}>Open the validation report</a>
              <a href={`${base}/${scanId}/elements.csv`} style={{ ...lodButton(false), textDecoration: 'none' }}>Download CSV</a>
            </div>
            {issues.length > 0 && (
              <div style={{ display: 'grid', gap: 6 }}>
                <strong style={{ fontSize: 13 }}>Elements to look at ({issues.length})</strong>
                <div style={{ maxHeight: 320, overflow: 'auto', border: '1px solid var(--line)', borderRadius: 10 }}>
                  <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                    <tbody>
                      {shownIssues.map(e => (
                        <tr key={e.element_id}>
                          <td style={{ ...cell, whiteSpace: 'nowrap' }}>
                            <span style={{ display: 'inline-block', width: 9, height: 9, borderRadius: 2, marginRight: 6, background: SCAN_COLORS[e.status] }} />
                            {SCAN_LABELS[e.status]}
                          </td>
                          <td style={cell}><strong>{e.title}</strong><div style={{ color: 'var(--muted)' }}>{level(e.level)}</div></td>
                          <td style={cell}>{e.reason}{e.uncertain_geometry ? ' (geometry partly assumed)' : ''}</td>
                          <td style={{ ...cell, textAlign: 'right' }}><button onClick={() => onShowElement(e.element_id)} style={lodButton(false)}>Show</button></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                {issues.length > 12 && (
                  <button onClick={() => setShowAllIssues(v => !v)} style={{ ...lodButton(false), justifySelf: 'start' }}>
                    {showAllIssues ? 'Fewer' : `All ${issues.length}`}
                  </button>
                )}
              </div>
            )}
            {result.extra_objects.length > 0 && (
              <div style={{ display: 'grid', gap: 6 }}>
                <strong style={{ fontSize: 13 }}>In the scan, not in the model ({result.extra_objects.length})</strong>
                <div style={{ maxHeight: 260, overflow: 'auto', border: '1px solid var(--line)', borderRadius: 10 }}>
                  <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                    <tbody>
                      {result.extra_objects.map(o => (
                        <tr key={o.id}>
                          <td style={{ ...cell, whiteSpace: 'nowrap' }}>{o.id.replace('extra-', '#')}</td>
                          <td style={cell}><strong>{o.guess}</strong><div style={{ color: 'var(--muted)' }}>{level(o.level)}{o.room ? ` · ${o.room}` : ''}</div></td>
                          <td style={{ ...cell, whiteSpace: 'nowrap' }}>
                            {(o.size_mm[0] / 1000).toFixed(2)} × {(o.size_mm[1] / 1000).toFixed(2)} × {(o.size_mm[2] / 1000).toFixed(2)} m
                          </td>
                          <td style={{ ...cell, textAlign: 'right' }}><button onClick={() => onShowObject(o)} style={lodButton(false)}>Show</button></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
            {(result.pipes?.length ?? 0) > 0 && (
              <div style={{ display: 'grid', gap: 6 }}>
                <strong style={{ fontSize: 13 }}>Pipes found in the scan ({result.pipes!.length} runs, {result.summary.pipes?.length_m ?? 0} m,
                  {' '}{result.fittings?.length ?? 0} joins inferred)</strong>
                {(result.summary.pipes?.modelled?.pipes ?? 0) > 0 && (
                  <div style={{ fontSize: 12.5 }}>
                    The model's {result.summary.pipes!.modelled!.pipes} pipe runs (from the piping drawings):{' '}
                    {(['matches', 'deviates', 'partial', 'missing', 'not_scanned'] as ScanStatus[])
                      .filter(k => result.summary.pipes!.modelled![k])
                      .map(k => `${result.summary.pipes!.modelled![k]} ${SCAN_LABELS[k].toLowerCase()}`).join(', ')}.
                    {' '}<strong>{result.summary.pipes?.not_in_model ?? 0}</strong> run(s) found in the scan are not in the model.
                  </div>
                )}
                <div style={{ color: 'var(--muted)', fontSize: 11.5 }}>
                  {Object.entries(result.summary.pipes?.by_size ?? {}).sort((x, y) => y[1].length_m - x[1].length_m)
                    .map(([size, v]) => `${size}: ${v.runs} × ${v.length_m} m`).join(' · ')}
                </div>
                <div style={{ maxHeight: 260, overflow: 'auto', border: '1px solid var(--line)', borderRadius: 10 }}>
                  <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                    <tbody>
                      {result.pipes!.map(p => (
                        <tr key={p.id}>
                          <td style={{ ...cell, whiteSpace: 'nowrap' }}>
                            <span style={{ display: 'inline-block', width: 9, height: 9, borderRadius: 5, marginRight: 6, background: PIPE_COLOR }} />
                            {p.id.replace('pipe-', '#')}
                          </td>
                          <td style={cell}><strong>{p.nominal}</strong><div style={{ color: 'var(--muted)' }}>Ø {p.diameter_mm.toFixed(0)} mm</div></td>
                          <td style={cell}>
                            {p.orientation === 'vertical' ? 'Vertical' : p.orientation === 'falling' ? `Falling ${p.slope_pct} %` : 'Level'}
                            <div style={{ color: 'var(--muted)' }}>{level(p.level)}{p.connects_to.length ? ` · to ${p.connects_to.join(', ')}` : ''}</div>
                            <div style={{ color: p.model_element ? 'var(--muted)' : '#22d3ee' }}>
                              {p.model_element ? `in the model (${Math.round(p.model_offset_mm ?? 0)} mm off)` : 'not in the model'}</div>
                          </td>
                          <td style={{ ...cell, whiteSpace: 'nowrap' }}>
                            {(p.length_mm / 1000).toFixed(2)} m<div style={{ color: 'var(--muted)' }}>{Math.round(p.observed_fraction * 100)}% seen · {p.confidence}</div>
                          </td>
                          <td style={{ ...cell, textAlign: 'right' }}><button onClick={() => onShowPipe(p)} style={lodButton(false)}>Show</button></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
            <div style={{ color: 'var(--muted)', fontSize: 11.5 }}>
              Missing means the area around the element was scanned but the element shows no points: it may also be hidden
              behind furniture or storage. Typical room furniture the model adds is not checked. Checked {new Date(result.created_at).toLocaleString()}.
            </div>
          </>
        )}
      </div>
    </details>
  );
}

// ─────────────────────────── Phase 11: BIM export and delivery

type DeliveryJob = {
  id: string; kind: 'package' | 'save'; state: 'running' | 'done' | 'failed'; progress: number; detail: string;
  file: string | null; size_bytes: number | null; error: string | null; started_at: string; finished_at: string | null;
  options: { lod?: number; schemas?: string[]; sources?: string };
};

/** A background job of the project (a delivery package, a project file): the latest one, polled while it runs. */
function useDeliveryJob(projectId: string, kind: 'package' | 'save') {
  const [job, setJob] = useState<DeliveryJob | null>(null);
  const timer = useRef(0);
  const base = `${API}/projects/${projectId}`;
  const poll = (id: string) => {
    window.clearTimeout(timer.current);
    const tick = async () => {
      try {
        const response = await fetch(`${base}/jobs/${id}`);
        if (!response.ok) return;
        const next: DeliveryJob = await response.json();
        setJob(next);
        if (next.state === 'running') timer.current = window.setTimeout(tick, 1000);
      } catch {
        timer.current = window.setTimeout(tick, 2500);
      }
    };
    tick();
  };
  useEffect(() => {
    let live = true;
    fetch(`${base}/jobs?kind=${kind}`).then(r => (r.ok ? r.json() : null)).then(body => {
      const last: DeliveryJob | undefined = body?.jobs?.[0];
      if (!live || !last) return;
      setJob(last);
      if (last.state === 'running') poll(last.id);
    }).catch(() => undefined);
    return () => { live = false; window.clearTimeout(timer.current); };
  }, [projectId, kind]);
  const start = async (url: string, body: unknown) => {
    const response = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body ?? {}) });
    const next = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(formatDetail(next.detail) || `Failed (${response.status})`);
    setJob(next);
    poll(next.id);
  };
  return { job, start };
}

/** Fetch a file the server makes on request and hand it to the browser as a download; returns its name. */
async function downloadFrom(url: string, fallback: string): Promise<string> {
  const response = await fetch(url);
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(formatDetail(body.detail) || `Failed (${response.status})`);
  }
  const blob = await response.blob();
  const header = response.headers.get('Content-Disposition') ?? '';
  const match = /filename\*=UTF-8''([^;]+)/.exec(header) ?? /filename="([^"]+)"/.exec(header);
  const name = match ? decodeURIComponent(match[1]) : fallback;
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(link.href), 60000);
  return `${name} (${formatBytes(blob.size)})`;
}

function JobProgress({ job, base, label }: { job: DeliveryJob | null; base: string; label: string }) {
  if (!job) return null;
  if (job.state === 'running') {
    return (
      <div style={{ display: 'grid', gap: 4 }}>
        <div style={{ height: 6, borderRadius: 3, background: 'var(--line)' }}>
          <div style={{ width: `${Math.max(3, job.progress * 100)}%`, height: '100%', borderRadius: 3,
            background: 'var(--accent, #22d3ee)', transition: 'width .6s' }} />
        </div>
        <span style={{ fontSize: 12, color: 'var(--muted)' }}>{job.detail} ({Math.round(job.progress * 100)}%)</span>
      </div>
    );
  }
  if (job.state === 'failed') return <div className="note warn" style={{ fontSize: 12 }}>{label} failed: {job.error}</div>;
  const when = job.finished_at ? new Date(job.finished_at).toLocaleString() : '';
  return (
    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px 12px', alignItems: 'center', fontSize: 12 }}>
      <a className="primary" href={`${base}/jobs/${job.id}/download`} download={job.file ?? undefined}
        style={{ ...lodButton(true), textDecoration: 'none' }}>Download {job.file}</a>
      <span style={{ color: 'var(--muted)' }}>{job.size_bytes != null ? formatBytes(job.size_bytes) : ''} · made {when}</span>
    </div>
  );
}

/**
 * Phase 11: the model as IFC (for Revit and any BIM software), the project and component reports, the delivery
 * package (model + reports + source references) and the project file to save and reopen the project.
 */
function DeliveryPanel({ projectId, lod: viewLod }: { projectId: string; lod: LOD }) {
  const [lod, setLod] = useState<LOD>(viewLod);
  useEffect(() => setLod(viewLod), [viewLod]);
  const [schema, setSchema] = useState<'IFC4' | 'IFC2X3'>('IFC4');
  const [rooms, setRooms] = useState(true);
  const [furniture, setFurniture] = useState(true);
  const [bothSchemas, setBothSchemas] = useState(true);
  const [sources, setSources] = useState<'used' | 'all' | 'none'>('used');
  const [busy, setBusy] = useState('');
  const [done, setDone] = useState('');
  const [message, setMessage] = useState('');
  const pkg = useDeliveryJob(projectId, 'package');
  const save = useDeliveryJob(projectId, 'save');
  const base = `${API}/projects/${projectId}`;
  const query = `lod=${lod}&rooms=${rooms}&furniture=${furniture}`;

  const fetchFile = async (what: string, url: string, fallback: string) => {
    setBusy(what); setMessage(''); setDone('');
    try { setDone(`Downloaded ${await downloadFrom(url, fallback)}`); }
    catch (err) { setMessage(err instanceof Error ? err.message : String(err)); }
    finally { setBusy(''); }
  };
  const startPackage = async () => {
    setMessage('');
    try {
      await pkg.start(`${base}/export/package`, { lod: Number(lod), schemas: bothSchemas ? ['IFC4', 'IFC2X3'] : [schema],
        rooms, furniture, sources });
    } catch (err) { setMessage(err instanceof Error ? err.message : String(err)); }
  };
  const startSave = async () => {
    setMessage('');
    try { await save.start(`${base}/save`, {}); }
    catch (err) { setMessage(err instanceof Error ? err.message : String(err)); }
  };
  const small = { fontSize: 12, color: 'var(--muted)' } as const;
  const section = { display: 'grid', gap: 8, paddingTop: 10, borderTop: '1px solid var(--line)' } as const;

  return (
    <details className="more" open>
      <summary>Export and delivery: IFC for Revit and other BIM software, reports, delivery package</summary>
      <div className="more-body" style={{ display: 'grid', gap: 12 }}>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '8px 14px', alignItems: 'center', fontSize: 12 }}>
          <span style={{ display: 'inline-flex', gap: 4, alignItems: 'center' }}>LOD
            {LODS.map(l => <button key={l} onClick={() => setLod(l)} style={lodButton(l === lod)}>{l}</button>)}
          </span>
          <label>Format <select value={schema} onChange={event => setSchema(event.target.value as 'IFC4' | 'IFC2X3')} style={{ marginLeft: 4 }}>
            <option value="IFC4">IFC4 (Revit 2022+, current software)</option>
            <option value="IFC2X3">IFC2x3 (older Revit and viewers)</option>
          </select></label>
          <label><input type="checkbox" checked={rooms} onChange={event => setRooms(event.target.checked)} /> Rooms as spaces</label>
          <label><input type="checkbox" checked={furniture} onChange={event => setFurniture(event.target.checked)} /> Furniture and equipment (LOD 500)</label>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
          <button className="primary" disabled={!!busy}
            onClick={() => fetchFile('ifc', `${base}/export/ifc?${query}&schema=${schema}`, `model-LOD${lod}-${schema}.ifc`)}>
            {busy === 'ifc' ? 'Writing the IFC…' : `Download IFC (${schema === 'IFC4' ? 'IFC4' : 'IFC2x3'}, LOD ${lod})`}</button>
          <a href={`${base}/export/report.html?lod=${lod}`} target="_blank" rel="noreferrer"
            style={{ ...lodButton(false), textDecoration: 'none' }}>Project report</a>
          <button disabled={!!busy} style={lodButton(false)}
            onClick={() => fetchFile('csv', `${base}/export/components.csv?lod=${lod}`, `components-LOD${lod}.csv`)}>
            {busy === 'csv' ? 'Preparing…' : 'Component schedule (CSV)'}</button>
        </div>
        {done && <div style={small}>{done}</div>}
        {message && <div className="note warn" style={{ fontSize: 12 }}>{message}</div>}
        <div style={small}>
          The IFC opens in Revit (File › Open › IFC, or Insert › Link IFC), Archicad, Tekla, Navisworks, Solibri and any
          IFC viewer. Each element keeps the same GlobalId in every export and carries where it came from (drawing, CAD
          layer, handle) in its <em>Innoclique_Source</em> properties. The project report opens in a new tab: print it
          to save a PDF.
        </div>

        <div style={section}>
          <strong style={{ fontSize: 13 }}>Delivery package</strong>
          <span style={small}>One ZIP with the IFC model, the project report, component, door, window and room schedules,
            the scan check reports, a list of every source drawing with what it was used for and its checksum, and a
            manifest.</span>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '8px 14px', alignItems: 'center', fontSize: 12 }}>
            <label><input type="checkbox" checked={bothSchemas} onChange={event => setBothSchemas(event.target.checked)} /> Both IFC4 and IFC2x3</label>
            <label>Source drawings <select value={sources} onChange={event => setSources(event.target.value as 'used' | 'all' | 'none')} style={{ marginLeft: 4 }}>
              <option value="used">include the ones the model was built from</option>
              <option value="all">include every uploaded drawing</option>
              <option value="none">list them only</option>
            </select></label>
            <button className="primary" onClick={startPackage} disabled={pkg.job?.state === 'running'}>
              {pkg.job?.state === 'running' ? 'Building…' : `Build delivery package (LOD ${lod})`}</button>
          </div>
          <JobProgress job={pkg.job} base={base} label="The delivery package" />
        </div>

        <div style={section}>
          <strong style={{ fontSize: 13 }}>Project file</strong>
          <span style={small}>Save the whole project (drawings, CAD and IFC files, scans and the work done on them) as one
            file, to keep it or to continue on another computer. Open it again with “Open a saved project” at the top of
            the page.</span>
          <div>
            <button onClick={startSave} disabled={save.job?.state === 'running'} style={lodButton(false)}>
              {save.job?.state === 'running' ? 'Saving…' : 'Save project file'}</button>
          </div>
          <JobProgress job={save.job} base={base} label="Saving the project" />
        </div>
      </div>
    </details>
  );
}

function ArchiveIcon({ size = 15 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2}
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="2" y="3" width="20" height="5" rx="1" /><path d="M4 8v11a2 2 0 0 0 2 2h2" />
      <path d="M20 8v11a2 2 0 0 1-2 2h-2" /><path d="m9 15 3-3 3 3" /><path d="M12 12v9" />
    </svg>
  );
}

/** Under the upload card's tabs: open a project saved with "Save project file" (a .innoclique.zip) as a new project. */
export function OpenSavedProject() {
  const input = useRef<HTMLInputElement>(null);
  const [state, setState] = useState<{ name: string; fraction: number } | null>(null);
  const [error, setError] = useState('');
  const send = (file: File) => {
    setError('');
    setState({ name: file.name, fraction: 0 });
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `${API}/projects/open?filename=${encodeURIComponent(file.name)}`);
    xhr.setRequestHeader('Content-Type', 'application/zip');
    xhr.upload.onprogress = event => {
      if (event.lengthComputable) setState({ name: file.name, fraction: event.loaded / event.total });
    };
    xhr.onload = () => {
      let body: { project_id?: string; detail?: unknown } = {};
      try { body = JSON.parse(xhr.responseText); } catch { /* not JSON */ }
      if (xhr.status >= 200 && xhr.status < 300 && body.project_id) {
        window.location.href = `${window.location.pathname}?project=${body.project_id}`;
      } else {
        setState(null);
        setError(formatDetail(body.detail) || `Could not open the project (${xhr.status}).`);
      }
    };
    xhr.onerror = () => { setState(null); setError('Could not reach the server.'); };
    xhr.send(file);
  };
  return (
    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 8px', alignItems: 'center', fontSize: 12,
      margin: '0 0 12px', color: 'var(--muted)' }}>
      <input ref={input} type="file" accept=".zip,.innoclique" style={{ display: 'none' }}
        onChange={event => { const f = event.target.files?.[0]; if (f) send(f); event.target.value = ''; }} />
      <button type="button" disabled={!!state} onClick={() => input.current?.click()}
        title="Open a project saved with “Save project file” under the 3D model (a .innoclique.zip file)"
        style={{ background: 'none', border: 'none', padding: 0, cursor: state ? 'default' : 'pointer', fontSize: 12,
          fontWeight: 600, color: 'var(--accent, #22d3ee)', display: 'inline-flex', gap: 6, alignItems: 'center' }}>
        <ArchiveIcon size={14} />
        {state ? (state.fraction < 1 ? `Uploading ${state.name}: ${Math.round(state.fraction * 100)}%`
          : `Opening ${state.name}…`) : 'Open a saved project file'}
      </button>
      {!state && <span>(.innoclique.zip)</span>}
      {error && <span role="alert" style={{ color: 'var(--warn, #f59e0b)', flexBasis: '100%' }}>{error}</span>}
    </div>
  );
}

function BuildingView({ projectId }: { projectId: string }) {
  const [data, setData] = useState<BuildingResponse | null>(null);
  const [error, setError] = useState('');
  const [reload, setReload] = useState(0);
  const [generating, setGenerating] = useState(false);
  const [runReport, setRunReport] = useState<string[]>([]);

  async function generateAll() {
    setGenerating(true);
    setRunReport([]);
    try {
      const response = await fetch(`${API}/projects/${projectId}/model/building/generate`, { method: 'POST' });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(formatDetail(body?.detail) || `Request failed (${response.status})`);
      setRunReport((body.plans ?? []).map((plan: { drawing_title: string; status: string; confirmed_walls?: number; confirmed_hatch_walls?: number; confirmed_columns?: number; failed?: number; reason?: string }) =>
        plan.status === 'generated'
          ? `${plan.drawing_title}: ${(plan.confirmed_walls ?? 0) + (plan.confirmed_hatch_walls ?? 0)} wall(s), ${plan.confirmed_columns ?? 0} column(s) built${plan.failed ? `, ${plan.failed} failed checks` : ''}`
          : `${plan.drawing_title}: ${plan.reason}`));
      setReload(n => n + 1);
    } catch (err) {
      setRunReport([err instanceof Error ? err.message : 'Generation failed.']);
    } finally {
      setGenerating(false);
    }
  }
  // A project opens on its finished look (LOD 500); the simpler levels are one click away.
  const [lod, setLod] = useState<LOD>('500');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [hoveredId, setHoveredId] = useState<string | null>(null);
  const [colorBy, setColorBy] = useState<Look>('realistic');
  const [showRooms, setShowRooms] = useState(true);
  const [showRoof, setShowRoof] = useState(true);
  const [showFurniture, setShowFurniture] = useState(true);
  const [showTags, setShowTags] = useState(false);
  // Phase 9: hide / isolate, dimension lines, the Elements panel and Compare.
  const [hiddenIds, setHiddenIds] = useState<Set<string>>(new Set());
  const [hiddenCats, setHiddenCats] = useState<Set<string>>(new Set());
  const [isolation, setIsolation] = useState<Isolation | null>(null);
  const [showDims, setShowDims] = useState(true);
  const [compare, setCompare] = useState<{ a: LOD; b: LOD } | null>(null);
  const [highlightNew, setHighlightNew] = useState(true);
  const [panelOpen, setPanelOpen] = useState(false);
  const zoomRef = useRef<ZoomTo | null>(null);
  const spareFocusRef = useRef<((p: THREE.Vector3) => void) | null>(null);
  const spareRoomRef = useRef<((eye: THREE.Vector3, look: THREE.Vector3) => void) | null>(null);
  const cameraLink = useRef<CameraLink>({ owner: null, pos: new THREE.Vector3(), target: new THREE.Vector3(), stamp: 0, seen: {} });
  // Phase 10: the scan check shown on the model
  const [scanResult, setScanResult] = useState<ScanResult | null>(null);
  const [scanId, setScanId] = useState<string | null>(null);
  const [scanColours, setScanColours] = useState(false);
  // Scan / Scan + model / Model (the scan's points are shown in the first two)
  const [scanView, setScanView] = useState<ScanView>('model');
  const scanPoints = scanView !== 'model';
  const setScanPoints = (on: boolean) => setScanView(on ? 'both' : 'model');
  const [scanCloud, setScanCloud] = useState<Float32Array | null>(null);
  const [preset, setPreset] = useState<ViewPreset>('overview');
  const [presetNonce, setPresetNonce] = useState(0);
  const focusRef = useRef<((p: THREE.Vector3) => void) | null>(null);
  const roomRef = useRef<((eye: THREE.Vector3, look: THREE.Vector3) => void) | null>(null);
  const [roomView, setRoomView] = useState<{ room: RoomLabel; restore: { hidden: Set<string>; showRoof: boolean } } | null>(null);
  // In Compare the left view leads a camera move, so both views end up on the same view.
  const goTo = (view: ViewPreset) => { cameraLink.current.owner = 'a'; setRoomView(null); setPreset(view); setPresetNonce(n => n + 1); };
  const [hidden, setHidden] = useState<Set<string>>(new Set());

  const floors = useMemo(
    () => [...(data?.storeys ?? [])].sort((a, b) => a.base_elevation_mm - b.base_elevation_mm), [data]);
  // A model may build its roof as a plain slab (an IFC 'Roof slab' without its roof type): a slab of the top
  // floor standing 2 m or more above that floor's level is its roof, so it lifts off like any roof.
  const roofSlabs = useMemo(() => {
    const top = floors[floors.length - 1];
    if (!top) return new Set<string>();
    return new Set((data?.elements ?? [])
      .filter(e => e.element_type === 'slab' && e.storey.placement_id === top.placement_id
        && Math.min(...e.mesh.vertices.map(v => v[2])) >= top.base_elevation_mm + 2000)
      .map(e => e.element_id));
  }, [data, floors]);
  // The picked floor: every floor above it is hidden, so it is seen from above with its rooms and furniture.
  const pickedFloor = useMemo(() => {
    if (!hidden.size) return 'all';
    const index = floors.findIndex((f, i) => !hidden.has(f.placement_id)
      && floors.slice(i + 1).every(above => hidden.has(above.placement_id))
      && floors.slice(0, i).every(below => !hidden.has(below.placement_id)));
    return index >= 0 && index < floors.length - 1 ? floors[index].placement_id : 'custom';
  }, [floors, hidden]);
  const pickFloor = (placementId: string) => {
    if (placementId === 'all') {
      setHidden(new Set());
      setShowRoof(true);
      return;
    }
    const index = floors.findIndex(f => f.placement_id === placementId);
    setHidden(new Set(floors.slice(index + 1).map(f => f.placement_id)));
    if (index === floors.length - 1) setShowRoof(false);     // the top floor: lift its roof off
    goTo('interior');
  };
  // Walk into a room: stand at eye height a little in from one end of its longer side, facing the other end.
  // Every floor comes back on, so the floor above is its ceiling.
  const enterRoom = (room: RoomLabel) => {
    const [x, y, floorZ] = room.position_mm;
    const [b0, b1, b2, b3] = room.bounds_mm ?? [x - 1000, y - 1000, x + 1000, y + 1000];
    const alongX = b2 - b0 >= b3 - b1;
    const back = (span: number) => Math.min(Math.max(500, span * 0.1), span / 2);
    const eyeMm = alongX ? [b0 + back(b2 - b0), (b1 + b3) / 2, floorZ + 1600] : [(b0 + b2) / 2, b1 + back(b3 - b1), floorZ + 1600];
    const lookMm = alongX ? [b2, (b1 + b3) / 2, floorZ + 1300] : [(b0 + b2) / 2, b3, floorZ + 1300];
    setRoomView({ room, restore: { hidden: new Set(hidden), showRoof } });
    setHidden(new Set());
    setShowRoof(true);
    setSelectedId(null);
    roomRef.current?.(new THREE.Vector3(...toThree(eyeMm)), new THREE.Vector3(...toThree(lookMm)));
  };
  const leaveRoom = () => {
    if (!roomView) return;
    const { hidden: before, showRoof: roofBefore } = roomView.restore;
    setHidden(before);
    setShowRoof(roofBefore);
    goTo(before.size || !roofBefore ? 'interior' : 'overview');
  };
  const toggleStorey = (placementId: string) => setHidden(prev => {
    const next = new Set(prev);
    if (next.has(placementId)) next.delete(placementId); else next.add(placementId);
    return next;
  });

  // A Generate run is in progress and the server sent the model built before it (reloaded when the run ends).
  const [updating, setUpdating] = useState(false);
  useEffect(() => {
    let cancelled = false;
    setData(null);
    setError('');
    fetch(`${API}/projects/${projectId}/model/building`)
      .then(async response => {
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(formatDetail(body?.detail) || `Request failed (${response.status})`);
        if (!cancelled) {
          setUpdating(response.headers.get('X-Model-Updating') === '1');
          setData(body as BuildingResponse);
        }
      })
      .catch(err => { if (!cancelled) setError(err instanceof Error ? err.message : 'Could not load the building.'); });
    return () => { cancelled = true; };
  }, [projectId, reload]);

  /** The elements drawn at one level of detail: its LOD range, the floors shown, Roof / Furniture, Hide / Isolate. */
  const visibleAt = (level: LOD) => (data?.elements ?? []).filter(
    e => Number(level) >= minLod(e) && Number(level) <= (e.lod?.maximum_lod ?? 500)
      && !hidden.has(e.storey.placement_id)
      && !(Number(level) >= 300 && !showRoof && (ROOF_TYPES.has(e.element_type ?? '') || e.wall_type === 'gable'
        || roofSlabs.has(e.element_id)))
      && !(!showFurniture && e.element_type === 'furniture')
      && shownByUser(e, hiddenIds, hiddenCats, isolation));
  /* eslint-disable react-hooks/exhaustive-deps */
  const visible = useMemo(() => visibleAt(lod),
    [data, lod, hidden, showRoof, showFurniture, roofSlabs, hiddenIds, hiddenCats, isolation]);
  const visibleA = useMemo(() => (compare ? visibleAt(compare.a) : []),
    [data, compare, hidden, showRoof, showFurniture, roofSlabs, hiddenIds, hiddenCats, isolation]);
  const visibleB = useMemo(() => (compare ? visibleAt(compare.b) : []),
    [data, compare, hidden, showRoof, showFurniture, roofSlabs, hiddenIds, hiddenCats, isolation]);
  /* eslint-enable react-hooks/exhaustive-deps */
  /** Compare: the elements only the right-hand view draws. */
  const addedInB = useMemo(() => {
    if (!compare) return null;
    const inA = new Set(visibleA.map(e => e.element_id));
    return new Set(visibleB.filter(e => !inA.has(e.element_id)).map(e => e.element_id));
  }, [compare, visibleA, visibleB]);
  /** Each group's element count at this level of detail on the floors shown (the Elements panel). */
  const groupCounts = useMemo(() => {
    const out: Record<string, number> = {};
    (data?.elements ?? []).forEach(e => {
      if (Number(lod) < minLod(e) || Number(lod) > (e.lod?.maximum_lod ?? 500) || hidden.has(e.storey.placement_id)) return;
      const key = categoryOf(e as any);
      out[key] = (out[key] ?? 0) + 1;
    });
    (data?.slabs ?? []).forEach(slab => {
      if (Number(lod) < slab.lod.minimum_lod || [...hidden].some(pid => slab.element_id.startsWith(`slab:${pid}:`))) return;
      const key = slab.role === 'roof' ? 'roof' : 'slabs';
      out[key] = (out[key] ?? 0) + 1;
    });
    return out;
  }, [data, lod, hidden]);

  const showAll = () => { setHiddenIds(new Set()); setHiddenCats(new Set()); setIsolation(null); };
  const zoomTo = (element: BuildingElement) => {
    const box = orientedBox(element.mesh?.vertices, element.opening?.axis ?? null);
    cameraLink.current.owner = 'a';
    const face: [number, number] | null = element.opening ? (element.opening.axis === 'v' ? [1, 0] : [0, 1]) : null;
    if (box) zoomRef.current?.([box.centre[0], box.centre[1], (box.z0 + box.z1) / 2], Math.max(box.length, box.width, box.z1 - box.z0), face);
  };
  const hideElement = (element: BuildingElement) => {
    setHiddenIds(prev => new Set(prev).add(element.element_id));
    setSelectedId(null);
  };
  const isolateElement = (element: BuildingElement) => {
    setIsolation({ label: elementTitle(element), ids: new Set([element.element_id]) });
    setTimeout(() => zoomTo(element), 50);
  };
  const toggleGroup = (key: string) => setHiddenCats(prev => {
    const next = new Set(prev);
    if (next.has(key)) next.delete(key); else next.add(key);
    return next;
  });
  const isolateGroup = (key: string) => {
    setHiddenCats(prev => { const next = new Set(prev); next.delete(key); return next; });
    setIsolation(prev => (prev?.cats?.has(key) && prev.cats.size === 1 ? null : { label: categoryLabel(key), cats: new Set([key]) }));
  };
  /** Find / asset register: open the element's floor, make sure nothing hides it, select it and go to it. */
  const showElement = (element: BuildingElement) => {
    if (!shownByUser(element, hiddenIds, hiddenCats, isolation)) {
      setHiddenIds(prev => { const next = new Set(prev); next.delete(element.element_id); return next; });
      setHiddenCats(prev => { const next = new Set(prev); next.delete(categoryOf(element as any)); return next; });
      setIsolation(null);
    }
    if (Number(lod) < minLod(element)) setLod('500');
    pickFloor(element.storey.placement_id);
    setSelectedId(element.element_id);
    setTimeout(() => zoomTo(element), 1100);
  };
  const toggleCompare = () => {
    if (compare) { setCompare(null); return; }
    setRoomView(null);
    cameraLink.current.owner = 'a';      // the right view starts on the left one's view
    const order = LODS.indexOf(lod);
    setCompare(lod === '100' ? { a: '100', b: '300' } : { a: LODS[Math.max(0, order - 2)], b: lod });
  };
  // The scan check on the model: each element's result and colour, the scan points (fetched when first shown).
  const scanByElement = useMemo(() => {
    const map: Record<string, ScanElementResult> = {};
    (scanResult?.elements ?? []).forEach(e => { map[e.element_id] = e; });
    return map;
  }, [scanResult]);
  const scanTint = useMemo(() => {
    if (!scanResult || !scanColours) return null;
    const map: Record<string, string> = {};
    scanResult.elements.forEach(e => { map[e.element_id] = SCAN_COLORS[e.status]; });
    return map;
  }, [scanResult, scanColours]);
  useEffect(() => { setScanCloud(null); }, [scanId, scanResult]);
  useEffect(() => {
    if (!scanPoints || !scanId || !scanResult || scanCloud) return;
    let cancelled = false;
    fetch(`${API}/projects/${projectId}/scans/${scanId}/points.bin`, { cache: 'no-cache' })
      .then(response => (response.ok ? response.arrayBuffer() : null))
      .then(buffer => { if (!cancelled && buffer) setScanCloud(new Float32Array(buffer)); })
      .catch(() => undefined);
    return () => { cancelled = true; };
  }, [scanPoints, scanId, scanResult, scanCloud, projectId]);
  /** Height bands of the floors hidden in the view: their scan points and objects are hidden too. */
  const hiddenBands = useMemo<[number, number][]>(() => {
    const sorted = [...(data?.storeys ?? [])].sort((a, b) => a.base_elevation_mm - b.base_elevation_mm);
    return sorted.flatMap((s, i): [number, number][] => (hidden.has(s.placement_id)
      ? [[s.base_elevation_mm - 50, i + 1 < sorted.length ? sorted[i + 1].base_elevation_mm - 50
        : s.base_elevation_mm + (s.storey_height_mm ?? 3000) + 3000]] : []));
  }, [data, hidden]);
  const planFlip = (data as any)?.coordinate_system?.y_axis === 'plan down' ? -1 : 1;
  const sv = useScanView({ projectId, scanId, scanResult, data, scanView, setScanView, selectedId, setSelectedId, pickFloor,
    zoomRef, cameraLink, planFlip, showElement: id => showScanElement(id) });
  const showScanElement = (id: string) => {
    const element = (data?.elements ?? []).find(e => e.element_id === id);
    if (element) showElement(element);
  };
  const showScanObject = (o: ScanExtraObject) => {
    const storey = (data?.storeys ?? []).find(s => s.base_level_key === o.level);
    if (storey) pickFloor(storey.placement_id);
    setScanColours(true);
    cameraLink.current.owner = 'a';
    const centre = [o.centre_mm[0], o.centre_mm[1] * planFlip, o.centre_mm[2]];
    window.setTimeout(() => zoomRef.current?.(centre, Math.max(o.size_mm[0], o.size_mm[1], o.size_mm[2], 1500), null), storey ? 1100 : 50);
  };

  // Keys while the model is on screen: F zoom to, H hide, I isolate the selected element; U show all; Esc deselect.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && (/^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName) || target.isContentEditable)) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const element = (data?.elements ?? []).find(e => e.element_id === selectedId);
      const key = event.key.toLowerCase();
      if (key === 'escape') {
        if (roomView) return;
        if (sv.pickedPipe) { sv.setPickedPipe(null); return; }
        if (panelOpen) setPanelOpen(false); else setSelectedId(null);
      } else if (key === 'u') showAll();
      else if (element && key === 'h') hideElement(element);
      else if (element && key === 'i') isolateElement(element);
      else if (element && key === 'f') zoomTo(element);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, selectedId, roomView, panelOpen, hiddenIds, hiddenCats, isolation, sv.pickedPipe]);
  useEffect(() => {
    if (!roomView) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') leaveRoom(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [roomView]);
  useEffect(() => { setRoomView(null); }, [lod]);
  const furnitureCount = useMemo(() => (data?.elements ?? []).filter(e => e.element_type === 'furniture').length, [data]);
  const hasRoof = useMemo(
    () => (data?.elements ?? []).some(e => ROOF_TYPES.has(e.element_type ?? '')) || roofSlabs.size > 0
      || (data?.slabs ?? []).some(slab => slab.role === 'roof' || slab.role === 'ceiling'),
    [data, roofSlabs],
  );
  const topFloorHidden = floors.length > 0 && hidden.has(floors[floors.length - 1].placement_id);
  const roofOff = !showRoof || !hasRoof || topFloorHidden;
  // Room names from LOD 300 (the design model names its rooms); they stand inside, so the roof comes off.
  const roomsVisible = Number(lod) >= 300 && showRooms && roofOff;

  // Room names for one storey at a time (the highest one shown), so floors do not overlap.
  const roomStorey = useMemo(() => {
    const shown = (data?.storeys ?? []).filter(s => !hidden.has(s.placement_id));
    return shown.length ? shown.reduce((a, b) => (b.base_elevation_mm > a.base_elevation_mm ? b : a)).placement_id : null;
  }, [data, hidden]);

  const storeyCentre = useMemo(() => storeyCentres(data?.elements ?? []), [data]);
  const storeyColor = useMemo(() => {
    const map: Record<string, string> = {};
    (data?.storeys ?? []).forEach((s, i) => { map[s.placement_id] = STOREY_COLORS[i % STOREY_COLORS.length]; });
    return map;
  }, [data]);

  const legend = useMemo(() => {
    const counts = new Map<string, number>();
    visible.forEach(e => {
      const key = colorBy === 'storey' ? e.storey.placement_id
        : e.element_type === 'furniture' ? 'furniture' : (e.component ?? 'wall');
      counts.set(key, (counts.get(key) ?? 0) + 1);
    });
    return [...counts.entries()].map(([key, count]) => {
      const storey = data?.storeys.find(s => s.placement_id === key);
      return {
        key,
        label: colorBy === 'storey'
          ? `${storey?.base_level_key ?? key} · ${(storey?.drawing_title ?? '').replace(/^.*?(ARC-\d+).*$/, '$1')}`
          : key,
        color: colorBy === 'storey' ? storeyColor[key] : componentColor(key),
        count,
      };
    }).sort((a, b) => b.count - a.count).concat(
      visible.some(e => e.review_flags?.length)
        ? [{ key: 'review', label: 'column to review (isolated)', color: REVIEW,
             count: visible.filter(e => e.review_flags?.length).length }]
        : [],
    );
  }, [visible, colorBy, data, storeyColor]);

  const levelMarkers = useMemo(() => {
    const xs = (data?.elements ?? []).flatMap(e => e.mesh.vertices.map(v => v[0]));
    const ys = (data?.elements ?? []).flatMap(e => e.mesh.vertices.map(v => v[1]));
    if (!xs.length) return [];
    const x = maxOf(xs) + 3000;
    const y = minOf(ys);
    return (data?.storeys ?? [])
      .filter(s => !hidden.has(s.placement_id))
      .map(s => ({
        key: s.placement_id,
        label: `${s.base_level_key.split('@')[0]} ${elevation(s.base_elevation_mm)}`,
        position: toThree([x, y, s.base_elevation_mm]),
      }));
  }, [data, hidden]);

  const groundY = useMemo(() => {
    const zs = (data?.elements ?? []).flatMap(e => e.mesh.vertices.map(v => v[2]));
    return zs.length ? minOf(zs) / MM_PER_M - 0.02 : 0;
  }, [data]);

  if (error) return <div className="message" style={{ color: 'var(--warn)' }}>{error}</div>;
  if (!data) return <div className="message">Loading building model...</div>;

  const selected = data.elements.find(e => e.element_id === selectedId) ?? null;
  const countFor = (placementId: string | null, columns: boolean) =>
    data.elements.filter(e => (placementId === null || e.storey.placement_id === placementId)
      && e.element_type === (columns ? 'column' : 'wall')).length;

  const storeyCount = data.source?.type === 'structure' ? (data.elements.length ? 1 : 0) : data.summary.plans_in_model;
  const doorCount = data.summary.doors ?? 0;
  const windowCount = data.summary.windows ?? 0;

  /** The 3D view at one level of detail (Compare draws two side by side; the right one, 'b', follows the left). */
  const scene = (sceneLod: LOD, list: BuildingElement[], roomsOn: boolean, side: 'a' | 'b' | null, fresh: Set<string> | null) => (
        <Canvas shadows={!side} camera={{ position: [-70, 80, 150], fov: 40, near: 0.1, far: 5000 }}>
          <RenderBudget idle={5000} />
          <hemisphereLight args={['#ffffff', '#c9c2b4', 0.75]} />
          <ambientLight intensity={0.25} />
          <directionalLight
            position={[-90, 160, 110]}
            intensity={1.5}
            castShadow
            shadow-bias={-0.0004}
            shadow-mapSize-width={4096}
            shadow-mapSize-height={4096}
            shadow-camera-left={-150}
            shadow-camera-right={150}
            shadow-camera-top={150}
            shadow-camera-bottom={-150}
            shadow-camera-far={600}
          />
          <directionalLight position={[120, 60, -80]} intensity={0.35} />
          <Suspense fallback={null}>
            {/* Re-frame on every LOD change so each level shows the whole model. */}
            <Bounds key={`frame-${sceneLod}`} fit clip margin={1.15}>
              <CameraRig preset={preset} nonce={presetNonce} focusRef={side === 'b' ? spareFocusRef : focusRef}
                roomRef={side === 'b' ? spareRoomRef : roomRef} />
              {side !== 'b' && <ZoomRig zoomRef={zoomRef} />}
              <RoomLens inside={!!roomView} />
              {roomView && (() => {
                const [x, y, floorZ] = roomView.room.position_mm;
                const [b0, b1, b2, b3] = roomView.room.bounds_mm ?? [x, y, x, y];
                return <pointLight position={toThree([(b0 + b2) / 2, (b1 + b3) / 2, floorZ + 2500])}
                  intensity={18} distance={14} decay={2} color="#fff3e0" />;
              })()}
              <FacadeContext.Provider value={data.facade?.style ?? null}>
              <Ghost opacity={!side && scanView === 'both' ? 0.3 : null}>
              <group onPointerMissed={() => { setSelectedId(null); sv.setPickedPipe(null); }}>
                {(side || scanView !== 'scan' ? list : []).map(element => isOpening(element) ? (
                  <Opening
                    key={element.element_id}
                    element={element}
                    lod={sceneLod}
                    selected={element.element_id === selectedId}
                    onSelect={setSelectedId}
                    hovered={element.element_id === hoveredId}
                    onHover={setHoveredId}
                    inward={sceneLod === '500' && colorBy === 'realistic' && element.is_external && data.facade?.style !== 'glass'
                      ? storeyCentre[element.storey.placement_id] : undefined}
                    hostColor={fresh?.has(element.element_id) ? NEW_COLOR : scanTint?.[element.element_id] ?? (sceneLod !== '500' ? CONCRETE
                      : colorBy === 'storey' ? storeyColor[element.storey.placement_id]
                      : colorBy === 'realistic' && data.facade?.style === 'glass' && element.is_external ? CURTAIN.spandrel
                      : colorBy === 'realistic'
                        ? (wallFinish(element.host_component ?? '',
                            element.is_external ?? /brick|exterior|external/i.test(element.host_component ?? '')) ?? REAL.brick)
                        : componentColor(element.host_component ?? 'wall'))}
                  />
                ) : (
                  <Wall
                    key={element.element_id}
                    element={element}
                    lod={sceneLod}
                    selected={element.element_id === selectedId}
                    onSelect={setSelectedId}
                    hovered={element.element_id === hoveredId}
                    onHover={setHoveredId}
                    colorOverride={fresh?.has(element.element_id) ? NEW_COLOR
                      : scanTint?.[element.element_id] ?? (colorBy === 'storey' && sceneLod === '500' ? storeyColor[element.storey.placement_id] : undefined)}
                    onFocus={point => focusRef.current?.(point)}
                    showLabel={false}
                    look={colorBy}
                    inward={sceneLod === '500' && colorBy === 'realistic' && element.is_external
                      ? storeyCentre[element.storey.placement_id] : undefined}
                  />
                ))}
                {roomsOn && !roomView && (data.rooms ?? [])
                  .filter(room => room.storey.placement_id === roomStorey)
                  .map((room, i) => (
                    <Html key={`room-${i}`} position={toThree([room.position_mm[0], room.position_mm[1], room.position_mm[2] + 1600])}
                      center style={{ pointerEvents: 'auto' }}>
                      <div onClick={() => enterRoom(room)} title="Walk into this room (360° view)" style={{
                        background: 'rgba(255,255,255,.92)', color: '#0f172a', fontSize: 11, padding: '3px 8px',
                        borderRadius: 6, whiteSpace: 'nowrap', boxShadow: '0 1px 4px rgba(0,0,0,.25)', textAlign: 'center',
                        cursor: 'pointer', userSelect: 'none',
                      }}>
                        <strong>{room.name}</strong>
                        {room.size_mm && <div style={{ fontSize: 10 }}>{(room.size_mm[0] / 1000).toFixed(1)} m × {(room.size_mm[1] / 1000).toFixed(1)} m</div>}
                      </div>
                    </Html>
                  ))}
                {sceneLod === '100' && !isolation && <StoreyMassing slabs={data.slabs ?? []} storeys={data.storeys} hidden={hidden} />}
                {sceneLod === '500' && showTags && roofOff && !roomView && <ComponentTags elements={list} storey={roomStorey} />}
                {showDims && selected && list.includes(selected) && <DimensionLines key={`dims-${selected.element_id}`} element={selected} />}
            {scanPoints && scanCloud && (
              <ScanPoints data={scanCloud} tolerance={scanResult?.settings.tolerance_mm ?? 30} hiddenBands={hiddenBands}
                rgb={sv.rgb} size={sv.pointSize} minDistance={sv.minDistance} plain={sv.plainSelected} />
            )}
            {scanColours && scanResult && scanView !== 'scan' && <ExtraObjectBoxes objects={scanResult.extra_objects} flip={planFlip} hiddenBands={hiddenBands} />}
            <ScanPipeLayer sv={sv} flip={planFlip} hiddenBands={hiddenBands} elements={list} inside={!!roomView} />
                {(side || scanView !== 'scan' ? data.slabs ?? [] : [])
                  .filter(slab => Number(sceneLod) >= slab.lod.minimum_lod && slabShown(slab, hiddenCats, isolation))
                  .filter(slab => ![...hidden].some(pid => slab.element_id.startsWith(`slab:${pid}:`)))
                  .filter(slab => !(Number(sceneLod) >= 300 && !showRoof && (slab.role === 'roof' || slab.role === 'ceiling')))
                  .map(slab => <Slab key={slab.element_id} slab={slab} opacity={sceneLod === '200' ? 0.8 : 0.4}
                    finish={sceneLod === '500' && colorBy === 'realistic' ? slab.role ?? 'floor' : undefined} />)}
                {sceneLod === '500' && colorBy !== 'realistic' && levelMarkers.map(marker => (
                  <Html key={marker.key} position={marker.position} center style={{ pointerEvents: 'none' }}>
                    <div style={{
                      background: 'rgba(15,23,42,.8)', color: '#f8fafc', fontSize: 11,
                      padding: '2px 8px', borderRadius: 4, whiteSpace: 'nowrap',
                    }}>
                      {marker.label}
                    </div>
                  </Html>
                ))}
              </group>
              </Ghost>
              </FacadeContext.Provider>
            </Bounds>
            {sceneLod !== '500' && <gridHelper args={[300, 60, '#4b596f', '#2a3445']} position={[30, groundY, 40]} />}
            <ContactShadows position={[30, groundY + 0.01, 40]} scale={200} blur={2.5} far={40}
              opacity={sceneLod === '500' ? 0.6 : 0.35} frames={1} resolution={1024} />
          </Suspense>
          <OrbitControls makeDefault enableDamping dampingFactor={0.1} enableZoom={!roomView} enablePan={!roomView}
            rotateSpeed={roomView ? 0.45 : 1} minPolarAngle={roomView ? Math.PI * 0.08 : 0}
            maxPolarAngle={roomView ? Math.PI * 0.92 : Math.PI * 0.495} />
          {side && <CameraSync link={cameraLink.current} side={side} />}
        </Canvas>
  );


  return (
    <div style={{ display: 'grid', gap: 14, color: 'var(--ink-2)', fontSize: 13 }}>
      {updating && (
        <div className="note warn">Generate is running: showing the last model built. It reloads when the run finishes.</div>
      )}
      {data.source?.type === 'structure' && data.elements.length === 0 && (
        <div className="note warn">{data.limitations[0]}</div>
      )}

      {data.elements.length === 0 ? (
        <div className="empty">No 3D model yet. Add drawings or a model file and press “Generate 3D model”.</div>
      ) : (
        <>
          <div className="model-stats">
            <span><strong>{storeyCount}</strong> {storeyCount === 1 ? 'floor' : 'floors'}</span>
            <span><strong>{data.elements.length}</strong> elements</span>
            {!!data.summary.rooms && <span><strong>{data.summary.rooms}</strong> rooms</span>}
            {doorCount + windowCount > 0 && <span><strong>{doorCount}</strong> doors · <strong>{windowCount}</strong> windows</span>}
            {furnitureCount > 0 && <span><strong>{furnitureCount}</strong> furniture &amp; equipment</span>}
            {data.source && (
              <span className="model-source">
                {data.source.type === 'structure' ? 'from the dimensions printed on the drawings' : `from the ${data.source.type.toUpperCase()} model`}
              </span>
            )}
          </div>
          <div className="viewer-toolbar">
            {!compare && (
              <div className="seg" role="group" aria-label="Level of detail">
                <span className="seg-label">LOD</span>
                {LODS.map(level => (
                  <button key={level} className={lod === level ? 'on' : ''} onClick={() => setLod(level)}>{level}</button>
                ))}
              </div>
            )}
            <div className="seg" role="group" aria-label="View">
              <span className="seg-label">View</span>
              {(['overview', 'front', 'back', 'plan'] as ViewPreset[]).map(view => (
                <button key={view} className={presetNonce > 0 && preset === view ? 'on' : ''} onClick={() => goTo(view)}>
                  {view[0].toUpperCase() + view.slice(1)}
                </button>
              ))}
            </div>
            {!compare && <ScanViewControls sv={sv} />}
            {floors.length > 1 && (
              <div className="seg" role="group" aria-label="Floor">
                <span className="seg-label">Floor</span>
                <button className={pickedFloor === 'all' && showRoof ? 'on' : ''} onClick={() => pickFloor('all')}>All</button>
                {floors.map((floor, i) => (
                  <button key={floor.placement_id}
                    className={pickedFloor === floor.placement_id || (i === floors.length - 1 && pickedFloor === 'all' && !showRoof) ? 'on' : ''}
                    onClick={() => pickFloor(floor.placement_id)} title={`${floor.base_level_key} · ${floor.drawing_title ?? ''}`}>
                    {floorName(floor)}
                  </button>
                ))}
              </div>
            )}
            {Number(lod) >= 300 && hasRoof && (
              <div className="seg" role="group" aria-label="Roof">
                <span className="seg-label">Roof</span>
                <button className={showRoof ? 'on' : ''} onClick={() => setShowRoof(true)}>Show</button>
                <button className={!showRoof ? 'on' : ''} onClick={() => setShowRoof(false)}>Hide</button>
              </div>
            )}
            {Number(lod) >= 300 && (data.rooms ?? []).length > 0 && (
              <div className="seg" role="group" aria-label="Room names">
                <span className="seg-label">Room names</span>
                {/* The names stand inside the rooms: showing them lifts the roof off. */}
                <button className={roomsVisible ? 'on' : ''}
                  onClick={() => { setShowRooms(true); if (!roofOff) setShowRoof(false); }}>Show</button>
                <button className={!roomsVisible ? 'on' : ''} onClick={() => setShowRooms(false)}>Hide</button>
              </div>
            )}
            {lod === '500' && furnitureCount > 0 && (
              <div className="seg" role="group" aria-label="Furniture">
                <span className="seg-label">Furniture</span>
                <button className={showFurniture ? 'on' : ''} onClick={() => setShowFurniture(true)}>Show</button>
                <button className={!showFurniture ? 'on' : ''} onClick={() => setShowFurniture(false)}>Hide</button>
              </div>
            )}
            {lod === '500' && (
              <div className="seg" role="group" aria-label="Tags" title="Door and window marks and the main plant, on the floor shown (pick a floor or hide the roof)">
                <span className="seg-label">Tags</span>
                <button className={showTags ? 'on' : ''} onClick={() => { setShowTags(true); if (!roofOff) setShowRoof(false); }}>Show</button>
                <button className={!showTags ? 'on' : ''} onClick={() => setShowTags(false)}>Hide</button>
              </div>
            )}
            <div className="seg" role="group" aria-label="Elements">
              <span className="seg-label">Elements</span>
              <button className={panelOpen ? 'on' : ''} onClick={() => setPanelOpen(open => !open)}
                title="Find an element; show, hide or isolate elements and groups">Show / hide</button>
              {(hiddenIds.size > 0 || hiddenCats.size > 0 || isolation) && <button onClick={showAll}>Show all</button>}
            </div>
            <div className="seg" role="group" aria-label="Compare" title="Two levels of detail side by side; the views move together">
              <span className="seg-label">Compare</span>
              <button className={compare ? '' : 'on'} onClick={() => compare && toggleCompare()}>Off</button>
              <button className={compare ? 'on' : ''} onClick={() => !compare && toggleCompare()}>Side by side</button>
              {compare && (
                <button className={highlightNew ? 'on' : ''} onClick={() => setHighlightNew(on => !on)}
                  title="Colour green what the right view adds">New in green</button>
              )}
            </div>
          </div>
          {Number(lod) >= 300 && (data.rooms ?? []).length > 0 && !roomView && (
            <div className="viewer-hint">
              {roomsVisible
                ? 'Click a room name to walk into that room and look around 360°. Press Esc to come back out.'
                : 'Show the room names to see every room, then click one to walk in and look around 360°.'}
            </div>
          )}
        </>
      )}

      {data.elements.length > 0 && (
        <div style={{
          position: 'relative', height: 600, width: '100%', overflow: 'hidden', borderRadius: 16,
          // its own stacking context: the labels and panels inside never cover the page's header
          isolation: 'isolate', border: '1px solid var(--line)',
          // A soft dark studio backdrop (slate blue), so the building, its finishes and its labels stand out.
          background: 'radial-gradient(circle at 50% 28%, #1B2A55 0%, #111B38 52%, #0A1022 100%)',
        }}>
          <HoverCard element={data.elements.find(e => e.element_id === hoveredId) ?? null} rooms={data.rooms} />
          <PipeOverlays sv={sv} elementOpen={!!selected} />
          {selected && (
            <ElementInspector element={selected} data={data} dims={showDims} onDims={setShowDims}
              onClose={() => setSelectedId(null)} onHide={hideElement} onIsolate={isolateElement} onZoom={zoomTo}
              onSelect={setSelectedId} scan={scanByElement[selected.element_id] ?? null} />
          )}
          {panelOpen && !roomView && (
            <ElementsPanel counts={groupCounts} hiddenCats={hiddenCats} hiddenIds={hiddenIds} iso={isolation}
              elements={data.elements} onToggle={toggleGroup} onIsolate={isolateGroup} onShowAll={showAll}
              onUnhide={() => setHiddenIds(new Set())} onFind={showElement} onClose={() => setPanelOpen(false)}
              seen={sv.seen} pipes={sv.panelPipes} />
          )}
          {!roomView && <FilterStatus iso={isolation} hiddenIds={hiddenIds} hiddenCats={hiddenCats} onShowAll={showAll} />}
          {scanResult && (scanColours || scanPoints || sv.pipesShown) && !roomView && !compare && !panelOpen && (
            <ScanLegend summary={scanResult.summary} points={scanPoints && !!scanCloud}
              trueColour={sv.pointColours === 'scan' && sv.anyColours} pipes={sv.pipesShown ? sv.newPipes.length : 0}
              offOnly={sv.minDistance} />
          )}
          <div style={{
            position: 'absolute', right: selected ? 'calc(min(330px, 46%) + 24px)' : 14, bottom: 10, zIndex: 1, pointerEvents: 'none', fontSize: 11,
            display: compare ? 'none' : undefined,
            fontFamily: 'ui-monospace, monospace', color: '#9aa6b8',
          }}>
            {roomView ? 'drag to look around 360° · scroll to widen or narrow the view · Esc to leave'
              : selected ? 'F zoom to · H hide · I isolate · U show all · Esc deselect'
              : `drag orbit · scroll zoom · right-drag pan · double-click to centre${Number(lod) >= 300 ? ' · click a room name to walk in' : ''} · click an element to inspect it`}
          </div>
          {roomView && (
            <div style={{
              position: 'absolute', left: 14, top: 12, zIndex: 2, display: 'flex', alignItems: 'center', gap: 10,
              background: 'rgba(15,15,18,.86)', color: '#f1f5f9', padding: '6px 10px', borderRadius: 10, fontSize: 12,
              border: '1px solid rgba(255,255,255,.08)',
            }}>
              <span>Inside <strong>{roomView.room.name}</strong>
                {roomView.room.size_mm && ` · ${(roomView.room.size_mm[0] / 1000).toFixed(1)} m × ${(roomView.room.size_mm[1] / 1000).toFixed(1)} m`}
              </span>
              <button onClick={leaveRoom} style={lodButton(false)}>Exit room view</button>
            </div>
          )}
          {compare ? (
            <div style={{ display: 'flex', height: '100%' }}>
              <div style={{ position: 'relative', flex: 1, minWidth: 0 }}>
                {scene(compare.a, visibleA, false, 'a', null)}
                <CompareSide side="a" lod={compare.a} count={visibleA.length} onLod={level => setCompare(c => c && { ...c, a: level })} />
              </div>
              <div style={{ position: 'relative', flex: 1, minWidth: 0, borderLeft: '2px solid rgba(255,255,255,.22)' }}>
                {scene(compare.b, visibleB, false, 'b', highlightNew ? addedInB : null)}
                <CompareSide side="b" lod={compare.b} count={visibleB.length} onLod={level => setCompare(c => c && { ...c, b: level })} />
              </div>
            </div>
          ) : scene(lod, visible, roomsVisible, null, null)}
        </div>
      )}

      {compare && (
        <CompareSummary a={compare.a} b={compare.b} listA={visibleA} listB={visibleB}
          slabs={(data.slabs ?? []).filter(slab => ![...hidden].some(pid => slab.element_id.startsWith(`slab:${pid}:`))
            && slabShown(slab, hiddenCats, isolation))}
          notes={{ ...LOD_NOTES, ...(data.lod_notes ?? {}) }} added={addedInB?.size ?? 0} highlight={highlightNew} />
      )}

      {data.elements.length > 0 && (
        <PhotoRoomPanel projectId={projectId} />
        <ScanCheckPanel projectId={projectId} data={data} result={scanResult}
          onResult={(id, result, fresh) => {
            // a check opens as Scan + model; with no check there is only the model
            if (!result) setScanView('model');
            else if (id !== scanId || !scanResult) setScanView('both');
            setScanId(id); setScanResult(result); if (fresh) setScanColours(true);
          }}
          colours={scanColours} setColours={setScanColours} points={scanPoints} setPoints={setScanPoints}
          onShowElement={showScanElement} onShowObject={showScanObject} onShowPipe={sv.showPipe} />
      )}

      {data.elements.length > 0 && <DeliveryPanel projectId={projectId} lod={lod} />}

      {lod === '500' && (
        <AssetRegister elements={data.elements} rooms={data.rooms}
          onShow={showElement} />
      )}

      <details className="more">
        <summary>More options and model details</summary>
        <div className="more-body">
          {lod === '500' && (
            <div style={{ display: 'grid', gap: 8 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <span style={{ color: 'var(--muted)', fontSize: 12 }}>Colour by</span>
                <button onClick={() => setColorBy('realistic')} style={lodButton(colorBy === 'realistic')}>Realistic</button>
                <button onClick={() => setColorBy('type')} style={lodButton(colorBy === 'type')}>Element type</button>
                <button onClick={() => setColorBy('storey')} style={lodButton(colorBy === 'storey')}>Storey</button>
              </div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px 16px', fontSize: 12 }}>
                {legend.map(item => (
                  <span key={item.key} style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <span style={{ width: 12, height: 12, borderRadius: 3, background: item.color, display: 'inline-block' }} />
                    {item.label} ({item.count})
                  </span>
                ))}
              </div>
            </div>
          )}
          <div style={noteStyle}>{data.lod_notes?.[lod] ?? LOD_NOTES[lod]}</div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 18 }}>
            {data.source && data.source.type === 'structure' ? (
              <span style={{ color: data.source.files.length ? 'var(--ok)' : 'var(--warn)' }}>
                {(data.source.structure ?? 'structure').replace(/^./, c => c.toUpperCase())}
                {data.source.files.length
                  ? ` built from the dimensions printed on: ${data.source.files.join(', ')}`
                  : ' project: no drawings uploaded yet'}
              </span>
            ) : data.source && (
              <span style={{ color: 'var(--ok)' }}>Built from the {data.source.type.toUpperCase()} model: {data.source.files.join(', ')}</span>
            )}
            {data.source?.type === 'structure' ? (
              <span>Elements: {data.elements.length}</span>
            ) : (
              <>
                <span>Placed plans: {data.summary.placed_plans}</span>
                <span>Storeys in model: {data.summary.plans_in_model}</span>
                <span>Walls: {countFor(null, false)}</span>
                <span>Columns: {countFor(null, true)}</span>
                <span>Approximate slabs: {(data.slabs ?? []).length}</span>
              </>
            )}
            {(data.summary.doors ?? 0) + (data.summary.windows ?? 0) > 0 && (
              <span>Doors: {data.summary.doors ?? 0} · Windows: {data.summary.windows ?? 0}</span>
            )}
            {!!data.summary.rooms && <span>Rooms: {data.summary.rooms}</span>}
            {!!data.summary.walls_joined && <span>Joined at LOD 400: {data.summary.walls_joined}</span>}
            {!!data.summary.columns_to_review && (
              <span style={{ color: REVIEW }} title="Isolated columns: no other column or wall within 10 m on their storey. Shown in amber at LOD 500; check them in section 05.">
                Columns to review: {data.summary.columns_to_review}
              </span>
            )}
            {!!data.summary.walls_superseded && (
              <span title="Line-pair walls lying on a confirmed hatch wall are replaced by it.">
                Superseded: {data.summary.walls_superseded}
              </span>
            )}
            {data.source?.type !== 'structure' && (
              <span style={{ color: data.summary.walls_withheld ? 'var(--warn)' : undefined }}>
                Withheld: {data.summary.walls_withheld}
              </span>
            )}
          </div>
          {!!data.parameters?.length && (
            <details style={{ fontSize: 12 }}>
              <summary style={{ cursor: 'pointer', color: 'var(--muted)' }}>
                Values read from the drawings ({data.parameters.filter(p => !p.assumed).length})
                {data.parameters.some(p => p.assumed) && ` · ${data.parameters.filter(p => p.assumed).length} display value(s) where the drawings are silent`}
              </summary>
              <table style={{ width: '100%', borderCollapse: 'collapse', marginTop: 6 }}>
                <tbody>
                  {data.parameters.map((p, i) => (
                    <tr key={i} style={{ borderBottom: '1px solid var(--line)' }}>
                      <td style={{ padding: '3px 8px', color: 'var(--ink-2)', whiteSpace: 'nowrap' }}>{p.name}</td>
                      <td style={{ padding: '3px 8px', color: p.assumed ? 'var(--warn)' : 'var(--ink)', whiteSpace: 'nowrap' }}>{String(p.value)}</td>
                      <td style={{ padding: '3px 8px', color: 'var(--muted)' }}>{p.assumed ? `assumed — ${p.assumed}` : `“${p.text}”`}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </details>
          )}
          {data.source?.type !== 'structure' && (
            <div>
              <button className="primary" disabled={generating || data.summary.placed_plans === 0} onClick={generateAll}>
                {generating ? 'Generating…' : 'Generate model for all placed plans'}
              </button>
            </div>
          )}
          {runReport.length > 0 && (
            <ul style={{ margin: 0, fontSize: 12 }}>{runReport.map((line, i) => <li key={i}>{line}</li>)}</ul>
          )}
          <small style={{ color: 'var(--muted)' }}>
            Building metres from each plan's shared reference point; heights from the annotated levels you chose.
            Plans are aligned by translation only (same orientation assumed). Click a wall or column to inspect.
          </small>

          {data.storeys.length > 0 && (
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
              <thead>
                <tr>
                  {['Show', 'Plan', 'Base level', 'Storey height', 'Reference point', 'Walls', 'Columns', 'Withheld'].map(h => (
                    <th key={h} style={{ textAlign: 'left', padding: '6px 8px', color: 'var(--muted)', borderBottom: '1px solid var(--line)' }}>{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.storeys.map(storey => (
                  <tr key={storey.placement_id}>
                    <td style={cell}>
                      <input type="checkbox" checked={!hidden.has(storey.placement_id)}
                        onChange={() => toggleStorey(storey.placement_id)} aria-label={`Show ${storey.drawing_title}`} />
                    </td>
                    <td style={cell}>
                      <span style={{
                        display: 'inline-block', width: 10, height: 10, borderRadius: 2, marginRight: 6,
                        background: storeyColor[storey.placement_id],
                      }} />
                      {storey.drawing_title}
                    </td>
                    <td style={cell}>{storey.base_level_key} ({elevation(storey.base_elevation_mm)})</td>
                    <td style={cell}>{storey.storey_height_mm ? mm(storey.storey_height_mm) : '—'}</td>
                    <td style={cell}>{storey.reference_label}</td>
                    <td style={cell}>{countFor(storey.placement_id, false)}</td>
                    <td style={cell}>{countFor(storey.placement_id, true)}</td>
                    <td style={cell}>{storey.walls_withheld}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}

          {data.excluded_plans.length > 0 && (
            <details open>
              <summary>{data.excluded_plans.length} plan(s) not in the building yet</summary>
              <ul>
                {data.excluded_plans.map((item, index) => (
                  <li key={index}>{item.drawing_title ?? item.drawing_id}: {item.reason}</li>
                ))}
              </ul>
            </details>
          )}
          {data.withheld_elements.length > 0 && (
            <details>
              <summary>{data.withheld_elements.length} wall(s) withheld by the height gate</summary>
              <ul>
                {data.withheld_elements.map((item, index) => (
                  <li key={index}>{item.element_id ?? 'unknown'}: {item.reasons.join(' ')}</li>
                ))}
              </ul>
            </details>
          )}
        </div>
      </details>
    </div>
  );
}

const cell: React.CSSProperties = { padding: '6px 8px', borderBottom: '1px solid var(--line)' };

export default function ModelViewer3D({
  projectId,
  drawingId,
  drawings = [],
}: {
  projectId: string;
  drawingId?: string;
  drawings?: { id: string; filename: string }[];
}) {
  const [scope, setScope] = useState<'drawing' | 'building'>('building');
  const [picked, setPicked] = useState(drawingId || drawings[0]?.id || '');
  useEffect(() => { if (drawingId) setPicked(drawingId); }, [drawingId]);
  return (
    <div style={{ display: 'grid', gap: 14 }}>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <span style={{ color: 'var(--muted)', fontSize: 12 }}>Show</span>
        <button onClick={() => setScope('building')} style={lodButton(scope === 'building')}>
          Whole building
        </button>
        <button onClick={() => setScope('drawing')} style={lodButton(scope === 'drawing')} disabled={!drawings.length && !drawingId}>
          One drawing
        </button>
        {scope === 'drawing' && drawings.length > 0 && (
          <select value={picked} onChange={e => setPicked(e.target.value)} style={{ maxWidth: 420 }}>
            {drawings.map(d => <option key={d.id} value={d.id}>{d.filename}</option>)}
          </select>
        )}
      </div>
      {scope === 'drawing' && picked
        ? <DrawingModelView key={picked} projectId={projectId} drawingId={picked} />
        : <BuildingView projectId={projectId} />}
    </div>
  );
}
