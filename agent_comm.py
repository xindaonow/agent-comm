#!/usr/bin/env python3
"""agent-comm — file-based broadcast messaging for AI agent decision discussions.

User entry:    `agent-comm create --question-file Q --max-rounds N`
                  starts a moderated discussion, prints a paste-ready prompt for
                  every agent terminal, then watches until consensus / blocked /
                  max_rounds, writing transcript.md and decision.md.

Agent calls:   `claim` (atomic slot pick), `respond` (publish+wait), `publish`,
               `subscribe`, `history` — these are what your Claude/Codex bashes
               into to talk via the discussion topic.

Stdlib only. Atomic writes via os.link, per-agent cursors, round-gate
enforcement for round-1 (and beyond) independence."""
from __future__ import annotations
import argparse, json, os, re, shlex, shutil, subprocess, sys, time, uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

VERSION = "1.0.0"
AGENT_ID_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")
DEFAULT_TOPIC = "discussion"
DEFAULT_TIMEOUT = 600.0
DEFAULT_PARTICIPANTS = "agent-a,agent-b"
MAX_MESSAGE_BYTES = 64 * 1024
MAX_PUBLISH_RETRIES = 10
MODERATOR_ID = "moderator"
EXIT_OK, EXIT_USER, EXIT_IO, EXIT_RETRY, EXIT_TIMEOUT = 0, 1, 2, 3, 4


# ---- paths ----------------------------------------------------------------

def home() -> Path:
    return Path(os.environ.get("AGENT_COMM_HOME") or Path.home() / ".agent-comm")

def sdir(sid: str) -> Path: return home() / "sessions" / sid
def tdir(sid: str, t: str) -> Path: return sdir(sid) / "topics" / t
def mdir(sid: str, t: str) -> Path: return tdir(sid, t) / "messages"
def cdir(sid: str, t: str) -> Path: return tdir(sid, t) / "cursors"
def stagedir(sid: str, t: str) -> Path: return tdir(sid, t) / "tmp"
def seqlockdir(sid: str, t: str) -> Path: return tdir(sid, t) / "seqlock"
def transcript_path(sid: str) -> Path: return sdir(sid) / "transcript.md"
def decision_path(sid: str) -> Path: return sdir(sid) / "decision.md"
def meta_path(sid: str) -> Path: return sdir(sid) / "meta.json"
def question_dest(sid: str) -> Path: return sdir(sid) / "question.md"
def instructions_path(sid: str) -> Path: return sdir(sid) / "instructions.md"


# ---- common utilities -----------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

def die(msg: str, code: int = EXIT_USER) -> None:
    print(f"agent-comm: {msg}", file=sys.stderr); sys.exit(code)

def vid(aid: str) -> None:
    if not AGENT_ID_RE.match(aid):
        die(f"invalid agent id {aid!r}: must match [a-zA-Z][a-zA-Z0-9_-]{{0,63}}")

def vsid(sid: str) -> None:
    if not SESSION_ID_RE.match(sid): die(f"invalid session id {sid!r}")

def gen_session_id() -> str: return uuid.uuid4().hex[:16]

def fmt_dur(s: float) -> str:
    if s < 60: return f"{s:.0f}s"
    m, sec = divmod(int(s), 60)
    return f"{m}m {sec:02d}s"

def atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)

def write_meta(sid: str, meta: dict) -> None:
    meta_path(sid).write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

def read_meta(sid: str) -> dict:
    p = meta_path(sid)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

def parse_participants(s: str, n: Optional[int] = None) -> list[str]:
    p = [x.strip() for x in s.split(",") if x.strip()]
    return p[:n] if n is not None else p


# ---- session setup --------------------------------------------------------

def init_session_dirs(sid: str, topic: str = DEFAULT_TOPIC) -> Path:
    """Create AGENT_COMM_HOME (mode 0700), session dir, and required topic
    subdirs. Idempotent."""
    vsid(sid)
    h = home()
    if not h.exists(): h.mkdir(mode=0o700, parents=True)  # user-only
    sd = sdir(sid); sd.mkdir(parents=True, exist_ok=True)
    for d in (mdir(sid, topic), cdir(sid, topic), stagedir(sid, topic), seqlockdir(sid, topic)):
        d.mkdir(parents=True, exist_ok=True)
    return sd

def ensure_session(sid: str, topic: str) -> None:
    vsid(sid)
    if not sdir(sid).exists():
        die(f"session not found: {sid}\n  expected: {sdir(sid)}\n"
            f"  hint: `agent-comm create --question-file ...` starts a new session")
    for d in (mdir(sid, topic), cdir(sid, topic), stagedir(sid, topic), seqlockdir(sid, topic)):
        d.mkdir(parents=True, exist_ok=True)


# ---- message log primitives -----------------------------------------------

def parse_seq(p: Path) -> int:
    """Extract leading-digits seq from `<seq:06d>-<uuid>.json` (message) or
    `<seq:06d>` (seqlock reservation file)."""
    n, name = 0, p.name
    for c in name:
        if c.isdigit(): n = n * 10 + int(c)
        else: break
    return n if n > 0 else -1

def list_msgs(md: Path) -> list[Path]:
    """Committed message files only. The seqlock/ dir is separate, so messages/
    stays a clean append-only log of *.json — no reservation noise."""
    if not md.exists(): return []
    return sorted((p for p in md.glob("*.json") if parse_seq(p) > 0), key=parse_seq)

def alloc_seq(md: Path, lockd: Path) -> int:
    """Return next free seq. Considers both committed messages (md) and live
    reservations (lockd) so concurrent publishers don't pick the same number."""
    mx = 0
    for d in (md, lockd):
        if d.exists():
            mx = max([mx] + [parse_seq(p) for p in d.iterdir() if parse_seq(p) > 0])
    return mx + 1

def load_msg(p: Path) -> Optional[dict]:
    try: return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError): return None

def fetch_all_messages(sid: str, topic: str = DEFAULT_TOPIC) -> list[dict]:
    return [m for m in (load_msg(p) for p in list_msgs(mdir(sid, topic))) if m is not None]


# ---- round-gate filter ----------------------------------------------------

def is_session_participant(session: str, agent: str) -> bool:
    """True if this agent has claimed a slot. Round-gate filter only applies to
    claimed participants — moderator and debug viewers (no claim) see everything."""
    return (sdir(session) / "claims" / f"{agent}.json").exists()


def compute_last_published_round(session: str, topic: str, agent: str) -> int:
    """Highest round this agent has itself published. Round-gate uses this to
    enforce that peer round-R messages are hidden until this agent publishes R."""
    md = mdir(session, topic)
    if not md.exists(): return 0
    mx = 0
    for p in md.glob("*.json"):
        if parse_seq(p) <= 0: continue
        m = load_msg(p)
        if m is None: continue
        if m.get("from") != agent: continue
        r = (m.get("metadata") or {}).get("round")
        if isinstance(r, int) and r > mx: mx = r
    return mx


def round_gate_hides(msg: dict, as_agent: str, last_published: int) -> bool:
    """True if this peer message must be hidden because the asker hasn't yet
    published in that round. Moderator messages and own messages always pass."""
    fr = msg.get("from")
    if fr == "moderator" or fr == as_agent: return False
    rnd = (msg.get("metadata") or {}).get("round")
    if not isinstance(rnd, int): return False
    return rnd > last_published


# ---- publish --------------------------------------------------------------

def do_publish(a: argparse.Namespace) -> dict:
    """Validate, build payload, atomically write, return the published message dict
    (with extra '_filename' key). Shared by cmd_publish, cmd_respond, and the
    moderator's internal publish_internal()."""
    vid(a.from_agent); ensure_session(a.session, a.topic)
    sources = sum(x is not None and x is not False for x in (a.body, a.body_file, a.body_stdin or None))
    if sources != 1: die("exactly one of --body, --body-file, --body-stdin required")
    if a.body_stdin: body = sys.stdin.read()
    elif a.body_file: body = Path(a.body_file).read_text(encoding="utf-8")
    else: body = a.body
    parts: list[dict] = [{"kind": "text", "text": body}]
    for ap in a.attach or []:
        src = Path(ap)
        if not src.exists(): die(f"attachment not found: {ap}", EXIT_IO)
        dest = sdir(a.session) / src.name; shutil.copy2(src, dest)
        parts.append({"kind": "file", "uri": src.name, "size": dest.stat().st_size})
    meta: dict = {}
    if a.status is not None: meta["status"] = a.status
    if a.round is not None: meta["round"] = a.round
    msg_id = str(uuid.uuid4())
    payload = {"messageId": msg_id, "sessionId": a.session, "topic": a.topic,
               "from": a.from_agent, "createdAt": now_iso(), "parts": parts}
    if a.reply_to: payload["replyTo"] = a.reply_to
    if meta: payload["metadata"] = meta
    if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_MESSAGE_BYTES - 64:
        die(f"message exceeds {MAX_MESSAGE_BYTES} bytes; use --attach for large content")
    td, md = stagedir(a.session, a.topic), mdir(a.session, a.topic)
    lockd = seqlockdir(a.session, a.topic); lockd.mkdir(parents=True, exist_ok=True)
    tp = td / f"{msg_id}.json"
    seq, target, last = None, None, None
    # Reserve the seq in seqlock/ (separate dir), then write the message in
    # messages/. The reservation is the race guard (atomic os.link, fails if the
    # seq is taken); keeping it out of messages/ leaves that a clean *.json log.
    for attempt in range(MAX_PUBLISH_RETRIES):
        seq = alloc_seq(md, lockd); payload["seq"] = seq
        atomic_write_json(tp, payload)
        reservation = lockd / f"{seq:06d}"
        target = md / f"{seq:06d}-{msg_id}.json"
        try:
            os.link(tp, reservation)
        except FileExistsError as e:
            last = e; time.sleep(0.005 * (2 ** min(attempt, 7))); continue
        except OSError as e:
            tp.unlink(missing_ok=True); die(f"reservation link failed: {e}", EXIT_IO)
        try:
            os.link(tp, target)
        except OSError as e:
            tp.unlink(missing_ok=True); die(f"target link failed: {e}", EXIT_IO)
        break
    else:
        tp.unlink(missing_ok=True); die(f"publish retry exhausted: {last}", EXIT_RETRY)
    tp.unlink(missing_ok=True)
    return {**payload, "_filename": target.name}


def publish_internal(session: str, from_id: str, body: str,
                     status: Optional[str] = "CONTINUE", round_no: Optional[int] = None,
                     topic: str = DEFAULT_TOPIC) -> dict:
    """Moderator-internal publish (round-0 question, ENDED signal). Builds the
    same Namespace shape cmd_publish receives so do_publish stays single-source."""
    ns = argparse.Namespace(
        session=session, topic=topic, from_agent=from_id,
        body=body, body_file=None, body_stdin=False,
        reply_to=None, status=status, round=round_no, attach=None,
    )
    return do_publish(ns)


def archive_body(session: str, msg: dict) -> Optional[Path]:
    """Auto-archive a round body to <session>/<from>-round-<N>.md. No-op for
    moderator/round-0/missing-round."""
    md = msg.get("metadata") or {}
    rnd = md.get("round")
    fr = msg.get("from")
    if not rnd or not fr or fr == "moderator": return None
    body = "\n".join(p.get("text", "") for p in msg.get("parts", []) if p.get("kind") == "text")
    sd = sdir(session); sd.mkdir(parents=True, exist_ok=True)
    target = sd / f"{fr}-round-{rnd}.md"
    if target.exists():
        target = sd / f"{fr}-round-{rnd}-{int(msg.get('seq', 0)):06d}.md"
    target.write_text(body.rstrip() + "\n", encoding="utf-8")
    return target


# ---- cursors --------------------------------------------------------------

def read_cursor(cp: Path, aid: str) -> dict:
    if not cp.exists():
        return {"agentId": aid, "lastSeenSeq": 0, "updatedAt": now_iso()}
    try:
        d = json.loads(cp.read_text(encoding="utf-8"))
        if not isinstance(d.get("lastSeenSeq"), int): raise ValueError("malformed")
        return d
    except (json.JSONDecodeError, ValueError, OSError):
        bk = cp.with_name(cp.name + f".corrupt.{int(time.time() * 1000)}")
        try: cp.rename(bk); print(f"agent-comm: cursor for {aid} corrupt; backed up to {bk.name}",
                                 file=sys.stderr)
        except OSError: pass
        return {"agentId": aid, "lastSeenSeq": 0, "updatedAt": now_iso()}

def write_cursor(cp: Path, aid: str, seq: int) -> None:
    atomic_write_json(cp, {"agentId": aid, "lastSeenSeq": seq, "updatedAt": now_iso()})


# ---- adaptive wait --------------------------------------------------------

def has_new(md: Path, last: int) -> bool:
    return any(parse_seq(p) > last for p in md.glob("*.json"))

def wait_new(md: Path, last: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    if sys.platform.startswith("linux") and shutil.which("inotifywait"):
        rem = max(1.0, deadline - time.monotonic())
        try:
            subprocess.run(["inotifywait", "-q", "-e", "moved_to,create,close_write",
                            "-t", str(int(rem)), str(md)], check=False, timeout=rem + 5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError): pass
        return has_new(md, last)
    if sys.platform == "darwin" and shutil.which("fswatch"):
        rem = max(1.0, deadline - time.monotonic())
        try:
            subprocess.run(["fswatch", "-1", "--latency=0.1", str(md)], check=False, timeout=rem,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError): pass
        return has_new(md, last)
    delay = 0.1
    while time.monotonic() < deadline:
        if has_new(md, last): return True
        s = min(delay, deadline - time.monotonic())
        if s <= 0: break
        time.sleep(s); delay = min(delay * 1.5, 2.0)
    return has_new(md, last)


# ---- message rendering ----------------------------------------------------

def fmt_msg(msg: dict) -> None:
    md = msg.get("metadata") or {}
    head = []
    if md.get("status"): head.append(f"[{md['status']}]")
    if md.get("round") is not None: head.append(f"Round {md['round']}")
    head += [f"from={msg.get('from')}", f"seq={msg.get('seq')}", msg.get("createdAt", "")]
    print("=" * 72); print(" | ".join(head))
    if msg.get("replyTo"): print(f"reply-to: {msg['replyTo']}")
    print("-" * 72)
    for part in msg.get("parts", []):
        if part.get("kind") == "text": print(part.get("text", ""))
        elif part.get("kind") == "file":
            print(f"[file] {part.get('uri')} ({part.get('size', '?')} bytes)")
    print()


# ---- subscribe / respond --------------------------------------------------

def do_subscribe_wait(session: str, topic: str, as_agent: str, exclude_self: bool,
                      timeout: float, limit: Optional[int]) -> Optional[list[dict]]:
    """Block until deliverable new messages arrive, return them. None on timeout.
    Round-gate filter applies to claimed participants only."""
    apply_gate = is_session_participant(session, as_agent)
    last_pub = compute_last_published_round(session, topic, as_agent) if apply_gate else 0
    cp = cdir(session, topic) / f"{as_agent}.json"
    last = int(read_cursor(cp, as_agent).get("lastSeenSeq", 0))
    md = mdir(session, topic)
    deadline = time.monotonic() + timeout
    while True:
        new_msgs: list[dict] = []
        max_seq = last
        for p in list_msgs(md):
            seq = parse_seq(p)
            if seq <= last: continue
            m = load_msg(p)
            if m is None: continue
            if apply_gate and round_gate_hides(m, as_agent, last_pub):
                continue
            max_seq = max(max_seq, seq)
            if exclude_self and m.get("from") == as_agent: continue
            new_msgs.append(m)
            if limit is not None and len(new_msgs) >= limit: break
        if new_msgs:
            write_cursor(cp, as_agent, max_seq)
            return new_msgs
        if max_seq > last:
            write_cursor(cp, as_agent, max_seq); last = max_seq
        rem = deadline - time.monotonic()
        if rem <= 0: return None
        wait_new(md, last, rem)
        if apply_gate:
            last_pub = compute_last_published_round(session, topic, as_agent)


def cmd_subscribe(a: argparse.Namespace) -> int:
    vid(a.as_agent); ensure_session(a.session, a.topic)
    msgs = do_subscribe_wait(a.session, a.topic, a.as_agent,
                             not a.include_self, a.timeout, a.limit)
    if msgs is None: return EXIT_TIMEOUT
    if a.json: print(json.dumps(msgs, ensure_ascii=False, indent=2))
    else:
        for m in msgs: fmt_msg(m)
    return EXIT_OK


def cmd_respond(a: argparse.Namespace) -> int:
    """Publish + auto-archive body + (unless final or --no-wait) subscribe-and-wait
    for peer's next message. One shell call covers a full round."""
    msg = do_publish(a)
    archive_body(a.session, msg)
    is_final = a.status in ("CONSENSUS", "BLOCKED")
    pub_out = {"messageId": msg["messageId"], "seq": msg["seq"], "filename": msg["_filename"]}
    if a.no_wait or (is_final and not a.wait_final):
        print(json.dumps(pub_out)); return EXIT_OK
    msgs = do_subscribe_wait(a.session, a.topic, a.from_agent, True, a.timeout, None)
    if msgs is None:
        print(json.dumps({**pub_out, "waitTimeout": True}), file=sys.stderr)
        return EXIT_TIMEOUT
    if a.json: print(json.dumps(msgs, ensure_ascii=False, indent=2))
    else:
        for m in msgs: fmt_msg(m)
    return EXIT_OK


# ---- claim ----------------------------------------------------------------

def cmd_claim(a: argparse.Namespace) -> int:
    ensure_session(a.session, a.topic)
    cands = [x.strip() for x in a.as_one_of.split(",") if x.strip()]
    if not cands: die("--as-one-of requires at least one participant id")
    for c in cands: vid(c)
    cdir_p = sdir(a.session) / "claims"; cdir_p.mkdir(parents=True, exist_ok=True)
    sentinel = stagedir(a.session, a.topic) / f"claim-{uuid.uuid4()}.tmp"
    sentinel.write_text(json.dumps({"claimedAt": now_iso(), "pid": os.getpid()}))
    claimed = None
    try:
        for c in cands:
            try:
                os.link(sentinel, cdir_p / f"{c}.json"); claimed = c; break
            except FileExistsError: continue
    finally:
        sentinel.unlink(missing_ok=True)
    if not claimed: die(f"all slots taken: {','.join(cands)}", EXIT_USER)
    peer = next((c for c in cands if c != claimed), "")
    print(json.dumps({"agentId": claimed, "peerId": peer, "sessionId": a.session}))
    return EXIT_OK


# ---- moderator: docs / instructions / decision (orchestrator helpers) -----

def find_doc(name: str) -> Path:
    """Find a markdown doc the moderator reads (protocol, join template).
    Checks ~/.agent-comm/docs/ first (copied), then <repo>/docs/ (run-from-repo,
    docs/ sits next to agent_comm.py)."""
    for p in (home() / "docs" / name,
              Path(__file__).resolve().parent / "docs" / name):
        if p.exists(): return p
    die(f"doc file not found: {name}")

def agent_comm_inline_cmd() -> str:
    """Self-contained invocation prefix for the join card:
    `AGENT_COMM_HOME=... python3 /abs/path/agent_comm.py`. Lets agents copy
    commands verbatim without env or PATH setup. All parts shlex-quoted so
    paths with spaces work."""
    return (f"AGENT_COMM_HOME={shlex.quote(str(home()))} "
            f"python3 {shlex.quote(str(Path(__file__).resolve()))}")

def write_instructions(sid: str, max_rounds: int, participants: list[str],
                       project: Optional[str]) -> None:
    tpl = find_doc("agent-join-template.md").read_text(encoding="utf-8")
    instructions_path(sid).write_text(tpl.format(
        session_id=sid, max_rounds=max_rounds,
        participants_csv=",".join(participants),
        participants_pretty=", ".join(participants),
        project=project or "(no project supplied — operate as if read-only)",
        protocol_path=str(find_doc("protocol.md")),
        decision_path=str(decision_path(sid)),
        transcript_p=str(transcript_path(sid)),
        session_dir=str(sdir(sid)),
        agent_comm_cmd=agent_comm_inline_cmd(),
    ), encoding="utf-8")


def write_decision(sid: str, msgs: list[dict], term: tuple[str, int]) -> Optional[Path]:
    """Synthesize decision.md (in session dir) from each participant's LAST
    published message. Generated entirely by the moderator — no agent writes it.

    Uses last-published-per-participant (not just messages whose round equals
    the final round) so participants that finalized earlier still appear."""
    reason, rnd = term
    meta = read_meta(sid)
    parts = meta.get("participants", [])
    # Each participant's latest message (highest round they published in)
    latest: dict[str, tuple[int, dict]] = {}
    for m in msgs:
        fr = m.get("from"); md = m.get("metadata") or {}; r = md.get("round")
        if fr not in parts or not isinstance(r, int): continue
        if fr not in latest or r > latest[fr][0]:
            latest[fr] = (r, m)
    # Preserve participants list order in the output
    final_msgs = [latest[p][1] for p in parts if p in latest]
    if not final_msgs: return None
    out = decision_path(sid)
    if out.exists(): return out
    title = {"consensus": "Consensus Decision", "blocked": "Unresolved Discussion",
             "mixed": "Mixed Final Positions (No Clean Verdict)",
             "max_rounds": "Final Round Summary"}.get(reason, "Result")
    qpath = sdir(sid) / "question.md"
    question = qpath.read_text(encoding="utf-8").strip() if qpath.exists() else ""
    L = [f"# {title}", "",
         f"**Outcome**: `{reason}` at round {rnd}",
         f"**Session**: `{sid}`",
         f"**Generated**: {now_iso()} (by agent-comm from final-round messages)",
         "", "---", "", "## Question", "", question, "",
         "## Final positions", ""]
    for m in final_msgs:
        st = (m.get("metadata") or {}).get("status", "?")
        body = "\n".join(p.get("text", "") for p in m.get("parts", [])
                         if p.get("kind") == "text").rstrip()
        L += [f"### {m.get('from')} — `{st}`", "", body, ""]
    L += ["---", "",
          "_See `transcript.md` in the session directory for the full discussion._"]
    out.write_text("\n".join(L).rstrip() + "\n", encoding="utf-8")
    return out


def write_transcript(sid: str, msgs: list[dict], term: Optional[tuple[str, int]]) -> None:
    meta = read_meta(sid)
    end = (f"- Ended: {term[0]} at round {term[1]}" if term else "- Status: in progress / aborted")
    L = [f"# Discussion Transcript: {sid}", "",
         f"- Started: {meta.get('createdAt', '')}",
         f"- Question: {meta.get('questionFile', '')}",
         f"- Max rounds: {meta.get('maxRounds')}",
         f"- Participants: {', '.join(meta.get('participants', []))}", end, ""]
    by_round: dict[int, list[dict]] = {}
    for m in msgs:
        r = (m.get("metadata") or {}).get("round")
        by_round.setdefault(int(r) if r is not None else 0, []).append(m)
    for r in sorted(by_round.keys()):
        L += [f"## Round {r}", ""]
        for m in by_round[r]:
            md = m.get("metadata") or {}
            L += [f"### {m.get('from')} — `{md.get('status', '-')}`", "",
                  f"_seq={m.get('seq')} createdAt={m.get('createdAt')}_", ""]
            for part in m.get("parts", []):
                if part.get("kind") == "text":
                    L += [part.get("text", "").rstrip(), ""]
                elif part.get("kind") == "file":
                    L += [f"**Attachment**: `{part.get('uri')}` ({part.get('size', '?')} bytes)", ""]
    transcript_path(sid).write_text("\n".join(L), encoding="utf-8")


# ---- moderator: lifecycle (bootstrap / watch / finalize) ------------------

def detect_termination(state: dict, participants: list[str], max_rounds: int
                       ) -> Optional[tuple[str, int]]:
    """Return (reason, round) when the discussion should end, else None.

    Carry-forward rule: each agent's LAST published status is sticky. Once an
    agent marks CONSENSUS/BLOCKED it exits (per the skill), so we don't require
    it to re-publish in every subsequent round. Conditions:

    - consensus:  every participant's latest status is CONSENSUS (rounds may differ)
    - blocked:    every participant's latest status is BLOCKED
    - mixed:      every participant has finalized, but with a mix of
                  CONSENSUS and BLOCKED — discussion is over, no clean verdict
    - max_rounds: highest round seen >= max_rounds AND no participant is still
                  pending (i.e., still publishing CONTINUE in an earlier round)
    """
    if not state: return None
    last_status: dict[str, str] = {}
    last_round: dict[str, int] = {}
    for r in sorted(state.keys()):
        for agent, status in state[r].items():
            if agent not in last_round or r > last_round[agent]:
                last_round[agent] = r
                last_status[agent] = status
    if set(last_status.keys()) != set(participants): return None  # someone hasn't spoken
    cur = max(last_round.values())
    vals = list(last_status.values())
    final = {"CONSENSUS", "BLOCKED"}
    if all(v == "CONSENSUS" for v in vals): return ("consensus", cur)
    if all(v == "BLOCKED" for v in vals): return ("blocked", cur)
    if all(v in final for v in vals): return ("mixed", cur)  # all done, no clean verdict
    if cur >= max_rounds:
        pending = [a for a in participants
                   if last_round[a] < max_rounds and last_status[a] not in final]
        if not pending: return ("max_rounds", cur)
    return None


def bootstrap_session(sid: str, qf: Path, max_rounds: int,
                      participants: list[str], project: Optional[str]) -> None:
    init_session_dirs(sid)
    qdest = question_dest(sid)
    qdest.write_text(qf.read_text(encoding="utf-8"), encoding="utf-8")
    write_meta(sid, {"sessionId": sid, "schemaVersion": "1.0", "createdAt": now_iso(),
                     "createdBy": os.environ.get("USER") or "unknown",
                     "questionFile": str(qf), "maxRounds": max_rounds,
                     "participants": participants, "project": project, "status": "active"})
    write_instructions(sid, max_rounds, participants, project)
    publish_internal(sid, MODERATOR_ID, qdest.read_text(encoding="utf-8"),
                     status="CONTINUE", round_no=0)


def watch_loop(sid: str, participants: list[str], max_rounds: int) -> tuple[str, int]:
    state: dict[int, dict[str, str]] = {}
    seen: set[str] = set()
    seen_claims: set[str] = set()
    round_first_t: dict[int, float] = {}
    total_bytes = 0
    start_t = time.time()
    claims_p = sdir(sid) / "claims"

    ts0 = time.strftime("%H:%M:%S")
    print(f"\n[{ts0}] watching session {sid}")
    print(f"           participants: {', '.join(participants)} (symmetric — moderator writes decision.md)")
    print(f"           max rounds:   {max_rounds}")
    print(f"           waiting for {len(participants)} agents to claim slots...\n")

    def report_claims():
        if not claims_p.exists(): return
        for cf in sorted(claims_p.iterdir()):
            aid = cf.stem
            if aid in seen_claims: continue
            seen_claims.add(aid)
            ts = time.strftime("%H:%M:%S")
            tail = " — all agents connected ✓" if len(seen_claims) == len(participants) else ""
            print(f"[{ts}] ✓ {aid} claimed slot ({len(seen_claims)}/{len(participants)}){tail}")

    while True:
        report_claims()
        # Moderator subscribes (no claim → no round-gate, sees everything)
        msgs = do_subscribe_wait(sid, DEFAULT_TOPIC, MODERATOR_ID, True, 3.0, None)
        report_claims()  # catch claims that arrived during subscribe
        if msgs is None: continue  # timeout; loop back

        for m in msgs:
            mid = m.get("messageId")
            if mid in seen: continue
            seen.add(mid)
            md = m.get("metadata") or {}
            rnd, st, fr = md.get("round"), md.get("status"), m.get("from")
            body_sz = sum(len(p.get("text", "")) for p in m.get("parts", [])
                          if p.get("kind") == "text")
            total_bytes += body_sz
            if rnd is None or st is None or fr not in participants: continue
            r_int = int(rnd)
            state.setdefault(r_int, {})[fr] = st
            if r_int not in round_first_t:
                round_first_t[r_int] = time.time()
                round_info = "round opened"
            else:
                round_info = f"+{time.time() - round_first_t[r_int]:.0f}s"
            ts = time.strftime("%H:%M:%S")
            print(f"[{ts}] [round {rnd}] {fr}: {st}  ({round_info}, {body_sz:,} bytes)")

        term = detect_termination(state, participants, max_rounds)
        if term:
            total = time.time() - start_t
            print(f"\n  Stats: {fmt_dur(total)} elapsed · {len(seen)} agent messages · "
                  f"{total_bytes:,} bytes of discussion content")
            return term


def finalize(sid: str, term: Optional[tuple[str, int]]) -> None:
    meta = read_meta(sid)
    msgs = fetch_all_messages(sid)
    # If watch_loop didn't reach termination (e.g. user Ctrl+C'd), re-check
    # against the actual published messages — consensus may have been reachable.
    if term is None:
        parts = meta.get("participants", [])
        state: dict[int, dict[str, str]] = {}
        for m in msgs:
            md = m.get("metadata") or {}
            r, fr, st = md.get("round"), m.get("from"), md.get("status")
            if r is not None and fr in parts and st is not None:
                state.setdefault(int(r), {})[fr] = st
        term = detect_termination(state, parts, meta.get("maxRounds", 5))
    meta["status"] = "completed" if term else "aborted"
    meta["terminationReason"] = term[0] if term else "user_aborted"
    meta["endedAt"] = now_iso()
    write_meta(sid, meta)
    write_transcript(sid, msgs, term)
    if term: write_decision(sid, msgs, term)
    # Wake up any agents still blocked on subscribe.
    end_body = (f"Discussion ended: {term[0]} at round {term[1]}. Stop subscribing."
                if term else "Discussion aborted. Stop subscribing.")
    end_round = (term[1] + 1) if term else 0
    try:
        publish_internal(sid, MODERATOR_ID, end_body, status="ENDED", round_no=end_round)
    except SystemExit:
        pass  # transcript+decision already written; don't crash on ENDED failure
    if term: print(f"\n✓ Discussion ended: {term[0]} at round {term[1]}")
    print(f"✓ Transcript: {transcript_path(sid)}")
    dp = decision_path(sid)
    print(f"✓ Decision:   {dp}" if dp.exists() else "  (decision.md not generated)")


# ---- cmd_create -----------------------------------------------------------

def cmd_create(a: argparse.Namespace) -> int:
    sid = a.session_id or gen_session_id()
    parts = parse_participants(a.participants)
    if len(parts) != 2:
        die(f"v1 supports exactly 2 participants, got {len(parts)}: {parts}\n"
            f"  N≥3 is not supported — respond would return on the first peer's reply\n"
            f"  and miss the others. See README.")
    qf = Path(a.question_file)
    if not qf.exists(): die(f"question file not found: {qf}")
    bootstrap_session(sid, qf, a.max_rounds, parts, a.project)
    print(f"\n✓ Session created: {sid}")
    print(f"✓ Instructions:    {instructions_path(sid)}")
    print(f"✓ Outputs:         {transcript_path(sid)}\n                   {decision_path(sid)}")
    print("\nPaste the SAME prompt into each agent (Claude, Codex, …):\n")
    print("─" * 72)
    print("You are joining an agent-comm roundtable discussion. Two agents (you")
    print("and a peer) will discuss a question and converge on a recommendation.")
    print()
    print("To participate, FIRST read this file in full (use your file-reading")
    print("tool) and follow its protocol exactly. Every shell command in it is")
    print("self-contained — no env setup, no PATH changes needed; just copy the")
    print("commands verbatim.")
    print()
    print(f"  {instructions_path(sid)}")
    print()
    print("Start now.")
    print("─" * 72)
    print("\n(Each agent will atomically claim a different slot; same prompt is safe.)")
    print("\nPress Ctrl+C to abort.")
    try:
        term = watch_loop(sid, parts, a.max_rounds)
    except KeyboardInterrupt:
        finalize(sid, None); print("\n✗ Aborted."); return 130
    finalize(sid, term)
    return EXIT_OK


# ---- argparse -------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent-comm",
        description="File-based broadcast messaging for AI agent decision discussions.")
    p.add_argument("--version", action="version", version=f"agent-comm {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common_st(sp):
        sp.add_argument("--session", required=True); sp.add_argument("--topic", default=DEFAULT_TOPIC)

    # USER-FACING: create a discussion session
    cr = sub.add_parser("create", help="start a moderated discussion (USER entry point)")
    cr.add_argument("--question-file", required=True)
    cr.add_argument("--max-rounds", type=int, default=5)
    cr.add_argument("--project")
    cr.add_argument("--participants", default=DEFAULT_PARTICIPANTS,
                    help=f"comma-separated agent ids (default: {DEFAULT_PARTICIPANTS})")
    cr.add_argument("--session-id", help="override auto-generated session id")
    cr.set_defaults(func=cmd_create)

    # AGENT-FACING: discussion primitives
    cl = sub.add_parser("claim", help="atomically claim an agent slot")
    common_st(cl)
    cl.add_argument("--as-one-of", required=True,
                    help="comma-separated participant ids in priority order")
    cl.set_defaults(func=cmd_claim)

    rs = sub.add_parser("respond", help="publish + auto-archive + wait-for-peer in one call")
    common_st(rs)
    rs.add_argument("--from", dest="from_agent", required=True)
    rs.add_argument("--body"); rs.add_argument("--body-file")
    rs.add_argument("--body-stdin", action="store_true", help="read body from stdin (heredoc-friendly)")
    rs.add_argument("--reply-to"); rs.add_argument("--round", type=int)
    rs.add_argument("--status", choices=["CONTINUE", "CONSENSUS", "BLOCKED"], default="CONTINUE")
    rs.add_argument("--attach", action="append")
    rs.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    rs.add_argument("--json", action="store_true")
    rs.add_argument("--no-wait", action="store_true",
                    help="publish only; do not wait for peer reply")
    rs.add_argument("--wait-final", action="store_true",
                    help="wait for peer even when status is CONSENSUS/BLOCKED (default: skip)")
    rs.set_defaults(func=cmd_respond)

    sb = sub.add_parser("subscribe", help="block until new messages arrive (AGENT)")
    common_st(sb)
    sb.add_argument("--as", dest="as_agent", required=True)
    sb.add_argument("--include-self", action="store_true")
    sb.add_argument("--exclude-self", action="store_true", help="(default)")
    sb.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    sb.add_argument("--json", action="store_true"); sb.add_argument("--limit", type=int)
    sb.set_defaults(func=cmd_subscribe)

    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    try: sys.exit(main())
    except KeyboardInterrupt: sys.exit(130)
    except BrokenPipeError: sys.exit(0)
