"""VK transport entry point. Mock mode never performs network operations."""

import logging
import random
import signal
from threading import Event, Thread

from database import connect
from vk.adapter import VKAdapter
from vk.client import MockVKClient, RealVKClient
from vk.config import VKConfig
from vk.exceptions import TemporaryVKError


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    config = VKConfig.from_env()
    if config.mode == "mock":
        VKAdapter(lambda: connect(config.db_path), MockVKClient(), config)
        logging.info("VK adapter initialized in mock mode; network is disabled")
        return

    client = RealVKClient(config.token or "", config.api_version)
    adapter = VKAdapter(lambda: connect(config.db_path), client, config)
    stopping = Event()

    def stop(*_args) -> None:
        stopping.set()
        adapter.handoff_notifier.ready.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    notifier = Thread(target=adapter.handoff_notifier.run, args=(stopping,), daemon=True)
    notifier.start()
    try:
        logging.info("VK Group Long Poll started")
        failures = 0
        while not stopping.is_set():
            try:
                for event in client.long_poll_events(config.group_id or 0, stopping=stopping):
                    if stopping.is_set():
                        break
                    adapter.handle_event(event)
                    failures = 0
            except TemporaryVKError:
                failures += 1
                delay = min(30.0, 0.5 * (2 ** min(failures - 1, 6))) + random.uniform(0, 0.25)
                logging.exception("VK Long Poll temporary failure; restart=%s delay=%.2f", failures, delay)
                stopping.wait(delay)
    finally:
        stop()
        notifier.join(timeout=1)


if __name__ == "__main__":
    main()
