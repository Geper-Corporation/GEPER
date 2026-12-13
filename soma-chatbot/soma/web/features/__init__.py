"""Feature plug-ins for the web interface.

A feature bundles everything one capability needs: API routes, a browser
module that adds panels, message renderers and commands, and optional status.
The core knows nothing about any particular feature. To add an integration:

    1. Write a module with a `feature = Feature(...)` object (see geper.py).
    2. Put its browser module in a folder and set `static_dir` and `ui`.
    3. Enable it:  $env:SOMA_WEB_EXTRA_FEATURES = "my_package.my_module:feature"

docs/WEB_ARCHITECTURE.md describes the browser side.
"""
import importlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter

BUILTIN = ("system", "geper", "files", "compare", "reports", "voice", "support")


@dataclass
class Feature:
    id: str
    title: str
    description: str = ""
    ui: Optional[str] = None                 # URL of the browser module
    router: Optional[APIRouter] = None
    static_dir: Optional[Path] = None        # served at /ext/<id>/
    order: int = 100
    status: Optional[Callable[[Any], dict]] = None   # contributes to /api/status

    def manifest(self):
        return {"id": self.id, "title": self.title, "description": self.description,
                "ui": self.ui, "order": self.order}


def _load(spec):
    module_name, _, attribute = spec.partition(":")
    try:
        module = importlib.import_module(module_name)
        feature = getattr(module, attribute or "feature")
    except (ImportError, AttributeError) as error:
        raise SystemExit(f"Cannot load feature '{spec}': {error}")
    if not isinstance(feature, Feature):
        raise SystemExit(f"'{spec}' is not a Feature.")
    return feature


def load_features(enabled=None, extra=None):
    names = list(enabled or BUILTIN)
    unknown = [n for n in names if n not in BUILTIN]
    if unknown:
        raise SystemExit(f"Unknown feature(s): {', '.join(unknown)}. Built-in features: {', '.join(BUILTIN)}.")
    features = [_load(f"soma.web.features.{name}") for name in names]
    features += [_load(spec) for spec in extra or ()]
    ids = [f.id for f in features]
    duplicates = {i for i in ids if ids.count(i) > 1}
    if duplicates:
        raise SystemExit(f"Two features use the id(s): {', '.join(sorted(duplicates))}.")
    return sorted(features, key=lambda f: (f.order, f.id))


STATIC = Path(__file__).resolve().parents[1] / "static"
