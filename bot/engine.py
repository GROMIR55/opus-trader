"""Выбор движка по режиму: paper (виртуальный счёт) или live (BYDFi)."""
from . import db
if db.MODE == 'live':
    from .live import *          # noqa
    from . import live as E
else:
    from .paper import *         # noqa
    from . import paper as E
MODE = db.MODE
