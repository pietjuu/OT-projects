"""
services.py

Businesslogica-laag tussen de Django-views/API en de hardware (OTSimulation).
De API-laag praat nooit rechtstreeks met Proces - alles loopt hierdoor.

OTSimulation.py definieert enkel de kale Proces-klasse (geen singleton).
Omdat GPIO/I2C maar door één Python-object tegelijk aangestuurd mogen
worden, zit de singleton-logica hier: get_process() zorgt dat er ooit maar
één Proces-instantie bestaat, ongeacht hoe vaak dit geïmporteerd wordt.

BELANGRIJK: draai Django daarom altijd met één enkel proces/worker
(bv. `python manage.py runserver`, of in productie `--workers 1`).
"""

import logging
import threading
import time

from . import history
from .OTSimulation import Proces

logger = logging.getLogger("process")

# --- Singleton ---
_instance = None
_instance_lock = threading.Lock()


def get_process() -> Proces:
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = Proces()
            logger.info("Proces-instantie aangemaakt (singleton)")
    return _instance


def _verrijk(status: dict) -> dict:
    """Vult de status aan met velden die OTSimulation zelf niet meelevert,
    maar die het dashboard nodig heeft (tijdstip voor de grafiek/klok,
    hardware voor de statusbadge)."""
    status = dict(status)
    status.setdefault("hardware", True)
    status["tijdstip"] = time.time()
    return status


def get_status() -> dict:
    proces = get_process()
    status = _verrijk(proces.get_status())
    history.add_sample(status)
    return status


def set_valve(hoek) -> dict:
    hoek = max(0.0, min(180.0, float(hoek)))
    proces = get_process()
    proces.set_klep_hoek(hoek)
    logger.info("Klep gezet op %.1f graden", hoek)
    return _verrijk(proces.get_status())


def set_pump(aan) -> dict:
    proces = get_process()
    proces.set_pomp(bool(aan))
    logger.info("Pomp gezet op %s", "AAN" if aan else "UIT")
    return _verrijk(proces.get_status())


def get_history() -> list:
    return history.get_history()