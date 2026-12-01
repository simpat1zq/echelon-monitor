#!/usr/bin/env python3
"""Live dashboard for an Echelon Stride / Stride-4s treadmill.

Connects to the treadmill motor base over Bluetooth LE (bypassing the
tablet/app), decodes speed / incline / heart rate, and serves a live web
page you can open from any phone or browser on the same network.

Protocol details are taken from the open source QZ (qdomyos-zwift) project's
echelonstride driver.

Usage:
    python3 stride_monitor.py                 # scan for a treadmill named STRIDE*
    python3 stride_monitor.py --address AA:BB:CC:DD:EE:FF
    python3 stride_monitor.py --demo          # fake data, no treadmill needed
    python3 stride_monitor.py --scan          # just list nearby BLE devices
"""

import argparse
import asyncio
import collections
import csv
import json
import logging
import math
import os
import random
import signal
import sqlite3
import threading
import time

from aiohttp import web

log = logging.getLogger("stride")


class RepeatFilter(logging.Filter):
    """Safety net against log floods: let at most `burst` copies of the same
    message through per `window` seconds, then note how many were dropped."""

    def __init__(self, burst=5, window=60):
        super().__init__()
        self.burst, self.window = burst, window
        self.seen = {}  # key -> [window start, count, dropped]

    def filter(self, record):
        exc = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else ""
        key = (record.name, record.levelno, str(record.msg)[:120], exc)
        now = time.monotonic()
        entry = self.seen.get(key)
        if entry is None or now - entry[0] > self.window:
            dropped = entry[2] if entry else 0
            self.seen[key] = [now, 1, 0]
            if len(self.seen) > 500:
                self.seen = {k: v for k, v in self.seen.items() if now - v[0] <= self.window}
            if dropped:
                record.msg = f"{record.msg} [{dropped} identical lines dropped]"
            return True
        entry[1] += 1
        if entry[1] <= self.burst:
            return True
        entry[2] += 1
        return False

SERVICE_UUID = "0bf669f1-45f2-11e7-9598-0800200c9a66"
WRITE_UUID = "0bf669f2-45f2-11e7-9598-0800200c9a66"
NOTIFY_UUIDS = (
    "0bf669f3-45f2-11e7-9598-0800200c9a66",
    "0bf669f4-45f2-11e7-9598-0800200c9a66",
)

FTMS_SERVICE = "00001826-0000-1000-8000-00805f9b34fb"
FTMS_TREADMILL_DATA = "00002acd-0000-1000-8000-00805f9b34fb"

INIT_GENERIC = [
    "f0a40094",
    "f0a10091", "f0a10091", "f0a10091", "f0a10091",
    "f0a30093",
    "f0a10091",
]
# Commands the debug page can send. All are taken from the Echelon Fit app
# (mostly its wired/serial console path, which the built-in tablet uses).
DEBUG_COMMANDS = [
    {"id": "c71", "hex": "f071030000ff63", "label": "71 00 00 FF (phone app, on connect)",
     "note": "The phone app sends this once, half a second after the treadmill's first "
             "reply. Best candidate for the blank console fields.", "danger": False},
    {"id": "start", "hex": "f0b00101a2", "label": "Start workout (B0 01)",
     "note": "What the app sends when a workout starts. On this treadmill it may start "
             "the belt (possibly after a countdown).", "danger": True},
    {"id": "stop", "hex": "f0b00100a1", "label": "Stop workout (B0 00)",
     "note": "What the app sends (twice) when a workout ends. Stops the belt.", "danger": True},
    {"id": "b3", "hex": "f0b30100a4", "label": "End-of-workout B3 00",
     "note": "Sent by the app's treadmill controller when a workout ends.", "danger": False},
    {"id": "b5", "hex": "f0b50101a7", "label": "B5 01",
     "note": "Sent after the console's pairing/confirm step.", "danger": False},
    {"id": "units_imp", "hex": "f0b40100a5", "label": "Units B4 00",
     "note": "Unit setting the app sends on connect (0/1 = imperial/metric, order unknown).",
     "danger": False},
    {"id": "units_met", "hex": "f0b40101a6", "label": "Units B4 01",
     "note": "The other unit setting. Send B4 00 to switch back if the console changes units.",
     "danger": False},
    {"id": "c72", "hex": "f072010164", "label": "72 01",
     "note": "Sent by the app on the wired console link; purpose unknown.", "danger": False},
    {"id": "c73", "hex": "f0730063", "label": "Query 73",
     "note": "Read-only query (returns a text string, likely a serial number).", "danger": False},
]

# Model code reported in the 0xA1 reply; the Stride-4s reports 0x20.
MODEL_STRIDE_4S = 0x20
# Read-only queries the Echelon app sends after the basic init on this model.
INIT_STRIDE_4S_EXTRA = ["f0a20092", "f0a50095", "f0a60096", "f0a70097", "f0a80098"]

INIT_STRIDE4 = [
    "f0a40094", "f0a40094",
    "f0e0fd3e6548d58d",
    "f0a40094",
    "f0a10091", "f0a10091", "f0a10091", "f0a10091",
    "f0a30093",
]

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")
# Set by the Docker build (GitHub Actions passes the commit SHA and build time).
APP_VERSION = os.environ.get("APP_VERSION", "dev")
APP_BUILD_DATE = os.environ.get("APP_BUILD_DATE", "")


class RunStore:
    """Saves runs and their per-second samples to SQLite."""

    MIN_RUN_SECONDS = 30  # shorter runs are discarded as noise

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY,
                started REAL NOT NULL,
                ended REAL,
                moving_s REAL,
                distance REAL,
                dist_unit TEXT,
                avg_speed REAL,
                max_speed REAL,
                elevation_ft REAL,
                avg_hr REAL,
                max_hr INTEGER,
                calories INTEGER
            );
            CREATE TABLE IF NOT EXISTS samples (
                run_id INTEGER NOT NULL,
                t REAL NOT NULL,
                speed REAL,
                incline REAL,
                hr INTEGER,
                distance REAL,
                elevation_ft REAL,
                calories INTEGER
            );
            CREATE INDEX IF NOT EXISTS samples_run ON samples(run_id);
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                weight_kg REAL,
                height_cm REAL,
                age INTEGER,
                sex TEXT
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS faces (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                embedding BLOB NOT NULL
            );
        """)
        # Add columns introduced after the first release.
        for table, col, kind in (("runs", "calories", "INTEGER"), ("samples", "calories", "INTEGER"),
                                 ("runs", "user_id", "INTEGER"), ("runs", "bests", "TEXT"),
                                 ("runs", "moved", "INTEGER"), ("runs", "original_user_id", "INTEGER")):
            cols = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
        self.db.commit()
        # Finish runs left open by a crash or restart.
        for row in self.db.execute("SELECT id FROM runs WHERE ended IS NULL").fetchall():
            self.finish(row["id"])
        # Runs saved before fastest times existed, or before they recorded where in
        # the run they happened: work them out from their samples.
        old = [r for r in self.db.execute("SELECT id, dist_unit, bests FROM runs WHERE ended IS NOT NULL")
               if r["bests"] is None or any(not isinstance(v, list) for v in json.loads(r["bests"]).values())]
        for row in old:
            self.save_bests(row["id"], row["dist_unit"])
        if old:
            log.info("Worked out fastest times for %d earlier run(s).", len(old))

    def start(self, started, dist_unit, user_id=None):
        cur = self.db.execute("INSERT INTO runs (started, dist_unit, user_id) VALUES (?, ?, ?)",
                              (started, dist_unit, user_id))
        self.db.commit()
        return cur.lastrowid

    def set_run_user(self, run_id, user_id):
        self.db.execute("UPDATE runs SET user_id = ? WHERE id = ?", (user_id, run_id))
        self.db.commit()

    # --- users ---

    USER_FIELDS = ("name", "weight_kg", "height_cm", "age", "sex")

    def list_users(self):
        return [dict(r) for r in self.db.execute(
            "SELECT users.*, (SELECT COUNT(*) FROM faces WHERE faces.user_id = users.id) AS face_count "
            "FROM users ORDER BY name COLLATE NOCASE")]

    def get_user(self, user_id):
        if user_id is None:
            return None
        r = self.db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(r) if r else None

    def save_user(self, data, user_id=None):
        vals = [data.get(f) for f in self.USER_FIELDS]
        if user_id is None:
            cur = self.db.execute(f"INSERT INTO users ({', '.join(self.USER_FIELDS)}) VALUES (?, ?, ?, ?, ?)",
                                  vals)
            user_id = cur.lastrowid
        else:
            self.db.execute(f"UPDATE users SET {', '.join(f + ' = ?' for f in self.USER_FIELDS)} WHERE id = ?",
                            vals + [user_id])
        self.db.commit()
        return self.get_user(user_id)

    def delete_user(self, user_id):
        self.db.execute("UPDATE runs SET user_id = NULL WHERE user_id = ?", (user_id,))
        self.db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        self.db.execute("DELETE FROM faces WHERE user_id = ?", (user_id,))
        if self.get_setting("active_user") == str(user_id):
            self.set_setting("active_user", None)
        self.db.commit()

    # --- face signatures (no photos are kept) ---

    def add_face(self, user_id, embedding):
        self.db.execute("INSERT INTO faces (user_id, embedding) VALUES (?, ?)", (user_id, embedding))
        self.db.commit()

    def clear_faces(self, user_id):
        self.db.execute("DELETE FROM faces WHERE user_id = ?", (user_id,))
        self.db.commit()

    def faces(self):
        return [(r[0], r[1]) for r in self.db.execute("SELECT user_id, embedding FROM faces")]

    def get_setting(self, key):
        r = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return r[0] if r else None

    def set_setting(self, key, value):
        self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
        self.db.commit()

    def add_sample(self, run_id, t, speed, incline, hr, distance, elevation_ft, calories=None):
        self.db.execute("INSERT INTO samples (run_id, t, speed, incline, hr, distance, elevation_ft, calories)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (run_id, t, speed, incline, hr or None, distance, elevation_ft, calories))
        self.db.commit()

    def finish(self, run_id):
        """Compute the run summary from its samples. Returns False if it was too short to keep."""
        # Drop the idle stretch that ended the run, so it ends at the last movement.
        last = self.db.execute("SELECT MAX(t) FROM samples WHERE run_id = ? AND speed > 0",
                               (run_id,)).fetchone()[0]
        if last is not None:
            self.db.execute("DELETE FROM samples WHERE run_id = ? AND t > ?", (run_id, last + 1))
        r = self.db.execute("""
            SELECT MAX(t) AS ended,
                   SUM(CASE WHEN speed > 0 THEN 1 ELSE 0 END) AS moving_s,
                   MAX(distance) AS distance, MAX(speed) AS max_speed,
                   MAX(elevation_ft) AS elevation_ft,
                   AVG(hr) AS avg_hr, MAX(hr) AS max_hr,
                   MAX(calories) - MIN(calories) AS calories
            FROM samples WHERE run_id = ?""", (run_id,)).fetchone()
        moving = r["moving_s"] or 0
        if moving < self.MIN_RUN_SECONDS:
            self.delete(run_id)
            return False
        distance = r["distance"] or 0.0
        self.db.execute("""
            UPDATE runs SET ended = ?, moving_s = ?, distance = ?, avg_speed = ?, max_speed = ?,
                            elevation_ft = ?, avg_hr = ?, max_hr = ?, calories = ?
            WHERE id = ?""",
                        (r["ended"], moving, distance, distance / (moving / 3600.0), r["max_speed"],
                         r["elevation_ft"], r["avg_hr"], r["max_hr"], r["calories"] or None, run_id))
        unit = self.db.execute("SELECT dist_unit FROM runs WHERE id = ?", (run_id,)).fetchone()[0]
        self.save_bests(run_id, unit)
        return True

    # Distances for fastest times, in the run's unit.
    BEST_DISTANCES = {"mi": (0.25, 0.5, 1.0), "km": (0.5, 1.0, 5.0)}
    CHART_POINTS = 600  # samples sent for a run's chart (it's stored at 1 per second)

    def save_bests(self, run_id, unit):
        """Fastest time over each of BEST_DISTANCES, from the run's 1-per-second samples."""
        points = [(r[0], r[1]) for r in self.db.execute(
            "SELECT t, distance FROM samples WHERE run_id = ? AND distance IS NOT NULL ORDER BY t", (run_id,))]
        bests = best_efforts(points, self.BEST_DISTANCES.get(unit or "mi", self.BEST_DISTANCES["mi"]))
        # "{}" (none covered) rather than NULL, so it isn't worked out again at every start.
        self.db.execute("UPDATE runs SET bests = ? WHERE id = ?", (json.dumps(bests), run_id))
        self.db.commit()

    def move_run(self, run_id, user_id):
        """Give a run to someone else, remembering whose it was first."""
        r = self.db.execute("SELECT user_id, moved, original_user_id FROM runs WHERE id = ?", (run_id,)).fetchone()
        if r is None:
            return False
        if not r["moved"]:
            self.db.execute("UPDATE runs SET moved = 1, original_user_id = user_id WHERE id = ?", (run_id,))
        elif r["original_user_id"] == user_id:
            # Back with its original runner: no longer a moved run.
            self.db.execute("UPDATE runs SET moved = NULL, original_user_id = NULL WHERE id = ?", (run_id,))
        self.db.execute("UPDATE runs SET user_id = ? WHERE id = ?", (user_id, run_id))
        self.db.commit()
        return True

    def delete(self, run_id):
        self.db.execute("DELETE FROM samples WHERE run_id = ?", (run_id,))
        self.db.execute("DELETE FROM runs WHERE id = ?", (run_id,))
        self.db.commit()

    def list_runs(self):
        rows = self.db.execute("""
            SELECT runs.*, users.name AS user_name, orig.name AS original_user_name FROM runs
            LEFT JOIN users ON users.id = runs.user_id
            LEFT JOIN users AS orig ON orig.id = runs.original_user_id
            WHERE runs.ended IS NOT NULL ORDER BY runs.started DESC""")
        out = []
        for r in rows:
            r = dict(r)
            r["bests"] = json.loads(r["bests"]) if r["bests"] else None
            r["bests"] = r["bests"] or None
            out.append(r)
        return out

    def samples(self, run_id):
        """The run's samples for its chart, thinned to about CHART_POINTS."""
        rows = [dict(r) for r in self.db.execute(
            "SELECT t, speed, incline, hr FROM samples WHERE run_id = ? ORDER BY t", (run_id,))]
        step = max(1, -(-len(rows) // self.CHART_POINTS))
        return rows[::step] + ([rows[-1]] if rows and (len(rows) - 1) % step else [])


def best_efforts(points, distances):
    """Fastest stretch for each distance, from [(t, cumulative distance)] in time order.

    Returns {"0.25": [seconds, start_t, end_t], ...}. Start times are interpolated
    between samples, so 1-per-second samples give times to about a second.
    Distances the run never covered are left out.
    """
    out = {}
    for target in distances:
        best, span, j = None, None, 0
        for i in range(1, len(points)):
            t_end, d_end = points[i]
            start = d_end - target
            if start < points[0][1] - 0.001:  # allow ~5 ft of rounding on an exact-distance run
                continue
            start = max(start, points[0][1])
            while j + 1 < i and points[j + 1][1] <= start:
                j += 1
            (t0, d0), (t1, d1) = points[j], points[j + 1]
            t_start = t0 + (t1 - t0) * (start - d0) / (d1 - d0) if d1 > d0 else t0
            if best is None or t_end - t_start < best:
                best, span = t_end - t_start, (t_start, t_end)
        if best is not None:
            out[f"{target:g}"] = [round(best, 1), round(span[0], 1), round(span[1], 1)]
    return out


class Charger:
    """Keeps the tablet's battery between two levels by switching its USB plug.

    The Android app reports the battery level every minute. At or below the low
    level the plug is switched on through Home Assistant, at or above the high
    level off; in between it's left alone. If reports stop for STALE seconds
    (app closed, tablet asleep without the app), the plug is switched on so the
    tablet can't run flat.

    Every device running the app reports (a phone too), so only reports from the
    device chosen in the menu ("Use this device for charging") count.
    """

    STALE = 15 * 60
    RESEND = 10 * 60  # repeat the last command this often, in case the plug was switched by hand

    def __init__(self, url, token, entity, levels):
        self.url, self.token, self.entity = (url or "").rstrip("/"), token, entity
        self.levels = levels  # () -> (low, high)
        self.get_device = lambda: None   # set by make_app: the chosen device's ID, kept in settings
        self.set_device = lambda device: None
        self.names = {}                  # device ID -> "Manufacturer Model", from reports
        self.latest = {}                 # device ID -> its last report, for showing the level
        self.level = self.charging = None
        self.reported = 0.0
        self.on = None        # what we last told the plug
        self.sent = 0.0
        self.error = None

    @property
    def configured(self):
        return bool(self.url and self.token and self.entity)

    def status(self):
        low, high = self.levels()
        device = self.get_device()
        # The tablet's battery for the menu: the chosen device, or the only one reporting.
        shown = self.latest.get(device) or (next(iter(self.latest.values())) if len(self.latest) == 1 else None)
        tablet = dict(shown, ago=int(time.time() - shown["t"])) if shown else None
        return {"configured": self.configured, "device": device, "device_name": self.names.get(device),
                "tablet": tablet,
                "battery": self.level, "charging": self.charging,
                "plug_on": self.on, "low": low, "high": high, "error": self.error,
                "reported_ago": None if not self.reported else int(time.time() - self.reported)}

    async def report(self, level, charging, device=None, name=None):
        if device and name:
            self.names[device] = name
        self.latest[device or ""] = {"battery": level, "charging": charging, "t": time.time(),
                                     "name": name}
        if not device or device != self.get_device():
            return  # not the treadmill's tablet (or none chosen yet)
        self.level, self.charging, self.reported = level, charging, time.time()
        low, high = self.levels()
        if level <= low:
            await self.switch(True)
        elif level >= high:
            await self.switch(False)
        elif self.on is not None:
            await self.switch(self.on)  # in between: keep (and re-assert) what it was doing

    async def switch(self, on):
        if not self.configured or (on == self.on and time.time() - self.sent < self.RESEND):
            return
        # One entity, or several separated by commas (e.g. both sockets of a plug).
        entities = [e.strip() for e in self.entity.split(",") if e.strip()]
        domain = entities[0].split(".", 1)[0]
        url = f"{self.url}/api/services/{domain}/turn_{'on' if on else 'off'}"
        try:
            import aiohttp

            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
                async with http.post(url, json={"entity_id": entities},
                                     headers={"Authorization": f"Bearer {self.token}"}) as r:
                    if r.status >= 300:
                        raise RuntimeError(f"Home Assistant said {r.status}: {(await r.text())[:200]}")
        except Exception as exc:  # noqa: BLE001
            if self.error != str(exc):
                log.warning("Couldn't switch the tablet charger: %s", exc)
            self.error = str(exc)
            return
        if on != self.on:
            log.info("Tablet battery %s%%: charger %s.", self.level, "on" if on else "off")
        self.on, self.sent, self.error = on, time.time(), None

    async def watch(self):
        while True:
            await asyncio.sleep(60)
            if self.reported and time.time() - self.reported > self.STALE and self.on is not True:
                log.info("No battery report from the tablet for %d min; charger on to be safe.", self.STALE // 60)
                await self.switch(True)


class FaceEngine:
    """Face signatures with OpenCV's YuNet detector and SFace recognizer.

    A signature is 128 numbers describing a face; photos are only used to make
    one and are never stored.
    """

    DETECTOR = "face_detection_yunet_2023mar.onnx"
    RECOGNIZER = "face_recognition_sface_2021dec.onnx"
    MATCH = 0.363  # cosine similarity OpenCV recommends for SFace

    def __init__(self, model_dir):
        import cv2
        import numpy

        self.cv2, self.np = cv2, numpy
        self.detector = cv2.FaceDetectorYN.create(os.path.join(model_dir, self.DETECTOR), "", (320, 320), 0.8)
        self.recognizer = cv2.FaceRecognizerSF.create(os.path.join(model_dir, self.RECOGNIZER), "")
        self.lock = threading.Lock()  # the OpenCV models aren't thread-safe

    @classmethod
    def load(cls, model_dir):
        try:
            engine = cls(model_dir)
        except Exception as exc:  # noqa: BLE001
            log.info("Face recognition off (%s).", exc)
            return None
        log.info("Face recognition on.")
        return engine

    def signature(self, image_bytes):
        """The signature of the largest face in a JPEG/PNG, or None if there's no face."""
        cv2, np = self.cv2, self.np
        img = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError("not an image")
        h, w = img.shape[:2]
        if max(h, w) > 800:
            k = 800 / max(h, w)
            img = cv2.resize(img, (round(w * k), round(h * k)))
            h, w = img.shape[:2]
        with self.lock:
            self.detector.setInputSize((w, h))
            _, faces = self.detector.detect(img)
            if faces is None or not len(faces):
                return None
            face = max(faces, key=lambda f: f[2] * f[3])
            feature = self.recognizer.feature(self.recognizer.alignCrop(img, face))
        vec = feature.flatten().astype(np.float32)
        return vec / (np.linalg.norm(vec) or 1.0)

    def best_match(self, signature, known):
        """(user_id, similarity) of the closest known face above the threshold, else None."""
        best = None
        for user_id, blob in known:
            score = float(self.np.dot(signature, self.np.frombuffer(blob, self.np.float32)))
            if score >= self.MATCH and (best is None or score > best[1]):
                best = (user_id, score)
        return best


def kcal_per_minute(user, speed_kmh, grade_pct, heart_rate=0):
    """Energy expenditure for one runner.

    With a heart rate plus age and sex, uses Keytel et al. (2005). Otherwise uses
    the ACSM treadmill equations, which need only weight, speed and grade
    (walking below ~6.4 km/h, running above).
    """
    weight = user.get("weight_kg") or 0
    if not weight or speed_kmh <= 0:
        return 0.0
    age, sex = user.get("age"), user.get("sex")
    if heart_rate and age and sex in ("male", "female"):
        if sex == "male":
            kj = -55.0969 + 0.6309 * heart_rate + 0.1988 * weight + 0.2017 * age
        else:
            kj = -20.4022 + 0.4472 * heart_rate - 0.1263 * weight + 0.074 * age
        return max(0.0, kj / 4.184)
    m_per_min = speed_kmh * 1000 / 60
    grade = max(0.0, grade_pct) / 100
    if speed_kmh < 6.4:
        vo2 = 0.1 * m_per_min + 1.8 * m_per_min * grade + 3.5
    else:
        vo2 = 0.2 * m_per_min + 0.9 * m_per_min * grade + 3.5
    return vo2 * weight / 1000 * 5  # ml/kg/min -> L/min -> ~5 kcal per litre O2


class Workout:
    """Current treadmill state, the active run and values integrated over time.

    A run starts when the belt starts moving and ends automatically after
    `idle_timeout` seconds without movement (or when ended from the page).
    """

    def __init__(self, metric, store=None, idle_timeout=180):
        self.metric = metric
        self.store = store
        self.idle_timeout = idle_timeout
        self.connected = False
        self.device = None
        self.speed = 0.0          # in the treadmill's native unit (mph or km/h)
        self.incline = 0
        self.heart_rate = 0
        self.hr_seen = False      # only show heart rate once the treadmill reports one
        self.calories = None      # console's calorie count (Stride-4s), None if not reported
        self.console_seconds = None
        self.console_distance = None
        self._run_cal_start = None
        self.raw = ""
        self.run_id = None
        self.run_started = None
        self.last_saved = None    # summary of the run that just ended
        self._last_tick = None
        self._last_active = None
        self.user = None          # who is running; drives the calorie estimate
        if store:
            active = store.get_setting("active_user")
            self.user = store.get_user(int(active)) if active else None
        self.reset_stats()

    def reset_stats(self):
        self.distance = 0.0       # same unit as speed (mi or km)
        self.elevation_ft = 0.0
        self.moving_seconds = 0.0
        self.max_speed = 0.0
        self.kcal = 0.0           # estimated for self.user

    def set_user(self, user):
        self.user = user
        if self.store:
            self.store.set_setting("active_user", str(user["id"]) if user else None)
            if self.run_id:
                self.store.set_run_user(self.run_id, user["id"] if user else None)
        log.info("Runner: %s", user["name"] if user else "nobody")

    def set_heart_rate(self, bpm):
        if bpm:
            self.heart_rate = bpm
            self.hr_seen = True

    def tick(self):
        now = time.monotonic()
        if self._last_tick is not None and self.speed > 0:
            if self.run_id is None:
                self.start_run()
            dt = now - self._last_tick
            step = self.speed * dt / 3600.0
            self.distance += step
            self.moving_seconds += dt
            miles = step if not self.metric else step / 1.60934
            self.elevation_ft += miles * 5280 * self.incline / 100.0
            self.max_speed = max(self.max_speed, self.speed)
            if self.user:
                kmh = self.speed if self.metric else self.speed * 1.60934
                hr = self.heart_rate if self.hr_seen else 0
                self.kcal += kcal_per_minute(self.user, kmh, self.incline, hr) * dt / 60
        if self.speed > 0:
            self._last_active = now
        elif self.run_id is not None and now - self._last_active >= self.idle_timeout:
            log.info("No movement for %ds; ending run.", self.idle_timeout)
            self.end_run()
        self._last_tick = now

    def start_run(self):
        self.reset_stats()
        self.last_saved = None
        self.run_started = time.time()
        self._last_active = time.monotonic()
        self._run_cal_start = self.calories
        if self.store:
            self.run_id = self.store.start(self.run_started, "km" if self.metric else "mi",
                                           self.user["id"] if self.user else None)
        else:
            self.run_id = 0
        log.info("Run started.")

    def end_run(self):
        if self.run_id is None:
            return
        kept = self.store.finish(self.run_id) if self.store else True
        log.info("Run ended: %.2f %s in %ds%s.", self.distance, "km" if self.metric else "mi",
                 self.moving_seconds, "" if kept else " (too short, discarded)")
        self.last_saved = kept
        self.run_id = None

    def record_sample(self):
        if self.run_id and self.store:
            self.store.add_sample(self.run_id, time.time(), round(self.speed, 2), self.incline,
                                  self.heart_rate if self.hr_seen else None,
                                  round(self.distance, 4), round(self.elevation_ft, 1), self.run_calories())

    def run_calories(self):
        """Calories burned this run: estimated for the runner, else the console's count."""
        if self.user and self.user.get("weight_kg"):
            return round(self.kcal)
        if self.calories is None:
            return None
        if self._run_cal_start is None or self.calories < self._run_cal_start:
            # First reading of this run, or the console started a new count.
            self._run_cal_start = self.calories if self._run_cal_start is None else 0
        return self.calories - self._run_cal_start

    def snapshot(self):
        unit = "km/h" if self.metric else "mph"
        pace = None
        if self.speed > 0.3:
            pace = 60.0 / self.speed  # minutes per mile/km
        idle_left = None
        if self.run_id is not None and self.speed <= 0 and self._last_active is not None:
            idle_left = max(0, int(self.idle_timeout - (time.monotonic() - self._last_active)))
        return {
            "connected": self.connected,
            "device": self.device,
            "speed": round(self.speed, 2),
            "speed_unit": unit,
            "incline": self.incline,
            "heart_rate": self.heart_rate,
            "hr_seen": self.hr_seen,
            "calories": self.run_calories(),
            "distance": round(self.distance, 3),
            "distance_unit": "km" if self.metric else "mi",
            "pace_min": pace,
            "pace_unit": "/km" if self.metric else "/mi",
            "elevation_ft": round(self.elevation_ft, 1),
            "moving_seconds": int(self.moving_seconds),
            "max_speed": round(self.max_speed, 2),
            "run_active": self.run_id is not None,
            "run_started": self.run_started if self.run_id is not None else None,
            "idle_left": idle_left,
            "last_saved": self.last_saved,
            "history": self.store is not None,
            "user": {"id": self.user["id"], "name": self.user["name"]} if self.user else None,
            "raw": self.raw,
            "ts": time.time(),
            "version": APP_VERSION,
            "built": APP_BUILD_DATE,
        }


def checksum(data):
    return sum(data) & 0xFF


class StrideBLE:
    def __init__(self, workout, address, name_prefix, debug, protocol="auto", disconnect_on_exit=False):
        self.workout = workout
        self.disconnect_on_exit = disconnect_on_exit
        self.protocol = protocol
        self.address = address
        self.name_prefix = name_prefix.upper()
        self.debug = debug
        self.client = None
        self.is_stride4 = False
        self.poll_counter = 1
        self.write_response = True
        self.has_echelon = True
        self.last_echelon_rx = 0.0
        self.last_ftms_rx = 0.0
        self.last_d1 = b""
        self.model = None
        self.packet_log = collections.deque(maxlen=150)
        # While the treadmill is off or out of reach the reconnect loop runs
        # every few seconds; these keep it from logging the same thing each time.
        self._missing_since = None
        self._last_error = None
        self._bus = None

    def _retrying(self):
        return self._missing_since is not None or self._last_error is not None

    async def find_device(self):
        from bleak import BleakScanner

        try:
            known = await self.known_treadmills()
        except Exception as exc:  # noqa: BLE001
            log.debug("BlueZ lookup failed: %s", exc)
            known = []
        for path, address, name, connected in known:
            if connected:
                from bleak.backends.device import BLEDevice

                log.info("BlueZ is still connected to %s; picking that connection back up.", address)
                return BLEDevice(address, name, {"path": path, "props": {}})

        if self.address:
            log.log(logging.DEBUG if self._retrying() else logging.INFO, "Scanning for %s ...", self.address)
            device = await BleakScanner.find_device_by_address(self.address, timeout=15)
        else:
            log.log(logging.DEBUG if self._retrying() else logging.INFO,
                    "Scanning for a treadmill whose name contains %r ...", self.name_prefix)
            device = await BleakScanner.find_device_by_filter(
                lambda d, adv: self.name_prefix in (d.name or adv.local_name or "").upper()
                or SERVICE_UUID in [u.lower() for u in adv.service_uuids],
                timeout=15,
            )
        if device is not None:
            return device
        # The scan can miss a treadmill BlueZ already knows. Connecting through
        # its BlueZ device path doesn't need a fresh scan result.
        if known:
            from bleak.backends.device import BLEDevice

            path, address, name, _ = known[0]
            log.log(logging.DEBUG if self._retrying() else logging.INFO,
                    "Not seen in the scan; trying a direct connection to %s.", address)
            return BLEDevice(address, name, {"path": path, "props": {}})
        return None

    async def write(self, hexstr_or_bytes):
        data = bytes.fromhex(hexstr_or_bytes) if isinstance(hexstr_or_bytes, str) else bytes(hexstr_or_bytes)
        if self.debug:
            log.debug("TX %s", data.hex(" "))
        self._log_packet("TX", data)
        await self.client.write_gatt_char(WRITE_UUID, data, response=self.write_response)

    def _log_packet(self, direction, data):
        """Keep recent traffic for the debug page, skipping the keepalive chatter."""
        data = bytes(data)
        if len(data) >= 2 and data[1] == 0xA0:
            return
        if len(data) >= 2 and data[1] == 0xD1 and data == self.last_d1:  # repeats and their acks
            return
        self.packet_log.append({"t": time.time(), "dir": direction, "hex": data.hex(" ")})

    async def send_debug(self, hexstr):
        if self.client is None or not self.client.is_connected or not self.workout.connected:
            raise RuntimeError("treadmill not connected")
        log.info("Debug command: %s", hexstr)
        await self.write(hexstr)

    def log_gatt(self, client):
        if not self.debug:
            return
        log.debug("GATT services offered by the treadmill:")
        for service in client.services:
            log.debug("  service %s  %s", service.uuid, service.description)
            for char in service.characteristics:
                log.debug("    char %s  [%s]  %s", char.uuid, ",".join(char.properties), char.description)

    def on_other_notify(self, char, data: bytearray):
        if self.debug:
            log.debug("RX(other %s) %s", char.uuid[4:8], data.hex(" "))
        self._log_packet("RX", data)

    def on_ftms(self, _char, data: bytearray):
        """Standard Bluetooth FTMS Treadmill Data (0x2ACD)."""
        w = self.workout
        if self.debug:
            log.debug("RX(ftms) %s", data.hex(" "))
        w.raw = "ftms " + data.hex(" ")
        self.last_ftms_rx = time.monotonic()
        try:
            parsed = parse_ftms_treadmill(bytes(data))
        except (IndexError, ValueError) as exc:
            log.debug("FTMS parse error: %s", exc)
            return
        if "speed_kmh" in parsed:
            kmh = parsed["speed_kmh"]
            w.speed = kmh if w.metric else kmh / 1.60934
        if "incline" in parsed:
            w.incline = round(parsed["incline"], 1)
        w.set_heart_rate(parsed.get("heart_rate"))
        w.tick()

    def on_notify(self, _char, data: bytearray):
        w = self.workout
        if self.debug:
            log.debug("RX %s", data.hex(" "))
        self._log_packet("RX", data)
        self.last_echelon_rx = time.monotonic()
        if len(data) < 2:
            return
        kind = data[1]
        if kind == 0xA1 and len(data) >= 4 and self.model != data[3]:
            self.model = data[3]
            log.info("Treadmill model code 0x%02x", self.model)
        if kind == 0xD1 and bytes(data) != self.last_d1:
            log.debug("status %s", data.hex(" "))
            self.last_d1 = bytes(data)
        # The motor base expects these packets to be echoed back as an ack
        # (the Echelon app also acks 0xD1 and 0xD4 on the Stride-4s), whichever
        # source the values are read from.
        if kind in (0xD0, 0xD2, 0xD3) or (kind in (0xD1, 0xD4) and self.model == MODEL_STRIDE_4S):
            asyncio.get_running_loop().create_task(self._safe_write(bytes(data)))
        if self.last_ftms_rx and time.monotonic() - self.last_ftms_rx < 5:
            return  # FTMS data is flowing and is the better source
        w.raw = data.hex(" ")
        if kind == 0xD3 and len(data) >= 5:
            w.speed = ((data[3] << 8) | data[4]) / 1000.0
        elif kind == 0xD2 and len(data) >= 4:
            w.incline = data[3]
        elif kind == 0xD1:
            if self.model == MODEL_STRIDE_4S and len(data) >= 13:
                # Layout used by the Echelon app for this model: elapsed seconds,
                # distance (thousandths of the console's unit), calories, heart rate.
                w.console_seconds = (data[3] << 8) | data[4]
                w.console_distance = int.from_bytes(data[5:9], "big") / 1000.0
                w.calories = (data[9] << 8) | data[10]
                w.set_heart_rate(data[11])
            else:
                # Stride4-family consoles report speed here (hundredths). Only
                # trust it on those, as QZ does: on the Stride-4s these bytes are
                # distance, and before its model reply arrives they would read as
                # a speed that sticks (it only sends 0xD3 when the speed changes).
                if len(data) >= 9 and self.is_stride4:
                    w.speed = ((data[7] << 8) | data[8]) / 100.0
                if len(data) > 11:
                    w.set_heart_rate(data[11])
        w.tick()

    async def _safe_write(self, data):
        try:
            await self.write(data)
        except Exception as exc:  # noqa: BLE001
            log.debug("echo failed: %s", exc)

    async def run_forever(self):
        from bleak import BleakClient

        while True:
            client = None
            try:
                device = await self.find_device()
                if device is None:
                    if self._missing_since is None:
                        self._missing_since = time.monotonic()
                        log.warning("Treadmill not found. Is it powered on, and is the tablet/app "
                                    "disconnected? Retrying every few seconds; the next log line "
                                    "will be when it's found.")
                    else:
                        log.debug("Treadmill still not found; retrying in 5s.")
                    await asyncio.sleep(5)
                    continue
                name = device.name or ""
                if self.protocol == "auto":
                    self.is_stride4 = name.upper().startswith("STRIDE4")
                else:
                    self.is_stride4 = self.protocol == "stride4"
                log.log(logging.DEBUG if self._last_error else logging.INFO,
                        "Connecting to %s (%s)%s", name, device.address,
                         " [Stride4 mode]" if self.is_stride4 else "")
                disconnected = asyncio.Event()
                client = BleakClient(device, disconnected_callback=lambda _c: disconnected.set())
                await client.connect()
                self.client = client
                await self.setup_notifications(client)
                await self.send_init()
                self.workout.connected = True
                self.workout.device = name or device.address
                if self._missing_since is not None:
                    log.info("Connected after %d min without the treadmill. Streaming data.",
                             (time.monotonic() - self._missing_since) // 60)
                else:
                    log.info("Connected. Streaming data.")
                self._missing_since = None
                self._last_error = None
                connected_at = time.monotonic()
                switched = False
                while not disconnected.is_set():
                    if (not switched and self.protocol == "auto" and not self.last_echelon_rx
                            and not self.last_ftms_rx and time.monotonic() - connected_at > 10):
                        switched = True
                        self.is_stride4 = not self.is_stride4
                        log.warning("No data after 10s; retrying with the %s init sequence.",
                                    "stride4" if self.is_stride4 else "generic")
                        await self.send_init()
                    await self.send_poll()
                    try:
                        await asyncio.wait_for(disconnected.wait(), timeout=2)
                    except asyncio.TimeoutError:
                        pass
                log.warning("Treadmill disconnected.")
            except asyncio.CancelledError:
                # Shutting down. Once disconnected, the Stride-4s stops advertising
                # until it's power-cycled, so by default leave the link to BlueZ
                # (which runs on the host and outlives this process); the next
                # start picks the same connection back up.
                if client is not None and client.is_connected and self.disconnect_on_exit:
                    await client.disconnect()
                    log.info("Disconnected from the treadmill.")
                elif client is not None and client.is_connected:
                    log.info("Leaving the Bluetooth link open for the next start.")
                raise
            except FileNotFoundError:
                log.error("Can't reach the Bluetooth service (BlueZ) over D-Bus. On the host, run "
                          "check_host.sh; in Docker, mount /run/dbus/system_bus_socket.")
                await asyncio.sleep(10)
            except Exception as exc:  # noqa: BLE001
                if str(exc) != self._last_error:
                    log.warning("BLE error: %s (the same error again won't be logged)", exc)
                else:
                    log.debug("BLE error again: %s", exc)
                self._last_error = str(exc)
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
            self.workout.connected = False
            self.workout.speed = 0.0
            await asyncio.sleep(3)

    def _matches(self, address, name):
        if self.address:
            return address.upper() == self.address.upper()
        return self.name_prefix in (name or "").upper()

    async def _bluez_call(self, path, interface, member):
        # One long-lived system-bus connection. Opening and closing a new one on
        # every reconnect attempt let dbus_fast's cleanup race a reused socket
        # number, which on 5 Nov looped "File descriptor N is used by transport"
        # tracebacks into 6 GB of container log in a few minutes.
        from dbus_fast import BusType, Message, MessageType
        from dbus_fast.aio import MessageBus

        if self._bus is None or not self._bus.connected:
            self._bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        try:
            reply = await self._bus.call(Message(destination="org.bluez", path=path,
                                                 interface=interface, member=member))
        except Exception:
            bus, self._bus = self._bus, None
            try:
                bus.disconnect()
                await asyncio.wait_for(bus.wait_for_disconnect(), 5)
            except Exception:  # noqa: BLE001
                pass
            raise
        if reply.message_type == MessageType.ERROR:
            raise RuntimeError(f"{member} failed: {reply.error_name} {reply.body}")
        return reply.body

    async def known_treadmills(self):
        """Treadmills BlueZ already knows about: [(path, address, name, connected)]."""
        body = await self._bluez_call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
        found = []
        for path, ifaces in body[0].items():
            dev = ifaces.get("org.bluez.Device1")
            if not dev:
                continue
            address = dev["Address"].value
            name = dev["Name"].value if "Name" in dev else ""
            if self._matches(address, name):
                connected = bool(dev["Connected"].value) if "Connected" in dev else False
                found.append((path, address, name, connected))
        return found

    async def setup_notifications(self, client):
        self.log_gatt(client)
        self.last_echelon_rx = self.last_ftms_rx = 0.0
        write_char = client.services.get_characteristic(WRITE_UUID)
        self.has_echelon = write_char is not None
        if self.has_echelon:
            # Qt (and so QZ) writes with response by default; only skip the
            # response if the characteristic can't do it.
            self.write_response = "write" in write_char.properties
            log.debug("Writing commands %s response.", "with" if self.write_response else "without")
        else:
            log.warning("No Echelon command characteristic; relying on other services only.")
        for char in [c for svc in client.services for c in svc.characteristics]:
            if not {"notify", "indicate"} & set(char.properties):
                continue
            uuid = char.uuid.lower()
            if uuid in NOTIFY_UUIDS:
                handler = self.on_notify
            elif uuid == FTMS_TREADMILL_DATA:
                handler = self.on_ftms
            else:
                handler = self.on_other_notify
            try:
                await client.start_notify(char, handler)
                log.debug("Subscribed to %s", uuid)
            except Exception as exc:  # noqa: BLE001
                log.warning("Couldn't subscribe to %s: %s", uuid, exc)

    async def send_init(self):
        if not self.has_echelon:
            return
        cmds = INIT_STRIDE4 if self.is_stride4 else INIT_GENERIC
        # The 0xA1 reply tells us the model; the extra queries depend on it.
        for cmd in cmds + [None] + INIT_STRIDE_4S_EXTRA:
            if cmd is None:
                if self.model != MODEL_STRIDE_4S:
                    break
                continue
            try:
                await self.write(cmd)
            except Exception as exc:  # noqa: BLE001
                log.warning("init write %s failed: %s", cmd, exc)
            await asyncio.sleep(0.3)

    async def send_poll(self):
        if not self.has_echelon:
            return
        pkt = [0xF0, 0xA0, 0x01, self.poll_counter]
        pkt.append(checksum(pkt))
        self.poll_counter = self.poll_counter + 1 if self.poll_counter < 255 else 1
        await self.write(pkt)


def parse_ftms_treadmill(data):
    """Decode a Bluetooth FTMS Treadmill Data characteristic value."""
    flags = int.from_bytes(data[0:2], "little")
    i = 2
    out = {}

    def take(n, signed=False):
        nonlocal i
        if i + n > len(data):
            raise IndexError("short FTMS packet")
        v = int.from_bytes(data[i:i + n], "little", signed=signed)
        i += n
        return v

    if not flags & 0x0001:            # bit 0 clear = instantaneous speed present
        out["speed_kmh"] = take(2) / 100.0
    if flags & 0x0002:                # average speed
        take(2)
    if flags & 0x0004:                # total distance (m)
        out["distance_m"] = take(3)
    if flags & 0x0008:                # inclination + ramp angle
        out["incline"] = take(2, signed=True) / 10.0
        take(2, signed=True)
    if flags & 0x0010:                # elevation gain +/-
        take(2)
        take(2)
    if flags & 0x0020:                # instantaneous pace
        take(1)
    if flags & 0x0040:                # average pace
        take(1)
    if flags & 0x0080:                # energy: total, per hour, per minute
        take(2)
        take(2)
        take(1)
    if flags & 0x0100:                # heart rate
        out["heart_rate"] = take(1)
    if flags & 0x0200:                # metabolic equivalent
        take(1)
    if flags & 0x0400:                # elapsed time (s)
        out["elapsed_s"] = take(2)
    return out


async def demo_loop(workout):
    """Fake a workout so the page can be tried without a treadmill."""
    workout.connected = True
    workout.device = "DEMO"
    t0 = time.monotonic()
    while True:
        t = time.monotonic() - t0
        # Walk for 50s, then stand still for 20s, so auto-ending runs can be tried.
        moving = (t % 70) < 50
        workout.speed = round(3.0 + 1.5 * (1 + math.sin(t / 20)), 1) if moving else 0.0
        workout.incline = int(3 + 3 * math.sin(t / 45))
        workout.set_heart_rate(int(110 + workout.speed * 8 + random.randint(-2, 2)))
        workout.tick()
        await asyncio.sleep(1)


async def csv_logger(workout, path):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as fh:
        writer = csv.writer(fh)
        if new:
            writer.writerow(["timestamp", "speed", "incline", "heart_rate", "distance", "moving_seconds"])
        while True:
            await asyncio.sleep(1)
            if workout.connected and workout.speed > 0:
                s = workout.snapshot()
                writer.writerow([time.strftime("%Y-%m-%dT%H:%M:%S"), s["speed"], s["incline"],
                                 s["heart_rate"], s["distance"], s["moving_seconds"]])
                fh.flush()


def make_app(workout, ble=None, faces=None, charger=None):
    clients = set()

    def page(name):
        async def handler(_request):
            resp = web.FileResponse(os.path.join(WEB, name))
            resp.headers["Cache-Control"] = "no-cache"
            return resp
        return handler

    content_types = {".webmanifest": "application/manifest+json", ".js": "text/javascript",
                     ".css": "text/css", ".apk": "application/vnd.android.package-archive",
                     ".ico": "image/x-icon", ".png": "image/png", ".json": "application/json"}

    async def static_file(request):
        name = request.match_info["name"]
        ext = os.path.splitext(name)[1]
        path = os.path.join(WEB, name)
        if ext not in content_types or not os.path.isfile(path):
            raise web.HTTPNotFound()
        resp = web.FileResponse(path)
        resp.content_type = content_types[ext]
        if ext in (".js", ".css", ".webmanifest", ".json"):
            resp.headers["Cache-Control"] = "no-cache"
        if ext == ".apk":
            resp.headers["Content-Disposition"] = f'attachment; filename="{name}"'
        return resp

    def need_store():
        if not workout.store:
            raise web.HTTPConflict(text="Run history is off (start with --db).")
        return workout.store

    def parse_user(data):
        name = str(data.get("name", "")).strip()
        if not name:
            raise web.HTTPBadRequest(text="Name is required.")

        def num(key, cast=float):
            v = data.get(key)
            if v in (None, ""):
                return None
            try:
                return cast(v)
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text=f"{key} must be a number.")

        sex = data.get("sex") if data.get("sex") in ("male", "female") else None
        return {"name": name[:60], "weight_kg": num("weight_kg"), "height_cm": num("height_cm"),
                "age": num("age", int), "sex": sex}

    defaults = {"screen_timeout_min": 5, "battery_low": 50, "battery_high": 75}

    def current_settings():
        out = dict(defaults)
        if workout.store:
            for key in defaults:
                v = workout.store.get_setting(key)
                if v:
                    out[key] = int(v)
        return out

    if charger:
        charger.levels = lambda: (current_settings()["battery_low"], current_settings()["battery_high"])
        if workout.store:
            charger.get_device = lambda: workout.store.get_setting("charger_device")
            charger.set_device = lambda device: workout.store.set_setting("charger_device", device)
        else:
            chosen = {}
            charger.get_device = lambda: chosen.get("device")
            charger.set_device = lambda device: chosen.update(device=device)

    async def settings_get(_request):
        return web.json_response(current_settings())

    async def settings_set(request):
        store = need_store()
        data = await request.json()
        if "screen_timeout_min" in data:
            try:
                minutes = int(data["screen_timeout_min"])
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text="screen_timeout_min must be a whole number.")
            if not 1 <= minutes <= 1440:
                raise web.HTTPBadRequest(text="screen_timeout_min must be between 1 and 1440.")
            store.set_setting("screen_timeout_min", str(minutes))
        if "battery_low" in data or "battery_high" in data:
            cur = current_settings()
            try:
                low = int(data.get("battery_low", cur["battery_low"]))
                high = int(data.get("battery_high", cur["battery_high"]))
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text="Battery levels must be whole numbers.")
            if not 5 <= low <= high - 5 or high > 100:
                raise web.HTTPBadRequest(text="Use a low level of at least 5% and a high level at least 5% above it.")
            store.set_setting("battery_low", str(low))
            store.set_setting("battery_high", str(high))
        return web.json_response(current_settings())

    async def tablet_report(request):
        """The Android app's battery report: {"battery": 63, "charging": true}."""
        data = await request.json()
        try:
            level = int(data["battery"])
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="battery must be a number.")
        if charger:
            await charger.report(level, bool(data.get("charging")), data.get("device"), data.get("name"))
        return web.json_response(charger.status() if charger else {"configured": False})

    async def charger_device(request):
        """{"device": "<ANDROID_ID>"}: the device whose battery the charger follows."""
        if not charger:
            raise web.HTTPConflict()
        device = str((await request.json()).get("device") or "").strip()
        if not device:
            raise web.HTTPBadRequest(text="device is required.")
        charger.set_device(device)
        charger.level = charger.charging = None
        charger.reported = 0.0
        log.info("Tablet charger now follows %s.", charger.names.get(device, device))
        return web.json_response(charger.status())

    async def charger_status(_request):
        return web.json_response(charger.status() if charger else {"configured": False})

    async def users_api(_request):
        if not workout.store:
            return web.json_response({"history": False, "users": [], "active_id": None, "faces": False})
        return web.json_response({"history": True, "users": workout.store.list_users(),
                                  "active_id": workout.user["id"] if workout.user else None,
                                  "faces": faces is not None})

    async def face_signature(request):
        if faces is None:
            raise web.HTTPConflict(text="Face recognition isn't available on this server.")
        data = await request.read()
        try:
            return await asyncio.get_running_loop().run_in_executor(None, faces.signature, data)
        except ValueError:
            raise web.HTTPBadRequest(text="Send a JPEG or PNG photo.")

    async def face_add(request):
        """Body: one photo. Saves the signature of the face in it to the user."""
        store = need_store()
        user_id = int(request.match_info["user_id"])
        if not store.get_user(user_id):
            raise web.HTTPNotFound()
        sig = await face_signature(request)
        if sig is not None:
            store.add_face(user_id, sig.tobytes())
        count = sum(1 for uid, _ in store.faces() if uid == user_id)
        return web.json_response({"face": sig is not None, "count": count})

    async def face_clear(request):
        need_store().clear_faces(int(request.match_info["user_id"]))
        return web.json_response({"ok": True})

    async def identify(request):
        """Body: one photo. Returns the user whose face it matches, if any."""
        store = need_store()
        sig = await face_signature(request)
        match = faces.best_match(sig, store.faces()) if sig is not None else None
        user = store.get_user(match[0]) if match else None
        if user:
            log.info("Face matches %s (%.2f).", user["name"], match[1])
        return web.json_response({
            "face": sig is not None,
            "match": {"id": user["id"], "name": user["name"], "score": round(match[1], 3)} if user else None,
        })

    async def user_create(request):
        user = need_store().save_user(parse_user(await request.json()))
        return web.json_response(user)

    async def user_update(request):
        store = need_store()
        user_id = int(request.match_info["user_id"])
        if not store.get_user(user_id):
            raise web.HTTPNotFound()
        user = store.save_user(parse_user(await request.json()), user_id)
        if workout.user and workout.user["id"] == user_id:
            workout.user = user
        return web.json_response(user)

    async def user_delete(request):
        store = need_store()
        user_id = int(request.match_info["user_id"])
        if workout.user and workout.user["id"] == user_id:
            workout.set_user(None)
        store.delete_user(user_id)
        return web.json_response({"ok": True})

    async def user_activate(request):
        store = need_store()
        data = await request.json()
        user = store.get_user(data.get("id")) if data.get("id") is not None else None
        if data.get("id") is not None and not user:
            raise web.HTTPNotFound()
        workout.set_user(user)
        return web.json_response({"ok": True, "active_id": user["id"] if user else None})

    async def debug_state(_request):
        return web.json_response({
            "connected": workout.connected,
            "model": None if ble is None or ble.model is None else f"0x{ble.model:02x}",
            "commands": DEBUG_COMMANDS,
            "packets": list(ble.packet_log) if ble else [],
        })

    async def debug_send(request):
        cmd = next((c for c in DEBUG_COMMANDS if c["id"] == request.match_info["cmd"]), None)
        if cmd is None:
            raise web.HTTPNotFound()
        if ble is None:
            return web.json_response({"ok": False, "error": "no treadmill in demo mode"}, status=409)
        try:
            await ble.send_debug(cmd["hex"])
        except Exception as exc:  # noqa: BLE001
            return web.json_response({"ok": False, "error": str(exc)}, status=409)
        return web.json_response({"ok": True})

    async def runs_api(_request):
        if not workout.store:
            return web.json_response({"history": False, "runs": []})
        return web.json_response({"history": True, "runs": workout.store.list_runs()})

    async def run_samples(request):
        if not workout.store:
            raise web.HTTPNotFound()
        return web.json_response(workout.store.samples(int(request.match_info["run_id"])))

    async def run_move(request):
        """{"user_id": 3} (or null for no runner)."""
        store = need_store()
        run_id = int(request.match_info["run_id"])
        if run_id == workout.run_id:
            return web.json_response({"ok": False, "error": "run in progress"}, status=409)
        user_id = (await request.json()).get("user_id")
        if user_id is not None and not store.get_user(user_id):
            raise web.HTTPNotFound(text="No such user.")
        if not store.move_run(run_id, user_id):
            raise web.HTTPNotFound()
        return web.json_response({"ok": True})

    async def run_delete(request):
        if not workout.store:
            raise web.HTTPNotFound()
        run_id = int(request.match_info["run_id"])
        if run_id == workout.run_id:
            return web.json_response({"ok": False, "error": "run in progress"}, status=409)
        workout.store.delete(run_id)
        return web.json_response({"ok": True})

    async def state(_request):
        # The Android overlay reads the screen timeout from here too.
        return web.json_response(dict(workout.snapshot(), **current_settings()))

    async def end_run(_request):
        workout.end_run()
        return web.json_response({"ok": True})

    async def ws_handler(request):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        clients.add(ws)
        try:
            await ws.send_str(json.dumps(workout.snapshot()))
            async for _ in ws:
                pass
        finally:
            clients.discard(ws)
        return ws

    async def broadcaster(_app):
        async def loop():
            while True:
                await asyncio.sleep(1)
                workout.tick()
                try:
                    workout.record_sample()
                except sqlite3.Error as exc:
                    log.warning("Couldn't save sample: %s", exc)
                msg = json.dumps(workout.snapshot())
                for ws in list(clients):
                    try:
                        await ws.send_str(msg)
                    except Exception:  # noqa: BLE001
                        clients.discard(ws)
        task = asyncio.create_task(loop())
        yield
        task.cancel()

    app = web.Application(client_max_size=8 * 1024 * 1024)  # room for photos
    app.router.add_get("/", page("index.html"))
    app.router.add_get("/runs", page("runs.html"))
    app.router.add_get("/users", page("users.html"))
    app.router.add_get("/debug", page("debug.html"))
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/end", end_run)
    app.router.add_get("/api/debug", debug_state)
    app.router.add_post("/api/debug/{cmd}", debug_send)
    app.router.add_get("/api/runs", runs_api)
    app.router.add_get("/api/runs/{run_id:\\d+}/samples", run_samples)
    app.router.add_delete("/api/runs/{run_id:\\d+}", run_delete)
    app.router.add_put("/api/runs/{run_id:\\d+}", run_move)
    app.router.add_get("/api/settings", settings_get)
    app.router.add_post("/api/settings", settings_set)
    app.router.add_get("/api/users", users_api)
    app.router.add_post("/api/users", user_create)
    app.router.add_put("/api/users/{user_id:\\d+}", user_update)
    app.router.add_delete("/api/users/{user_id:\\d+}", user_delete)
    app.router.add_post("/api/users/active", user_activate)
    app.router.add_post("/api/users/{user_id:\\d+}/face", face_add)
    app.router.add_delete("/api/users/{user_id:\\d+}/face", face_clear)
    app.router.add_post("/api/identify", identify)
    app.router.add_post("/api/tablet", tablet_report)
    app.router.add_get("/api/charger", charger_status)
    app.router.add_post("/api/charger/device", charger_device)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/{name:[A-Za-z0-9._-]+}", static_file)
    app.cleanup_ctx.append(broadcaster)
    return app


async def scan_only():
    from bleak import BleakScanner

    print("Scanning 10s ...")
    found = await BleakScanner.discover(timeout=10, return_adv=True)
    for dev, adv in sorted(found.values(), key=lambda x: -x[1].rssi):
        tag = "  <-- Echelon service" if SERVICE_UUID in [u.lower() for u in adv.service_uuids] else ""
        print(f"{dev.address}  rssi={adv.rssi:4d}  {dev.name or adv.local_name or '?'}{tag}")


async def main_async(args):
    store = None
    if args.db:
        store = RunStore(args.db)
        log.info("Saving runs to %s", args.db)
    workout = Workout(metric=args.metric, store=store, idle_timeout=args.idle_timeout)
    ble = None
    if not args.demo:
        ble = StrideBLE(workout, args.address, args.name, args.debug, args.protocol,
                        args.disconnect_on_exit)
    faces = FaceEngine.load(args.face_models) if store else None
    charger = Charger(args.ha_url, args.ha_token, args.ha_switch, lambda: (50, 75))
    if charger.configured:
        log.info("Tablet charger: %s through Home Assistant at %s.", args.ha_switch, args.ha_url)
    # No per-request access log: the dashboard and the tablet poll /api/state
    # about once a second, which was most of the container's log output.
    runner = web.AppRunner(make_app(workout, ble, faces, charger), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, args.host, args.port).start()
    log.info("Echelon Monitor version %s%s", APP_VERSION[:7],
             f" (built {APP_BUILD_DATE})" if APP_BUILD_DATE else "")
    log.info("Dashboard: http://%s:%d/", "localhost" if args.host in ("0.0.0.0", "") else args.host, args.port)

    tasks = []
    if args.demo:
        tasks.append(asyncio.create_task(demo_loop(workout)))
    else:
        tasks.append(asyncio.create_task(ble.run_forever()))
    if args.csv:
        tasks.append(asyncio.create_task(csv_logger(workout, args.csv)))
    if charger.configured:
        tasks.append(asyncio.create_task(charger.watch()))

    # docker stop sends SIGTERM, which a Python PID 1 otherwise ignores until
    # it's SIGKILLed. Cancel the tasks instead so BleakClient disconnects
    # cleanly and the treadmill is free for the next run.
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, lambda s=sig: (log.info("Got %s, disconnecting...", s.name),
                                                        [t.cancel() for t in tasks]))
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        pass
    finally:
        workout.end_run()
        await runner.cleanup()
        log.info("Stopped.")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--address", help="treadmill BLE MAC address (or macOS UUID); default: scan")
    p.add_argument("--name", default="STRIDE", help="text the BLE name must contain (default: STRIDE)")
    p.add_argument("--host", default="0.0.0.0", help="web server bind address")
    p.add_argument("--port", type=int, default=8080, help="web server port (default 8080)")
    p.add_argument("--protocol", choices=["auto", "generic", "stride4"], default="auto",
                   help="init sequence/speed decoding; auto picks stride4 only for names starting STRIDE4")
    p.add_argument("--metric", action="store_true", help="treadmill reports km/h instead of mph")
    p.add_argument("--db", help="SQLite file to save runs in (enables the runs page)")
    p.add_argument("--idle-timeout", type=int, default=180,
                   help="end a run after this many seconds without movement (default 180)")
    p.add_argument("--face-models", default=os.path.join(HERE, "models"),
                   help="folder with the YuNet and SFace face models (face recognition is off without them)")
    p.add_argument("--ha-url", default=os.environ.get("HA_URL"),
                   help="Home Assistant URL, e.g. http://192.168.1.10:8123 (or HA_URL), for the tablet charger")
    p.add_argument("--ha-token", default=os.environ.get("HA_TOKEN"),
                   help="Home Assistant long-lived access token (better passed as HA_TOKEN)")
    p.add_argument("--ha-switch", default=os.environ.get("HA_SWITCH"),
                   help="entity (or comma-separated entities) powering the tablet's charger, "
                        "e.g. switch.tablet_charger (or HA_SWITCH)")
    p.add_argument("--csv", help="also append per-second samples to this CSV file")
    p.add_argument("--demo", action="store_true", help="generate fake data (no treadmill needed)")
    p.add_argument("--scan", action="store_true", help="list nearby BLE devices and exit")
    p.add_argument("--disconnect-on-exit", action="store_true",
                   help="drop the Bluetooth link on shutdown (by default it's left to BlueZ so a "
                        "restart can reuse it)")
    p.add_argument("--debug", action="store_true", help="log raw BLE packets")
    args = p.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if not args.debug:
        for handler in logging.getLogger().handlers:
            handler.addFilter(RepeatFilter())
    # bleak's own debug output repeats every write; keep it quiet either way.
    logging.getLogger("bleak").setLevel(logging.WARNING)
    try:
        asyncio.run(scan_only() if args.scan else main_async(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
