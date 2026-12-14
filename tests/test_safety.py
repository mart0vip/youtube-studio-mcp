import pytest
import respx

from youtube_studio_mcp.client import DATA_API, CuotaAgotada
from youtube_studio_mcp.safety import (
    CanalIncorrecto,
    ConfirmacionInvalida,
    CorridaDetenida,
    CuotaInsuficiente,
    PresupuestoAgotado,
    ResultadoEscritura,
    VistaPrevia,
    calcular_diff,
)

from .conftest import escribir_token, fixture_json

LEJOS = 4_000_000_000.0


def test_diff_anidado():
    antes = {"snippet": {"title": "A", "tags": ["x"], "categoryId": "27"}, "status": {"x": 1}}
    despues = {
        "snippet": {"title": "B", "tags": ["x", "y"], "categoryId": "27"},
        "status": {"x": 1},
    }
    cambios = calcular_diff(antes, despues)
    assert [(c.campo, c.antes, c.despues) for c in cambios] == [
        ("snippet.tags", ["x"], ["x", "y"]),
        ("snippet.title", "A", "B"),
    ]
    assert calcular_diff({"a": 1}, {"a": 1}) == []
    assert calcular_diff({}, {"a": 1})[0].antes is None


def _args(ctx, aplicar, **extra):
    base = dict(
        accion="actualizar video",
        objetivo="vid123",
        antes={"title": "Viejo"},
        despues={"title": "Nuevo"},
        operaciones=["videos.update"],
        aplicar=aplicar,
        cliente=ctx.client.escritura,
    )
    base.update(extra)
    return base


async def _confirmar(ctx, aplicar, **extra):
    """Pide la vista previa y confirma con su token, como haría el modelo."""
    previa = await ctx.safety.ejecutar(confirmacion=None, **_args(ctx, aplicar, **extra))
    token = previa.token_confirmacion or "0.sin-cambios"
    return await ctx.safety.ejecutar(confirmacion=token, **_args(ctx, aplicar, **extra))


pytestmark = pytest.mark.anyio


async def test_sin_confirm_no_ejecuta_y_muestra_diff_y_costo(ctx):
    llamadas = []

    async def aplicar(corrida):
        llamadas.append(1)

    r = await ctx.safety.ejecutar(confirmacion=None, **_args(ctx, aplicar))
    assert isinstance(r, VistaPrevia)
    assert not llamadas
    assert r.costo_estimado == 50 and r.alcanza_la_cuota
    assert r.cambios[0].campo == "title"
    assert "token_confirmacion" in r.mensaje
    assert r.token_confirmacion and r.vence_en_segundos == 900


async def test_sin_cambios_no_escribe_ni_con_confirm(ctx):
    async def aplicar(corrida):  # pragma: no cover
        raise AssertionError("no debería llamarse")

    r = await _confirmar(ctx, aplicar, antes={"title": "X"}, despues={"title": "X"})
    assert isinstance(r, ResultadoEscritura) and not r.aplicado


@respx.mock
async def test_confirm_verifica_canal_y_aplica(ctx, config):
    escribir_token(config, "escritura", "token_legado_force_ssl.json", LEJOS)
    canal = respx.get(f"{DATA_API}/channels").respond(
        200, json=fixture_json("channels_list_mine.json")
    )
    update = respx.put(f"{DATA_API}/videos").respond(200, json={"id": "vid123"})

    async def aplicar(corrida):
        return await corrida.llamar(
            "videos.update",
            lambda: ctx.client.escritura.data(
                "videos.update", params={"part": "snippet"}, cuerpo={}
            ),
        )

    r = await _confirmar(ctx, aplicar)
    assert isinstance(r, ResultadoEscritura) and r.aplicado
    assert r.unidades_gastadas == 50 and r.resultado == {"id": "vid123"}
    assert canal.call_count == 1 and update.call_count == 1
    # la guarda queda recordada: la segunda escritura no vuelve a consultar el canal
    await _confirmar(ctx, aplicar)
    assert canal.call_count == 1


@respx.mock
async def test_guarda_de_canal_frena_si_el_token_es_de_otro_canal(ctx, config):
    escribir_token(config, "escritura", "token_legado_force_ssl.json", LEJOS)
    respx.get(f"{DATA_API}/channels").respond(
        200, json=fixture_json("channels_list_otro_canal.json")
    )
    update = respx.put(f"{DATA_API}/videos")

    async def aplicar(corrida):  # pragma: no cover
        raise AssertionError("no debería llamarse")

    with pytest.raises(CanalIncorrecto, match="UCxxxxxxxxxxxxxxxxxxxxxx"):
        await _confirmar(ctx, aplicar)
    assert not update.called


@respx.mock
async def test_guarda_sin_canal(ctx, config):
    escribir_token(config, "escritura", "token_legado_force_ssl.json", LEJOS)
    respx.get(f"{DATA_API}/channels").respond(200, json=fixture_json("channels_list_vacio.json"))
    with pytest.raises(CanalIncorrecto, match="ningún canal"):
        await ctx.safety.verificar_canal(ctx.client.escritura)


@respx.mock
async def test_corrida_frena_en_el_primer_quota_exceeded(ctx, config):
    escribir_token(config, "escritura", "token_legado_force_ssl.json", LEJOS)
    ruta = respx.put(f"{DATA_API}/videos").respond(
        403, json=fixture_json("error_quota_exceeded.json")
    )
    corrida = ctx.safety.corrida()

    def update():
        return ctx.client.escritura.data("videos.update", params={"part": "snippet"}, cuerpo={})

    with pytest.raises(CorridaDetenida) as e:
        await corrida.llamar("videos.update", update)
    assert isinstance(e.value.__cause__, CuotaAgotada)
    with pytest.raises(CorridaDetenida, match="ya se frenó"):
        await corrida.llamar("videos.update", update)
    assert ruta.call_count == 1


async def test_presupuesto_por_corrida(ctx):
    corrida = ctx.safety.corrida(presupuesto=120)
    hechas = []

    async def nada():
        hechas.append(1)

    await corrida.llamar("videos.update", nada)
    await corrida.llamar("videos.update", nada)
    with pytest.raises(PresupuestoAgotado):
        await corrida.llamar("videos.update", nada)
    assert len(hechas) == 2 and corrida.gastado == 100


async def test_presupuesto_no_supera_el_de_config(ctx):
    assert ctx.safety.corrida(presupuesto=10**9).presupuesto == 9600


async def test_escritura_mas_cara_que_el_presupuesto_no_arranca(ctx):
    async def aplicar(corrida):  # pragma: no cover
        raise AssertionError

    with pytest.raises(PresupuestoAgotado):
        await _confirmar(ctx, aplicar, presupuesto=100, operaciones=["captions.insert"])


async def test_sin_cuota_local_no_arranca(ctx):
    ctx.quota.registrar("search.list", veces=99)  # quedan 100

    async def aplicar(corrida):  # pragma: no cover
        raise AssertionError

    previa = await ctx.safety.ejecutar(
        confirmacion=None, **_args(ctx, aplicar, operaciones=["captions.insert"])
    )
    assert not previa.alcanza_la_cuota and "quedan 100" in previa.mensaje
    with pytest.raises(CuotaInsuficiente):
        await ctx.safety.ejecutar(
            confirmacion=previa.token_confirmacion,
            **_args(ctx, aplicar, operaciones=["captions.insert"]),
        )


async def _no_aplicar(corrida):  # pragma: no cover
    raise AssertionError("no debería llamarse")


@pytest.mark.parametrize("token", [None, "", "basura", "123", "abc.def"])
async def test_confirmacion_sin_vista_previa_no_aplica(ctx, token):
    if token is None:
        r = await ctx.safety.ejecutar(confirmacion=None, **_args(ctx, _no_aplicar))
        assert isinstance(r, VistaPrevia)
        return
    with pytest.raises(ConfirmacionInvalida):
        await ctx.safety.ejecutar(confirmacion=token, **_args(ctx, _no_aplicar))


async def test_token_de_otro_diff_no_sirve(ctx):
    previa = await ctx.safety.ejecutar(confirmacion=None, **_args(ctx, _no_aplicar))
    with pytest.raises(ConfirmacionInvalida, match="no corresponde"):
        await ctx.safety.ejecutar(
            confirmacion=previa.token_confirmacion,
            **_args(ctx, _no_aplicar, despues={"title": "Otro título"}),
        )
    with pytest.raises(ConfirmacionInvalida, match="no corresponde"):
        await ctx.safety.ejecutar(
            confirmacion=previa.token_confirmacion,
            **_args(ctx, _no_aplicar, objetivo="otroVideo"),
        )


async def test_token_vencido_y_del_futuro(ctx):
    previa = ctx.safety.vista_previa(
        accion="a", objetivo="o", antes={"x": 1}, despues={"x": 2}, operaciones=["videos.update"]
    )
    viejo = ctx.safety._token(previa, ahora=1_000)
    with pytest.raises(ConfirmacionInvalida, match="venció"):
        ctx.safety.verificar_confirmacion(previa, viejo, ahora=1_000 + 901)
    ctx.safety.verificar_confirmacion(previa, viejo, ahora=1_000 + 900)
    with pytest.raises(ConfirmacionInvalida, match="venció"):
        ctx.safety.verificar_confirmacion(previa, viejo, ahora=999)


async def test_token_de_otro_proceso_no_sirve(ctx, config):
    from youtube_studio_mcp.safety import Seguridad

    previa = await ctx.safety.ejecutar(confirmacion=None, **_args(ctx, _no_aplicar))
    otra = Seguridad(config, ctx.quota)
    with pytest.raises(ConfirmacionInvalida):
        await otra.ejecutar(confirmacion=previa.token_confirmacion, **_args(ctx, _no_aplicar))
