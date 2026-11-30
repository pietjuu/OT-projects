"""
services.py

Businesslogica-laag tussen de Django-views/API en de PLC (plc/plc_server.py).
De API-laag praat nooit rechtstreeks met OPC UA - alles loopt hierdoor.

Hoe het werkt (en welke OPC UA-diensten je in Wireshark zal zien):
- PlcLink houdt één OPC UA-sessie open in een achtergrondthread en
  herverbindt automatisch als de PLC wegvalt.
- Waarden: een *subscription* met MonitoredItems op alle STATUS_NODES. De PLC
  stuurt zelf een PublishResponse als iets verandert; de laatste waarden
  staan in een cache waaruit get_status() leest.
- Events: dezelfde subscription heeft een event-MonitoredItem op het
  Server-object. Toestandswijzigingen, alarmen, knopdrukken... komen binnen
  als events en worden bijgehouden voor het gebeurtenissenlog.
- Handbediening: Write-service op de Setpoint/Command/Settings-nodes.
- Batch starten/stoppen en noodstop resetten: Call-service (OPC UA-methods).

Draai Django met één enkel proces/worker (bv. `python manage.py runserver`),
anders opent elke worker een eigen verbinding en geschiedenis.
"""

import logging
import threading
import time
from collections import deque

from asyncua import ua
from asyncua.sync import Client
from django.conf import settings

from . import history

logger = logging.getLogger("process")

NAMESPACE_URI = "urn:ot-lab:tank-plc"

# Sleutel in de HMI-status -> NodeId-identifier op de PLC
STATUS_NODES = {
    "niveau": "Tank01.Level",
    "toevoer_setpoint": "Tank01.InletValve.Setpoint",
    "toevoer_positie": "Tank01.InletValve.Position",
    "afvoer_setpoint": "Tank01.OutletValve.Setpoint",
    "afvoer_positie": "Tank01.OutletValve.Position",
    "pomp_commando": "Tank01.Pump.Command",
    "pomp_aan": "Tank01.Pump.Running",
    "menger_commando": "Tank01.Mixer.Command",
    "menger_aan": "Tank01.Mixer.Running",
    "alarm_hoog": "Tank01.Alarms.HighLevel",
    "alarm_laag": "Tank01.Alarms.LowLevel",
    "noodstop": "Tank01.Alarms.EmergencyStop",
    "toevoer_geblokkeerd": "Tank01.Interlocks.InletBlocked",
    "pomp_geblokkeerd": "Tank01.Interlocks.PumpBlocked",
    "vul_niveau": "Tank01.Settings.FillLevel",
    "leeg_niveau": "Tank01.Settings.DrainLevel",
    "meng_tijd": "Tank01.Settings.MixTime",
    "alarm_hoog_grens": "Tank01.Settings.HighAlarm",
    "alarm_laag_grens": "Tank01.Settings.LowAlarm",
    "toestand": "Batch.State",
    "stap_tijd": "Batch.StepTime",
    "batch_doel": "Batch.Target",
    "batch_klaar": "Batch.Completed",
    "batch_totaal": "Batch.TotalCompleted",
    "hardware": "PLC.HardwareMode",
    "scan_teller": "PLC.ScanCount",
    "knop_ingedrukt": "PLC.Button.Pressed",
    "knop_teller": "PLC.Button.PressCount",
    "lamp_aan": "PLC.StatusLight.On",
    "lamp_patroon": "PLC.StatusLight.Pattern",
}

# Waarden die de HMI mag schrijven (enkel in MANUAL, behalve instellingen)
VALVES = {"toevoer": "toevoer_setpoint", "afvoer": "afvoer_setpoint"}
SETTINGS = ("vul_niveau", "leeg_niveau", "meng_tijd", "alarm_hoog_grens", "alarm_laag_grens")

RECONNECT_DELAY = 3.0      # s wachten na een mislukte verbinding
SAMPLE_INTERVAL = 1.0      # s tussen geschiedenis-samples (en verbindingscheck)
PUBLISH_INTERVAL_MS = 200  # hoe vaak de PLC wijzigingen doorstuurt
MAX_EVENTS = 100


class PlcUnavailable(Exception):
    """De PLC is niet bereikbaar."""


class Interlocked(Exception):
    """Commando geweigerd (noodstop, automatisch bedrijf, of door de PLC)."""


class _SubscriptionHandler:
    def __init__(self, link):
        self._link = link

    def datachange_notification(self, node, val, data):
        self._link._on_change(node.nodeid, val)

    def event_notification(self, event):
        self._link._on_event(event)

    def status_change_notification(self, status):
        logger.warning("Subscription-status gewijzigd: %s", status)


class PlcLink:
    def __init__(self, endpoint: str):
        self.endpoint = endpoint
        self._lock = threading.Lock()
        self._client = None
        self._ns = None
        self._nodes = {}     # sleutel -> node
        self._keys = {}      # NodeId -> sleutel
        self._values = {}    # sleutel -> laatste waarde
        self._events = deque(maxlen=MAX_EVENTS)
        self._connected_at = 0.0
        self._missing_reported = False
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
            elif not self._missing_reported and time.monotonic() - self._connected_at > 3:
                # Verbonden, maar niet alle nodes leveren een waarde: meestal
                # draait er een andere versie van plc_server.py op de PLC.
                self._missing_reported = True
                with self._lock:
                    missing = [STATUS_NODES[k] for k in STATUS_NODES if k not in self._values]
                logger.error("Verbonden met %s, maar deze nodes ontbreken op de PLC: %s "
                             "(draait de PLC dezelfde versie als de HMI? git pull op de Pi)",
                             self.endpoint, ", ".join(missing))
            time.sleep(SAMPLE_INTERVAL)

    def _connect(self):
        client = Client(self.endpoint, timeout=4)
        with self._lock:
            self._client = client
        client.connect()
        ns = client.get_namespace_index(NAMESPACE_URI)
        nodes = {key: client.get_node(ua.NodeId(ident, ns)) for key, ident in STATUS_NODES.items()}
        with self._lock:
            self._ns = ns
            self._nodes = nodes
            self._keys = {node.nodeid: key for key, node in nodes.items()}
            self._values = {}
            self._connected_at = time.monotonic()
            self._missing_reported = False
        # Bij het abonneren stuurt de server meteen de huidige waarden door
        subscription = client.create_subscription(PUBLISH_INTERVAL_MS, _SubscriptionHandler(self))
        subscription.subscribe_data_change(list(nodes.values()))
        subscription.subscribe_events()  # Server-object, BaseEventType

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

    def _on_event(self, event):
        message = getattr(event, "Message", None)
        tijd = getattr(event, "Time", None)
        with self._lock:
            self._events.append({
                "tijdstip": tijd.timestamp() if tijd else time.time(),
                "ernst": getattr(event, "Severity", 0),
                "bron": getattr(event, "SourceName", "") or "",
                "bericht": message.Text if message is not None else "",
            })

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

    def events(self) -> list:
        with self._lock:
            return list(self._events)

    def _node(self, key):
        with self._lock:
            node = self._nodes.get(key)
        if node is None:
            raise PlcUnavailable(self.endpoint)
        return node

    def write(self, key: str, value, vtype: ua.VariantType):
        node = self._node(key)
        try:
            node.write_value(ua.Variant(value, vtype))
        except Exception as exc:
            raise PlcUnavailable(str(exc)) from exc

    def call(self, object_path: str, method: str, *args):
        """Een OPC UA-method aanroepen, bv. call("Batch", "Start", Variant(3, Int32))."""
        with self._lock:
            client, ns = self._client, self._ns
        if client is None or ns is None:
            raise PlcUnavailable(self.endpoint)
        try:
            parent = client.get_node(ua.NodeId(object_path, ns))
            return parent.call_method(ua.NodeId(f"{object_path}.{method}", ns), *args)
        except ua.UaStatusCodeError as exc:
            # De PLC weigerde (bv. BadInvalidState); de reden komt als event binnen
            raise Interlocked(f"{type(exc).__name__} - reden: zie gebeurtenissen") from exc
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


def _require_manual():
    toestand = _require_status()["toestand"]
    if toestand == "EMERGENCY_STOP":
        raise Interlocked("noodstop actief")
    if toestand != "MANUAL":
        raise Interlocked("automatisch bedrijf actief - stop eerst de batchcyclus")


def set_valve(klep: str, hoek: float) -> dict:
    _require_manual()
    hoek = max(0.0, min(180.0, float(hoek)))
    get_link().write(VALVES[klep], hoek, ua.VariantType.Double)
    logger.info("Setpoint %sklep naar PLC: %.1f graden", klep, hoek)
    return _require_status()


def set_pump(aan: bool) -> dict:
    _require_manual()
    get_link().write("pomp_commando", aan, ua.VariantType.Boolean)
    logger.info("Pompcommando naar PLC: %s", "AAN" if aan else "UIT")
    return _require_status()


def set_mixer(aan: bool) -> dict:
    _require_manual()
    get_link().write("menger_commando", aan, ua.VariantType.Boolean)
    logger.info("Mengercommando naar PLC: %s", "AAN" if aan else "UIT")
    return _require_status()


def set_settings(waarden: dict) -> dict:
    """Instellingen schrijven. De PLC valideert ze zelf en zet ongeldige
    waarden terug (met een event dat uitlegt waarom)."""
    _require_status()
    for key, value in waarden.items():
        get_link().write(key, float(value), ua.VariantType.Double)
    logger.info("Instellingen naar PLC: %s", waarden)
    return _require_status()


def start_batch(aantal: int) -> str:
    _require_status()
    result = get_link().call("Batch", "Start", ua.Variant(int(aantal), ua.VariantType.Int32))
    logger.info("Batch.Start(%d) -> %s", aantal, result)
    return result


def stop_batch() -> str:
    _require_status()
    result = get_link().call("Batch", "Stop")
    logger.info("Batch.Stop() -> %s", result)
    return result


def reset_estop() -> str:
    _require_status()
    result = get_link().call("PLC", "ResetEmergencyStop")
    logger.info("PLC.ResetEmergencyStop() -> %s", result)
    return result


def get_events() -> list:
    return get_link().events()


def get_history() -> list:
    return history.get_history()
