"""Fictional demo sites (DemoBank, DemoShop, DemoInsure) used as safe default targets."""

from .server import SITES, create_app, create_site, serve_demo

__all__ = ["SITES", "create_app", "create_site", "serve_demo"]
