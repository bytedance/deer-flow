"""Render sandbox provider for DeerFlow.

Runs each DeerFlow sandbox as a `Render sandbox <https://render.com/docs/sandboxes>`_
behind DeerFlow's :class:`Sandbox` / :class:`SandboxProvider` contract. The full
contract is implemented: ``execute_command`` plus ``read_file`` / ``write_file``
/ ``update_file`` / ``download_file`` / ``list_dir`` / ``glob`` / ``grep``. File
contents move through the SDK's binary-safe copy endpoints; search shells out to
``find`` / ``grep``.

Configuration example (``config.yaml``)::

    sandbox:
      use: deerflow.community.render_sandbox:RenderSandboxProvider
      # Render-specific options (read via SandboxConfig's ``extra="allow"``):
      api_key: $RENDER_API_KEY         # falls back to the RENDER_API_KEY env var
      workspace_id: tea-...            # falls back to the RENDER_WORKSPACE_ID env var
      plan: 1c-2g                      # optional; Render default when omitted
      image: my-image                  # optional; an image imported into the sandbox group
      sandbox_group_id: sbg-...        # optional; workspace default group when omitted
      replicas: 3                      # active + warm sandbox cap per gateway process
      idle_timeout: 600                # warm sandbox idle seconds before terminate; 0 disables
      max_duration: 14400              # Render sandbox lifetime in seconds; 0 uses Render's default
      environment:                     # exported before every command
        PYTHONUNBUFFERED: "1"

Install the optional SDK before selecting this provider::

    pip install "deerflow-harness[render]"
"""

from .provider import RenderSandboxProvider
from .sandbox import RenderSandbox

__all__ = [
    "RenderSandbox",
    "RenderSandboxProvider",
]
