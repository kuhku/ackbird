"""Tests for lib/ackbird/envelope.py (new in this package; no live suite to port)
and its agreement with spec/relay-event-v2.schema.json."""
import copy
import json
import os
import unittest

import helpers  # noqa: F401  (puts lib/ on sys.path)
from ackbird import envelope as ev

SCHEMA_PATH = os.path.join(helpers.ROOT, "spec", "relay-event-v2.schema.json")


def valid(**over):
    env = {
        "schema": "relay-event/v2",
        "relay_id": "20990101-demo-01",
        "event_id": "20990101-demo-01.sender-a.3.k3x9q2",
        "owner_chat_id": "coordinator",
        "machine": "sender-a",
        "agent": "agent-a",
        "run_id": "demo-run-01",
        "brief_version": "1",
        "kind": "completed",
        "occurred_at": "2099-01-01T09:30:00+09:00",
        "source": "ackbird-emit/1",
        "state_seq": 3,
        "report_location": {"machine": "sender-a", "path": "/home/sender-a/relay/20990101-demo-01/report.md",
                            "sha256": "0" * 64, "lines": 12},
        "summary": "done",
        "needs_user_action": False,
    }
    env.update(over)
    return env


ACTION = {"question": "which?", "options": ["a", "b"], "recommendation": "a", "blocked_on": None}


class Validate(unittest.TestCase):
    def ok(self, env):
        self.assertEqual(ev.validate(env), [])

    def bad(self, env, needle):
        errs = ev.validate(env)
        self.assertTrue(any(needle in e for e in errs), "%r not in %r" % (needle, errs))

    def test_valid_completed(self):
        self.ok(valid())

    def test_valid_decision_with_action_and_related(self):
        self.ok(valid(kind="decision", action=ACTION,
                      related_event_id="20990101-demo-01.sender-a.2.abcdef"))
        self.ok(valid(kind="blocked", action=dict(ACTION, options=None, question=None)))

    def test_report_location_null(self):
        self.ok(valid(report_location=None))

    def test_any_explicit_offset(self):
        for ts in ("2099-01-01T00:00:00+00:00", "2099-06-30T23:59:59-07:00", "2099-01-01T00:00:00+05:45"):
            self.ok(valid(occurred_at=ts))

    def test_occurred_at_rejections(self):
        for ts in ("2099-01-01T00:00+09:00", "2099-01-01T00:00:00", "2099-01-01T00:00:00.5+09:00",
                   "2099-01-01T00:00:00z", "2099-01-01T00:00:00.5Z", "2099-01-01T00:00:00Z+00:00"):
            self.bad(valid(occurred_at=ts), "occurred_at must be")
        self.bad(valid(occurred_at="2099-02-30T00:00:00+09:00"), "calendar")
        self.bad(valid(occurred_at="2099-01-01T00:00:60+09:00"), "calendar")
        self.bad(valid(occurred_at="2099-01-01T00:00:00+24:00"), "offset")

    def test_occurred_at_z_accepted(self):
        # Decision 2026-11-28: a trailing Z (= +00:00) is valid; only validate() widens.
        self.ok(valid(occurred_at="2099-01-01T00:00:00Z"))
        self.bad(valid(occurred_at="2099-02-30T00:00:00Z"), "calendar")

    def test_trailing_newline_rejected(self):
        # F-B: Python's `$` matches before a final "\n"; every id/token/timestamp
        # regex must reject it.
        self.bad(valid(relay_id="20990101-demo-01\n"), "relay_id does not match")
        self.bad(valid(event_id="20990101-demo-01.sender-a.3.k3x9q2\n"), "event_id does not match")
        self.bad(valid(machine="sender-a\n"), "machine does not match")
        for k in ("agent", "run_id", "brief_version", "owner_chat_id"):
            self.bad(valid(**{k: valid()[k] + "\n"}), k + " must be")
        self.bad(valid(occurred_at="2099-01-01T09:30:00+09:00\n"), "occurred_at must be")
        self.bad(valid(occurred_at="2099-01-01T09:30:00Z\n"), "occurred_at must be")
        self.bad(valid(kind="decision", action=ACTION,
                       related_event_id="20990101-demo-01.sender-a.2.abcdef\n"), "related_event_id")
        rl = valid()["report_location"]
        self.bad(valid(report_location=dict(rl, machine="sender-a\n")), "report_location.machine")
        self.bad(valid(report_location=dict(rl, sha256="0" * 64 + "\n")), "sha256")

    def test_shared_regexes_reject_trailing_newline(self):
        # wait and state import these; a trailing newline must not pass there either.
        self.assertIsNone(ev.RELAY_ID_RE.match("20990101-demo-01\n"))
        self.assertIsNone(ev.EVENT_ID_RE.match("20990101-demo-01.sender-a.1.aaaa0001\n"))
        self.assertIsNotNone(ev.EVENT_ID_RE.match("20990101-demo-01.sender-a.1.aaaa0001"))

    def test_unknown_field_and_missing_field(self):
        self.bad(valid(extra=1), "unknown field")
        env = valid()
        del env["needs_user_action"]
        self.bad(env, "needs_user_action is required")

    def test_optional_keys_omitted_not_null(self):
        self.bad(valid(action=None), "action is only allowed")
        self.bad(valid(kind="decision"), "action is required")
        self.bad(valid(kind="decision", action=dict(ACTION, extra=1)), "unknown key")
        self.bad(valid(kind="decision", action={"question": "q"}), "action.options is required")
        self.bad(valid(kind="decision", action=dict(ACTION, options=[1])), "array of strings")

    def test_source_schema_kind(self):
        self.bad(valid(source="other"), "source must be")
        self.bad(valid(schema="relay-event/v1"), "schema must be")
        self.bad(valid(kind="checkpoint"), "kind must be")

    def test_brief_version_string_only(self):
        self.bad(valid(brief_version=1), "brief_version")
        self.bad(valid(brief_version=""), "brief_version")

    def test_summary_rules(self):
        self.bad(valid(summary=""), "summary")
        self.bad(valid(summary="a\nb"), "summary")
        self.bad(valid(summary="a\rb"), "summary")
        self.bad(valid(summary="x" * 201), "summary")
        self.ok(valid(summary="あ" * 200))

    def test_report_location_rules(self):
        rl = valid()["report_location"]
        self.bad(valid(report_location=dict(rl, sha256=None)), "sha256")
        self.bad(valid(report_location=dict(rl, sha256="A" * 64)), "sha256")
        self.bad(valid(report_location=dict(rl, lines=-1)), "lines")
        self.bad(valid(report_location=dict(rl, lines=True)), "lines")
        self.bad(valid(report_location=dict(rl, path="relative/x")), "absolute")
        self.bad(valid(report_location=dict(rl, other=1)), "unknown key")
        self.bad(valid(report_location={"path": "/x"}), "machine is required")

    def test_event_id_composition(self):
        self.bad(valid(event_id="20990101-demo-02.sender-a.3.k3x9q2"), "relay part")
        self.bad(valid(event_id="20990101-demo-01.sender-b.3.k3x9q2"), "machine part")
        self.bad(valid(event_id="20990101-demo-01.sender-a.4.k3x9q2"), "seq part")
        self.bad(valid(event_id="20990101-demo-01.sender-a.03.k3x9q2"), "does not match")
        self.bad(valid(event_id="20990101-demo-01.sender-a.3.abc"), "does not match")
        self.bad(valid(state_seq=0, event_id="20990101-demo-01.sender-a.0.k3x9q2"), "state_seq")
        self.bad(valid(state_seq=True), "state_seq")

    def test_relay_id_strict_form(self):
        # Dotted ids allowed by the old pilot ruling are not relay ids any more.
        self.bad(valid(relay_id="demo.relay"), "relay_id does not match")
        self.bad(valid(relay_id="2099010-demo-01"), "relay_id does not match")
        self.bad(valid(relay_id="20990101-Demo-01"), "relay_id does not match")

    def test_not_an_object(self):
        self.assertEqual(ev.validate([1]), ["envelope must be a JSON object"])


class StrictJSON(unittest.TestCase):
    def test_roundtrip(self):
        env = valid()
        self.assertEqual(ev.strict_loads(json.dumps(env)), env)

    def test_rejects_nan_infinity(self):
        for c in ("NaN", "Infinity", "-Infinity"):
            with self.assertRaises(ev.EnvelopeError):
                ev.strict_loads('{"a": %s}' % c)

    def test_rejects_duplicate_keys_nested(self):
        with self.assertRaises(ev.EnvelopeError):
            ev.strict_loads('{"a": 1, "a": 1}')
        with self.assertRaises(ev.EnvelopeError):
            ev.strict_loads('{"a": {"b": 1, "b": 2}}')

    def test_size_cap_counts_utf8_bytes(self):
        body = json.dumps({"s": "あ" * 5000}, ensure_ascii=False)  # 15000 bytes of payload
        self.assertGreater(len(body.encode("utf-8")), ev.MAX_ENVELOPE_BYTES - 2000)
        ev.strict_loads(body)
        big = json.dumps({"s": "あ" * 5500}, ensure_ascii=False)
        with self.assertRaises(ev.EnvelopeError):
            ev.strict_loads(big)

    def test_rejects_non_utf8_and_garbage(self):
        with self.assertRaises(ev.EnvelopeError):
            ev.strict_loads(b'{"a": "\xff"}')
        with self.assertRaises(ev.EnvelopeError):
            ev.strict_loads("{not json")

    def test_load_and_validate(self):
        env, errs = ev.load_and_validate(json.dumps(valid()))
        self.assertEqual(errs, [])
        env, errs = ev.load_and_validate('{"a": NaN}')
        self.assertIsNone(env)
        self.assertEqual(len(errs), 1)


class PayloadHash(unittest.TestCase):
    def test_key_order_does_not_matter(self):
        a = valid()
        b = dict(reversed(list(copy.deepcopy(a).items())))
        self.assertEqual(ev.payload_hash(a), ev.payload_hash(b))
        self.assertEqual(ev.payload_hash(a), helpers.canonical_hash(a))

    def test_any_value_change_changes_hash(self):
        self.assertNotEqual(ev.payload_hash(valid()), ev.payload_hash(valid(summary="done.")))


class SchemaFileAgreement(unittest.TestCase):
    """The JSON Schema and envelope.py must state the same rules."""

    @classmethod
    def setUpClass(cls):
        with open(SCHEMA_PATH, encoding="utf-8") as f:
            cls.schema = ev.strict_loads(f.read(), max_bytes=None)

    def test_required_and_properties(self):
        self.assertEqual(self.schema["required"], list(ev.REQUIRED))
        self.assertEqual(sorted(self.schema["properties"]), sorted(ev.ALLOWED))
        self.assertIs(self.schema["additionalProperties"], False)

    def test_constants(self):
        p = self.schema["properties"]
        self.assertEqual(p["schema"]["const"], ev.SCHEMA)
        self.assertEqual(p["source"]["const"], ev.SOURCE)
        self.assertEqual(p["kind"]["enum"], list(ev.KINDS))
        self.assertEqual(p["summary"]["maxLength"], ev.MAX_SUMMARY_CHARS)
        self.assertEqual(p["occurred_at"]["pattern"], ev.schema_pattern(ev.OCCURRED_AT_PATTERN))
        self.assertEqual(p["action"]["required"], list(ev.ACTION_KEYS))
        rl = p["report_location"]["oneOf"][1]
        self.assertEqual(rl["required"], list(ev.REPORT_REQUIRED))
        self.assertEqual(sorted(rl["properties"]), sorted(ev.REPORT_REQUIRED + ev.REPORT_OPTIONAL))
        self.assertEqual(rl["properties"]["sha256"]["pattern"], ev.schema_pattern(ev.SHA256_PATTERN))

    def test_regexes(self):
        d = self.schema["$defs"]
        self.assertEqual(d["relay_id"]["pattern"], ev.schema_pattern(ev.RELAY_ID_PATTERN))
        self.assertEqual(d["machine"]["pattern"], ev.schema_pattern(ev.MACHINE_PATTERN))
        self.assertEqual(d["token"]["pattern"], ev.schema_pattern(ev.TOKEN_PATTERN))
        self.assertEqual(d["event_id"]["pattern"], ev.schema_pattern(ev.EVENT_ID_STRICT_PATTERN))
        import re
        schema_eid = re.compile(d["event_id"]["pattern"])
        samples = ["20990101-demo-01.sender-a.1.abcdef", "20990101-demo-01.sender-a.12.abcdef123456",
                   "20990101-demo-01.sender-a.0.abcdef", "20990101-demo-01.sender-a.01.abcdef",
                   "20990101-demo-01.sender-a.1.abcde", "20990101-demo-01.sender-a.1.abcdef1234567",
                   "20990101-demo-01.Sender.1.abcdef", "demo.sender-a.1.abcdef",
                   "20990101-demo-01.sender-a.1.ABCDEF"]
        for s in samples:
            self.assertEqual(bool(schema_eid.match(s)), bool(ev.EVENT_ID_STRICT_RE.match(s)), s)


if __name__ == "__main__":
    unittest.main()
