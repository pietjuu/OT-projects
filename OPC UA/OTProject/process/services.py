"""
services.py

Businesslogica-laag tussen de Django-views/API en de PLC.
De HMI draait lokaal en praat via OPC UA met de PLC (Raspberry Pi,
zie plc/plc_server.py). De API-laag praat nooit rechtstreeks met OPC UA -
alles loopt hierdoor.

Hoe het werkt:
- PlcLink houdt één OPC UA-verbinding open in een achtergrondthread en
  herverbindt automatisch als de PLC wegvalt.
- In plaats van te pollen gebruikt het een OPC UA *subscription*: de PLC
  stuurt zelf een melding als een waarde verandert. De laatste waarden
  staan in een cache waaruit get_status() leest.
- Elke seconde wordt een sample aan de geschiedenis toegevoegd, ook als er
  geen browser openstaat.
- Commando's (klep/pomp) worden geschreven naar de Setpoint/Command-nodes;
  de PLC voert ze uit in zijn volgende scancyclus.

Draai Django met één enkel proces/worker (bv. `python manage.py runserver`),
anders opent elke worker een eigen verbinding en geschiedenis.
"""

import logging
import threading
import time

from asyncua import ua
from asyncua.sync import Client
from django.conf import settings

from . import history

logger = logging.getLogger("process")

NAMESPACE_URI = "urn:ot-lab:tank-plc"

# Sleutel in de HMI-status -> NodeId-identifier op de PLC
STATUS_NODES = {
    "niveau": "Tank01.Level",
    "klep_hoek": "Tank01.Valve.Position",
    "klep_setpoint": "Tank01.Valve.Setpoint",
    "pomp_aan": "Tank01.Pump.Running",
    "pomp_commando": "Tank01.Pump.Command",
    "alarm_hoog": "Tank01.Alarms.HighLevel",
    "alarm_laag": "Tank01.Alarms.LowLevel",
    "noodstop": "Tank01.Alarms.EmergencyStop",
    "hardware": "PLC.HardwareMode",
}

RECONNECT_DELAY = 3.0      # s wachten na een mislukte verbinding
SAMPLE_INTERVAL = 1.0      # s tussen geschiedenis-samples (en verbindingscheck)
PUBLISH_INTERVAL_MS = 250  # hoe vaak de PLC wijzigingen doorstuurt


class PlcUnavailable(Exception):
    """De PLC is niet bereikbaar."""


class Interlocked(Exception):
    """Commando geweigerd door een interlock (noodstop actief)."""


class _DataChangeHandler:
    def __init__(self, link):
        self._link = link

    def datachange_notification(self, node, val, data):
        self._link._on_change(node.nodeid, val)

    def status_change_notification(self, status):
        logger.warning("Subscription-status gewijzigd: %s", status)


class PlcLink:
    def __init__(self, endpoint: str):
        self.endpoint = endpoint
        self._lock = threading.Lock()
        self._client = None
        self._nodes = {}     # sleutel -> node
        self._keys = {}      # NodeId -> sleutel
        self._values = {}    # sleutel -> laatste waarde
        self._thread = threading.Thread(target=self._run, name="opcua-link", daemon=True)
        self._thread.start()

    # ---------- Verbinding ----------
    def _run(self):
        while True:
            if self._client is None:
                try:
                    self._connect()
                    logger.info("Verbonden met PLC op %s", self.endpoint)
                except Exception as exc:
                    logger.warning("PLC niet bereikbaar op %s: %s", self.endpoint, exc)
                    self._disconnect()
                    time.sleep(RECONNECT_DELAY)
                    continue

            try:
                # Verbindingscheck: de standaard ServerStatus.State-node lezen
                self._client.get_node(ua.NodeId(ua.ObjectIds.Server_ServerStatus_State)).read_value()
            except Exception as exc:
                logger.warning("Verbinding met PLC verloren: %s", exc)
                self._disconnect()
                continue

            snapshot = self.snapshot()
            if snapshot is not None:
                history.add_sample(snapshot)
            time.sleep(SAMPLE_INTERVAL)

    def _connect(self):
        client = Client(self.endpoint, timeout=4)
        with self._lock:
            self._client = client
        client.connect()
        ns = client.get_namespace_index(NAMESPACE_URI)
        nodes = {key: client.get_node(ua.NodeId(ident, ns)) for key, ident in STATUS_NODES.items()}
        with self._lock:
            self._nodes = nodes
            self._keys = {node.nodeid: key for key, node in nodes.items()}
            self._values = {}
        # Bij het abonneren stuurt de server meteen de huidige waarden door
        subscription = client.create_subscription(PUBLISH_INTERVAL_MS, _DataChangeHandler(self))
        subscription.subscribe_data_change(list(nodes.values()))

    def _disconnect(self):
        with self._lock:
            client = self._client
            self._client = None
            self._nodes = {}
            self._keys = {}
            self._values = {}
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass

    def _on_change(self, nodeid, value):
        with self._lock:
            key = self._keys.get(nodeid)
            if key is not None:
                self._values[key] = value

    # ---------- Publieke API ----------
    def snapshot(self):
        """Laatste waarden, of None als er (nog) geen volledige status is."""
        with self._lock:
            if self._client is None or len(self._values) < len(STATUS_NODES):
                return None
            status = dict(self._values)
        status["tijdstip"] = time.time()
        status["plc"] = self.endpoint
        return status

    def write(self, key: str, value, vtype: ua.VariantType):
        with self._lock:
            node = self._nodes.get(key)
        if node is None:
            raise PlcUnavailable(self.endpoint)
        try:
            node.write_value(ua.Variant(value, vtype))
        except Exception as exc:
            raise PlcUnavailable(str(exc)) from exc


# --- Eén gedeelde verbinding per Django-proces ---
_link = None
_link_lock = threading.Lock()


def get_link() -> PlcLink:
    global _link
    with _link_lock:
        if _link is None:
            _link = PlcLink(settings.OPCUA_ENDPOINT)
    return _link


def plc_endpoint() -> str:
    return settings.OPCUA_ENDPOINT


def get_status():
    """Huidige status, of None als de PLC niet bereikbaar is."""
    return get_link().snapshot()


def _require_status() -> dict:
    status = get_status()
    if status is None:
        raise PlcUnavailable(plc_endpoint())
    return status


def set_valve(hoek: float) -> dict:
    hoek = max(0.0, min(180.0, float(hoek)))
    if _require_status()["noodstop"] and hoek > 0:
        raise Interlocked("noodstop actief")
    get_link().write("klep_setpoint", hoek, ua.VariantType.Double)
    logger.info("Klep-setpoint naar PLC: %.1f graden", hoek)
    return _require_status()


def set_pump(aan: bool) -> dict:
    if _require_status()["noodstop"] and aan:
        raise Interlocked("noodstop actief")
    get_link().write("pomp_commando", aan, ua.VariantType.Boolean)
    logger.info("Pompcommando naar PLC: %s", "AAN" if aan else "UIT")
    return _require_status()


def get_history() -> list:
    return history.get_history()
