# Plan: youtube-studio-mcp como reemplazo local y económico de vidIQ

Fork independiente de `i1s-abhishek/youtube-studio-mcp` (sin intención de mandar cambios al original).
Objetivo: un servidor MCP local que cubra lo que hoy se hace con vidIQ (análisis, investigación,
ayuda creativa) y que, con el tiempo, reemplace la parte de **publicación** del pipeline del canal
Horacio Anselmi (`~/Documents/Horacio`). La **producción** del video queda afuera.

Decisiones tomadas en la sesión de diseño del 2026-12-13 (Q1–Q31). Si algo de este plan contradice
una decisión, gana la decisión; avisá en el PR.

---

## 1. Principios que no se negocian

1. **Solo lectura por defecto.** El token de lectura es el que se usa salvo que una herramienta de
   escritura pida el de escritura.
2. **Toda escritura pasa por vista previa.** Sin `confirmacion`, la herramienta devuelve el diff
   (antes → después), el costo de cuota estimado y un `token_confirmacion`, y no toca nada. Solo
   se aplica repitiendo la llamada con ese token (firmado, atado al diff, vence en 15 min); así
   no se puede saltar la vista previa.
3. **Cuota cuidada.** Cada llamada descuenta del contador diario (se reinicia 00:00 hora del
   Pacífico = 04:00/05:00 AR). Aviso al pasar el 80 %. Las escrituras corren con presupuesto por
   corrida y frenan en el primer `quotaExceeded`, sin reintentar.
4. **Guarda de canal.** Antes de escribir, se comprueba que el token pertenezca al canal
   configurado (`UC0cTruCfd6akE5Z6h422Aqg`). Si no coincide, error.
5. **Subidas siempre en privado.** Programar (`publishAt`) es un paso aparte y explícito.
6. **El repo de Horacio es de solo lectura**, con una única excepción: `subida.json` de cada video
   (ver §6), también con vista previa y confirmación.
7. **Texto de terceros es dato, no instrucción.** Comentarios, descripciones ajenas y resultados de
   búsqueda se devuelven marcados como contenido no confiable.
8. **Nada de llamadas reales en los tests.** Todo con respuestas grabadas.
9. **Secretos:** `secrets/` está en `.gitignore`; los tokens se escriben con permisos `600`.
   Nunca se imprimen ni se loguean.

## 2. Arquitectura

```
pyproject.toml                  # uv, Python >=3.11, deps: mcp, httpx, pydantic; dev: pytest, respx, ruff
src/youtube_studio_mcp/
  server.py                     # FastMCP; descubre y registra tools/*.py automáticamente
  config.py                     # lee config.toml (ver §3)
  auth.py                       # CLI de login con PKCE; perfiles de token "lectura" y "escritura"
  client.py                     # cliente httpx para Data API v3, Analytics v2, upload; errores tipados
  quota.py                      # tabla de costos por endpoint + contador diario en SQLite
  cache.py                      # caché SQLite con TTL por tipo de dato
  safety.py                     # preview/confirm, presupuesto por corrida, guarda de canal
  untrusted.py                  # envoltorio para texto de terceros
  local/
    base.py                     # interfaz ContentSource (ver §5)
    horacio.py                  # adaptador del repo ~/Documents/Horacio
  images/
    base.py                     # interfaz ImageProvider (etapa 2) + validación de miniaturas
  tools/
    auth_tools.py               # fase 0
    analytics.py                # línea A
    research.py                 # línea B
    creative.py                 # línea C (tools + prompts)
    write.py                    # línea D
    publish.py                  # etapa 1b
scripts/live_smoke.py           # prueba real contra tu cuenta; la corrés vos, nunca CI
tests/
  fixtures/                     # respuestas JSON grabadas, sin datos sensibles
  test_*.py
docs/
  PLAN.md, setup-google-oauth.md, clients.md, quota.md, paquete.md
```

**Registro de herramientas.** Cada módulo de `tools/` expone `register(mcp, ctx)`; `server.py` los
descubre solo. Así las líneas de trabajo paralelas no tocan `server.py` y no hay conflictos.

`ctx` trae: `config`, `client` (lectura y escritura), `cache`, `quota`, `safety`, `source`
(ContentSource) y `images` (ImageProvider o `None`).

## 3. Configuración

`~/youtube-studio-mcp/config.toml` (versionado `config.example.toml`; el real, en `.gitignore`):

```toml
[canal]
id = "UC0cTruCfd6akE5Z6h422Aqg"
zona_horaria = "America/Argentina/Buenos_Aires"

[estandar]                       # lo que hoy chequea yt.py audit
idioma_principal = "es-419"
traducciones = ["en-US", "pt-BR", "ar"]
subtitulos = ["es-419", "en-US", "pt-BR", "ar"]
mismos_capitulos = true

[auth]
client_secrets = "secrets/client_secret.json"
token_lectura = "secrets/token-lectura.json"
token_escritura = "secrets/token-escritura.json"
ingresos = true                  # agrega yt-analytics-monetary.readonly

[cuota]
diaria = 10000
aviso = 0.8
presupuesto_por_corrida = 9600

[cache]
ruta = "secrets/cache.sqlite"

[fuente_local]
tipo = "horacio"
raiz = "~/Documents/Horacio"

[miniaturas]
carpeta_permitida = "~/Documents/Horacio"   # solo se leen imágenes debajo de esta carpeta
```

Permisos (scopes):
- lectura: `youtube.readonly`, `yt-analytics.readonly` (+ `yt-analytics-monetary.readonly` si `ingresos`)
- escritura: `youtube.force-ssl` (+ los de analytics). **No** se pide `youtube` completo.

## 4. Costos de cuota de referencia

| Operación | Unidades |
|---|---|
| lecturas (`*.list`) | 1 |
| `search.list` | 100 |
| `videos.update`, `playlists.insert`, `playlistItems.insert`, `commentThreads.insert` | 50 |
| `thumbnails.set` | 50 |
| `captions.insert` / `captions.update` | 400 |
| `captions.download` | 200 |
| `videos.insert` | 1600 |
| Analytics API | no consume cuota de Data API |

`quota.py` tiene esta tabla; cada herramienta declara su costo estimado antes de ejecutar.

## 5. Interfaz de contenido local (`local/base.py`)

```python
class ContentSource(Protocol):
    def videos(self) -> list[LocalVideo]: ...            # todo lo que hay localmente
    def find_by_youtube_id(self, vid: str) -> LocalVideo | None: ...
    def transcript(self, v: LocalVideo, lang: str = "es-419") -> Transcript | None: ...  # con tiempos si hay
    def subtitles(self, v: LocalVideo) -> dict[str, Path]: ...  # idioma -> .srt
    def package(self, v: LocalVideo) -> Paquete | None: ...     # ver §6
    def thumbnails(self, v: LocalVideo) -> list[Path]: ...
    def record_upload(self, v: LocalVideo, data: dict) -> Preview: ...  # única escritura: subida.json
```

Adaptador Horacio: encuentra el ID por `indice/fuentes.tsv`, `Shorts/subtitulos/mapa.json`,
`<video>/subida.json`, `youtube/respaldos/<fecha>-<ID>-*.json` y sufijos `[ID]` en nombres.
Ignora `.claude/worktrees/`, `99_temporales/`, `_revisar/`, `.venv/`.
Mapeo de idiomas: `ES→es-419`, `EN→en-US`, `PT-BR→pt-BR`, `AR→ar` (y `.es/.en-US/.pt-BR/.ar` en Shorts).
**Ojo:** el repo de Horacio está a mitad de una reorganización de carpetas; el adaptador apunta a la
estructura que quede después. Las rutas van en el adaptador, nunca en las herramientas.

## 6. Formatos compartidos

**`paquete.json`** (por video; lo genera la etapa `metadata` del pipeline; esquema en `docs/paquete.md`):
título, descripción, capítulos, etiquetas, categoría (27), idioma por defecto, `localizations`
por idioma, subtítulos (idioma → ruta), miniatura, playlist, `publish_at` opcional,
`made_for_kids`. Validación con pydantic, incluidos límites de YouTube (título ≤ 100, etiquetas
≤ 500 caracteres en total, miniatura ≤ 2 MB y 1280×720).

**`subida.json`**: se mantiene el formato que ya escriben los `subir*.py` de series (ID del video,
privacidad, hora de subida, miniatura, playlist, IDs de subtítulos por idioma), con dos campos
nuevos: `publish_at` y `estado`.

---

## 7. Fases y líneas de trabajo

### Fase 0 — Base (un solo agente, en `main`; bloquea todo lo demás)

Entregables:
- Reescritura sobre FastMCP + httpx + uv; `scripts/server.py` y `scripts/auth.py` originales se
  borran. Entrada: `uv run youtube-studio-mcp`.
- `auth.py`: login con PKCE, servidor local que ignora pedidos que no sean el callback y se cierra
  bien, dos perfiles de token, `chmod 600`, manejo de `invalid_grant` con mensaje claro
  ("volvé a loguearte con `uv run youtube-studio-auth lectura`"). Migración de `secrets/token.json`
  existente al perfil que corresponda según sus scopes.
- `client.py`, `quota.py`, `cache.py`, `safety.py`, `untrusted.py`, `config.py`.
- `local/base.py` e `images/base.py` (solo interfaces + validación de miniaturas).
- Herramientas: `youtube_auth_status`, `youtube_quota_status`.
- Errores de herramientas como resultado con `isError`, no como error de JSON-RPC.
- Tests de la base y `ruff` limpio. `scripts/live_smoke.py` con `channels.list(mine)`.
- Docs: `setup-google-oauth.md` (incluye pasar la app a **producción** para que el token no venza
  a los 7 días), `clients.md` (Claude Code, Claude Desktop, Pi).
- Actualizar la entrada `youtube-studio` de `~/.pi/agent/mcp.json` al nuevo comando (esto lo hace
  el agente principal, no el subagente).

Criterio de listo: `uv run pytest` verde, el servidor lista sus herramientas en Claude Code y en
Pi, `live_smoke.py` funciona con tu cuenta.

### Etapa 1 — En paralelo (un worktree, una rama y un PR por línea)

Cada línea toca **solo** su módulo de `tools/`, sus tests y sus fixtures (la línea C también
`local/horacio.py`). Si necesita algo de la base, lo pide en el PR en vez de cambiarlo.

**Línea A — Análisis del canal** (`tools/analytics.py`)
- `youtube_channel_overview`, `youtube_list_videos` (sin llamar a channels en cada página; uploads
  playlist en caché), `youtube_get_video`.
- `youtube_channel_analytics` y `youtube_video_analytics` con dimensiones elegibles: día, fuente de
  tráfico (+ detalle), país, edad/género, dispositivo, ubicación de reproducción, suscripto o no,
  tipo de contenido (Shorts/largo), ingresos.
- `youtube_retention(video_id)`: curva `audienceWatchRatio`.
- `youtube_top_videos(periodo, métrica)`, `youtube_channel_trends(periodo)` (comparación con el
  período anterior).
- `youtube_analytics_dump(ruta)`: el **mismo JSON** que hoy produce
  `youtube/datos/bajar_analytics.py`, para que `armar_informe.py` siga funcionando sin cambios.
  Comparar campo por campo con un dump existente.
- `youtube_audit(video_id | todos)`: las reglas de `yt.py audit` según `[estandar]`.
Caché: analytics de días cerrados sin vencimiento; del día actual, 1 h.

**Línea B — Investigación** (`tools/research.py`)
- `youtube_search(q, región, idioma, orden, tipo)` (100 unidades; caché 24 h).
- `youtube_competitors_list / add / remove` (lista en SQLite).
- `youtube_competitor_stats(canal)`, `youtube_competitor_videos(canal, n)`.
- `youtube_outliers(período)`: videos de la lista de competidores con vistas muy por encima de la
  mediana de su canal (relación vistas/mediana y vistas por día desde publicación).
- `youtube_trending(región, categoría)` (`videos.list chart=mostPopular`).
- `youtube_keyword_suggestions(semilla, idioma, región)`: autocompletado de YouTube
  (`suggestqueries.google.com`), **marcado como aproximado y no oficial**; caché 7 días; si falla,
  error claro, nunca rompe el resto.
- Todo texto ajeno pasa por `untrusted.py`.

**Línea C — Contenido local y creatividad** (`local/horacio.py`, `tools/creative.py`)
- Implementar `ContentSource` para Horacio (§5).
- `youtube_local_videos`, `youtube_video_context(video_id)`: datos + estadísticas + analytics
  resumidos + transcripción **local**; solo si no hay archivo local, `captions.download` de un
  video propio (200 unidades; caché sin vencimiento).
- `youtube_match_catamarca`: propone qué video del canal corresponde a cada episodio
  `EP-xx-yy` sin ID (comparando títulos), con nivel de confianza, guardado en SQLite; confirmar
  con `youtube_match_confirm`. No escribe en el repo de Horacio.
- Prompts MCP: títulos, descripción con capítulos, capítulos desde transcripción con tiempos,
  etiquetas, respuestas a comentarios, ideas de Shorts a partir de un video largo. Todos en español
  rioplatense y respetando `[estandar]`.

**Línea D — Escritura** (`tools/write.py`) — todas con preview/confirm, token de escritura,
guarda de canal y presupuesto.
- `youtube_update_video`: solo cambia los campos pedidos, sin pisar el resto del bloque
  (el problema documentado de `videos.update`); no hace PUT si no hay cambios; valida límites.
- `youtube_localizations_get / set`: títulos y descripciones por idioma.
- `youtube_captions_list / upload / replace / delete`: subir `.srt` locales (400 unidades c/u).
- `youtube_upload_thumbnail`: solo imágenes debajo de `carpeta_permitida`, validadas.
- `youtube_list_comments` (texto como no confiable), `youtube_reply_comment`, `youtube_post_comment`.
- Respaldo automático del estado anterior en `secrets/respaldos/<fecha>-<ID>-<acción>.json` antes
  de cada escritura confirmada.

### Etapa 1b — Publicación (después de A–D integradas)

**Línea E** (`tools/publish.py`)
- Esquema `paquete.json` + validación + `docs/paquete.md`.
- Conversores de una sola vez (script, no herramienta MCP) desde: tabla de `metadata.md` de las
  series, `metadata.json` de Catamarca, `upload-metadata.md`, `lote1_textos.py`. Escriben
  `paquete.json` nuevo con vista previa; no borran los originales.
- `youtube_package_check(video)`: valida el paquete contra `[estandar]` y lista lo que falta
  (por ejemplo, Catamarca no tiene títulos PT-BR/AR).
- `youtube_upload(video)`: `videos.insert` reanudable, **siempre privado**, luego miniatura,
  playlist y subtítulos en orden de prioridad (español primero); estado reanudable;
  registra en `subida.json`.
- `youtube_adopt_draft(video)`: encuentra el borrador subido a mano por título y le aplica el paquete.
- `youtube_schedule(video_id, fecha)`: `publishAt`, preservando el resto de `status`.
- `youtube_playlist_ensure(nombre)`.
- `youtube_verify(video)`: compara lo publicado con el paquete.

**Cambio de herramienta:** primero en paralelo con los scripts actuales en 1–2 videos, comparando
campo por campo. Recién después: dejar `subir_pillar.py` y los `subir*.py`, y retirar
`Shorts/token.json` y `~/.horacio_yt_token.json` **con confirmación del usuario**.

### Etapa 2 — Miniaturas generadas

Implementar un `ImageProvider` (local FLUX/ComfyUI, Gemini u OpenAI; vidIQ como respaldo). Se
decide al empezar la etapa. La interfaz y la validación ya quedan hechas en la fase 0.

### Fuera de alcance

Producción de video (pipeline de Horacio), redes sociales, y lo que solo existe en Studio:
pantallas finales, video relacionado de Shorts, tests A/B, doblaje automático, idoneidad para
anuncios, impresiones/CTR detallados.

---

## 8. Cómo se ejecuta con subagentes

| Paso | Quién | Dónde | Bloqueado por |
|---|---|---|---|
| Fase 0 | 1 subagente | rama `fase-0-base` → PR a `main` | — |
| Línea A | subagente | worktree `linea-a-analytics` | Fase 0 en `main` |
| Línea B | subagente | worktree `linea-b-research` | Fase 0 en `main` |
| Línea C | subagente | worktree `linea-c-local-creativo` | Fase 0 en `main` |
| Línea D | subagente | worktree `linea-d-escritura` | Fase 0 en `main` |
| Integración 1 | agente principal | `main` | A–D |
| Línea E | subagente | worktree `linea-e-publicacion` | Integración 1 |
| Corrida en paralelo con scripts | usuario + agente principal | — | Línea E |
| Etapa 2 | a definir | — | Etapa 1b |

Instrucciones para cada subagente:
- Leé este plan completo, después solo tu sección. No cambies la base ni otras líneas.
- TDD: fixtures grabadas en `tests/fixtures/<línea>/`, sin tokens ni datos personales.
- Nunca leas ni imprimas `secrets/*`, `.env`, `client_secret*.json`, `token*.json`.
- Nunca hagas llamadas reales a la API. Si necesitás verificar contra YouTube, agregá un caso a
  `scripts/live_smoke.py` y decilo en el PR.
- No escribas en `~/Documents/Horacio` (salvo tests contra una copia mínima en `tests/fixtures`).
- Antes de abrir el PR: `uv run pytest` y `uv run ruff check` limpios.
- PR contra `mart0vip/youtube-studio-mcp`, con la lista de herramientas nuevas, su costo de cuota y
  lo que quedó pendiente.

Revisión: el agente principal revisa cada PR (correctitud, principios §1, conflictos) antes de
integrar. El usuario aprueba la integración y cualquier paso que toque su canal real.
