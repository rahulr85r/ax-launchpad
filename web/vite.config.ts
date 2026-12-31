import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The built app is served by the AX Launchpad API server (`axl serve`).
export default defineConfig({
  base: "./",
  plugins: [react()],
  build: {
    outDir: "../src/axlaunchpad/web_dist",
    emptyOutDir: true,
  },
  server: {
    proxy: { "/api": "http://127.0.0.1:8700" },
  },
});
