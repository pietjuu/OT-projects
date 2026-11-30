"""
OTSimulation.py - de "veldlaag"

Alles wat fysiek aan de Raspberry Pi hangt, plus een gesimuleerd tankniveau
(er zit geen echte tank of niveausensor aan).

Deze laag is bewust "dom": ze voert uit wat ze krijgt en meldt terug wat ze
ziet. Alle intelligentie (interlocks, noodstop, batchsequentie, lamppatroon)
zit in de PLC-logica (plc_logic.py) - net zoals in een echte installatie:
sensoren en actuatoren in het veld, de logica in de PLC.

Hardware
--------
    PCA9685 kanaal 0   servo  toevoerklep   (0 = dicht, 180 = open)
    PCA9685 kanaal 1   servo  afvoerklep    (0 = dicht, 180 = open)
    PCA9685 kanaal 2   servo  menger        (zwaait heen en weer als hij draait)
    PCA9685 kanaal 3   servo  niveaumeter   (wijzer: 0 graden = leeg, 180 = vol)
    GPIO 15            relais pomp
    GPIO 26            lamp   statuslamp
    GPIO 16            knop   drukknop (pull-down: HIGH = ingedrukt)

Wat de "echte" wereld doet, wordt hier gesimuleerd:
    - kleppen bewegen niet ogenblikkelijk maar met VALVE_SPEED graden/s
      (daardoor zie je in OPC UA het verschil tussen Setpoint en Position)
    - het niveau stijgt via de toevoerklep en daalt via de afvoerklep
      (traag op zwaartekracht, snel als de pomp draait)
"""

import os
import threading
import time

# Echte Pi-bibliotheken, of nep-hardware als die er niet zijn (bv. op een
# Windows-pc) of als PLC_SIMULATION=1 gezet is.
if os.environ.get("PLC_SIMULATION") == "1":
    from fake_hardware import GPIO, ServoKit
    HARDWARE = False
else:
    try:
        import RPi.GPIO as GPIO
        from adafruit_servokit import ServoKit
        HARDWARE = True
    except Exception:  # ImportError, RuntimeError ("not running on a Pi"), ...
        from fake_hardware import GPIO, ServoKit
        HARDWARE = False

# ---------- Hardware-instellingen ----------
SERVO_INLET = 0
SERVO_OUTLET = 1
SERVO_MIXER = 2
SERVO_GAUGE = 3

RELAY_PIN = 15
RELAY_ACTIVE_LOW = False   # False = relais AAN bij GPIO.HIGH (zoals testRelais.py)
LIGHT_PIN = 26
BUTTON_PIN = 16

GAUGE_INVERT = False       # True als de wijzer van je meter de andere kant op moet

# ---------- Simulatie-instellingen ----------
TICK = 0.05                # s tussen twee updates van de veldlaag
VALVE_SPEED = 90.0         # graden per seconde
MIXER_MIN, MIXER_MAX = 40.0, 140.0
MIXER_HALF_PERIOD = 0.6    # s per zwaai van de menger
LEVEL_START = 20.0         # % bij opstarten
INLET_FLOW = 4.0           # %/s bij volledig open toevoerklep
GRAVITY_FLOW = 1.0         # %/s bij volledig open afvoerklep, pomp uit
PUMP_FLOW = 4.0            # %/s bij volledig open afvoerklep, pomp aan


def _approach(current: float, target: float, max_step: float) -> float:
    if abs(target - current) <= max_step:
        return target
    return current + max_step if target > current else current - max_step


class Proces:
    """Veldlaag: stuurt de actuatoren en leest de knop. Draait een eigen
    achtergrondthread voor de servobewegingen en de niveausimulatie."""

    def __init__(self):
        GPIO.setwarnings(False)
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(LIGHT_PIN, GPIO.OUT, initial=GPIO.LOW)
        GPIO.setup(BUTTON_PIN, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)
        GPIO.setup(RELAY_PIN, GPIO.OUT, initial=self._relay_level(False))

        self.kit = ServoKit(channels=16)

        self._lock = threading.Lock()
        # Gewenste toestand (gezet door de PLC)
        self._inlet_target = 0.0
        self._outlet_target = 0.0
        self._pump = False
        self._mixer = False
        self._light = False
        # Werkelijke toestand
        self._inlet_pos = 0.0
        self._outlet_pos = 0.0
        self._mixer_angle = 90.0
        self._level = LEVEL_START
        self._button = False

        # Startpositie
        self._servo(SERVO_INLET, 0.0)
        self._servo(SERVO_OUTLET, 0.0)
        self._servo(SERVO_MIXER, 90.0)
        self._last_gauge = None
        self._update_gauge()

        self._running = True
        self._thread = threading.Thread(target=self._loop, name="veldlaag", daemon=True)
        self._thread.start()

    # ---------- Uitgangen (aangestuurd door de PLC) ----------
    def set_inlet(self, angle: float):
        with self._lock:
            self._inlet_target = max(0.0, min(180.0, float(angle)))

    def set_outlet(self, angle: float):
        with self._lock:
            self._outlet_target = max(0.0, min(180.0, float(angle)))

    def set_pump(self, on: bool):
        with self._lock:
            if on != self._pump:
                self._pump = on
                GPIO.output(RELAY_PIN, self._relay_level(on))

    def set_mixer(self, on: bool):
        with self._lock:
            self._mixer = on

    def set_light(self, on: bool):
        with self._lock:
            if on != self._light:
                self._light = on
                GPIO.output(LIGHT_PIN, GPIO.HIGH if on else GPIO.LOW)

    # ---------- Ingangen / terugmeldingen ----------
    def get_status(self) -> dict:
        with self._lock:
            return {
                "inlet_pos": round(self._inlet_pos, 1),
                "outlet_pos": round(self._outlet_pos, 1),
                "pump": self._pump,
                "mixer": self._mixer,
                "level": round(self._level, 2),
                "button": self._button,
                "light": self._light,
            }

    # ---------- Intern ----------
    @staticmethod
    def _relay_level(on: bool):
        return GPIO.LOW if (on == RELAY_ACTIVE_LOW) else GPIO.HIGH

    def _servo(self, channel: int, angle):
        self.kit.servo[channel].angle = angle

    def _update_gauge(self):
        angle = round(self._level * 1.8)
        if GAUGE_INVERT:
            angle = 180 - angle
        if angle != self._last_gauge:   # enkel schrijven als de wijzer moet bewegen
            self._last_gauge = angle
            self._servo(SERVO_GAUGE, angle)

    def _loop(self):
        previous = time.monotonic()
        mixer_flip = previous
        mixer_up = True
        while self._running:
            time.sleep(TICK)
            now = time.monotonic()
            dt = now - previous
            previous = now
            step = VALVE_SPEED * dt

            with self._lock:
                self._button = GPIO.input(BUTTON_PIN) == GPIO.HIGH

                # Kleppen bewegen richting hun doel
                new_inlet = _approach(self._inlet_pos, self._inlet_target, step)
                if new_inlet != self._inlet_pos:
                    self._inlet_pos = new_inlet
                    self._servo(SERVO_INLET, new_inlet)
                new_outlet = _approach(self._outlet_pos, self._outlet_target, step)
                if new_outlet != self._outlet_pos:
                    self._outlet_pos = new_outlet
                    self._servo(SERVO_OUTLET, new_outlet)

                # Menger: heen en weer zwaaien zolang hij aan staat
                if self._mixer:
                    if now - mixer_flip >= MIXER_HALF_PERIOD:
                        mixer_flip = now
                        mixer_up = not mixer_up
                        self._mixer_angle = MIXER_MAX if mixer_up else MIXER_MIN
                        self._servo(SERVO_MIXER, self._mixer_angle)
                elif self._mixer_angle != 90.0:
                    self._mixer_angle = 90.0
                    self._servo(SERVO_MIXER, 90.0)

                # Niveausimulatie
                inflow = INLET_FLOW * self._inlet_pos / 180.0
                outflow = (PUMP_FLOW if self._pump else GRAVITY_FLOW) * self._outlet_pos / 180.0
                self._level = max(0.0, min(100.0, self._level + (inflow - outflow) * dt))
                self._update_gauge()

    def stop(self):
        """Alles naar de veilige staat en de hardware vrijgeven.

        Mag meerdere keren aangeroepen worden (bv. door de finally én de
        atexit-vangnet). Elke stap staat apart in een try, zodat één fout
        (of een tweede Ctrl+C) niet verhindert dat de servo's losgelaten worden.
        """
        if getattr(self, "_stopped", False):
            return
        self._stopped = True
        self._running = False
        self._thread.join(timeout=1)

        def safely(action):
            try:
                action()
            except BaseException as exc:  # ook KeyboardInterrupt: verder opruimen
                print(f"Opruimen: {exc!r}")

        safely(lambda: self.set_pump(False))
        safely(lambda: self.set_light(False))
        for channel, angle in ((SERVO_INLET, 0), (SERVO_OUTLET, 0), (SERVO_MIXER, 90)):
            safely(lambda c=channel, a=angle: self._servo(c, a))
        safely(lambda: time.sleep(0.5))  # servo's de tijd geven om hun positie te bereiken
        release_servos(self.kit)
        safely(GPIO.cleanup)
        print("Hardware vrijgegeven: pomp uit, lamp uit, servo's losgelaten.")


def release_servos(kit=None):
    """Alle 16 PCA9685-kanalen uitschakelen: de servo's krijgen geen signaal
    meer en worden slap. Zonder dit blijft het bord de laatste positie sturen,
    ook nadat het programma gestopt is."""
    kit = kit or ServoKit(channels=16)
    for channel in range(16):
        try:
            kit.servo[channel].angle = None
        except BaseException as exc:
            print(f"Kanaal {channel} loslaten mislukt: {exc!r}")


# --- Snelle hardwaretest: python OTSimulation.py ---
if __name__ == "__main__":
    p = Proces()
    print(f"Veldlaag gestart ({'hardware' if HARDWARE else 'simulatie'}). Ctrl+C om te stoppen.")
    try:
        print("Toevoerklep open, menger aan, lamp aan...")
        p.set_inlet(180)
        p.set_mixer(True)
        p.set_light(True)
        for _ in range(5):
            time.sleep(1)
            print(p.get_status())
        print("Toevoer dicht, afvoer open, pomp aan, menger uit...")
        p.set_inlet(0)
        p.set_mixer(False)
        p.set_outlet(180)
        p.set_pump(True)
        while True:
            time.sleep(1)
            print(p.get_status(), "(druk op de knop: 'button' moet True worden)")
    except KeyboardInterrupt:
        pass
    finally:
        p.stop()
        print("Veldlaag netjes afgesloten.")
