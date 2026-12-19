import pytest
from estadistica import media


def test_media_de_tres_valores() -> None:
    assert media([2, 4, 6]) == 4


def test_media_de_un_valor() -> None:
    assert media([5]) == 5


def test_media_vacia_falla() -> None:
    with pytest.raises(ValueError):
        media([])
