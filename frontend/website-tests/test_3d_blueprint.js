'use strict';
/* v30 blueprint 3D: each drawing line's layer decides what it becomes in the 3D model
   (1 wall, 2 door, 3 window, 4 low object, 5 flat on the floor, 0 not recognised). */
const fs=require('fs');
const html=fs.readFileSync(__dirname + '/../website/index.html','utf8');
function extractFunction(name){
  const marker='function '+name+'(';let start=html.indexOf(marker);if(start<0)throw new Error('Missing '+name);
  let brace=html.indexOf('{',start),depth=0,q=null,esc=false,line=false,block=false;
  for(let i=brace;i<html.length;i++){const c=html[i],n=html[i+1];if(line){if(c==='\n')line=false;continue;}if(block){if(c==='*'&&n==='/'){block=false;i++;}continue;}if(q){if(esc)esc=false;else if(c==='\\')esc=true;else if(c===q)q=null;continue;}if(c==='/'&&n==='/'){line=true;i++;continue;}if(c==='/'&&n==='*'){block=true;i++;continue;}if(c==='"'||c==="'"||c==='`'){q=c;continue;}if(c==='{')depth++;else if(c==='}'&&--depth===0)return html.slice(start,i+1);}
  throw new Error('Unclosed '+name);
}
const {cat3d}=new Function(extractFunction('semanticLayerName')+'\n'+extractFunction('cat3d')+'\nreturn {cat3d};')();
const cases=[
  ['A-WALL',1],['S-COLS',1],['A-LIFT',1],['XREF_DXB_EMPDSP_DCP_BLL$0$A-ARCH-WALL',1],['XREF_DXB_EMPDSP_DCP_BLL$0$A-ARCH-STRC',1],['PDF lines heavy',1],
  ['A-DOOR',2],['XREF_DXB_EMPDSP_DCP_BLL$0$A-ARCH-DOOR',2],
  ['A-GLAZ',3],['A-WINDOW',3],
  ['A-FURN',4],['A-STRS',4],['XREF_DXB_EMPDSP_DCP_BLL$0$M-EQP-FIRE PUMPS',4],['PDF lines medium',4],
  ['A-GRID',5],['A-ANNO',5],['A-NOTE',5],['A-DOOR-IDEN',5],['A-WALL-IDEN',5],['PDF lines thin',5],
  ['A-CNTR',5],['XREF_DXB_EMPDSP_DCP_BLL$0$A-GRID-IDEN',5],['A-CLNG-GRID',5],['A-AREA-IDEN',5],['A-HIDD',5],['A-FLOR-OVHD',5],['A-ROOF',5],
  ['0',0],['A-FLOR',0]
];
for(const [name,want] of cases){const got=cat3d(name);if(got!==want)throw new Error(`${name}: expected ${want}, got ${got}`);}
/* the 3D builder must keep each piece's category aligned with its status after the box/viewport filters */
for(const s of ["return{p:Float32Array.from(P),s:Uint8Array.from(St),k:Uint8Array.from(K)};",
  "[DB,fB,lB]=keepIdx(DB,fB,",
  "detailPieces(DA,fA,GBf,fB,tol,step,toGrid,cA,kA)",
  "function bpLayer(P,want,face,edge,opt){"])if(!html.includes(s))throw new Error('Missing in index.html: '+s);
console.log('PASS layer-to-3D mapping (walls, doors, windows, low objects, flat) and aligned per-line categories');
