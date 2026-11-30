"""
testOTSimulation.py

Test de veldlaag (OTSimulation.Proces) rechtstreeks, zonder PLC-logica en
zonder OPC UA. Handig om op de Pi te controleren of alle hardware reageert:

1. Toevoerklep open + menger aan    -> servo 0 opent, servo 2 zwaait, niveau stijgt
2. Afvoerklep open + pomp aan       -> servo 1 opent, relais klikt, niveau daalt
3. Lamp knippert 3x
4. 10 s lang de knop uitlezen        -> druk een paar keer
5. Terug naar veilige staat

Servo 3 (niveaumeter) volgt de hele tijd het gesimuleerde niveau.
"""

import sys
import time
from pathlib import Path

# OTSimulation.py staat in de map plc/ naast deze map
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plc"))
from OTSimulation import HARDWARE, Proces  # noqa: E402


def show(label, p):
    print(f"--- {label}: {p.get_status()}")


def main():
    p = Proces()
    print(f"Modus: {'hardware' if HARDWARE else 'simulatie (geen Pi gevonden)'}")
    try:
        show("Start", p)

        print("\n>> Toevoerklep open, menger aan (5 s)...")
        p.set_inlet(180)
        p.set_mixer(True)
        time.sleep(5)
        show("Na 5 s vullen", p)

        print("\n>> Toevoer dicht, menger uit, afvoerklep open, pomp aan (5 s)...")
        p.set_inlet(0)
        p.set_mixer(False)
        p.set_outlet(180)
        p.set_pump(True)
        time.sleep(5)
        show("Na 5 s pompen", p)
        p.set_pump(False)
        p.set_outlet(0)

        print("\n>> Lamp knippert 3x...")
        for _ in range(3):
            p.set_light(True)
            time.sleep(0.4)
            p.set_light(False)
            time.sleep(0.4)

        print("\n>> Druk een paar keer op de knop (10 s)...")
        previous = False
        presses = 0
        end = time.time() + 10
        while time.time() < end:
            pressed = p.get_status()["button"]
            if pressed and not previous:
                presses += 1
                print(f"   knop ingedrukt ({presses})")
            previous = pressed
            time.sleep(0.05)
        print(f"   {presses} keer gedrukt")

    finally:
        p.stop()
        print("\nVeilige staat, hardware vrijgegeven.")


if __name__ == "__main__":
    main()
