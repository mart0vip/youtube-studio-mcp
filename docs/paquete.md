# `paquete.json`: lo que se publica de un video

Un `paquete.json` vive en la carpeta de cada video del repo de Horacio, junto al `.mp4`, los
`.srt` y la miniatura. Describe **qué** se publica; las herramientas de la línea E
(`youtube_package_check`, `youtube_upload`, `youtube_adopt_draft`, `youtube_verify`) lo leen y
nunca lo modifican. El esquema está en `src/youtube_studio_mcp/paquete.py` (pydantic, campos
desconocidos rechazados).

Lo que **ya pasó** (el ID del video, las pistas subidas, la lista) va en `subida.json`, en la
misma carpeta, con el formato que ya usaban los `subir*.py`; ver más abajo.

## Ejemplo

```json
{
  "version": 1,
  "video": "cardio.mp4",
  "title": "Cardio y grasa: cuántas horas de trote hacen falta",
  "description": "Texto…\n\nCAPÍTULOS\n0:00 Intro\n1:30 …\n4:10 …\n\n#HoracioAnselmi",
  "chapters": [
    {"t": "0:00", "titulo": "Intro"},
    {"t": "1:30", "titulo": "…"},
    {"t": "4:10", "titulo": "…"}
  ],
  "tags": ["Horacio Anselmi", "preparación física"],
  "category": "27",
  "default_language": "es-419",
  "localizations": {
    "en-US": {"title": "…", "description": "…\n0:00 Intro\n1:30 …\n4:10 …"},
    "pt-BR": {"title": "…", "description": "…"},
    "ar": {"title": "…", "description": "…"}
  },
  "subtitles": {
    "es-419": "cardio_ES.srt",
    "en-US": "cardio_EN.srt",
    "pt-BR": "cardio_PT-BR.srt",
    "ar": "cardio_AR.srt"
  },
  "thumbnail": "miniatura/final/cardio-miniatura-v2.jpg",
  "playlist": {"titulo": "Composición corporal", "descripcion": "…"},
  "publish_at": "2026-12-20T18:00:00-03:00",
  "made_for_kids": false,
  "source": {"formato": "metadata_md", "archivo": "…/metadata.md", "convertido": "…", "notas": []}
}
```

## Campos

| Campo | Tipo | Notas |
|---|---|---|
| `version` | int | Hoy `1`. |
| `video` | ruta | Relativa a la carpeta del paquete. Hace falta para `youtube_upload`; para adoptar un borrador o verificar, no. |
| `title` | texto | Título en el idioma por defecto. |
| `description` | texto | Descripción en el idioma por defecto, **con los capítulos adentro** (YouTube los saca de ahí). |
| `chapters` | lista `{t, titulo}` | Los mismos capítulos que la descripción, para validar. `t` es `m:ss` o `h:mm:ss`. Vacío = solo se avisa. |
| `tags` | lista | Etiquetas. |
| `category` | texto | ID de categoría; `27` (Educación) por defecto. |
| `default_language` | código | `es-419` por defecto. |
| `default_audio_language` | código | Si falta, el mismo que `default_language`. |
| `localizations` | `{idioma: {title, description}}` | Traducciones del título y la descripción (no el idioma por defecto). |
| `subtitles` | `{idioma: ruta .srt}` | Relativas a la carpeta del paquete; se suben con el idioma por defecto primero. |
| `thumbnail` | ruta | Imagen JPG/PNG; tiene que estar dentro de `[miniaturas] carpeta_permitida`. |
| `playlist` | `{titulo, descripcion}` | Se busca por título exacto; si no existe, se crea privada. |
| `publish_at` | ISO 8601 con desfase | Cuándo sale. **No se aplica al subir**: `youtube_upload` sube siempre privado y sin fecha; la fecha se pone después con `youtube_schedule`. Se muestra en `[canal] zona_horaria`. |
| `made_for_kids` | bool | `false` por defecto. |
| `source` | `{formato, archivo, convertido, notas}` | De dónde salió (lo llena `scripts/convertir_paquetes.py`). |

## Qué se valida (`youtube_package_check`, 0 unidades)

Errores (bloquean la subida):

- Título ≤ 100 caracteres, sin `<` ni `>`; descripción ≤ 5000 bytes; etiquetas ≤ 500 caracteres
  en total (con la cuenta de YouTube: comillas para las que tienen espacios). Lo mismo para cada
  traducción.
- Capítulos: el primero en `0:00`, al menos 3, en orden creciente y con 10 s o más entre ellos.
  `chapters` tiene que coincidir con los capítulos de la descripción, y cada traducción que traiga
  capítulos tiene que tener **los mismos tiempos** (los títulos pueden estar traducidos).
- Archivos: el video, cada `.srt` (que sea un SRT válido) y la miniatura (formato, tamaño y
  dimensiones, como en `images/base.py`) tienen que existir; la miniatura, dentro de la carpeta
  permitida.
- `publish_at`: con zona horaria y en el futuro.
- Ninguna traducción en el idioma por defecto; códigos de idioma válidos.

Faltantes contra `[estandar]` (no bloquean; `completo` queda en `false`):

- Idioma por defecto distinto del estándar (`es-419`).
- Traducción (título y descripción) de cada idioma de `[estandar] traducciones` (`en-US`,
  `pt-BR`, `ar`).
- Subtítulo de cada idioma de `[estandar] subtitulos`.
- Miniatura.

## `subida.json`

Lo escribe `record_upload` (y las herramientas de la línea E al final de cada corrida, aunque
quede a medias). Mantiene el formato de los scripts (`indent=1`, UTF-8 sin escapar) y agrega
`publish_at` y `estado`:

```json
{
 "video": "abc123XYZ00",
 "privacidad": "private",
 "subido": "2026-12-14 10:32",
 "miniatura": "cardio-miniatura-v2.jpg",
 "lista": "PL…",
 "subtitulos": {"es-419": "AUieDa…", "en-US": "AUieDb…"},
 "metadatos": true,
 "publish_at": "2026-12-20T21:00:00Z",
 "estado": "incompleto: falta subtitulos:pt-BR, subtitulos:ar"
}
```

Claves permitidas: `video`, `privacidad`, `subido`, `miniatura`, `lista`, `subtitulos`,
`verificado`, `metadatos`, `sale`, `nota`, `publish_at`, `estado`. Al registrar se combina con lo
que había (los `subtitulos` se juntan por idioma), se respalda el archivo anterior en
`secrets/respaldos/` y se escribe de forma atómica. Es la única escritura en el repo de Horacio.

Lo que figura en `subida.json` cuenta como hecho: si un script ya subió el video y la pista en
español, `youtube_upload` sigue desde la miniatura y no duplica nada.

## Convertir lo que ya existe

`scripts/convertir_paquetes.py` arma `paquete.json` desde los cuatro formatos de hoy
(`metadata.md` de las series, `metadata.json` de Catamarca, `upload-metadata.md` y
`lote1_textos.py` de los Shorts). Por defecto es una vista previa con diff; escribe solo con
`--escribir`, no pisa sin `--pisar` y nunca toca los originales. Ver el docstring del script.
