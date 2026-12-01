"""Private Daytona workspaces for CATARON's bounded artifact tool."""

import re
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import UUID

from daytona import Daytona, DaytonaConfig
from daytona.v0 import CreateSandboxFromSnapshotParams


class WorkspaceError(RuntimeError):
    pass


TTL_MINUTES = 4
MAX_CPU = 2
MAX_MEMORY = 4
MAX_DISK = 5
MAX_ARTIFACT_BYTES = 96_000
MAX_EXPORT_BYTES = 2_000_000
SUFFIXES = {".txt": "text/plain", ".csv": "text/csv", ".json": "application/json"}
ARTIFACT_ROOT = PurePosixPath("/tmp/cataron-artifacts")


def text_artifact(filename, content):
    if not isinstance(filename, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", filename):
        raise WorkspaceError("Use a filename with letters, numbers, periods, hyphens or underscores.")
    mime = SUFFIXES.get(PurePosixPath(filename).suffix.casefold())
    if not mime or not isinstance(content, str) or not content or "\0" in content:
        raise WorkspaceError("Provide nonempty plain text, CSV or JSON.")
    try:
        data = content.encode("utf-8")
    except UnicodeError:
        raise WorkspaceError("Provide valid UTF-8 content.") from None
    if len(data) > MAX_ARTIFACT_BYTES:
        raise WorkspaceError("The document exceeds the workspace size limit.")
    if mime == "application/json":
        import json
        try:
            json.loads(content, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            raise WorkspaceError("Provide a valid JSON document.") from None
    if mime == "text/csv":
        import csv
        from io import StringIO
        try:
            rows = csv.reader(StringIO(content, newline=""), strict=True)
            width = len(next(rows, []))
            if not width or any(len(row) != width for row in rows):
                raise ValueError
        except (csv.Error, ValueError):
            raise WorkspaceError("Provide valid CSV with the same number of columns on every row.") from None
    return mime, data


def _reject_json_constant(value):
    raise ValueError(value)


@dataclass
class ArtifactWorkspace:
    sandbox: object
    deadline: float

    def write_document(self, filename, content):
        mime, expected = text_artifact(filename, content)
        return mime, self.write_artifact(filename, expected)

    def write_artifact(self, filename: str, expected: bytes) -> bytes:
        if not isinstance(filename, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", filename):
            raise WorkspaceError("Invalid artifact filename.")
        if not isinstance(expected, bytes) or not 0 < len(expected) <= MAX_EXPORT_BYTES:
            raise WorkspaceError("The document exceeds the workspace size limit.")
        if time.monotonic() + 5 >= self.deadline:
            raise WorkspaceError("The workspace deadline is too close to write a document.")
        path = str(ARTIFACT_ROOT / filename)
        self.sandbox.fs.upload_file(expected, path, timeout=5)
        actual = bytearray()
        with closing(self.sandbox.fs.download_file_stream(path, timeout=5)) as stream:
            for chunk in stream:
                if time.monotonic() >= self.deadline or len(actual) + len(chunk) > len(expected):
                    raise WorkspaceError("The workspace document exceeded the readback limit.")
                actual.extend(chunk)
        if actual != expected:
            raise WorkspaceError("The workspace document failed readback verification.")
        return bytes(actual)


@contextmanager
def artifact_workspace(
    *, api_key, snapshot_id, snapshot_name, task_id, check, client=Daytona,
    wall_minutes=TTL_MINUTES, idle_minutes=2,
):
    """Allocate once and confirm cleanup. The provider's wall-clock TTL survives worker exits."""
    identity = UUID(task_id).hex
    if not api_key or not snapshot_id or not snapshot_name:
        raise WorkspaceError("A verified Daytona snapshot and server credential are required.")
    if type(wall_minutes) is not int or type(idle_minutes) is not int or not 1 <= idle_minutes < wall_minutes <= 30:
        raise WorkspaceError("Set a positive idle timeout below the workspace lifetime, up to 30 minutes.")
    check()
    with client(DaytonaConfig(api_key=api_key, request_timeout=8, otel_enabled=False)) as root:
        daytona = root.v0
        snapshot = daytona.snapshot.get(snapshot_name)
        if (snapshot.id != snapshot_id or snapshot.state.value != "active" or
                snapshot.gpu != 0 or not 0 < snapshot.cpu <= MAX_CPU or
                not 0 < snapshot.mem <= MAX_MEMORY or not 0 < snapshot.disk <= MAX_DISK):
            raise WorkspaceError("The configured snapshot exceeds the CPU workspace authorization.")
        check()
        deadline = time.monotonic() + wall_minutes * 60
        sandbox = daytona.create(CreateSandboxFromSnapshotParams(
            name=f"cataron-{identity}", snapshot=snapshot.id, public=False, network_block_all=True,
            labels={"cataron-task": identity}, ttl_minutes=wall_minutes, auto_stop_interval=idle_minutes,
            auto_delete_interval=0, queue_timeout=1,
        ), timeout=30)
        try:
            check()
            if (sandbox.public is not False or sandbox.network_block_all is not True or
                    sandbox.gpu != 0 or not 0 < sandbox.cpu <= MAX_CPU or
                    not 0 < sandbox.memory <= MAX_MEMORY or not 0 < sandbox.disk <= MAX_DISK):
                raise WorkspaceError("Daytona did not confirm the private CPU workspace configuration.")
            setup = sandbox.process.exec(
                "umask 077; mkdir -- /tmp/cataron-artifacts", timeout=5
            )
            if setup.exit_code != 0:
                raise WorkspaceError("Could not prepare the private artifact directory.")
            yield ArtifactWorkspace(sandbox, deadline)
        finally:
            daytona.delete(sandbox, timeout=15, wait=True)
