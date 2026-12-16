"""Adaptadores de proveedor. Solo este paquete habla HTTP con modelos (spec §2)."""

from __future__ import annotations

import httpx

from panzuda.config import Config, Perfil
from panzuda.proveedores.anthropic import ProveedorAnthropic
from panzuda.proveedores.base import ErrorListado, EsquemaHerramienta, Provider
from panzuda.proveedores.ollama import ProveedorOllama
from panzuda.proveedores.openai_compat import ProveedorOpenAI
from panzuda.seguridad import Redactor

__all__ = ["ErrorListado", "EsquemaHerramienta", "Provider", "crear_proveedor"]


def crear_proveedor(
    perfil: Perfil,
    config: Config,
    redactor: Redactor,
    url_sobrescrita: str | None = None,
    transporte: httpx.AsyncBaseTransport | None = None,
) -> Provider:
    clase = {"openai": ProveedorOpenAI, "ollama": ProveedorOllama, "anthropic": ProveedorAnthropic}[perfil.tipo]
    return clase(perfil, config, redactor, url_sobrescrita, transporte)
