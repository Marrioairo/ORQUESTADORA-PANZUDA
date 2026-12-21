"""F11.0: bus de eventos y registro de comandos (docs/designs/2026-12-21-f110-motor.md)."""

from __future__ import annotations

import asyncio

import pytest

from panzuda.eventos import Bus

# --- Bus (§2.1) ------------------------------------------------------------------------------------------


def test_bus_entrega_en_orden_de_suscripcion() -> None:
    bus, recibidos = Bus(), []
    bus.suscribir(lambda e: recibidos.append(("a", e)))
    bus.suscribir(lambda e: recibidos.append(("b", e)))
    bus.emitir(1)
    assert recibidos == [("a", 1), ("b", 1)]


def test_bus_desuscribir() -> None:
    bus, recibidos = Bus(), []
    quitar = bus.suscribir(recibidos.append)
    bus.emitir(1)
    quitar()
    quitar()  # idempotente
    bus.emitir(2)
    assert recibidos == [1]


def test_bus_desuscribir_durante_emision_no_altera_la_emision() -> None:
    bus, recibidos = Bus(), []
    quitar_b: list = []

    def a(e: object) -> None:
        recibidos.append(("a", e))
        quitar_b[0]()

    bus.suscribir(a)
    quitar_b.append(bus.suscribir(lambda e: recibidos.append(("b", e))))
    bus.emitir(1)
    bus.emitir(2)
    assert recibidos == [("a", 1), ("b", 1), ("a", 2)]


def test_bus_suscribir_durante_emision_no_recibe_la_emision_en_curso() -> None:
    bus, recibidos = Bus(), []

    def a(e: object) -> None:
        recibidos.append(("a", e))
        if e == 1:
            bus.suscribir(lambda x: recibidos.append(("nuevo", x)))

    bus.suscribir(a)
    bus.emitir(1)
    assert recibidos == [("a", 1)]


class Evento:
    pass


def test_bus_aisla_excepciones_sin_guardar_el_mensaje() -> None:
    bus, recibidos = Bus(), []

    def roto(_e: object) -> None:
        raise ValueError("SECRETO-123")

    bus.suscribir(roto)
    bus.suscribir(recibidos.append)
    evento = Evento()
    bus.emitir(evento)
    assert recibidos == [evento]
    assert bus.fallos == ["Evento: ValueError"]
    assert "SECRETO" not in "".join(bus.fallos)


@pytest.mark.parametrize("excepcion", [asyncio.CancelledError, KeyboardInterrupt, SystemExit])
def test_bus_propaga_cancelacion(excepcion: type[BaseException]) -> None:
    bus, recibidos = Bus(), []

    def cancela(_e: object) -> None:
        raise excepcion()

    bus.suscribir(cancela)
    bus.suscribir(recibidos.append)
    with pytest.raises(excepcion):
        bus.emitir(1)
    assert recibidos == []
    assert bus.fallos == []


def test_bus_corta_la_reentrancia_profunda() -> None:
    bus, profundidades = Bus(), []

    def eco(e: object) -> None:
        assert isinstance(e, int)
        profundidades.append(e)
        bus.emitir(e + 1)

    bus.suscribir(eco)
    bus.emitir(1)
    assert profundidades == list(range(1, 9))  # 8 niveles
    assert bus.fallos == ["int: reentrancia > 8"]
    bus.emitir(100)  # el contador vuelve a cero tras la emisión
    assert profundidades[8] == 100


def test_bus_fallos_acotados() -> None:
    bus = Bus()

    def roto(_e: object) -> None:
        raise RuntimeError

    bus.suscribir(roto)
    for i in range(60):
        bus.emitir(i)
    assert len(bus.fallos) == 50
