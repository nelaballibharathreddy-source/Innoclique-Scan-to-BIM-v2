import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  // Built into the CAD/Revit site, which serves it at http://localhost:8000/3d/
  base: '/3d/',
  build: { outDir: '../website/3d', emptyOutDir: true },
  // the dev server (npm run dev) passes API calls to the site's server
  server: { port: 5173, strictPort: true, proxy: { '/api': 'http://127.0.0.1:8000' } }
});
