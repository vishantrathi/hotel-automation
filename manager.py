"""Hotel operations agent. All run-specific state lives in memory."""
import argparse
import concurrent.futures as cf
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import uuid
import urllib.error
import urllib.request

from rules import choose, classify, mins, reply_text

BASE = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
LOG = logging.getLogger("hotel")
ROOT = Path(__file__).resolve().parent


def load_key():
    key = os.environ.get("HOTEL_API_KEY", "").strip()
    if key:
        return key
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("HOTEL_API_KEY="):
                key = line.split("=", 1)[1].strip().strip("\"'")
                if key:
                    return key
    raise SystemExit("Set HOTEL_API_KEY in the environment or in .env.")


class ApiError(Exception):
    def __init__(self, code, detail):
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}")


class Client:
    """One shared rate limiter for reads and writes across all workers."""
    def __init__(self, key):
        self.key = key
        self.lock = threading.Lock()
        self.next_start = 0.0
        self.clock = 0

    def request(self, path, body=None):
        with self.lock:
            time.sleep(max(0, self.next_start - time.monotonic()))
            self.next_start = time.monotonic() + 0.28
        req = urllib.request.Request(
            BASE + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": "Bearer " + self.key,
                     "Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            raise ApiError(exc.code, exc.read().decode(errors="replace")[:400]) from exc
        except (OSError, ValueError, urllib.error.URLError) as exc:
            raise ApiError(0, str(exc)) from exc
        if "hotel_time" in result:
            with self.lock:
                self.clock = max(self.clock, mins(result["hotel_time"]))
        return result


class State:
    """A fresh instance is created for every hotel day."""
    def __init__(self):
        self.cursor = 0
        self.seen = set()
        self.bookings = {}
        self.overrides = {}
        self.arrivals = {}
        self.terminal = set()
        self.messages = {}
        self.replied = set()
        self.repairs = {}
        self.repair_until = 0
        self.clean_until = {}
        self.dirty_since = {}
        self.blocked_until = {}
        self.move_sources = set()
        self.clean_sources = set()
        self.cleaners = 2

    def update(self, bid, fields):
        self.overrides.setdefault(bid, {}).update(fields)
        self.bookings.setdefault(bid, {"booking_id": bid}).update(fields)

    def merge_report(self, rows):
        for row in rows:
            bid = row["booking_id"]
            self.bookings[bid] = {**row, **self.overrides.get(bid, {})}

    def event(self, event):
        eid = event.get("event_id")
        if eid and eid in self.seen:
            return
        if eid:
            self.seen.add(eid)
        typ, data = event.get("type"), event.get("data") or {}
        bid = data.get("booking_id")
        when = mins(event.get("occurred_at"))
        LOG.info("Event %s %s", eid, typ)
        if typ == "booking.created" and bid:
            fields = dict(data)
            if bid in self.terminal:
                fields.pop("status", None)
            self.update(bid, {**fields, **self.overrides.get(bid, {})})
        elif typ == "booking.changed" and bid:
            fields = data.get("changes", data.get("changed", data))
            if isinstance(fields, dict):
                self.update(bid, fields)
        elif typ in ("booking.cancelled", "guest.checked_out") and bid:
            self.terminal.add(bid)
            self.arrivals.pop(bid, None)
            self.update(bid, {"status": "cancelled" if typ == "booking.cancelled" else "checked_out"})
            if typ == "guest.checked_out" and data.get("room"):
                self.dirty_since[data["room"]] = when
        elif typ == "guest.arrived" and bid and bid not in self.terminal:
            self.arrivals.setdefault(bid, when)
            self.update(bid, {"status": "arrived"})
        elif typ == "message.received":
            mid = data.get("message_id")
            if mid and mid not in self.replied:
                self.messages[mid] = data
                from rules import classify
                if bid and "room_problem" in classify(data.get("text", "")):
                    self.repairs.setdefault(bid, when)
        elif typ == "cleaning.finished":
            self.clean_until.pop(data.get("room"), None)
            self.dirty_since.pop(data.get("room"), None)
        elif typ == "notice":
            text = data.get("text", "")
            LOG.warning("NOTICE: %s", text)
            self.notice(text)
        # A historical repair.finished must not clear a currently active job.

    def notice(self, text):
        """Apply explicit room closures and staffing limits without blocking the loop."""
        s = text.lower()
        closure = re.search(r"must be empty|out of service|do not (?:use|assign)|clos(?:ed|ure)|blocked|unavailable", s)
        if closure:
            sources = {int(x) for x in re.findall(r"\b[1-4]0[1-5]\b", s)}
            times = re.findall(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", s)
            hours = re.search(r"(\d+)\s*hours?", s)
            duration = int(hours[1]) if hours else (1 if re.search(r"one hour|an hour", s) else 0)
            # "until" gives an end time. Otherwise use deadline plus duration.
            if times and re.search(r"until|through", s):
                until = mins(times[-1])
            elif times and duration:
                until = mins(times[0]) + duration * 60
            else:
                until = 24 * 60
            for room in sources:
                self.blocked_until[room] = until
            if re.search(r"must be empty|move .*guests|guests .*mov|relocat|out of service", s):
                self.move_sources.update(sources)
            if re.search(r"clean", s):
                self.clean_sources.update(sources)
        m = re.search(r"(\d+)\s+cleaners?\s+(?:are |is )?(?:available|on duty)", s)
        if m:
            self.cleaners = min(2, int(m[1]))
        elif re.search(r"one cleaner (?:is )?(?:unavailable|off sick|absent)", s):
            self.cleaners = 1

    def control(self, command):
        """Apply a validated operator command without interrupting polling."""
        action = command.get("action")
        if action in ("block", "unblock"):
            rooms = command.get("rooms", [])
            if not rooms or any(type(r) is not int or r // 100 not in range(1, 5)
                                or r % 100 not in range(1, 6) for r in rooms):
                raise ValueError("Invalid room numbers")
            if action == "unblock":
                for r in rooms:
                    self.blocked_until.pop(r, None)
                    self.move_sources.discard(r)
                    self.clean_sources.discard(r)
                return
            until = command.get("until", "")
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", until):
                raise ValueError("Use HH:MM for the end time")
            for r in rooms:
                self.blocked_until[r] = mins(until)
                if command.get("move"):
                    self.move_sources.add(r)
                if command.get("clean"):
                    self.clean_sources.add(r)
        elif action == "cleaners":
            count = command.get("count")
            if type(count) is not int or not 0 <= count <= 2:
                raise ValueError("Cleaner count must be 0, 1, or 2")
            self.cleaners = count
        else:
            raise ValueError("Unknown control action")

    def plan(self, rooms, now, pending):
        """Return independent actions. Pending actions reserve rooms and staff."""
        blocked = {r for r, end in self.blocked_until.items() if now < end}
        reserved = set()
        cleaning = {r for r, end in self.clean_until.items() if end > now}
        cleaning.update(r["room"] for r in rooms if r.get("cleaner_inside"))
        repair_pending = False
        for kind, ident in pending:
            if kind in ("assign", "move"):
                reserved.add(ident[1])
            if kind == "clean":
                cleaning.add(ident)
            if kind == "repair":
                repair_pending = True
        occupied = {r["occupied_by"] for r in rooms if r.get("occupied_by")}
        actions = []
        # Only explicitly closed rooms justify moving an existing guest.
        for source in sorted(self.move_sources & blocked):
            origin = next((r for r in rooms if r["room"] == source), None)
            if not origin or not origin.get("occupied_by"):
                continue
            bid = origin["occupied_by"]
            if any(k == "move" and ident[0] == bid for k, ident in pending):
                continue
            dest = choose(self.bookings.get(bid, {}), rooms, blocked | reserved | cleaning)
            if dest:
                room = dest["room"]
                reserved.add(room)
                actions.append(("move", (bid, room), "/assign", {"booking_id": bid, "room": room}))
        def arrival_priority(bid):
            b = self.bookings.get(bid, {})
            unavailable = blocked | reserved | cleaning
            choices = sum(choose(b, [r], unavailable) is not None for r in rooms)
            age = now - self.arrivals[bid]
            # Protect near-expiry arrivals, then allocate scarce rooms first.
            return (0 if age >= 25 else 1, choices if age < 25 else -age, self.arrivals[bid])

        for bid in sorted(self.arrivals, key=arrival_priority):
            if bid in occupied or bid in self.terminal:
                continue
            # The system marks unassigned guests lost after 30 hotel minutes.
            if now - self.arrivals[bid] >= 30:
                continue
            b = self.bookings.get(bid, {})
            if b.get("status") in ("lost", "cancelled", "checked_out", "no_show"):
                continue
            if any(k == "assign" and ident[0] == bid for k, ident in pending):
                continue
            dest = choose(b, rooms, blocked | reserved | cleaning)
            if dest:
                room = dest["room"]
                reserved.add(room)
                actions.append(("assign", (bid, room), "/assign", {"booking_id": bid, "room": room}))
        for mid, msg in sorted(self.messages.items(),
                               key=lambda item: not bool(set(classify(item[1].get("text", ""))) & {"safety", "refund"})):
            if ("reply", mid) in pending:
                continue
            topics = classify(msg.get("text", ""))
            actions.append(("reply", mid, "/reply", {"message_id": mid, "text": reply_text(topics),
                           "topics": topics, "escalate": bool(set(topics) & {"safety", "refund"})}))
        slots = max(0, self.cleaners - len(cleaning))
        def cleaning_priority(r):
            room = r["room"]
            hypothetical = {**r, "clean": True, "cleaner_inside": False}
            useful = any(choose(self.bookings.get(b, {}), [hypothetical]) is not None
                         for b in self.arrivals if now - self.arrivals[b] < 30)
            return (room not in self.clean_sources & blocked, not useful,
                    self.dirty_since.get(room, 6 * 60), room)

        for r in sorted(rooms, key=cleaning_priority):
            room = r["room"]
            if slots <= 0:
                break
            if room in cleaning or room in reserved or r.get("occupied_by") or r.get("clean"):
                continue
            if room in blocked and room not in self.clean_sources:
                continue
            cleaning.add(room)
            slots -= 1
            actions.append(("clean", room, "/clean", {"room": room}))
        if now >= self.repair_until and not repair_pending:
            for bid in sorted(self.repairs, key=self.repairs.get):
                room = next((r for r in rooms if r.get("occupied_by") == bid), None)
                if not room:
                    continue
                actions.append(("repair", bid, "/repair", {"room": room["room"]}))
                break
        return actions


class Manager:
    def __init__(self, client, control_file=None):
        self.client = client
        self.control_file = Path(control_file) if control_file else None
        self.session = uuid.uuid4().hex
        self.control_seen = set()
        if self.control_file:
            LOG.info("Control session %s (file %s)", self.session, self.control_file)
        self.state = State()
        self.pool = cf.ThreadPoolExecutor(max_workers=12)
        self.reports = cf.ThreadPoolExecutor(max_workers=1)
        self.report_job = None
        self.next_report = 0
        self.pending = {}
        self.retry_after = {}
        self.event_job = None
        self.room_job = None
        self.status_job = None
        self.next_status = 0
        self.rooms = []
        self.generation = 0
        self.stopped = False

    def read_report(self):
        first = self.client.request("/bookings")
        jobs = [self.pool.submit(self.client.request, f"/bookings?page={p}")
                for p in range(2, int(first.get("pages", 1)) + 1)]
        rows = list(first.get("bookings", []))
        for job in jobs:
            rows.extend(job.result().get("bookings", []))
        return rows

    def poll_report(self):
        if self.report_job and self.report_job.done():
            try:
                self.state.merge_report(self.report_job.result())
                self.next_report = time.monotonic() + 45
            except ApiError as exc:
                LOG.warning("Booking report failed %s", exc)
                self.next_report = time.monotonic() + 2
            self.report_job = None
        missing = any(not self.state.bookings.get(b, {}).get("room_type")
                      for b in self.state.arrivals)
        if missing:
            self.next_report = min(self.next_report, time.monotonic() + 2)
        if self.report_job is None and time.monotonic() >= self.next_report:
            self.report_job = self.reports.submit(self.read_report)

    def drain(self):
        for key, (job, body) in list(self.pending.items()):
            if not job.done():
                continue
            kind, ident = key
            del self.pending[key]
            # A mutation may have succeeded even if its response was lost.
            if kind in ("assign", "move", "clean", "repair"):
                self.generation += 1
                self.rooms = []
            try:
                result = job.result()
            except ApiError as exc:
                LOG.warning("%s %s failed %s", kind, ident, exc)
                if exc.code == 410:
                    self.stopped = True
                if kind == "reply" and exc.code in (400, 409) and re.search(r"already|replied|answered", exc.detail, re.I):
                    self.state.replied.add(ident)
                    self.state.messages.pop(ident, None)
                self.retry_after[key] = time.monotonic() + (3 if exc.code in (0, 503, 504) else 5)
                continue
            LOG.info("%s %s succeeded", kind, ident)
            if kind == "assign":
                self.state.arrivals.pop(ident[0], None)
            elif kind == "reply":
                self.state.replied.add(ident)
                self.state.messages.pop(ident, None)
            elif kind == "clean":
                self.state.clean_until[ident] = mins(result.get("ready_at")) or self.client.clock + 30
            elif kind == "repair":
                self.state.repair_until = mins(result.get("ready_at")) or self.client.clock + 45
                self.state.repairs.pop(ident, None)

    def poll_inputs(self):
        if self.status_job is not None and self.status_job.done():
            try:
                self.stopped = self.stopped or bool(self.status_job.result().get("finished"))
            except ApiError as exc:
                LOG.warning("Status poll failed %s", exc)
                self.stopped = self.stopped or exc.code == 410
            self.status_job = None
            self.next_status = time.monotonic() + 30
        if self.status_job is None and time.monotonic() >= self.next_status and not self.stopped:
            self.status_job = self.pool.submit(self.client.request, "/status")
        # Reads remain in flight while the scheduler handles completed work.
        if self.event_job is not None and self.event_job.done():
            try:
                ev = self.event_job.result()
                for event in ev.get("events", []):
                    self.state.event(event)
                self.state.cursor = ev.get("next", self.state.cursor)
                self.stopped = self.stopped or bool(ev.get("finished"))
            except ApiError as exc:
                LOG.warning("Event poll failed %s", exc)
                self.stopped = self.stopped or exc.code == 410
            self.event_job = None
        if self.room_job is not None and self.room_job[0].done():
            job, generation = self.room_job
            try:
                result = job.result()
                # Discard snapshots started before a local mutation completed.
                if generation == self.generation:
                    self.rooms = result["rooms"]
            except ApiError as exc:
                self.rooms = []
                LOG.warning("Room poll failed %s", exc)
                self.stopped = self.stopped or exc.code == 410
            self.room_job = None
        if self.event_job is None and not self.stopped:
            self.event_job = self.pool.submit(self.client.request, f"/events?after={self.state.cursor}")
        if self.room_job is None and not self.stopped:
            self.room_job = (self.pool.submit(self.client.request, "/rooms"), self.generation)

    def poll_control(self):
        if not self.control_file or not self.control_file.exists():
            return
        try:
            data = json.loads(self.control_file.read_text(encoding="utf-8"))
            if data.get("session") != self.session:
                return
            for cmd in data.get("commands", []):
                cid = cmd.get("id")
                if not cid or cid in self.control_seen:
                    continue
                try:
                    self.state.control(cmd)
                    LOG.info("Applied control %s", cid)
                except (ValueError, TypeError) as exc:
                    LOG.warning("Invalid control %s: %s", cid, exc)
                self.control_seen.add(cid)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            LOG.warning("Control file unreadable: %s", exc)

    def tick(self):
        self.drain()
        self.poll_control()
        self.poll_report()
        self.poll_inputs()
        now = self.client.clock
        if self.stopped or now >= 22 * 60:
            return True
        # Replies and notice processing continue even if a room read fails.
        for kind, ident, path, body in self.state.plan(self.rooms, now, self.pending):
            key = (kind, ident)
            if key in self.pending or time.monotonic() < self.retry_after.get(key, 0):
                continue
            self.pending[key] = (self.pool.submit(self.client.request, path, body), body)
        return False

    def run(self):
        try:
            while True:
                try:
                    if self.tick():
                        break
                except (ApiError, KeyError, ValueError) as exc:
                    LOG.warning("Polling failed %s", exc)
                    time.sleep(1)
                time.sleep(0.15)
        finally:
            self.reports.shutdown(wait=True)
            self.pool.shutdown(wait=True)
        LOG.info("Hotel day complete")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Run the hotel operations agent")
    parser.add_argument("--control-file", help="Optional local operator control JSON path")
    args = parser.parse_args()
    try:
        Manager(Client(load_key()), args.control_file).run()
    except KeyboardInterrupt:
        LOG.info("Stopped")
