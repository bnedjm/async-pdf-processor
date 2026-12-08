import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// In development the API is reached through the local edge (docker compose), so the
// browser talks to one origin exactly as in production.
const edge = process.env.EDGE_URL ?? "http://localhost:8080";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": { target: edge, changeOrigin: true } },
  },
  build: {
    target: "es2022",
    sourcemap: true,
    // No inline scripts or styles: the edge's CSP allows only 'self'.
    assetsInlineLimit: 0,
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
    css: false,
  },
});
