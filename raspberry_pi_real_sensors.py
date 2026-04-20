#!/usr/bin/env python3
"""
TI Parking Assist – Raspberry Pi WebSocket server for REAL ultrasonic sensors.

Uses 4 ultrasonic sensors (s1–s4) and maps them to the iOS SensorData format:
  s1 → rearLeft,  s2 → centerLeft,  s3 → centerRight,  s4 → rearRight
  rearCenter = average of centerLeft and centerRight

Converts cm → meters. Output format: { ts, gear: "R", ultrasonic: {...} }

Requirements:
    pip install websockets
    pip install zeroconf   # optional, for mDNS (ti-parking-assist.local)
    pip install asyncpg    # optional, for PostgreSQL storage

Usage:
    python3 raspberry_pi_real_sensors.py [--host 0.0.0.0] [--port 8080]
    python3 raspberry_pi_real_sensors.py --producer   # sample even with 0 clients

WebSocket: ws://<pi-ip>:8080/sensors
"""

import argparse
import asyncio
import json
import sys
import time
from collections import deque
from datetime import datetime, timezone
from statistics import median
from typing import Dict, Optional, Set, Any

import websockets
from websockets.exceptions import ConnectionClosed

# Optional: GPIO for real sensors (Raspberry Pi only)
try:
    import RPi.GPIO as GPIO
    GPIO_AVAILABLE = True
except ImportError:
    GPIO_AVAILABLE = False

# Optional: PostgreSQL
try:
    import asyncpg
    ASYNCPG_AVAILABLE = True
except ImportError:
    ASYNCPG_AVAILABLE = False

# Optional: mDNS
try:
    from zeroconf import IPVersion, ServiceInfo, Zeroconf
    import socket
    ZEROCONF_AVAILABLE = True
except ImportError:
    ZEROCONF_AVAILABLE = False

WS_PATH = "/sensors"
MDNS_NAME = "ti-parking-assist"
MDNS_SERVICE_TYPE = "_ti-parking-assist._tcp.local."

# BCM pins for 4 sensors – adjust for your wiring
SENSORS = {
    "s1": {"TRIG": 23, "ECHO": 24},  # rearLeft
    "s2": {"TRIG": 17, "ECHO": 27},  # centerLeft
    "s3": {"TRIG": 5, "ECHO": 6},    # centerRight
    "s4": {"TRIG": 16, "ECHO": 20},  # rearRight
}


def gpio_setup() -> None:
    if not GPIO_AVAILABLE:
        return
    GPIO.setmode(GPIO.BCM)
    for pins in SENSORS.values():
        GPIO.setup(pins["TRIG"], GPIO.OUT)
        GPIO.setup(pins["ECHO"], GPIO.IN)
        GPIO.output(pins["TRIG"], False)
    time.sleep(1.0)


def get_distance_cm(trig: int, echo: int, timeout_s: float = 0.02) -> Optional[float]:
    if not GPIO_AVAILABLE:
        return None
    GPIO.output(trig, True)
    time.sleep(0.00001)
    GPIO.output(trig, False)
    start = time.time()
    pulse_start = None
    while GPIO.input(echo) == 0:
        if time.time() - start > timeout_s:
            return None
        pulse_start = time.time()
    pulse_end = None
    while GPIO.input(echo) == 1:
        if time.time() - start > timeout_s:
            return None
        pulse_end = time.time()
    if pulse_start is None or pulse_end is None:
        return None
    pulse_duration = pulse_end - pulse_start
    distance = pulse_duration * 17150  # 34300/2 cm/s; match sensor_test
    return round(distance, 2)


MEDIAN_WINDOW = 3

_sensor_history: Dict[str, deque] = {name: deque(maxlen=MEDIAN_WINDOW) for name in SENSORS}


def _filtered_reading(name: str, raw_cm: Optional[float]) -> Optional[float]:
    """Median-of-3 filter: kills single-sample noise while reacting in 2 readings."""
    history = _sensor_history[name]

    if raw_cm is None or raw_cm < 2.0 or raw_cm > 400.0:
        history.append(None)
        valid = [v for v in history if v is not None]
        return median(valid) if valid else None

    history.append(raw_cm)
    valid = [v for v in history if v is not None]
    return median(valid) if valid else None


def read_all_sensors_blocking(timeout_s: float = 0.02, delay_between_sensors_s: float = 0.02) -> Dict[str, Optional[float]]:
    """Read all 4 sensors with delay between each to reduce crosstalk."""
    out: Dict[str, Optional[float]] = {}
    for name, pins in SENSORS.items():
        raw = get_distance_cm(pins["TRIG"], pins["ECHO"], timeout_s=timeout_s)
        out[name] = _filtered_reading(name, raw)
        time.sleep(delay_between_sensors_s)
    return out


def cm_to_meters(v: Optional[float]) -> Optional[float]:
    if v is None:
        return None
    return round(v / 100.0, 2)


def to_app_format(readings: Dict[str, Optional[float]]) -> Dict[str, Any]:
    """Map s1-s4 (cm) to iOS SensorData format (meters)."""
    s1 = cm_to_meters(readings.get("s1"))
    s2 = cm_to_meters(readings.get("s2"))
    s3 = cm_to_meters(readings.get("s3"))
    s4 = cm_to_meters(readings.get("s4"))

    # Sensor timeout (None) means nothing detected → report far away (green on app).
    # Readings below 0.03m (3cm) are likely noise; HC-SR04 min range ~2cm.
    # Valid readings: floor to 0.15m for display.
    def safe(v: Optional[float]) -> float:
        if v is None:
            return 4.0
        if v < 0.03:
            return 4.0  # Below 3cm = noise
        return max(0.15, v)

    rear_left = safe(s1)
    center_left = safe(s2)
    center_right = safe(s3)
    rear_right = safe(s4)
    rear_center = (center_left + center_right) / 2.0

    ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    return {
        "ts": ts,
        "gear": "R",
        "ultrasonic": {
            "rearLeft": round(rear_left, 2),
            "rearCenter": round(rear_center, 2),
            "rearRight": round(rear_right, 2),
            "centerLeft": round(center_left, 2),
            "centerRight": round(center_right, 2),
        },
    }


class UltrasonicServer:
    def __init__(
        self,
        host: str,
        port: int,
        update_rate: float = 0.1,
        db_dsn: Optional[str] = None,
        always_produce: bool = False,
        echo_timeout_s: float = 0.02,
        use_mdns: bool = True,
    ):
        self.host = host
        self.port = port
        self.update_rate = update_rate
        self.db_dsn = db_dsn
        self.echo_timeout_s = echo_timeout_s
        self.always_produce = always_produce
        self.use_mdns = use_mdns

        self.clients: Set = set()
        self.db_pool = None
        self._producer_task = None
        self._zeroconf = None
        self._service_info = None

    def _register_mdns(self) -> None:
        if not ZEROCONF_AVAILABLE or not self.use_mdns:
            return
        try:
            ip = self.host if self.host and self.host != "0.0.0.0" else self._get_local_ip()
            self._zeroconf = Zeroconf(ip_version=IPVersion.V4Only)
            self._service_info = ServiceInfo(
                MDNS_SERVICE_TYPE,
                f"{MDNS_NAME}.{MDNS_SERVICE_TYPE}",
                addresses=[socket.inet_aton(ip)],
                port=self.port,
                server=f"{MDNS_NAME}.local.",
            )
            self._zeroconf.register_service(self._service_info)
            print(f"mDNS: advertising as {MDNS_NAME}.local ({ip})")
        except Exception as e:
            print(f"mDNS: could not register: {e}", file=sys.stderr)

    def _get_local_ip(self) -> str:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0)
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "127.0.0.1"

    def _unregister_mdns(self) -> None:
        if self._zeroconf and self._service_info:
            try:
                self._zeroconf.unregister_service(self._service_info)
                self._zeroconf.close()
            except Exception:
                pass
            self._zeroconf = None
            self._service_info = None

    async def init_db(self) -> None:
        if not self.db_dsn or not ASYNCPG_AVAILABLE:
            return
        try:
            self.db_pool = await asyncpg.create_pool(dsn=self.db_dsn)
            async with self.db_pool.acquire() as conn:
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS ultrasonic_readings (
                        id SERIAL PRIMARY KEY,
                        ts TIMESTAMPTZ NOT NULL,
                        s1_cm REAL, s2_cm REAL, s3_cm REAL, s4_cm REAL
                    );
                """)
            print("[DB] PostgreSQL connected.")
        except Exception as e:
            print(f"[DB] PostgreSQL init failed: {e}", file=sys.stderr)

    async def store_to_postgres(self, payload: Dict[str, Any]) -> None:
        if not self.db_pool:
            return
        u = payload.get("ultrasonic", {})
        ts_str = payload.get("ts", "")
        try:
            ts_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        except Exception:
            ts_dt = datetime.now(timezone.utc)
        s1 = (u.get("rearLeft", 0) or 0) * 100  # meters -> cm
        s2 = (u.get("centerLeft", 0) or 0) * 100
        s3 = (u.get("centerRight", 0) or 0) * 100
        s4 = (u.get("rearRight", 0) or 0) * 100
        try:
            async with self.db_pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO ultrasonic_readings (ts, s1_cm, s2_cm, s3_cm, s4_cm) VALUES ($1, $2, $3, $4, $5)",
                    ts_dt, s1, s2, s3, s4,
                )
        except Exception as e:
            print(f"[DB] Insert error: {e}", file=sys.stderr)

    async def _fetch_rows(
        self,
        limit: int = 100,
        since: Optional[str] = None,
        before_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Returns { "type": "rows", "rows": [...], "next_before_id": <int|None> }"""
        if not self.db_pool or not ASYNCPG_AVAILABLE:
            return {"type": "rows", "rows": [], "next_before_id": None}

        limit = max(1, min(int(limit), 1000))
        where, params, idx = [], [], 1

        if since:
            try:
                since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
                where.append(f"ts >= ${idx}")
                params.append(since_dt)
                idx += 1
            except Exception:
                pass
        if before_id is not None:
            where.append(f"id < ${idx}")
            params.append(int(before_id))
            idx += 1

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        sql = f"""
            SELECT id, ts, s1_cm, s2_cm, s3_cm, s4_cm
            FROM ultrasonic_readings
            {where_sql}
            ORDER BY id DESC
            LIMIT ${idx}
        """
        params.append(limit)

        try:
            async with self.db_pool.acquire() as conn:
                rows = await conn.fetch(sql, *params)
        except Exception as e:
            print(f"[DB] fetch error: {e}", file=sys.stderr)
            return {"type": "rows", "rows": [], "next_before_id": None}

        out = []
        for r in rows:
            ts_str = r["ts"].isoformat(timespec="milliseconds").replace("+00:00", "Z") if hasattr(r["ts"], "isoformat") else ""
            out.append({
                "id": r["id"],
                "ts": ts_str,
                "s1_cm": r["s1_cm"],
                "s2_cm": r["s2_cm"],
                "s3_cm": r["s3_cm"],
                "s4_cm": r["s4_cm"],
            })
        next_id = out[-1]["id"] if out else None
        return {"type": "rows", "rows": out, "next_before_id": next_id}

    async def sample_once(self) -> Dict[str, Any]:
        if GPIO_AVAILABLE:
            readings = await asyncio.to_thread(read_all_sensors_blocking, self.echo_timeout_s)
        else:
            # Fallback mock when not on Pi
            readings = {"s1": 50, "s2": 60, "s3": 55, "s4": 48}
        return to_app_format(readings)

    async def handle_client(self, websocket, path: Optional[str] = None) -> None:
        if path is None:
            req = getattr(websocket, "request", None)
            path = (getattr(req, "path", None) if req else None) or "/"
        if path.rstrip("/") != WS_PATH:
            await websocket.close(4000, f"Use {WS_PATH}")
            return

        self.clients.add(websocket)
        print(f"[WS] Client connected. Total: {len(self.clients)}")

        live_task = None

        async def live_stream_loop():
            if self.always_produce:
                return
            while True:
                payload = await self.sample_once()
                await websocket.send(json.dumps(payload))
                try:
                    await self.store_to_postgres(payload)
                except Exception:
                    pass
                await asyncio.sleep(self.update_rate)

        try:
            if not self.always_produce:
                live_task = asyncio.create_task(live_stream_loop())

            async for message in websocket:
                try:
                    req = json.loads(message)
                except json.JSONDecodeError:
                    continue
                if req.get("type") == "ping":
                    pong = {"type": "pong"}
                    if "client_ts" in req:
                        pong["client_ts"] = req["client_ts"]
                    await websocket.send(json.dumps(pong))
                    continue
                if req.get("type") == "get_rows":
                    try:
                        resp = await self._fetch_rows(
                            limit=req.get("limit", 100),
                            since=req.get("since"),
                            before_id=req.get("before_id"),
                        )
                        await websocket.send(json.dumps(resp))
                    except Exception as e:
                        await websocket.send(json.dumps({"type": "error", "message": str(e)}))
        except ConnectionClosed:
            pass
        except Exception as e:
            print(f"[WS] Error: {e}", file=sys.stderr)
        finally:
            if live_task:
                live_task.cancel()
            self.clients.discard(websocket)
            print(f"[WS] Client disconnected. Total: {len(self.clients)}")

    async def producer_loop(self) -> None:
        hz = 1.0 / self.update_rate if self.update_rate > 0 else 0
        print(f"[PRODUCER] Running at {hz:.1f} Hz")
        while True:
            payload = await self.sample_once()
            try:
                await self.store_to_postgres(payload)
            except Exception:
                pass
            if self.clients:
                msg = json.dumps(payload)
                await asyncio.gather(
                    *(c.send(msg) for c in list(self.clients)),
                    return_exceptions=True,
                )
            await asyncio.sleep(self.update_rate)

    async def start_server(self) -> None:
        if GPIO_AVAILABLE:
            gpio_setup()
        else:
            print("[GPIO] RPi.GPIO not available – using mock sensor values", file=sys.stderr)

        await self.init_db()
        self._register_mdns()

        print(f"WebSocket server on ws://{self.host}:{self.port}{WS_PATH}")
        print(f"Update rate: {1.0/self.update_rate:.1f} Hz")
        print("Press Ctrl+C to stop.")
        print("-" * 50)

        async with websockets.serve(self.handle_client, self.host, self.port):
            if self.always_produce:
                self._producer_task = asyncio.create_task(self.producer_loop())
            await asyncio.Future()

    async def shutdown(self) -> None:
        if self._producer_task and not self._producer_task.done():
            self._producer_task.cancel()
            try:
                await self._producer_task
            except asyncio.CancelledError:
                pass
        if self.db_pool:
            await self.db_pool.close()
        self._unregister_mdns()
        if GPIO_AVAILABLE:
            GPIO.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="TI Parking Assist – real ultrasonic sensors")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--update-rate", type=float, default=0.05, help="seconds between samples (0.1=10Hz, 0.05=20Hz)")
    parser.add_argument("--echo-timeout", type=float, default=0.04, help="echo wait timeout per sensor in seconds (default 0.04 to match sensor_test)")
    parser.add_argument("--db-dsn", default=None, help="PostgreSQL DSN (optional)")
    parser.add_argument("--producer", action="store_true", help="Sample even with 0 clients")
    parser.add_argument("--no-mdns", action="store_true", help="Disable mDNS advertising")
    args = parser.parse_args()

    server = UltrasonicServer(
        host=args.host,
        port=args.port,
        update_rate=args.update_rate,
        echo_timeout_s=args.echo_timeout,
        db_dsn=args.db_dsn,
        always_produce=args.producer,
        use_mdns=not args.no_mdns,
    )

    try:
        asyncio.run(server.start_server())
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        try:
            asyncio.run(server.shutdown())
        except RuntimeError:
            if GPIO_AVAILABLE:
                GPIO.cleanup()


if __name__ == "__main__":
    main()
