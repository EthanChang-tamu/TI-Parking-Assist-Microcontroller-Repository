#!/usr/bin/env python3
"""
Deep GPIO diagnostic for ultrasonic sensors.
Tests each pin individually to find exactly what's broken.
Run on Pi:  python3 sensor_debug.py
"""

import time
import sys

try:
    import RPi.GPIO as GPIO
except ImportError:
    print("ERROR: Run this on the Raspberry Pi.")
    sys.exit(1)

SENSORS = {
    "s1 (rearLeft)":    {"TRIG": 23, "ECHO": 24},
    "s2 (centerLeft)":  {"TRIG": 17, "ECHO": 27},
    "s3 (centerRight)": {"TRIG": 5,  "ECHO": 6},
    "s4 (rearRight)":   {"TRIG": 16, "ECHO": 20},
}


def test_echo_pin_state(echo_pin):
    """Check if the ECHO pin reads LOW at rest (expected)."""
    state = GPIO.input(echo_pin)
    return state


def test_trig_and_echo(trig, echo, timeout_s=0.05):
    """
    Sends a trigger pulse and monitors ECHO pin with detailed timing.
    Returns a dict describing exactly what happened.
    """
    # Check echo state before trigger
    echo_before = GPIO.input(echo)

    # Send trigger pulse
    GPIO.output(trig, True)
    time.sleep(0.00001)
    GPIO.output(trig, False)

    start = time.time()

    # Phase 1: wait for ECHO to go HIGH
    echo_went_high = False
    while time.time() - start < timeout_s:
        if GPIO.input(echo) == 1:
            echo_went_high = True
            high_time = time.time() - start
            break

    if not echo_went_high:
        return {
            "echo_before": echo_before,
            "echo_went_high": False,
            "issue": "ECHO never went HIGH after trigger",
        }

    # Phase 2: wait for ECHO to go LOW
    echo_went_low = False
    while time.time() - start < timeout_s:
        if GPIO.input(echo) == 0:
            echo_went_low = True
            low_time = time.time() - start
            break

    if not echo_went_low:
        return {
            "echo_before": echo_before,
            "echo_went_high": True,
            "high_after_ms": round(high_time * 1000, 2),
            "echo_went_low": False,
            "issue": "ECHO stuck HIGH (never came back LOW)",
        }

    pulse_ms = round((low_time - high_time) * 1000, 2)
    distance_cm = round((low_time - high_time) * 17150, 1)

    return {
        "echo_before": echo_before,
        "echo_went_high": True,
        "high_after_ms": round(high_time * 1000, 2),
        "echo_went_low": True,
        "pulse_ms": pulse_ms,
        "distance_cm": distance_cm,
        "issue": None,
    }


def main():
    GPIO.setmode(GPIO.BCM)
    GPIO.setwarnings(False)

    # Setup all pins
    for name, pins in SENSORS.items():
        GPIO.setup(pins["TRIG"], GPIO.OUT)
        GPIO.setup(pins["ECHO"], GPIO.IN)
        GPIO.output(pins["TRIG"], False)
    time.sleep(0.5)

    print("=" * 60)
    print("DEEP GPIO DIAGNOSTIC")
    print("=" * 60)

    for name, pins in SENSORS.items():
        trig = pins["TRIG"]
        echo = pins["ECHO"]
        print(f"\n--- {name} ---")
        print(f"    TRIG=GPIO{trig}, ECHO=GPIO{echo}")

        # Test 1: ECHO pin resting state
        rest_state = test_echo_pin_state(echo)
        print(f"    ECHO resting state: {'HIGH (BAD!)' if rest_state else 'LOW (good)'}")

        if rest_state == 1:
            print("    → ECHO is stuck HIGH. Possible causes:")
            print("      - ECHO wire is shorted to VCC/5V")
            print("      - ECHO wire is connected to wrong pin")
            print("      - Sensor is faulty")
            print()
            continue

        # Test 2: Trigger and monitor echo (3 attempts)
        print("    Testing 3 trigger pulses:")
        for i in range(3):
            result = test_trig_and_echo(trig, echo)
            if result["issue"]:
                print(f"      Attempt {i+1}: FAIL — {result['issue']}")
            else:
                print(f"      Attempt {i+1}: OK — {result['distance_cm']} cm "
                      f"(pulse={result['pulse_ms']}ms, "
                      f"echo HIGH after {result['high_after_ms']}ms)")
            time.sleep(0.1)

        # Summary for this sensor
        if result["issue"]:
            print(f"    VERDICT: BROKEN")
            if not result.get("echo_went_high", False):
                print("    → Trigger pulse sent but ECHO never responded.")
                print("    → Either TRIG signal not reaching sensor,")
                print("      or sensor not powered, or wrong ECHO pin.")
            elif not result.get("echo_went_low", False):
                print("    → ECHO went HIGH but never came back LOW.")
                print("    → Sensor may be defective or ECHO wiring issue.")
        else:
            print(f"    VERDICT: WORKING")

    # Test 3: Check if any GPIO pins are shared/conflicting
    print("\n" + "=" * 60)
    print("GPIO PIN CONFLICT CHECK")
    print("=" * 60)
    all_pins = []
    for name, pins in SENSORS.items():
        all_pins.extend([pins["TRIG"], pins["ECHO"]])
    if len(all_pins) != len(set(all_pins)):
        print("WARNING: Duplicate GPIO pins detected!")
    else:
        print("No pin conflicts (all unique).")

    # Check for common I2C/SPI conflicts
    conflicts = {
        2: "I2C SDA", 3: "I2C SCL",
        7: "SPI CE1", 8: "SPI CE0", 9: "SPI MISO",
        10: "SPI MOSI", 11: "SPI SCLK",
    }
    for pin in all_pins:
        if pin in conflicts:
            print(f"WARNING: GPIO{pin} is also used for {conflicts[pin]}")

    GPIO.cleanup()
    print("\n" + "=" * 60)
    print("DONE")
    print("=" * 60)


if __name__ == "__main__":
    main()
