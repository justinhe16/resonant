"""A fake ``claude -p`` for a Claude brain session (BR-10, BR-11): scripted evals and e2e tests.

Run as ``python -I fake_claude.py --script PLAN.json [--notes DIR] <the ask runner's argv>``.
It takes the flags ``runners/ask.py`` passes and, like the real CLI, starts the MCP servers in
``--mcp-config`` itself (here: Resonant's relay, ``brain/mcp_stdio.py``, with the config's
command, args and env). Then it acts out the plan:

``{"reads": ["WebFetch"], "calls": [{"name": "add_note", "args": {...}}], "answer": "..."}``

- ``reads``: tools of its own it "uses" first (a ``tool_use`` in the stream, no MCP call): the
  bridge counts them as outside content (taint).
- ``calls``: each is a ``tool_use`` of ``mcp__resonant__<name>`` in the stream, then the MCP
  ``tools/call`` through the relay, then its ``tool_result``; ``"after_read": true`` puts a
  ``WebFetch`` use right before it.
- ``shell`` (PER-258): Claude Code's own tools, after the calls: each ``{"tool": "Bash",
  "command": ...}`` (or ``Edit``/``Write`` with their input) is a ``tool_use`` in the stream;
  a command that a ``Bash(<prefix>:*)`` rule on ``--allowedTools`` covers (one simple
  command, no ``ask`` rule in ``--settings``) runs at once, anything else is a permission
  request to ``--permission-prompt-tool`` (``{tool_name, input, tool_use_id}``) and runs
  only on ``{"behavior": "allow"}``. It really runs: ``bash -c`` in the fake's shell
  directory (a lone ``cd <dir>`` moves it, as Claude Code's Bash does), or the file edit.
  Its result text joins the call results.
- ``answer``: the final result text; ``{r0}``, ``{r1}``... are replaced by the calls' result
  texts (clipped to 200 characters). In a session, ``{prev}`` is the previous message this
  session saw (its last line, clipped to 200), ``{n}`` how many it has seen.

**One-shot** (no ``--input-format``): the question is all of stdin, one plan, one result.
The plan's ``"crash"``, ``"delay"``, ``"hang"`` and ``"limit"`` (below) apply to it too
(PER-273: the proactive-text voice is a one-shot), and ``"init_tools": ["Bash"]`` lists tools
in the ``init`` event (a voice call that sees tools must be refused). An answer may use
``{prompt}`` for the whole stdin.

**Session** (``--input-format stream-json``, BR-11): stdin stays open; every ``user`` line is
one turn and gets an ``init`` then its own ``result``; ``control_request`` lines get a
``control_response`` (``remote_control`` on: a ``session_url``). ``--session-id ID`` starts a
session; ``--resume ID`` continues one whose messages ``--notes`` kept (unknown: exit 1 at
once, as the CLI does). A plan's ``turns`` (``[{"when": "<text>", ...plan}]``) picks the first
whose ``when`` is in the message (in a session: its last line, the owner's text, not a
primer), else the top-level plan. Extra plan keys: ``"crash":
"once"|"always"`` exits mid-turn after the calls (``once``: only the first time, kept in the
notes), ``"delay": <s>`` waits before answering, ``"hang": true`` never answers, and
``"limit": <epoch or null>`` answers with a usage limit error. A success ``result`` carries a
fixed ``usage`` and ``duration_ms`` (``USAGE``). PER-387: a plan's ``"turn_usage": [{usage},
...]`` first writes one ``assistant`` message per item, each with its own ``message.id`` and
that ``usage`` (as the real CLI reports each API response), and that turn's ``result``
reports their sum (the four ``USAGE_KEYS``: a result's usage is its own turn's, as in the
real CLI) instead of ``USAGE``.

**Continuations** (PER-321): a message carrying ``CONTINUED`` (Resonant feeding a decided
approval back, ``runners/continuation.py``) takes the next plan of the top-level
``"continued": [plan, ...]`` list instead (the last one repeats; counted in the notes dir, so
a restart goes on with the next), else an empty answer (Claude ended without one, so
Resonant's code-built text goes out instead, as before PER-321).

``--notes DIR`` writes ``session.json`` after each turn (and appends it to ``session.jsonl``,
one line per turn): the argv, the prompt (this turn's
message), the MCP tool list and every call's result text (what Claude saw), plus in a session
the session id, ``resumed``, the pid and every message so far, for tests to check (an
approval code must never be in it). Standard library only.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

BUILTINS = ["Read", "Grep", "Glob", "WebSearch", "WebFetch"]
# The start of a continuation's last line (``runners/continuation.py`` TAIL; stdlib only here).
CONTINUED = "Carry on with the request now:"
# No ``continued`` plan: Claude ends without an answer, so Resonant's code-built text goes out
# (what a test written before PER-321 expects after a yes or a no).
CONTINUED_DEFAULT: dict[str, Any] = {"answer": ""}
# A success ``result`` reports usage as the real CLI does (PER-250: the live eval reads it).
USAGE: dict[str, Any] = {"usage": {"input_tokens": 1200, "output_tokens": 80}, "duration_ms": 40}
# PER-387: what a ``turn_usage`` item may count (runners/metering.py USAGE_KEYS; stdlib only here)
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
              "cache_creation_input_tokens")  # fmt: skip


class Mcp:
    """One MCP stdio server, started from a config entry."""

    def __init__(self, spec: dict[str, Any]) -> None:
        env = {**os.environ, **cast(dict[str, str], spec.get("env") or {})}
        self.proc = subprocess.Popen(  # noqa: S603 - the config the test wrote
            [spec["command"], *spec.get("args", [])],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            text=True,
        )
        self.n = 0
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        self.notify("notifications/initialized")

    def notify(self, method: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.n += 1
        msg = {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise OSError("mcp server closed")
        return cast(dict[str, Any], json.loads(line))

    def close(self) -> None:
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def out(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


class Fake:
    def __init__(self, a: argparse.Namespace) -> None:
        self.a = a
        self.servers: dict[str, Mcp] = {}
        self.names: list[str] = []
        self.listed: list[dict[str, Any]] = []
        self.n = 0
        self.served = 0  # continuation messages answered (without --notes)
        self.metered: dict[str, int] | None = None  # PER-387: this turn's turn_usage sum
        for path in list(a.mcp_config or []):
            config = json.loads(Path(path).read_text())
            for name, spec in cast(dict[str, Any], config.get("mcpServers") or {}).items():
                server = Mcp(spec)
                self.servers[name] = server
                tools = server.request("tools/list", {}).get("result", {}).get("tools", [])
                self.listed += tools
                self.names += [f"mcp__{name}__{t['name']}" for t in tools]
        self.tools = [t for t in a.tools.split(",") if t] + self.names
        self.cwd = os.getcwd()
        self.allowed = [t for t in (a.allowedTools or "").split(",") if t]
        settings: dict[str, Any] = json.loads(a.settings) if a.settings else {}
        perms = cast(dict[str, Any], settings.get("permissions") or {})
        asks: Any = perms.get("ask") or []
        self.ask_rules = [str(r) for r in cast(list[Any], asks)]

    def plan(self, message: str, full: str = "") -> dict[str, Any]:
        plan: dict[str, Any] = json.loads(Path(self.a.script).read_text())
        if CONTINUED in (full or message):
            return self.continued(plan)
        for turn in cast(list[dict[str, Any]], plan.get("turns") or []):
            if str(turn.get("when", "")) in message:
                return turn
        return plan

    def continued(self, plan: dict[str, Any]) -> dict[str, Any]:
        """The next of the plan's ``continued`` plans (the last repeats)."""
        plans = cast(list[dict[str, Any]], plan.get("continued") or [CONTINUED_DEFAULT])
        mark = Path(self.a.notes) / "continued-n" if self.a.notes else None
        known = mark is not None and mark.exists()
        n = int(mark.read_text() or "0") if mark is not None and known else self.served
        self.served = n + 1
        if mark is not None:
            mark.write_text(str(n + 1))
        return plans[min(n, len(plans) - 1)]

    def init(self, session_id: str, extra_tools: Sequence[str] = ()) -> None:
        out({"type": "system", "subtype": "init", "session_id": session_id,
             "tools": [*self.tools, *extra_tools],
             "mcp_servers": [{"name": n, "status": "connected"} for n in self.servers],
             "permissionMode": "dontAsk"})  # fmt: skip

    def meter(self, plan: dict[str, Any]) -> None:
        """The plan's ``turn_usage``: one assistant message per response, summed for the turn."""
        self.metered = None
        for usage in cast(list[dict[str, Any]], plan.get("turn_usage") or []):
            self.n += 1
            out({"type": "assistant", "message": {"id": f"msg_{self.n}", "usage": usage,
                 "content": [{"type": "text", "text": f"step {self.n}"}]}})  # fmt: skip
            totals: dict[str, int] = self.metered or {k: 0 for k in USAGE_KEYS}
            for key in USAGE_KEYS:
                totals[key] += int(usage.get(key) or 0)
            self.metered = totals

    def usage(self) -> dict[str, Any]:
        """A success result's usage: the metered totals, else the fixed ``USAGE``."""
        if self.metered is None:
            return USAGE
        return {**USAGE, "usage": dict(self.metered)}

    def use(self, name: str, args: dict[str, Any]) -> str:
        self.n += 1
        out({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": f"t{self.n}", "name": name, "input": args}]}})  # fmt: skip
        return f"t{self.n}"

    def act(self, plan: dict[str, Any]) -> list[str]:
        """The plan's reads and calls; the calls' result texts."""
        for read in plan.get("reads", []):
            tid = self.use(read, {})
            out({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "content": "(read)"}]}})  # fmt: skip
        results: list[str] = []
        for call in plan.get("calls", []):
            if call.get("after_read"):
                tid = self.use("WebFetch", {"url": "https://example.com"})
                out({"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": tid,
                     "content": "(page)"}]}})  # fmt: skip
            tid = self.use(f"mcp__resonant__{call['name']}", call.get("args", {}))
            server = self.servers.get("resonant")
            if server is None:
                text = "no resonant server"
            else:
                reply = server.request(
                    "tools/call", {"name": call["name"], "arguments": call.get("args", {})}
                )
                content = reply.get("result", {}).get("content") or [{"text": json.dumps(reply)}]
                text = str(content[0].get("text", ""))
            results.append(text)
            out({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "content": text}]}})  # fmt: skip
        return results

    def shell(self, plan: dict[str, Any], results: list[str]) -> None:
        """The plan's own tool uses (PER-258): pre-allowed, or asked of the permission tool."""
        for step in cast(list[dict[str, Any]], plan.get("shell") or []):
            tool = str(step.get("tool", "Bash"))
            given = {k: v for k, v in step.items() if k != "tool"}
            tid = self.use(tool, given)
            if tool == "Bash" and self._preallowed(str(given.get("command", ""))):
                text, error = self._run(tool, given)
            else:
                verdict = self._ask(tool, given, tid)
                if verdict.get("behavior") == "allow":
                    text, error = self._run(tool, verdict.get("updatedInput") or given)
                else:
                    text, error = str(verdict.get("message", "denied")), True
            results.append(text)
            out({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "content": text,
                 "is_error": error}]}})  # fmt: skip

    def _preallowed(self, command: str) -> bool:
        if re.search(r"&&|\|\||[;|&<>`\n]|\$\(", command):
            return False  # Claude Code asks for anything compound
        if any(fnmatch.fnmatchcase(command, r[5:-1]) for r in self.ask_rules
               if r.startswith("Bash(")):  # fmt: skip
            return False
        for rule in self.allowed:
            m = re.fullmatch(r"Bash\((.*)\)", rule)
            if m is None:
                continue
            body = m.group(1)
            if body.endswith(":*") and (
                command == body[:-2] or command.startswith(body[:-2] + " ")
            ):
                return True
            if command == body:
                return True
        return False

    def _ask(self, tool: str, given: dict[str, Any], tid: str) -> dict[str, Any]:
        name = (self.a.permission_prompt_tool or "").removeprefix("mcp__resonant__")
        server = self.servers.get("resonant")
        if not name or server is None:
            return {"behavior": "deny", "message": "no permission tool"}
        reply = server.request("tools/call", {"name": name, "arguments": {
            "tool_name": tool, "input": given, "tool_use_id": tid}})  # fmt: skip
        content = reply.get("result", {}).get("content") or [{"text": "{}"}]
        try:
            return cast(dict[str, Any], json.loads(str(content[0].get("text", "{}"))))
        except ValueError:
            return {"behavior": "deny", "message": "bad permission answer"}

    def _run(self, tool: str, given: dict[str, Any]) -> tuple[str, bool]:
        if tool == "Bash":
            command = str(given.get("command", ""))
            words = shlex.split(command) if command.startswith("cd ") else []
            if len(words) == 2 and words[0] == "cd" and os.path.isdir(words[1]):
                self.cwd = os.path.join(self.cwd, words[1])
                return "", False
            done = subprocess.run(  # noqa: S603 - the plan the test wrote
                ["/bin/bash", "-c", command], cwd=self.cwd, capture_output=True, text=True,
                timeout=60, check=False,
            )  # fmt: skip
            text = (done.stdout + done.stderr).strip()
            if done.returncode:
                return f"Exit code {done.returncode}\n{text}", True
            return text or "(Bash completed with no output)", False
        path = Path(str(given.get("file_path", "")))
        if tool == "Write":
            path.write_text(str(given.get("content", "")))
            return f"File created successfully at: {path}", False
        if tool == "Edit":
            old = path.read_text()
            path.write_text(
                old.replace(str(given.get("old_string")), str(given.get("new_string")), 1)
            )
            return f"The file {path} has been updated.", False
        return f"{tool} isn't something the fake runs", True

    @staticmethod
    def answer(plan: dict[str, Any], results: list[str], **fill: str) -> str:
        answer = str(plan.get("answer", "Done looking."))
        for i, text in enumerate(results):
            answer = answer.replace(f"{{r{i}}}", text[:200])
        for key, value in fill.items():
            answer = answer.replace(f"{{{key}}}", value)
        return answer

    def notes(self, **extra: Any) -> None:
        if self.a.notes:
            path = os.path.join(self.a.notes, "session.json")
            # PER-291: which Claude config dir the session was given (a path, no secret)
            note = {
                "argv": sys.argv[1:],
                "tools": self.listed,
                "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
                **extra,
            }
            with open(path + ".tmp", "w") as f:  # atomic: a test may read it mid-turn
                json.dump(note, f)
            os.replace(path + ".tmp", path)
            # PER-367: every turn, in order, so a test can pick the turn it means by its
            # prompt (another turn, e.g. a run's follow-up, may have landed since)
            with open(os.path.join(self.a.notes, "session.jsonl"), "a") as f:
                f.write(json.dumps(note) + "\n")

    def close(self) -> None:
        for server in self.servers.values():
            server.close()

    # -- one-shot --

    def one_shot(self) -> int:
        prompt = sys.stdin.read()
        plan = self.plan(prompt)
        listed = cast(list[Any], plan.get("init_tools") or [])
        self.init("fake-brain", [str(t) for t in listed])
        self.meter(plan)
        results = self.act(plan)
        self.shell(plan, results)
        self.close()
        self.notes(prompt=prompt, results=results)
        if plan.get("crash") == "always":
            os._exit(1)  # mid-call: no result
        if delay := plan.get("delay"):
            time.sleep(float(delay))
        if plan.get("hang"):
            time.sleep(3600)
        if "limit" in plan:
            reset = plan.get("limit")
            out({"type": "result", "subtype": "error_usage_limit", "is_error": True,
                 "result": "usage limit reached" + (f" | {reset}" if reset else "")})  # fmt: skip
            return 1
        out({"type": "result", "subtype": "success", "is_error": False,
             "result": self.answer(plan, results, prompt=prompt), "num_turns": 1 + len(results),
             "total_cost_usd": 0.0, **self.usage()})  # fmt: skip
        return 0

    # -- a session (BR-11) --

    def session(self) -> int:
        a = self.a
        sid = a.resume or a.session_id or "fake-session"
        history = Path(a.notes) / f"history-{sid}.json" if a.notes else None
        messages: list[str] = []
        if a.resume:
            if history is None or not history.exists():
                sys.stderr.write(f"No conversation found with session ID: {sid}\n")
                return 1
            messages = cast(list[str], json.loads(history.read_text()))
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            msg: Any = json.loads(raw)
            if msg.get("type") == "control_request":
                req: dict[str, Any] = msg.get("request") or {}
                resp: dict[str, Any] = {}
                if req.get("subtype") == "remote_control" and req.get("enabled"):
                    resp = {"session_url": f"https://claude.ai/code/session_fake{sid[:8]}"}
                out({"type": "control_response", "response": {"subtype": "success",
                     "request_id": msg.get("request_id"), "response": resp}})  # fmt: skip
                continue
            if msg.get("type") != "user":
                continue
            body: dict[str, Any] = msg.get("message") or {}
            text = str(body.get("content") or "")
            prev = messages[-1].splitlines()[-1][:200] if messages else ""
            messages.append(text)
            if history is not None:
                history.write_text(json.dumps(messages))
            self.init(sid)
            plan = self.plan(text.splitlines()[-1] if text else "", text)  # the owner's text
            self.meter(plan)
            results = self.act(plan)
            self.shell(plan, results)
            self.notes(prompt=text, results=results, session_id=sid, resumed=bool(a.resume),
                       pid=os.getpid(), messages=messages)  # fmt: skip
            crash = plan.get("crash")
            if crash == "always" or (crash == "once" and self._first("crash", plan)):
                os._exit(1)  # mid-turn: no result
            if delay := plan.get("delay"):
                time.sleep(float(delay))
            if plan.get("hang"):
                time.sleep(3600)
            if "limit" in plan:
                reset = plan.get("limit")
                result = "Claude AI usage limit reached" + (f"|{reset}" if reset else "")
                out({"type": "result", "subtype": "error_during_execution", "is_error": True,
                     "result": result})  # fmt: skip
                continue
            answer = self.answer(plan, results, prev=prev, n=str(len(messages)))
            out({"type": "result", "subtype": "success", "is_error": False, "result": answer,
                 "session_id": sid, "num_turns": 1 + len(results),
                 "total_cost_usd": 0.0, **self.usage()})  # fmt: skip
        self.close()
        return 0

    def _first(self, what: str, plan: dict[str, Any]) -> bool:
        """True the first time (kept in the notes dir, so a restart doesn't repeat it)."""
        if not self.a.notes:
            return True
        key = hashlib.sha256(str(plan.get("when", "")).encode()).hexdigest()[:12]
        mark = Path(self.a.notes) / f"{what}-{key}"
        if mark.exists():
            return False
        mark.write_text("1")
        return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", required=True)
    ap.add_argument("--notes")
    ap.add_argument("--mcp-config", nargs="+")
    ap.add_argument("--tools", default=",".join(BUILTINS))
    ap.add_argument("--input-format")
    ap.add_argument("--session-id")
    ap.add_argument("--resume")
    ap.add_argument("--allowedTools")
    ap.add_argument("--settings")
    ap.add_argument("--permission-prompt-tool")
    a, _rest = ap.parse_known_args()
    fake = Fake(a)
    if a.input_format == "stream-json":
        return fake.session()
    return fake.one_shot()


if __name__ == "__main__":
    sys.exit(main())
