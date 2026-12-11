"""Снимок гнёзд: GUI публикует после каждой перерисовки, панель читает."""

import copy
import threading

_lock = threading.Lock()
_states = []


def publish(states):
    global _states
    with _lock:
        _states = copy.deepcopy(list(states))


def snapshot():
    with _lock:
        return copy.deepcopy(_states)
