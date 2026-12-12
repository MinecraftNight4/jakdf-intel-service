# cogs/fonts.py
"""Unica fuente de las imagenes que genera el bot con Typst (/squad y el calendario de gachas): Roboto Mono (variable).

El archivo va dentro del repo (``assets/fonts``), no en ``sys_save``: asi viaja con el codigo y no hay que copiarlo a mano.
Python manda ``FONT_FAMILY`` a las plantillas ``.typ`` y Typst la busca en la carpeta que devuelve ``font_dir()``.
"""
import os

FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts")
FONT_FILE = "roboto-mono-variable.ttf"
FONT_FAMILY = "Roboto Mono"


def font_dir() -> str:
    """Carpeta para ``typst.compile(font_paths=[...])``. Falla si falta el archivo: sin el, Typst dibujaria la imagen
    con otra fuente sin avisar."""
    if not os.path.isfile(os.path.join(FONT_DIR, FONT_FILE)):
        raise FileNotFoundError(f"falta la fuente {FONT_FILE} en {FONT_DIR}")
    return FONT_DIR
