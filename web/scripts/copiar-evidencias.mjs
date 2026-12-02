// Copia las evidencias de la revisión (capturas de páginas de los pliegos)
// de ../datos/evidencias a public/evidencias, para que el build las incluya.
import { cpSync, existsSync, mkdirSync } from "node:fs";

const origen = new URL("../../datos/evidencias/", import.meta.url);
const destino = new URL("../public/evidencias/", import.meta.url);

if (existsSync(origen)) {
  mkdirSync(destino, { recursive: true });
  cpSync(origen, destino, { recursive: true });
  console.log("evidencias copiadas a public/evidencias");
} else {
  console.log("no hay datos/evidencias: nada que copiar");
}
