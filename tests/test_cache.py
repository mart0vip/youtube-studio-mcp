import pytest

from youtube_studio_mcp.cache import TTL_POR_TIPO, Cache, TipoDeCacheDesconocido


class Reloj:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def cache(tmp_path):
    reloj = Reloj()
    return Cache(tmp_path / "c.sqlite", reloj=reloj), reloj


def test_guardar_y_vencer(cache):
    c, reloj = cache
    c.guardar("videos", "abc", {"titulo": "hola"})
    assert c.obtener("videos", "abc") == {"titulo": "hola"}
    reloj.t += TTL_POR_TIPO["videos"] - 1
    assert c.obtener("videos", "abc") == {"titulo": "hola"}
    reloj.t += 2
    assert c.obtener("videos", "abc") is None
    assert c.limpiar_vencidos() == 1


def test_tipos_sin_vencimiento(cache):
    c, reloj = cache
    c.guardar("analytics_cerrado", {"video": "x", "dia": "2026-12-01"}, [1, 2, 3])
    reloj.t += 10 * 365 * 86400
    assert c.obtener("analytics_cerrado", {"dia": "2026-12-01", "video": "x"}) == [1, 2, 3]


def test_ttl_explicito_pisa_el_del_tipo(cache):
    c, reloj = cache
    c.guardar("busqueda", "q", 1, ttl=5)
    reloj.t += 6
    assert c.obtener("busqueda", "q") is None
    c.guardar("busqueda", "q", 2, ttl=None)
    reloj.t += 10**9
    assert c.obtener("busqueda", "q") == 2


def test_tipo_desconocido(cache):
    c, _ = cache
    with pytest.raises(TipoDeCacheDesconocido):
        c.guardar("inventado", "k", 1)
    with pytest.raises(TipoDeCacheDesconocido):
        c.obtener("inventado", "k")


def test_borrar(cache):
    c, _ = cache
    c.guardar("videos", "a", 1)
    c.guardar("videos", "b", 2)
    c.guardar("canal", "a", 3)
    assert c.borrar("videos", "a") == 1
    assert c.borrar("videos") == 1
    assert c.borrar() == 1


@pytest.mark.anyio
async def test_obtener_o_calcular_llama_una_sola_vez(cache):
    c, _ = cache
    llamadas = []

    async def calcular():
        llamadas.append(1)
        return {"v": len(llamadas)}

    assert await c.obtener_o_calcular("canal", "mio", calcular) == {"v": 1}
    assert await c.obtener_o_calcular("canal", "mio", calcular) == {"v": 1}
    assert len(llamadas) == 1
