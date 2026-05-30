"""Unit + integration tests for agent-comm.

The slim public CLI is: create, claim, respond, subscribe. Tests for the
removed primitives (publish, history, init-session, reset-cursor, tail, doctor)
now call the corresponding *module functions* directly instead of shelling out.

Run: python3 -m unittest tests.test_agent_comm
"""
from __future__ import annotations
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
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


# Load the binary as a module so tests can call internal helpers
# (init_session_dirs, do_publish, fetch_all_messages, write_cursor, …).
ac = _load_module(AGENT_COMM, "agent_comm_test_module")


def shell(*args: str, env: dict | None = None, **kwargs) -> subprocess.CompletedProcess:
    """Invoke the CLI in a subprocess (for the 4 public subcommands)."""
    e = dict(os.environ)
    if env: e.update(env)
    return subprocess.run([sys.executable, AGENT_COMM, *args], capture_output=True,
                          text=True, env=e, **kwargs)


class CommTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="agent-comm-test-")
        self._old_home = os.environ.get("AGENT_COMM_HOME")
        os.environ["AGENT_COMM_HOME"] = self.tmp
        self.env = {"AGENT_COMM_HOME": self.tmp}
        self.session = "test-session-01"
        # Create empty session via module helper (no init-session CLI anymore)
        ac.init_session_dirs(self.session)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)
        if self._old_home is None:
            os.environ.pop("AGENT_COMM_HOME", None)
        else:
            os.environ["AGENT_COMM_HOME"] = self._old_home

    def publish(self, frm: str, body: str, *extra: str) -> dict:
        """Publish-and-don't-wait via `respond --no-wait` (publish CLI removed)."""
        r = shell("respond", "--session", self.session, "--from", frm,
                  "--body", body, "--no-wait", *extra, env=self.env)
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        return json.loads(r.stdout)

    def subscribe(self, as_id: str, timeout: float = 2, *extra: str) -> tuple[int, list[dict]]:
        r = shell("subscribe", "--session", self.session, "--as", as_id,
                  "--timeout", str(timeout), "--json", *extra, env=self.env)
        msgs = json.loads(r.stdout) if r.returncode == 0 else []
        return r.returncode, msgs

    def all_messages(self) -> list[dict]:
        """Module-level fetch of all messages (replaces removed `history` CLI)."""
        return ac.fetch_all_messages(self.session)

    def reset_cursor(self, agent: str, seq: int = 0) -> None:
        """Module-level cursor reset (replaces removed `reset-cursor` CLI)."""
        cp = ac.cdir(self.session, ac.DEFAULT_TOPIC) / f"{agent}.json"
        ac.write_cursor(cp, agent, seq)

    def cursor_path(self, agent: str) -> Path:
        return ac.cdir(self.session, ac.DEFAULT_TOPIC) / f"{agent}.json"


# ---------------------------------------------------------------- publish/subscribe

class TestPublishSubscribe(CommTestBase):
    def test_basic_publish_subscribe_broadcast(self):
        m1 = self.publish("agent-a", "from a")
        m2 = self.publish("agent-b", "from b")
        self.assertEqual(m1["seq"], 1)
        self.assertEqual(m2["seq"], 2)

        rc, msgs = self.subscribe("agent-b")
        self.assertEqual(rc, 0)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["from"], "agent-a")
        self.assertEqual(msgs[0]["seq"], 1)

        rc, msgs = self.subscribe("agent-a")
        self.assertEqual(rc, 0)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["from"], "agent-b")

    def test_exclude_self_default_true(self):
        self.publish("agent-a", "msg1")
        self.publish("agent-a", "msg2")
        rc, msgs = self.subscribe("agent-a", timeout=1)
        self.assertEqual(rc, 4)
        self.assertEqual(msgs, [])

    def test_include_self_flag(self):
        self.publish("agent-a", "self-msg")
        rc, msgs = self.subscribe("agent-a", 2, "--include-self")
        self.assertEqual(rc, 0)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["from"], "agent-a")

    def test_subscribe_advances_cursor(self):
        self.publish("agent-a", "first")
        rc, msgs = self.subscribe("agent-b")
        self.assertEqual(rc, 0); self.assertEqual(len(msgs), 1)
        rc, msgs = self.subscribe("agent-b", timeout=1)
        self.assertEqual(rc, 4)

    def test_metadata_status_round(self):
        self.publish("agent-a", "yo", "--status", "CONSENSUS", "--round", "3")
        rc, msgs = self.subscribe("agent-b")
        self.assertEqual(msgs[0]["metadata"]["status"], "CONSENSUS")
        self.assertEqual(msgs[0]["metadata"]["round"], 3)

    def test_all_messages_returns_in_order(self):
        for i in range(5):
            self.publish("agent-a", f"msg{i}")
        msgs = self.all_messages()
        self.assertEqual(len(msgs), 5)
        self.assertEqual([m["seq"] for m in msgs], [1, 2, 3, 4, 5])

    def test_subscribe_blocks_then_returns(self):
        result = {}
        def sub():
            rc, msgs = self.subscribe("agent-b", timeout=10)
            result["rc"] = rc; result["msgs"] = msgs
        t = threading.Thread(target=sub); t.start()
        time.sleep(0.5)
        self.assertTrue(t.is_alive(), "subscribe should still be blocking")
        self.publish("agent-a", "wake up")
        t.join(timeout=10)
        self.assertFalse(t.is_alive(), "subscribe should have returned")
        self.assertEqual(result["rc"], 0)
        self.assertEqual(len(result["msgs"]), 1)


# ---------------------------------------------------------------- body-stdin

class TestBodyStdin(CommTestBase):
    def test_body_stdin_reads_from_stdin(self):
        body = "multi\nline\nbody with $vars literal"
        r = subprocess.run(
            [sys.executable, AGENT_COMM, "respond", "--session", self.session,
             "--from", "agent-a", "--body-stdin", "--no-wait"],
            input=body, capture_output=True, text=True,
            env={**os.environ, **self.env},
        )
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        rc, msgs = self.subscribe("agent-b")
        self.assertEqual(msgs[0]["parts"][0]["text"], body)

    def test_mutually_exclusive_body_sources(self):
        for args in (["--body", "x", "--body-stdin"],
                     ["--body-file", "/tmp/x", "--body-stdin"],
                     ["--body", "x", "--body-file", "/tmp/x"]):
            r = shell("respond", "--session", self.session, "--from", "agent-a",
                      "--no-wait", *args, env=self.env)
            self.assertNotEqual(r.returncode, 0, msg=f"should reject: {args}")
            self.assertIn("exactly one", r.stderr)


# ---------------------------------------------------------------- validation

class TestValidation(CommTestBase):
    def test_invalid_agent_id_rejected(self):
        for bad in ("", "1starts-with-digit", "has space", "weird;char", "x" * 65):
            r = shell("respond", "--session", self.session, "--from", bad,
                      "--body", "x", "--no-wait", env=self.env)
            self.assertNotEqual(r.returncode, 0, f"should reject: {bad!r}")

    def test_invalid_session_id_rejected(self):
        r = shell("respond", "--session", "bad/session", "--from", "agent-a",
                  "--body", "x", "--no-wait", env=self.env)
        self.assertNotEqual(r.returncode, 0)

    def test_session_not_found(self):
        r = shell("respond", "--session", "no-such-session", "--from", "agent-a",
                  "--body", "x", "--no-wait", env=self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not found", r.stderr)

    def test_oversized_message_rejected(self):
        big = "x" * 70_000
        r = shell("respond", "--session", self.session, "--from", "agent-a",
                  "--body", big, "--no-wait", env=self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("exceeds", r.stderr)

    def test_body_required(self):
        r = shell("respond", "--session", self.session, "--from", "agent-a",
                  "--no-wait", env=self.env)
        self.assertNotEqual(r.returncode, 0)


# ---------------------------------------------------------------- cursors

class TestCursor(CommTestBase):
    def test_corrupt_cursor_recovers(self):
        self.publish("agent-b", "hi")
        cp = self.cursor_path("agent-a")
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text("{not valid json")
        rc, msgs = self.subscribe("agent-a")
        self.assertEqual(rc, 0)
        self.assertEqual(len(msgs), 1)
        backups = list(cp.parent.glob("agent-a.json.corrupt.*"))
        self.assertEqual(len(backups), 1)

    def test_cursor_idempotent_under_double_subscribe(self):
        self.publish("agent-b", "x")
        rc1, m1 = self.subscribe("agent-a")
        rc2, m2 = self.subscribe("agent-a", timeout=1)
        self.assertEqual(rc1, 0); self.assertEqual(len(m1), 1)
        self.assertEqual(rc2, 4); self.assertEqual(m2, [])

    def test_reset_cursor_via_module(self):
        self.publish("agent-b", "msg")
        self.subscribe("agent-a")  # advances cursor
        self.reset_cursor("agent-a", seq=0)
        rc, msgs = self.subscribe("agent-a")
        self.assertEqual(rc, 0); self.assertEqual(len(msgs), 1)


# ---------------------------------------------------------------- atomicity

class TestAtomicityAndRace(CommTestBase):
    def test_concurrent_publishers_no_corruption(self):
        N = 20
        threads = []
        results: list = []
        def pub(i):
            r = shell("respond", "--session", self.session, "--from",
                      f"agent-{'a' if i % 2 == 0 else 'b'}", "--body", f"msg-{i}",
                      "--no-wait", env=self.env)
            results.append((i, r.returncode))
        for i in range(N):
            t = threading.Thread(target=pub, args=(i,)); t.start(); threads.append(t)
        for t in threads: t.join()
        self.assertTrue(all(rc == 0 for _, rc in results))

        msgs = self.all_messages()
        self.assertEqual(len(msgs), N)
        self.assertEqual(sorted(m["seq"] for m in msgs), list(range(1, N + 1)))

    def test_atomic_write_no_partial_files(self):
        self.publish("agent-a", "x")
        md = ac.mdir(self.session, ac.DEFAULT_TOPIC)
        for p in md.iterdir():
            # messages/ is a clean append-only log: only <seq>-<uuid>.json files,
            # no .tmp partials and no .reserved seqlock noise.
            self.assertTrue(p.name.endswith(".json"), f"unexpected file in messages/: {p}")
            data = json.loads(p.read_text())
            self.assertIn("seq", data)
            self.assertIn("messageId", data)

    def test_seqlock_isolated_from_messages(self):
        self.publish("agent-a", "one")
        self.publish("agent-b", "two")
        md = ac.mdir(self.session, ac.DEFAULT_TOPIC)
        lockd = ac.seqlockdir(self.session, ac.DEFAULT_TOPIC)
        # messages/ holds exactly the committed JSON messages
        self.assertEqual(sorted(p.suffix for p in md.iterdir()), [".json", ".json"])
        # seqlock/ holds the reservation tombstones (one per seq), kept separate
        self.assertEqual(len(list(lockd.iterdir())), 2)


# ---------------------------------------------------------------- claim

class TestClaim(CommTestBase):
    def test_two_sequential_claims_get_different_ids(self):
        r1 = shell("claim", "--session", self.session, "--as-one-of",
                   "agent-a,agent-b", env=self.env)
        r2 = shell("claim", "--session", self.session, "--as-one-of",
                   "agent-a,agent-b", env=self.env)
        self.assertEqual(r1.returncode, 0); self.assertEqual(r2.returncode, 0)
        a = json.loads(r1.stdout)["agentId"]
        b = json.loads(r2.stdout)["agentId"]
        self.assertEqual({a, b}, {"agent-a", "agent-b"})

    def test_third_claim_fails_when_full(self):
        shell("claim", "--session", self.session, "--as-one-of", "agent-a,agent-b", env=self.env)
        shell("claim", "--session", self.session, "--as-one-of", "agent-a,agent-b", env=self.env)
        r3 = shell("claim", "--session", self.session, "--as-one-of", "agent-a,agent-b", env=self.env)
        self.assertEqual(r3.returncode, 1)
        self.assertIn("all slots taken", r3.stderr)

    def test_concurrent_claims_no_double_assignment(self):
        N = 10
        results = []
        def claim():
            r = shell("claim", "--session", self.session, "--as-one-of",
                      "agent-a,agent-b", env=self.env)
            results.append((r.returncode, r.stdout, r.stderr))
        threads = [threading.Thread(target=claim) for _ in range(N)]
        for t in threads: t.start()
        for t in threads: t.join()
        wins = [r for r in results if r[0] == 0]
        losses = [r for r in results if r[0] != 0]
        self.assertEqual(len(wins), 2)
        self.assertEqual(len(losses), N - 2)
        ids = sorted(json.loads(w[1])["agentId"] for w in wins)
        self.assertEqual(ids, ["agent-a", "agent-b"])


# ---------------------------------------------------------------- round-gate

class TestRoundGate(CommTestBase):
    """Round-N independence: an agent cannot see a peer's round-R message until
    it has itself published in round R. Enforced at the message bus, not just
    by prompt."""

    def setUp(self):
        super().setUp()
        # claim both slots so round-gate is active for both
        shell("claim", "--session", self.session, "--as-one-of", "agent-a,agent-b", env=self.env)
        shell("claim", "--session", self.session, "--as-one-of", "agent-a,agent-b", env=self.env)

    def test_peer_round1_hidden_before_self_publishes_round1(self):
        self.publish("moderator", "the question", "--round", "0")
        self.publish("agent-a", "agent-a r1 proposal", "--status", "CONTINUE", "--round", "1")
        rc, msgs = self.subscribe("agent-b", timeout=1)
        self.assertEqual(rc, 0)
        froms = [m["from"] for m in msgs]
        self.assertIn("moderator", froms)
        self.assertNotIn("agent-a", froms,
                         "agent-b should not see agent-a's round 1 before publishing its own")

    def test_peer_round1_visible_after_self_publishes_round1(self):
        self.publish("moderator", "q", "--round", "0")
        self.publish("agent-a", "a r1", "--status", "CONTINUE", "--round", "1")
        self.publish("agent-b", "b r1", "--status", "CONTINUE", "--round", "1")
        rc, msgs = self.subscribe("agent-b", timeout=2)
        self.assertEqual(rc, 0)
        self.assertIn("agent-a", [m["from"] for m in msgs])

    def test_round_gate_does_not_apply_to_moderator(self):
        self.publish("moderator", "q", "--round", "0")
        self.publish("agent-a", "a r1", "--status", "CONTINUE", "--round", "1")
        self.publish("agent-b", "b r1", "--status", "CONTINUE", "--round", "1")
        r = shell("subscribe", "--session", self.session, "--as", "moderator",
                  "--timeout", "1", "--json", env=self.env)
        self.assertEqual(r.returncode, 0)
        froms = sorted(set(m["from"] for m in json.loads(r.stdout)))
        self.assertIn("agent-a", froms)
        self.assertIn("agent-b", froms)

    def test_round2_gate_independent_of_round1_gate(self):
        self.publish("moderator", "q", "--round", "0")
        self.publish("agent-a", "a r1", "--status", "CONTINUE", "--round", "1")
        self.publish("agent-b", "b r1", "--status", "CONTINUE", "--round", "1")
        self.subscribe("agent-b", timeout=2)
        self.publish("agent-a", "a r2", "--status", "CONTINUE", "--round", "2")
        rc, msgs = self.subscribe("agent-b", timeout=1)
        self.assertEqual(rc, 4, msg=f"expected timeout, got msgs={msgs}")


# ---------------------------------------------------------------- attachments

class TestAttachments(CommTestBase):
    def test_attach_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write("# Decision\nyes")
            path = f.name
        try:
            r = shell("respond", "--session", self.session, "--from", "agent-a",
                      "--body", "see attachment", "--attach", path, "--no-wait",
                      env=self.env)
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            rc, msgs = self.subscribe("agent-b")
            self.assertEqual(rc, 0)
            parts = msgs[0]["parts"]
            self.assertEqual(len(parts), 2)
            self.assertEqual(parts[1]["kind"], "file")
            sd = ac.sdir(self.session)
            self.assertTrue((sd / Path(path).name).exists())
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
