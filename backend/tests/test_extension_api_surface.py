"""The contract package's public surface must import cleanly and stay complete.

A typo in a re-exported name breaks `import deerflow_extension_api` for every
extension, which is a silent-until-startup failure for third parties.
"""


def test_api_version_matches_the_packaging_metadata():
    """A contract version that disagrees with the wheel's version makes pip
    resolution and the ``@extension`` marker disagree about the same host."""
    import tomllib
    from pathlib import Path

    from deerflow_extension_api import API_VERSION

    pyproject = Path(__file__).resolve().parents[1] / "packages" / "extension-api" / "pyproject.toml"
    declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert declared == API_VERSION
