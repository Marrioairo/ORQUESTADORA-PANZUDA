"""Servidor MCP falso por stdio para las pruebas de F5.6 (spec F5.6 §4).

Uso: python mcp_falso.py <modo> [registro]

Si se da ``registro``, cada mensaje recibido se añade a ese archivo como una línea JSON.
"""

from __future__ import annotations

import json
import os
import sys
import time

MODO = sys.argv[1] if len(sys.argv) > 1 else "normal"
REGISTRO = sys.argv[2] if len(sys.argv) > 2 else None

HERRAMIENTAS = [
    {
        "name": "eco",
        "description": "Devuelve el texto.\x1b[31m rojo\x07",
        "inputSchema": {"type": "object", "properties": {"texto": {"type": "string"}}, "required": ["texto"]},
    },
    {
        "name": "suma",
        "description": "Suma a y b.",
        "inputSchema": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}},
    },
]


def enviar(obj: dict | list) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def anotar(msg: dict) -> None:
    if REGISTRO:
        with open(REGISTRO, "a", encoding="utf-8") as f:
            f.write(json.dumps(msg, ensure_ascii=False) + "\n")


def resultado_llamada(nombre: str, args: dict) -> dict:
    if MODO == "is_error":
        return {"content": [{"type": "text", "text": "fallo controlado"}], "isError": True}
    if MODO == "contenido_mixto":
        return {
            "content": [
                {"type": "text", "text": "uno"},
                {"type": "image", "data": "AAAA", "mimeType": "image/png"},
                {"type": "audio", "data": "AAAA", "mimeType": "audio/wav"},
                {"type": "resource", "resource": {"uri": "file:///a.txt", "text": "texto del recurso"}},
                {"type": "resource", "resource": {"uri": "file:///b.bin", "blob": "AAAA"}},
                {"type": "resource_link", "uri": "file:///c.txt", "name": "c"},
                {"type": "raro"},
            ]
        }
    if MODO == "estructurado":
        return {"content": [], "structuredContent": {"total": 3}}
    if MODO == "salida_enorme":
        return {"content": [{"type": "text", "text": "x" * 200_000}]}
    if nombre == "eco":
        return {"content": [{"type": "text", "text": f"eco: {args.get('texto', '')}"}]}
    if nombre == "suma":
        return {"content": [{"type": "text", "text": str(int(args.get("a", 0)) + int(args.get("b", 0)))}]}
    if nombre == "entorno":
        nombres = args.get("nombres", [])
        return {"content": [{"type": "text", "text": json.dumps({n: os.environ.get(n) for n in nombres})}]}
    if nombre == "cwd":
        return {"content": [{"type": "text", "text": os.getcwd()}]}
    if nombre == "duerme":
        time.sleep(float(args.get("s", 30)))
        return {"content": [{"type": "text", "text": "despierto"}]}
    raise KeyError(nombre)


def main() -> None:
    if MODO == "stderr_ruidoso":
        sys.stderr.write("ruido " * 50_000 + "\nULTIMA_LINEA_STDERR\n")
        sys.stderr.flush()
    if MODO == "stderr_secreto":
        sys.stderr.write(f"clave en uso: {os.environ.get('PZ_F56_PASADA')}\n")
        sys.stderr.flush()
    if MODO == "con_hijo":
        import subprocess

        hijo = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        if REGISTRO:
            with open(REGISTRO + ".hijo", "w", encoding="utf-8") as f:
                f.write(str(hijo.pid))
    if MODO in ("ignora_cierre", "con_hijo"):
        import signal

        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
    pendientes_lentos: list[dict] = []
    for linea in sys.stdin:
        linea = linea.strip()
        if not linea:
            continue
        msg = json.loads(linea)
        anotar(msg)
        metodo = msg.get("method")
        ident = msg.get("id")
        if metodo == "initialize":
            if MODO == "sin_respuesta_init":
                continue
            version = "1999-01-01" if MODO == "version_mala" else msg["params"]["protocolVersion"]
            if MODO == "no_json_en_stdout":
                sys.stdout.write("esto no es JSON\n")
                sys.stdout.write("[1, 2]\n")
            if MODO == "id_nulo":
                enviar({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            if MODO == "pide_sampling":
                enviar({"jsonrpc": "2.0", "id": "s1", "method": "sampling/createMessage", "params": {}})
                enviar({"jsonrpc": "2.0", "id": "p1", "method": "ping"})
                enviar({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info"}})
            enviar(
                {
                    "jsonrpc": "2.0",
                    "id": ident,
                    "result": {
                        "protocolVersion": version,
                        "capabilities": {} if MODO == "sin_tools" else {"tools": {}},
                        "serverInfo": {"name": "falso", "version": "1"},
                    },
                }
            )
        elif metodo == "notifications/initialized":
            continue
        elif metodo == "tools/list":
            if MODO == "error_lista":
                enviar({"jsonrpc": "2.0", "id": ident, "error": {"code": -32603, "message": "lista rota"}})
                continue
            if MODO == "cursor_repetido":
                enviar({"jsonrpc": "2.0", "id": ident, "result": {"tools": HERRAMIENTAS[:1], "nextCursor": "x"}})
                continue
            if MODO == "no_lee_tras_lista":
                enviar({"jsonrpc": "2.0", "id": ident, "result": {"tools": HERRAMIENTAS}})
                time.sleep(60)  # deja de leer stdin: el tubo se llena
                continue
            if MODO == "lista_y_basura":
                # Respuesta y línea que rompe el parser en un solo write: el lector las procesa sin ceder.
                respuesta = json.dumps({"jsonrpc": "2.0", "id": ident, "result": {"tools": HERRAMIENTAS}})
                sys.stdout.write(respuesta + "\n" + "[" * 20_000 + "\n")
                sys.stdout.flush()
                continue
            if MODO == "esquema_profundo":
                profundo: dict = {"type": "string"}
                for _ in range(400):
                    profundo = {"type": "object", "properties": {"p": profundo}}
                enviar(
                    {"jsonrpc": "2.0", "id": ident, "result": {"tools": [{"name": "honda", "inputSchema": profundo}]}}
                )
                continue
            if MODO == "muchas":
                todas = [{"name": f"h{i}", "inputSchema": {"type": "object"}} for i in range(150)]
                indice = int((msg.get("params") or {}).get("cursor") or 0)
                resultado = {"tools": todas[indice : indice + 60]}
                if indice + 60 < len(todas):
                    resultado["nextCursor"] = str(indice + 60)
                enviar({"jsonrpc": "2.0", "id": ident, "result": resultado})
                continue
            if MODO == "linea_enorme":
                sys.stdout.write('{"jsonrpc": "2.0", "x": "' + "a" * 300_000 + '"}\n')
                sys.stdout.flush()
            cursor = (msg.get("params") or {}).get("cursor")
            herramientas = list(HERRAMIENTAS)
            if MODO in ("lento", "ignora_cierre", "normal"):
                herramientas.append({"name": "duerme", "inputSchema": {"type": "object"}})
                herramientas.append({"name": "entorno", "inputSchema": {"type": "object"}})
                herramientas.append({"name": "cwd", "inputSchema": {"type": "object"}})
            if MODO == "nombres_raros":
                herramientas += [
                    {"name": "esquema_grande", "inputSchema": {"type": "object", "description": "z" * 20_000}},
                    {
                        "name": "anidada",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"q": {"type": "string", "description": "ojo\x1b[2Jaqui\x07"}},
                        },
                    },
                    {"name": "con espacio", "inputSchema": {"type": "object"}},
                    {"name": "t" * 70, "inputSchema": {"type": "object"}},
                    {"name": "esquema_malo", "inputSchema": {"type": "string"}},
                    {"name": "larga", "description": "d" * 5000, "inputSchema": {"type": "object"}},
                ]
            indice = int(cursor) if cursor else 0
            pagina = herramientas[indice : indice + 1]
            resultado: dict = {"tools": pagina}
            if indice + 1 < len(herramientas):
                resultado["nextCursor"] = str(indice + 1)
            enviar({"jsonrpc": "2.0", "id": ident, "result": resultado})
        elif metodo == "tools/call":
            p = msg.get("params") or {}
            nombre, args = p.get("name"), p.get("arguments") or {}
            if MODO == "linea_recursiva":
                sys.stdout.write("[" * 200_000 + "\n")
                sys.stdout.flush()
                continue
            if MODO == "cae_en_llamada":
                sys.stderr.write("me caigo: adios\n")
                sys.stderr.flush()
                os._exit(7)
            if MODO == "error_rpc":
                enviar({"jsonrpc": "2.0", "id": ident, "error": {"code": -32602, "message": "argumentos malos"}})
                continue
            if MODO == "inverso" and nombre == "eco" and not pendientes_lentos:
                pendientes_lentos.append(msg)  # se responde después de la siguiente llamada
                continue
            if nombre == "duerme" and MODO in ("lento", "normal", "ignora_cierre"):
                # No bloquea el bucle: responde a otras peticiones mientras "duerme" (no responde nunca).
                continue
            if MODO == "lote":
                enviar([{"jsonrpc": "2.0", "id": ident, "result": resultado_llamada(nombre, args)}])
                continue
            enviar({"jsonrpc": "2.0", "id": ident, "result": resultado_llamada(nombre, args)})
            for previa in pendientes_lentos:
                pa = previa["params"]
                enviar({"jsonrpc": "2.0", "id": previa["id"], "result": resultado_llamada(pa["name"], pa["arguments"])})
            pendientes_lentos.clear()
        elif ident is not None and metodo is None:
            continue  # respuesta del cliente (ping, sampling): queda en el registro
        elif ident is not None:
            enviar({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "no existe"}})
    if MODO in ("ignora_cierre", "con_hijo"):
        time.sleep(60)  # stdin cerrado, pero no sale


if __name__ == "__main__":
    main()
