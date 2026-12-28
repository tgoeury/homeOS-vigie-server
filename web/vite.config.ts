import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Le build est déposé dans le paquet vigie_edge, qui le sert tel quel : aucun Node sur le RPi.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  build: { outDir: "../packages/vigie_edge/src/vigie_edge/static", emptyOutDir: true },
  server: { proxy: { "/api": "http://127.0.0.1:8090" } },
  test: { environment: "node", css: true },
});
