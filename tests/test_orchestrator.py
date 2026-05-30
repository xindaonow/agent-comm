"""Tests for `agent-comm create`: termination detection + end-to-end watch_loop.

Run: python3 -m unittest tests.test_orchestrator
"""
from __future__ import annotations
import importlib.util
import importlib.machinery
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENT_COMM = str(ROOT / "agent_comm.py")


def _load_module(path: str, name: str):
    spec = importlib.util.spec_from_loader(
        name, importlib.machinery.SourceFileLoader(name, path),
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# Import the binary as a module so we can unit-test pure functions like
# detect_termination without spawning subprocesses.
ac_mod = _load_module(AGENT_COMM, "agent_comm_module")


class TestTerminationDetection(unittest.TestCase):
    def test_no_state_returns_none(self):
        self.assertIsNone(ac_mod.detect_termination({}, ["a", "b"], 5))

    def test_partial_round_returns_none(self):
        self.assertIsNone(ac_mod.detect_termination({1: {"a": "CONTINUE"}}, ["a", "b"], 5))

    def test_consensus_when_all_consensus(self):
        s = {1: {"a": "CONSENSUS", "b": "CONSENSUS"}}
        self.assertEqual(ac_mod.detect_termination(s, ["a", "b"], 5), ("consensus", 1))

    def test_blocked_when_all_blocked(self):
        s = {1: {"a": "BLOCKED", "b": "BLOCKED"}}
        self.assertEqual(ac_mod.detect_termination(s, ["a", "b"], 5), ("blocked", 1))

    def test_max_rounds_when_round_reached_and_round_complete(self):
        s = {1: {"a": "CONTINUE", "b": "CONTINUE"},
             2: {"a": "CONTINUE", "b": "CONTINUE"}}
        self.assertEqual(ac_mod.detect_termination(s, ["a", "b"], 2), ("max_rounds", 2))

    def test_max_rounds_blocked_by_partial_round(self):
        s = {1: {"a": "CONTINUE", "b": "CONTINUE"},
             2: {"a": "CONTINUE"}}
        self.assertIsNone(ac_mod.detect_termination(s, ["a", "b"], 2))

    def test_consensus_takes_priority_over_max_rounds(self):
        s = {1: {"a": "CONSENSUS", "b": "CONSENSUS"}}
        self.assertEqual(ac_mod.detect_termination(s, ["a", "b"], 0), ("consensus", 1))

    def test_mixed_status_no_termination(self):
        # b says CONSENSUS in round 1 but a hasn't reached it yet (a's last is CONTINUE).
        # Sticky-status rule: a's CONTINUE is the latest, not all CONSENSUS → wait.
        s = {1: {"a": "CONSENSUS", "b": "CONTINUE"}}
        self.assertIsNone(ac_mod.detect_termination(s, ["a", "b"], 5))

    def test_consensus_carries_forward_across_rounds(self):
        # Real-world scenario: b CONSENSUSed in r2 (and exited), a CONSENSUSes
        # in r3. Old logic would hang waiting for b's r3 message. With
        # carry-forward, b's r2 CONSENSUS counts as its latest status.
        s = {1: {"a": "CONTINUE", "b": "CONTINUE"},
             2: {"a": "CONTINUE", "b": "CONSENSUS"},
             3: {"a": "CONSENSUS"}}
        self.assertEqual(ac_mod.detect_termination(s, ["a", "b"], 5), ("consensus", 3))

    def test_blocked_carries_forward_across_rounds(self):
        s = {1: {"a": "BLOCKED"}, 2: {"b": "BLOCKED"}}
        self.assertEqual(ac_mod.detect_termination(s, ["a", "b"], 5), ("blocked", 2))

    def test_max_rounds_does_not_terminate_while_slow_agent_still_in_earlier_round(self):
        # max_rounds=2, a published both rounds, b still on r1 CONTINUE (still thinking)
        s = {1: {"a": "CONTINUE", "b": "CONTINUE"},
             2: {"a": "CONTINUE"}}
        self.assertIsNone(ac_mod.detect_termination(s, ["a", "b"], 2))

    def test_max_rounds_terminates_when_one_finalized_one_at_max(self):
        # max_rounds=3, a CONSENSUSed in r1 (exited), b CONTINUE through r3
        s = {1: {"a": "CONSENSUS", "b": "CONTINUE"},
             2: {"b": "CONTINUE"},
             3: {"b": "CONTINUE"}}
        self.assertEqual(ac_mod.detect_termination(s, ["a", "b"], 3), ("max_rounds", 3))


class TestEndToEnd(unittest.TestCase):
    """`agent-comm create` + scripted publishers that simulate participating agents."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="agent-comm-test-")
        self.env = {**os.environ, "AGENT_COMM_HOME": self.tmp}
        self.qfile = Path(self.tmp) / "question.md"
        self.qfile.write_text("Should we use Loki instead of ELK?\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _wait_session_ready(self, sid: str, timeout: float = 5.0) -> None:
        """Poll until the moderator has finished bootstrap (question.md exists)."""
        deadline = time.monotonic() + timeout
        qmark = Path(self.tmp) / "sessions" / sid / "question.md"
        while time.monotonic() < deadline:
            if qmark.exists(): return
            time.sleep(0.05)
        raise RuntimeError(f"session {sid} did not become ready within {timeout}s")

    def _publish(self, sid: str, frm: str, body: str, status: str, rnd: int):
        # `publish` CLI is gone; use `respond --no-wait` (publish without waiting)
        r = subprocess.run(
            [sys.executable, AGENT_COMM, "respond", "--session", sid,
             "--from", frm, "--body", body, "--status", status, "--round", str(rnd),
             "--no-wait"],
            env=self.env, capture_output=True, text=True,
        )
        if r.returncode != 0:
            raise RuntimeError(f"publish failed: {r.stderr}")
        return json.loads(r.stdout)

    def _spawn_moderator(self, sid: str, max_rounds: int):
        return subprocess.Popen(
            [sys.executable, AGENT_COMM, "create",
             "--question-file", str(self.qfile),
             "--max-rounds", str(max_rounds),
             "--session-id", sid,
             "--participants", "agent-a,agent-b"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    def test_consensus_terminates_session(self):
        sid = "e2e-consensus-01"
        proc = self._spawn_moderator(sid, max_rounds=5)
        self._wait_session_ready(sid)
        self._publish(sid, "agent-a", "I propose Loki.", "CONTINUE", 1)
        self._publish(sid, "agent-b", "I prefer ELK still.", "CONTINUE", 1)
        self._publish(sid, "agent-a", "OK, agreed: Loki.", "CONSENSUS", 2)
        self._publish(sid, "agent-b", "Yes, Loki.", "CONSENSUS", 2)
        try:
            stdout, _ = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            self.fail("moderator did not terminate after consensus")
        self.assertEqual(proc.returncode, 0, msg=stdout)
        self.assertIn("consensus", stdout.lower())
        tpath = Path(self.tmp) / "sessions" / sid / "transcript.md"
        self.assertTrue(tpath.exists())
        text = tpath.read_text()
        self.assertIn("agent-a", text)
        self.assertIn("agent-b", text)
        self.assertIn("Round 1", text)
        self.assertIn("Round 2", text)
        meta = json.loads((Path(self.tmp) / "sessions" / sid / "meta.json").read_text())
        self.assertEqual(meta["status"], "completed")
        self.assertEqual(meta["terminationReason"], "consensus")
        # decision.md is now moderator-generated (no scribe), should exist
        dpath = Path(self.tmp) / "sessions" / sid / "decision.md"
        self.assertTrue(dpath.exists())
        dtext = dpath.read_text()
        self.assertIn("Consensus Decision", dtext)
        self.assertIn("agent-a", dtext)
        self.assertIn("agent-b", dtext)

    def test_max_rounds_terminates(self):
        sid = "e2e-maxrounds-01"
        proc = self._spawn_moderator(sid, max_rounds=2)
        self._wait_session_ready(sid)
        self._publish(sid, "agent-a", "r1", "CONTINUE", 1)
        self._publish(sid, "agent-b", "r1", "CONTINUE", 1)
        self._publish(sid, "agent-a", "r2", "CONTINUE", 2)
        self._publish(sid, "agent-b", "r2", "CONTINUE", 2)
        try:
            stdout, _ = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            self.fail("moderator did not terminate at max_rounds")
        self.assertEqual(proc.returncode, 0, msg=stdout)
        self.assertIn("max_rounds", stdout.lower())

    def test_decision_includes_all_participants_across_rounds(self):
        # Regression for bug: when agents finalize in different rounds,
        # decision.md must include each participant's LAST message
        # (not only messages from the highest round).
        sid = "e2e-cross-round-01"
        proc = self._spawn_moderator(sid, max_rounds=5)
        self._wait_session_ready(sid)
        # round 1: both continue
        self._publish(sid, "agent-a", "a1: still thinking", "CONTINUE", 1)
        self._publish(sid, "agent-b", "b1: still thinking", "CONTINUE", 1)
        # round 2: agent-b finalizes; agent-a continues
        self._publish(sid, "agent-a", "a2: not yet", "CONTINUE", 2)
        self._publish(sid, "agent-b", "B-FINAL-POSITION-MARKER", "CONSENSUS", 2)
        # round 3: agent-a finalizes
        self._publish(sid, "agent-a", "A-FINAL-POSITION-MARKER", "CONSENSUS", 3)
        try:
            stdout, _ = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            self.fail("moderator did not terminate")
        self.assertEqual(proc.returncode, 0, msg=stdout)
        dtext = (Path(self.tmp) / "sessions" / sid / "decision.md").read_text()
        self.assertIn("A-FINAL-POSITION-MARKER", dtext)
        self.assertIn("B-FINAL-POSITION-MARKER", dtext,
                      "agent-b's final (round 2) must appear in decision.md "
                      "even though it finalized in an earlier round than agent-a")

    def test_mixed_consensus_blocked_terminates_not_hang(self):
        # Regression: one agent CONSENSUSes, the other BLOCKs; both exit.
        # Old logic would hang. New logic terminates with reason='mixed'.
        sid = "e2e-mixed-01"
        proc = self._spawn_moderator(sid, max_rounds=5)
        self._wait_session_ready(sid)
        self._publish(sid, "agent-a", "I agree, do X", "CONSENSUS", 1)
        self._publish(sid, "agent-b", "I can't agree", "BLOCKED", 1)
        try:
            stdout, _ = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            self.fail("moderator hung on mixed CONSENSUS/BLOCKED final statuses")
        self.assertEqual(proc.returncode, 0, msg=stdout)
        self.assertIn("mixed", stdout.lower())
        meta = json.loads((Path(self.tmp) / "sessions" / sid / "meta.json").read_text())
        self.assertEqual(meta["terminationReason"], "mixed")

    def test_create_rejects_more_than_two_participants(self):
        r = subprocess.run(
            [sys.executable, AGENT_COMM, "create",
             "--question-file", str(self.qfile),
             "--max-rounds", "5",
             "--session-id", "e2e-three-01",
             "--participants", "agent-a,agent-b,agent-c"],
            env=self.env, capture_output=True, text=True, timeout=5,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("exactly 2 participants", r.stderr)

    def test_blocked_terminates(self):
        sid = "e2e-blocked-01"
        proc = self._spawn_moderator(sid, max_rounds=5)
        self._wait_session_ready(sid)
        self._publish(sid, "agent-a", "blocked", "BLOCKED", 1)
        self._publish(sid, "agent-b", "blocked", "BLOCKED", 1)
        try:
            stdout, _ = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            self.fail("moderator did not terminate at BLOCKED")
        self.assertEqual(proc.returncode, 0, msg=stdout)
        self.assertIn("blocked", stdout.lower())


if __name__ == "__main__":
    unittest.main()
