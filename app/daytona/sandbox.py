"""Lifecycle for the standalone OpenManus Daytona runner."""

import asyncio
import atexit
import os
import re
import secrets
import time
from functools import lru_cache

from daytona import Daytona, DaytonaConfig
from daytona.v0 import (
    CreateSandboxFromImageParams,
    Resources,
    Sandbox,
    SandboxState,
    SessionExecuteRequest,
)

from app.config import config


@lru_cache(maxsize=1)
def daytona_client():
    settings = config.daytona
    api_key = os.environ.get("DAYTONA_API_KEY") or settings.daytona_api_key
    if not api_key:
        raise RuntimeError("Configure DAYTONA_API_KEY on the server")
    client = Daytona(DaytonaConfig(api_key=api_key, request_timeout=10, otel_enabled=False))
    atexit.register(client.close)
    return client.v0


async def get_or_start_sandbox(sandbox_id: str):
    def resume():
        daytona = daytona_client()
        sandbox = daytona.get(sandbox_id)
        if sandbox.state in (SandboxState.ARCHIVED, SandboxState.STOPPED):
            daytona.start(sandbox, timeout=35)
            start_supervisord_session(sandbox)
        return sandbox

    return await asyncio.to_thread(resume)


def start_supervisord_session(sandbox: Sandbox):
    session_id = "supervisord-session"
    sandbox.process.create_session(session_id)
    sandbox.process.execute_session_command(
        session_id,
        SessionExecuteRequest(
            command="exec /usr/bin/supervisord -n -c /etc/supervisor/conf.d/supervisord.conf",
            run_async=True,
        ),
        timeout=5,
    )
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        probe = sandbox.process.exec("curl -sS --max-time 2 -o /dev/null http://127.0.0.1:6080/", timeout=4)
        if probe.exit_code == 0:
            return
        time.sleep(0.5)
    raise TimeoutError("The Daytona desktop did not become ready")


def create_sandbox(password: str | None = None, project_id: str | None = None):
    """This synchronous SDK entry point is called off the async loop."""
    settings = config.daytona
    image = settings.sandbox_image_name
    if not image or not re.fullmatch(r".+@sha256:[0-9a-f]{64}", image):
        raise ValueError("Configure a reviewed Daytona desktop image pinned to its SHA-256 digest")
    if password is not None and (len(password) < 8 or len(set(password[:8])) < 5):
        raise ValueError("Configure a strong VNC password or use the generated credential")
    params = CreateSandboxFromImageParams(
        image=image,
        target=settings.daytona_target,
        public=False,
        labels={"id": project_id} if project_id else None,
        env_vars={
            "CHROME_PERSISTENT_SESSION": "true",
            "RESOLUTION": "1024x768x24",
            "RESOLUTION_WIDTH": "1024",
            "RESOLUTION_HEIGHT": "768",
            "VNC_PASSWORD": password or secrets.token_urlsafe(6),
            "ANONYMIZED_TELEMETRY": "false",
            "CHROME_DEBUGGING_PORT": "9222",
            "CHROME_DEBUGGING_HOST": "localhost",
        },
        resources=Resources(cpu=2, memory=4, disk=5, gpu=0),
        auto_stop_interval=5,
        auto_delete_interval=0,
        ttl_minutes=10,
    )
    daytona = daytona_client()
    sandbox = daytona.create(params, timeout=45)
    try:
        start_supervisord_session(sandbox)
    except BaseException:
        daytona.delete(sandbox, timeout=15, wait=True)
        raise
    return sandbox


async def delete_sandbox(sandbox_id: str):
    def remove():
        daytona = daytona_client()
        daytona.delete(daytona.get(sandbox_id), timeout=15, wait=True)
        return True

    return await asyncio.to_thread(remove)
