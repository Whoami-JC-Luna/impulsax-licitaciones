// Copia a public/ lo que el panel sirve como fichero junto a dist/:
// - ../datos/evidencias/  -> public/evidencias/ (capturas de páginas de los pliegos)
// - ../datos/licitaciones_dia.csv -> public/licitaciones_dia.csv (descarga de las vigentes del día)
// - ../datos/excluidas_plazo_dia.csv -> public/excluidas_plazo_dia.csv (descarga de las excluidas por plazo)
import { copyFileSync, cpSync, existsSync, mkdirSync } from "node:fs";

const datos = new URL("../../datos/", import.meta.url);
const publico = new URL("../public/", import.meta.url);
mkdirSync(publico, { recursive: true });

const evidencias = new URL("evidencias/", datos);
if (existsSync(evidencias)) {
  cpSync(evidencias, new URL("evidencias/", publico), { recursive: true });
  console.log("evidencias copiadas a public/evidencias");
}

for (const nombre of ["licitaciones_dia.csv", "excluidas_plazo_dia.csv"]) {
  const csv = new URL(nombre, datos);
  if (existsSync(csv)) {
    copyFileSync(csv, new URL(nombre, publico));
    console.log(`${nombre} copiado a public/`);
  } else {
    console.log(`no hay datos/${nombre}: lanza antes python -m motor.exportacion`);
  }
}
