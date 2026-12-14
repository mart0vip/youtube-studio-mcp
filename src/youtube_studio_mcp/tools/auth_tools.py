"""Fase 0: estado del login y de la cuota."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from mcp.types import ToolAnnotations

from ..auth import PERFILES, ErrorDeAuth, leer_token, nombre_corto, scopes_para
from ..errores import ErrorYouTubeStudio, herramienta_segura

NOTA_CUOTA = (
    "El contador es local: cuenta solo lo que pasó por este servidor. Si otros scripts usan el "
    "mismo proyecto de Google Cloud, el uso real es mayor (miralo en la consola de Google)."
)


def _iso(epoch: float) -> str | None:
    return datetime.fromtimestamp(epoch, UTC).isoformat() if epoch else None


def estado_de_auth(ctx: Any) -> dict[str, Any]:
    """Estado de los archivos de login, sin mostrar ningún valor secreto."""
    config = ctx.config
    pasos: list[str] = []
    perfiles: dict[str, Any] = {}
    secretos = config.ruta_client_secrets
    if not secretos.is_file():
        pasos.append("Falta el client secret: seguí docs/setup-google-oauth.md.")
    for perfil in PERFILES:
        ruta = config.ruta_token(perfil)
        info: dict[str, Any] = {"ruta": str(ruta), "existe": ruta.is_file()}
        try:
            token = leer_token(ruta, perfil)
        except ErrorDeAuth as exc:
            info["error"] = str(exc)
            token = None
        if token is None:
            pasos.append(f"Logueate con `uv run youtube-studio-auth {perfil}`.")
        else:
            modo = ruta.stat().st_mode & 0o777
            esperados = {nombre_corto(s) for s in scopes_para(perfil, config.auth.ingresos)}
            tiene = token.scopes_cortos()
            info.update(
                permisos=f"{modo:o}",
                permisos_ok=modo & 0o077 == 0,
                scopes=sorted(tiene),
                faltan=sorted(esperados - tiene),
                sobran=sorted(tiene - esperados),
                refresh_token=bool(token.refresh_token),
                access_token_vence=_iso(token.expires_at),
            )
            if not info["permisos_ok"]:
                pasos.append(f"Corregí los permisos: `chmod 600 {ruta}`.")
            if "youtube" in tiene:
                pasos.append(
                    f"El token de {perfil} tiene el permiso `youtube` completo: volvé a "
                    f"loguearte con `uv run youtube-studio-auth {perfil}`."
                )
            elif info["faltan"]:
                pasos.append(
                    f"Al token de {perfil} le faltan permisos ({', '.join(info['faltan'])}): "
                    f"volvé a loguearte con `uv run youtube-studio-auth {perfil}`."
                )
        perfiles[perfil] = info
    legado = config.ruta_token_legado
    if legado.exists():
        pasos.append(
            "Hay un token del servidor original (secrets/token.json): mirá qué haría la "
            "migración con `uv run youtube-studio-auth migrar`."
        )
    return {
        "config": str(config.origen)
        if config.origen
        else "valores por defecto (no hay config.toml)",
        "canal_configurado": config.canal.id,
        "client_secrets": {"ruta": str(secretos), "existe": secretos.is_file()},
        "perfiles": perfiles,
        "token_legado": {"ruta": str(legado), "existe": legado.exists()},
        "proximos_pasos": pasos,
    }


def register(mcp: Any, ctx: Any) -> None:
    @mcp.tool(
        annotations=ToolAnnotations(title="Estado del login", read_only_hint=True),
    )
    @herramienta_segura
    async def youtube_auth_status(verificar_canal: bool = False) -> dict[str, Any]:
        """Muestra qué tokens hay (lectura/escritura), sus permisos y qué falta, sin mostrar
        secretos. Con verificar_canal=true consulta a YouTube a qué canal pertenece cada token
        (channels.list, 1 unidad por token) y si coincide con el de config.toml."""
        estado = estado_de_auth(ctx)
        if verificar_canal:
            canales: dict[str, Any] = {}
            for perfil in PERFILES:
                if not estado["perfiles"][perfil]["existe"]:
                    continue
                try:
                    canal = await ctx.client.de(perfil).mi_canal(parte="id,snippet")
                except ErrorYouTubeStudio as exc:
                    canales[perfil] = {"error": str(exc)}
                    continue
                if canal is None:
                    canales[perfil] = {"error": "el token no tiene canal de YouTube asociado"}
                    continue
                canales[perfil] = {
                    "id": canal["id"],
                    "titulo": canal.get("snippet", {}).get("title"),
                    "coincide_con_config": canal["id"] == ctx.config.canal.id,
                }
            estado["canal_del_token"] = canales
        return estado

    @mcp.tool(
        annotations=ToolAnnotations(title="Estado de la cuota", read_only_hint=True),
    )
    @herramienta_segura
    def youtube_quota_status() -> dict[str, Any]:
        """Unidades de cuota de la YouTube Data API usadas hoy (día del Pacífico), cuánto queda,
        cuándo se reinicia y qué operaciones gastaron más. No consume cuota."""
        datos = ctx.quota.estado().model_dump()
        datos["presupuesto_por_corrida"] = ctx.config.cuota.presupuesto_por_corrida
        datos["nota"] = NOTA_CUOTA
        return datos
