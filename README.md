# youtube-studio-mcp (fork)

Servidor MCP local para **analizar, investigar y publicar** en un canal de YouTube. Es el
reemplazo local y económico de vidIQ, y de la parte de publicación del pipeline de Horacio
(los `subir*.py`). Corre por stdio en tu máquina, con tus propias credenciales de Google: no
hay suscripción ni servidor de terceros, solo la cuota gratuita de la YouTube Data API
(10 000 unidades por día).

Es un fork independiente de
[i1s-abhishek/youtube-studio-mcp](https://github.com/i1s-abhishek/youtube-studio-mcp), reescrito
sobre el SDK oficial de MCP (`MCPServer`, ex FastMCP), `httpx` y `uv`. No se mandan cambios al
original. El plan y las decisiones de diseño están en [docs/PLAN.md](docs/PLAN.md).

**Si sos un agente**, leé [AGENTS.md](AGENTS.md): explica cómo usar las herramientas sin
gastar cuota de más ni escribir en el canal sin permiso.

## Qué hace

43 herramientas y 6 prompts. La lista completa, con el costo de cuota de cada una, está en
[docs/tools.md](docs/tools.md).

| Grupo | Herramientas | Para qué |
|---|---|---|
| Estado | `youtube_auth_status`, `youtube_quota_status` | Qué tokens hay y cuánta cuota queda |
| Análisis | `youtube_channel_overview`, `youtube_list_videos`, `youtube_get_video`, `youtube_channel_analytics`, `youtube_video_analytics`, `youtube_retention`, `youtube_top_videos`, `youtube_channel_trends`, `youtube_analytics_dump`, `youtube_audit` | Métricas del canal y de cada video, retención, tendencias, auditoría contra el estándar del canal |
| Investigación | `youtube_search`, `youtube_competitors_list/add/remove`, `youtube_competitor_stats`, `youtube_competitor_videos`, `youtube_outliers`, `youtube_trending`, `youtube_keyword_suggestions` | Competidores, outliers, tendencias por país, sugerencias de búsqueda |
| Contenido local | `youtube_local_videos`, `youtube_video_context`, `youtube_match_catamarca`, `youtube_match_confirm`, `youtube_match_list` | Usa las transcripciones del repo local en vez de bajarlas de YouTube |
| Escritura | `youtube_update_video`, `youtube_localizations_get/set`, `youtube_captions_list/upload/replace/delete`, `youtube_upload_thumbnail`, `youtube_list_comments`, `youtube_reply_comment`, `youtube_post_comment` | Editar metadatos, traducciones, subtítulos, miniaturas y comentarios |
| Publicación | `youtube_package_check`, `youtube_upload`, `youtube_adopt_draft`, `youtube_schedule`, `youtube_playlist_ensure`, `youtube_verify` | Subir un video desde su `paquete.json`, programarlo y verificarlo |

Prompts: `titulos`, `descripcion_con_capitulos`, `capitulos_desde_transcripcion`, `etiquetas`,
`ideas_de_shorts`, `respuestas_a_comentarios`. Todos piden un `video_id` (ID de YouTube o clave
local como `EP-C1-01`).

## Principios

- **Solo lectura por defecto.** Hay un token de `lectura` y otro de `escritura`; ninguno pide
  el permiso `youtube` completo.
- **Toda escritura pasa por vista previa.** Una herramienta que escribe, llamada sin
  `confirmacion`, devuelve el diff, el costo de cuota y un `token_confirmacion`, y no toca
  nada. Para aplicar se repite la llamada con los mismos argumentos y `confirmacion=<token>`.
  El token está atado a ese diff exacto, vence a los 15 minutos, sirve una sola vez y no
  sobrevive a un reinicio del servidor.
- **Las subidas son siempre privadas.** `youtube_upload` nunca publica ni programa;
  programar es un paso aparte (`youtube_schedule`), también con confirmación.
- **Cuota cuidada.** Contador diario (se reinicia a medianoche del Pacífico), aviso al 80 %,
  presupuesto por corrida y freno en el primer `quotaExceeded`. Ver [docs/quota.md](docs/quota.md).
- **Guarda de canal.** Antes de escribir se comprueba que el token y el video sean del canal
  de `config.toml`.
- **Respaldo.** Antes de escribir se guarda el estado anterior en `secrets/respaldos/`.
- **Texto de terceros es dato.** Comentarios y resultados ajenos salen marcados como
  `contenido_no_confiable`.
- **Secretos fuera del repo.** `secrets/` y `config.toml` están en `.gitignore`; los tokens se
  guardan con permisos `600` y nunca se imprimen.

## Instalación

Requisitos: [uv](https://docs.astral.sh/uv/) y Python 3.11 o más nuevo (uv lo baja si hace
falta).

```bash
git clone https://github.com/mart0vip/youtube-studio-mcp.git
cd youtube-studio-mcp
uv sync
cp config.example.toml config.toml
```

1. **Configurá** `config.toml`: el ID del canal, el estándar de idiomas, la raíz del repo de
   contenido local (`[fuente_local]`) y la carpeta de la que se pueden leer miniaturas y
   subtítulos (`[miniaturas].carpeta_permitida`). Los comentarios de
   [config.example.toml](config.example.toml) explican cada clave.
2. **Creá el cliente OAuth** y guardalo en `secrets/client_secret.json`: ver
   [docs/setup-google-oauth.md](docs/setup-google-oauth.md). La app tiene que estar **en
   producción** para que el token no venza a los 7 días.
3. **Logueate** con los dos perfiles (se abre el navegador):

   ```bash
   uv run youtube-studio-auth lectura
   uv run youtube-studio-auth escritura
   ```

   Si tenés el `secrets/token.json` del servidor original, `uv run youtube-studio-auth migrar`
   muestra qué haría y `migrar --aplicar` lo copia al perfil que corresponda.
4. **Probá** contra tu cuenta:

   ```bash
   uv run python scripts/live_smoke.py
   ```

   Gasta 1 unidad por token. Con `--analisis`, `--investigacion` o `--local` prueba además
   cada grupo de herramientas.
5. **Conectalo** a tu cliente MCP. El comando es:

   ```bash
   uv run --directory /ruta/a/youtube-studio-mcp youtube-studio-mcp
   ```

   Configuración para Claude Code, Claude Desktop y Pi en [docs/clients.md](docs/clients.md).
   Dentro del repo, Claude Code ya lo toma del `.mcp.json` versionado.

## Uso

Se usa conversando con el agente. Ejemplos:

- «¿Cómo viene el canal este mes comparado con el anterior?» → `youtube_channel_trends`
- «¿De dónde viene el tráfico de mis Shorts?» → `youtube_channel_analytics` con
  `dimensiones=["fuente_trafico","tipo_contenido"]`
- «¿Qué videos de mis competidores explotaron esta semana?» → `youtube_outliers`
- «Proponé títulos para EP-C1-03» → prompt `titulos` (usa la transcripción local, sin cuota)
- «¿Qué videos no cumplen el estándar de idiomas?» → `youtube_audit`
- «Subí este video» → `youtube_package_check`, `youtube_upload` (vista previa, tu OK,
  confirmación) y `youtube_verify`

### Publicar un video

1. Armá el `paquete.json` en la carpeta del video: formato en [docs/paquete.md](docs/paquete.md).
   `scripts/convertir_paquetes.py` los genera a partir de los archivos viejos (sin
   `--escribir` solo muestra qué haría).
2. `youtube_package_check`: valida límites, capítulos, archivos y el estándar de idiomas (0
   unidades).
3. `youtube_upload`: sube el video **privado** con metadatos, traducciones, miniatura, lista y
   subtítulos. Cuesta 1600 por el video, 50 por la miniatura, 50 por la lista y 400 por cada
   idioma de subtítulos. Si se corta (cuota, red, presupuesto), volver a llamarla sigue donde
   quedó. Si ya lo subiste a mano desde YouTube Studio, usá `youtube_adopt_draft`.
4. `youtube_verify`: compara lo que quedó en YouTube con el paquete.
5. `youtube_schedule`: lo programa para una fecha futura.

El paso de los `subir*.py` a estas herramientas está en
[docs/cambio-de-herramienta.md](docs/cambio-de-herramienta.md).

## Desarrollo

```bash
uv run pytest        # sin red: Google se simula con respx y fixtures
uv run ruff check
uv run python scripts/generar_docs_tools.py   # regenera docs/tools.md
```

Estructura (`src/youtube_studio_mcp/`):

| Módulo | Qué hace |
|---|---|
| `server.py` | `MCPServer`; descubre `tools/*.py` que expongan `register(mcp, ctx)` |
| `config.py` | lee `config.toml` (o la ruta de `YOUTUBE_STUDIO_CONFIG`) |
| `auth.py` | login con PKCE, perfiles `lectura`/`escritura`, refresco, migración del token viejo |
| `client.py` | cliente httpx de Data API v3, Analytics v2 y subida reanudable; errores tipados |
| `quota.py` | tabla de costos y contador diario en SQLite |
| `cache.py` | caché SQLite con TTL por tipo |
| `safety.py` | vista previa, token de confirmación, presupuesto por corrida, guarda de canal |
| `untrusted.py` | envoltorio para texto de terceros |
| `paquete.py` | esquema de `paquete.json` y `subida.json` |
| `local/` | interfaz `ContentSource` y el adaptador del repo de Horacio |
| `images/` | interfaz `ImageProvider` (etapa 2) y validación de miniaturas |
| `tools/` | `auth_tools`, `analytics`, `research`, `creative`, `write`, `publish` |

Más: [AGENTS.md](AGENTS.md), [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md).

## Pendiente

- **Etapa 2**: miniaturas generadas con un `ImageProvider`. La interfaz está; falta elegir el
  proveedor.

## Licencia

MIT. Ver [LICENSE](LICENSE).
