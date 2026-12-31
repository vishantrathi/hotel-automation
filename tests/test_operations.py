import concurrent.futures as cf
import unittest
from unittest.mock import patch

from manager import ApiError, Manager, State
from rules import choose, classify, mins, reply_text, room_requirements


def room(number, kind="single", occupied=None, clean=True, cleaner=False):
    return {"room": number, "floor": number // 100, "type": kind,
            "occupied_by": occupied, "clean": clean, "cleaner_inside": cleaner}


def booking(kind="single", comment="", step_free=False):
    return {"room_type": kind, "comment": comment, "step_free": step_free}


def event(eid, kind, data, at="10:00"):
    return {"event_id": eid, "type": kind, "data": data, "occurred_at": at}


class RoomRulesTests(unittest.TestCase):
    def test_floor_bounds(self):
        self.assertEqual(room_requirements(booking(comment="Nothing above the second floor")), (0, 1, 2))
        self.assertEqual(room_requirements(booking(comment="Floor 3 or higher please")), (0, 3, 4))
        self.assertEqual(room_requirements(booking(comment="Second floor only")), (0, 2, 2))
        self.assertEqual(room_requirements(booking(step_free=True)), (0, 1, 1))

    def test_suitability_and_room_state(self):
        rooms = [room(101, clean=False), room(102, occupied="X"),
                 room(103, "double"), room(201), room(104, "double", cleaner=True)]
        self.assertEqual(choose(booking(step_free=True), rooms)["room"], 103)
        self.assertEqual(choose(booking(), rooms)["room"], 201)
        self.assertIsNone(choose(booking("family"), rooms))
        self.assertIsNone(choose(booking(step_free=True), rooms, {103}))

    def test_comment_can_require_upgrade(self):
        rooms = [room(201), room(203, "double"), room(205, "family")]
        self.assertEqual(choose(booking(comment="My partner is joining me"), rooms)["room"], 203)
        self.assertEqual(choose(booking(comment="We need a family room"), rooms)["room"], 205)

    def test_time_formats(self):
        self.assertEqual(mins("7:05pm"), 19 * 60 + 5)
        self.assertEqual(mins("12:15am"), 15)
        self.assertEqual(mins("16:44"), 1004)


class MessageTests(unittest.TestCase):
    def test_refund_and_safety_escalate_without_promise(self):
        s = State()
        s.event(event("a", "message.received",
                      {"message_id": "m", "booking_id": "b", "text": "I want a refund. There are sparks."}))
        action = next(a for a in s.plan([], 600, {}) if a[0] == "reply")
        self.assertTrue(action[3]["escalate"])
        self.assertTrue({"refund", "safety"} <= set(action[3]["topics"]))
        self.assertIn("cannot approve", action[3]["text"])

    def test_noise_does_not_dispatch_repair(self):
        topics = classify("The people next door are shouting.")
        self.assertIn("noise", topics)
        self.assertNotIn("room_problem", topics)

    def test_room_fault_and_language(self):
        self.assertIn("room_problem", classify("There is no hot water."))
        self.assertIn("room_problem", classify("La ducha no funciona."))
        self.assertIn("safety", classify("There is a burning smell from the power socket."))

    def test_non_escalated_question(self):
        s = State()
        s.event(event("a", "message.received",
                      {"message_id": "m", "booking_id": "b", "text": "Is parking available?"}))
        action = next(a for a in s.plan([], 600, {}) if a[0] == "reply")
        self.assertFalse(action[3]["escalate"])


class SchedulerTests(unittest.TestCase):
    def test_notice_moves_correct_sources_and_cleans_after_vacancy(self):
        s = State()
        s.merge_report([{"booking_id": "a", **booking("family")},
                        {"booking_id": "b", **booking("family")}])
        s.notice("Rooms 105 and 205 must be empty and clean at 12:15 and stay that way for one hour. Guests in those rooms need to be moved.")
        rooms = [room(105, "family", "a"), room(205, "family", "b"),
                 room(305, "family"), room(405, "family")]
        moves = [a for a in s.plan(rooms, 660, {}) if a[0] == "move"]
        self.assertEqual({a[3]["booking_id"] for a in moves}, {"a", "b"})
        self.assertEqual({a[3]["room"] for a in moves}, {305, 405})
        rooms = [room(105, "family", clean=False), room(205, "family", clean=False),
                 room(305, "family", "a"), room(405, "family", "b")]
        cleans = [a[3]["room"] for a in s.plan(rooms, 700, {}) if a[0] == "clean"]
        self.assertEqual(set(cleans), {105, 205})
        s.update("c", booking("family"))
        s.event(event("z", "guest.arrived", {"booking_id": "c"}, "12:30"))
        self.assertFalse(any(a[0] == "assign" for a in s.plan(rooms, 750, {})))

    def test_new_day_has_no_prior_blocks(self):
        old = State()
        old.notice("Room 101 is out of service until 15:00.")
        self.assertIn(101, old.blocked_until)
        self.assertEqual(State().blocked_until, {})

    def test_notice_and_arrivals_and_messages_run_together(self):
        s = State()
        s.notice("Room 105 must be empty and clean at 12:15 for one hour.")
        s.update("a", booking())
        s.event(event("1", "guest.arrived", {"booking_id": "a"}))
        s.event(event("2", "message.received", {"message_id": "m", "booking_id": "a", "text": "Hello?"}))
        actions = s.plan([room(101), room(105, "family", clean=False)], 600, {})
        self.assertEqual({a[0] for a in actions}, {"assign", "reply", "clean"})
        self.assertEqual(next(a for a in actions if a[0] == "assign")[3]["room"], 101)

    def test_stale_report_cannot_erase_changes(self):
        s = State()
        s.event(event("1", "booking.changed", {"booking_id": "a", "changes": {"step_free": True}}))
        s.merge_report([{"booking_id": "a", **booking()}])
        self.assertTrue(s.bookings["a"]["step_free"])

    def test_duplicate_and_out_of_order_events(self):
        s = State()
        arrival = event("a", "guest.arrived", {"booking_id": "b"})
        s.event(arrival)
        s.event(arrival)
        s.event(event("b", "booking.cancelled", {"booking_id": "b"}))
        s.event(event("c", "booking.created", {"booking_id": "b", **booking(), "status": "expected"}))
        s.event(event("d", "guest.arrived", {"booking_id": "b"}))
        self.assertNotIn("b", s.arrivals)
        self.assertEqual(s.bookings["b"]["status"], "cancelled")

    def test_expired_arrival_is_never_assigned(self):
        s = State()
        s.update("a", booking())
        s.event(event("1", "guest.arrived", {"booking_id": "a"}, "10:00"))
        self.assertFalse(any(a[0] == "assign" for a in s.plan([room(101)], 630, {})))

    def test_pending_reserves_rooms_and_staff(self):
        s = State()
        s.update("a", booking())
        s.event(event("1", "guest.arrived", {"booking_id": "a"}))
        rooms = [room(101), room(102, clean=False), room(103, "double", clean=False),
                 room(104, "double", occupied="b", clean=False)]
        pending = {("assign", ("z", 101)): None, ("clean", 102): None}
        actions = s.plan(rooms, 600, pending)
        self.assertFalse(any(a[0] == "assign" for a in actions))
        self.assertEqual([a[3]["room"] for a in actions if a[0] == "clean"], [103])

    def test_repair_single_worker(self):
        s = State()
        s.repairs = {"a": 590, "b": 595}
        rooms = [room(101, occupied="a"), room(102, occupied="b")]
        self.assertEqual(len([a for a in s.plan(rooms, 600, {}) if a[0] == "repair"]), 1)
        s.repair_until = 645
        self.assertFalse(any(a[0] == "repair" for a in s.plan(rooms, 600, {})))

    def test_scarce_accessible_room_protected(self):
        s = State()
        s.update("a", booking())
        s.update("b", booking(step_free=True))
        for bid in ("a", "b"):
            s.event(event(bid, "guest.arrived", {"booking_id": bid}))
        actions = [a for a in s.plan([room(101), room(201)], 600, {}) if a[0] == "assign"]
        self.assertEqual({a[3]["booking_id"]: a[3]["room"] for a in actions}, {"a": 201, "b": 101})


class ManualPool:
    def __init__(self):
        self.calls = []
    def submit(self, fn, *args):
        future = cf.Future()
        self.calls.append((fn, args, future))
        return future
    def shutdown(self, **kwargs):
        pass


class AsyncTests(unittest.TestCase):
    def test_room_failure_does_not_pause_messages_or_notice(self):
        class FakeClient:
            clock = 600
            def request(self, *args):
                raise AssertionError("No network in offline tests")
        m = Manager(FakeClient())
        m.pool.shutdown()
        m.reports.shutdown()
        m.pool = ManualPool()
        m.reports = ManualPool()
        m.next_report = float("inf")
        m.tick()
        m.event_job.set_result({"next": 2, "events": [
            event("1", "notice", {"text": "Room 105 must be empty and clean at 12:15 for one hour."}),
            event("2", "message.received", {"message_id": "m", "booking_id": "a", "text": "Hello?"})]})
        m.room_job[0].set_exception(ApiError(503, "unavailable"))
        m.tick()
        self.assertIn(105, m.state.blocked_until)
        self.assertIn(("reply", "m"), m.pending)
        self.assertEqual(m.state.cursor, 2)

    def test_stale_room_snapshot_is_discarded(self):
        class FakeClient:
            clock = 600
            def request(self, *args):
                raise AssertionError("No network in offline tests")
        m = Manager(FakeClient())
        m.pool.shutdown()
        m.reports.shutdown()
        m.pool = ManualPool()
        m.reports = ManualPool()
        m.next_report = float("inf")
        m.tick()
        m.generation += 1
        m.room_job[0].set_result({"rooms": [room(101)]})
        m.poll_inputs()
        self.assertEqual(m.rooms, [])

class ControlTests(unittest.TestCase):
    def test_control_is_local_and_validated(self):
        s = State()
        s.control({"action": "block", "rooms": [101], "until": "17:30", "move": True, "clean": True})
        self.assertEqual(s.blocked_until[101], 1050)
        self.assertIn(101, s.move_sources)
        self.assertIn(101, s.clean_sources)
        s.control({"action": "unblock", "rooms": [101]})
        self.assertNotIn(101, s.blocked_until)
        with self.assertRaises(ValueError):
            s.control({"action": "block", "rooms": [999], "until": "17:30"})
        with self.assertRaises(ValueError):
            s.control({"action": "cleaners", "count": 3})

    def test_old_control_session_is_ignored(self):
        import json
        import tempfile
        from pathlib import Path
        class FakeClient:
            clock = 0
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "control.json"
            path.write_text(json.dumps({"session": "old", "commands": [
                {"id": "1", "action": "block", "rooms": [101], "until": "17:30"}]}))
            m = Manager(FakeClient(), path)
            try:
                m.poll_control()
                self.assertEqual(m.state.blocked_until, {})
            finally:
                m.reports.shutdown()
                m.pool.shutdown()

    def test_created_event_preserves_newer_change(self):
        s = State()
        s.event(event("1", "booking.changed", {"booking_id": "b", "changes": {"step_free": True}}))
        s.event(event("2", "booking.created", {"booking_id": "b", **booking()}))
        self.assertTrue(s.bookings["b"]["step_free"])


if __name__ == "__main__":
    unittest.main()
