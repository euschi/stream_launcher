"""Oggetti COM finti ma con una vera vtable in memoria.

Il codice da provare chiama i metodi per indice con ctypes, esattamente come con un
oggetto di Windows: un indice o un tipo sbagliato fa fallire il test. Così i rami COM
si provano anche su Linux, dove WINFUNCTYPE è sostituito da CFUNCTYPE.
"""
from __future__ import annotations

import ctypes
from ctypes import c_long, c_void_p

FUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
E_FAIL = -0x7FFFBFFB  # 0x80004005


class ComObject:
    """`methods`: indice nella vtable -> (tipi degli argomenti dopo this, funzione)."""

    def __init__(self, methods: dict):
        self.released = 0
        methods = {2: ((), self._release), **methods}
        self._callbacks = {i: FUNCTYPE(c_long, c_void_p, *types)(fn) for i, (types, fn) in methods.items()}
        self._vtable = (c_void_p * 32)(*(ctypes.cast(self._callbacks[i], c_void_p).value if i in self._callbacks else None
                                         for i in range(32)))
        self._this = c_void_p(ctypes.addressof(self._vtable))

    def _release(self, _this):
        self.released += 1
        return 0

    @property
    def address(self) -> int:
        return ctypes.addressof(self._this)
