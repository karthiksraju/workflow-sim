"""Process-isolated deterministic workflow testing. Alpha API."""
__version__ = "0.1.0a5"

from .runner import run
from .verify import verify

__all__ = ['run', 'verify', '__version__']
