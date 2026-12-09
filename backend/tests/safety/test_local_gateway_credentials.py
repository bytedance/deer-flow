from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = BACKEND_ROOT / "packages" / "harness" / "deerflow" / "models" / "local_gateway_credentials.py"
SPEC = importlib.util.spec_from_file_location("deerflow_local_gateway_credentials", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
credentials = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = credentials
SPEC.loader.exec_module(credentials)


class LocalGatewayCredentialTests(unittest.TestCase):
    def _token_file(self, directory: Path, content: bytes = b"A" * 48) -> Path:
        path = directory / "bridge-token"
        path.write_bytes(content)
        path.chmod(0o400)
        return path

    def test_reads_one_base64url_token_and_trims_one_terminal_newline(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            directory = Path(raw_directory)
            token = b"A" * 48
            path = self._token_file(directory, token + b"\n")

            self.assertEqual(credentials.load_local_gateway_bearer_token(path), token.decode("ascii"))

    def test_rejects_missing_malformed_and_unsafe_files_without_echoing_content(self) -> None:
        cases = (
            ("missing", None),
            ("empty", b""),
            ("spaces", b"not a valid token"),
            ("multiple-lines", b"A" * 48 + b"\nB"),
            ("oversized", b"A" * 513),
        )
        with tempfile.TemporaryDirectory() as raw_directory:
            directory = Path(raw_directory)
            for label, content in cases:
                with self.subTest(label=label):
                    path = directory / label
                    if content is not None:
                        path.write_bytes(content)
                        path.chmod(0o400)
                    with self.assertRaises(credentials.LocalGatewayCredentialError) as failure:
                        credentials.load_local_gateway_bearer_token(path)
                    self.assertNotIn("not a valid token", str(failure.exception))

    def test_rejects_symlink_and_group_or_world_writable_files(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            directory = Path(raw_directory)
            target = self._token_file(directory)
            symlink = directory / "token-link"
            os.symlink(target, symlink)

            with self.assertRaises(credentials.LocalGatewayCredentialError):
                credentials.load_local_gateway_bearer_token(symlink)

            target.chmod(0o640)
            with self.assertRaises(credentials.LocalGatewayCredentialError):
                credentials.load_local_gateway_bearer_token(target)

            target.chmod(0o404)
            with self.assertRaises(credentials.LocalGatewayCredentialError):
                credentials.load_local_gateway_bearer_token(target)


if __name__ == "__main__":
    unittest.main()
