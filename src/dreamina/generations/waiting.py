"""Wait for one accepted generation, send again a read lost on the way, and check a run with a lost reply.

Each call here is a free read-only call and safe to repeat; a cancel kills it at once.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, NoReturn
import asyncio

from pydantic import ValidationError

from ..cli import parse_reply, send_command
from ..failures import build_failure
from ...state.runs import OperationReply
from ...state.errors import ErrorCode, DreaminaError, SubmissionAbsentError
from ...config.dreamina import EXIT_CODES, WAIT_SLICE, CALL_SECONDS, DREAMINA_URLS
from ...config.execution import PROGRESS_STEPS
from ...config.generations import SUBMISSION_ABSENT, WAIT_REREAD_SECONDS
from ...config.messages.run import CLI_FAILED
from ...config.messages.generations import RUN_UNCERTAIN, RUN_UNRECORDED, GENERATION_ABSENT

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..operation import Progress
    from ...state.cli import CliResult


def _is_running(result: CliResult) -> bool:
    """Whether a wait's answer says the generation still runs; a submission Dreamina keeps no record of raises.

    Args:
        result: The result of one wait call.

    Returns:
        True when the exit code says the generation is incomplete.

    Raises:
        SubmissionAbsentError: When the reply carries the code of a submission Dreamina keeps no record of.

    """
    failure = result.reply.error
    if failure is not None and failure.code == SUBMISSION_ABSENT:
        raise SubmissionAbsentError(ErrorCode.UNAVAILABLE, GENERATION_ABSENT.format(**DREAMINA_URLS))
    return result.exit_code == EXIT_CODES['INCOMPLETE']


def _parse_terminal(result: CliResult) -> OperationReply | None:
    """Read a finished wait's reply; None when the reply is unreadable, so the wait reads again.

    Args:
        result: The result of a wait call that ended with success.

    Returns:
        The operation reply, or None.

    """
    try:
        return OperationReply.model_validate(result.reply.payload)
    except ValidationError:
        return None


async def send_read(arguments: Sequence[str], deadline: float, call_seconds: float) -> CliResult:
    """Send one free read-only call, and send it again after a short pause while it is lost on the way.

    A call is lost when it fails in transport, or when the CLI answers with a failure it marks retryable, such as a
    dropped connection to Dreamina. A read changes nothing, so it is safe to repeat. The first call always goes out.
    Once the deadline passes, the last answer or transport failure stands.

    Args:
        arguments: The read-only CLI call.
        deadline: The monotonic time after which a lost call is not sent again.
        call_seconds: The longest one call may take.

    Returns:
        The first answer that was not lost, a still-running wait among them, or the last answer once the deadline
        passed.

    Raises:
        DreaminaError: When the call fails for a cause other than transport, or in transport once the deadline passed.

    """
    while True:
        try:
            result = await send_command(arguments, max(min(deadline - time.monotonic(), call_seconds), 1.0))
        except DreaminaError as error:
            if error.code is not ErrorCode.TRANSPORT or time.monotonic() >= deadline:
                raise
        else:
            failure = result.reply.error
            is_lost = failure is not None and failure.retryable and result.exit_code != EXIT_CODES['INCOMPLETE']
            if not is_lost or time.monotonic() >= deadline:
                return result
        await asyncio.sleep(WAIT_REREAD_SECONDS)


async def wait_for_operation(
    submit_id: str, project_id: str, deadline: float, progress: Progress | None
) -> OperationReply | None:
    """Wait for a generation to end, one short wait after another; None once the deadline passed.

    Exit 20 is the normal answer while the generation runs, except with the code of a submission Dreamina keeps no
    record of, which raises SubmissionAbsentError. A wait lost on the way is sent again as `send_read` says, so a
    dropped connection does not give up a billed generation. After an unreadable reply, the loop pauses before it
    reads again, so a broken CLI does not spin.

    Args:
        submit_id: The submission to wait for.
        project_id: The canvas that holds the generation.
        deadline: The monotonic time at which the loop stops.
        progress: The callback that reports the running step after each wait, or None.

    Returns:
        The reply of the wait that saw the generation end, or None.

    Raises:
        build_failure: When a wait ends with a failure reply that is not lost on the way. A failure of the call itself
            comes from `send_read`.

    """
    arguments = ('operation', 'wait', submit_id, '--project-id', project_id, '--timeout', WAIT_SLICE)
    while deadline - time.monotonic() > 0:
        result = await send_read(arguments, deadline, CALL_SECONDS['WAIT'])
        if _is_running(result):
            if progress is not None:
                await progress(PROGRESS_STEPS['RUNNING'])
            continue
        if result.exit_code != EXIT_CODES['OK']:
            raise build_failure(result, CLI_FAILED)
        reply = _parse_terminal(result)
        if reply is not None:
            return reply
        await asyncio.sleep(WAIT_REREAD_SECONDS)
    return None


async def validate_lost_run(submit_id: str, project_id: str) -> NoReturn:
    """Ask once, read-only, whether Dreamina knows a run with a lost reply, and stop with what it says.

    The node never sends the run call again. This function keeps no record either way, because the status names no
    canvas node.

    Args:
        submit_id: The submit ID of the run call whose reply was lost.
        project_id: The canvas the run call named.

    Raises:
        DreaminaError: Always, to say whether Dreamina knows the run or the outcome is uncertain.

    """
    arguments = ('operation', 'status', submit_id, '--project-id', project_id)
    try:
        result = await send_command(arguments, CALL_SECONDS['READ'])
        reply = parse_reply(result.reply.payload, OperationReply) if result.exit_code == EXIT_CODES['OK'] else None
    except DreaminaError:
        raise DreaminaError(ErrorCode.UNCERTAIN, RUN_UNCERTAIN.format(**DREAMINA_URLS)) from None
    failure = result.reply.error
    is_absent = failure is not None and failure.code == SUBMISSION_ABSENT
    is_known = reply is not None or (result.exit_code == EXIT_CODES['INCOMPLETE'] and not is_absent)
    raise DreaminaError(ErrorCode.UNCERTAIN, (RUN_UNRECORDED if is_known else RUN_UNCERTAIN).format(**DREAMINA_URLS))


__all__ = ['send_read', 'validate_lost_run', 'wait_for_operation']
