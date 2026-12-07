"""Resolve previously unseen senders after ingress commits, once per active chat."""

from collections import OrderedDict
import logging
import threading
import time


class SenderNames:
    def __init__(self, store, routes):
        self.store = store
        self.routes = routes
        self.lock = threading.Lock()
        self.pending = {}
        self.misses = OrderedDict()
        self.failed_until = {}
        self.known = set()
        if routes:
            with store.connection() as db:
                self.known.update(tuple(row) for row in db.execute(
                    "SELECT project, identity, chat_id, id FROM sender_names"
                ))

    def observe(self, project, identity, chat, sender):
        lookup = self.routes.get((identity, chat))
        if lookup is None or not isinstance(sender, str) or not sender.strip():
            return
        scope = (project, identity, chat)
        key = (*scope, sender)
        now = time.monotonic()
        with self.lock:
            if key in self.known or self.misses.get(key, 0) > now or self.failed_until.get(scope, 0) > now:
                return
            if scope in self.pending:
                self.pending[scope].add(sender)
                return
            self.pending[scope] = {sender}
            try:
                threading.Thread(target=self._resolve, args=(scope, lookup), daemon=True).start()
            except RuntimeError:
                del self.pending[scope]
                raise

    def _resolve(self, scope, lookup):
        try:
            roster = lookup()
            while True:
                with self.lock:
                    waiting = self.pending[scope].copy()
                found = {sender: roster[sender] for sender in waiting if sender in roster}
                if found:
                    self.store.save_sender_names(*scope, found)
                with self.lock:
                    self.known.update((*scope, sender) for sender in found)
                    for sender in waiting - found.keys():
                        key = (*scope, sender)
                        self.misses[key] = time.monotonic() + 60
                        self.misses.move_to_end(key)
                    while len(self.misses) > 2048:
                        self.misses.popitem(last=False)
                    self.pending[scope].difference_update(waiting)
                    if not self.pending[scope]:
                        del self.pending[scope]
                        return
        except Exception as exc:
            # A later event may retry after the cooldown. An idle service makes no calls.
            logging.warning("Sender name lookup failed (%s)", type(exc).__name__)
            with self.lock:
                self.failed_until[scope] = time.monotonic() + 60
                self.pending.pop(scope, None)
