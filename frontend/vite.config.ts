import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The dashboard only talks to `arbbot api` (default 127.0.0.1:8765), over REST and one WebSocket.
const api = process.env.ARBBOT_API ?? "http://127.0.0.1:8765";

export default defineConfig({
  plugins: [react()],
  clearScreen: false,
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": api,
      "/ws": { target: api.replace(/^http/, "ws"), ws: true },
    },
  },
  build: { outDir: "dist", target: "es2022", sourcemap: false },
});
