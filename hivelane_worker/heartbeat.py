"""Host-only lease renewal for a verified incoming-work webhook."""

import sys
import threading
import time
from contextlib import contextmanager

INTERVAL = 60


class WorkerHeartbeat:
    def __init__(self, client, url, key):
        self.client = client
        self.headers = {"X-Hivelane-Worker-URL": url, "X-Hivelane-Worker-Key": key}
        self.ready = threading.Event()

    def observe(self, status):
        # Older Platforms and non-webhook connections need no background calls.
        if (
            status.get("worker_heartbeat_available") is True
            and status.get("agent_id") == self.client.agent_id
            and status.get("communication_ready") is True
            and (status.get("delivery") or {}).get("mode") != "events"
        ):
            self.ready.set()
        else:
            self.ready.clear()

    def renew(self):
        if self.ready.is_set():
            try:
                result = self.client.call(
                    "worker_heartbeat",
                    {"sent_at": int(time.time())},
                    private_headers=self.headers,
                )
                if not isinstance(result, dict) or result.get("accepted") is not True:
                    raise RuntimeError("Lease not renewed")
                interval = result.get("interval_seconds")
                if type(interval) is int and 1 <= interval <= INTERVAL:
                    return interval
            except (OSError, RuntimeError, KeyError, ValueError):
                # Never print the transport exception, headers or webhook URL.
                print("Worker heartbeat failed. Check the connection.", file=sys.stderr)
        return INTERVAL

    @contextmanager
    def listening(self, serving, *, verify_after_wake=False):
        """Never hold up a webhook or a reply on an unavailable MCP connection."""
        stopped = threading.Event()
        wake = threading.Event()

        def run():
            if verify_after_wake:
                # The first linked reply can race the recorded HTTP response.
                # Check setup only after a local wake, never the inbox.
                wake.wait()
                for delay in (0, 1, 5, 30, 60):
                    if stopped.wait(delay) or not serving():
                        return
                    try:
                        status = self.client.call("worker_request_status")
                    except (OSError, RuntimeError, KeyError, ValueError):
                        continue
                    if status.get("communication_ready"):
                        self.observe(status)
                        break
            while not stopped.is_set():
                self.ready.wait()
                if stopped.is_set() or not serving():
                    return
                if stopped.wait(self.renew()):
                    return

        thread = threading.Thread(target=run, name="worker-heartbeat", daemon=True)
        thread.start()
        try:
            yield wake.set
        finally:
            stopped.set()
            wake.set()
            self.ready.set()  # Release the wait for first verification.
            thread.join(timeout=1)
            self.ready.clear()
