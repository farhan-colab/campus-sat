import react from "@vitejs/plugin-react";
import path from "node:path";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  resolve: {
    // The `@/` import alias the shadcn/ui component files use.
    alias: { "@": path.resolve(__dirname, "./src") },
  },
  server: {
    proxy: {
      // The FastAPI backend; keeps the client's relative /api base working in dev.
      // The backend binds 127.0.0.1, so the target names that address directly
      // rather than `localhost` (which resolves to ::1 first on some hosts).
      "/api": "http://127.0.0.1:8000",
    },
  },
});
