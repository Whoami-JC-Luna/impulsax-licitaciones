// Copia a public/ lo que el panel sirve como fichero junto a dist/:
// - ../datos/evidencias/  -> public/evidencias/ (capturas de páginas de los pliegos)
// - ../datos/licitaciones_dia.csv -> public/licitaciones_dia.csv (descarga de las vigentes del día)
import { copyFileSync, cpSync, existsSync, mkdirSync } from "node:fs";

const datos = new URL("../../datos/", import.meta.url);
const publico = new URL("../public/", import.meta.url);
mkdirSync(publico, { recursive: true });

const evidencias = new URL("evidencias/", datos);
if (existsSync(evidencias)) {
  cpSync(evidencias, new URL("evidencias/", publico), { recursive: true });
  console.log("evidencias copiadas a public/evidencias");
}

const csv = new URL("licitaciones_dia.csv", datos);
if (existsSync(csv)) {
  copyFileSync(csv, new URL("licitaciones_dia.csv", publico));
  console.log("licitaciones_dia.csv copiado a public/");
} else {
  console.log("no hay datos/licitaciones_dia.csv: lanza antes python -m motor.exportacion");
}
