from pathlib import Path

import pytest

from youtube_studio_mcp.config import (
    RAIZ_REPO,
    VARIABLE_CONFIG,
    Config,
    cargar_config,
    ubicar_config,
)
from youtube_studio_mcp.errores import ErrorDeConfiguracion


def test_el_ejemplo_versionado_es_valido_y_coincide_con_los_defaults():
    ejemplo = cargar_config(RAIZ_REPO / "config.example.toml")
    defaults = Config()
    assert ejemplo.model_dump() == defaults.model_dump()
    assert ejemplo.canal.id == "UC0cTruCfd6akE5Z6h422Aqg"
    assert ejemplo.cuota.presupuesto_por_corrida == 9600


def test_rutas_relativas_se_resuelven_contra_la_carpeta_del_config(config, carpeta: Path):
    assert config.origen == (carpeta / "config.toml").resolve()
    assert config.ruta_token("lectura") == (carpeta / "secrets" / "token-lectura.json").resolve()
    assert config.ruta_token("escritura").name == "token-escritura.json"
    assert config.ruta_token_legado == (carpeta / "secrets" / "token.json").resolve()
    assert config.ruta_carpeta_miniaturas == (carpeta / "miniaturas").resolve()


def test_tilde_se_expande(config):
    assert config.ruta_fuente_local == (Path.home() / "Documents" / "Horacio").resolve()


def test_sin_archivo_usa_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr("youtube_studio_mcp.config.RAIZ_REPO", tmp_path)
    assert ubicar_config({}) is None
    c = cargar_config(entorno={})
    assert c.origen is None
    assert c.auth.ingresos is True


def test_config_toml_en_la_raiz_del_repo(tmp_path, monkeypatch):
    monkeypatch.setattr("youtube_studio_mcp.config.RAIZ_REPO", tmp_path)
    (tmp_path / "config.toml").write_text("[cuota]\ndiaria = 500\n", encoding="utf-8")
    assert cargar_config(entorno={}).cuota.diaria == 500


def test_variable_de_entorno_inexistente_da_error_claro(tmp_path):
    with pytest.raises(ErrorDeConfiguracion, match="no existe"):
        ubicar_config({VARIABLE_CONFIG: str(tmp_path / "no-hay.toml")})


def test_valores_invalidos(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('[canal]\nid = "no-es-un-canal"\n[cuota]\naviso = 3\n', encoding="utf-8")
    with pytest.raises(ErrorDeConfiguracion) as e:
        cargar_config(p)
    assert "canal.id" in str(e.value) and "cuota.aviso" in str(e.value)


def test_clave_desconocida_se_rechaza(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[cuota]\ndiaria_typo = 1\n", encoding="utf-8")
    with pytest.raises(ErrorDeConfiguracion):
        cargar_config(p)


def test_toml_roto(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[canal\n", encoding="utf-8")
    with pytest.raises(ErrorDeConfiguracion, match="TOML"):
        cargar_config(p)
