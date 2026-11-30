"""
release_servos.py - noodhulp: alle servo's loslaten, pomp en lamp uit.

Gebruik dit als de PLC hard gecrasht is (of met kill -9 gestopt werd) en de
servo's nog op hun laatste positie blijven staan of zoemen:

    python release_servos.py
"""

import RPi.GPIO as GPIO

from OTSimulation import LIGHT_PIN, RELAY_ACTIVE_LOW, RELAY_PIN, release_servos

release_servos()
print("Alle 16 servokanalen losgelaten.")

GPIO.setwarnings(False)
GPIO.setmode(GPIO.BCM)
GPIO.setup(RELAY_PIN, GPIO.OUT, initial=GPIO.HIGH if RELAY_ACTIVE_LOW else GPIO.LOW)
GPIO.setup(LIGHT_PIN, GPIO.OUT, initial=GPIO.LOW)
GPIO.cleanup()
print("Pomp en lamp uit.")
