#!/usr/bin/env python3
"""Regenera docs/tools.md a partir de las herramientas que expone el servidor.

Levanta el servidor por stdio, pide tools/list y escribe una tabla con el nombre, el módulo
(línea de trabajo) y la descripción de cada herramienta. No llama a YouTube.

Uso: uv run python scripts/generar_docs_tools.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
DESTINO = RAIZ / "docs" / "tools.md"

GRUPOS = [
    ("Estado y cuota", ("youtube_auth_status", "youtube_quota_status")),
    (
        "Análisis del canal (línea A)",
        (
            "youtube_channel_overview",
            "youtube_list_videos",
            "youtube_get_video",
            "youtube_channel_analytics",
            "youtube_video_analytics",
            "youtube_retention",
            "youtube_top_videos",
            "youtube_channel_trends",
            "youtube_analytics_dump",
            "youtube_audit",
        ),
    ),
    (
        "Investigación (línea B)",
        (
            "youtube_search",
            "youtube_competitors_list",
            "youtube_competitors_add",
            "youtube_competitors_remove",
            "youtube_competitor_stats",
            "youtube_competitor_videos",
            "youtube_outliers",
            "youtube_trending",
            "youtube_keyword_suggestions",
        ),
    ),
    (
        "Contenido local y creatividad (línea C)",
        (
            "youtube_local_videos",
            "youtube_video_context",
            "youtube_match_catamarca",
            "youtube_match_confirm",
            "youtube_match_list",
        ),
    ),
    (
        "Escritura (línea D) — todas con vista previa y token de confirmación",
        (
            "youtube_update_video",
            "youtube_localizations_get",
            "youtube_localizations_set",
            "youtube_captions_list",
            "youtube_captions_upload",
            "youtube_captions_replace",
            "youtube_captions_delete",
            "youtube_upload_thumbnail",
            "youtube_list_comments",
            "youtube_reply_comment",
            "youtube_post_comment",
        ),
    ),
    (
        "Publicación (línea E) — paquete.json; las que escriben, con vista previa y token",
        (
            "youtube_package_check",
            "youtube_upload",
            "youtube_adopt_draft",
            "youtube_schedule",
            "youtube_playlist_ensure",
            "youtube_verify",
        ),
    ),
]


def pedir(metodo: str) -> dict:
    """Levanta el servidor por stdio, hace una sola consulta y devuelve su `result`.

    Una consulta por proceso: si se mandan varias juntas, al cerrarse la entrada el servidor
    puede cortar las que todavía no respondió.
    """
    mensajes = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "generar_docs_tools", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": metodo},
    ]
    # Se cierra stdin recién después de leer la respuesta: si se cierra antes, el servidor
    # puede terminar sin contestar el último pedido.
    proc = subprocess.Popen(
        [sys.executable, "-m", "youtube_studio_mcp.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=RAIZ,
        env={**os.environ},
    )
    if proc.stdin is None or proc.stdout is None:
        raise SystemExit("No se pudo abrir el servidor.")
    try:
        for m in mensajes:
            proc.stdin.write(json.dumps(m) + "\n")
        proc.stdin.flush()
        for linea in proc.stdout:
            try:
                m = json.loads(linea)
            except json.JSONDecodeError:
                continue
            if m.get("id") == 2:
                return m.get("result") or {}
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
        error = proc.stderr.read() if proc.stderr else ""
    raise SystemExit(f"El servidor no devolvió {metodo}.\n{(error or '')[-2000:]}")


def listar() -> tuple[list[dict], list[dict]]:
    """Devuelve (herramientas, prompts) tal como los expone el servidor."""
    return pedir("tools/list")["tools"], pedir("prompts/list").get("prompts", [])


def limpiar(texto: str) -> str:
    texto = re.sub(r"\s+", " ", texto or "").strip()
    return texto.replace("|", "\\|")


def main() -> None:
    lista, prompts = listar()
    herramientas = {h["name"]: h for h in lista}
    partes = [
        "# Herramientas",
        "",
        "Generado con `uv run python scripts/generar_docs_tools.py` a partir de lo que expone el",
        "servidor. La cuota de cada herramienta está en su descripción; la tabla de costos por",
        "operación, en [quota.md](quota.md).",
        "",
    ]
    vistas: set[str] = set()
    for titulo, nombres in GRUPOS:
        partes += [f"## {titulo}", "", "| Herramienta | Qué hace |", "|---|---|"]
        for nombre in nombres:
            if nombre in herramientas:
                descripcion = limpiar(herramientas[nombre].get("description"))
                partes.append(f"| `{nombre}` | {descripcion} |")
                vistas.add(nombre)
        partes.append("")
    resto = sorted(set(herramientas) - vistas)
    if resto:
        partes += ["## Otras", "", "| Herramienta | Qué hace |", "|---|---|"]
        partes += [f"| `{n}` | {limpiar(herramientas[n].get('description'))} |" for n in resto]
        partes.append("")
    if prompts:
        partes += [
            "## Prompts (línea C)",
            "",
            "Plantillas que le dicen al modelo qué herramientas usar; todas piden `video_id` (ID",
            "de YouTube o clave local) y respetan `[estandar]` de config.toml.",
            "",
            "| Prompt | Qué hace |",
            "|---|---|",
        ]
        partes += [
            f"| `{p['name']}` | {limpiar(p.get('title') or p.get('description'))} |"
            for p in sorted(prompts, key=lambda p: p["name"])
        ]
        partes.append("")
    partes += [
        "Los errores previstos (falta login, `invalid_grant`, cuota agotada, canal incorrecto,",
        "token de confirmación inválido…) vuelven como resultado de la herramienta con",
        "`isError: true` y un mensaje en castellano, no como error de protocolo.",
        "",
    ]
    DESTINO.write_text("\n".join(partes), encoding="utf-8")
    print(f"{len(herramientas)} herramientas y {len(prompts)} prompts → {DESTINO}")


if __name__ == "__main__":
    main()
