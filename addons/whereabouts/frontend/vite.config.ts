import { defineConfig } from "vite";

// HAOS Ingress serves the add-on UI behind a dynamic path prefix.
// base: "./" keeps every asset URL relative so nothing ever requests "/...".
export default defineConfig({
  base: "./",
  build: {
    outDir: "dist",
    assetsDir: "assets",
    target: "es2022",
    sourcemap: false,
    chunkSizeWarningLimit: 4096,
  },
  server: {
    port: 5173,
    strictPort: false,
  },
  worker: {
    format: "es",
  },
});
