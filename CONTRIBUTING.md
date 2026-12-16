# Cómo contribuir

Este fork se trabaja según [docs/PLAN.md](docs/PLAN.md): una rama y un PR por línea de trabajo.

## Entorno

```bash
uv sync                 # instala dependencias (Python >= 3.11)
uv run pytest           # tests (sin red: todo con respx y fixtures)
uv run ruff check       # lint
uv run ruff format      # formato
```

## Reglas

- Cada herramienta nueva va en `src/youtube_studio_mcp/tools/<módulo>.py` y expone
  `register(mcp, ctx)`; `server.py` la descubre sola.
- Las escrituras pasan por `ctx.safety.ejecutar(...)` (vista previa + `confirmacion` con token).
- El texto de terceros sale envuelto con `untrusted.no_confiable(...)`.
- Nada de llamadas reales a Google en los tests. Si hace falta verificar contra YouTube, se
  agrega un caso a `scripts/live_smoke.py`.
- Nunca se commitean `secrets/*`, `config.toml`, tokens ni bases `*.sqlite`.
