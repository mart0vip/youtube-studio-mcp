# youtube-studio-mcp (fork)

Servidor MCP local para analizar, investigar y (de a poco) publicar en un canal de YouTube,
pensado como reemplazo local y económico de vidIQ. Corre por stdio en tu máquina, con tus
propias credenciales de Google.

Es un fork independiente de
[i1s-abhishek/youtube-studio-mcp](https://github.com/i1s-abhishek/youtube-studio-mcp), reescrito
sobre el SDK oficial de MCP (`MCPServer`, ex FastMCP), `httpx` y `uv`. No se mandan cambios al
original. El plan completo está en [docs/PLAN.md](docs/PLAN.md).

## Estado

**Fase 0 (base)**: autenticación con dos perfiles, cliente de la API, cuota, caché, seguridad de
escrituras e interfaces. Herramientas disponibles:

| Herramienta | Cuota |
|---|---|
| `youtube_auth_status` | 0 (1 por token con `verificar_canal`) |
| `youtube_quota_status` | 0 |

Detalle en [docs/tools.md](docs/tools.md). Las líneas A–E del plan agregan el resto.

## Principios

- **Solo lectura por defecto**: hay un token de `lectura` y otro de `escritura`; ninguno pide el
  permiso `youtube` completo.
- **Toda escritura pasa por vista previa**: sin `confirm: true` se devuelve el diff y el costo de
  cuota, y no se toca nada.
- **Cuota cuidada**: contador diario (se reinicia a medianoche del Pacífico), aviso al 80 %,
  presupuesto por corrida y freno en el primer `quotaExceeded`.
- **Guarda de canal**: antes de escribir se comprueba que el token sea del canal configurado.
- **Texto de terceros es dato**: comentarios y resultados ajenos salen marcados como no
  confiables.
- **Secretos**: `secrets/` y `config.toml` en `.gitignore`; tokens con permisos `600`, nunca se
  imprimen.

## Instalación

Requisitos: [uv](https://docs.astral.sh/uv/) y Python 3.11 o más nuevo (uv lo baja si hace
falta).

```bash
git clone https://github.com/mart0vip/youtube-studio-mcp.git
cd youtube-studio-mcp
uv sync
cp config.example.toml config.toml
```

1. Creá el cliente OAuth y guardalo en `secrets/client_secret.json`: ver
   [docs/setup-google-oauth.md](docs/setup-google-oauth.md) (incluye pasar la app a
   **producción** para que el token no venza a los 7 días).
2. Logueate con los dos perfiles:

   ```bash
   uv run youtube-studio-auth lectura
   uv run youtube-studio-auth escritura
   ```

   Si tenés el `secrets/token.json` del servidor original:
   `uv run youtube-studio-auth migrar` (vista previa) y `--aplicar` para copiarlo.
3. Probá contra tu cuenta (1 unidad por token): `uv run python scripts/live_smoke.py`.
4. Conectalo a tu cliente MCP: ver [docs/clients.md](docs/clients.md) (Claude Code, Claude
   Desktop, Pi). El comando es:

   ```bash
   uv run --directory /ruta/a/youtube-studio-mcp youtube-studio-mcp
   ```

## Desarrollo

```bash
uv run pytest        # sin red: Google se simula con respx y fixtures
uv run ruff check
```

Estructura (`src/youtube_studio_mcp/`):

| Módulo | Qué hace |
|---|---|
| `server.py` | `MCPServer`; descubre `tools/*.py` que expongan `register(mcp, ctx)` |
| `config.py` | lee `config.toml` |
| `auth.py` | login con PKCE, perfiles `lectura`/`escritura`, refresco, migración del token viejo |
| `client.py` | cliente httpx de Data API v3, Analytics v2 y subida; errores tipados |
| `quota.py` | tabla de costos y contador diario en SQLite |
| `cache.py` | caché SQLite con TTL por tipo |
| `safety.py` | vista previa/confirmación, presupuesto por corrida, guarda de canal |
| `untrusted.py` | envoltorio para texto de terceros |
| `local/base.py` | interfaz `ContentSource` (contenido local) |
| `images/base.py` | interfaz `ImageProvider` y validación de miniaturas |

Más: [docs/quota.md](docs/quota.md), [CONTRIBUTING.md](CONTRIBUTING.md),
[SECURITY.md](SECURITY.md).

## Licencia

MIT. Ver [LICENSE](LICENSE).
