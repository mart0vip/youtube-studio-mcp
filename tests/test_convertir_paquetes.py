"""Línea E: conversores de metadatos del repo de Horacio a paquete.json (fixtures sintéticos)."""

from __future__ import annotations

import importlib.util
import json
import struct
import sys
from pathlib import Path

import pytest

from youtube_studio_mcp.config import Config, Miniaturas
from youtube_studio_mcp.paquete import Paquete, revisar_paquete

RAIZ_REPO = Path(__file__).resolve().parents[1]
SRT = "1\n00:00:01,000 --> 00:00:03,000\nHola\n"


@pytest.fixture(scope="module")
def conv():
    spec = importlib.util.spec_from_file_location(
        "convertir_paquetes", RAIZ_REPO / "scripts" / "convertir_paquetes.py"
    )
    modulo = importlib.util.module_from_spec(spec)
    sys.modules["convertir_paquetes"] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def png(ancho: int = 1280, alto: int = 720) -> bytes:
    ihdr = struct.pack(">IIBBBBB", ancho, alto, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\0" * 4


def srts(carpeta: Path, raiz: str, sep: str = "_") -> None:
    for s in ("ES", "EN", "PT-BR", "AR"):
        (carpeta / f"{raiz}{sep}{s}.srt").write_text(SRT, encoding="utf-8")


def revisar(paquete: dict, destino: Path, raiz: Path):
    cfg = Config(miniaturas=Miniaturas(carpeta_permitida=str(raiz)))
    return revisar_paquete(Paquete.model_validate(paquete), destino.parent, cfg)


CAPS_ES = "0:00 Intro\n1:00 Medio\n2:00 Cierre"
CAPS_EN = "0:00 Intro\n1:00 Middle\n2:00 Closing"


# --------------------------------------------------------------------------------------------
# metadata.md de las series


def metadata_md(slug: str) -> str:
    descs = {
        "es-419": f"Texto en español.\n\n{CAPS_ES}\n\n#Horacio",
        "en-US": f"English text.\n\n{CAPS_EN}",
        "pt-BR": f"Texto em português.\n\n{CAPS_ES}",
        "ar": f"نص.\n\n{CAPS_ES}",
    }
    bloques = "\n\n".join(f"## Descripción ({i})\n\n```\n{d}\n```" for i, d in descs.items())
    return f"""# {slug}

| Campo | Valor |
|---|---|
| Miniatura (es) | `miniatura/final/{slug}-miniatura-v2.jpg` (1280×720) |

## Títulos

| Idioma | Título |
|---|---|
| es-419 | Título en español |
| en-US | English title |
| pt-BR | Título em português |
| ar | عنوان |

{bloques}

## Etiquetas

```
Horacio Anselmi, preparación física, cardio
```

Categoría: Educación (27). No es contenido para niños.
Lista: *Composición corporal*
"""


def test_metadata_md_completo(conv, tmp_path):
    c = tmp_path / "Serie" / "episodios" / "cardio"
    (c / "miniatura" / "final").mkdir(parents=True)
    (c / "metadata.md").write_text(metadata_md("cardio"), encoding="utf-8")
    (c / "cardio.mp4").write_bytes(b"x")
    (c / "miniatura" / "final" / "cardio-miniatura-v2.jpg").write_bytes(
        b"\xff\xd8\xff\xc0\x00\x11\x08\x02\xd0\x05\x00" + b"\0" * 20
    )
    srts(c, "cardio")
    r = conv.desde_metadata_md(c / "metadata.md", tmp_path)
    p = r.paquete
    assert r.destino == c / "paquete.json"
    assert p["title"] == "Título en español" and p["video"] == "cardio.mp4"
    assert p["tags"] == ["Horacio Anselmi", "preparación física", "cardio"]
    assert p["category"] == "27" and p["made_for_kids"] is False
    assert p["playlist"] == {"titulo": "Composición corporal", "descripcion": ""}
    assert p["thumbnail"] == "miniatura/final/cardio-miniatura-v2.jpg"
    assert p["subtitles"] == {
        "ar": "cardio_AR.srt",
        "en-US": "cardio_EN.srt",
        "es-419": "cardio_ES.srt",
        "pt-BR": "cardio_PT-BR.srt",
    }
    assert [c["t"] for c in p["chapters"]] == ["0:00", "1:00", "2:00"]
    assert set(p["localizations"]) == {"en-US", "pt-BR", "ar"}
    assert p["source"]["formato"] == "metadata_md"
    assert p["source"]["archivo"] == "Serie/episodios/cardio/metadata.md"
    rev = revisar(p, r.destino, tmp_path)
    assert rev.valido and rev.faltantes == [], (rev.errores, rev.faltantes)


def test_metadata_md_archivado_sin_video_ni_miniatura(conv, tmp_path):
    c = tmp_path / "x"
    c.mkdir()
    (c / "metadata.md").write_text(metadata_md("x"), encoding="utf-8")
    r = conv.desde_metadata_md(c / "metadata.md", tmp_path)
    assert "video" not in r.paquete and "thumbnail" not in r.paquete
    assert any("No hay .mp4" in n for n in r.notas)
    assert any("miniatura" in n for n in r.notas)


def test_metadata_md_sin_tabla_falla(conv, tmp_path):
    (tmp_path / "metadata.md").write_text("# nada\n", encoding="utf-8")
    with pytest.raises(conv.ErrorDeConversion):
        conv.desde_metadata_md(tmp_path / "metadata.md", tmp_path)


# --------------------------------------------------------------------------------------------
# Catamarca


def test_catamarca_agrega_capitulos_y_hashtags(conv, tmp_path):
    c = tmp_path / "Catamarca" / "EP-C1-01_piso"
    c.mkdir(parents=True)
    (c / "metadata.json").write_text(
        json.dumps(
            {
                "episodio": "C1-01",
                "title_es": "Piso pélvico",
                "title_en": "Pelvic floor",
                "desc_es": "Capítulos en la descripción.",
                "desc_en": "Chapters in the description.",
                "chapters": [
                    {"t": "0:00", "titulo": "Intro"},
                    {"t": "1:00", "titulo": "Medio"},
                    {"t": "2:00", "titulo": "Cierre"},
                ],
                "tags": ["piso pélvico"],
                "hashtags": ["#Catamarca"],
            }
        ),
        encoding="utf-8",
    )
    (c / "EP-C1-01_piso.mp4").write_bytes(b"x")
    (c / "EP-C1-01_piso.miniatura.jpg").write_bytes(b"x")
    srts(c, "EP-C1-01_piso", ".")
    (c / "EP-C1-01_piso_v01_paquete.ES.srt").write_text(SRT, encoding="utf-8")
    r = conv.desde_catamarca(c / "metadata.json", tmp_path)
    p = r.paquete
    assert p["description"].endswith(
        "Capítulos:\n0:00 Intro\n1:00 Medio\n2:00 Cierre\n\n#Catamarca"
    )
    assert len(p["chapters"]) == 3
    assert p["localizations"]["en-US"]["description"] == "Chapters in the description."
    assert any("chapters_en" in n for n in r.notas)
    assert p["subtitles"]["es-419"] == "EP-C1-01_piso.ES.srt"  # no el _v01_paquete
    assert p["thumbnail"] == "EP-C1-01_piso.miniatura.jpg"
    rev = revisar(p, r.destino, tmp_path)
    assert "traducción pt-BR (título y descripción)." in rev.faltantes
    assert any("capítulos en-US" in e for e in rev.errores)  # inglés sin capítulos: se avisa


def test_catamarca_con_capitulos_en_y_en_la_descripcion(conv, tmp_path):
    c = tmp_path / "EP-E1-01_x"
    c.mkdir()
    (c / "metadata.json").write_text(
        json.dumps(
            {
                "title_es": "T",
                "title_en": "T en",
                "desc_es": f"Texto.\n\nCapítulos:\n{CAPS_ES}",
                "desc_en": "Text.",
                "chapters": [{"t": "0:00", "titulo": "Intro"}],
                "chapters_en": [
                    {"t": "0:00", "titulo": "Intro"},
                    {"t": "1:00", "titulo": "Middle"},
                    {"t": "2:00", "titulo": "Closing"},
                ],
            }
        ),
        encoding="utf-8",
    )
    r = conv.desde_catamarca(c / "metadata.json", tmp_path)
    assert r.paquete["description"] == f"Texto.\n\nCapítulos:\n{CAPS_ES}"
    assert any("otros tiempos" in n for n in r.notas)
    assert r.paquete["localizations"]["en-US"]["description"].endswith(f"Chapters:\n{CAPS_EN}")


def test_catamarca_sin_titulo_falla(conv, tmp_path):
    (tmp_path / "metadata.json").write_text("{}", encoding="utf-8")
    with pytest.raises(conv.ErrorDeConversion):
        conv.desde_catamarca(tmp_path / "metadata.json", tmp_path)


# --------------------------------------------------------------------------------------------
# upload-metadata.md: tres variantes


HIPERTROFIA = f"""# Hipertrofia — metadatos

## Parte 1 — 51:58

### Título (ES)

> Hipertrofia — Parte 1

### Title (EN)

> Hypertrophy — Part 1

### Descripción (ES)

```
Primera parte.

⏱️ CAPÍTULOS
{CAPS_ES}
```

### Description (EN)

```
First part.

{CAPS_EN}
```

### Tags

`hipertrofia, fuerza, Horacio Anselmi`

### Miniatura

- `Hipertrofia_P1_thumb.png`

## Parte 2 — 53:43

### Título (ES)

> Hipertrofia — Parte 2

### Descripción (ES)

```
Segunda parte.

{CAPS_ES}
```

### Tags

`hipertrofia`
"""


def test_upload_md_partes_planas(conv, tmp_path):
    up = tmp_path / "Hipertrofia" / "upload"
    up.mkdir(parents=True)
    (up / "upload-metadata.md").write_text(HIPERTROFIA, encoding="utf-8")
    (up / "Hipertrofia_P1_thumb.png").write_bytes(png())
    (up / "Hipertrofia_P1_thumb_EN.png").write_bytes(png())
    srts(up, "Hipertrofia_P1")
    srts(up, "Hipertrofia_P2")
    convs = conv.desde_upload_md(up / "upload-metadata.md", tmp_path)
    assert [c.destino for c in convs] == [
        up / "parte-1" / "paquete.json",
        up / "parte-2" / "paquete.json",
    ]
    p1, p2 = (c.paquete for c in convs)
    assert p1["title"] == "Hipertrofia — Parte 1"
    assert p1["localizations"]["en-US"]["title"] == "Hypertrophy — Part 1"
    assert p1["tags"] == ["hipertrofia", "fuerza", "Horacio Anselmi"]
    assert p1["thumbnail"] == "../Hipertrofia_P1_thumb.png"
    assert p1["subtitles"]["es-419"] == "../Hipertrofia_P1_ES.srt"
    assert p2["subtitles"]["ar"] == "../Hipertrofia_P2_AR.srt"
    assert not p2.get("localizations")
    rev = revisar(p1, convs[0].destino, tmp_path)  # la carpeta parte-1 todavía no existe
    assert rev.valido, rev.errores
    assert set(rev.subtitulos) == {"es-419", "en-US", "pt-BR", "ar"}


NUMERADO = f"""# Planificación — upload

## 1. Title (ES)

Planificación de una temporada completa

## 2. Title (EN) — for YouTube's multi-language metadata slot

Planning a full season

## 3. Description (ES)

Texto.

{CAPS_ES}

## 4. Description (EN) — for YouTube's multi-language metadata slot

Text.

{CAPS_EN}

## 4b. Title (PT-BR) — for YouTube's multi-language metadata slot

Planejamento de uma temporada

## 4c. Description (PT-BR) — for YouTube's multi-language metadata slot

Texto pt.

{CAPS_ES}

## 5. Tags

planificación, periodización

## 6. Subtitle files

- `Plan_ES.srt`
"""


def test_upload_md_numerado_un_solo_video(conv, tmp_path):
    up = tmp_path / "Plan" / "upload"
    up.mkdir(parents=True)
    (up / "upload-metadata.md").write_text(NUMERADO, encoding="utf-8")
    srts(up, "Plan")
    [r] = conv.desde_upload_md(up / "upload-metadata.md", tmp_path)
    p = r.paquete
    assert r.destino == up / "paquete.json"
    assert p["title"] == "Planificación de una temporada completa"
    assert p["description"] == f"Texto.\n\n{CAPS_ES}"
    assert set(p["localizations"]) == {"en-US", "pt-BR"}
    assert p["tags"] == ["planificación", "periodización"]
    assert len(p["subtitles"]) == 4


POTENCIA = f"""# Desarrollo de potencia

## P1 — 42:11

### Español

**Título:** Potencia — Parte 1

**Descripción:**

Primera parte.

**Capítulos:**

```
{CAPS_ES}
```

### English

**Title:** Power — Part 1

**Description:**

First part.

**Chapters:**

```
{CAPS_EN}
```

## Tags (all parts)

potencia, Horacio Anselmi
"""

HOJA_P1 = f"""# P1 — Piso pélvico

## Español

**Título:** Potencia — Parte 1 (hoja)

**Descripción y capítulos** — pegar tal cual:

```
Hoja.

{CAPS_ES}
```

## English

**Title:** Power — Part 1 (sheet)

**Description and chapters:**

```
Sheet.

{CAPS_EN}
```

## Tags

potencia, zona media
"""


def test_upload_md_por_partes_con_hojas(conv, tmp_path):
    up = tmp_path / "Potencia" / "upload"
    (up / "P1").mkdir(parents=True)
    (up / "upload-metadata.md").write_text(POTENCIA, encoding="utf-8")
    (up / "P1" / "metadata.md").write_text(HOJA_P1, encoding="utf-8")
    (up / "P1" / "Potencia_P1_ES.srt").write_text(SRT, encoding="utf-8")
    (up / "P1" / "Potencia_P1_EN.srt").write_text(SRT, encoding="utf-8")
    [r] = conv.desde_upload_md(up / "upload-metadata.md", tmp_path)
    p = r.paquete
    assert r.destino == up / "P1" / "paquete.json" and r.origen == up / "P1" / "metadata.md"
    assert p["title"] == "Potencia — Parte 1 (hoja)"
    assert p["description"] == f"Hoja.\n\n{CAPS_ES}"
    assert p["localizations"]["en-US"]["title"] == "Power — Part 1 (sheet)"
    assert p["tags"] == ["potencia", "zona media"]
    assert p["subtitles"] == {"en-US": "Potencia_P1_EN.srt", "es-419": "Potencia_P1_ES.srt"}


def test_upload_md_parte_sin_hoja_junta_descripcion_y_capitulos(conv, tmp_path):
    up = tmp_path / "Potencia" / "upload"
    up.mkdir(parents=True)
    (up / "upload-metadata.md").write_text(POTENCIA, encoding="utf-8")
    [r] = conv.desde_upload_md(up / "upload-metadata.md", tmp_path)
    p = r.paquete
    assert p["description"] == f"Primera parte.\n\n{CAPS_ES}"
    assert p["localizations"]["en-US"]["description"] == f"First part.\n\n{CAPS_EN}"
    assert p["tags"] == ["potencia", "Horacio Anselmi"]  # las globales


# --------------------------------------------------------------------------------------------
# Shorts: lote1_textos.py


LOTE1 = '''"""Textos del lote 1."""
import os  # nunca se ejecuta

SHORTS = {
    "04": dict(
        video="AAAAAAAAAAA",
        orden=1,
        sale="2027-01-10",
        tit={"es": "Short uno", "en-US": "Short one", "pt-BR": "Short um", "ar": "قصير"},
        desc={"es": "Desc", "en-US": "Desc en", "pt-BR": "Desc pt", "ar": "وصف"},
        tags=["short"],
        cues=[(0, 2, "hola")],
    ),
    "05": dict(
        video="BBBBBBBBBBB",
        orden=2,
        sale="2026-01-01",
        tit={"es": "Short dos"},
        desc={"es": "Desc dos"},
        tags=[],
        cues=[],
    ),
}
os.system("echo esto no tiene que correr")
'''


def test_lote1_sin_ejecutar(conv, tmp_path, capfd):
    sh = tmp_path / "02_herramientas" / "shorts"
    sh.mkdir(parents=True)
    (sh / "lote1_textos.py").write_text(LOTE1, encoding="utf-8")
    subs = tmp_path / "Shorts" / "subtitulos"
    subs.mkdir(parents=True)
    for i in ("es", "en-US", "pt-BR", "ar"):
        (subs / f"AAAAAAAAAAA.{i}.srt").write_text(SRT, encoding="utf-8")
    uno, dos = conv.desde_lote1(sh / "lote1_textos.py", tmp_path)
    assert "esto no tiene" not in capfd.readouterr().out
    assert uno.destino == tmp_path / "Shorts" / "paquetes" / "AAAAAAAAAAA" / "paquete.json"
    p = uno.paquete
    assert p["category"] == "17" and p["default_language"] == "es-419"
    assert p["publish_at"] == "2027-01-10T16:00:00-03:00"
    assert p["subtitles"]["es-419"] == "../../subtitulos/AAAAAAAAAAA.es.srt"
    assert set(p["localizations"]) == {"en-US", "pt-BR", "ar"}
    rev = revisar(p, uno.destino, tmp_path)
    assert rev.valido and len(rev.subtitulos) == 4, rev.errores
    assert "publish_at" not in dos.paquete and any("ya pasó" in n for n in dos.notas)
    assert any("Faltan .srt" in n for n in dos.notas)


def test_lote1_sin_shorts_falla(conv, tmp_path):
    (tmp_path / "x.py").write_text("OTRA = 1\n", encoding="utf-8")
    with pytest.raises(conv.ErrorDeConversion):
        conv.leer_shorts(tmp_path / "x.py")


# --------------------------------------------------------------------------------------------
# CLI: vista previa, diff, escribir y pisar


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    c = tmp_path / "Horacio" / "Serie" / "cardio"
    c.mkdir(parents=True)
    (c / "metadata.md").write_text(metadata_md("cardio"), encoding="utf-8")
    (tmp_path / "Horacio" / "99_temporales" / "y").mkdir(parents=True)
    (tmp_path / "Horacio" / "99_temporales" / "y" / "metadata.md").write_text(
        metadata_md("y"), encoding="utf-8"
    )
    return tmp_path / "Horacio"


def test_cli_vista_previa_no_escribe(conv, repo, capsys):
    originales = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    assert conv.main(["--raiz", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "Serie/cardio/paquete.json" in out and "99_temporales" not in out
    assert "(no hay paquete.json todavía)" in out and "no se escribió nada" in out
    assert "paquetes: 1" in out
    assert {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()} == originales


def test_cli_escribe_no_pisa_y_muestra_diff(conv, repo, capsys):
    destino = repo / "Serie" / "cardio" / "paquete.json"
    conv.main(["--raiz", str(repo), "--escribir", "--resumen"])
    assert "→ escrito" in capsys.readouterr().out
    escrito = json.loads(destino.read_text(encoding="utf-8"))
    assert escrito["title"] == "Título en español"
    assert not list(destino.parent.glob(".paquete-*"))
    # igual al existente
    conv.main(["--raiz", str(repo)])
    assert "(igual al paquete.json existente)" in capsys.readouterr().out
    # cambió a mano: muestra el diff y sin --pisar no lo toca
    escrito["title"] = "Editado a mano"
    destino.write_text(json.dumps(escrito, ensure_ascii=False), encoding="utf-8")
    conv.main(["--raiz", str(repo), "--escribir"])
    out = capsys.readouterr().out
    assert '-  "title": "Editado a mano"' in out and "no lo piso" in out
    assert json.loads(destino.read_text(encoding="utf-8"))["title"] == "Editado a mano"
    conv.main(["--raiz", str(repo), "--escribir", "--pisar", "--resumen"])
    assert json.loads(destino.read_text(encoding="utf-8"))["title"] == "Título en español"
    assert (repo / "Serie" / "cardio" / "metadata.md").is_file()  # el original sigue


def test_cli_fuente_rota_se_informa(conv, tmp_path, capsys):
    raiz = tmp_path / "H"
    (raiz / "EP-X").mkdir(parents=True)
    (raiz / "EP-X" / "metadata.json").write_text("{roto", encoding="utf-8")
    conv.main(["--raiz", str(raiz), "--resumen"])
    out = capsys.readouterr().out
    assert "no se pudieron convertir: 1" in out and "NO SE PUDO" in out
