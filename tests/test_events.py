import io
import json
import unittest

from factory.events import make_event, validate_event, write_event


class _BrokenStream:
    def write(self, _value):
        raise OSError("sink unavailable")

    def flush(self):
        raise AssertionError("flush must not follow a failed write")


class EventTests(unittest.TestCase):
    def test_event_has_only_fixed_metadata_and_utc_timestamp(self):
        event = make_event("a" * 32, "analyze", 1, "started")
        self.assertEqual(set(event), {"time", "run_id", "stage", "attempt", "state"})
        self.assertTrue(event["time"].endswith("Z"))
        self.assertEqual(validate_event(event), event)

    def test_wait_block_and_failure_are_distinct_machine_states(self):
        events = [
            make_event("a" * 32, "analyze", 1, state)
            for state in ("waiting", "blocked", "failed")
        ]
        self.assertEqual([event["state"] for event in events], ["waiting", "blocked", "failed"])
        output = io.StringIO()
        for event in events:
            self.assertTrue(write_event(output, event))
        lines = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([line["state"] for line in lines], ["waiting", "blocked", "failed"])

    def test_unknown_fields_invalid_ids_and_content_are_rejected(self):
        base = make_event("b" * 32, "verify", 2, "passed")
        invalid = []
        with_secret = dict(base, source="SECRET_SENTINEL")
        invalid.append(with_secret)
        invalid.append(dict(base, run_id="../foreign"))
        invalid.append(dict(base, state="BLOCK"))
        invalid.append(dict(base, attempt=True))
        for event in invalid:
            with self.subTest(event=event), self.assertRaises(ValueError):
                validate_event(event)

    def test_sink_failure_is_observable_to_caller_without_raising(self):
        event = make_event("c" * 32, "verify", 1, "started")
        self.assertFalse(write_event(_BrokenStream(), event))


if __name__ == "__main__":
    unittest.main()
