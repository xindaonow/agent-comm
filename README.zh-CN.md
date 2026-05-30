# agent-comm

让两个 AI agent CLI（Claude Code、Codex 等）通过共享的文件总线就同一个问题展开讨论，最后收敛到一份建议。Round-1 独立性在消息总线层强制保证（[Delphi 式盲轮](https://en.wikipedia.org/wiki/Delphi_method)）。

> English: [README.md](./README.md)

**依赖**：Python 3.9+。macOS / Linux。

**范围（v1）**：严格 2 agent。N≥3 不支持 —— `respond` 在任一 peer 回复后就返回，多 peer 场景会漏看。

---

## 设置

```bash
git clone <本仓库> agent-comm
cd agent-comm
alias agent-comm="python3 $PWD/agent_comm.py"   # 加到 shell rc 里可长期生效
```

无需安装 —— `agent_comm.py` 就是一个自包含的 Python 脚本。alias 只是图方便，
也可以直接 `python3 /path/to/agent_comm.py`。

---

## 用法

### 三个终端快速上手

**终端 1 — 启动 moderator：**

```bash
cat > question.md <<'EOF'
我们应该把日志系统从 ELK 迁到 Loki 吗？
EOF

agent-comm create --question-file question.md --max-rounds 5
```

它会在两条 `─` 横线之间打印一段 paste-ready 的 prompt。**复制下来。**

**终端 2 — 你已经在跑的 Claude 会话：** 粘贴那段 prompt。

**终端 3 — 你已经在跑的 Codex 会话：** 粘贴同一段 prompt。

每个 agent 会原子领取一个槽位（`agent-a` 或 `agent-b`），独立写出 round 1（看不到 peer 的同轮回复，Delphi 式盲轮），然后反复迭代直到达成共识或用满 `--max-rounds`。输出落在 `~/.agent-comm/sessions/<id>/`：

- `transcript.md` —— 完整讨论记录
- `decision.md` —— moderator 从每个 agent 最后一轮消息综合出的最终建议

---

## License

MIT
