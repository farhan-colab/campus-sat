import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      // The FastAPI backend; keeps the client's relative /api base working in dev.
      "/api": "http://localhost:8000",
    },
  },
});
