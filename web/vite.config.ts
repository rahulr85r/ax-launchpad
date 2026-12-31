// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The built app is served by the AX Launchpad API server (`axl serve`).
export default defineConfig({
  base: "./",
  plugins: [react()],
  build: {
    outDir: "../src/axlaunchpad/web_dist",
    emptyOutDir: true,
    rollupOptions: {
      // Keep the copyright line in the built bundle too.
      output: { postBanner: "/*! SPDX-FileCopyrightText: 2026 Rahul R | SPDX-License-Identifier: Apache-2.0 */" },
    },
  },
  server: {
    proxy: { "/api": "http://127.0.0.1:8700" },
  },
});
