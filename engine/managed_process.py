"""Owned process containment and bounded cleanup for asynchronous runners."""
import asyncio
import os
from pathlib import Path
import signal
import sys


async def run_managed(command, *, env=None, cwd=None, timeout=240, drain_timeout=5):
    if sys.platform == "win32":
        from engine.process_guard import controller_identity
        controller_pid, controller_birth = controller_identity()
        env = dict(os.environ if env is None else env)
        env.update(QA_CONTROLLER_PID=controller_pid, QA_CONTROLLER_BIRTH=controller_birth)
        command = [sys.executable, str(Path(__file__).with_name("process_guard.py")), *command]
        options = {}
    else:
        options = {"start_new_session": True}
    process = await asyncio.create_subprocess_exec(*command, env=env, cwd=cwd,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=10 * 1024 * 1024, **options)
    communication = asyncio.create_task(process.communicate())

    async def stop():
        if sys.platform != "win32":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(asyncio.shield(communication), drain_timeout)
        except asyncio.TimeoutError:
            communication.cancel()
            raise RuntimeError("Owned runner pipes did not drain after termination")

    try:
        output = await asyncio.wait_for(asyncio.shield(communication), timeout)
        # Normal guard exit closes the Windows job. POSIX cleanup also removes
        # descendants that closed their pipes but remain alive.
        if sys.platform != "win32":
            await stop()
        return process.returncode, output
    except asyncio.CancelledError:
        cleanup = asyncio.create_task(stop())
        await asyncio.shield(cleanup)
        raise
    except asyncio.TimeoutError:
        await stop()
        raise
    except Exception:
        await stop()
        raise
