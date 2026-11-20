"""Tests del cliente HTTP sin red: `httpx.MockTransport` y un reloj falso."""

import httpx
import pytest

from price_tracker.http import ClienteHttp, ErrorHttp

URL = "https://www.ejemplo.es/producto"


class TiempoFalso:
    """Reloj que solo avanza cuando el cliente "duerme": los tests no esperan de verdad."""

    def __init__(self) -> None:
        self.ahora = 1000.0
        self.esperas: list[float] = []

    def reloj(self) -> float:
        return self.ahora

    def dormir(self, segundos: float) -> None:
        self.esperas.append(segundos)
        self.ahora += segundos


def cliente_con(respuestas, tiempo: TiempoFalso | None = None, **opciones):
    """Cliente cuyo servidor contesta, por orden, con las respuestas dadas.

    Cada respuesta es un código HTTP, una tupla (código, cabeceras) o una excepción.
    """
    pendientes = list(respuestas)
    peticiones: list[httpx.Request] = []

    def servidor(peticion: httpx.Request) -> httpx.Response:
        peticiones.append(peticion)
        respuesta = pendientes.pop(0)
        if isinstance(respuesta, Exception):
            raise respuesta
        codigo, cabeceras = respuesta if isinstance(respuesta, tuple) else (respuesta, {})
        return httpx.Response(codigo, headers=cabeceras, text=f"respuesta {codigo}")

    tiempo = tiempo or TiempoFalso()
    cliente = ClienteHttp(
        transport=httpx.MockTransport(servidor),
        dormir=tiempo.dormir,
        reloj=tiempo.reloj,
        **opciones,
    )
    return cliente, peticiones, tiempo


def test_devuelve_el_texto_y_se_identifica():
    cliente, peticiones, _ = cliente_con([200])

    assert cliente.obtener_texto(URL) == "respuesta 200"
    user_agent = peticiones[0].headers["User-Agent"]
    assert user_agent.startswith("price-tracker/")
    assert "Mozilla" not in user_agent  # no se hace pasar por un navegador


def test_user_agent_incluye_el_contacto_si_se_configura():
    cliente, _, _ = cliente_con([], contacto="correo@ejemplo.es")
    assert cliente.user_agent.endswith("; correo@ejemplo.es)")


def test_desde_entorno_lee_la_configuracion(monkeypatch):
    monkeypatch.setenv("REQUEST_DELAY_SECONDS", "5")
    monkeypatch.setenv("PRICE_TRACKER_CONTACT", "correo@ejemplo.es")
    with ClienteHttp.desde_entorno() as cliente:
        assert cliente.pausa == 5.0
        assert "correo@ejemplo.es" in cliente.user_agent


def test_pausa_entre_peticiones():
    cliente, _, tiempo = cliente_con([200, 200], pausa=2.0)

    cliente.obtener_texto(URL)
    tiempo.ahora += 0.5  # medio segundo procesando la primera respuesta
    cliente.obtener_texto(URL)

    assert tiempo.esperas == [1.5]  # solo espera lo que falta hasta los 2 s


def test_no_espera_si_ya_paso_la_pausa():
    cliente, _, tiempo = cliente_con([200, 200], pausa=2.0)
    cliente.obtener_texto(URL)
    tiempo.ahora += 10
    cliente.obtener_texto(URL)
    assert tiempo.esperas == []


def test_reintenta_errores_pasajeros_con_espera_exponencial():
    cliente, peticiones, tiempo = cliente_con([503, 500, 200], pausa=0, espera_base=2.0)

    assert cliente.obtener_texto(URL) == "respuesta 200"
    assert len(peticiones) == 3
    assert tiempo.esperas == [2.0, 4.0]


def test_reintenta_errores_de_red():
    cliente, peticiones, _ = cliente_con([httpx.ConnectTimeout("lento"), 200], pausa=0)
    assert cliente.obtener_texto(URL) == "respuesta 200"
    assert len(peticiones) == 2


def test_respeta_retry_after():
    cliente, _, tiempo = cliente_con([(429, {"Retry-After": "7"}), 200], pausa=0)
    cliente.obtener_texto(URL)
    assert tiempo.esperas == [7.0]


def test_retry_after_excesivo_se_limita():
    cliente, _, tiempo = cliente_con([(429, {"Retry-After": "3600"}), 200], pausa=0)
    cliente.obtener_texto(URL)
    assert tiempo.esperas == [60.0]


@pytest.mark.parametrize("codigo", [403, 404, 401])
def test_no_reintenta_bloqueos_ni_errores_del_cliente(codigo):
    cliente, peticiones, _ = cliente_con([codigo], pausa=0)

    with pytest.raises(ErrorHttp) as error:
        cliente.obtener_texto(URL)

    assert error.value.codigo == codigo
    assert len(peticiones) == 1  # un 403 no se insiste


def test_agotar_reintentos_lanza_error():
    cliente, peticiones, _ = cliente_con([503, 503, 503], pausa=0, reintentos=2)

    with pytest.raises(ErrorHttp, match="503"):
        cliente.obtener_texto(URL)
    assert len(peticiones) == 3


def test_error_de_red_persistente_lanza_error_http():
    fallos = [httpx.ConnectError("sin red")] * 2
    cliente, _, _ = cliente_con(fallos, pausa=0, reintentos=1)

    with pytest.raises(ErrorHttp, match="Error de red"):
        cliente.obtener_texto(URL)
