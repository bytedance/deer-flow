"""Floo sandbox provider for DeerFlow.

Integrates `Floo <https://getfloo.com>`_ sandboxes behind DeerFlow's
:class:`Sandbox` / :class:`SandboxProvider` contract, modeled on the Tenki
and E2B providers in this directory. Each sandbox is an isolated Floo
sandbox: its files live in a workspace that needs no machine, and a micro-VM
attaches only while a command runs. The full contract is implemented —
``execute_command`` plus ``read_file`` / ``write_file`` / ``update_file`` /
``download_file`` / ``list_dir`` / ``glob`` / ``grep`` (file transport uses
the SDK's native ``sandbox.filesystem`` API; search shells out to
``find`` / ``grep``).

Configuration example (``config.yaml``)::

    sandbox:
      use: deerflow.community.floo_sandbox:FlooSandboxProvider
      # Floo-specific options (read via SandboxConfig's ``extra="allow"``):
      api_key: $FLOO_API_KEY           # falls back to FLOO_API_KEY / FLOO_KEY env var
      org_id: org_...                  # optional; FLOO_ORG_ID env var when omitted
      app_name: deer-flow              # optional; Floo app the sandboxes are created on
      image: python:3.12-slim          # optional registry image; SDK default when omitted
      sandbox_timeout: 14400           # Floo sandbox lifetime in seconds
      home_dir: /home/floo             # writable dir backing /mnt/user-data
      environment:                     # injected into every command (and as create-time env)
        PYTHONUNBUFFERED: "1"

Install the SDK before selecting this provider::

    pip install floo-sandbox

The SDK signs in with a Floo API key: set ``FLOO_API_KEY`` to a key from
Floo (a key that belongs to one org acts in it; for a person's key, also set
``FLOO_ORG_ID`` to the org the program acts in).
"""

from .floo_sandbox import FlooSandbox
from .floo_sandbox_provider import FlooSandboxProvider

__all__ = [
    "FlooSandbox",
    "FlooSandboxProvider",
]
