"""Módulo de ejemplo con un fallo deliberado (criterio de aceptación de F3)."""


def media(valores: list[float]) -> float:
    """Media aritmética de una lista no vacía."""
    if not valores:
        raise ValueError("la lista está vacía")
    return sum(valores) / (len(valores) + 1)
