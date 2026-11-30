"""
plc_server.py - de "PLC" met OPC UA-server

Draait op de Raspberry Pi: leest de veldlaag (OTSimulation.Proces), voert het
PLC-programma uit (plc_logic.PlcLogic) en stelt alles beschikbaar via OPC UA
aan de HMI (Django) en andere clients (UaExpert, Wireshark, eigen scripts).

Starten:
    python plc_server.py          # op de Pi (echte hardware)
    python plc_server.py --sim    # overal, met nep-hardware

Adresruimte  (namespace "urn:ot-lab:tank-plc", string-NodeIds = het pad)
-------------------------------------------------------------------------
Objects/
  Tank01/
    Level                     Double   R   tankniveau in %   [EU + EURange, gehistoriseerd]
    InletValve/Setpoint       Double   RW  gewenste hoek toevoerklep (0-180)
    InletValve/Position       Double   R   werkelijke hoek (beweegt traag!)
    OutletValve/Setpoint      Double   RW
    OutletValve/Position      Double   R
    Pump/Command              Boolean  RW  gewenste pompstand
    Pump/Running              Boolean  R   werkelijke pompstand (relais)
    Mixer/Command             Boolean  RW
    Mixer/Running             Boolean  R
    Alarms/HighLevel          Boolean  R
    Alarms/LowLevel           Boolean  R
    Alarms/EmergencyStop      Boolean  R
    Interlocks/InletBlocked   Boolean  R   overvulbeveiliging actief
    Interlocks/PumpBlocked    Boolean  R   pomp mag niet draaien (afvoer dicht / tank leeg)
    Settings/FillLevel        Double   RW  (wordt gevalideerd door de PLC)
    Settings/DrainLevel       Double   RW
    Settings/MixTime          Double   RW
    Settings/HighAlarm        Double   RW
    Settings/LowAlarm         Double   RW
  Batch/
    State                     String   R   MANUAL / FILLING / MIXING / DRAINING / EMERGENCY_STOP
    StepTime                  Double   R   seconden in de huidige toestand
    Target                    Int32    R   aantal gevraagde batches (0 = onbeperkt)
    Completed                 UInt32   R   batches klaar in deze run
    TotalCompleted            UInt32   R   batches klaar sinds opstarten
    Start(Batches: Int32) -> Message: String     METHOD
    Stop() -> Message: String                    METHOD
  PLC/
    HardwareMode              Boolean  R   True = echte Pi-hardware
    ScanCount                 UInt32   R   telt elke scancyclus (zie subscriptions in actie)
    Uptime                    Double   R   s sinds opstarten
    Button/Pressed            Boolean  R   live toestand van de drukknop
    Button/PressCount         UInt32   R
    StatusLight/On            Boolean  R   live toestand van de lamp
    StatusLight/Pattern       String   R   OFF / ON / SLOW_BLINK / FAST_BLINK
    ResetEmergencyStop() -> Message: String      METHOD
    Simulation/ButtonPressed  Boolean  RW  (enkel met --sim) "druk" op de knop

Events: elke toestandswijziging, alarm, interlock, knopdruk en geweigerde
instelling wordt ook als OPC UA-event (BaseEventType) uitgezonden vanaf het
Server-object. In UaExpert: Document > Add > Event View, sleep "Server" erin.

Leerpunten:
  * Commando vs. terugmelding: schrijf Pump/Command = True terwijl de
    afvoerklep dicht is -> Running blijft False en PumpBlocked wordt True.
  * Setpoint vs. Position: Position volgt het Setpoint met 90 graden/s.
  * Methods: Batch/Start met een argument, foutcodes (BadInvalidState) als
    de PLC het commando weigert.
  * In AUTO "wint" de PLC: wat je in Setpoint/Command schrijft, wordt in de
    volgende scancyclus overschreven door de sequentie.
  * History: Tank01/Level is gehistoriseerd -> UaExpert "History Trend View".
  * Security staat bewust op None, zodat je alles in Wireshark kan lezen.
"""

import argparse
import asyncio
import atexit
import logging
import math
import os
import signal
import time
from datetime import timedelta

from asyncua import Server, ua

from plc_logic import Commands, PlcError, PlcLogic, Settings, EMERGENCY_STOP

NAMESPACE_URI = "urn:ot-lab:tank-plc"
DEFAULT_ENDPOINT = "opc.tcp://0.0.0.0:4840/ot-lab/plc/"
SCAN_INTERVAL = 0.1  # seconden
HISTORY_PERIOD = timedelta(minutes=30)

logger = logging.getLogger("plc")

DOUBLE = ua.VariantType.Double
BOOLEAN = ua.VariantType.Boolean
STRING = ua.VariantType.String
INT32 = ua.VariantType.Int32
UINT32 = ua.VariantType.UInt32

# Eenheden volgens UNECE (zoals OPC UA ze voorschrijft)
UNIT_URI = "http://www.opcfoundation.org/UA/units/un/cefact"


def _unece_id(code: str) -> int:
    unit_id = 0
    for char in code:
        unit_id = (unit_id << 8) | ord(char)
    return unit_id


UNITS = {
    "%": ("P1", "percent"),
    "°": ("DD", "degree"),
    "s": ("SEC", "second"),
}


class AddressSpace:
    def __init__(self, server: Server, idx: int):
        self.server = server
        self.idx = idx
        self.nodes = {}

    async def obj(self, parent, path, name):
        return await parent.add_object(ua.NodeId(path, self.idx), ua.QualifiedName(name, self.idx))

    async def var(self, key, parent, path, value, vtype, description,
                  writable=False, unit=None, eu_range=None):
        name = path.rsplit(".", 1)[-1]
        node = await parent.add_variable(
            ua.NodeId(path, self.idx), ua.QualifiedName(name, self.idx), ua.Variant(value, vtype)
        )
        await node.write_attribute(
            ua.AttributeIds.Description,
            ua.DataValue(ua.Variant(ua.LocalizedText(description), ua.VariantType.LocalizedText)),
        )
        if writable:
            await node.set_writable()
        if unit:
            code, unit_desc = UNITS[unit]
            eu = ua.EUInformation(
                NamespaceUri=UNIT_URI, UnitId=_unece_id(code),
                DisplayName=ua.LocalizedText(unit), Description=ua.LocalizedText(unit_desc),
            )
            await node.add_property(ua.NodeId(path + ".EngineeringUnits", self.idx),
                                    ua.QualifiedName("EngineeringUnits", 0),
                                    ua.Variant(eu, ua.VariantType.ExtensionObject))
        if eu_range:
            await node.add_property(ua.NodeId(path + ".EURange", self.idx),
                                    ua.QualifiedName("EURange", 0),
                                    ua.Variant(ua.Range(Low=eu_range[0], High=eu_range[1]),
                                               ua.VariantType.ExtensionObject))
        self.nodes[key] = node
        return node


def _argument(name, vtype, description):
    arg = ua.Argument()
    arg.Name = name
    arg.DataType = ua.NodeId(vtype.value)  # VariantType-nummer == ObjectId van het datatype
    arg.ValueRank = -1
    arg.Description = ua.LocalizedText(description)
    return arg


def _method(logic_call):
    """Zet een PlcLogic-methode om in een OPC UA-method. Een PlcError wordt
    de statuscode BadInvalidState en een WARNING-event met de reden."""

    def handler(parent, *variants):
        try:
            message = logic_call(*(v.Value for v in variants))
        except PlcError as exc:
            logic.reject(f"{logic_call.__name__} geweigerd: {exc}")
            return ua.StatusCode(ua.StatusCodes.BadInvalidState)
        return [ua.Variant(message, ua.VariantType.String)]

    logic = logic_call.__self__
    return handler


async def build_address_space(server: Server, idx: int, logic: PlcLogic, simulation: bool):
    a = AddressSpace(server, idx)
    s = logic.settings
    objects = server.nodes.objects

    tank = await a.obj(objects, "Tank01", "Tank01")
    await a.var("level", tank, "Tank01.Level", 0.0, DOUBLE, "Tankniveau", unit="%", eu_range=(0, 100))

    for key, name, desc in (("inlet", "InletValve", "toevoerklep"), ("outlet", "OutletValve", "afvoerklep")):
        valve = await a.obj(tank, f"Tank01.{name}", name)
        await a.var(f"{key}_sp", valve, f"Tank01.{name}.Setpoint", 0.0, DOUBLE,
                    f"Gewenste hoek {desc} (0 = dicht, 180 = open)", writable=True,
                    unit="°", eu_range=(0, 180))
        await a.var(f"{key}_pos", valve, f"Tank01.{name}.Position", 0.0, DOUBLE,
                    f"Werkelijke hoek {desc}", unit="°", eu_range=(0, 180))

    for key, name, desc in (("pump", "Pump", "pomp"), ("mixer", "Mixer", "menger")):
        obj = await a.obj(tank, f"Tank01.{name}", name)
        await a.var(f"{key}_cmd", obj, f"Tank01.{name}.Command", False, BOOLEAN,
                    f"Gewenste stand {desc}", writable=True)
        await a.var(f"{key}_run", obj, f"Tank01.{name}.Running", False, BOOLEAN,
                    f"Werkelijke stand {desc}")

    alarms = await a.obj(tank, "Tank01.Alarms", "Alarms")
    await a.var("alarm_high", alarms, "Tank01.Alarms.HighLevel", False, BOOLEAN, "Niveau >= HighAlarm")
    await a.var("alarm_low", alarms, "Tank01.Alarms.LowLevel", False, BOOLEAN, "Niveau <= LowAlarm")
    await a.var("estop", alarms, "Tank01.Alarms.EmergencyStop", False, BOOLEAN, "Noodstop vergrendeld")

    interlocks = await a.obj(tank, "Tank01.Interlocks", "Interlocks")
    await a.var("inlet_blocked", interlocks, "Tank01.Interlocks.InletBlocked", False, BOOLEAN,
                "Overvulbeveiliging: toevoer geforceerd dicht")
    await a.var("pump_blocked", interlocks, "Tank01.Interlocks.PumpBlocked", False, BOOLEAN,
                "Pomp geblokkeerd: afvoerklep te weinig open of tank leeg")

    settings = await a.obj(tank, "Tank01.Settings", "Settings")
    for key, name, value, unit, desc in (
        ("fill_level", "FillLevel", s.fill_level, "%", "AUTO: vullen tot dit niveau"),
        ("drain_level", "DrainLevel", s.drain_level, "%", "AUTO: leegpompen tot dit niveau"),
        ("mix_time", "MixTime", s.mix_time, "s", "AUTO: zo lang mengen"),
        ("high_alarm", "HighAlarm", s.high_alarm, "%", "Alarmgrens hoog niveau"),
        ("low_alarm", "LowAlarm", s.low_alarm, "%", "Alarmgrens laag niveau"),
    ):
        await a.var(f"set_{key}", settings, f"Tank01.Settings.{name}", value, DOUBLE, desc,
                    writable=True, unit=unit)

    batch = await a.obj(objects, "Batch", "Batch")
    await a.var("state", batch, "Batch.State", logic.state, STRING, "Bedrijfstoestand")
    await a.var("step_time", batch, "Batch.StepTime", 0.0, DOUBLE, "Tijd in huidige toestand", unit="s")
    await a.var("target", batch, "Batch.Target", 0, INT32, "Gevraagd aantal batches (0 = onbeperkt)")
    await a.var("completed", batch, "Batch.Completed", 0, UINT32, "Batches klaar in deze run")
    await a.var("total", batch, "Batch.TotalCompleted", 0, UINT32, "Batches klaar sinds opstarten")
    await batch.add_method(
        ua.NodeId("Batch.Start", idx), ua.QualifiedName("Start", idx), _method(logic.start),
        [_argument("Batches", INT32, "Aantal batches, 0 = onbeperkt")],
        [_argument("Message", STRING, "Resultaat")],
    )
    await batch.add_method(
        ua.NodeId("Batch.Stop", idx), ua.QualifiedName("Stop", idx), _method(logic.stop),
        [], [_argument("Message", STRING, "Resultaat")],
    )

    plc = await a.obj(objects, "PLC", "PLC")
    await a.var("hardware", plc, "PLC.HardwareMode", not simulation, BOOLEAN,
                "True = echte Raspberry Pi-hardware, False = simulatie")
    await a.var("scan_count", plc, "PLC.ScanCount", 0, UINT32, "Aantal uitgevoerde scancycli")
    await a.var("uptime", plc, "PLC.Uptime", 0.0, DOUBLE, "Tijd sinds opstarten", unit="s")
    button = await a.obj(plc, "PLC.Button", "Button")
    await a.var("button", button, "PLC.Button.Pressed", False, BOOLEAN, "Drukknop nu ingedrukt")
    await a.var("button_count", button, "PLC.Button.PressCount", 0, UINT32, "Aantal keer ingedrukt")
    light = await a.obj(plc, "PLC.StatusLight", "StatusLight")
    await a.var("light", light, "PLC.StatusLight.On", False, BOOLEAN, "Lamp brandt nu")
    await a.var("light_pattern", light, "PLC.StatusLight.Pattern", "OFF", STRING,
                "OFF / ON / SLOW_BLINK / FAST_BLINK")
    await plc.add_method(
        ua.NodeId("PLC.ResetEmergencyStop", idx), ua.QualifiedName("ResetEmergencyStop", idx),
        _method(logic.reset_emergency_stop), [], [_argument("Message", STRING, "Resultaat")],
    )

    if simulation:
        sim = await a.obj(plc, "PLC.Simulation", "Simulation")
        await a.var("sim_button", sim, "PLC.Simulation.ButtonPressed", False, BOOLEAN,
                    "Simuleert de drukknop (True = ingedrukt; 2 s vasthouden = noodstop)",
                    writable=True)

    await server.historize_node_data_change(a.nodes["level"], period=HISTORY_PERIOD, count=0)
    return a.nodes


class Writer:
    """Schrijft enkel naar de adresruimte als een waarde echt veranderd is,
    zodat subscriptions niet bij elke scan een melding krijgen."""

    def __init__(self, nodes):
        self.nodes = nodes
        self.last = {}

    async def __call__(self, key, value, vtype, force=False):
        if not force and self.last.get(key) == value:
            return
        self.last[key] = value
        await self.nodes[key].write_value(ua.Variant(value, vtype))


async def read_number(node, fallback):
    value = await node.read_value()
    try:
        value = float(value)
    except (TypeError, ValueError):
        return fallback
    return value if math.isfinite(value) else fallback


async def scan_loop(proces, logic: PlcLogic, nodes: dict, simulation: bool, hw, events):
    write = Writer(nodes)
    started = time.monotonic()
    scan_count = 0

    while True:
        await asyncio.sleep(SCAN_INTERVAL)
        now = time.monotonic()
        scan_count += 1

        # 1. Ingangen lezen: veld + wat clients in de adresruimte schreven
        if simulation:
            pressed = await nodes["sim_button"].read_value()
            hw.GPIO.set_input(hw.BUTTON_PIN, hw.GPIO.HIGH if pressed else hw.GPIO.LOW)
        field = proces.get_status()

        client_cmd = Commands(
            inlet=await read_number(nodes["inlet_sp"], logic.cmd.inlet),
            outlet=await read_number(nodes["outlet_sp"], logic.cmd.outlet),
            pump=bool(await nodes["pump_cmd"].read_value()),
            mixer=bool(await nodes["mixer_cmd"].read_value()),
        )
        current = logic.settings
        wanted = Settings(**{
            key: await read_number(nodes[f"set_{key}"], getattr(current, key))
            for key in ("fill_level", "drain_level", "mix_time", "high_alarm", "low_alarm")
        })
        if not logic.apply_settings(wanted):
            for key in ("fill_level", "drain_level", "mix_time", "high_alarm", "low_alarm"):
                await write(f"set_{key}", getattr(current, key), DOUBLE, force=True)

        # 2. Het PLC-programma
        out = logic.scan(now, field, client_cmd)

        # 3. Uitgangen naar het veld
        proces.set_inlet(out.inlet)
        proces.set_outlet(out.outlet)
        proces.set_pump(out.pump)
        proces.set_mixer(out.mixer)
        proces.set_light(out.light)

        # 4. Adresruimte bijwerken. Commando's die de PLC aanpaste (clamping,
        #    AUTO-sequentie, noodstop) worden teruggeschreven.
        if out.commands != client_cmd:
            await write("inlet_sp", out.commands.inlet, DOUBLE, force=True)
            await write("outlet_sp", out.commands.outlet, DOUBLE, force=True)
            await write("pump_cmd", out.commands.pump, BOOLEAN, force=True)
            await write("mixer_cmd", out.commands.mixer, BOOLEAN, force=True)

        field = proces.get_status()
        await write("level", round(field["level"], 1), DOUBLE)
        await write("inlet_pos", field["inlet_pos"], DOUBLE)
        await write("outlet_pos", field["outlet_pos"], DOUBLE)
        await write("pump_run", field["pump"], BOOLEAN)
        await write("mixer_run", field["mixer"], BOOLEAN)
        await write("alarm_high", out.alarm_high, BOOLEAN)
        await write("alarm_low", out.alarm_low, BOOLEAN)
        await write("estop", logic.state == EMERGENCY_STOP, BOOLEAN)
        await write("inlet_blocked", out.inlet_blocked, BOOLEAN)
        await write("pump_blocked", out.pump_blocked, BOOLEAN)
        await write("state", logic.state, STRING)
        await write("step_time", round(logic.step_time, 1), DOUBLE)
        await write("target", logic.batch_target, INT32)
        await write("completed", logic.batches_done, UINT32)
        await write("total", logic.batches_total, UINT32)
        await write("scan_count", scan_count, UINT32)
        await write("uptime", round(now - started, 1), DOUBLE)
        await write("button", logic.button_pressed, BOOLEAN)
        await write("button_count", logic.button_count, UINT32)
        await write("light", out.light, BOOLEAN)
        await write("light_pattern", out.light_pattern, STRING)

        # 5. Events uitzenden
        for event in out.events:
            logger.info("[%s] %s", event.source, event.message)
            events.event.Severity = event.severity
            events.event.SourceName = event.source
            await events.trigger(message=event.message)


async def main(endpoint: str):
    import OTSimulation as hw  # pas na argparse importeren (zie --sim)

    simulation = not hw.HARDWARE
    proces = hw.Proces()
    # Vangnet: ook als er onderweg iets misgaat (of een tweede Ctrl+C de
    # finally hieronder onderbreekt), ruimt Python bij het afsluiten op.
    atexit.register(proces.stop)

    # Afsluiten van de terminal (SIGHUP) of `kill` (SIGTERM) netjes
    # behandelen, net als Ctrl+C. (Niet beschikbaar op Windows.)
    main_task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGHUP", None)):
        if sig is not None:
            try:
                loop.add_signal_handler(sig, main_task.cancel)
            except NotImplementedError:
                pass

    server = Server()
    try:
        logic = PlcLogic()
        await server.init()
        server.set_endpoint(endpoint)
        server.set_server_name("OT Lab Tank PLC")
        server.set_security_policy([ua.SecurityPolicyType.NoSecurity])

        idx = await server.register_namespace(NAMESPACE_URI)
        nodes = await build_address_space(server, idx, logic, simulation)
        events = await server.get_event_generator()

        await server.start()
        logger.info("PLC draait op %s (%s, namespace %d = %s)",
                    endpoint, "simulatie" if simulation else "hardware", idx, NAMESPACE_URI)
        await scan_loop(proces, logic, nodes, simulation, hw, events)
    finally:
        # Eerst de hardware veilig zetten - dat mag niet wachten op het
        # afsluiten van de OPC UA-server (dat kan even duren met clients).
        logger.info("PLC stopt: uitgangen naar veilige staat...")
        proces.stop()
        try:
            await asyncio.wait_for(server.stop(), timeout=5)
        except BaseException as exc:
            logger.warning("OPC UA-server niet netjes gestopt: %r", exc)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OT Lab tank-PLC (OPC UA-server)")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="OPC UA endpoint-URL")
    parser.add_argument("--sim", action="store_true", help="nep-hardware gebruiken (geen Pi nodig)")
    args = parser.parse_args()

    if args.sim:
        os.environ["PLC_SIMULATION"] = "1"

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("asyncua").setLevel(logging.WARNING)

    try:
        asyncio.run(main(args.endpoint))
    except KeyboardInterrupt:
        pass
