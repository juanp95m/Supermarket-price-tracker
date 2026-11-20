"""Cliente HTTP educado: pocas peticiones, pausas entre ellas y sin insistir si nos bloquean.

Normas (ver "Aviso sobre el uso de datos" en el README):

* **Pausa mínima entre peticiones** (`REQUEST_DELAY_SECONDS`, 2 s por defecto), incluidos
  los reintentos.
* **Reintentos solo ante fallos pasajeros**: errores de red, timeouts, 429 (demasiadas
  peticiones) y 5xx, con espera exponencial y respetando `Retry-After`.
* **Un 401/403 no se reintenta.** Significa que el sitio no quiere accesos automáticos, y
  reintentar sería intentar saltarse esa decisión.
* **User-Agent honesto**: dice qué es el programa, sin hacerse pasar por un navegador. Se le
  puede añadir un contacto con `PRICE_TRACKER_CONTACT` en el `.env`.
"""

import os
import time
from collections.abc import Callable
from types import TracebackType
from typing import Self

import httpx

from price_tracker import __version__

USER_AGENT = f"price-tracker/{__version__} (proyecto educativo sin animo de lucro)"
CODIGOS_REINTENTABLES = frozenset({429, 500, 502, 503, 504})
ESPERA_MAXIMA_SEGUNDOS = 60.0
"""Tope para `Retry-After` y la espera exponencial: si piden más, mejor fallar y volver mañana."""


class ErrorHttp(Exception):
    """La petición no se pudo completar (bloqueo, recurso inexistente o reintentos agotados)."""

    def __init__(self, mensaje: str, url: str, codigo: int | None = None) -> None:
        super().__init__(mensaje)
        self.url = url
        self.codigo = codigo


class ClienteHttp:
    """Cliente síncrono sobre `httpx` con pausas, reintentos y User-Agent identificable.

    Se usa como gestor de contexto para cerrar la conexión al terminar::

        with ClienteHttp.desde_entorno() as cliente:
            html = cliente.obtener_texto("https://www.aldi.es/producto/...")

    Args:
        pausa: segundos mínimos entre el inicio de dos peticiones.
        timeout: segundos máximos de espera por petición.
        reintentos: intentos extra tras el primero, solo ante fallos pasajeros.
        espera_base: espera antes del primer reintento; se duplica en cada uno.
        contacto: dato de contacto opcional que se añade al User-Agent.
        transport: transporte de `httpx`; en los tests, un `httpx.MockTransport`.
        dormir, reloj: funciones de tiempo, reemplazables en los tests para no esperar.
    """

    def __init__(
        self,
        *,
        pausa: float = 2.0,
        timeout: float = 20.0,
        reintentos: int = 3,
        espera_base: float = 2.0,
        contacto: str | None = None,
        transport: httpx.BaseTransport | None = None,
        dormir: Callable[[float], None] = time.sleep,
        reloj: Callable[[], float] = time.monotonic,
    ) -> None:
        self.pausa = pausa
        self.reintentos = reintentos
        self.espera_base = espera_base
        self._dormir = dormir
        self._reloj = reloj
        self._ultima_peticion: float | None = None
        user_agent = f"{USER_AGENT[:-1]}; {contacto})" if contacto else USER_AGENT
        self._cliente = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": user_agent, "Accept-Language": "es-ES,es;q=0.9"},
            transport=transport,
        )

    @classmethod
    def desde_entorno(cls, **opciones) -> Self:
        """Crea el cliente con la configuración de las variables de entorno (o del `.env`)."""
        configuracion = {
            "pausa": float(os.environ.get("REQUEST_DELAY_SECONDS", 2)),
            "timeout": float(os.environ.get("REQUEST_TIMEOUT_SECONDS", 20)),
            "contacto": os.environ.get("PRICE_TRACKER_CONTACT") or None,
        }
        return cls(**(configuracion | opciones))

    @property
    def user_agent(self) -> str:
        return self._cliente.headers["User-Agent"]

    def obtener_texto(self, url: str) -> str:
        """Descarga `url` y devuelve el cuerpo como texto.

        Raises:
            ErrorHttp: código no reintentable (403, 404...) o reintentos agotados.
        """
        return self._obtener(url).text

    def _obtener(self, url: str) -> httpx.Response:
        for intento in range(self.reintentos + 1):
            ultimo_intento = intento == self.reintentos
            self._respetar_pausa()
            try:
                respuesta = self._cliente.get(url)
            except httpx.TransportError as error:  # red caída, DNS, timeout...
                if ultimo_intento:
                    raise ErrorHttp(f"Error de red en {url}: {error}", url) from error
                self._dormir(self._espera(intento))
                continue

            if respuesta.is_success:
                return respuesta
            if respuesta.status_code not in CODIGOS_REINTENTABLES or ultimo_intento:
                raise ErrorHttp(
                    f"HTTP {respuesta.status_code} en {url}", url, codigo=respuesta.status_code
                )
            self._dormir(self._espera(intento, respuesta.headers.get("Retry-After")))
        raise AssertionError("inalcanzable")  # el bucle siempre devuelve o lanza

    def _respetar_pausa(self) -> None:
        ahora = self._reloj()
        if self._ultima_peticion is not None:
            restante = self.pausa - (ahora - self._ultima_peticion)
            if restante > 0:
                self._dormir(restante)
                ahora = self._reloj()
        self._ultima_peticion = ahora

    def _espera(self, intento: int, retry_after: str | None = None) -> float:
        if retry_after and retry_after.strip().isdigit():
            return min(float(retry_after), ESPERA_MAXIMA_SEGUNDOS)
        return min(self.espera_base * 2**intento, ESPERA_MAXIMA_SEGUNDOS)

    def close(self) -> None:
        self._cliente.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        tipo: type[BaseException] | None,
        error: BaseException | None,
        traza: TracebackType | None,
    ) -> None:
        self.close()
