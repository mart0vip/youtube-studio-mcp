"""Línea D: validaciones puras, respaldos y el ayudante de subida del cliente."""

import json
import stat
from datetime import UTC, datetime

import pytest
import respx

from youtube_studio_mcp.client import UPLOAD_API, cuerpo_multipart
from youtube_studio_mcp.quota import costo
from youtube_studio_mcp.tools.write import (
    ErrorDeValidacion,
    guardar_respaldo,
    largo_tags,
    ruta_permitida,
    validar_idioma,
    validar_srt,
)

from .conftest import escribir_token

LEJOS = 4_000_000_000.0

SRT_OK = (
    "1\n00:00:01,000 --> 00:00:03,500\nHola\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\nChau\ncon dos líneas\n"
)


# --------------------------------------------------------------------------------------------
# SRT


def test_srt_valido_cuenta_bloques(tmp_path):
    p = tmp_path / "a.srt"
    p.write_text(SRT_OK, encoding="utf-8")
    assert validar_srt(p) == 2


def test_srt_con_bom_y_crlf(tmp_path):
    p = tmp_path / "a.srt"
    p.write_bytes(b"\xef\xbb\xbf" + SRT_OK.replace("\n", "\r\n").encode("utf-8"))
    assert validar_srt(p) == 2


def test_srt_que_no_es_utf8(tmp_path):
    p = tmp_path / "a.srt"
    p.write_bytes(SRT_OK.encode("latin-1"))
    with pytest.raises(ErrorDeValidacion, match="UTF-8"):
        validar_srt(p)


@pytest.mark.parametrize(
    "texto",
    [
        "",
        "hola, esto no es un srt\n",
        "1\n00:00:01 --> 00:00:03\nSin milisegundos\n",
        "1\n00:00:01,000 --> 00:00:03,000\n\n",  # bloque sin texto
        "uno\n00:00:01,000 --> 00:00:03,000\nÍndice no numérico\n",
    ],
)
def test_srt_mal_formado(tmp_path, texto):
    p = tmp_path / "a.srt"
    p.write_text(texto, encoding="utf-8")
    with pytest.raises(ErrorDeValidacion):
        validar_srt(p)


# --------------------------------------------------------------------------------------------
# Rutas permitidas


def test_ruta_permitida(tmp_path):
    raiz = tmp_path / "permitida"
    (raiz / "sub").mkdir(parents=True)
    dentro = raiz / "sub" / "a.srt"
    dentro.write_text("x")
    afuera = tmp_path / "b.srt"
    afuera.write_text("x")
    assert ruta_permitida(dentro, raiz) == dentro.resolve()
    with pytest.raises(ErrorDeValidacion, match="debajo de"):
        ruta_permitida(afuera, raiz)
    with pytest.raises(ErrorDeValidacion, match="debajo de"):
        ruta_permitida(raiz / ".." / "b.srt", raiz)
    with pytest.raises(ErrorDeValidacion, match="No existe"):
        ruta_permitida(raiz / "nada.srt", raiz)


def test_ruta_permitida_no_se_escapa_con_symlink(tmp_path):
    raiz = tmp_path / "permitida"
    raiz.mkdir()
    afuera = tmp_path / "secreto.srt"
    afuera.write_text("x")
    (raiz / "atajo.srt").symlink_to(afuera)
    with pytest.raises(ErrorDeValidacion, match="debajo de"):
        ruta_permitida(raiz / "atajo.srt", raiz)


# --------------------------------------------------------------------------------------------
# Límites


def test_largo_tags_cuenta_comas_y_comillas():
    assert largo_tags([]) == 0
    assert largo_tags(["abc"]) == 3
    assert largo_tags(["abc", "de"]) == 6  # "abc,de"
    assert largo_tags(["dos palabras"]) == 14  # va entre comillas


@pytest.mark.parametrize("codigo", ["es-419", "en-US", "pt-BR", "ar", "es"])
def test_idiomas_validos(codigo):
    assert validar_idioma(codigo) == codigo


@pytest.mark.parametrize("codigo", ["", "español", "es_419", "EN", "e"])
def test_idiomas_invalidos(codigo):
    with pytest.raises(ErrorDeValidacion):
        validar_idioma(codigo)


# --------------------------------------------------------------------------------------------
# Respaldos


def test_respaldo_con_permisos_y_sin_pisar(config):
    momento = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
    r1 = guardar_respaldo(config, "vidPrueba01", "update_video", {"a": 1}, ahora=momento)
    r2 = guardar_respaldo(config, "vidPrueba01", "update_video", {"a": 2}, ahora=momento)
    carpeta = config.base / "secrets" / "respaldos"
    assert r1.parent == carpeta.resolve()
    assert r1.name == "2026-12-14-vidPrueba01-update_video.json"
    assert r2 != r1 and r2.name.startswith("2026-12-14-vidPrueba01-update_video")
    assert stat.S_IMODE(carpeta.stat().st_mode) == 0o700
    for r in (r1, r2):
        assert stat.S_IMODE(r.stat().st_mode) == 0o600
    datos = json.loads(r1.read_text(encoding="utf-8"))
    assert datos["estado_anterior"] == {"a": 1}
    assert datos["objetivo"] == "vidPrueba01" and datos["accion"] == "update_video"
    assert json.loads(r2.read_text(encoding="utf-8"))["estado_anterior"] == {"a": 2}


def test_respaldo_limpia_nombres_raros(config):
    r = guardar_respaldo(config, "../../etc/x", "acción rara", {}, ahora=datetime.now(UTC))
    assert r.parent == (config.base / "secrets" / "respaldos").resolve()
    assert "/" not in r.name.removesuffix(".json").split("-", 3)[-1]


# --------------------------------------------------------------------------------------------
# Cuota y subida


def test_costos_de_la_linea_d():
    assert costo("captions.list") == 50
    assert costo("captions.insert") == 400
    assert costo("captions.update") == 400
    assert costo("captions.delete") == 50
    assert costo("thumbnails.set") == 50
    assert costo("comments.insert") == 50
    assert costo("commentThreads.insert") == 50
    assert costo("commentThreads.list") == 1
    assert costo("comments.list") == 1


def test_cuerpo_multipart():
    cuerpo, tipo = cuerpo_multipart({"snippet": {"name": "ñ"}}, b"1\nhola\n", "text/plain", "SEP")
    assert tipo == "multipart/related; boundary=SEP"
    assert cuerpo == (
        b"--SEP\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
        + json.dumps({"snippet": {"name": "ñ"}}, ensure_ascii=False).encode()
        + b"\r\n--SEP\r\nContent-Type: text/plain\r\n\r\n1\nhola\n\r\n--SEP--\r\n"
    )
    with pytest.raises(ValueError):
        cuerpo_multipart({}, b"--SEP adentro", "text/plain", "SEP")


@pytest.mark.anyio
@respx.mock
async def test_subir_multipart_y_media(ctx, config):
    escribir_token(config, "escritura", "token_legado_force_ssl.json", LEJOS)
    cap = respx.post(f"{UPLOAD_API}/captions").respond(200, json={"id": "nueva"})
    mini = respx.post(f"{UPLOAD_API}/thumbnails/set").respond(200, json={"items": []})
    cli = ctx.client.escritura

    r = await cli.subir(
        "captions.insert",
        params={"part": "snippet"},
        metadatos={"snippet": {"videoId": "v"}},
        contenido=b"srt",
        tipo="application/octet-stream",
    )
    assert r == {"id": "nueva"}
    req = cap.calls.last.request
    assert req.url.params["uploadType"] == "multipart" and req.url.params["part"] == "snippet"
    assert req.headers["Content-Type"].startswith("multipart/related; boundary=")
    assert b'{"snippet": {"videoId": "v"}}' in req.content and b"srt" in req.content

    await cli.subir("thumbnails.set", params={"videoId": "v"}, contenido=b"png", tipo="image/png")
    req = mini.calls.last.request
    assert req.url.params["uploadType"] == "media" and req.url.params["videoId"] == "v"
    assert req.headers["Content-Type"] == "image/png" and req.content == b"png"
    assert ctx.quota.usadas() == 450
