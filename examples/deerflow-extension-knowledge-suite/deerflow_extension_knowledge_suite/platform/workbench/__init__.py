"""Tenant-role knowledge workbench. Legacy policy/ingest paths are unchanged."""

from .documents import Documents
from .libraries import Libraries
from .models import ModelSettings
from .scope import Scope


class ControlPlane(Libraries, Documents, ModelSettings, Scope):
    """Compose the independently tested fixed resource operations."""
