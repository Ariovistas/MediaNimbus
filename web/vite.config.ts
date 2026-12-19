import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Builds into the Python package, so `pip install medianimbus` ships the web app.
// The API's Content-Security-Policy allows scripts from 'self' only, so hls.js is bundled, never loaded from a CDN.
const api = "http://127.0.0.1:8040";
export default defineConfig({
  plugins: [react()],
  base: "/",
  build: {
    outDir: "../src/medianimbus/static",
    emptyOutDir: true,
    sourcemap: false,
    rollupOptions: {
      output: {
        // Separate long-lived vendor chunks from the app code.
        manualChunks(id: string) {
          if (id.includes("node_modules/hls.js")) return "hls";
          if (id.includes("node_modules/react")) return "react";
        },
      },
    },
  },
  server: { proxy: { "/v1": api, "/play": api, "/healthz": api, "/metrics": api } },
  test: { environment: "node", include: ["src/**/*.test.ts"] },
} as any);
