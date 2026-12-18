import logging

from .hdmimatrix import AsyncHDMIMatrix, HDMIMatrix, HDMIMatrixConnectionError

# Standard practice for libraries: log nothing unless the application sets up
# logging. Without this, Python prints warnings to stderr on its own.
logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__ = ["AsyncHDMIMatrix", "HDMIMatrix", "HDMIMatrixConnectionError"]
