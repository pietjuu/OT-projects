"""
fake_hardware.py

Nep-versies van RPi.GPIO en adafruit_servokit.ServoKit, zodat de PLC ook
zonder Raspberry Pi kan draaien (bv. op je laptop om de HMI te testen).
Ze onthouden enkel de waarden die erin geschreven worden.
"""


class _FakeGPIO:
    BCM = "BCM"
    OUT = "OUT"
    IN = "IN"
    HIGH = 1
    LOW = 0
    PUD_DOWN = "PUD_DOWN"
    PUD_UP = "PUD_UP"

    def __init__(self):
        self._pins = {}

    def setwarnings(self, flag):
        pass

    def setmode(self, mode):
        pass

    def setup(self, pin, mode, initial=None, pull_up_down=None):
        if initial is None:
            initial = self.HIGH if pull_up_down == self.PUD_UP else self.LOW
        self._pins[pin] = initial

    def output(self, pin, value):
        self._pins[pin] = value

    def input(self, pin):
        return self._pins.get(pin, self.LOW)

    def cleanup(self):
        self._pins.clear()

    # Enkel in simulatie: een ingang van "buitenaf" zetten (bv. de noodstopknop)
    def set_input(self, pin, value):
        self._pins[pin] = value


GPIO = _FakeGPIO()


class _FakeServo:
    def __init__(self):
        self.angle = None


class ServoKit:
    def __init__(self, channels=16):
        self.servo = [_FakeServo() for _ in range(channels)]
