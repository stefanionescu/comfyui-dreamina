"""Find the canvas every node writes to, and create it when there is none.

Every run checks the account's canvas list first, so a new canvas replaces one the person deleted on Dreamina before any
upload or run. Runs that reach the check at the same time share one check, so they create at most one canvas.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING
import asyncio
import weakref

from .cli import parse_reply, send_command
from .failures import build_failure
from ..state.errors import ErrorCode, DreaminaError
from ..state.replies import CanvasReply, CanvasListReply
from ..config.dreamina import CANVAS_NAME, CALL_SECONDS, CANVAS_PAGE_SIZE
from ..state.generations import CanvasRecord
from ..config.generations import RECORD_VERSION
from ..config.messages.run import CLI_FAILED

if TYPE_CHECKING:
    from ..storage.canvas import CanvasStore

# The canvas step in flight on each event loop, which every caller that reaches the step at the same time shares.
_STEPS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Task[CanvasRecord]] = weakref.WeakKeyDictionary()


async def _is_listed(project_id: str) -> bool:
    """Whether the account's canvas list holds this canvas, reading page after page until it finds the canvas.

    Args:
        project_id: The ID of the canvas to look for.

    Returns:
        True when a page of the list holds the canvas.

    Raises:
        build_failure: When the CLI refuses a list call.

    """
    cursor: str | None = None
    while True:
        arguments = ('canvas', 'ls', '--limit', str(CANVAS_PAGE_SIZE), *(('--cursor', cursor) if cursor else ()))
        result = await send_command(arguments, CALL_SECONDS['READ'])
        if not result.reply.ok:
            raise build_failure(result, CLI_FAILED)
        page = parse_reply(result.reply.payload, CanvasListReply)
        if any(item.project_id == project_id for item in page.items):
            return True
        if not page.has_more or not page.next_cursor:
            return False
        cursor = page.next_cursor


async def _create_canvas(store: CanvasStore) -> CanvasRecord:
    """Create the pack's canvas with an ID made here, and save it.

    Only a lost or unreadable reply sends the same call again, once, with the same ID, so a lost reply never leaves a
    second canvas. The CLI's current canvas is never changed.

    Args:
        store: The store that saves the new record.

    Returns:
        The record of the new canvas.

    Raises:
        DreaminaError: When the create call fails for a cause other than a lost or unreadable reply.
        build_failure: When the CLI refuses the create call.

    """
    project_id = str(uuid.uuid4())
    arguments = ('canvas', 'create', CANVAS_NAME, '--project-id', project_id)
    try:
        result = await send_command(arguments, CALL_SECONDS['READ'])
    except DreaminaError as error:
        if error.code is not ErrorCode.TRANSPORT:
            raise
        result = await send_command(arguments, CALL_SECONDS['READ'])
    if not result.reply.ok:
        raise build_failure(result, CLI_FAILED)
    project = parse_reply(result.reply.payload, CanvasReply).project
    record = CanvasRecord(version=RECORD_VERSION, project_id=project.project_id, web_url=project.web_url)
    await asyncio.to_thread(store.save, record)
    return record


async def _run_canvas_step(store: CanvasStore) -> CanvasRecord:
    """Return the saved canvas while the account's canvas list holds it, or create one over the record.

    Args:
        store: The store that holds the saved canvas record.

    Returns:
        The saved canvas, or the new one when the store holds none or the person deleted the saved one.

    """
    record = await asyncio.to_thread(store.read)
    if record is not None and await _is_listed(record.project_id):
        return record
    return await _create_canvas(store)


def _delete_step(step: asyncio.Task[CanvasRecord]) -> None:
    """Drop a finished canvas step, so a later caller checks the canvas list again.

    Its failure already reached every caller still waiting. Taking it here keeps a step whose callers all cancelled
    from failing unseen.

    Args:
        step: The finished task.

    """
    del _STEPS[step.get_loop()]
    if not step.cancelled():
        step.exception()


async def prepare_canvas(store: CanvasStore) -> CanvasRecord:
    """Return the canvas every node writes to, sharing one canvas step with every caller that asks at the same time.

    A task belongs to its event loop. ComfyUI runs each prompt, a batch included, on a new loop, so this module keeps
    the step in flight per loop. Callers on one loop share the first caller's step, which reads the first caller's
    store. Every caller passes the runtime's one store. A caller that comes after the step ends checks again. A
    caller's cancel leaves the step running for the others.

    Args:
        store: The store that holds the saved canvas record.

    Returns:
        The saved or new canvas record.

    """
    loop = asyncio.get_running_loop()
    step = _STEPS.get(loop)
    if step is None:
        step = _STEPS[loop] = asyncio.create_task(_run_canvas_step(store))
        step.add_done_callback(_delete_step)
    return await asyncio.shield(step)


__all__ = ['prepare_canvas']
