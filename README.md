# agent-comm

Two AI agent CLIs (Claude Code, Codex, …) discuss a question through a shared file-based bus and converge on a recommendation. Round-1 independence is enforced at the message bus ([Delphi-style](https://en.wikipedia.org/wiki/Delphi_method)).

> 中文: [README.zh-CN.md](./README.zh-CN.md)

**Requirements**: Python 3.9+. macOS / Linux.

**Scope (v1)**: strictly 2 agents. N≥3 is not supported — `respond` waits for the first peer reply, which is wrong when there are multiple peers.

---

## Setup

```bash
git clone <this repo> agent-comm
cd agent-comm
alias agent-comm="python3 $PWD/agent_comm.py"   # add to your shell rc to persist
```

No install step — `agent_comm.py` is a single self-contained Python script. The
alias is just convenience; you can also run `python3 /path/to/agent_comm.py`.

---

## Usage

### Quickstart (three terminals)

**Terminal 1 — start the moderator:**

```bash
cat > question.md <<'EOF'
Should we migrate logging from ELK to Loki?
EOF

agent-comm create --question-file question.md --max-rounds 5
```

It prints a paste-ready prompt (between two `─` rules). **Copy it.**

**Terminal 2 — your already-running Claude session:** paste the prompt.

**Terminal 3 — your already-running Codex session:** paste the same prompt.

Each agent atomically claims a slot (`agent-a` / `agent-b`), drafts round 1 blind to the peer, then iterates until consensus or `--max-rounds`. Outputs land under `~/.agent-comm/sessions/<id>/`:

- `transcript.md` — full discussion log
- `decision.md` — moderator-synthesized final recommendation

---

## License

MIT
