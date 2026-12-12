import io
import unittest
from types import SimpleNamespace

from factory import cli
from factory.events import validate_event


RUN_ID = "0123456789abcdef0123456789abcdef"


class _EventAwareFactory:
    def __init__(self):
        self.calls = []

    def run_stage(self, run_id, stage, **kwargs):
        self.calls.append((run_id, stage, kwargs))
        sink = kwargs.get("event_sink")
        if sink is not None:
            sink({
                "time": "2026-12-12T00:00:00.000Z",
                "run_id": run_id,
                "stage": stage,
                "attempt": 1,
                "state": "started",
            })


class RuntimeOperatorCliTests(unittest.TestCase):
    def test_timeout_and_event_flags_parse_with_bounded_stage_role(self):
        args = cli.build_parser().parse_args(
            [
                "stage",
                "verify",
                "--repo",
                ".",
                "--run",
                RUN_ID,
                "--allow-model-data",
                "--agent-timeout",
                "verify:reviewer=900",
                "--events",
            ]
        )
        self.assertEqual(args.agent_timeout, [(('verify', 'reviewer'), 900)])
        self.assertTrue(args.events)

        for value in (
            "unknown:worker=60",
            "verify:admin=60",
            "verify:reviewer=29",
            "verify:reviewer=1801",
        ):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                cli.build_parser().parse_args(
                    ["stage", "verify", "--repo", ".", "--allow-model-data", "--agent-timeout", value]
                )

    def test_factory_receives_only_validated_override_and_duplicate_is_rejected(self):
        captured = []

        def builder(_repo, agents, _recipe):
            captured.append(agents)
            return object()

        args = SimpleNamespace(
            allow_model_data=True,
            agent_timeout=[(("implement", "worker"), 600)],
        )
        cli._factory(args, object(), None, builder)
        self.assertEqual(captured[0].timeout_overrides, {("implement", "worker"): 600})

        args.agent_timeout.append((("implement", "worker"), 900))
        with self.assertRaisesRegex(ValueError, "may be specified only once"):
            cli._factory(args, object(), None, builder)

    def test_events_are_opt_in_and_leave_the_factory_two_argument_abi_intact(self):
        factory = _EventAwareFactory()
        self.assertIsNone(cli._run_stage(factory, RUN_ID, "verify", None))
        self.assertEqual(factory.calls[-1], (RUN_ID, "verify", {}))

        events = []
        cli._run_stage(factory, RUN_ID, "verify", events.append)
        self.assertEqual(len(factory.calls[-1][2]), 1)
        self.assertEqual(validate_event(events[0])["state"], "started")

        stream = io.StringIO()
        self.assertTrue(cli.write_event(stream, events[0]))
        self.assertEqual(stream.getvalue().count("\n"), 1)


if __name__ == "__main__":
    unittest.main()
