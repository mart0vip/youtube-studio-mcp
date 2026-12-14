# Cambio de herramienta: de los `subir*.py` a la línea E

Hoy cada serie del repo de Horacio se sube con su propio script (`subir.py`, `subir_fuerza.py`,
`subir_pillar.py`, `lote1.py`, `upload_shorts.py`…), cada uno con su token. La línea E hace lo
mismo desde el servidor MCP, con un solo formato (`paquete.json`), vista previa, token de
confirmación, presupuesto de cuota y estado reanudable. Este documento es el procedimiento para
pasar de uno a otro **sin perder nada**: primero se corren los dos en paralelo, se compara, y
recién después se retira lo viejo.

Nada de esto lo hace el servidor solo. Cada paso que escribe en YouTube o borra archivos lo hace
o lo confirma Martín.

## 0. Antes de empezar

- `uv run python scripts/convertir_paquetes.py --resumen` (vista previa, no escribe): cuántos
  paquetes salen limpios y qué falta en cada uno.
- Elegir **1 o 2 videos** para la prueba en paralelo, idealmente uno nuevo (para `youtube_upload`)
  y uno ya subido a mano como borrador (para `youtube_adopt_draft`).
- Escribir el `paquete.json` de esos videos: `scripts/convertir_paquetes.py --escribir <ruta del
  metadata>` y completar a mano lo que falte (la descripción de la lista, la miniatura).
- `youtube_package_check` sobre cada uno hasta que diga `valido: true` y, si es posible,
  `completo: true`.
- Confirmar con `youtube_auth_status` que el token de escritura es el del canal correcto
  (`[canal] id`).

## 1. Corrida en paralelo

Para el video **A** (referencia), el camino de siempre: el `subir*.py` de su serie, como hoy.

Para el video **B** (prueba), el servidor:

1. `youtube_upload video=<carpeta>` → leer la vista previa: los pasos, el costo de cada uno, lo
   que entra en el presupuesto de esta corrida. Confirmar con el token.
2. Si la corrida se corta (cuota, red), volver a llamar `youtube_upload`: retoma la subida
   reanudable y sigue desde el primer paso pendiente. Nada se repite.
3. El video queda **privado y sin fecha**. Revisarlo en YouTube Studio.
4. `youtube_schedule video_id=<id> fecha=<publish_at del paquete>` cuando esté listo para salir.

Si hay un borrador subido a mano: `youtube_adopt_draft video=<carpeta>` muestra el candidato y su
confianza; con `video_id` se elige a mano.

## 2. Comparación campo por campo

Para **los dos** videos (A y B):

```
youtube_verify video=<carpeta>
```

`youtube_verify` no escribe nada. Cuesta 1 unidad (videos.list), 50 (captions.list) y 1 por la
lista. Devuelve, para cada campo, lo esperado (paquete) y lo que hay en YouTube: título,
descripción, etiquetas, categoría, idioma por defecto y de audio, cada traducción, cada pista
de subtítulos, miniatura, lista, privacidad y `publishAt`.

Criterio de aceptación:

- B: `coincide: true` (o diferencias explicadas y corregidas en el paquete).
- A: las diferencias tienen que ser solo las conocidas de los scripts (por ejemplo, los Shorts de
  `lote1.py` usaban categoría 17 y `defaultLanguage: "es"`). Si aparece otra, es un bug del
  conversor o del paquete y se corrige antes de seguir.
- `subida.json` de B tiene `estado: "completo"` y los mismos campos que escribiría el script.

Anotar el resultado (fecha, IDs, diferencias) en el issue o PR del cambio.

## 3. Retiro de lo viejo (solo con confirmación de Martín)

Cuando uno o dos videos más pasen por la línea E sin diferencias:

1. Dejar de usar los `subir*.py` (no borrarlos todavía): agregar al principio de cada uno un
   comentario de "reemplazado por youtube_upload" o moverlos a una carpeta `retirados/`.
2. Revocar y borrar los tokens extra, **que no son del servidor**:
   - `Shorts/token.json` (del repo de Horacio).
   - `~/.horacio_yt_token.json`.
   Revocarlos en <https://myaccount.google.com/permissions> si el cliente OAuth ya no se usa, y
   después borrar los archivos. El servidor usa solo los tokens de su propia carpeta `secrets/`.
3. Un mes después, si nada los necesitó, borrar los scripts retirados.

Ninguna herramienta del servidor toca esos tokens ni esos scripts; este paso es manual.

## Vuelta atrás

- Cada escritura del servidor deja un respaldo en `secrets/respaldos/` (los metadatos previos del
  video, el `subida.json` anterior, la miniatura de antes).
- Los scripts viejos siguen funcionando mientras no se retiren: si algo sale mal, se vuelve a
  ellos. `subida.json` sigue en el formato de siempre, así que los scripts lo entienden.
