"""Línea E: `record_upload` (subida.json), la única escritura en el repo de Horacio.

Siempre contra una carpeta temporal.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from youtube_studio_mcp.config import Config
from youtube_studio_mcp.local.base import LocalVideo
from youtube_studio_mcp.local.horacio import ErrorDeSubida, FuenteHoracio
from youtube_studio_mcp.quota import ContadorDeCuota
from youtube_studio_mcp.safety import ConfirmacionInvalida, Seguridad


@pytest.fixture
def raiz(tmp_path: Path) -> Path:
    r = tmp_path / "Horacio"
    (r / "Serie" / "episodios" / "uno").mkdir(parents=True)
    return r


@pytest.fixture
def fuente(config: Config, cuota: ContadorDeCuota, raiz: Path) -> FuenteHoracio:
    return FuenteHoracio(
        raiz, config.fuente_local, config.ruta_cache, seguridad=Seguridad(config, cuota)
    )


def video(raiz: Path, rel: str = "Serie/episodios/uno") -> LocalVideo:
    return LocalVideo(clave=rel, titulo="Uno", carpeta=raiz / rel)


def respaldos(config: Config) -> list[Path]:
    carpeta = config.base / "secrets" / "respaldos"
    return sorted(carpeta.glob("*.json")) if carpeta.exists() else []


def test_vista_previa_no_escribe(fuente, raiz):
    v = video(raiz)
    previa = fuente.record_upload(v, {"video": "abcdefghijk", "estado": "subido"})
    assert not previa.aplicado and previa.token_confirmacion
    assert {c.campo for c in previa.cambios} == {"video", "estado"}
    assert not (v.carpeta / "subida.json").exists()


def test_confirmar_escribe_con_el_formato_de_los_scripts(fuente, raiz, config):
    v = video(raiz)
    data = {
        "video": "abcdefghijk",
        "privacidad": "private",
        "subido": "2026-12-14 10:00",
        "subtitulos": {"es-419": "CAP1"},
        "publish_at": None,
        "estado": "completo",
    }
    previa = fuente.record_upload(v, data)
    final = fuente.record_upload(v, data, confirmacion=previa.token_confirmacion)
    assert final.aplicado and final.respaldo is None  # no había archivo anterior
    ruta = v.carpeta / "subida.json"
    texto = ruta.read_text(encoding="utf-8")
    assert texto.startswith('{\n "video": "abcdefghijk"')  # indent=1, como subir.py
    assert json.loads(texto)["subtitulos"] == {"es-419": "CAP1"}
    assert "publish_at" not in json.loads(texto)  # None borra la clave
    assert not list(v.carpeta.glob(".subida-*"))  # sin temporales sueltos
    assert respaldos(config) == []


def test_conserva_lo_anterior_combina_subtitulos_y_respalda(fuente, raiz, config):
    v = video(raiz)
    previo = {
        "video": "abcdefghijk",
        "privacidad": "private",
        "miniatura": "x.jpg",
        "subtitulos": {"es-419": "CAP1"},
        "verificado": {"cuando": "2026-10-21 16:27"},
    }
    (v.carpeta / "subida.json").write_text(json.dumps(previo), encoding="utf-8")
    data = {"subtitulos": {"en-US": "CAP2"}, "publish_at": "2026-12-20T21:00:00Z"}
    previa = fuente.record_upload(v, data)
    final = fuente.record_upload(v, data, confirmacion=previa.token_confirmacion)
    nuevo = json.loads((v.carpeta / "subida.json").read_text(encoding="utf-8"))
    assert nuevo["subtitulos"] == {"es-419": "CAP1", "en-US": "CAP2"}
    assert nuevo["verificado"] == previo["verificado"] and nuevo["miniatura"] == "x.jpg"
    assert nuevo["publish_at"] == "2026-12-20T21:00:00Z"
    archivos = respaldos(config)
    assert len(archivos) == 1 and final.respaldo == str(archivos[0])
    assert archivos[0].name.endswith("-abcdefghijk-subida_json.json")
    assert stat.S_IMODE(archivos[0].stat().st_mode) == 0o600
    assert json.loads(archivos[0].read_text())["estado_anterior"] == previo


def test_token_reusado_o_de_otro_diff_se_rechaza(fuente, raiz):
    v = video(raiz)
    previa = fuente.record_upload(v, {"estado": "a"})
    with pytest.raises(ConfirmacionInvalida):
        fuente.record_upload(v, {"estado": "b"}, confirmacion=previa.token_confirmacion)
    assert not (v.carpeta / "subida.json").exists()
    assert fuente.record_upload(v, {"estado": "a"}, confirmacion=previa.token_confirmacion).aplicado
    # repetirlo no escribe de nuevo (ya no hay diff) ...
    otra = fuente.record_upload(v, {"estado": "a"}, confirmacion=previa.token_confirmacion)
    assert not otra.aplicado
    # ... y si el archivo volvió al estado anterior, el token usado igual no sirve
    (v.carpeta / "subida.json").unlink()
    with pytest.raises(ConfirmacionInvalida, match="ya se usó"):
        fuente.record_upload(v, {"estado": "a"}, confirmacion=previa.token_confirmacion)


def test_campos_desconocidos_y_rutas_fuera_del_repo(fuente, raiz, tmp_path):
    v = video(raiz)
    with pytest.raises(ErrorDeSubida, match="no lleva"):
        fuente.record_upload(v, {"cualquiera": 1})
    afuera = tmp_path / "afuera"
    afuera.mkdir()
    with pytest.raises(ErrorDeSubida, match="fuera del repo"):
        fuente.record_upload(LocalVideo("x", "x", afuera), {"estado": "a"})
    ignorada = raiz / "_revisar" / "x"
    ignorada.mkdir(parents=True)
    with pytest.raises(ErrorDeSubida, match="ignorada"):
        fuente.record_upload(LocalVideo("x", "x", ignorada), {"estado": "a"})


def test_escritura_atomica_si_falla_no_rompe_el_anterior(fuente, raiz, monkeypatch):
    v = video(raiz)
    ruta = v.carpeta / "subida.json"
    ruta.write_text('{"video": "abcdefghijk"}', encoding="utf-8")

    def explota(*_a, **_k):
        raise OSError("disco lleno")

    monkeypatch.setattr("youtube_studio_mcp.local.horacio.os.replace", explota)
    with pytest.raises(OSError):
        fuente.guardar_subida(v, {"video": "abcdefghijk", "estado": "x"})
    assert ruta.read_text(encoding="utf-8") == '{"video": "abcdefghijk"}'
    assert not list(v.carpeta.glob(".subida-*"))
