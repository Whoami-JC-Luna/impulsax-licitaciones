import { defineConfig } from "astro/config";

// Web estática: lee ../datos/resultados.json (generado por `python -m motor.exportacion`)
// en el build. CSS y JS en línea y rutas relativas: dist/index.html funciona
// también abierto directamente (sin servidor).
export default defineConfig({
  build: { inlineStylesheets: "always" },
  vite: {
    // Permite importar ../datos/resultados.json, fuera de la carpeta web/.
    server: { fs: { allow: [".."] } },
  },
});
