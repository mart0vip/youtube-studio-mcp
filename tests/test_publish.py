"""Línea E: herramientas de publicación de punta a punta por MCP (respx, carpetas temporales).

Nada toca YouTube ni el repo real de Horacio: el repo es un árbol sintético en tmp y toda la API
está simulada, incluida la subida reanudable por trozos.
"""

from __future__ import annotations

import json
import re
import struct
from pathlib import Path

import httpx
import pytest
import respx
from mcp import Client

from youtube_studio_mcp.client import DATA_API, UPLOAD_API
from youtube_studio_mcp.config import cargar_config
from youtube_studio_mcp.server import crear_servidor
from youtube_studio_mcp.tools import publish

from .conftest import escribir_token
from .conftest import fixture_json as fixture_base

LEJOS = 4_000_000_000.0
CANAL = "UC0cTruCfd6akE5Z6h422Aqg"
SESION = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=XYZ"
NUEVO = "NUEVOvideo1"
CARPETA = "Serie/episodios/uno"
VIDEO_BYTES = bytes(range(256)) * 4  # 1024 bytes
DESCRIPCION = {
    "es-419": "Un episodio.\n\nCAPÍTULOS\n0:00 Intro\n0:30 Medio\n1:00 Final\n\n#Prueba",
    "en-US": "An episode.\n\nCHAPTERS\n0:00 Intro\n0:30 Middle\n1:00 End",
    "pt-BR": "Um episódio.\n\nCAPÍTULOS\n0:00 Intro\n0:30 Meio\n1:00 Fim",
    "ar": "حلقة.\n\nالفصول\n0:00 مقدمة\n0:30 وسط\n1:00 نهاية",
}
SRT = "1\n00:00:01,000 --> 00:00:03,000\nHola\n"

pytestmark = pytest.mark.anyio


def png(ancho: int = 1280, alto: int = 720) -> bytes:
    ihdr = struct.pack(">IIBBBBB", ancho, alto, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\0" * 4


def paquete_base(**cambios) -> dict:
    datos = {
        "video": "uno.mp4",
        "title": "Uno: el primer episodio",
        "description": DESCRIPCION["es-419"],
        "chapters": [
            {"t": "0:00", "titulo": "Intro"},
            {"t": "0:30", "titulo": "Medio"},
            {"t": "1:00", "titulo": "Final"},
        ],
        "tags": ["uno", "prueba", "Horacio Anselmi"],
        "localizations": {
            "en-US": {"title": "One: the first episode", "description": DESCRIPCION["en-US"]},
            "pt-BR": {"title": "Um: o primeiro episódio", "description": DESCRIPCION["pt-BR"]},
            "ar": {"title": "الحلقة الأولى", "description": DESCRIPCION["ar"]},
        },
        "subtitles": {
            "ar": "uno_AR.srt",
            "en-US": "uno_EN.srt",
            "es-419": "uno_ES.srt",
            "pt-BR": "uno_PT-BR.srt",
        },
        "thumbnail": "miniatura/final/uno-miniatura.png",
        "playlist": {"titulo": "Serie de prueba", "descripcion": "Episodios de prueba."},
        "publish_at": "2026-12-20T18:00:00-03:00",
        "made_for_kids": False,
    }
    datos.update(cambios)
    return datos


@pytest.fixture
def raiz(carpeta: Path) -> Path:
    r = carpeta / "Horacio"
    c = r / CARPETA
    (c / "miniatura" / "final").mkdir(parents=True)
    (c / "uno.mp4").write_bytes(VIDEO_BYTES)
    (c / "miniatura" / "final" / "uno-miniatura.png").write_bytes(png())
    for suf in ("ES", "EN", "PT-BR", "AR"):
        (c / f"uno_{suf}.srt").write_text(SRT, encoding="utf-8")
    escribir_paquete(r)
    return r


def escribir_paquete(raiz: Path, **cambios) -> None:
    (raiz / CARPETA / "paquete.json").write_text(
        json.dumps(paquete_base(**cambios), ensure_ascii=False), encoding="utf-8"
    )


@pytest.fixture
def config(carpeta: Path, raiz: Path):
    (carpeta / "config.toml").write_text(
        f"""
[canal]
id = "{CANAL}"

[cuota]
diaria = 10000
presupuesto_por_corrida = 9600

[fuente_local]
tipo = "horacio"
raiz = "{raiz}"

[miniaturas]
carpeta_permitida = "{raiz}"
""",
        encoding="utf-8",
    )
    return cargar_config(carpeta / "config.toml")


@pytest.fixture
def tokens(config):
    escribir_token(config, "escritura", "token_legado_force_ssl.json", LEJOS)
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)


@pytest.fixture
async def mcp(ctx, tokens):
    async with Client(crear_servidor(ctx)) as c:
        yield c


@pytest.fixture(autouse=True)
def trozos_chicos(monkeypatch):
    monkeypatch.setattr(publish, "TAMANO_TROZO", 300)  # 1024 bytes → 4 trozos


def canal_json(canal: str = CANAL) -> dict:
    datos = fixture_base("channels_list_mine.json")
    datos["items"][0]["id"] = canal
    datos["items"][0]["contentDetails"] = {"relatedPlaylists": {"uploads": "UUsubidas"}}
    return datos


class Sesion:
    """Simula la URI de una subida reanudable de Google."""

    def __init__(self, total: int = len(VIDEO_BYTES), cortar_en: int | None = None):
        self.total = total
        self.recibido = 0
        self.puts = 0
        self.cortar_en = cortar_en
        self.consultas = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        rango = request.headers["Content-Range"]
        if rango.startswith("bytes */"):
            self.consultas += 1
            return self._parcial()
        self.puts += 1
        if self.cortar_en == self.puts:
            raise httpx.ConnectError("se cortó")
        m = re.match(r"bytes (\d+)-(\d+)/(\d+)", rango)
        assert m, rango
        inicio, fin, total = map(int, m.groups())
        assert inicio == self.recibido and total == self.total
        assert len(request.content) == fin - inicio + 1
        self.recibido = fin + 1
        if self.recibido == self.total:
            return httpx.Response(201, json={"id": NUEVO, "status": {"privacyStatus": "private"}})
        return self._parcial()

    def _parcial(self) -> httpx.Response:
        headers = {"Range": f"bytes=0-{self.recibido - 1}"} if self.recibido else {}
        return httpx.Response(308, headers=headers)


class Mocks:
    def __init__(self, sesion: Sesion | None = None, subidas: list[dict] | None = None):
        self.sesion = sesion or Sesion()
        self.orden: list[str] = []
        self.canal = respx.get(f"{DATA_API}/channels").respond(200, json=canal_json())
        self.items_subidas = respx.get(f"{DATA_API}/playlistItems").mock(
            side_effect=self._playlist_items
        )
        self.subidas = subidas or []
        self.videos = respx.get(f"{DATA_API}/videos").mock(side_effect=self._videos)
        self.listas = respx.get(f"{DATA_API}/playlists").respond(200, json={"items": []})
        self.inicio = respx.post(f"{UPLOAD_API}/videos").mock(side_effect=self._inicio)
        self.trozos = respx.put(SESION).mock(side_effect=self.sesion)
        self.miniatura = respx.post(f"{UPLOAD_API}/thumbnails/set").mock(
            side_effect=self._anotar("miniatura", {})
        )
        self.crear_lista = respx.post(f"{DATA_API}/playlists").mock(
            side_effect=self._anotar(
                "crear_lista", {"id": "PLnueva", "status": {"privacyStatus": "private"}}
            )
        )
        self.alta = respx.post(f"{DATA_API}/playlistItems").mock(
            side_effect=self._anotar("alta", {"id": "PI1"})
        )
        self.pistas = respx.post(f"{UPLOAD_API}/captions").mock(side_effect=self._pista)
        self.fallar_pista: str | None = None

    def _playlist_items(self, request: httpx.Request) -> httpx.Response:
        ids = [{"contentDetails": {"videoId": v["id"]}} for v in self.subidas]
        return httpx.Response(200, json={"items": ids, "pageInfo": {"totalResults": len(ids)}})

    def _videos(self, request: httpx.Request) -> httpx.Response:
        pedidos = request.url.params.get("id", "").split(",")
        return httpx.Response(200, json={"items": [v for v in self.subidas if v["id"] in pedidos]})

    def _inicio(self, request: httpx.Request) -> httpx.Response:
        self.orden.append("video")
        return httpx.Response(200, headers={"Location": SESION})

    def _anotar(self, nombre: str, respuesta: dict):
        def fn(request: httpx.Request) -> httpx.Response:
            self.orden.append(nombre)
            return httpx.Response(200, json=respuesta)

        return fn

    def _pista(self, request: httpx.Request) -> httpx.Response:
        idioma = re.search(rb'"language": "([^"]+)"', request.content).group(1).decode()
        if self.fallar_pista == idioma:
            return httpx.Response(403, json=fixture_base("error_quota_exceeded.json"))
        self.orden.append(f"pista:{idioma}")
        return httpx.Response(200, json={"id": f"CAP-{idioma}"})


async def ok(mcp, nombre: str, args: dict) -> dict:
    r = await mcp.call_tool(nombre, args)
    assert not r.is_error, r.content[0].text
    return r.structured_content


async def falla(mcp, nombre: str, args: dict) -> str:
    r = await mcp.call_tool(nombre, args)
    assert r.is_error, r.structured_content
    return r.content[0].text


async def confirmar(mcp, nombre: str, args: dict) -> tuple[dict, dict]:
    previa = await ok(mcp, nombre, args)
    assert previa["token_confirmacion"], previa
    return previa, await ok(mcp, nombre, {**args, "confirmacion": previa["token_confirmacion"]})


def subida(raiz: Path) -> dict:
    return json.loads((raiz / CARPETA / "subida.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------------------------
# Registro y revisión del paquete


async def test_registra_las_herramientas(mcp):
    nombres = {t.name for t in (await mcp.list_tools()).tools}
    assert {
        "youtube_package_check",
        "youtube_upload",
        "youtube_adopt_draft",
        "youtube_schedule",
        "youtube_playlist_ensure",
        "youtube_verify",
    } <= nombres


@respx.mock(assert_all_called=False)
async def test_package_check_no_llama_a_youtube(mcp, ctx):
    r = await ok(mcp, "youtube_package_check", {"video": CARPETA})
    assert r["valido"] and r["completo"] and r["costo"] == 0
    assert r["capitulos"] == 3 and r["idiomas"] == ["es-419", "ar", "en-US", "pt-BR"]
    assert r["publish_at_utc"] == "2026-12-20T21:00:00Z"
    assert not respx.calls and ctx.quota.usadas() == 0


async def test_package_check_lista_lo_que_falta(mcp, raiz):
    escribir_paquete(
        raiz,
        localizations={"en-US": paquete_base()["localizations"]["en-US"]},
        subtitles={"es-419": "uno_ES.srt", "en-US": "uno_EN.srt"},
    )
    r = await ok(mcp, "youtube_package_check", {"video": str(raiz / CARPETA)})
    assert r["valido"] and not r["completo"]
    assert r["faltantes"] == [
        "traducción pt-BR (título y descripción).",
        "traducción ar (título y descripción).",
        "subtítulo pt-BR.",
        "subtítulo ar.",
    ]


async def test_paquete_fuera_del_repo_o_inexistente(mcp, tmp_path):
    assert "fuera del repo" in await falla(mcp, "youtube_package_check", {"video": str(tmp_path)})
    assert "No encontré" in await falla(mcp, "youtube_package_check", {"video": "NOEXISTE123"})


# --------------------------------------------------------------------------------------------
# youtube_upload


@respx.mock
async def test_upload_vista_previa_no_toca_nada(mcp, raiz):
    m = Mocks()
    previa = await ok(mcp, "youtube_upload", {"video": CARPETA})
    assert not m.inicio.called and not m.trozos.called and not m.pistas.called
    assert not m.miniatura.called and not m.crear_lista.called
    assert [(p["paso"], p["costo"], p["estado"]) for p in previa["plan"]] == [
        ("video", 1600, "se hace"),
        ("miniatura", 50, "se hace"),
        ("playlist", 100, "se hace"),
        ("subtitulos:es-419", 400, "se hace"),
        ("subtitulos:en-US", 400, "se hace"),
        ("subtitulos:pt-BR", 400, "se hace"),
        ("subtitulos:ar", 400, "se hace"),
    ]
    assert previa["costo_estimado"] == previa["costo_esta_corrida"] == 3350
    assert previa["privacidad"] == "private" and "youtube_schedule" in previa["programacion"]
    assert previa["token_confirmacion"] and "aplicado" not in previa
    assert not (raiz / CARPETA / "subida.json").exists()


@respx.mock
async def test_upload_completo_privado_y_sin_publish_at(mcp, raiz, ctx):
    m = Mocks()
    _, final = await confirmar(mcp, "youtube_upload", {"video": CARPETA})
    assert final["aplicado"] and final["resultado"]["completo"], final
    # inicio de la sesión: privado, sin publishAt (aunque el paquete tenga publish_at)
    req = m.inicio.calls.last.request
    assert req.url.params["uploadType"] == "resumable"
    assert req.url.params["notifySubscribers"] == "false"
    assert req.url.params["part"] == "snippet,status,localizations"
    assert req.headers["X-Upload-Content-Length"] == str(len(VIDEO_BYTES))
    cuerpo = json.loads(req.content)
    assert cuerpo["status"]["privacyStatus"] == "private"
    assert "publishAt" not in cuerpo["status"]
    assert cuerpo["snippet"]["categoryId"] == "27"
    assert cuerpo["snippet"]["defaultLanguage"] == "es-419"
    assert set(cuerpo["localizations"]) == {"en-US", "pt-BR", "ar"}
    # los trozos llegaron completos y en orden
    assert m.sesion.recibido == len(VIDEO_BYTES) and m.sesion.puts == 4
    # orden de pasos: miniatura → lista → subtítulos con el español primero
    assert m.orden == [
        "video",
        "miniatura",
        "crear_lista",
        "alta",
        "pista:es-419",
        "pista:en-US",
        "pista:pt-BR",
        "pista:ar",
    ]
    assert final["unidades_gastadas"] == 3350
    s = subida(raiz)
    assert s["video"] == NUEVO and s["privacidad"] == "private" and s["lista"] == "PLnueva"
    assert s["miniatura"] == "uno-miniatura.png" and s["estado"] == "completo"
    assert s["subtitulos"] == {
        "es-419": "CAP-es-419",
        "en-US": "CAP-en-US",
        "pt-BR": "CAP-pt-BR",
        "ar": "CAP-ar",
    }
    assert "publish_at" not in s
    # una segunda vista previa no tiene nada para hacer
    previa = await ok(mcp, "youtube_upload", {"video": CARPETA})
    assert previa["sin_cambios"] and previa["token_confirmacion"] is None


@respx.mock
async def test_token_equivocado_viejo_o_reusado(mcp, raiz, monkeypatch):
    m = Mocks()
    args = {"video": CARPETA}
    assert "mal formado" in await falla(mcp, "youtube_upload", {**args, "confirmacion": "x"})
    previa = await ok(mcp, "youtube_upload", args)
    # el paquete cambió desde la vista previa: el token no corresponde
    escribir_paquete(raiz, title="Otro título")
    texto = await falla(
        mcp, "youtube_upload", {**args, "confirmacion": previa["token_confirmacion"]}
    )
    assert "no corresponde" in texto
    escribir_paquete(raiz)
    # reusado
    texto = await falla(
        mcp, "youtube_upload", {**args, "confirmacion": previa["token_confirmacion"]}
    )
    assert "ya se usó" in texto
    # vencido (otra vista previa, en otro segundo para que el token sea otro)
    import time as _time

    real = _time.time
    monkeypatch.setattr("youtube_studio_mcp.safety.time.time", lambda: real() + 5)
    previa = await ok(mcp, "youtube_upload", args)
    monkeypatch.setattr("youtube_studio_mcp.safety.time.time", lambda: real() + 5 + 16 * 60)
    texto = await falla(
        mcp, "youtube_upload", {**args, "confirmacion": previa["token_confirmacion"]}
    )
    assert "venció" in texto
    assert not m.inicio.called and not m.pistas.called


@respx.mock
async def test_guarda_de_canal(mcp, raiz):
    m = Mocks()
    m.canal.respond(200, json=canal_json("UCotroCanalDistinto00000"))
    previa = await ok(mcp, "youtube_upload", {"video": CARPETA})
    texto = await falla(
        mcp, "youtube_upload", {"video": CARPETA, "confirmacion": previa["token_confirmacion"]}
    )
    assert "UCotroCanalDistinto00000" in texto
    assert not m.inicio.called and not (raiz / CARPETA / "subida.json").exists()


@respx.mock
async def test_ya_subido_por_otra_via_no_duplica(mcp):
    Mocks(
        subidas=[
            {
                "id": "YAESTABA001",
                "snippet": {"title": "Uno: el primer episodio", "channelId": CANAL},
                "status": {"privacyStatus": "private"},
            }
        ]
    )
    texto = await falla(mcp, "youtube_upload", {"video": CARPETA})
    assert "YAESTABA001" in texto and "youtube_adopt_draft" in texto


@respx.mock
async def test_paquete_con_errores_no_sube(mcp, raiz):
    m = Mocks()
    escribir_paquete(raiz, title="x" * 101)
    texto = await falla(mcp, "youtube_upload", {"video": CARPETA})
    assert "101 caracteres" in texto and not m.inicio.called


@respx.mock
async def test_reanuda_despues_de_un_corte_a_mitad_de_la_subida(mcp, raiz):
    m = Mocks(sesion=Sesion(cortar_en=3))
    _, primera = await confirmar(mcp, "youtube_upload", {"video": CARPETA})
    r = primera["resultado"]
    assert r["detenida"] and "ErrorDeRed" in r["detenida"] and not r["completo"]
    assert r["video_id"] is None and not (raiz / CARPETA / "subida.json").exists()
    assert m.inicio.call_count == 1 and m.sesion.recibido == 600
    # segunda corrida: reanuda la misma sesión, sin otro videos.insert
    previa = await ok(mcp, "youtube_upload", {"video": CARPETA})
    paso = previa["plan"][0]
    assert paso["paso"] == "video" and paso["costo"] == 0 and "reanudar" in paso["que"]
    assert paso["detalle"]["ya_enviado"] == 600
    final = await ok(
        mcp, "youtube_upload", {"video": CARPETA, "confirmacion": previa["token_confirmacion"]}
    )
    assert final["resultado"]["completo"], final
    assert m.inicio.call_count == 1 and m.sesion.consultas == 1
    assert m.sesion.recibido == len(VIDEO_BYTES)
    assert final["unidades_gastadas"] == 3350 - 1600
    assert subida(raiz)["video"] == NUEVO


@respx.mock
async def test_quota_exceeded_frena_y_al_otro_dia_sigue(mcp, raiz, ctx, reloj):
    m = Mocks()
    m.fallar_pista = "en-US"
    _, primera = await confirmar(mcp, "youtube_upload", {"video": CARPETA})
    r = primera["resultado"]
    assert "quotaExceeded" in r["detenida"]
    assert r["pendientes"] == ["subtitulos:en-US", "subtitulos:pt-BR", "subtitulos:ar"]
    assert "detenida" in primera["mensaje"]
    assert m.orden[-1] == "pista:es-419" and m.pistas.call_count == 2  # no reintenta
    s = subida(raiz)
    assert s["video"] == NUEVO and s["subtitulos"] == {"es-419": "CAP-es-419"}
    assert s["estado"].startswith("incompleto: falta subtitulos:en-US")
    # al día siguiente (otro día de cuota) sigue donde quedó
    from datetime import timedelta

    reloj.momento += timedelta(days=1)
    m.fallar_pista = None
    previa = await ok(mcp, "youtube_upload", {"video": CARPETA})
    estados = {p["paso"]: p["estado"] for p in previa["plan"]}
    assert estados["video"] == estados["subtitulos:es-419"] == "hecho"
    assert previa["costo_estimado"] == 1200
    final = await ok(
        mcp, "youtube_upload", {"video": CARPETA, "confirmacion": previa["token_confirmacion"]}
    )
    assert final["resultado"]["completo"]
    assert m.inicio.call_count == 1
    s = subida(raiz)
    assert s["estado"] == "completo" and len(s["subtitulos"]) == 4
    # se respaldó el subida.json anterior
    respaldos = list((ctx.config.base / "secrets" / "respaldos").glob("*subida_json*.json"))
    assert len(respaldos) == 1


@respx.mock
async def test_presupuesto_chico_corta_limpio(mcp, raiz):
    m = Mocks()
    previa = await ok(mcp, "youtube_upload", {"video": CARPETA, "presupuesto": 1700})
    assert [p["estado"] for p in previa["plan"]] == ["se hace", "se hace"] + [
        "queda para otra corrida"
    ] * 5
    assert previa["costo_estimado"] == 1650
    assert previa["no_entran_en_esta_corrida"][0] == "playlist"
    final = await ok(
        mcp,
        "youtube_upload",
        {"video": CARPETA, "presupuesto": 1700, "confirmacion": previa["token_confirmacion"]},
    )
    assert m.orden == ["video", "miniatura"]
    assert final["unidades_gastadas"] == 1650 and not final["resultado"]["completo"]
    assert "en parte" in final["mensaje"]
    assert subida(raiz)["estado"].startswith("incompleto")
    texto = await falla(mcp, "youtube_upload", {"video": CARPETA, "presupuesto": 99})
    assert "No entra ningún paso" in texto


@respx.mock
async def test_respeta_lo_que_anotaron_los_scripts(mcp, raiz):
    m = Mocks()
    (raiz / CARPETA / "subida.json").write_text(
        json.dumps(
            {
                "video": "DELSCRIPT01",
                "privacidad": "private",
                "miniatura": "uno-miniatura.png",
                "subtitulos": {"es-419": "CAPviejo"},
            }
        ),
        encoding="utf-8",
    )
    previa = await ok(mcp, "youtube_upload", {"video": CARPETA})
    estados = {p["paso"]: p["estado"] for p in previa["plan"]}
    assert estados["video"] == estados["miniatura"] == estados["subtitulos:es-419"] == "hecho"
    assert previa["costo_estimado"] == 100 + 3 * 400
    final = await ok(
        mcp, "youtube_upload", {"video": CARPETA, "confirmacion": previa["token_confirmacion"]}
    )
    assert not m.inicio.called and "pista:es-419" not in m.orden
    assert json.loads(m.alta.calls.last.request.content)["snippet"]["resourceId"]["videoId"] == (
        "DELSCRIPT01"
    )
    s = subida(raiz)
    assert s["subtitulos"]["es-419"] == "CAPviejo" and s["subtitulos"]["ar"] == "CAP-ar"
    assert final["resultado"]["completo"]


# --------------------------------------------------------------------------------------------
# youtube_adopt_draft


def borrador(vid: str, titulo: str, privacidad: str = "private", **status) -> dict:
    return {
        "id": vid,
        "snippet": {
            "title": titulo,
            "description": "",
            "channelId": CANAL,
            "categoryId": "22",
            "thumbnails": {"default": {"url": "https://i.ytimg.com/x.jpg"}},
        },
        "status": {"privacyStatus": privacidad, "license": "youtube", "embeddable": True, **status},
    }


@respx.mock
async def test_adopt_encuentra_el_borrador_y_aplica_el_paquete(mcp, raiz):
    m = Mocks(
        subidas=[
            borrador("BORRADOR001", "uno", publishAt="2026-12-30T21:00:00Z"),
            borrador("OTRO0000001", "Un video que no tiene nada que ver"),
        ]
    )
    respx.get(f"{DATA_API}/captions").respond(
        200,
        json={
            "items": [{"id": "CAPya", "snippet": {"language": "es-419", "trackKind": "standard"}}]
        },
    )
    update = respx.put(f"{DATA_API}/videos").respond(200, json={"id": "BORRADOR001"})
    previa, final = await confirmar(mcp, "youtube_adopt_draft", {"video": CARPETA})
    assert previa["candidato"]["id"] == "BORRADOR001"
    assert previa["candidato"]["confianza"] == "alta"
    estados = {p["paso"]: p["estado"] for p in previa["plan"]}
    assert estados["subtitulos:es-419"] == "hecho"  # ya tenía la pista en español
    assert previa["costo_estimado"] == 50 + 50 + 100 + 3 * 400
    cuerpo = json.loads(update.calls.last.request.content)
    assert update.calls.last.request.url.params["part"] == "snippet,status,localizations"
    assert cuerpo["snippet"]["title"] == "Uno: el primer episodio"
    assert cuerpo["snippet"]["categoryId"] == "27"
    assert cuerpo["status"] == {
        "privacyStatus": "private",
        "license": "youtube",
        "embeddable": True,
        "publishAt": "2026-12-30T21:00:00Z",  # se conserva
        "selfDeclaredMadeForKids": False,
    }
    assert set(cuerpo["localizations"]) == {"en-US", "pt-BR", "ar"}
    assert final["resultado"]["completo"] and not m.inicio.called
    s = subida(raiz)
    assert s["video"] == "BORRADOR001" and s["metadatos"] is True and s["lista"] == "PLnueva"
    assert s["subtitulos"]["es-419"] == "CAPya"  # la que ya estaba también queda anotada
    assert set(s["subtitulos"]) == {"es-419", "en-US", "pt-BR", "ar"}


@respx.mock
async def test_adopt_sin_candidato_claro_pide_video_id(mcp):
    Mocks(
        subidas=[
            borrador("PARECIDO001", "Uno el primer episodio parte A"),
            borrador("PARECIDO002", "Uno el primer episodio parte B"),
        ]
    )
    texto = await falla(mcp, "youtube_adopt_draft", {"video": CARPETA})
    assert "video_id" in texto and "PARECIDO001" in texto and "PARECIDO002" in texto


@respx.mock
async def test_adopt_no_toca_videos_publicos(mcp):
    Mocks(subidas=[borrador("PUBLICO0001", "uno", privacidad="public")])
    texto = await falla(mcp, "youtube_adopt_draft", {"video": CARPETA, "video_id": "PUBLICO0001"})
    assert "solo adopto borradores privados" in texto


# --------------------------------------------------------------------------------------------
# youtube_schedule


@respx.mock
async def test_schedule_preserva_el_status_y_anota_subida_json(mcp, raiz):
    (raiz / CARPETA / "subida.json").write_text(
        json.dumps({"video": "PROGRAMAR01", "privacidad": "private"}), encoding="utf-8"
    )
    video = borrador("PROGRAMAR01", "Uno", publicStatsViewable=False, madeForKids=False)
    respx.get(f"{DATA_API}/channels").respond(200, json=canal_json())
    respx.get(f"{DATA_API}/videos").respond(200, json={"items": [video]})
    put = respx.put(f"{DATA_API}/videos").respond(200, json={"status": {}})
    args = {"video_id": "PROGRAMAR01", "fecha": "2026-12-20T18:00"}
    previa = await ok(mcp, "youtube_schedule", args)
    assert not put.called
    assert previa["sale_utc"] == "2026-12-20T21:00:00Z"  # sin desfase: hora de Buenos Aires
    assert {c["campo"] for c in previa["cambios"]} == {
        "status.publishAt",
        "subida.json.publish_at",
    }
    final = await ok(
        mcp, "youtube_schedule", {**args, "confirmacion": previa["token_confirmacion"]}
    )
    assert final["aplicado"] and final["unidades_gastadas"] == 50
    cuerpo = json.loads(put.calls.last.request.content)
    assert put.calls.last.request.url.params["part"] == "status"
    assert cuerpo["status"] == {
        "privacyStatus": "private",
        "license": "youtube",
        "embeddable": True,
        "publicStatsViewable": False,
        "publishAt": "2026-12-20T21:00:00Z",
        "selfDeclaredMadeForKids": False,
    }
    assert subida(raiz)["publish_at"] == "2026-12-20T21:00:00Z"


@respx.mock
async def test_schedule_rechaza_fechas_pasadas_y_videos_publicos(mcp):
    respx.get(f"{DATA_API}/videos").respond(
        200, json={"items": [borrador("PUBLICO0001", "x", privacidad="public")]}
    )
    texto = await falla(
        mcp, "youtube_schedule", {"video_id": "PUBLICO0001", "fecha": "2026-12-01T10:00:00-03:00"}
    )
    assert "ya pasó" in texto
    texto = await falla(
        mcp, "youtube_schedule", {"video_id": "PUBLICO0001", "fecha": "2026-12-25T10:00:00-03:00"}
    )
    assert "ya es público" in texto
    assert "ISO" in await falla(mcp, "youtube_schedule", {"video_id": "x", "fecha": "mañana"})


# --------------------------------------------------------------------------------------------
# youtube_playlist_ensure


@respx.mock
async def test_playlist_ensure_existente_no_escribe(mcp):
    respx.get(f"{DATA_API}/playlists").respond(
        200,
        json={
            "items": [
                {
                    "id": "PLexiste",
                    "snippet": {"title": "Serie de prueba"},
                    "status": {"privacyStatus": "public"},
                }
            ]
        },
    )
    crear = respx.post(f"{DATA_API}/playlists")
    r = await ok(mcp, "youtube_playlist_ensure", {"nombre": "Serie de prueba"})
    assert r["existe"] and r["playlist_id"] == "PLexiste" and not crear.called


@respx.mock
async def test_playlist_ensure_crea_privada_con_confirmacion(mcp):
    m = Mocks()
    previa, final = await confirmar(mcp, "youtube_playlist_ensure", {"nombre": "Nueva"})
    assert previa["costo_estimado"] == 50 and not previa["existe"]
    assert final["resultado"]["playlist_id"] == "PLnueva"
    cuerpo = json.loads(m.crear_lista.calls.last.request.content)
    assert cuerpo["status"] == {"privacyStatus": "private"}
    assert cuerpo["snippet"]["title"] == "Nueva"


# --------------------------------------------------------------------------------------------
# youtube_verify


def publicado(**cambios_snippet) -> dict:
    p = paquete_base()
    snippet = {
        "title": p["title"],
        "description": p["description"],
        "tags": p["tags"],
        "categoryId": "27",
        "defaultLanguage": "es-419",
        "defaultAudioLanguage": "es-419",
        "channelId": CANAL,
        "thumbnails": {"maxres": {"url": "https://i.ytimg.com/vi/x/maxresdefault.jpg"}},
        **cambios_snippet,
    }
    return {
        "id": NUEVO,
        "snippet": snippet,
        "status": {
            "privacyStatus": "private",
            "publishAt": "2026-12-20T21:00:00Z",
            "selfDeclaredMadeForKids": False,
            "uploadStatus": "processed",
        },
        "localizations": {
            i: {"title": loc["title"], "description": loc["description"]}
            for i, loc in p["localizations"].items()
        },
    }


@respx.mock
async def test_verify_compara_campo_por_campo(mcp, raiz, ctx):
    (raiz / CARPETA / "subida.json").write_text(
        json.dumps({"video": NUEVO, "lista": "PLnueva"}), encoding="utf-8"
    )
    videos = respx.get(f"{DATA_API}/videos").respond(200, json={"items": [publicado()]})
    respx.get(f"{DATA_API}/captions").respond(
        200,
        json={
            "items": [
                {"id": f"C{i}", "snippet": {"language": i, "trackKind": "standard"}}
                for i in ("es-419", "en-US", "pt-BR", "ar")
            ]
        },
    )
    respx.get(f"{DATA_API}/playlistItems").respond(200, json={"items": [{"id": "PI1"}]})
    escribe = respx.put(f"{DATA_API}/videos")
    r = await ok(mcp, "youtube_verify", {"video": CARPETA})
    assert r["coincide"], r["diferencias"]
    assert r["video_id"] == NUEVO and r["costo"] == 52
    assert not escribe.called
    videos.respond(200, json={"items": [publicado(title="Otro título", tags=["uno"])]})
    r = await ok(mcp, "youtube_verify", {"video": CARPETA})
    assert r["diferencias"] == ["titulo", "etiquetas"]


# --------------------------------------------------------------------------------------------
# subida.json que no se puede escribir


def copiar_a_ignorada(raiz: Path) -> str:
    import shutil

    destino = raiz / "99_temporales" / "prueba"
    shutil.copytree(raiz / CARPETA, destino)
    return str(destino)


@respx.mock
async def test_carpeta_ignorada_se_avisa_y_no_sube(mcp, raiz):
    m = Mocks()
    carpeta = copiar_a_ignorada(raiz)
    rev = await ok(mcp, "youtube_package_check", {"video": carpeta})
    assert "ignorada" in rev["subida_json_problema"]
    texto = await falla(mcp, "youtube_upload", {"video": carpeta})
    assert "subida.json" in texto and "No se hizo nada" in texto
    assert not m.inicio.called and not m.trozos.called


@respx.mock
async def test_si_falla_anotar_subida_json_igual_devuelve_el_video(mcp, raiz, ctx, monkeypatch):
    from youtube_studio_mcp.local.horacio import ErrorDeSubida

    m = Mocks()
    previa = await ok(mcp, "youtube_upload", {"video": CARPETA})

    def romper(*a, **k):
        raise ErrorDeSubida("disco lleno")

    monkeypatch.setattr(ctx.source, "guardar_subida", romper)
    final = await ok(
        mcp, "youtube_upload", {"video": CARPETA, "confirmacion": previa["token_confirmacion"]}
    )
    r = final["resultado"]
    assert r["video_id"] == NUEVO and m.inicio.called
    assert "disco lleno" in r["subida_json"]["error"]
    assert r["subida_json"]["datos"]["video"] == NUEVO
    assert not (raiz / CARPETA / "subida.json").exists()
