"""Run a Celery task's body in-process when the broker cannot accept work.

The API process is a long-lived Cloudflare Container, so a broker outage (or a
hosted-Redis quota being exhausted) should degrade *throughput*, not silently
drop reminder scheduling and delivery. Callers keep using Celery as the normal
path; this helper only takes over after an enqueue failure.
"""

import logging
import threading

logger = logging.getLogger(__name__)


def _run_task(task, args: tuple, kwargs: dict) -> None:
    try:
        # ``task.run`` executes the undecorated task body without touching the
        # broker, unlike task(...) which may still attempt a publish.
        task.run(*args, **kwargs)
    except Exception:
        logger.exception("In-process fallback for %s failed", task.name)


def run_or_enqueue(
    task,
    *args,
    queue: str | None = None,
    background: bool = True,
    **kwargs,
) -> str:
    """Enqueue ``task``; if that fails, run it here.

    Returns ``"queued"`` when the broker accepted the work, ``"ran"`` when the
    task body completed inline, and ``"fallback"`` when it was started on a
    daemon thread so the caller is not blocked.
    """
    try:
        if queue is not None:
            options: dict = {"args": list(args), "queue": queue}
            if kwargs:
                options["kwargs"] = kwargs
            task.apply_async(**options)
        else:
            task.delay(*args, **kwargs)
        return "queued"
    except Exception as exc:
        logger.warning(
            "Broker unavailable for %s, running in-process instead: %s",
            task.name,
            exc,
        )
        if background:
            threading.Thread(
                target=_run_task,
                args=(task, args, kwargs),
                name=f"fallback-{task.name}",
                daemon=True,
            ).start()
            return "fallback"
        _run_task(task, args, kwargs)
        return "ran"
