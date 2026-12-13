#!/usr/bin/env python3
"""
fake_puv.py - a fake MaxSeat sensor box for testing the web and mobile apps.

It drives a pretend jeepney along the real Bugo -> Igpit road (C. M. Recto Avenue, about
21 km) and sends a reading to the website every few seconds, just like the Pi does:
passenger count, cabin temperature, humidity, GPS position, speed and place name.

Along the way it plays out the things you want to see in the apps:
  * passengers get on and off at stops
  * one OVERLOAD (more passengers than seats) between Kolambog and downtown
  * one cabin HEAT alert (27 C or more) a little after that
  * the jeep stops at stops (speed 0) and moves between them

Run it from any computer with Python 3 (nothing to install):

    python fake_puv.py --key YOUR_DEVICE_KEY
    python fake_puv.py --key YOUR_DEVICE_KEY --puv 2 --fast 10 --loop

Options:
    --key KEY     device key (same as SENSOR_API_KEY on Vercel). Or set MAXSEAT_DEVICE_KEY.
    --url URL     website (default https://maxseat-final.vercel.app)
    --puv N       which vehicle ID to move (default 1). Use a vehicle the real Pi is NOT running.
    --fast N      speed-up, 1 = real time (default 5: the 21 km trip takes about 10 minutes)
    --every S     seconds between readings (default 3)
    --loop        keep going: Bugo -> Igpit -> Bugo -> ...
    --calm        no overload and no heat alert (normal trip only)

Stop it any time with Ctrl+C.
"""
import argparse
import getpass
import json
import math
import os
import random
import sys
import time
import urllib.error
import urllib.request

HOT_C = 27.0   # cabin temperature that counts as very warm (same as the website)

# Bugo -> Igpit along C. M. Recto Avenue (from OpenStreetMap routing), a point every ~120 m
ROUTE = [
    (8.50745, 124.75465), (8.50681, 124.75371), (8.50496, 124.75381), (8.5039, 124.75359), (8.50272, 124.75265),
    (8.50188, 124.75164), (8.50036, 124.74985), (8.4995, 124.74907), (8.49849, 124.74839), (8.49754, 124.74773),
    (8.49628, 124.74671), (8.49534, 124.74577), (8.4943, 124.74465), (8.49355, 124.74385), (8.49264, 124.74286),
    (8.49185, 124.74199), (8.49091, 124.74098), (8.49007, 124.74007), (8.48927, 124.73917), (8.48861, 124.73824),
    (8.48733, 124.73635), (8.48669, 124.73547), (8.48589, 124.73426), (8.48525, 124.73323), (8.48462, 124.73225),
    (8.48406, 124.73132), (8.4834, 124.73039), (8.48272, 124.72953), (8.48193, 124.72846), (8.48124, 124.72747),
    (8.48062, 124.72656), (8.48003, 124.72562), (8.47947, 124.72456), (8.47892, 124.72352), (8.47835, 124.72243),
    (8.47775, 124.72115), (8.47716, 124.71984), (8.47642, 124.71828), (8.47586, 124.71711), (8.47535, 124.71605),
    (8.47475, 124.71491), (8.47409, 124.71378), (8.47343, 124.71289), (8.47269, 124.71207), (8.47198, 124.71118),
    (8.47137, 124.71021), (8.47088, 124.70914), (8.4705, 124.70791), (8.47015, 124.7063), (8.46987, 124.70524),
    (8.46965, 124.70402), (8.46977, 124.70286), (8.47024, 124.70178), (8.47079, 124.70063), (8.47144, 124.69926),
    (8.47198, 124.69812), (8.4725, 124.69705), (8.47307, 124.69584), (8.47358, 124.69477), (8.47416, 124.69356),
    (8.47468, 124.69243), (8.47487, 124.69132), (8.47483, 124.69009), (8.47477, 124.68873), (8.47472, 124.68748),
    (8.47455, 124.68629), (8.47434, 124.68496), (8.47417, 124.68381), (8.47424, 124.6826), (8.47444, 124.68153),
    (8.47538, 124.67995), (8.47621, 124.67874), (8.47693, 124.6776), (8.47756, 124.67644), (8.4781, 124.67547),
    (8.47937, 124.67324), (8.47996, 124.67211), (8.48067, 124.67071), (8.48119, 124.66968), (8.48162, 124.66853),
    (8.48211, 124.66699), (8.48255, 124.66533), (8.48292, 124.66397), (8.48319, 124.66281), (8.48347, 124.66164),
    (8.48374, 124.66052), (8.48406, 124.65917), (8.48445, 124.65761), (8.48471, 124.65646), (8.48497, 124.65536),
    (8.48521, 124.65425), (8.48566, 124.65214), (8.48589, 124.65106), (8.48623, 124.64954), (8.48653, 124.64787),
    (8.48678, 124.64675), (8.48711, 124.64557), (8.48753, 124.64428), (8.48812, 124.64243), (8.48855, 124.64109),
    (8.48894, 124.63986), (8.48958, 124.63809), (8.48993, 124.63699), (8.49039, 124.63556), (8.49087, 124.63451),
    (8.4915, 124.6336), (8.49242, 124.63278), (8.49493, 124.63137), (8.4959, 124.63085), (8.49691, 124.63028),
    (8.49805, 124.62967), (8.49918, 124.62905), (8.50037, 124.62839), (8.50152, 124.62776), (8.5026, 124.62719),
    (8.50354, 124.62651), (8.50422, 124.62556), (8.5046, 124.62445), (8.50462, 124.62313), (8.5046, 124.62197),
    (8.50457, 124.62073), (8.50452, 124.61954), (8.5045, 124.61843), (8.50446, 124.61726), (8.50442, 124.61587),
    (8.50434, 124.61366), (8.50432, 124.61231), (8.50417, 124.61082), (8.50408, 124.60969), (8.50399, 124.60858),
    (8.5039, 124.60749), (8.50381, 124.60628), (8.5037, 124.60489), (8.50356, 124.60342), (8.50344, 124.60206),
    (8.50338, 124.60084), (8.50333, 124.59955), (8.50326, 124.59826), (8.5032, 124.59665), (8.5033, 124.5942),
    (8.50449, 124.5932), (8.50524, 124.59241), (8.50631, 124.59125), (8.50714, 124.59037), (8.50789, 124.58957),
    (8.50863, 124.58879),
]

# Place names along the way (OpenStreetMap), by the route point where each one starts
PLACES = [
    (0, "Bugo"), (7, "C. M. Recto Avenue, Puerto"), (21, "C. M. Recto Avenue, Agusan"),
    (28, "C. M. Recto Avenue, Tablon"), (35, "C. M. Recto Avenue, Baloy"), (63, "C. M. Recto Avenue, Gusa"),
    (70, "C. M. Recto Avenue, Kolambog"), (84, "Lt. Vicente Alagar Street, Agora"),
    (91, "C. M. Recto Avenue, Barangay 24"), (98, "C. M. Recto Avenue, Barangay 17"),
    (112, "C. M. Recto Avenue, NHA"), (126, "Riverside"), (133, "C. M. Recto Avenue, Igpit, Opol"),
]

# Stops: (route point, how many usually get on, how many usually get off)
STOPS = [(0, 6, 0), (12, 3, 0), (21, 3, 1), (28, 2, 1), (45, 3, 2), (63, 4, 2), (77, 5, 2),
         (84, 4, 3), (98, 1, 7), (112, 2, 4), (126, 1, 4), (133, 0, 3), (len(ROUTE) - 1, 0, 99)]


def metres(a, b):
    r = 6371000.0
    la1, la2 = math.radians(a[0]), math.radians(b[0])
    dla, dlo = la2 - la1, math.radians(b[1] - a[1])
    h = math.sin(dla / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


class Trip:
    """One trip along ROUTE (or reversed), moved forward in small time steps."""

    def __init__(self, reverse, capacity, calm):
        self.pts = list(reversed(ROUTE)) if reverse else list(ROUTE)
        n = len(ROUTE) - 1
        flip = (lambda i: n - i) if reverse else (lambda i: i)
        self.flip = flip
        self.stops = sorted((flip(i), on, off) for i, on, off in STOPS)
        self.stops[0] = (0, 6, 0)
        self.stops[-1] = (n, 0, 99)
        self.cum = [0.0]
        for a, b in zip(self.pts, self.pts[1:]):
            self.cum.append(self.cum[-1] + metres(a, b))
        self.capacity = capacity
        self.calm = calm
        self.pos = 0.0               # metres from the start
        self.speed = 0.0             # km/h
        self.cruise = 30.0
        self.dwell = 20.0            # seconds left at the current stop
        self.stop_i = 0
        self.passengers = 0
        self.temp = 24.3
        self.humidity = 68.0
        self.overload_left = 0       # extra passengers squeezed in during the overload part
        self.heat = 0.0              # extra cabin heat during the heat alert part
        self.done = False
        self._board(self.stops[0])

    def _point_index(self):
        lo = 0
        while lo + 1 < len(self.cum) and self.cum[lo + 1] <= self.pos:
            lo += 1
        return lo

    def position(self):
        i = self._point_index()
        if i >= len(self.pts) - 1:
            lat, lng = self.pts[-1]
        else:
            seg = self.cum[i + 1] - self.cum[i] or 1.0
            f = (self.pos - self.cum[i]) / seg
            (a1, o1), (a2, o2) = self.pts[i], self.pts[i + 1]
            lat, lng = a1 + (a2 - a1) * f, o1 + (o2 - o1) * f
        jitter = 0.00003                                     # GPS wobble of a few metres
        return lat + random.uniform(-jitter, jitter), lng + random.uniform(-jitter, jitter)

    def place(self):
        i = self.flip(self._point_index())          # PLACES is in Bugo -> Igpit order
        name = PLACES[0][1]
        for start, n in PLACES:
            if i >= start:
                name = n
        return name

    def progress(self):
        return self.pos / self.cum[-1]

    def _board(self, stop):
        _, on, off = stop
        off_n = min(self.passengers, max(0, off + random.randint(-1, 1)) if off < 99 else self.passengers)
        on_n = 0 if on == 0 else max(0, on + random.randint(-1, 2))
        self.passengers = max(0, self.passengers - off_n)
        room = self.capacity - self.passengers
        self.passengers += min(on_n, max(0, room))           # a careful driver stops at full...
        f = self.progress()
        if not self.calm and 0.40 <= f < 0.60 and not self.overload_left:
            self.overload_left = random.randint(2, 4)         # ...this one squeezes in a few more
            self.passengers = self.capacity + self.overload_left
        elif self.overload_left and f >= 0.60:
            self.overload_left = 0
            self.passengers = min(self.passengers, self.capacity - random.randint(1, 4))

    def step(self, dt):
        """Move the jeep forward by dt seconds of trip time."""
        if self.done:
            return
        if self.dwell > 0:
            self.speed = 0.0
            self.dwell -= dt
            if self.dwell <= 0:
                if self.stop_i >= len(self.stops) - 1:
                    self.done = True
                    return
                self.cruise = random.uniform(22, 38)
        else:
            nxt_i = self.stops[self.stop_i + 1][0]
            to_next = self.cum[nxt_i] - self.pos
            want = 12.0 if to_next < 90 else self.cruise
            self.speed += max(-12.0, min(8.0, want - self.speed))   # speed up / slow down gently
            self.speed = max(5.0, self.speed)
            move = self.speed / 3.6 * dt
            if move >= to_next:                                   # reached the stop
                self.pos = self.cum[nxt_i]
                self.stop_i += 1
                self.dwell = random.uniform(12, 30)
                self.speed = 0.0
                self._board(self.stops[self.stop_i])
            else:
                self.pos += move
        # Cabin heat: more people = warmer. One heat alert a little after the overload part.
        f = self.progress()
        if not self.calm and 0.55 <= f < 0.68:
            self.heat = min(6.5, self.heat + 0.08 * dt)
        else:
            self.heat = max(0.0, self.heat - 0.06 * dt)
        target = 23.5 + 0.06 * self.passengers + self.heat
        self.temp += (target - self.temp) * min(1.0, 0.05 * dt) + random.uniform(-0.08, 0.08)
        self.humidity += random.uniform(-0.6, 0.6) + (70 - self.humidity) * 0.02
        self.humidity = max(55.0, min(85.0, self.humidity))


def post(url, key, body):
    req = urllib.request.Request(url + "/api/sensor", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Device-Key": key,
                                          "User-Agent": "MaxSeat-fake-sensor/1"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except (urllib.error.URLError, OSError) as e:
        return 0, {"error": str(e)}


def main():
    ap = argparse.ArgumentParser(description="Fake MaxSeat sensor box (see the top of this file).")
    ap.add_argument("--key", default=os.environ.get("MAXSEAT_DEVICE_KEY", ""))
    ap.add_argument("--url", default=os.environ.get("MAXSEAT_URL", "https://maxseat-final.vercel.app"))
    ap.add_argument("--puv", type=int, default=int(os.environ.get("MAXSEAT_PUV_ID", "1")))
    ap.add_argument("--fast", type=float, default=5.0)
    ap.add_argument("--every", type=float, default=3.0)
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--calm", action="store_true")
    a = ap.parse_args()
    url = a.url.rstrip("/")
    key = a.key or getpass.getpass("Device key (typing is hidden): ").strip()

    # First reading: parked at the Bugo terminal. Also tells us the vehicle's seat count.
    status, info = post(url, key, {"puv_id": a.puv, "passengers": 0, "temp": 24.0, "humidity": 68,
                                   "lat": ROUTE[0][0], "lng": ROUTE[0][1], "speed": "0 km/h",
                                   "loc_name": "Bugo"})
    if status == 401:
        sys.exit("Wrong device key. Use the same value as SENSOR_API_KEY in Vercel.")
    if status == 404:
        sys.exit(f"There is no vehicle with ID {a.puv}. Check the vehicle list on the website.")
    if status != 200:
        sys.exit(f"Could not reach {url} ({status or 'no connection'}): {info.get('error', '')}")
    capacity = int(info.get("capacity") or 20)
    print(f"Connected. Vehicle {a.puv} {info.get('plate', '')} has {capacity} seats.")
    print(f"Driving Bugo -> Igpit at {a.fast:g}x speed, a reading every {a.every:g} s. Ctrl+C to stop.\n")

    reverse = False
    try:
        while True:
            trip = Trip(reverse, capacity, a.calm)
            while not trip.done:
                for _ in range(10):                           # small steps for smooth movement
                    trip.step(a.every * a.fast / 10)
                lat, lng = trip.position()
                body = {"puv_id": a.puv, "passengers": trip.passengers, "temp": round(trip.temp, 1),
                        "humidity": round(trip.humidity), "lat": round(lat, 6), "lng": round(lng, 6),
                        "speed": f"{round(trip.speed)} km/h", "loc_name": trip.place()}
                status, _ = post(url, key, body)
                flags = []
                if trip.passengers > capacity:
                    flags.append("OVERLOAD")
                if trip.temp >= HOT_C:
                    flags.append("HEAT")
                print(f"{time.strftime('%H:%M:%S')}  {trip.place()[:38]:38}  "
                      f"{trip.passengers:2d}/{capacity} pax  {trip.temp:4.1f} C  {round(trip.speed):2d} km/h  "
                      f"{'sent' if status == 200 else 'NOT SENT (' + str(status) + ')'}  {' '.join(flags)}")
                time.sleep(a.every)
            if not a.loop:
                break
            reverse = not reverse
            print("\nTurning around...\n")
        print("\nTrip done. The vehicle stays at its last spot on the map.")
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
