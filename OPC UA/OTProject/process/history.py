"""
history.py

Houdt een rolling buffer bij van recente procesmetingen (in het geheugen,
niet in de database - dit hoeft niet persistent te zijn), voor gebruik in
de live-grafiek op het dashboard.
"""

import threading
from collections import deque

MAX_SAMPLES = 600  # bij 1 sample/seconde ~10 minuten geschiedenis

_history = deque(maxlen=MAX_SAMPLES)
_lock = threading.Lock()


def add_sample(status: dict):
    with _lock:
        _history.append(status)


def get_history() -> list:
    with _lock:
        return list(_history)


def clear():
    with _lock:
        _history.clear()