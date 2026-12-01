import shlex
import subprocess
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
from openmanus_cataron_workspace import (
    WorkspaceError,
    artifact_workspace,
    text_artifact,
)

TASK = "2cb400fe-df78-4fbb-8e5e-ac2bf103e3dc"


def fixture(**policy):
    provider = Mock()
    provider.snapshot.get.return_value = SimpleNamespace(
        id="snapshot-id", name="snapshot", state=SimpleNamespace(value="active"),
        gpu=0, cpu=2, mem=4, disk=5,
    )
    sandbox = provider.create.return_value
    sandbox.configure_mock(public=False, network_block_all=True, gpu=0, cpu=2, memory=4, disk=5)
    sandbox.process.exec.return_value.exit_code = 0
    sandbox.fs.download_file_stream.side_effect = lambda *a, **kw: (part for part in [b'{"x":1}'])
    context = artifact_workspace(
        api_key="fake", snapshot_id="snapshot-id", snapshot_name="snapshot", task_id=TASK,
        check=lambda: None, client=lambda cfg: nullcontext(SimpleNamespace(v0=provider)), **policy,
    )
    return provider, sandbox, context


def test_private_cpu_configuration_verified_file_and_cleanup():
    provider, sandbox, context = fixture()
    with context as workspace:
        assert workspace.write_document("output.json", '{"x":1}') == ("application/json", b'{"x":1}')
    params = provider.create.call_args.args[0]
    assert params.name == "cataron-" + UUID(TASK).hex
    assert params.snapshot == "snapshot-id" and params.queue_timeout == 1
    assert params.public is False and params.network_block_all
    assert params.ttl_minutes == 4 and params.auto_stop_interval == 2
    assert params.env_vars is None and params.secrets is None
    sandbox.fs.upload_file.assert_called_once_with(b'{"x":1}', "/tmp/cataron-artifacts/output.json", timeout=5)
    provider.delete.assert_called_once_with(sandbox, timeout=15, wait=True)


@pytest.mark.parametrize("field,value", [("gpu", 1), ("cpu", 4), ("id", "wrong")])
def test_ineligible_snapshot_never_allocates(field, value):
    provider, _, context = fixture()
    setattr(provider.snapshot.get.return_value, field, value)
    with pytest.raises(WorkspaceError), context:
        pytest.fail("unexpected workspace")
    provider.create.assert_not_called()


def test_setup_failure_still_deletes():
    provider, sandbox, context = fixture()
    sandbox.process.exec.return_value.exit_code = 1
    with pytest.raises(WorkspaceError), context:
        pytest.fail("unexpected workspace")
    provider.delete.assert_called_once()


def test_configured_lifetime_and_idle_are_independent_provider_limits():
    provider, _, context = fixture(wall_minutes=12, idle_minutes=3)
    with context:
        assert provider.create.call_args.args[0].ttl_minutes == 12
        assert provider.create.call_args.args[0].auto_stop_interval == 3
    provider, _, context = fixture(wall_minutes=12, idle_minutes=12)
    with pytest.raises(WorkspaceError), context:
        pytest.fail("unexpected workspace")
    provider.create.assert_not_called()


def test_misconfigured_sandbox_is_deleted_before_any_commands():
    provider, sandbox, context = fixture()
    sandbox.public = True
    with pytest.raises(WorkspaceError), context:
        pytest.fail("unexpected workspace")
    sandbox.process.exec.assert_not_called()
    provider.delete.assert_called_once()


def test_readback_failure_still_deletes():
    provider, _, context = fixture()
    with pytest.raises(WorkspaceError), context as workspace:
        workspace.write_document("output.txt", "wrong")
    provider.delete.assert_called_once()


def test_python_runner_uses_remote_process_contract_and_bounds_output(tmp_path):
    provider, sandbox, context = fixture()

    def run_locally(command, cwd=None, timeout=None):
        if cwd is None:
            return SimpleNamespace(exit_code=0)
        assert cwd == "/tmp/cataron-artifacts" and timeout == 14
        process = subprocess.run(shlex.split(command), cwd=tmp_path, capture_output=True,
                                 text=True, timeout=timeout)
        return SimpleNamespace(exit_code=process.returncode, result=process.stdout)

    sandbox.process.exec.side_effect = run_locally
    with context as workspace:
        report = workspace.run_python("print('Total:', 2 + 3)")
        assert report == {"status": "finished", "exit_code": 0, "output": "Total: 5\n"}
        report = workspace.run_python("raise ValueError('fixture')")
        assert report["exit_code"] == 1 and "ValueError: fixture" in report["output"]
        report = workspace.run_python("print('a' * 7000)")
        assert report["status"] == "output_limit" and len(report["output"]) == 4096
        with pytest.raises(WorkspaceError):
            workspace.run_python("x" * 8001)
    provider.delete.assert_called_once()


@pytest.mark.parametrize("name,value", [
    ("../outside.json", "{}"), ("/tmp/a.txt", "a"), ("file.docx", "a"),
    ("file.json", "NaN"), ("file.json", "{wrong}"), ("file.csv", "a,b\nx"),
    ("file.txt", "x" * 96_001),
])
def test_bad_document_rejected(name, value):
    with pytest.raises(WorkspaceError):
        text_artifact(name, value)
