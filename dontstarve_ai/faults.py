"""用于离线演练的受保护清理故障探针。"""

from .control import Guard, Request


def _cleanup_trial(guard: Guard, request: Request, hotkey, journal) -> bool:
    previous_stop = guard.stop_requested
    guard.stop_requested = lambda: previous_stop() or hotkey.poll()
    try:
        sent = guard.execute(request, cleanup_probe=True)
        passed = not sent and guard.lock_reason == "cleanup_probe" and guard.held is None and not guard.report_error
        journal("fault_cleanup", "passed" if passed else "failed", request_id=request.id,
                reason=guard.lock_reason, released=guard.held is None)
        return passed
    finally:
        guard.stop_requested = previous_stop
