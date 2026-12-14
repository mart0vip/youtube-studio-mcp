#!/usr/bin/env python3
"""Prueba REAL contra tu cuenta de YouTube. La corrés vos, nunca CI ni los tests.

    uv run python scripts/live_smoke.py

Qué hace (solo lectura, 1 unidad de cuota por perfil con token):
- `channels.list(mine=true)` con el token de lectura y, si existe, con el de escritura.
- Compara el canal de cada token con `[canal].id` de config.toml.
- Muestra el estado del contador de cuota local.
- Con `--investigacion` (línea B): últimos 5 videos del canal propio por la playlist de subidas
  (~3 unidades) y una consulta al autocompletado de YouTube (sin cuota).

No imprime tokens ni secretos. Las líneas de trabajo que necesiten verificar algo contra
YouTube agregan su caso acá (y lo avisan en el PR) en vez de hacer llamadas reales en los tests.
"""

from __future__ import annotations

import asyncio
import sys

from youtube_studio_mcp.auth import PERFILES
from youtube_studio_mcp.errores import ErrorYouTubeStudio
from youtube_studio_mcp.server import crear_contexto


async def investigacion(ctx) -> int:
    """Línea B, solo lectura (~3 unidades, nunca search.list): estadísticas y últimos 5 videos
    del canal propio por la playlist de subidas, y una consulta al autocompletado (sin cuota).
    Se corre con `--investigacion`."""
    from mcp import Client
    from mcp.server.mcpserver import MCPServer

    from youtube_studio_mcp.tools import research

    mcp = MCPServer("smoke")
    research.register(mcp, ctx)
    fallas = 0
    async with Client(mcp) as c:
        pruebas = [
            ("youtube_competitor_videos", {"canal": ctx.config.canal.id, "n": 5}),
            ("youtube_keyword_suggestions", {"semilla": "historia argentina", "region": "AR"}),
        ]
        for herramienta, args in pruebas:
            r = await c.call_tool(herramienta, args)
            if r.is_error:
                print(f"[investigación] {herramienta} ERROR: {r.content[0].text}")
                fallas += 1
                continue
            d = r.structured_content or {}
            cantidad = len(d.get("videos") or []) or d.get("total")
            print(
                f"[investigación] {herramienta} OK: {cantidad} resultados, "
                f"{d.get('cuota', {}).get('unidades_gastadas')} u."
            )
    return fallas


async def principal() -> int:
    ctx = crear_contexto()
    esperado = ctx.config.canal.id
    fallas = 0
    try:
        for perfil in PERFILES:
            ruta = ctx.config.ruta_token(perfil)
            if not ruta.exists():
                print(f"[{perfil}] sin token ({ruta}); lo salteo.")
                continue
            try:
                canal = await ctx.client.de(perfil).mi_canal(parte="id,snippet,statistics")
            except ErrorYouTubeStudio as exc:
                print(f"[{perfil}] ERROR: {exc}")
                fallas += 1
                continue
            if canal is None:
                print(f"[{perfil}] ERROR: el token no tiene canal asociado.")
                fallas += 1
                continue
            titulo = canal.get("snippet", {}).get("title")
            stats = canal.get("statistics", {})
            ok = canal["id"] == esperado
            print(
                f"[{perfil}] {canal['id']} «{titulo}» "
                f"suscriptores={stats.get('subscriberCount')} videos={stats.get('videoCount')} "
                f"{'OK' if ok else f'NO COINCIDE con config ({esperado})'}"
            )
            fallas += 0 if ok else 1
        if "--investigacion" in sys.argv:
            fallas += await investigacion(ctx)
        estado = ctx.quota.estado()
        print(
            f"Cuota local: {estado.usadas}/{estado.diaria} (se reinicia {estado.se_reinicia_local})"
        )
    finally:
        await ctx.http.aclose()
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(principal()))
