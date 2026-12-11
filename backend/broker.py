"""
Tenant-scoped live event broker.

Dashboards subscribe to ONE tenant's events; a publish for tenant A is never delivered to
a subscriber of tenant B. Each subscriber has a bounded queue: if a dashboard cannot keep
up, its oldest events are dropped instead of blocking the publisher.
"""
import queue
import threading

DEFAULT_TENANT = "default"
QUEUE_SIZE = 200


class EventBroker:
    def __init__(self, queue_size: int = QUEUE_SIZE):
        self._queue_size = queue_size
        self._lock = threading.Lock()
        self._subscribers: dict = {}      # tenant -> set of queues

    def subscribe(self, tenant: str) -> "queue.Queue":
        q: "queue.Queue" = queue.Queue(maxsize=self._queue_size)
        with self._lock:
            self._subscribers.setdefault(tenant, set()).add(q)
        return q

    def unsubscribe(self, tenant: str, q: "queue.Queue"):
        with self._lock:
            queues = self._subscribers.get(tenant)
            if queues:
                queues.discard(q)
                if not queues:
                    del self._subscribers[tenant]

    def publish(self, tenant: str, event: dict) -> int:
        """ Deliver an event to the subscribers of this tenant only. Returns how many received it. """
        with self._lock:
            targets = list(self._subscribers.get(tenant, ()))
        for q in targets:
            while True:
                try:
                    q.put_nowait(event)
                    break
                except queue.Full:
                    try:
                        q.get_nowait()      # drop the oldest event
                    except queue.Empty:
                        pass
        return len(targets)

    def subscriber_count(self, tenant: str) -> int:
        with self._lock:
            return len(self._subscribers.get(tenant, ()))


broker = EventBroker()
