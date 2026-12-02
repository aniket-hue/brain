# brain

Local memory for Claude Code: one SQLite file (`~/.brain/brain.db`), one stdlib Python CLI, hooks. No server.

```bash
brain import        # memory files + dale lessons (also runs at every session start)
brain recall <text> # what a prompt would inject, logs nothing
brain show <id>     # full text + links
brain stats
brain savings       # usage page at ~/.brain/savings.html
```

Hooks in `~/.claude/settings.json`: SessionStart and UserPromptSubmit run `brain.py hook`.
