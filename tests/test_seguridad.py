import pytest

from panzuda.seguridad import REDACTADO, Redactor, es_loopback, is_secure_endpoint


@pytest.mark.parametrize(
    ("url", "esperado"),
    [
        ("https://api.deepseek.com/v1", True),
        ("https://abc.trycloudflare.com/v1", True),
        ("HTTPS://api.example.com", True),
        ("http://127.0.0.1:11434", True),
        ("http://127.5.5.5:8080/v1", True),
        ("http://localhost:8080", True),
        ("http://[::1]:8080", True),
        ("http://192.168.100.16:11434", False),  # LAN por HTTP
        ("http://10.0.0.2", False),
        ("http://api.deepseek.com/v1", False),  # host público por HTTP
        ("http://127.0.0.1.nip.io:8080", False),  # nombre que resuelve a loopback: no cuenta
        ("ftp://127.0.0.1", False),
        ("https://", False),
        ("no es una url", False),
        ("http://[::1", False),
    ],
)
def test_is_secure_endpoint(url: str, esperado: bool) -> None:
    assert is_secure_endpoint(url) is esperado


def test_es_loopback() -> None:
    assert es_loopback("LOCALHOST")
    assert not es_loopback("0.0.0.0")
    assert not es_loopback(None)


def test_redactor_secretos_y_bearer() -> None:
    r = Redactor()
    r.registrar("sk-super-secreta-123")
    r.registrar("abc")  # demasiado corto: no se registra para no destrozar texto normal
    texto = "clave sk-super-secreta-123 y cabecera Authorization: Bearer xyz987654321 y abc"
    salida = r(texto)
    assert "sk-super-secreta-123" not in salida
    assert "xyz987654321" not in salida
    assert salida.count(REDACTADO) == 2
    assert salida.endswith("y abc")


def test_redactor_bearer_suelto() -> None:
    assert "tok_ABCDEFGH1234" not in Redactor()("usa Bearer tok_ABCDEFGH1234 para entrar")


def test_redactor_no_estropea_texto_normal() -> None:
    assert Redactor()("Usa Bearer authentication con OAuth") == "Usa Bearer authentication con OAuth"
