#!/usr/bin/env python3
"""Prueba REAL contra tu cuenta de YouTube. La corrés vos, nunca CI ni los tests.

    uv run python scripts/live_smoke.py

Qué hace (solo lectura, 1 unidad de cuota por perfil con token):
- `channels.list(mine=true)` con el token de lectura y, si existe, con el de escritura.
- Compara el canal de cada token con `[canal].id` de config.toml.
- Muestra el estado del contador de cuota local.

No imprime tokens ni secretos. Las líneas de trabajo que necesiten verificar algo contra
YouTube agregan su caso acá (y lo avisan en el PR) en vez de hacer llamadas reales en los tests.
"""

from __future__ import annotations

import asyncio
import sys

from youtube_studio_mcp.auth import PERFILES
from youtube_studio_mcp.errores import ErrorYouTubeStudio
from youtube_studio_mcp.server import crear_contexto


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
        estado = ctx.quota.estado()
        print(
            f"Cuota local: {estado.usadas}/{estado.diaria} (se reinicia {estado.se_reinicia_local})"
        )
    finally:
        await ctx.http.aclose()
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(principal()))
