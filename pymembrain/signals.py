"""PObject base class, Signal hierarchy, and signal constants.

This module defines the object model for membrane computing:
- PObject: base class for all objects stored in membranes.
- Signal types: STAY, VANISH, OUT, INTO, CLONE, DISSOLVE, HALT.

HALT is a system-level signal that stops the PSystem and returns the
matched object as the run() return value. Useful for first-solution
searches and NP-complete problem solvers.
"""
import copy


class PObject:
    """Base class for all objects stored in membranes."""
    def __init__(self):
        self._membrane = None


class _Signal:
    """Base class for all signal types returned by rule actions."""
    def __init__(self, _diss: bool = False):
        self._diss = _diss

    @property
    def dissolve(self):
        s = copy.copy(self)
        s._diss = True
        return s


class _Stay(_Signal):
    pass


class _Vanish(_Signal):
    pass


class _Halt(_Signal):
    """System-level signal: halt the PSystem and return the matched object.

    Leaves the matched object in place in its current membrane (like STAY),
    so you can still inspect the tree at halt time. .dissolve is not
    supported - the whole system is stopping anyway.
    """
    @property
    def dissolve(self):
        raise ValueError(
            "HALT does not support .dissolve - the PSystem is stopping anyway."
        )


class _Out(_Signal):
    pass


class _Into(_Signal):
    def __init__(self, child_name: str = None, _diss: bool = False):
        super().__init__(_diss)
        self.child_name = child_name

    @property
    def dissolve(self):
        return _Into(self.child_name, _diss=True)


class _Clone(_Signal):
    def __init__(self, n: int = 1, fn=None, _diss: bool = False):
        super().__init__(_diss)
        self._n = n
        self._fn = fn

    def with_fn(self, fn) -> "_Clone":
        return _Clone(self._n, fn, self._diss)

    def times(self, n: int) -> "_Clone":
        return _Clone(n, self._fn, self._diss)

    @property
    def dissolve(self):
        return _Clone(self._n, self._fn, _diss=True)


def INTO(child_name: str = None) -> _Into:
    """Create an INTO signal targeting a named child (or random if None)."""
    return _Into(child_name)


# Signal constants
OUT = _Out()
STAY = _Stay()
HERE = STAY
VANISH = _Vanish()
CLONE = _Clone()
DISSOLVE = _Vanish(_diss=True)
HALT = _Halt()
