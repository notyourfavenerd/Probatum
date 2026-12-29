"""Run the durable Probatum worker: python -m probatum.workers.run"""
import logging
import os
import signal
import threading

from probatum.workers.service import worker_from_env


def main() -> None:
    logging.basicConfig(level=os.environ.get("PROBATUM_LOG_LEVEL", "INFO"))
    worker = worker_from_env()
    stop_event = threading.Event()
    def request_stop(_signum, _frame):
        logging.getLogger("probatum.worker").info("shutdown requested; draining current job")
        stop_event.set()
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    logging.getLogger("probatum.worker").info("worker started: %s", worker.worker_id)
    worker.serve(float(os.environ.get("PROBATUM_WORKER_POLL_SECONDS", "1")), stop_event=stop_event)


if __name__ == "__main__":
    main()
