"""Production ASGI entrypoint composed from explicit application dependencies."""

from .application import create_asgi_app

app = create_asgi_app()

__all__ = ["app"]
