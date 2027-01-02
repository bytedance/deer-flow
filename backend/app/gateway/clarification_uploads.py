"""Web clarification uploads. Only the gateway issues and resolves file references."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from deerflow_extension_api.file_input import AdmittedFile
from deerflow_extension_api.host_capabilities import HostCapabilityError
from fastapi import HTTPException, Request
from langchain_core.messages import HumanMessage

from app.gateway.auth import config as auth_config
from app.gateway.checkpoint_lineage import checkpoint_messages
from deerflow.agents.human_input import CLARIFICATION_EXTENSIONS, FILE_CLARIFICATION_PREFIX, extract_unanswered_human_input_request, read_human_input_response
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.uploads.manager import get_uploads_dir, normalize_filename, upload_virtual_path
from deerflow.utils.file_io import run_file_io

if TYPE_CHECKING:
    from app.gateway.routers.thread_runs import RegeneratePrepareResponse
    from app.gateway.routers.uploads import UploadLimits
    from app.gateway.run_models import RunCreateRequest
    from deerflow.config.app_config import AppConfig


@dataclass(frozen=True)
class AdmittedFileReply:
    """Files verified at admission. The run start fills in the last two fields."""

    user_id: str
    thread_id: str
    request_id: str
    files: tuple[AdmittedFile, ...]
    replay: bool
    run_id: str = ""
    message_id: str = ""

    @property
    def attachments(self) -> list[dict]:
        return [{"filename": f.filename, "size": f.size, "path": f.path, "status": "uploaded"} for f in self.files]

    @contextmanager
    def for_invocation(self, user_id: str, thread_id: object, run_id: object) -> Iterator[InvocationFileInput | None]:
        """Lend the reply to one tool call of the run it was admitted for."""
        if (user_id, thread_id, run_id) != (self.user_id, self.thread_id, self.run_id):
            yield None
            return
        handle = InvocationFileInput(self.request_id, self.run_id, self.message_id, self.replay, self.files, self)
        try:
            yield handle
        finally:
            handle._expired.set()

    async def read(self, name: str) -> bytes:
        file = next((f for f in self.files if f.field == name), None)
        if file is None:
            raise HostCapabilityError("file_field_not_found", "No file was submitted for this field")
        return await run_file_io(self._read, file)

    def _read(self, file: AdmittedFile) -> bytes:
        path = get_uploads_dir(self.thread_id, user_id=self.user_id) / file.filename
        try:
            with _open_upload(path) as (stream, _):
                # One extra byte makes a file that grew fail the hash as well.
                data = stream.read(file.size + 1)
            if hashlib.sha256(data).hexdigest() != file.sha256:
                raise ValueError
        except (ValueError, OSError) as exc:
            raise HostCapabilityError("file_input_changed", "The submitted file is unavailable or changed") from exc
        return data


@dataclass(frozen=True)
class InvocationFileInput:
    """``AdmittedFileInput`` for one tool call. Only the identity outlives the call."""

    request_id: str
    run_id: str
    message_id: str
    replay: bool
    files: tuple[AdmittedFile, ...]
    _reply: AdmittedFileReply = field(repr=False)
    _expired: threading.Event = field(default_factory=threading.Event, repr=False)

    async def read(self, field: str) -> bytes:
        self._require_active()
        data = await self._reply.read(field)
        # A read the handler left running can finish after the call has ended.
        self._require_active()
        return data

    def _require_active(self) -> None:
        if self._expired.is_set():
            raise HostCapabilityError("file_input_expired", "The tool call that received this file has ended")


@contextmanager
def _open_upload(path: Path) -> Iterator[tuple[BinaryIO, int]]:
    """Open a regular upload without following a link, and yield it with its size."""
    entry = path.lstat()
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(entry, opened):
            raise ValueError
        yield stream, opened.st_size
        if not os.path.samestat(opened, path.lstat()):
            raise ValueError


async def pending_fields(request: Request, thread_id: str, request_id: str) -> dict[str, dict]:
    from app.gateway.coordination_workers import managed_task
    from app.gateway.services import build_thread_checkpoint_state_accessor

    if not request_id.startswith(FILE_CLARIFICATION_PREFIX) or await managed_task(request, thread_id):
        raise HTTPException(409, "File requests require a Web chat")
    accessor, config = await build_thread_checkpoint_state_accessor(request, thread_id=thread_id, fail_closed=True)
    snapshot = await accessor.aget(config)
    prompt = extract_unanswered_human_input_request(checkpoint_messages(snapshot), include_details=True)
    if not prompt or prompt["source"] != "ask_clarification" or prompt["request_id"] != request_id or prompt.get("input_mode") != "form":
        raise HTTPException(409, "This file request is no longer pending")
    fields = prompt.get("fields")
    if not isinstance(fields, list) or not all(isinstance(f, dict) and isinstance(f.get("name"), str) for f in fields):
        raise HTTPException(409, "Invalid file request")
    result = {f["name"]: f for f in fields if f.get("type") == "file"}
    if not result or any(not isinstance(f.get("accept"), list) or not isinstance(f.get("required"), bool) for f in result.values()):
        raise HTTPException(409, "Invalid file request")
    return result


def _reject_nonfinite(value: str) -> None:
    raise ValueError(f"Invalid JSON number {value}")


def _validate_type(file: BinaryIO, ext: str, size: int) -> None:
    """Inspect the private multipart spool before conversion or sandbox publication."""
    signatures = {".pdf": b"%PDF-", ".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff"}
    if ext in signatures:
        if not file.read(8).startswith(signatures[ext]):
            raise ValueError
    elif ext in {".docx", ".xlsx"}:
        with zipfile.ZipFile(file) as archive:
            archive.getinfo("[Content_Types].xml")
            archive.getinfo("word/document.xml" if ext == ".docx" else "xl/workbook.xml")
    else:
        text = file.read(size).decode("utf-8-sig")
        if not text.strip() or "\x00" in text:
            raise ValueError
        if ext == ".json":
            json.loads(text, parse_constant=_reject_nonfinite)


def inspect_upload(file: BinaryIO, filename: str, field: dict | None, limits: UploadLimits) -> str:
    if not field:
        raise HTTPException(422, "Unknown upload field")
    try:
        ext = Path(normalize_filename(filename)).suffix.lower()
        if ext not in CLARIFICATION_EXTENSIONS or ext not in field["accept"]:
            raise ValueError
        size = file.seek(0, os.SEEK_END)
        if size > min(limits.max_file_size, limits.max_total_size):
            raise HTTPException(413, "Upload exceeds size limit")
        file.seek(0)
        _validate_type(file, ext, size)
        file.seek(0)
        digest = hashlib.file_digest(file, "sha256").hexdigest()
        file.seek(0)
        return digest
    except (ValueError, KeyError, RecursionError, zipfile.BadZipFile) as exc:
        raise HTTPException(422, "Invalid file type or content for this field") from exc


def upload_receipt(thread_id: str, request_id: str, field: str, filename: str, digest: str) -> str:
    key = hmac.digest(auth_config.get_auth_config().jwt_secret.encode(), b"deerflow:clarification-upload:v1", "sha256")
    payload = json.dumps([get_effective_user_id(), thread_id, request_id, field, filename, digest]).encode()
    return hmac.new(key, payload, "sha256").hexdigest()


def _fingerprint(receipt: str) -> str:
    """A checkpoint can verify the same bytes later without storing a usable receipt."""
    return hashlib.sha256(receipt.encode()).hexdigest()


def _verify_files(thread_id: str, request_id: str, fields: dict[str, dict] | None, refs: dict, limits: UploadLimits) -> AdmittedFileReply:
    """Check fresh receipts against the open card, or fingerprints from a verified replay."""
    if fields is not None and (refs.keys() - fields.keys() or any(f["required"] and name not in refs for name, f in fields.items())):
        raise HTTPException(422, "Missing or unknown file field")
    if len(refs) > limits.max_files:
        raise HTTPException(413, "Too many files")
    user_id = get_effective_user_id()
    directory = get_uploads_dir(thread_id, user_id=user_id)
    files = []
    total = 0
    for name, ref in refs.items():
        try:
            filename = ref["filename"]
            proof = ref["receipt"] if fields is not None else ref["fingerprint"]
            accepted = fields[name]["accept"] if fields is not None else CLARIFICATION_EXTENSIONS
            if not isinstance(filename, str) or not isinstance(proof, str) or normalize_filename(filename) != filename or Path(filename).suffix.lower() not in accepted:
                raise ValueError
            with _open_upload(directory / filename) as (stream, size):
                total += size
                if size > limits.max_file_size or total > limits.max_total_size:
                    raise HTTPException(413, "Upload exceeds size limit")
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                expected = upload_receipt(thread_id, request_id, name, filename, digest)
                if fields is None:
                    expected = _fingerprint(expected)
                if not hmac.compare_digest(proof, expected):
                    raise ValueError
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise HTTPException(409, "File unavailable or changed. Upload it again.") from exc
        files.append(AdmittedFile(field=name, filename=filename, path=upload_virtual_path(filename), size=size, sha256=digest))
    return AdmittedFileReply(user_id, thread_id, request_id, tuple(files), replay=fields is None)


def _file_response(kwargs: dict) -> dict | None:
    raw = kwargs.get("human_input_response")
    if isinstance(raw, dict):
        request_id = raw.get("request_id")
        if "uploads" in raw or (isinstance(request_id, str) and request_id.startswith(FILE_CLARIFICATION_PREFIX)):
            return raw
    return None


async def admit_file_reply(request: Request, thread_id: str, body: RunCreateRequest, graph_input: dict[str, Any], config: AppConfig) -> tuple[str, AdmittedFileReply] | None:
    """Canonicalize before recording the run. Use one durable key per owner/thread/card."""
    messages = graph_input.get("messages") or []
    for message in messages:
        if not isinstance(message, HumanMessage):
            continue
        kwargs = message.additional_kwargs
        raw = _file_response(kwargs)
        if raw is None:
            continue
        reply = read_human_input_response(kwargs)
        refs = raw.get("uploads", {})
        if not reply or reply["source"] != "ask_clarification" or reply["response_kind"] != "text" or not isinstance(refs, dict):
            raise HTTPException(422, "Invalid file response")
        metadata = body.metadata or {}
        configurable = (body.config or {}).get("configurable") or {}
        custom_checkpoint = body.checkpoint_id or any(configurable.get(k) for k in ("checkpoint_id", "checkpoint_ns", "checkpoint_map"))
        if len(messages) != 1 or body.command or custom_checkpoint or body.multitask_strategy != "reject":
            raise HTTPException(409, "File replies must target the current idle thread")
        if body.checkpoint and "regenerate_from_run_id" in metadata and "replay_kind" not in metadata:
            # The admission lock re-resolves the source and verifies the files
            # before creating a new replay. Never reuse the original card key.
            return None
        if body.checkpoint or "regenerate_from_run_id" in metadata:
            raise HTTPException(409, "File replies must target the current idle thread")
        from app.gateway.routers.uploads import _get_upload_limits

        request_id = reply["request_id"]
        fields = await pending_fields(request, thread_id, request_id)
        admitted = await run_file_io(_verify_files, thread_id, request_id, fields, refs, _get_upload_limits(config))
        kwargs["files"] = admitted.attachments
        kwargs["human_input_response"] = {
            **reply,
            "uploads": {name: ref["filename"] for name, ref in refs.items()},
            "upload_fingerprints": {name: _fingerprint(ref["receipt"]) for name, ref in refs.items()},
        }
        identity = json.dumps([get_effective_user_id(), thread_id, request_id]).encode()
        return "clarification:" + hashlib.sha256(identity).hexdigest(), admitted
    return None


async def verify_file_replay(thread_id: str, body: RunCreateRequest, message: HumanMessage | None, prepared: RegeneratePrepareResponse, configurable: dict, config: AppConfig) -> AdmittedFileReply | None:
    """Rebuild attachments only for the exact answer recovered under the replay lock."""
    source = prepared.input["messages"][0]["additional_kwargs"]
    raw = _file_response(source)
    if raw is None and (message is None or _file_response(message.additional_kwargs) is None):
        return None
    from app.gateway.routers.uploads import _get_upload_limits

    if raw is None or message is None or body.input != prepared.input or configurable.get("checkpoint_map") != prepared.checkpoint.get("checkpoint_map"):
        raise HTTPException(409, "File reply changed. Prepare the replay again.")
    uploads = raw.get("uploads")
    fingerprints = raw.get("upload_fingerprints")
    if not isinstance(uploads, dict) or not isinstance(fingerprints, dict) or uploads.keys() != fingerprints.keys():
        raise HTTPException(409, "Cannot verify the original files. Upload them again.")
    refs = {name: {"filename": filename, "fingerprint": fingerprints[name]} for name, filename in uploads.items()}
    admitted = await run_file_io(_verify_files, thread_id, raw["request_id"], None, refs, _get_upload_limits(config))
    # The run record was normalized before the lock. Its attachment list must
    # match what we are about to hand to the worker.
    if admitted.attachments != source.get("files"):
        raise HTTPException(409, "Cannot verify the original files. Upload them again.")
    message.additional_kwargs["files"] = admitted.attachments
    return admitted
