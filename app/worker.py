import argparse
import signal
import threading

from app.config import settings
from app.observability import configure_error_monitoring, configure_logging
from app.workflows.job_queue import WorkflowJobQueue, run_worker


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Bug Analysis workflow worker")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check PostgreSQL queue connectivity and exit",
    )
    args = parser.parse_args()
    configure_logging()
    configure_error_monitoring(settings)
    if args.check:
        WorkflowJobQueue(settings).healthcheck()
        return

    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    run_worker(settings, stopped)


if __name__ == "__main__":
    main()
