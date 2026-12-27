"""Synchronous characterization runtime composed through the application root."""

from .application import create_sync_app

app = create_sync_app()

__all__ = ["app"]
