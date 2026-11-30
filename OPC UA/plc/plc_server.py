"""
plc_server.py

Draait op de Raspberry Pi en speelt de "PLC": het stuurt het proces
(OTSimulation.Proces) aan en stelt het via een OPC UA-server beschikbaar
aan de HMI (Django) en andere clients (UaExpert, Wireshark-experimenten, ...).

Starten:
    python plc_server.py                 # op de Pi (echte hardware)
    python plc_server.py --sim           # overal, met nep-hardware

Adresruimte (namespace "urn:ot-lab:tank-plc", string-NodeIds):

    Objects/
      Tank01/
        Level                    Double   R    tankniveau in %
        Valve/Setpoint           Double   RW   gewenste klephoek (0-180), geschreven door de HMI
        Valve/Position           Double   R    werkelijke klephoek
        Pump/Command             Boolean  RW   gewenste pompstand, geschreven door de HMI
        Pump/Running             Boolean  R    werkelijke pompstand
        Alarms/HighLevel         Boolean  R
        Alarms/LowLevel          Boolean  R
        Alarms/EmergencyStop     Boolean  R
      PLC/
        HardwareMode             Boolean  R    True = echte Pi-hardware
        Simulation/EmergencyStopButton  Boolean RW  (enkel met --sim)

Net als een echte PLC werkt dit met een "scan cycle": elke SCAN_INTERVAL
seconden worden de commando's (Setpoint/Command) gelezen, de interlocks
toegepast, en de terugmeldingen (Position/Running/...) weggeschreven.
Commando en terugmelding zijn bewust aparte nodes: zo zie je in de HMI of
de PLC een commando echt uitgevoerd heeft.

Beveiliging staat bewust op "None" (geen encryptie/authenticatie), zodat
je het verkeer in Wireshark kan bekijken. Dat is een latere leerstap.
"""

import argparse
import asyncio
import logging
import math
import os

from asyncua import Server, ua

NAMESPACE_URI = "urn:ot-lab:tank-plc"
DEFAULT_ENDPOINT = "opc.tcp://0.0.0.0:4840/ot-lab/plc/"
SCAN_INTERVAL = 0.2  # seconden

logger = logging.getLogger("plc")

DOUBLE = ua.VariantType.Double
BOOLEAN = ua.VariantType.Boolean


async def build_address_space(server: Server, idx: int, simulation: bool) -> dict:
    """Maakt de objecten en variabelen aan en geeft ze terug in een dict."""

    async def add_object(parent, path, name):
        return await parent.add_object(ua.NodeId(path, idx), ua.QualifiedName(name, idx))

    async def add_var(parent, path, name, value, vtype, description, writable=False):
        node = await parent.add_variable(
            ua.NodeId(path, idx), ua.QualifiedName(name, idx), ua.Variant(value, vtype)
        )
        await node.write_attribute(
            ua.AttributeIds.Description,
            ua.DataValue(ua.Variant(ua.LocalizedText(description), ua.VariantType.LocalizedText)),
        )
        if writable:
            await node.set_writable()
        return node

    objects = server.nodes.objects
    tank = await add_object(objects, "Tank01", "Tank01")
    valve = await add_object(tank, "Tank01.Valve", "Valve")
    pump = await add_object(tank, "Tank01.Pump", "Pump")
    alarms = await add_object(tank, "Tank01.Alarms", "Alarms")
    plc = await add_object(objects, "PLC", "PLC")

    nodes = {
        "level": await add_var(tank, "Tank01.Level", "Level", 0.0, DOUBLE, "Tankniveau in %"),
        "valve_setpoint": await add_var(valve, "Tank01.Valve.Setpoint", "Setpoint", 0.0, DOUBLE,
                                        "Gewenste klephoek 0-180 graden", writable=True),
        "valve_position": await add_var(valve, "Tank01.Valve.Position", "Position", 0.0, DOUBLE,
                                        "Werkelijke klephoek in graden"),
        "pump_command": await add_var(pump, "Tank01.Pump.Command", "Command", False, BOOLEAN,
                                      "Gewenste pompstand", writable=True),
        "pump_running": await add_var(pump, "Tank01.Pump.Running", "Running", False, BOOLEAN,
                                      "Werkelijke pompstand"),
        "alarm_high": await add_var(alarms, "Tank01.Alarms.HighLevel", "HighLevel", False, BOOLEAN,
                                    "Niveau >= hoog-alarmdrempel"),
        "alarm_low": await add_var(alarms, "Tank01.Alarms.LowLevel", "LowLevel", False, BOOLEAN,
                                   "Niveau <= laag-alarmdrempel"),
        "estop": await add_var(alarms, "Tank01.Alarms.EmergencyStop", "EmergencyStop", False, BOOLEAN,
                               "Fysieke noodstopknop ingedrukt"),
        "hardware": await add_var(plc, "PLC.HardwareMode", "HardwareMode", not simulation, BOOLEAN,
                                  "True = echte Raspberry Pi-hardware, False = simulatie"),
    }

    if simulation:
        sim = await add_object(plc, "PLC.Simulation", "Simulation")
        nodes["sim_estop"] = await add_var(
            sim, "PLC.Simulation.EmergencyStopButton", "EmergencyStopButton", False, BOOLEAN,
            "Simuleert het indrukken van de noodstopknop", writable=True,
        )

    return nodes


async def write(node, value, vtype):
    await node.write_value(ua.Variant(value, vtype))


async def scan_loop(proces, nodes: dict, simulation: bool, hw):
    """De PLC-cyclus: ingangen lezen -> logica -> uitgangen schrijven."""
    while True:
        await asyncio.sleep(SCAN_INTERVAL)

        # Gesimuleerde noodstopknop doorgeven aan de nep-GPIO
        if simulation:
            pressed = await nodes["sim_estop"].read_value()
            hw.GPIO.set_input(hw.BUTTON_PIN, hw.GPIO.HIGH if pressed else hw.GPIO.LOW)

        status = proces.get_status()
        setpoint = await nodes["valve_setpoint"].read_value()
        command = await nodes["pump_command"].read_value()

        if status["noodstop"]:
            # Interlock: commando's terugzetten naar de veilige staat. Na het
            # loslaten van de knop blijft alles uit tot de operator opnieuw start.
            if setpoint != 0.0:
                await write(nodes["valve_setpoint"], 0.0, DOUBLE)
            if command:
                await write(nodes["pump_command"], False, BOOLEAN)
        else:
            # Ongeldige setpoints corrigeren in de adresruimte zelf
            if not math.isfinite(setpoint):
                setpoint = status["klep_hoek"]
                await write(nodes["valve_setpoint"], setpoint, DOUBLE)
            elif not 0.0 <= setpoint <= 180.0:
                setpoint = max(0.0, min(180.0, setpoint))
                await write(nodes["valve_setpoint"], setpoint, DOUBLE)

            if setpoint != status["klep_hoek"]:
                proces.set_klep_hoek(setpoint)
                logger.info("Klep -> %.1f graden", setpoint)
            if command != status["pomp_aan"]:
                proces.set_pomp(command)
                logger.info("Pomp -> %s", "AAN" if command else "UIT")

        # Terugmeldingen naar de adresruimte
        status = proces.get_status()
        await write(nodes["level"], float(status["niveau"]), DOUBLE)
        await write(nodes["valve_position"], float(status["klep_hoek"]), DOUBLE)
        await write(nodes["pump_running"], status["pomp_aan"], BOOLEAN)
        await write(nodes["alarm_high"], status["alarm_hoog"], BOOLEAN)
        await write(nodes["alarm_low"], status["alarm_laag"], BOOLEAN)
        await write(nodes["estop"], status["noodstop"], BOOLEAN)


async def main(endpoint: str):
    import OTSimulation as hw  # pas na argparse importeren (zie --sim)

    simulation = not hw.HARDWARE
    proces = hw.Proces()

    server = Server()
    await server.init()
    server.set_endpoint(endpoint)
    server.set_server_name("OT Lab Tank PLC")
    server.set_security_policy([ua.SecurityPolicyType.NoSecurity])

    idx = await server.register_namespace(NAMESPACE_URI)
    nodes = await build_address_space(server, idx, simulation)

    try:
        async with server:
            logger.info("PLC draait op %s (%s, namespace %d = %s)",
                        endpoint, "simulatie" if simulation else "hardware", idx, NAMESPACE_URI)
            await scan_loop(proces, nodes, simulation, hw)
    finally:
        proces.stop()
        logger.info("Proces gestopt, uitgangen in veilige staat.")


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
