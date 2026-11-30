"""
plc_logic.py - het "PLC-programma"

Pure logica, zonder OPC UA en zonder hardware: elke scancyclus krijgt de
logica de veldtoestand (niveau, klepposities, knop) en de commando's die
clients in de OPC UA-adresruimte geschreven hebben, en beslist wat de
actuatoren moeten doen.

Bedrijfstoestanden (Batch/State)
--------------------------------
    MANUAL          operator bedient kleppen/pomp/menger zelf via OPC UA
    FILLING         automatisch: toevoerklep open tot FillLevel bereikt is
    MIXING          automatisch: alles dicht, menger draait MixTime seconden
    DRAINING        automatisch: afvoerklep open + pomp tot DrainLevel
    EMERGENCY_STOP  alles veilig, enkel ResetEmergencyStop() haalt je eruit

Drukknop
--------
    kort drukken          start (in MANUAL) of stopt (in AUTO) de batchcyclus
    2 s ingedrukt houden  noodstop (vergrendeld tot reset via OPC UA)

Statuslamp
----------
    uit         MANUAL, geen alarm
    continu     batchcyclus actief
    traag knip  niveau-alarm (hoog/laag)
    snel knip   noodstop

Interlocks (gelden altijd, ook in AUTO)
---------------------------------------
    InletBlocked  niveau >= 95 %: toevoer geforceerd dicht (vrij onder 90 %)
    PumpBlocked   afvoerklep < 30 graden of tank leeg: pomp draait niet,
                  ook al staat Command op True (droogloop/"deadhead")
"""

from dataclasses import dataclass, field, asdict

MANUAL = "MANUAL"
FILLING = "FILLING"
MIXING = "MIXING"
DRAINING = "DRAINING"
EMERGENCY_STOP = "EMERGENCY_STOP"
AUTO_STATES = (FILLING, MIXING, DRAINING)

LONG_PRESS = 2.0          # s ingedrukt houden voor noodstop
HIGH_HIGH_ON = 95.0       # % overvulbeveiliging aan
HIGH_HIGH_OFF = 90.0      # % overvulbeveiliging weer vrij
PUMP_MIN_OUTLET = 30.0    # graden: minimale afvoerklepopening om te pompen
DRY_RUN_LEVEL = 1.0       # % tank "leeg" voor de pomp

# Ernst (Severity) van OPC UA-events: 1 (laag) - 1000 (hoog)
INFO, WARNING, ALARM = 200, 500, 800


class PlcError(Exception):
    """Commando geweigerd (wordt een OPC UA-statuscode Bad...)."""


@dataclass
class Commands:
    """Wat clients schrijven (MANUAL) of de sequentie beslist (AUTO)."""
    inlet: float = 0.0
    outlet: float = 0.0
    pump: bool = False
    mixer: bool = False


@dataclass
class Settings:
    fill_level: float = 75.0
    drain_level: float = 15.0
    mix_time: float = 10.0
    high_alarm: float = 85.0
    low_alarm: float = 10.0

    def problem(self):
        """Geeft een foutmelding terug als de combinatie ongeldig is."""
        if not 0 <= self.mix_time <= 600:
            return "MixTime moet tussen 0 en 600 s liggen"
        if not 0 <= self.low_alarm < self.drain_level < self.fill_level < self.high_alarm <= 100:
            return "verwacht 0 <= LowAlarm < DrainLevel < FillLevel < HighAlarm <= 100"
        if self.fill_level >= HIGH_HIGH_OFF:
            return f"FillLevel moet onder de overvulbeveiliging ({HIGH_HIGH_OFF:.0f} %) liggen"
        return None


@dataclass
class Event:
    severity: int
    source: str
    message: str


@dataclass
class Outputs:
    """Resultaat van één scancyclus."""
    commands: Commands                 # terug te schrijven in de adresruimte
    inlet: float                       # naar de veldlaag
    outlet: float
    pump: bool
    mixer: bool
    light: bool
    light_pattern: str
    alarm_high: bool
    alarm_low: bool
    inlet_blocked: bool
    pump_blocked: bool
    events: list = field(default_factory=list)


class PlcLogic:
    def __init__(self):
        self.state = MANUAL
        self.settings = Settings()
        self.cmd = Commands()
        self.batch_target = 0          # 0 = blijven herhalen tot Stop
        self.batches_done = 0          # in de huidige run
        self.batches_total = 0         # sinds opstarten
        self.step_started = 0.0
        self.now = 0.0

        self.button_pressed = False
        self.button_count = 0
        self._press_started = 0.0
        self._long_press_handled = False

        self.alarm_high = False
        self.alarm_low = False
        self._high_high = False
        self._events = []

    # ---------- Hulpjes ----------
    def _event(self, severity, source, message):
        self._events.append(Event(severity, source, message))

    def _goto(self, state):
        if state != self.state:
            self._event(INFO if state != EMERGENCY_STOP else ALARM, "Batch",
                        f"Toestand {self.state} -> {state}")
            self.state = state
            self.step_started = self.now

    def _safe_commands(self):
        self.cmd = Commands()

    @property
    def step_time(self) -> float:
        return max(0.0, self.now - self.step_started)

    # ---------- Commando's van buitenaf (OPC UA-methods, drukknop) ----------
    def start(self, batches: int) -> str:
        if self.state == EMERGENCY_STOP:
            raise PlcError("noodstop actief, eerst ResetEmergencyStop")
        if self.state in AUTO_STATES:
            raise PlcError("batchcyclus draait al")
        if batches < 0:
            raise PlcError("aantal batches moet >= 0 zijn (0 = onbeperkt)")
        self.batch_target = batches
        self.batches_done = 0
        self._safe_commands()
        self._goto(FILLING)
        wat = "onbeperkt" if batches == 0 else f"{batches} batch(es)"
        self._event(INFO, "Batch", f"Batchcyclus gestart ({wat})")
        return f"gestart: {wat}"

    def stop(self) -> str:
        if self.state not in AUTO_STATES:
            raise PlcError("er draait geen batchcyclus")
        self._safe_commands()
        self._goto(MANUAL)
        self._event(INFO, "Batch", f"Batchcyclus gestopt na {self.batches_done} batch(es)")
        return "gestopt"

    def reset_emergency_stop(self) -> str:
        if self.state != EMERGENCY_STOP:
            raise PlcError("er is geen noodstop actief")
        if self.button_pressed:
            raise PlcError("laat eerst de knop los")
        self._goto(MANUAL)
        self._event(WARNING, "PLC", "Noodstop gereset")
        return "noodstop gereset, toestand MANUAL"

    def reject(self, message: str):
        """Een geweigerd commando melden (als event)."""
        self._event(WARNING, "PLC", message)

    def _emergency_stop(self, reason):
        self._safe_commands()
        if self.state != EMERGENCY_STOP:
            self._goto(EMERGENCY_STOP)
            self._event(ALARM, "PLC", f"NOODSTOP: {reason}")

    def apply_settings(self, new: Settings) -> bool:
        """Nieuwe instellingen valideren. False = geweigerd (oude blijven)."""
        if new == self.settings:
            return True
        problem = new.problem()
        if problem:
            self._event(WARNING, "Settings", f"Instelling geweigerd: {problem}")
            return False
        changed = [k for k, v in asdict(new).items() if getattr(self.settings, k) != v]
        self.settings = new
        self._event(INFO, "Settings", "Gewijzigd: " + ", ".join(
            f"{k}={getattr(new, k):g}" for k in changed))
        return True

    # ---------- De scancyclus ----------
    def scan(self, now: float, field_status: dict, client_cmd: Commands) -> Outputs:
        self.now = now
        level = field_status["level"]

        self._handle_button(now, field_status["button"])

        # Alarmen (met events op flanken)
        high = level >= self.settings.high_alarm
        low = level <= self.settings.low_alarm
        if high != self.alarm_high:
            self._event(ALARM if high else INFO, "Tank01",
                        f"Niveau hoog {'ALARM' if high else 'hersteld'} ({level:.1f} %)")
        if low != self.alarm_low:
            self._event(ALARM if low else INFO, "Tank01",
                        f"Niveau laag {'ALARM' if low else 'hersteld'} ({level:.1f} %)")
        self.alarm_high, self.alarm_low = high, low

        # Bedrijfstoestand -> commando's
        if self.state == MANUAL:
            self.cmd = Commands(
                inlet=max(0.0, min(180.0, client_cmd.inlet)),
                outlet=max(0.0, min(180.0, client_cmd.outlet)),
                pump=client_cmd.pump,
                mixer=client_cmd.mixer,
            )
        elif self.state in AUTO_STATES:
            self._sequence(level)
        else:  # EMERGENCY_STOP
            self._safe_commands()

        # Interlocks: bepalen wat er écht naar het veld gaat
        if level >= HIGH_HIGH_ON and not self._high_high:
            self._high_high = True
            self._event(ALARM, "Tank01", f"Overvulbeveiliging: toevoer geforceerd dicht ({level:.1f} %)")
        elif level <= HIGH_HIGH_OFF and self._high_high:
            self._high_high = False
            self._event(INFO, "Tank01", "Overvulbeveiliging vrijgegeven")
        inlet_blocked = self._high_high
        pump_blocked = field_status["outlet_pos"] < PUMP_MIN_OUTLET or level <= DRY_RUN_LEVEL

        pattern = self._light_pattern()
        return Outputs(
            commands=Commands(**asdict(self.cmd)),
            inlet=0.0 if inlet_blocked else self.cmd.inlet,
            outlet=self.cmd.outlet,
            pump=self.cmd.pump and not pump_blocked,
            mixer=self.cmd.mixer,
            light=self._light_on(pattern, now),
            light_pattern=pattern,
            alarm_high=high,
            alarm_low=low,
            inlet_blocked=inlet_blocked,
            pump_blocked=pump_blocked,
            events=self._pop_events(),
        )

    def _pop_events(self):
        events, self._events = self._events, []
        return events

    def _handle_button(self, now, pressed):
        if pressed and not self.button_pressed:            # stijgende flank
            self.button_count += 1
            self._press_started = now
            self._long_press_handled = False
        elif pressed and not self._long_press_handled:     # wordt vastgehouden
            if now - self._press_started >= LONG_PRESS:
                self._long_press_handled = True
                self._emergency_stop("drukknop 2 s ingedrukt")
        elif not pressed and self.button_pressed and not self._long_press_handled:
            # korte druk (dalende flank)
            if self.state == MANUAL:
                self.start(0)
                self._event(INFO, "Button", "Korte druk: batchcyclus gestart")
            elif self.state in AUTO_STATES:
                self.stop()
                self._event(INFO, "Button", "Korte druk: batchcyclus gestopt")
            else:
                self._event(WARNING, "Button",
                            "Korte druk genegeerd: noodstop actief, reset via OPC UA")
        self.button_pressed = pressed

    def _sequence(self, level):
        s = self.settings
        if self.state == FILLING:
            self.cmd = Commands(inlet=180.0)
            if level >= s.fill_level:
                self._goto(MIXING)
        if self.state == MIXING:
            self.cmd = Commands(mixer=True)
            if self.step_time >= s.mix_time:
                self._goto(DRAINING)
        if self.state == DRAINING:
            self.cmd = Commands(outlet=180.0, pump=True)
            if level <= s.drain_level:
                self.batches_done += 1
                self.batches_total += 1
                self._event(INFO, "Batch", f"Batch {self.batches_done} klaar "
                                           f"(totaal {self.batches_total})")
                if self.batch_target and self.batches_done >= self.batch_target:
                    self._safe_commands()
                    self._goto(MANUAL)
                    self._event(INFO, "Batch", "Alle batches klaar")
                else:
                    self._goto(FILLING)
                    self.cmd = Commands(inlet=180.0)

    def _light_pattern(self) -> str:
        if self.state == EMERGENCY_STOP:
            return "FAST_BLINK"
        if self.alarm_high or self.alarm_low or self._high_high:
            return "SLOW_BLINK"
        if self.state in AUTO_STATES:
            return "ON"
        return "OFF"

    @staticmethod
    def _light_on(pattern, now) -> bool:
        if pattern == "ON":
            return True
        if pattern == "SLOW_BLINK":
            return int(now * 2) % 2 == 0     # 1 Hz
        if pattern == "FAST_BLINK":
            return int(now * 5) % 2 == 0     # 2,5 Hz
        return False
