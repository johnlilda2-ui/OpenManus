"""Private Daytona workspaces for CATARON's bounded artifact tool."""

import json
import re
import shlex
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import UUID

from daytona import Daytona, DaytonaConfig, DaytonaError, DaytonaNotFoundError, DaytonaTimeoutError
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
PROCESS_RUNNER = r"""
import json
import os
import selectors
import signal
import subprocess
import sys
import time

argv = json.loads(sys.argv[1])
directory = os.open(sys.argv[2], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    os.fchdir(directory)
finally:
    os.close(directory)
try:
    child = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=True,
        env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8"},
    )
except OSError as error:
    code = 127 if isinstance(error, FileNotFoundError) else 126
    print(json.dumps({"status": "finished", "exit_code": code, "output": error.strerror}))
    sys.exit(0)
with child, selectors.DefaultSelector() as selector:
    deadline = time.monotonic() + int(sys.argv[3])
    selector.register(child.stdout, selectors.EVENT_READ)
    output = bytearray()
    status = "finished"
    try:
        while len(output) <= 4096:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                status = "timed_out"
                break
            chunk = os.read(child.stdout.fileno(), 4097 - len(output))
            if not chunk:
                try:
                    child.wait(timeout=max(.001, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    status = "timed_out"
                break
            output.extend(chunk)
        if len(output) > 4096:
            status = "output_limit"
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    child.wait(timeout=1)
    print(json.dumps({"status": status, "exit_code": child.returncode,
                      "output": output[:4096].decode("utf-8", errors="replace")}))
"""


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


def validate_python(code):
    if not isinstance(code, str) or not code.strip() or "\0" in code:
        raise WorkspaceError("Provide a nonempty Python snippet.")
    try:
        size = len(code.encode("utf-8"))
    except UnicodeError:
        raise WorkspaceError("Python must be valid UTF-8.") from None
    if size > 8000:
        raise WorkspaceError("Python snippets are limited to 8 KB.")


def validate_command(argv):
    if (not isinstance(argv, list) or not 1 <= len(argv) <= 32
            or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}", argv[0])):
        raise WorkspaceError("Provide an executable name and its argument list.")
    try:
        size = sum(len(arg.encode("utf-8")) for arg in argv)
    except UnicodeError:
        raise WorkspaceError("Command arguments must be valid UTF-8.") from None
    if size > 8000:
        raise WorkspaceError("Command arguments are limited to 8 KB.")


@dataclass
class ArtifactWorkspace:
    sandbox: object
    deadline: float

    def write_document(self, filename, content):
        mime, expected = text_artifact(filename, content)
        return mime, self.write_artifact(filename, expected)

    def run_python(self, code):
        validate_python(code)
        return self._run_process(["python3", "-I", "-B", "-c", code], 8)

    def run_terminal(self, argv):
        validate_command(argv)
        return self._run_process(argv, 24)

    def _run_process(self, argv, seconds):
        if time.monotonic() + seconds + 7 >= self.deadline:
            raise WorkspaceError("The workspace deadline is too close to start a command.")
        command = shlex.join([
            "timeout", "-k", "1", str(seconds + 3), "python3", "-I", "-B", "-c",
            PROCESS_RUNNER, json.dumps(argv), str(ARTIFACT_ROOT), str(seconds),
        ])
        try:
            result = self.sandbox.process.exec(command, timeout=seconds + 6)
        except DaytonaError:
            raise WorkspaceError("Daytona could not return a command result.") from None
        if result.exit_code != 0 or not isinstance(result.result, str) or len(result.result) > 30_000:
            raise WorkspaceError("The workspace command runner did not return a result.")
        try:
            report = json.loads(result.result)
            if (not isinstance(report, dict) or report.get("status") not in ("finished", "timed_out", "output_limit")
                    or type(report.get("exit_code")) is not int or not isinstance(report.get("output"), str)
                    or len(report["output"]) > 4096):
                raise ValueError
        except (ValueError, RecursionError):
            raise WorkspaceError("The workspace command runner returned an invalid result.") from None
        return {field: report[field] for field in ("status", "exit_code", "output")}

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
    wall_minutes=TTL_MINUTES, idle_minutes=2, browser_domains=(),
):
    """Allocate once and confirm cleanup. The provider's wall-clock TTL survives worker exits."""
    identity = UUID(task_id).hex
    if not api_key or not snapshot_name:
        raise WorkspaceError("A verified Daytona snapshot and server credential are required.")
    if type(wall_minutes) is not int or type(idle_minutes) is not int or not 1 <= idle_minutes < wall_minutes <= 30:
        raise WorkspaceError("Set a positive idle timeout below the workspace lifetime, up to 30 minutes.")
    check()
    with client(DaytonaConfig(api_key=api_key, request_timeout=8, otel_enabled=False)) as root:
        daytona = root.v0
        snapshot = daytona.snapshot.get(snapshot_name)
        if (not snapshot.id or (snapshot_id and snapshot.id != snapshot_id) or snapshot.state.value != "active" or
                snapshot.gpu != 0 or not 0 < snapshot.cpu <= MAX_CPU or
                not 0 < snapshot.mem <= MAX_MEMORY or not 0 < snapshot.disk <= MAX_DISK):
            raise WorkspaceError("The configured snapshot exceeds the CPU workspace authorization.")
        check()
        deadline = time.monotonic() + wall_minutes * 60
        name = f"cataron-{identity}"
        labels = {"cataron-task": identity}
        domains = ",".join(browser_domains) or None
        try:
            sandbox = daytona.create(CreateSandboxFromSnapshotParams(
                name=name, snapshot=snapshot.id, public=False, network_block_all=not domains,
                domain_allow_list=domains,
                labels=labels, ttl_minutes=wall_minutes, auto_stop_interval=idle_minutes,
                auto_delete_interval=0, queue_timeout=1,
            ), timeout=30)
        except DaytonaTimeoutError:
            # Allocation may have succeeded. Recover only this task's named workspace.
            try:
                candidate = daytona.get(name, request_timeout=5)
                if candidate.name == name and candidate.labels.get("cataron-task") == identity:
                    daytona.delete(candidate, timeout=15, wait=True)
            except DaytonaError:
                # The provider wall-clock TTL remains in force even when cleanup is unconfirmed.
                pass
            raise WorkspaceError("The workspace allocation did not finish in time.") from None
        try:
            check()
            if (sandbox.public is not False or sandbox.network_block_all is not (not domains) or
                    (domains and set((sandbox.domain_allow_list or "").split(",")) != set(browser_domains)) or
                    sandbox.auto_stop_interval != idle_minutes or sandbox.auto_delete_interval != 0 or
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
            try:
                daytona.delete(sandbox, timeout=15, wait=True)
            except DaytonaNotFoundError:
                pass
