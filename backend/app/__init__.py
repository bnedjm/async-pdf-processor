"""async-pdf-processor backend."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("async-pdf-processor")
except PackageNotFoundError:  # pragma: no cover - running from a source tree
    __version__ = "0.0.0+local"
