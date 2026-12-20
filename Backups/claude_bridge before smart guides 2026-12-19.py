#!/usr/bin/env python3
"""Local bridge for the HTML Lab pages in this folder.

- Binds to 127.0.0.1 only.
- Serves any .html file in this folder (default: HTML Lab Template.html), with a
  random per-run token filled in wherever the page contains __BRIDGE_TOKEN__.
- POST /api/ask   plain text reply (Claude Prompt page).
- POST /api/lab   Ask Claude in the lab: one Claude conversation per lab file.
- POST /api/session  start a new conversation, or compact it, for one lab file.
  All run the Claude Code CLI in print mode with all tools disabled. The prompt
  goes to the CLI on stdin, never on the command line.
- Requests need the right Host, an allowed Origin ("null" is a lab file opened
  from disk) and the key. The key is kept in WORKDIR/key.js, which local files
  can load and web pages cannot.

Started at login by ~/Library/LaunchAgents/com.htmllab.claude-bridge.plist.
By hand:  python3 claude_bridge.py   then open http://127.0.0.1:8800/
"""
import html as htmllib
import http.server
import itertools
import json
import os
import re
import shlex
import argparse
import base64
import hashlib
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import page_edit

HOST = "127.0.0.1"
PORT = 8800
HERE = Path(__file__).resolve().parent
DEFAULT_PAGE = "HTML Lab Template.html"
CLAUDE = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
TIMEOUT_SECONDS = 300
MAX_PROMPT_CHARS = 20000
MAX_CONTEXT_CHARS = 60000
MAX_FILES = 5
MAX_ATTACH_BYTES = 30 * 1024 * 1024
WORKDIR = os.path.expanduser("~/.claude-bridge-workdir")
SESSIONS = Path(WORKDIR) / "sessions.json"
TOKEN_PLACEHOLDER = "__BRIDGE_TOKEN__"
ALLOWED_ORIGINS = {"null", f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}
# The HTML Lab Editor extension (HTML Lab Extension/). Web pages and local files cannot send its Origin.
EXTENSION_ORIGIN = "chrome-extension://ddfjkbkocjdmbcojkjhnciogmadmoebl"
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
LOCK = threading.Lock()
SAVE_LOCK = threading.Lock()
LABS = Path(WORKDIR) / "labs.json"          # labs outside this folder that the bridge may serve and save
BACKUPS = Path(WORKDIR) / "backups"
PROJECT = re.compile(r'(<script type="application/json" id="hl-project">)(.*?)(</script>)', re.S)
MAX_PROJECT_BYTES = 30 * 1024 * 1024

LAB_SYSTEM = (
    "You edit and create visual HTML on an HTML Lab canvas. Reply with one JSON object and nothing "
    "else: no prose, no code fences. Choose one shape:\n"
    '{"action":"replace","html":"..."} to change the selected target. html is the whole replacement '
    "for the target only: one root element with the same tag. Change only what was asked. Keep every "
    "other attribute, class, child and the element order exactly as they are. Use inline styles for "
    "new styling; do not add class names.\n"
    '{"action":"new","designs":[{"name":"short name","w":number,"h":number,"html":"..."}]} for new '
    "designs (1 to 4): each a single root element with inline styles only, sized to w by h px.\n"
    '{"action":"none","message":"..."} if you cannot do it or need to ask something.\n'
    "A switch is a button with aria-pressed. Its on colour is its inline background while on, and "
    "also its data-on-bg attribute: when recolouring a switch, set data-on-bg to the new on colour, "
    "and only change the visible background if it is currently on.\n"
    "No script tags, event-handler attributes, or external images, fonts or links. Do not invent "
    "facts or figures. The HTML given in each request is the current state and overrides anything "
    "earlier in the conversation."
)


def run_claude(prompt, system=None):
    """Run the Claude Code CLI once with tools off. Returns (ok, text)."""
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    args = [CLAUDE, "-p", "--no-session-persistence"]
    if system:
        args += ["--append-system-prompt", system]
    args += ["--tools", ""]
    try:
        result = subprocess.run(args, input=prompt, capture_output=True, text=True,
                                timeout=TIMEOUT_SECONDS, cwd=WORKDIR, env=env)
    except subprocess.TimeoutExpired:
        return False, f"Timed out after {TIMEOUT_SECONDS} seconds."
    except FileNotFoundError:
        return False, f"Claude Code CLI not found at {CLAUDE}."
    if result.returncode != 0:
        return False, (result.stderr or result.stdout or f"Exit code {result.returncode}").strip()
    return True, result.stdout.strip()


# ---------- text reply (Claude Prompt page) ----------

def md_to_html(text):
    """Escape everything first, then turn a small set of Markdown into tags."""
    out, in_list = [], False
    for raw in htmllib.escape(text, quote=False).split("\n"):
        line = raw.rstrip()
        bullet = re.match(r"^\s*[-*]\s+(.*)$", line)
        if bullet:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append("<li>" + inline_md(bullet.group(1)) + "</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        out.append(inline_md(line) + "<br>" if line else "")
    if in_list:
        out.append("</ul>")
    return "".join(out).replace("<br></ul>", "</ul>").rstrip("<br>")


def inline_md(s):
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    return s


# ---------- Ask Claude in the lab ----------

def build_lab_prompt(body):
    sel = body.get("selection")
    if sel:
        parts = [f"Selected target: {sel['label']}.", f"Target HTML:\n{sel['html']}"]
        if sel.get("context"):
            parts.append(f"The design it sits inside (for reference only):\n{sel['context'][:MAX_CONTEXT_CHARS]}")
    else:
        parts = ["Nothing is selected, so there is no target to replace.",
                 f"Designs on the page: {json.dumps(body.get('designs', [])[:50])}"]
    return "\n\n".join(parts) + f"\n\nRequest: {body['prompt']}"


def clean_html(s):
    s = re.sub(r"<script\b.*?</script\s*>", "", s, flags=re.I | re.S)
    s = re.sub(r"<script\b[^>]*>", "", s, flags=re.I)
    s = re.sub(r"<(iframe|object|embed|link|meta|base|form)\b[^>]*>", "", s, flags=re.I)
    s = re.sub(r"\son\w+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", s, flags=re.I)
    s = re.sub(r"javascript:", "", s, flags=re.I)
    return s


def wrap(inner, w, h):
    return (f'<div style="position:relative;box-sizing:border-box;width:{w}px;height:{h}px;'
            f'overflow:hidden">{inner}</div>')


def parse_reply(text, has_target):
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end < start:
        return {"action": "none", "message": text.strip()[:8000]}
    data = json.loads(t[start:end + 1])
    action = data.get("action")
    if action == "none":
        return {"action": "none", "message": str(data.get("message", ""))[:8000]}
    if action == "replace" and has_target and isinstance(data.get("html"), str):
        return {"action": "replace", "html": clean_html(data["html"]).strip()}
    out = []
    for d in (data.get("designs") or [])[:4] if action == "new" else []:
        w, h = d.get("w"), d.get("h")
        if not (isinstance(d.get("html"), str) and isinstance(w, (int, float)) and isinstance(h, (int, float))):
            continue
        w, h = int(w), int(h)
        if 40 <= w <= 1600 and 40 <= h <= 1600:
            out.append({"name": str(d.get("name", "Design"))[:80], "w": w, "h": h,
                        "html": wrap(clean_html(d["html"]), w, h)})
    if not out:
        raise ValueError("Claude's reply had nothing usable.")
    return {"action": "new", "designs": out}


# ---------- model and thinking settings ----------

MODELS = [("claude-opus-5-5", "Opus 5.5"), ("claude-sonnet-5-5", "Sonnet 5.5"), ("claude-fable-5-2", "Fable 5.2"),
          ("claude-haiku-5-5", "Haiku 5.5"), ("claude-fable-5-1", "Fable 5.1"), ("claude-haiku-4-5", "Haiku 4.5"),
          ("claude-sonnet-5", "Sonnet 5"), ("claude-opus-5", "Opus 5"), ("claude-fable-5", "Fable 5"),
          ("claude-opus-4-8", "Opus 4.8"), ("claude-opus-4-7", "Opus 4.7"), ("claude-opus-4-6", "Opus 4.6"),
          ("claude-sonnet-4-6", "Sonnet 4.6")]
EFFORTS = [("low", "Low"), ("medium", "Medium"), ("high", "High"), ("xhigh", "xHigh"), ("max", "Max")]
MODEL_IDS = {m for m, _ in MODELS}
EFFORT_IDS = {e for e, _ in EFFORTS}
DEFAULTS = {"model": "claude-sonnet-5-5", "effort": "medium"}
SETTINGS = Path(WORKDIR) / "settings.json"


def pick(value, allowed, fallback):
    return value if isinstance(value, str) and value in allowed else fallback


def load_settings():
    try:
        data = json.loads(SETTINGS.read_text())
    except (OSError, ValueError):
        data = {}
    return {"model": pick(data.get("model"), MODEL_IDS, DEFAULTS["model"]),
            "effort": pick(data.get("effort"), EFFORT_IDS, DEFAULTS["effort"])}


MIN_COMPACT = 100000   # Claude Code's own minimum


def saved_compact():
    """The auto-compact points chosen in the panel, per model."""
    try:
        data = json.loads(SETTINGS.read_text()).get("compact") or {}
        return {k: v for k, v in data.items() if k in MODEL_IDS and isinstance(v, int) and v >= MIN_COMPACT}
    except (OSError, ValueError, AttributeError):
        return {}


def compact_at(model):
    """The panel's value for this model, else the one set in Claude Code, else 0 (automatic)."""
    if model in saved_compact():
        return saved_compact()[model]
    try:
        own = json.loads((Path.home() / ".claude" / "settings.json").read_text())
        return int(own["modelSettings"][model]["autoCompactWindow"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def settings_request(body):
    cur = load_settings()
    compact = saved_compact()
    if "model" in body:
        if not isinstance(body["model"], str) or body["model"] not in MODEL_IDS:
            return {"ok": False, "error": "Unknown model."}
        cur["model"] = body["model"]
    if "effort" in body:
        if not isinstance(body["effort"], str) or body["effort"] not in EFFORT_IDS:
            return {"ok": False, "error": "Unknown thinking level."}
        cur["effort"] = body["effort"]
    if "compact" in body:
        n = body["compact"]
        if n is None:
            compact.pop(cur["model"], None)
        elif type(n) is int and MIN_COMPACT <= n <= 2000000:
            compact[cur["model"]] = n
        else:
            return {"ok": False, "error": "Auto-compact must be at least 100,000 tokens."}
    if "model" in body or "effort" in body or "compact" in body:
        SETTINGS.write_text(json.dumps({**cur, "compact": compact}, indent=1))
    chosen = {m: compact_at(m) for m, _ in MODELS}
    return {"ok": True, **cur, "compact_at": chosen,
            "models": [{"id": i, "label": l} for i, l in MODELS],
            "efforts": [{"id": i, "label": l} for i, l in EFFORTS]}


# ---------- one conversation per lab file ----------

def load_sessions():
    try:
        data = json.loads(SESSIONS.read_text())
    except (OSError, ValueError):
        return {}
    out = {}
    for k, v in data.items():
        if isinstance(v, str):
            out[k] = {"id": v, "tokens": 0, "window": 0}
        elif isinstance(v, dict) and isinstance(v.get("id"), str):
            out[k] = {"id": v["id"], "tokens": int(v.get("tokens") or 0), "window": int(v.get("window") or 0), "cwd": str(v.get("cwd") or "")}
    return out


def save_session(key, sid, tokens=None, window=0, cwd=""):
    data = load_sessions()
    if sid:
        old = data.get(key, {})
        data[key] = {"id": sid, "tokens": old.get("tokens", 0) if tokens is None else tokens,
                     "window": window or old.get("window", 0), "cwd": cwd or old.get("cwd", "")}
    else:
        data.pop(key, None)
    SESSIONS.write_text(json.dumps(data, indent=1))


PROJECTS = Path.home() / ".claude" / "projects"


def session_path(sid):
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", sid or ""):
        return ""
    return next((str(p) for p in PROJECTS.glob(f"*/{sid}.jsonl")), "")


def records(chunk):
    for line in chunk.split(b"\n"):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            yield d


def session_summary(path):
    """Folder, title, context size and date of one transcript, or None if it is not a conversation.

    The title is the name given with /rename, else the first thing typed."""
    try:
        stat = path.stat()
        with open(path, "rb") as f:
            head = f.read(600000)
            f.seek(max(0, stat.st_size - 600000))
            tail = f.read()
    except OSError:
        return None
    cwd, first, name, tokens = "", "", "", 0
    for d in records(head):
        cwd = cwd or d.get("cwd") or ""
        if d.get("type") == "custom-title":
            name = d.get("customTitle") or name
        if first or d.get("type") != "user" or d.get("isMeta") or d.get("isSidechain") or d.get("isCompactSummary"):
            continue
        c = (d.get("message") or {}).get("content")
        if isinstance(c, list):
            c = " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
        c = str(c or "").strip()
        if c and not c.startswith(("<", "Caveat:", "[Request interrupted")):
            first = " ".join(c.split())[:140]
    for d in records(tail):
        cwd = cwd or d.get("cwd") or ""
        if d.get("type") == "custom-title":
            name = d.get("customTitle") or name
        elif d.get("type") == "assistant" and not d.get("isSidechain"):
            u = (d.get("message") or {}).get("usage") or {}
            n = input_tokens(u) + int(u.get("output_tokens") or 0)
            tokens = n or tokens
        elif d.get("type") == "system" and d.get("subtype") == "compact_boundary":
            tokens = 0
    if not cwd or not (name or first):
        return None
    return {"id": path.stem, "title": name or first, "cwd": cwd, "tokens": tokens, "when": int(stat.st_mtime),
            "messages": message_count(path)}


def message_count(path):
    """How many things were typed and how many replies were written, over the whole transcript."""
    seen = set()
    try:
        with open(path, "rb") as f:
            for line in f:
                if b'"type":"user"' not in line and b'"type":"assistant"' not in line:
                    continue
                if b'"tool_use_id"' in line or (b'"type":"assistant"' in line and b'"type":"text"' not in line):
                    continue   # tool traffic: skipped unread, it is most of a transcript
                for d in records(line):
                    if d.get("type") not in ("user", "assistant") or d.get("isMeta") or d.get("isSidechain") or d.get("isCompactSummary"):
                        continue
                    m = d.get("message") or {}
                    c = m.get("content")
                    if isinstance(c, list):
                        c = " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
                    if str(c or "").strip():
                        seen.add(m.get("id") or d.get("uuid"))
    except OSError:
        pass
    return len(seen)


SUMMARIES = {}   # path -> (mtime, summary), so unchanged transcripts are read once


def list_sessions():
    files = []
    for p in PROJECTS.glob("*/*.jsonl"):
        if "claude-mem" in p.parent.name or not re.fullmatch(r"[0-9a-fA-F-]{36}", p.stem):
            continue
        try:
            files.append((p.stat().st_mtime, p))
        except OSError:
            pass
    out = []
    for _, p in sorted(files, reverse=True):
        mtime = _
        if SUMMARIES.get(p, (None,))[0] != mtime:
            SUMMARIES[p] = (mtime, session_summary(p))
        if SUMMARIES[p][1]:
            out.append(SUMMARIES[p][1])
    return out


def input_tokens(u):
    return sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def file_blocks(files):
    """Content blocks for the panel's attachments. Raises ValueError with a message for the user."""
    if not isinstance(files, list) or len(files) > MAX_FILES:
        raise ValueError(f"Up to {MAX_FILES} attachments at a time.")
    blocks = []
    for f in files:
        if not (isinstance(f, dict) and isinstance(f.get("data"), str) and isinstance(f.get("name"), str)):
            raise ValueError("An attachment could not be read.")
        name, kind, data, media = f["name"][:200], f.get("kind"), f["data"], f.get("media_type")
        blocks.append({"type": "text", "text": f"Attached file: {name}"})
        if kind == "image" and media == "image/png":
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": data}})
        elif kind == "pdf":
            blocks.append({"type": "document",
                           "source": {"type": "base64", "media_type": "application/pdf", "data": data}})
        elif kind == "text" and len(data) <= 200000:
            blocks.append({"type": "text", "text": data})
        else:
            raise ValueError(f"{name} can't be attached.")
    return blocks


# How much of what Claude did is sent to the panel. Long output is cut, and the panel says how many lines were left out.
TRACE_LINES = 200         # lines of one action's output
TRACE_CHARS = 12000       # characters of one action's output
TRACE_INPUT = 20000       # characters of an edit's or write's text, so the panel can show the change
TRACE_SAY = 4000          # characters of one thing Claude says


def result_event(name, given, part):
    """What one action returned, shortened for the panel. Edits and writes keep their text so the change can be shown."""
    content = part.get("content")
    if isinstance(content, list):
        content = "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict) and c.get("type") == "text")
    lines = str(content or "").rstrip("\n").split("\n") if content else []
    shown = "\n".join(lines[:TRACE_LINES])[:TRACE_CHARS]
    shown_count = len(shown.split("\n")) if shown else 0
    keep = {k: str(given[k])[:TRACE_INPUT] for k in ("file_path", "old_string", "new_string", "content", "command", "pattern", "url", "description") if k in given}
    return {"name": name, "input": keep, "text": shown, "more": len(lines) - shown_count, "error": bool(part.get("is_error"))}


def claude_turn(prompt, sid, model, effort, progress=None, cwd="", blocks=None, tools=None):
    """One turn, resuming sid if given. Returns (ok, text, session_id, usage).

    usage = {"context": tokens now in the conversation, "job": output tokens, "input": input tokens,
    "window": the model's context limit or 0}. progress(usage) is called while the reply streams;
    until Claude reports the real output count it is estimated from the text length."""
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    args = [CLAUDE, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--append-system-prompt", (TOOLS_SYSTEM.format(**{k: tools[k] for k in ("lab", "first", "last")}) if tools and "first" in tools else
             LAB_SYSTEM + (JSON_TOOLS_SYSTEM.format(lab=tools["lab"]) if tools else "")),
            "--strict-mcp-config", "--model", model, "--effort", effort]
    if tools:
        # Everything the CLI would ask about in a terminal is put to the panel instead.
        args += ["--tools", "default", "--permission-mode", tools.get("mode", "manual"), "--permission-prompt-tool", "stdio"]
    else:
        args += ["--tools", ""]
    if sid:
        args += ["--resume", sid]
    if blocks or tools:
        # With attachments or tools the prompt goes in as one JSON user message instead of plain text.
        args += ["--input-format", "stream-json"]
        text_block = {"type": "text", "text": prompt}
        # A skill is only recognised when its /name comes first.
        content = [text_block] + (blocks or []) if prompt.startswith("/") else (blocks or []) + [text_block]
        prompt = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
    if model in saved_compact():
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(saved_compact()[model])
    use = {"context": 0, "job": 0, "input": 0, "window": 0}
    result, compacted, chars, last, timed_out = None, None, 0, 0.0, []
    with tempfile.TemporaryFile("w+") as errors:
        try:
            proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                                    text=True, cwd=cwd or WORKDIR, env=env)
        except FileNotFoundError:
            return False, f"Claude Code CLI or the session's folder was not found.", sid, use
        def clock():
            t = threading.Timer(TIMEOUT_SECONDS if not tools else 3600, lambda: (timed_out.append(1), proc.kill()))
            t.start()
            return t
        timer = clock()
        reading, calls = {}, {}
        if tools:
            RUNNING.update(proc=proc, stopped=False)
        other = []
        try:
            try:
                proc.stdin.write(prompt)
                proc.stdin.flush()
                if not tools:
                    proc.stdin.close()   # with tools it stays open, to answer permission questions
            except BrokenPipeError:
                pass
            for line in proc.stdout:
                try:
                    data = json.loads(line)
                    kind = data.get("type")
                except (ValueError, AttributeError):
                    other.append(line)
                    continue
                if kind == "result":
                    result = data
                    if tools:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                elif kind == "control_request" and tools:
                    timer.cancel()   # time spent waiting for the user does not count
                    reply = control_reply(data, tools["emit"], tools["allowed"])
                    timer = clock()
                    try:
                        proc.stdin.write(json.dumps(reply) + "\n")
                        proc.stdin.flush()
                    except OSError:
                        pass
                elif kind in ("assistant", "user") and tools:
                    for part in (data.get("message") or {}).get("content") or []:
                        if not isinstance(part, dict):
                            continue
                        if part.get("type") == "text" and kind == "assistant":
                            said = str(part.get("text") or "").strip()
                            if said:
                                tools["emit"]({"say": said[:TRACE_SAY]})
                        elif part.get("type") == "tool_use":
                            given = part.get("input") or {}
                            calls[part.get("id")] = (str(part.get("name") or ""), given)
                            if part.get("name") == "Read":
                                reading[part.get("id")] = str(given.get("file_path") or "")
                            tools["emit"]({"tool": {"name": part.get("name"), "input": {
                                k: str(given[k])[:300] for k in ("file_path", "command", "pattern", "url", "skill") if k in given}}})
                        elif part.get("type") == "tool_result":
                            name, given = calls.pop(part.get("tool_use_id"), ("", {}))
                            if not part.get("is_error") and part.get("tool_use_id") in reading:
                                tools["seen"].add(os.path.realpath(reading[part["tool_use_id"]]))
                            tools["emit"]({"result": result_event(name, given, part)})
                elif kind == "system" and data.get("subtype") == "compact_boundary":
                    compacted = int((data.get("compact_metadata") or {}).get("post_tokens") or 0)
                elif kind == "stream_event" and progress:
                    ev = data.get("event") or {}
                    urgent = False
                    if ev.get("type") == "message_start":
                        use["input"] = input_tokens((ev.get("message") or {}).get("usage") or {})
                        urgent = True
                    elif ev.get("type") == "content_block_delta":
                        d = ev.get("delta") or {}
                        chars += len(d.get("text") or d.get("thinking") or "")
                        use["job"] = max(use["job"], chars // 4)
                    elif ev.get("type") == "message_delta":
                        real = int((ev.get("usage") or {}).get("output_tokens") or 0)
                        if real:
                            use["job"], urgent = real, True
                    else:
                        continue
                    if urgent or time.monotonic() - last > 0.15:
                        last = time.monotonic()
                        use["context"] = use["input"] + use["job"]
                        progress(dict(use, estimate=not urgent or ev.get("type") == "message_start"))
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
        if tools and RUNNING.pop("stopped", False):
            return False, "Stopped.", sid, use
        if timed_out:
            return False, f"Timed out after {TIMEOUT_SECONDS} seconds.", sid, use
        if result is None:
            errors.seek(0)
            msg = (errors.read() or "".join(other) or f"Exit code {proc.returncode}").strip()[:600]
            return False, msg, sid, use
    ok = proc.returncode == 0 and not result.get("is_error")
    u = result.get("usage") or {}
    use["job"] = int(u.get("output_tokens") or 0)
    use["input"] = use["input"] or input_tokens(u)
    use["context"] = use["input"] + use["job"]
    if compacted is not None:
        use["context"] = compacted   # 0 means unknown until the next reply
    models = result.get("modelUsage") or {}
    for name, m in models.items():
        if name.startswith(model):
            use["window"] = int((m or {}).get("contextWindow") or 0)
    errs = result.get("errors") or []
    text = str(result.get("result") or ("" if ok else "; ".join(map(str, errs)) or "Claude Code failed."))
    return ok, text, result.get("session_id") or sid, use


# ---------- the job log: one line per request, so a lost prompt or a failure can be found again ----------

JOBS = Path(WORKDIR) / "jobs.jsonl"
JOBS_KEEP = 2000                    # newest jobs kept
JOBS_MAX_BYTES = 20 * 1024 * 1024
JOBS_LOCK = threading.Lock()


def log_job(entry):
    """Append one job to jobs.jsonl, readable only by this user. Logging never breaks a job."""
    try:
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with JOBS_LOCK:
            Path(WORKDIR).mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(JOBS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as out:
                out.write(line)
            lines = JOBS.read_text(encoding="utf-8").splitlines(keepends=True)
            kept = lines[-JOBS_KEEP:]
            while len(kept) > 1 and sum(len(l.encode("utf-8")) for l in kept) > JOBS_MAX_BYTES:
                kept.pop(0)
            if len(kept) < len(lines):
                fd, tmp = tempfile.mkstemp(dir=WORKDIR, suffix=".tmp")   # owner-only by default
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    out.writelines(kept)
                os.replace(tmp, JOBS)
    except Exception as err:
        print(f"Could not write the job log: {err}", file=sys.stderr)


def job_entry(body, started, reply, record):
    """What is kept about one request. The prompt is kept whole; designs and attachments are not."""
    key = str(body.get("file") or "")
    cur = load_settings()
    sel = body.get("selection") if isinstance(body.get("selection"), dict) else None
    files = body.get("files") if isinstance(body.get("files"), list) else []
    error = str(reply.get("error") or "")
    outcome = ("succeeded" if reply.get("ok") else "stopped" if error == "Stopped."
               else "failed" if record.get("ran") else "rejected")   # rejected: refused before Claude was called
    entry = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(started)),
        "seconds": round(time.time() - started, 1),
        "outcome": outcome,
        "kind": "demo" if record.get("demo") else "request",
        "lab": key,
        "session": (load_sessions().get(key) or {}).get("id"),
        "model": pick(body.get("model"), MODEL_IDS, cur["model"]),
        "effort": pick(body.get("effort"), EFFORT_IDS, cur["effort"]),
        "mode": body.get("mode"),
        "prompt": str(body.get("prompt") or "")[:100000],
        "target": record.get("target") or (sel and {"id": sel.get("id"), "label": str(sel.get("label"))[:200]}),
        "files": [{"name": str(f.get("name"))[:200], "size": f.get("size")} for f in files if isinstance(f, dict)],
    }
    if error:
        entry["error"] = error[:4000]
    for k in ("context_tokens", "context_window", "job_tokens", "input_tokens", "action", "restarted"):
        if k in reply:
            entry[k] = reply[k]
    if reply.get("designs"):
        entry["designs_added"] = len(reply["designs"])
    return entry


def lab_request(body, progress=None, emit=None):
    """Run one request and write it to the job log, whatever happens."""
    started, record = time.time(), {}
    try:
        reply = run_lab_request(body, progress, emit, record)
    except Exception as err:
        log_job(job_entry(body, started, {"ok": False, "error": f"Bridge error: {type(err).__name__}: {err}"}, record))
        raise
    log_job(job_entry(body, started, reply, record))
    return reply


def run_lab_request(body, progress, emit, record):
    key = str(body.get("file") or "unknown")
    if page_file(key) == HERE / DEFAULT_PAGE:
        return {"ok": False, "error": "This is the template. Copy the file first, then ask in the copy."}
    demo = re.fullmatch(r"\s*/demo(?:\s+([123]))?\s*", str(body.get("prompt") or ""))
    if demo:   # a script: Claude is never called
        record["demo"] = True
        return demo_request(key, demo.group(1), emit)
    cur = load_settings()
    model = pick(body.get("model"), MODEL_IDS, cur["model"])
    effort = pick(body.get("effort"), EFFORT_IDS, cur["effort"])
    s = load_sessions().get(key) or {}
    sid = s.get("id")
    folder = lab_folder(key) if emit else ""
    cwd = s.get("cwd") or folder
    files = body.get("files") or []
    if not isinstance(files, list) or len(files) > MAX_FILES:
        return {"ok": False, "error": f"Up to {MAX_FILES} attachments at a time."}
    paths, inline = [], []
    for f in files:
        if isinstance(f, dict) and f.get("kind") == "path":
            path = os.path.realpath(str(f.get("path") or ""))
            if not folder or not os.path.isfile(path):
                return {"ok": False, "error": f"{f.get('name')} is no longer there."}
            paths.append(path)
        else:
            inline.append(f)
    try:
        blocks = file_blocks(inline)
        notes = [f"Attached file: {p}" for p in paths]
        if folder:
            for f in inline:
                if f.get("kind") == "image":
                    shot = keep_shot(f["data"], f["name"])
                    paths.append(shot)
                    notes.append(f"The picture {f['name'][:200]} above is also saved at {shot}")
    except ValueError as err:
        return {"ok": False, "error": str(err)}
    # Pictures already inside a design are swapped for short names on the way out and back.
    pictures = []

    def hide(text):
        def one(m):
            pictures.append(m.group(0))
            return f"hl-data:{len(pictures) - 1};"
        return DATA_URL.sub(one, text)

    sel = body.get("selection")
    if sel:
        sel = dict(sel, html=hide(sel["html"]), context=hide(sel.get("context") or ""))
    asked, skill = body["prompt"], re.match(r"^/([\w:.\-]+)\s*", body["prompt"])
    if skill and folder:
        asked = asked[skill.end():] or "Follow the skill."
    editing = bool(emit and folder) and uses_blocks(page_file(key).read_text(encoding="utf-8"))
    if editing and sel:
        sel = dict(sel, label=f"{sel['label']} (in the design block data-id={sel.get('id')})")
    prompt = build_lab_prompt(dict(body, selection=sel, prompt=asked))
    if editing and not sel:
        prompt = f"Request: {asked}"
    ref = reference_prompt(page_file(key), sel, asked) if editing and sel else None
    if ref:   # the lab keeps one tag per line: say where the selection is, not what it contains
        prompt = ref
    elif sel and len(sel["html"]) > MAX_CONTEXT_CHARS:   # only a selection sent whole has a size limit
        return {"ok": False, "error": "That selection is too big to edit. Select a smaller part."}
    if notes:
        prompt += "\n\n" + "\n".join(notes)
    if skill and folder:
        prompt = f"/{skill.group(1)} {prompt}"
    elif folder:
        # A skill named later in the sentence: the sentence stays whole and the skill is also put first.
        known = set(list_skills(key)["skills"])
        named = next((n for n in (w.rstrip(".") for w in re.findall(r"(?<!\S)/([\w:.\-]+)(?![\w/])", body["prompt"])) if n in known), None)
        if named:
            prompt = f"/{named} {prompt}"
    tools, before = None, None
    if editing:
        target = page_file(key)
        try:
            before, first, last = prepare_turn(target)
        except (OSError, ValueError, KeyError, TypeError) as err:
            return {"ok": False, "error": f"The lab file could not be read: {err}"}
        tools = {"lab": str(target), "first": first, "last": last, "emit": emit, "allowed": set(paths), "seen": set()}
        cwd = cwd if os.path.isdir(cwd) else folder
    elif emit and folder:   # an older lab: designs come back in the reply
        tools = {"lab": str(page_file(key)), "emit": emit, "allowed": set(paths), "seen": set()}
        cwd = cwd if os.path.isdir(cwd) else folder
    if tools:
        # A page with no mode switch keeps asking, as it did before.
        tools["mode"] = pick(body.get("mode"), ("auto", "manual", "acceptEdits", "plan"), "manual")
    record["ran"] = True
    if tools and tools.get("first"):
        record["target"] = {"lines": [tools["first"], tools.get("last")]}
    ok, text, new_sid, use = claude_turn(prompt, sid, model, effort, progress, cwd, blocks, tools)
    restarted = False
    if not ok and sid and "No conversation found" in text:
        save_session(key, None)
        restarted = True
        cwd = folder
        ok, text, new_sid, use = claude_turn(prompt, None, model, effort, progress, cwd, blocks, tools)
    # Claude may have edited the file even if the turn then failed or was stopped.
    sync = {"sync": finish_turn(target, before, tools["allowed"] | tools["seen"], folder)} if editing else {}
    if not ok:
        return {"ok": False, "error": text, **sync}
    save_session(key, new_sid, use["context"], use["window"], cwd)
    usage = {"context_tokens": use["context"], "context_window": use["window"],
             "job_tokens": use["job"], "input_tokens": use["input"]}
    if editing:
        message = (sync["sync"].get("problem", "") + "\n" + text.strip()).strip()
        return {"ok": True, "restarted": restarted, "action": "none", "message": message[:8000], **usage, **sync}
    try:
        reply = parse_reply(text, bool(body.get("selection")))
    except (ValueError, KeyError, TypeError, AttributeError) as err:
        if not tools:
            return {"ok": False, "error": f"Could not use the reply: {err}", **usage}
        reply = {"action": "none", "message": text.strip()}   # an ordinary answer, as in a terminal

    def finish(html):
        html = re.sub(r"hl-data:(\d+);", lambda m: pictures[int(m.group(1))] if int(m.group(1)) < len(pictures) else "", html)
        return embed_files(html, tools["allowed"] | tools["seen"], folder) if tools else html

    if reply.get("html"):
        reply["html"] = finish(reply["html"])
    for design in reply.get("designs") or []:
        design["html"] = finish(design["html"])
    return {"ok": True, "restarted": restarted, **usage, **reply}


# ---------- /demo: every panel state from a script, with no model call ----------

DEMO_NAME = "Ask Claude demo"
DEMO_NEXT = {}   # lab -> which of the three demo jobs is next
DEMO_HTML = ('<div style="width:320px;height:150px;box-sizing:border-box;padding:18px;background:#fff;'
             'font:14px/1.6 system-ui,sans-serif;color:#141413">\n<div style="font-weight:600">League table</div>\n'
             '<div style="font-weight:400">Points 42</div>\n<div>Safe to edit or delete.</div>\n</div>')


class DemoStopped(Exception):
    pass


def demo_write(target, change):
    """Change the demo design in the lab file the way Claude would. Returns the page's sync."""
    before, _, _ = prepare_turn(target)
    with SAVE_LOCK:
        state = read_state(before)
        pg = next((p for p in state["pages"] if p["id"] == state.get("active")), state["pages"][0])
        found = next((q for p in state["pages"] for q in p["pieces"]
                      if q.get("kind") == "design" and q.get("name") == DEMO_NAME), None)
        if found:
            found["html"] = change(found["html"])
        else:
            pid = max([state.get("next", 1)] + [q["id"] + 1 for p in state["pages"] for q in p["pieces"]])
            low = max([40] + [q["y"] + q["h"] + GAP for q in pg["pieces"]])
            pg["pieces"].append({"id": pid, "kind": "design", "name": DEMO_NAME, "x": 40, "y": low,
                                 "w": 320, "h": 150, "html": DEMO_HTML, "comp": None})
            state["next"] = pid + 1
        write_file(target, before, render_file(before, *split(state)))
    return finish_turn(target, before, set(), str(target.parent))


def demo_has(target):
    state = read_state(target.read_text(encoding="utf-8")) or {"pages": []}
    return any(q.get("name") == DEMO_NAME for p in state["pages"] for q in p["pieces"])


def demo_flip(html):
    if "font-weight:400" in html:
        return html.replace("font-weight:400", "font-weight:700", 1)
    return html.replace("font-weight:700", "font-weight:400", 1)


def demo_request(key, chosen, emit):
    target = page_file(key) if emit else None
    if not target or not uses_blocks(target.read_text(encoding="utf-8")):
        return {"ok": False, "error": "The demo needs a current lab opened through the bridge."}
    job = int(chosen) if chosen else DEMO_NEXT.get(key, 1)
    stop = RUNNING["demo"] = threading.Event()
    sync = {}

    def pause(seconds):
        if stop.wait(seconds):
            raise DemoStopped

    def tool(name, **given):
        emit({"tool": {"name": name, "input": given}})
        pause(1.5)

    def ask(name, given):
        allow, halt, extra = ask_panel(emit, name, given)
        if halt or stop.is_set():
            raise DemoStopped
        return allow, extra

    def done(message):
        DEMO_NEXT[key] = job % 3 + 1
        return {"ok": True, "action": "none", "message": message, **sync}

    try:
        if not demo_has(target):
            emit({"sync": demo_write(target, demo_flip)})
        path = str(target)
        if job == 1:
            emit({"quiet": 5})
            pause(1)
            tool("Read", file_path=path)
            tool("Grep", pattern="Points")
            emit({"tool": {"name": "Edit", "input": {"file_path": path}}})
            pause(10)   # long enough to show "Still waiting"
            emit({"quiet": 60})
            html = next(q["html"] for p in read_state(target.read_text(encoding="utf-8"))["pages"]
                        for q in p["pieces"] if q.get("name") == DEMO_NAME)
            old = re.search(r"font-weight:[47]00(?=\">Points)", html)
            old = old.group(0) if old else "font-weight:400"
            allowed, _ = ask("Edit", {"file_path": path, "old_string": old, "new_string": demo_flip(old)})
            if not allowed:
                return done("Not changed, because you chose Deny. Type /demo for the next part.")
            sync = {"sync": demo_write(target, demo_flip)}
            return done("Done. The points row changed weight. Try **Undo edit**, then type `/demo` again.")
        if job == 2:
            tool("Read", file_path=path)
            q = "Which row should stand out?"
            allowed, extra = ask("AskUserQuestion", {"questions": [{"question": q, "header": "Row", "multiSelect": False,
                "options": [{"label": "Points"}, {"label": "Goal difference"}, {"label": "Both"}]}]})
            picked = (extra.get("answers") or {}).get(q, "nothing") if allowed else "nothing"
            pause(1)
            allowed, extra = ask("ExitPlanMode", {"plan": "1. Find the `Points` row\n2. Make the figures **bold**\n"
                                                  "3. Line up the columns\n4. Check the design at `320 x 150`"})
            plan = ("You started the plan." if allowed else
                    f"You replied: {extra['message']}" if extra.get("message") else "You chose to keep planning.")
            tool("Read", file_path=path)
            parts = "\n\n".join(f"## Part {n}\n\nThis is a long reply, here so that the panel grows to its limit and "
                                 f"then scrolls.\n\n- A bullet with `inline code`\n- A second bullet in **bold**"
                                 for n in range(1, 6))
            return done(f"You picked: {picked}. {plan}\n\nType `/demo` again for the last part.\n\n{parts}")
        tool("Read", file_path=path)
        sync = {"sync": demo_write(target, demo_flip)}
        emit({"tool": {"name": "Edit", "input": {"file_path": path}}})
        pause(120)   # waiting for Stop
        return done("Stop was not pressed. Type `/demo 3` to try again.")
    except DemoStopped:
        DEMO_NEXT[key] = job % 3 + 1
        return {"ok": False, "error": "Stopped.", **sync}
    finally:
        RUNNING.pop("demo", None)


def session_request(body, progress=None):
    key = str(body.get("file") or "unknown")
    s = load_sessions().get(key) or {}
    action = body.get("action")
    if action == "info":
        sid = s.get("id", "")
        return {"ok": True, "id": sid, "path": session_path(sid) if sid else "",
                "context_tokens": s.get("tokens", 0), "context_window": s.get("window", 0)}
    if action == "list":
        return {"ok": True, "sessions": list_sessions(), "current": s.get("id", ""),
                "home": str(Path.home())}
    if action == "use":
        path = session_path(str(body.get("id") or ""))
        found = path and session_summary(Path(path))
        if not found:
            return {"ok": False, "error": "That session could not be found."}
        if not os.path.isdir(found["cwd"]):
            return {"ok": False, "error": f"That session's folder no longer exists: {found['cwd']}"}
        data = load_sessions()
        data[key] = {"id": found["id"], "tokens": found["tokens"], "window": 0, "cwd": found["cwd"]}
        SESSIONS.write_text(json.dumps(data, indent=1))
        return {"ok": True}
    if action == "new":
        save_session(key, None)
        return {"ok": True, "message": "New conversation. The next request starts fresh."}
    if action == "compact":
        if not s.get("id"):
            return {"ok": True, "message": "No conversation to compact yet."}
        cur = load_settings()
        ok, text, new_sid, use = claude_turn("/compact", s["id"], cur["model"], cur["effort"], progress=progress, cwd=s.get("cwd", ""))
        if not ok:
            return {"ok": False, "error": text}
        save_session(key, new_sid, use["context"], use["window"])
        return {"ok": True, "message": "Conversation compacted."}
    if action in ("terminal", "folder") and body.get("id"):   # any session in the list, found by its id only
        path = session_path(str(body.get("id")))
        found = path and session_summary(Path(path))
        if not found or not os.path.isdir(found["cwd"]):
            return {"ok": False, "error": "That session or its folder could not be found."}
        s = {"id": found["id"], "cwd": found["cwd"]}
    if action == "folder":
        if not s.get("cwd"):
            return {"ok": False, "error": "No folder for this conversation."}
        try:
            subprocess.run(["open", s["cwd"]], check=True, capture_output=True, timeout=15)
        except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired) as err:
            return {"ok": False, "error": f"Could not open the folder: {err}"}
        return {"ok": True, "message": "Opened in Finder."}
    if action == "terminal":
        if not s.get("id"):
            return {"ok": False, "error": "No conversation yet. Send a request first."}
        cmd = f'cd {shlex.quote(s.get("cwd") or WORKDIR)} && claude --resume {shlex.quote(s["id"])}'
        cmd = cmd.replace("\\", "\\\\").replace('"', '\\"')   # escape for an AppleScript string
        try:
            subprocess.run(["osascript", "-e", f'tell application "Terminal" to do script "{cmd}"',
                            "-e", 'tell application "Terminal" to activate'],
                           check=True, capture_output=True, text=True, timeout=15)
        except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired) as err:
            return {"ok": False, "error": f"Could not open Terminal: {err}"}
        return {"ok": True, "message": "Opened in Terminal."}
    return {"ok": False, "error": "Unknown action."}


# ---------- tools: only for labs opened through the bridge ----------

TOOL_ORIGINS = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}
ASK_WAIT_SECONDS = 600
ASKS = {}                       # permission questions waiting for the panel: id -> {"event", "allow", "stop"}
RUNNING = {}                    # the turn in progress: {"proc", "stopped"}
SHOTS = Path(WORKDIR) / "shots"  # pictures that were never files, kept for a day so they have a path
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp", ".svg": "image/svg+xml", ".heic": "image/png"}
DATA_URL = re.compile(r"data:image/[a-z+.\-]+;base64,[A-Za-z0-9+/=]{200,}")
FILE_REF = re.compile(r"""hl-file:(/[^"'<>)]+)""")

TOOLS_SYSTEM = (
    "You are Claude Code, opened from the panel of an HTML Lab, a design canvas stored in one file: "
    "{lab}\n"
    "Work as you would in a terminal: edit that file yourself, then reply in plain words saying what you "
    "did and anything you did not do. The user approves risky actions in the panel.\n"
    "The designs are in lines {first} to {last}, between <!-- hl-designs --> and <!-- /hl-designs -->. "
    "Read only those lines (offset and limit). Change nothing else in the file: the rest is the editor "
    "and its data, and any change outside those markers is undone. For this panel, editing those blocks "
    "directly replaces any instruction to use claude_bridge.py or not to edit lab files by hand. You can "
    "and should edit the file yourself, and you must not run claude_bridge.py. A request to change "
    "something means change that design or element where it is, even if other instructions say to add a "
    "new version such as a v2. Add a new design only when the user asks for a new one, a copy or a version.\n"
    "One design is one block:\n"
    '<script type="text/html" data-design="Name" data-id="7" data-page="1" data-x="40" data-y="40" '
    'data-w="400" data-h="300">\n<div style="width:400px;height:300px">...</div>\n</script>\n'
    "To change a design, edit inside its block. To add one, put a new block before the closing marker "
    "with data-design, data-w and data-h and no data-id; add data-page, data-x or data-y only if it "
    "matters. To delete one, remove its block. Never change a data-id. Each design is one root element "
    "with inline styles only, sized to its data-w by data-h; if you resize it, change both. No scripts, "
    "event-handler attributes, or external images, fonts or links. Leave hl-pic: references as they are. "
    'To put one of the user\'s image files into a design write <img src="hl-file:/absolute/path.png">.\n'
    "An attached picture is something to rebuild from real elements unless the user asks for the picture "
    "itself. Do not change or add wording from it, and do not invent facts or figures."
)


JSON_TOOLS_SYSTEM = (
    "\n\nYou have your normal Claude Code tools and are working in the folder of the lab file {lab}. "
    "Use them as the request needs; the user approves risky actions in the panel. Never write to that "
    "lab file or run claude_bridge.py on it: your designs and changes reach it only through your JSON "
    "reply, even where other instructions describe another way to add designs to a lab. Your final "
    'message must still be the one JSON object; to answer a question or report what you did, use '
    '{{"action":"none","message":"..."}}. To put one of the user\'s image files into a design, write '
    'its absolute path as <img src="hl-file:/absolute/path.png">; the lab replaces it with the picture.'
)


def lab_folder(key):
    target = page_file(key)
    return str(target.parent) if target else ""


def answer(body):
    waiting = ASKS.get(str(body.get("id") or ""))
    if not waiting:
        return {"ok": False, "error": "That question is no longer waiting."}
    waiting["allow"], waiting["stop"] = body.get("allow") is True, body.get("stop") is True
    given = body.get("answers")
    if isinstance(given, dict):
        waiting["answers"] = {str(k)[:2000]: str(v)[:4000] for k, v in list(given.items())[:10]}
    waiting["message"] = str(body.get("message") or "")[:MAX_PROMPT_CHARS]
    waiting["event"].set()
    return {"ok": True}


def stop_turn():
    proc = RUNNING.get("proc")
    for waiting in list(ASKS.values()):
        waiting["allow"], waiting["stop"] = False, True
        waiting["event"].set()
    if RUNNING.get("demo"):
        RUNNING["demo"].set()
    if proc and proc.poll() is None:
        RUNNING["stopped"] = True
        proc.kill()
    return {"ok": True}


def ask_panel(emit, tool, given):
    """Put one question to the panel and wait. Returns (allow, stop, extra). No answer means no."""
    qid = secrets.token_urlsafe(12)
    waiting = ASKS[qid] = {"event": threading.Event(), "allow": False, "stop": False}
    try:
        if not emit({"ask": {"id": qid, "tool": tool, "input": given}}):
            return False, False, {}
        end = time.monotonic() + ASK_WAIT_SECONDS
        while time.monotonic() < end:
            if waiting["event"].wait(3):
                return waiting["allow"], waiting["stop"], waiting
            if not emit({"waiting": qid}):   # the page went away
                break
        return False, False, {}
    finally:
        ASKS.pop(qid, None)
        emit({"asked": qid})


def control_reply(data, emit, allowed_reads):
    """The CLI's permission question, answered. Anything unrecognised is refused."""
    req = data.get("request") or {}
    rid = data.get("request_id")
    if req.get("subtype") != "can_use_tool":
        return {"type": "control_response", "response": {"subtype": "error", "request_id": rid, "error": "Unsupported."}}
    tool, given = str(req.get("tool_name") or ""), req.get("input") or {}
    if tool == "Read" and os.path.realpath(str(given.get("file_path") or "")) in allowed_reads:
        allow, stop, extra = True, False, {}   # the user attached this file themselves
    else:
        allow, stop, extra = ask_panel(emit, tool, given)
    if allow and tool == "AskUserQuestion":
        given = dict(given, answers=extra.get("answers") or {})
    said = extra.get("message")
    verdict = ({"behavior": "allow", "updatedInput": given} if allow else
               {"behavior": "deny", "interrupt": stop,
                "message": f"The user replied instead: {said}" if said else "The user did not allow this."})
    return {"type": "control_response", "response": {"subtype": "success", "request_id": rid, "response": verdict}}


def keep_shot(data, name):
    SHOTS.mkdir(mode=0o700, parents=True, exist_ok=True)
    for old in SHOTS.glob("*"):
        if time.time() - old.stat().st_mtime > 86400:
            old.unlink()
    safe = re.sub(r"[^\w .\-]+", "_", Path(name).stem)[:60] or "picture"
    out = SHOTS / f"{safe}-{secrets.token_hex(4)}.png"
    out.write_bytes(base64.b64decode(data))
    return os.path.realpath(out)


def embed(path):
    """A picture file as a data URL, no larger than 800px on the long side."""
    ext = Path(path).suffix.lower()
    kind = IMAGE_TYPES[ext]
    if ext in (".svg", ".gif"):
        data = Path(path).read_bytes()
    else:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / ("p.jpg" if kind == "image/jpeg" else "p.png")
            size = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", path],
                                  capture_output=True, text=True, timeout=30).stdout
            big = max([int(n) for n in re.findall(r"pixel(?:Width|Height): (\d+)", size)] or [0]) > 800
            args = ["sips", "-s", "format", "jpeg" if kind == "image/jpeg" else "png"] + (["-Z", "800"] if big else [])
            subprocess.run(args + [path, "--out", str(out)], check=True, capture_output=True, timeout=30)
            data = out.read_bytes()
    if len(data) > 5 * 1024 * 1024:
        raise ValueError("picture too large")
    return f"data:{kind};base64,{base64.b64encode(data).decode()}"


def embed_files(html, allowed, folder):
    """Replace hl-file: references, only for pictures attached, read this turn, or in the lab's folder."""
    def one(m):
        path = os.path.realpath(htmllib.unescape(m.group(1)))
        inside = folder and path.startswith(os.path.realpath(folder) + os.sep)
        if Path(path).suffix.lower() in IMAGE_TYPES and (inside or path in allowed):
            try:
                return embed(path)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        return ""
    return FILE_REF.sub(one, html)


def pick_files():
    """The Mac's own file dialog, which gives real paths."""
    script = ['tell application "System Events"', 'activate',
              'set chosen to choose file with prompt "Attach to Ask Claude" with multiple selections allowed',
              'end tell', 'set out to ""', 'repeat with f in chosen',
              'set out to out & POSIX path of f & linefeed', 'end repeat', 'out']
    args = ["osascript"]
    for line in script:
        args += ["-e", line]
    got = subprocess.run(args, capture_output=True, text=True, timeout=ASK_WAIT_SECONDS)
    if got.returncode != 0:
        if "-128" in got.stderr:
            return {"ok": True, "files": []}
        return {"ok": False, "error": f"Could not open the file picker: {got.stderr.strip()[:200]}"}
    return {"ok": True, "files": [describe(p) for p in got.stdout.splitlines()[:MAX_FILES] if os.path.isfile(p)]}


def describe(path):
    entry = {"kind": "path", "path": path, "name": os.path.basename(path), "size": os.path.getsize(path)}
    if Path(path).suffix.lower() in IMAGE_TYPES and entry["size"] < 30 * 1024 * 1024:
        try:
            entry["thumb"] = embed(path)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return entry


def locate(body):
    """Find the file behind a drag and drop, which gives no path: same name, size and contents."""
    name, size, digest = str(body.get("name") or ""), body.get("size"), str(body.get("sha256") or "")
    if not name or "/" in name or not isinstance(size, int):
        return {"ok": True, "path": ""}
    try:
        found = subprocess.run(["mdfind", "-0", "-name", name], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {"ok": True, "path": ""}
    for path in itertools.chain(found.split("\0")[:200], walk_for(name)):
        try:
            if (os.path.basename(path) == name and os.path.isfile(path) and os.path.getsize(path) == size
                    and hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest):
                return {"ok": True, "path": path}
        except OSError:
            continue
    return {"ok": True, "path": ""}


def walk_for(name, seconds=6):
    """Search by hand when Spotlight has nothing: the usual folders first, then the rest of the home folder.
    It runs as its own process so that a macOS permission question can never hang a drop."""
    home = os.path.expanduser("~")
    skip = ["(", "-name", ".?*", "-o", "-name", "Library", "-o", "-name", "node_modules",
            "-o", "-name", "*.photoslibrary", ")", "-prune", "-o"]
    wanted = re.sub(r"([*?\[\\])", r"\\\1", name)
    for top in [os.path.join(home, d) for d in ("HTML Lab", "Desktop", "Downloads", "Documents", "Pictures")] + [home]:
        try:
            out = subprocess.run(["find", top] + skip + ["-name", wanted, "-print0"],
                                 capture_output=True, timeout=seconds).stdout
        except subprocess.TimeoutExpired as e:
            out = e.stdout or b""
        yield from filter(None, out.decode("utf-8", "replace").split("\0"))


# ---- the folders behind "Add from a file" ----
# Kept in a file here, not in the browser, so that clearing Chrome's site data never loses them and every lab sees the same list.
FOLDERS = Path(WORKDIR) / "folders.json"
FOLDER_SKIP = {"Library", "node_modules", "venv", "__pycache__"}   # the same names the page skips
FOLDER_DEPTH = 12
FOLDER_FILES = 30000        # most HTML files one scan will list
FOLDER_READ_BYTES = 64 * 1024 * 1024


def load_folders():
    try:
        data = json.loads(FOLDERS.read_text())
    except (OSError, ValueError):
        return []
    found = data.get("folders") if isinstance(data, dict) else None
    return [p for p in found if isinstance(p, str)] if isinstance(found, list) else []


def save_folders(paths):
    os.makedirs(WORKDIR, exist_ok=True)
    tmp = FOLDERS.with_name(FOLDERS.name + ".tmp")
    tmp.write_text(json.dumps({"folders": paths}, indent=1))
    os.replace(tmp, FOLDERS)


def is_home(folder):
    return os.path.realpath(os.path.expanduser(folder)) == os.path.realpath(os.path.expanduser("~"))


def folder_inside(path, folder):
    """Inside a saved folder. The home folder counts only for the files directly in it, never the folders below."""
    if is_home(folder):
        return os.path.dirname(path) == os.path.realpath(folder) or path == os.path.realpath(folder)
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def folder_allowed(path):
    """The real path of something inside one of the saved folders, or None. Nothing else is ever read or deleted."""
    try:
        real = os.path.realpath(os.path.expanduser(path))
    except (OSError, ValueError):
        return None
    for folder in load_folders():
        if folder_inside(real, os.path.realpath(folder)):
            return real
    return None


def folder_suggestions(saved):
    """Folders that already hold the user's labs, offered when the list is empty."""
    found = [str(Path(__file__).resolve().parent)]
    for lab in load_labs().values():
        found.append(os.path.dirname(str(lab)))
    out = []
    for p in found:
        real = os.path.realpath(p)
        if (os.path.isdir(real) and real not in out and not folder_inside(real, os.path.realpath(WORKDIR))
                and not real.startswith(("/private/tmp", "/tmp", "/private/var")) and real != os.path.expanduser("~")
                and not any(folder_inside(real, os.path.realpath(s)) for s in saved)):
            out.append(real)
    return out[:8]


def scan_folder(path, depth, budget):
    """The HTML files under one folder, as nested folders with each file's size and date. Folders with none are left out."""
    node = {"name": os.path.basename(path) or path, "files": [], "subs": []}
    try:
        with os.scandir(path) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return None
    for e in entries:
        if e.name.startswith(".") or e.name in FOLDER_SKIP or budget[0] <= 0:
            continue
        try:
            if e.is_dir(follow_symlinks=False):
                if depth < FOLDER_DEPTH:
                    sub = scan_folder(e.path, depth + 1, budget)
                    if sub:
                        node["subs"].append(sub)
            elif e.name.lower().endswith((".html", ".htm")) and e.is_file():
                st = e.stat()
                node["files"].append({"name": e.name, "m": int(st.st_mtime * 1000), "s": st.st_size})
                budget[0] -= 1
        except OSError:
            continue
    return node if node["files"] or node["subs"] else None


def pick_folders():
    """The Mac's own folder dialog, several at a time, which gives real paths."""
    script = ['tell application "System Events"', 'activate',
              'set chosen to choose folder with prompt "Folders that hold your HTML files" with multiple selections allowed',
              'end tell', 'set out to ""', 'repeat with f in chosen',
              'set out to out & POSIX path of f & linefeed', 'end repeat', 'out']
    args = ["osascript"]
    for line in script:
        args += ["-e", line]
    try:
        got = subprocess.run(args, capture_output=True, text=True, timeout=ASK_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        return []
    if got.returncode != 0:
        if "-128" in got.stderr:
            return []   # cancelled
        raise OSError(f"Could not open the folder picker: {got.stderr.strip()[:200]}")
    return [p for p in got.stdout.splitlines() if p.strip()]


def add_folders(paths):
    """Add folders to the list. One inside a folder already listed is skipped; one that holds listed folders replaces them."""
    saved, added, skipped = load_folders(), [], []
    for raw in paths[:50]:
        real = os.path.realpath(os.path.expanduser(str(raw)))
        if not os.path.isdir(real) or (real.count(os.sep) < 2 and not is_home(real)) or folder_inside(real, os.path.realpath(WORKDIR)):
            skipped.append(str(raw))
            continue
        if any(folder_inside(real, os.path.realpath(s)) for s in saved):
            skipped.append(real)
            continue
        saved = [s for s in saved if is_home(real) or not folder_inside(os.path.realpath(s), real)] + [real]
        added.append(real)
    if added:
        save_folders(saved)
    return saved, added, skipped


_ASSET_REF = re.compile(r"""(?P<a>\b(?:src|poster)=["'])(?P<p1>[^"':?#]+?\.(?:png|jpe?g|gif|webp|svg))(?P<z>["'])|(?P<u>url\(["']?)(?P<p2>[^"')(:?#]+?\.(?:png|jpe?g|gif|webp|svg))(?P<y>["']?\))""", re.I)
ASSET_ONE_MAX = 1536 * 1024
ASSET_TOTAL_MAX = 24 * 1024 * 1024
ASSET_CACHE = {}


def inline_assets(real, text):
    """Images a saved page keeps in a side folder (./page_files/logo.png) written into it as data, so they still show
    when the page is opened away from that folder. Only files inside the saved folders, only pictures, size-capped."""
    base = os.path.dirname(real)
    cache, total = {}, [0]

    def data_uri(rel):
        if rel in cache:
            return cache[rel]
        uri = None
        try:
            target = folder_allowed(os.path.join(base, unquote(rel)))
            ext = os.path.splitext(target or "")[1].lower().lstrip(".")
            if target and os.path.isfile(target) and os.path.getsize(target) <= ASSET_ONE_MAX and total[0] + os.path.getsize(target) <= ASSET_TOTAL_MAX:
                mime = {"jpg": "jpeg", "svg": "svg+xml"}.get(ext, ext)
                key = (target, os.path.getmtime(target))
                uri = ASSET_CACHE.get(key)
                if uri is None:
                    raw = Path(target).read_bytes()
                    if len(raw) > 30 * 1024 and ext in ("png", "jpg", "jpeg"):   # shown small: keep the file light
                        with tempfile.TemporaryDirectory() as tmp:
                            small = os.path.join(tmp, "a." + ext)
                            done = subprocess.run(["/usr/bin/sips", "-Z", "128", target, "--out", small], capture_output=True, timeout=10)
                            if done.returncode == 0 and os.path.isfile(small) and os.path.getsize(small) < len(raw):
                                raw = Path(small).read_bytes()
                    uri = "data:image/%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))
                    ASSET_CACHE[key] = uri
                total[0] += len(uri)
        except (OSError, ValueError, subprocess.SubprocessError):
            uri = None
        cache[rel] = uri
        return uri

    def swap(m):
        rel = m.group("p1") or m.group("p2")
        if rel.startswith(("/", "data", "http", "//")):
            return m.group(0)
        uri = data_uri(rel)
        if not uri:
            return m.group(0)
        if m.group("p1"):
            return m.group("a") + uri + m.group("z")
        return m.group("u") + uri + m.group("y")
    return _ASSET_REF.sub(swap, text)



def folders_request(body):
    action = str(body.get("action") or "")
    try:
        if action == "list":
            saved = load_folders()
            return {"ok": True, "folders": saved, "suggest": folder_suggestions(saved)}
        if action in ("add", "pick"):
            paths = pick_folders() if action == "pick" else body.get("paths")
            if not isinstance(paths, list):
                return {"ok": False, "error": "Nothing to add."}
            saved, added, skipped = add_folders(paths)
            return {"ok": True, "folders": saved, "added": added, "skipped": skipped, "suggest": folder_suggestions(saved)}
        if action == "remove":
            target = os.path.realpath(os.path.expanduser(str(body.get("path") or "")))
            saved = [s for s in load_folders() if os.path.realpath(s) != target]
            save_folders(saved)
            return {"ok": True, "folders": saved, "suggest": folder_suggestions(saved)}
        if action == "scan":
            budget, roots = [FOLDER_FILES], []
            for folder in load_folders():
                if not os.path.isdir(folder):
                    roots.append({"path": folder, "name": os.path.basename(folder) or folder, "missing": True})
                    continue
                home = is_home(folder)
                tree = scan_folder(folder, FOLDER_DEPTH if home else 0, budget)   # the home folder: its own files only
                if tree and home:
                    tree["name"] = "Home folder"
                roots.append({"path": folder, "name": "Home folder" if home else (os.path.basename(folder) or folder), "tree": tree})
            return {"ok": True, "roots": roots, "capped": budget[0] <= 0}
        if action == "read":
            real = folder_allowed(str(body.get("path") or ""))
            if not real or not real.lower().endswith((".html", ".htm")) or not os.path.isfile(real):
                return {"ok": False, "error": "That file is not in one of your folders."}
            st = os.stat(real)
            if st.st_size > FOLDER_READ_BYTES:
                return {"ok": False, "error": "That file is too big to open here."}
            return {"ok": True, "text": inline_assets(real, Path(real).read_bytes().decode("utf-8", "replace")),
                    "m": int(st.st_mtime * 1000), "s": st.st_size}
        if action == "delete":
            real = folder_allowed(str(body.get("path") or ""))
            if not real or not real.lower().endswith((".html", ".htm")) or not os.path.isfile(real):
                return {"ok": False, "error": "That file is not in one of your folders."}
            trash = Path.home() / ".Trash"
            dest = trash / os.path.basename(real)
            n = 1
            while dest.exists():   # never overwrite what is already in the Bin
                n += 1
                dest = trash / f"{Path(real).stem} {n}{Path(real).suffix}"
            shutil.move(real, str(dest))
            return {"ok": True}
        if action == "find":
            name = str(body.get("name") or "")
            if not name or "/" in name or len(name) > 200:
                return {"ok": True, "paths": []}
            safe = name.replace("\\", "\\\\").replace("'", "\\'")
            out = subprocess.run(["mdfind", "-onlyin", os.path.expanduser("~"),
                                  f"kMDItemFSName == '{safe}' && kMDItemContentTypeTree == 'public.folder'"],
                                 capture_output=True, text=True, timeout=10).stdout
            return {"ok": True, "paths": [p for p in out.splitlines() if os.path.isdir(p)][:6]}
    except (OSError, subprocess.SubprocessError, shutil.Error) as err:
        return {"ok": False, "error": str(err)[:200]}
    return {"ok": False, "error": "Unknown request."}


def skill_about(path):
    """The first sentence of the description in a skill's own front matter."""
    try:
        head = re.match(r"---\s*\n(.*?)\n---", path.read_text(encoding="utf-8", errors="replace"), re.S)
    except OSError:
        return ""
    found = head and re.search(r"^description:[ \t]*(.*(?:\n[ \t]+.*)*)", head.group(1), re.M)
    if not found:
        return ""
    text = " ".join(re.sub(r"^[>|][+-]?", "", found.group(1)).split()).strip("\"'")
    return re.split(r"(?<=[.!?])\s", text)[0][:140]


def list_skills(key):
    """Skills and commands on disk: personal, the lab folder's, and enabled plugins'."""
    home = Path.home() / ".claude"
    folder = lab_folder(key)
    found = {}

    def add(root, prefix=""):
        for f in sorted((root / "skills").glob("*/SKILL.md")):
            found[prefix + f.parent.name] = skill_about(f)
        for f in sorted((root / "commands").glob("*.md")):
            found[prefix + f.stem] = skill_about(f)

    add(home)
    if folder:
        add(Path(folder) / ".claude")
    try:
        enabled = json.loads((home / "settings.json").read_text()).get("enabledPlugins", {})
        installed = json.loads((home / "plugins" / "installed_plugins.json").read_text())["plugins"]
        for full, on in enabled.items():
            if on and installed.get(full):
                add(Path(installed[full][-1]["installPath"]), full.split("@")[0] + ":")
    except (OSError, ValueError, KeyError, AttributeError):
        pass
    return {"ok": True, "skills": sorted(found), "about": found}


def policy(text):
    """Only scripts already written into the file may run, so nothing pasted into a design can act for you."""
    found = locate_data(text)
    own = text[:found[0].start()] + text[found[1]:] if found else text
    pages = [own]
    for page in pages:   # embedded frames inherit the rule, so their scripts count as the file's own too
        if len(pages) < 40:
            pages += [htmllib.unescape(m.group(2)) for m in re.finditer(r"""\ssrcdoc=(["'])(.*?)\1""", page, re.S)]
    scripts, handlers = set(), set()
    for page in pages:
        for m in re.finditer(r"<script(\b[^>]*)>(.*?)</script>", page, re.S):
            if "application/json" not in m.group(1) and m.group(2):
                scripts.add(m.group(2).replace("\r\n", "\n").replace("\r", "\n"))
        handlers.update(htmllib.unescape(m.group(2)) for m in re.finditer(r"""\son[a-z]+=(["'])(.*?)\1""", page, re.S))
    hashes = ["'sha256-" + base64.b64encode(hashlib.sha256(c.encode()).digest()).decode() + "'" for c in sorted(scripts | handlers)]
    if handlers:
        hashes.insert(0, "'unsafe-hashes'")
    return f"script-src {' '.join(hashes) or chr(39) + 'none' + chr(39)}; object-src 'none'; base-uri 'self'"


# ---------- HTTP ----------

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "ClaudeBridge"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, ctype, csp=""):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if csp:
            self.send_header("Content-Security-Policy", csp)
        # Never on GET: a sandboxed frame on any website also sends "null", and pages hold keys.
        if self.command != "GET" and self.headers.get("Origin") == "null":
            self.send_header("Access-Control-Allow-Origin", "null")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json; charset=utf-8")

    def _lab_keyed(self):
        """A lab file opened from disk proves itself with the private key stored inside it."""
        sent = self.headers.get("X-Lab-Key") or ""
        return bool(sent) and secrets.compare_digest(sent.encode("utf-8", "replace"), load_file_key().encode())

    def _tools_allowed(self):
        # Any local file sends Origin "null", so from disk only a lab holding the key gets tools.
        return self.headers.get("Origin") in TOOL_ORIGINS or self._lab_keyed()

    def _stream_lab(self, body):
        """One JSON object per line: progress lines while Claude replies, then the final reply."""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if self.headers.get("Origin") == "null":
            self.send_header("Access-Control-Allow-Origin", "null")
        self.end_headers()

        def send(obj):
            try:
                self.wfile.write((json.dumps(obj) + "\n").encode("utf-8"))
                self.wfile.flush()
                return True
            except OSError:
                return False   # the page went away; finish the turn so the session is still saved

        send(lab_request(body, lambda use: send({"progress": use}), send if self._tools_allowed() else None))

    def _stream_session(self, body):
        """Compact, streamed the same way as a lab request: progress lines, then the result."""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if self.headers.get("Origin") == "null":
            self.send_header("Access-Control-Allow-Origin", "null")
        self.end_headers()

        def send(obj):
            try:
                self.wfile.write((json.dumps(obj) + "\n").encode("utf-8"))
                self.wfile.flush()
                return True
            except OSError:
                return False   # the page went away; the compact still finishes and is saved

        send(session_request(body, lambda use: send({"progress": use})))

    def _page_api(self):
        """The extension reads, edits and saves a plain HTML file (page_edit.py)."""
        if self.headers.get("Origin") != EXTENSION_ORIGIN:
            return self._json(403, {"ok": False, "error": "Origin not allowed."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= page_edit.MAX_PAGE_BYTES:
                return self._json(413, {"ok": False, "error": "Request too large."})
            body = json.loads(self.rfile.read(length))
            file, source = page_edit.target(str(body["path"]), PROJECT)
            ops = body.get("ops") or []
            if self.path == "/api/page/open":
                return self._json(200, page_edit.opened(source))
            if body.get("version") != page_edit.version(source):
                raise page_edit.Problem("The file has changed on disk since you opened it. Close the editor and open it again.")
            if self.path == "/api/page/check":
                page_edit.edited(source, ops)
                return self._json(200, {"ok": True})
            if self.path == "/api/page/save":
                with SAVE_LOCK:
                    file, source = page_edit.target(str(file), PROJECT)
                    if body.get("version") != page_edit.version(source):
                        raise page_edit.Problem("The file has just changed on disk. Nothing was saved.")
                    return self._json(200, page_edit.save(file, source, ops, Path(WORKDIR) / "page-backups"))
            if self.path == "/api/page/ask":
                return self._page_ask(source, ops, body)
            return self._json(404, {"ok": False, "error": "Not found."})
        except page_edit.Problem as e:
            return self._json(200, {"ok": False, "error": str(e)})
        except (OSError, ValueError, KeyError, TypeError) as e:
            return self._json(200, {"ok": False, "error": f"The file could not be edited: {e}"})

    def _page_ask(self, source, ops, body):
        prompt = str(body.get("prompt") or "").strip()
        if not prompt or len(prompt) > MAX_PROMPT_CHARS:
            return self._json(200, {"ok": False, "error": "The prompt is empty or too long."})
        if not LOCK.acquire(blocking=False):
            return self._json(200, {"ok": False, "error": "Claude is still answering the previous prompt."})
        # Headers go at once and blank lines follow, or Chrome stops the extension's worker while Claude thinks.
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        reply = {}

        def work():
            try:
                reply.update(page_edit.ask(source, ops, body.get("id"), prompt, run_claude))
            except Exception as e:
                reply.update(ok=False, error=str(e))
            finally:
                LOCK.release()

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        try:
            while worker.is_alive():
                worker.join(10)
                self.wfile.write(b"\n")
                self.wfile.flush()
            self.wfile.write(json.dumps(reply).encode())
        except OSError:
            pass   # the page went away

    def _page_file(self):
        path = unquote(self.path.split("?", 1)[0])
        return page_file(path)

    def do_OPTIONS(self):
        if self.headers.get("Host") not in ALLOWED_HOSTS or self.headers.get("Origin") not in ALLOWED_ORIGINS:
            return self._send(403, "Not allowed", "text/plain; charset=utf-8")
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin"))
        self.send_header("Access-Control-Allow-Methods", "POST")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Bridge-Token, X-Lab-Key")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self.headers.get("Host") not in ALLOWED_HOSTS:
            return self._send(403, "Host not allowed", "text/plain; charset=utf-8")
        target = self._page_file()
        if target is None:
            return self._send(404, "Not found", "text/plain; charset=utf-8")
        text = target.read_text(encoding="utf-8").replace(TOKEN_PLACEHOLDER, TOKEN, 1)
        self._send(200, text, "text/html; charset=utf-8", policy(text))

    def _log_refused(self, body, error):
        """A request refused before it reached lab_request still goes in the job log, so its prompt is kept."""
        if self.path == "/api/lab":
            log_job(job_entry(body, time.time(), {"ok": False, "error": error}, {}))

    def do_POST(self):
        if self.headers.get("Host") not in ALLOWED_HOSTS:
            return self._json(403, {"ok": False, "error": "Host not allowed."})
        if self.path.startswith("/api/page/"):
            return self._page_api()
        tool_paths = ("/api/permit", "/api/stop", "/api/pick", "/api/locate", "/api/skills", "/api/folders")
        if self.path not in ("/api/ask", "/api/lab", "/api/session", "/api/settings", "/api/save", "/api/upgrade") + tool_paths:
            return self._json(404, {"ok": False, "error": "Not found."})
        if self.headers.get("Origin") not in ALLOWED_ORIGINS:
            return self._json(403, {"ok": False, "error": "Origin not allowed."})
        if self.headers.get("X-Bridge-Token") != TOKEN and not self._lab_keyed():
            return self._json(403, {"ok": False, "error": "Bad token. Reload the page."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        limit = (MAX_PROMPT_CHARS + MAX_CONTEXT_CHARS) * 4 + (MAX_ATTACH_BYTES if self.path == "/api/lab" else 0)
        if self.path == "/api/save":
            limit = MAX_PROJECT_BYTES * 2 + 1024 * 1024   # the request carries the project and the copy it was based on
            if self.headers.get("Origin") == "null" and not self._lab_keyed():
                return self._json(403, {"ok": False, "error": "Open the lab through the bridge to save it."})
        if self.path in tool_paths and not self._tools_allowed():
            return self._json(403, {"ok": False, "error": "Open the lab through the bridge to use this."})
        if length < 0 or length > limit:
            return self._json(413, {"ok": False, "error": "Request too large."})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"ok": False, "error": "Body must be JSON."})
        if not isinstance(body, dict):
            return self._json(400, {"ok": False, "error": "Body must be a JSON object."})
        if self.path == "/api/upgrade":   # a lab asks, on open, to be brought up to the template
            if not self._lab_keyed():
                return self._json(403, {"ok": False, "error": "Only a lab can upgrade itself."})
            return self._json(200, upgrade_on_open(str(body.get("file") or "")))
        if self._lab_keyed() and body.get("file"):
            body["file"] = disk_lab(str(body["file"]))
        if self.path in tool_paths:   # none of these wait behind a running turn
            if self.path == "/api/permit":
                return self._json(200, answer(body))
            if self.path == "/api/stop":
                return self._json(200, stop_turn())
            if self.path == "/api/pick":
                return self._json(200, pick_files())
            if self.path == "/api/locate":
                return self._json(200, locate(body))
            if self.path == "/api/folders":
                return self._json(200, folders_request(body))
            return self._json(200, list_skills(str(body.get("file") or "")))
        prompt = body.get("prompt")
        if self.path in ("/api/ask", "/api/lab") and (not isinstance(prompt, str) or not prompt.strip()):
            return self._json(400, {"ok": False, "error": "Prompt is empty."})
        if isinstance(prompt, str) and len(prompt) > MAX_PROMPT_CHARS:
            self._log_refused(body, "Prompt too large.")
            return self._json(413, {"ok": False, "error": "Prompt too large."})
        # Only requests that run Claude take the lock; settings and session lookups never wait behind it.
        needs_lock = self.path in ("/api/ask", "/api/lab") or (self.path == "/api/session" and body.get("action") == "compact")
        if needs_lock and not LOCK.acquire(blocking=False):
            self._log_refused(body, "Claude is still answering the previous prompt.")
            return self._json(429, {"ok": False, "error": "Claude is still answering the previous prompt."})
        try:
            if self.path == "/api/ask":
                ok, text = run_claude(prompt)
                reply = ({"ok": True, "text": text, "html": md_to_html(text)} if ok
                         else {"ok": False, "error": text})
            elif self.path == "/api/save":
                reply = save_request(body)
            elif self.path == "/api/settings":
                reply = settings_request(body)
            elif self.path == "/api/session" and body.get("action") == "compact" and body.get("stream"):
                return self._stream_session(body)
            elif self.path == "/api/session":
                reply = session_request(body)
            else:
                sel = body.get("selection")
                if sel and not (isinstance(sel, dict) and isinstance(sel.get("html"), str)):
                    reply = {"ok": False, "error": "The selection could not be read."}
                    self._log_refused(body, reply["error"])
                else:
                    return self._stream_lab(body)
        finally:
            if needs_lock:
                LOCK.release()
        self._json(200, reply)


def load_labs():
    try:
        return json.loads(LABS.read_text())
    except (OSError, ValueError):
        return {}


def page_file(path):
    """The lab file behind a URL path, or None. /lab/<id>/<name> is a registered lab; the rest are in HERE."""
    parts = path.split("/")
    if len(parts) == 4 and parts[1] == "lab":
        known = load_labs().get(parts[2])
        target = Path(known) if known else None
        if target is None or target.name != parts[3] or not target.is_file():
            return None
        return target
    rel = DEFAULT_PAGE if path in ("", "/") else path.lstrip("/")
    target = (HERE / rel).resolve()
    if HERE not in target.parents or target.suffix.lower() != ".html" or not target.is_file():
        return None
    return target


def disk_lab(path):
    """A lab opened from disk names itself by its path on this Mac; turn that into its bridge address."""
    try:
        return unquote(urlsplit(register(path)).path)
    except (SystemExit, OSError, ValueError):
        return ""


def load_file_key():
    """The key kept inside lab files. Unlike key.js, no other file can load it."""
    os.makedirs(WORKDIR, mode=0o700, exist_ok=True)
    path = Path(WORKDIR) / "file-key"
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32))
        path.chmod(0o600)
    return path.read_text().strip()


def register(name):
    """Allow a lab file to be served and saved, and return its address."""
    target = Path(name).expanduser().resolve()
    if target.suffix.lower() != ".html" or not target.is_file():
        sys.exit(f"Not an HTML file: {target}")
    if not PROJECT.search(target.read_text(encoding="utf-8")):
        sys.exit(f"Not an HTML Lab that can save into itself: {target}")
    if HERE in target.parents:
        return f"http://127.0.0.1:{PORT}/{quote(str(target.relative_to(HERE)))}"
    key = hashlib.sha256(str(target).encode()).hexdigest()[:12]
    os.makedirs(WORKDIR, mode=0o700, exist_ok=True)
    LABS.write_text(json.dumps({**load_labs(), key: str(target)}, indent=2))
    return f"http://127.0.0.1:{PORT}/lab/{key}/{quote(target.name)}"


BLANK = '<meta name="hl-blank" content="1">'
GAP = 24


def remember_template():
    """Save the template's code in Backups/ unless a saved copy already has it. Every lab is made from, or upgraded to,
    the template, so this keeps a copy of each state a lab can carry and the upgrader can always find it."""
    template = (HERE / DEFAULT_PAGE).read_text(encoding="utf-8")
    folder = HERE / "Backups"
    code = code_of(template)
    for p in folder.rglob("*Template*.html"):
        t = p.read_text(encoding="utf-8")
        if locate_data(t) and code_of(t) == code:
            return
    folder.mkdir(parents=True, exist_ok=True)
    copy = folder / f"HTML Lab Template saved {time.strftime('%Y-%m-%d %H%M%S')}.html"
    n = 2
    while copy.exists():
        copy = folder / f"HTML Lab Template saved {time.strftime('%Y-%m-%d %H%M%S')} ({n}).html"
        n += 1
    copy.write_text(template, encoding="utf-8")


def new_lab(name):
    """A blank project lab made from the current template."""
    target = Path(name).expanduser().resolve()
    if target.suffix.lower() != ".html":
        target = target.parent / (target.name + ".html")
    if target.exists():
        sys.exit(f"Already exists: {target}")
    s = (HERE / DEFAULT_PAGE).read_text(encoding="utf-8")
    found, end, _ = locate_data(s)
    s = s[:found.start(2)] + found.group(3) + s[end:]
    s = s.replace('<meta charset="utf-8">', '<meta charset="utf-8">' + BLANK, 1)
    # The template's own copy of the key can be out of date; a lab needs the current one.
    s, stamped = KEY_META.subn(lambda m: f'<meta name="hl-file-key" content="{load_file_key()}">', s, count=1)
    if not stamped:
        sys.exit("The template has no hl-file-key tag, so the lab would be locked out of the bridge. No lab was made.")
    remember_template()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(s, encoding="utf-8")
    return target


def add_design(lab, design, name, w, h, page=None):
    """Put an HTML fragment on a page of a lab file, below what is already there."""
    target = Path(lab).expanduser().resolve()
    s = target.read_text(encoding="utf-8")
    if not PROJECT.search(s):
        sys.exit("Not an HTML Lab that can save into itself.")
    state = read_state(s)
    if state is None:
        if BLANK not in s[:2000]:
            sys.exit("This lab has not saved its designs into the file yet. Change something in it first.")
        state = blank_state()
    pages = [p for p in state["pages"] if page in (None, p["name"])]
    if not pages:
        if page is None:
            sys.exit("The lab has no page.")
        pages = [{"id": state["next"], "name": page, "bg": None, "minW": 1200, "pieces": []}]
        state["pages"].append(pages[0])
        state["next"] += 1
    target_page = next((p for p in pages if p["id"] == state.get("active")), pages[0])
    html = clean_html(Path(design).expanduser().read_text(encoding="utf-8")).strip()
    y = max([40] + [p["y"] + p["h"] + GAP for p in target_page["pieces"]])
    target_page["pieces"].append({"id": state["next"], "kind": "design", "name": name, "x": 40, "y": y,
                                  "w": w, "h": h, "html": wrap(html, w, h), "comp": None})
    state["next"] += 1
    state["active"] = target_page["id"]
    write_file(target, s, with_state(s, state))


# ---------- designs in a lab file: one readable block each ----------
# The hl-project data keeps everything but each design's HTML, which sits after it in its own inert block.
DOPEN, DCLOSE = "<!-- hl-designs -->", "<!-- /hl-designs -->"
REGION = re.compile(r"\s*<!-- hl-designs -->.*?<!-- /hl-designs -->", re.S)
BLOCK = re.compile(r'<script type="text/html"(\s+data-design=[^>]*)>(.*?)</script>', re.S | re.I)
ATTR = re.compile(r'data-([\w-]+)="([^"]*)"')
KEYS = ("design", "id", "page", "x", "y", "w", "h")
PIC = re.compile(r"hl-pic:([0-9a-f]{16})")


FORMAT_MARK = '<meta name="hl-format" content="blocks">'


def uses_blocks(s):
    """Only a lab whose own editor code reads design blocks may be given them."""
    return FORMAT_MARK in s[:2000]


def with_state(s, state):
    """The lab file holding this project, in whichever form its editor reads."""
    if uses_blocks(s):
        return render_file(s, *split(state))
    found = PROJECT.search(s)
    text = json.dumps(state, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return s[:found.start(2)] + text + s[found.end(2):]


def locate_data(s):
    """(data match, end of the designs section, [(attributes, html)]) or None."""
    found = PROJECT.search(s)
    if not found:
        return None
    region = REGION.match(s, found.end())
    if not region:
        return found, found.end(), []
    spread = LINES_MARK in s[:2000]
    blocks = [({k: htmllib.unescape(v) for k, v in ATTR.findall(m.group(1))},
               together(m.group(2).strip()) if spread else m.group(2).strip())
              for m in BLOCK.finditer(region.group(0))]
    return found, region.end(), blocks


def signature(data, blocks):
    """What the page compares to know whether the file changed. The page builds the same string."""
    return data.strip() + "".join("\n" + "|".join(a.get(k, "") for k in KEYS) + "\n" + html for a, html in blocks)


def blank_state():
    return {"next": 2, "active": 1, "preset": "free", "unit": "px", "lib": [],
            "add": {"design": "", "count": 1, "page": 1},
            "pages": [{"id": 1, "name": "Page 1", "bg": None, "minW": 1200, "pieces": []}]}


def number(value, fallback):
    try:
        return round(float(value))
    except (TypeError, ValueError, OverflowError):
        return fallback


def assemble(data, blocks):
    """The whole project from the data and the design blocks. None if the file holds nothing yet."""
    if not data.strip():
        return None
    state = json.loads(data)
    pics = state.pop("pics", {})
    full = lambda html: PIC.sub(lambda m: pics.get(m.group(1), m.group(0)), html)
    pieces = {q["id"]: (pg, q) for pg in state["pages"] for q in pg["pieces"]}
    used, new = set(), []
    for a, html in blocks:
        pid = number(a.get("id"), None)
        if pid in pieces and pid not in used and pieces[pid][1].get("kind") == "design":
            used.add(pid)
            q = pieces[pid][1]
            q["html"] = full(html)
            q["name"] = a.get("design") or q.get("name") or "Design"
            for k in "xywh":
                q[k] = number(a.get(k), q.get(k, 40))
        else:
            new.append((a, full(html)))
    for pg in state["pages"]:   # a design whose block was taken out is gone
        pg["pieces"] = [q for q in pg["pieces"] if q.get("kind") != "design" or "html" in q]
    for a, html in new:
        wanted = a.get("page")
        pg = next((p for p in state["pages"] if wanted in (str(p["id"]), p["name"])), None) \
            or next((p for p in state["pages"] if p["id"] == state.get("active")), state["pages"][0])
        w, h = number(a.get("w"), 400), number(a.get("h"), 300)
        below = max([40] + [q["y"] + q["h"] + GAP for q in pg["pieces"]])
        pid = max([state.get("next", 1)] + [i + 1 for i in pieces])
        q = {"id": pid, "kind": "design", "name": a.get("design") or "Design", "x": number(a.get("x"), 40),
             "y": number(a.get("y"), below), "w": w, "h": h, "html": html, "comp": None}
        pg["pieces"].append(q)
        pieces[pid] = (pg, q)
        state["next"] = pid + 1
    return state


def split(state):
    """(data text, [(attributes, html)]) for a whole project."""
    state = json.loads(json.dumps(state))
    state.pop("pics", None)
    pics, blocks = {}, []

    def hide(m):
        key = hashlib.sha256(m.group(0).encode()).hexdigest()[:16]
        pics[key] = m.group(0)
        return "hl-pic:" + key

    for pg in state["pages"]:
        for q in pg["pieces"]:
            html = q.get("html")
            # Anything that could end or confuse the block stays in the data instead.
            if q.get("kind") != "design" or not isinstance(html, str) or re.search(r"</?script", html, re.I):
                continue
            del q["html"]
            attrs = {"design": str(q.get("name") or "Design"), "id": q["id"], "page": pg["id"],
                     **{k: number(q.get(k), 0) for k in "xywh"}}
            blocks.append(({k: str(v).replace("\n", " ").replace("\r", " ") for k, v in attrs.items()},
                           DATA_URL.sub(hide, html).replace("\r\n", "\n").replace("\r", "\n").strip()))
    # Designs kept in the data must not be dropped on the next read.
    if pics:
        state["pics"] = pics
    return json.dumps(state, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c"), blocks


LINES_MARK = '<meta name="hl-lines" content="1">'   # labs made from the template that puts one tag per line
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


def one_tag_per_line(html):
    """A design's HTML with a line break between adjacent tags, so a line range is a small piece.
    Breaks already there gain one too, so together() gives back exactly what went in."""
    return re.sub(r">(\n*)(?=<)", lambda m: ">\n" + m.group(1), html)


def together(html):
    """The reverse of one_tag_per_line. The page's designBlocks does the same."""
    return re.sub(r">\n(\n*)(?=<)", lambda m: ">" + m.group(1), html)


def render_file(s, data, blocks):
    found, end, _ = locate_data(s)
    spread = LINES_MARK in s[:2000]
    body = "".join(
        '\n<script type="text/html" ' + " ".join(f'data-{k}="{htmllib.escape(a[k])}"' for k in KEYS) +
        f">\n{one_tag_per_line(html) if spread else html}\n</script>" for a, html in blocks)
    return s[:found.start(2)] + data + found.group(3) + f"\n{DOPEN}{body}\n{DCLOSE}" + s[end:]


class _Tree(HTMLParser):
    """The elements of one design's HTML, each with the lines its start and end tags are on."""

    def __init__(self, first):
        super().__init__()
        self.first = first
        self.top = {"kids": [], "text": "", "tag": ""}
        self.stack = [self.top]

    def _line(self):
        return self.first + self.getpos()[0] - 1

    def _add(self, tag, attrs, closed):
        node = {"tag": tag, "attrs": dict(attrs), "start": self._line(), "end": None, "kids": [], "text": ""}
        self.stack[-1]["kids"].append(node)
        if closed or tag in VOID:
            node["end"] = node["start"]
        else:
            self.stack.append(node)

    def handle_starttag(self, tag, attrs):
        self._add(tag, attrs, False)

    def handle_startendtag(self, tag, attrs):
        self._add(tag, attrs, True)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i]["tag"] == tag:
                self.stack[i]["end"] = self._line()
                del self.stack[i:]
                return

    def handle_data(self, data):
        # Text counts towards every element it sits in, so a box gets the words inside it.
        for node in self.stack[1:]:
            if len(node["text"]) < 40:
                node["text"] = (node["text"] + " " + data.strip()).strip()[:40]


def reference_prompt(page, sel, asked):
    """For a lab that keeps one tag per line: where the selection is, not a copy of it. None if that cannot be found."""
    text = page.read_text(encoding="utf-8")
    if LINES_MARK not in text[:2000]:
        return None
    state = read_state(text)
    if state is None:
        state = blank_state()
    new = render_file(text, *split(state))   # the file as prepare_turn will leave it, nothing written
    m = re.search(r'<script type="text/html" data-design="([^"]*)" data-id="%s"[^>]*>\n'
                  % re.escape(str(sel.get("id"))), new)
    if not m:
        return None
    first = new[:m.end()].count("\n") + 1          # the design's first content line
    content = new[m.end():new.index("\n</script>", m.end())]
    tree = _Tree(first)
    tree.feed(content)
    tree.close()
    if not tree.top["kids"]:
        return None
    node = tree.top["kids"][0]                     # the design's root element
    path = sel.get("path") or []
    for i in path:
        if i >= len(node["kids"]):
            return None
        node = node["kids"][i]
    if node["end"] is None:
        return None
    name = htmllib.unescape(m.group(1))
    block_first, block_last = first - 1, first + content.count("\n") + 1
    if path:
        selected = f"Selected element: lines {node['start']} to {node['end']}, {node['text'] or 'no text, a ' + node['tag']}."
    else:
        selected = f"Selected element: the whole design, lines {node['start']} to {node['end']}."
    return (f'Target: design "{name}", data-id={sel.get("id")}, lines {block_first} to {block_last}\n'
            f"{selected}\n\nRequest: {asked}")


def write_file(target, old, new):
    """Replace the lab file, keeping one copy per hour of what was there; the newest 20 stay."""
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    tag = hashlib.sha256(str(target).encode()).hexdigest()[:12]
    keep = BACKUPS / f"{tag}-{time.strftime('%Y%m%d-%H')}.html"
    if not keep.exists():
        keep.write_text(old, encoding="utf-8")
        for extra in sorted(BACKUPS.glob(f"{tag}-*.html"))[:-20]:
            extra.unlink()
    fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(new)
    shutil.copymode(target, tmp)
    os.replace(tmp, target)


def read_state(s):
    _, _, blocks = locate_data(s)
    data = PROJECT.search(s).group(2)
    # A design still inside the data (an older file) has no block and is kept as it is.
    return assemble(data, blocks)


# ---------- a turn in which Claude edits the file ----------

def prepare_turn(target):
    """Put every design in its own block before Claude looks. Returns (before text, first line, last line)."""
    with SAVE_LOCK:
        old = target.read_text(encoding="utf-8")
        state = read_state(old)
        if state is None:
            state = blank_state()
        new = render_file(old, *split(state))
        if new != old:
            write_file(target, old, new)
    first = new[:new.index(DOPEN)].count("\n") + 1
    return new, first, first + new[new.index(DOPEN):new.index(DCLOSE)].count("\n")


def outside(s):
    found, end, _ = locate_data(s)
    return s[:found.start()], s[end:]


def finish_turn(target, before, allowed, folder):
    """Check and tidy what Claude did to the file. Returns what the page needs to catch up."""
    with SAVE_LOCK:
        now = target.read_text(encoding="utf-8")
        old = read_state(before)
        try:
            if outside(now) != outside(before):
                raise ValueError("something other than the designs was changed")
            section = REGION.match(now, PROJECT.search(now).end()).group(0)
            if BLOCK.sub("", section).replace(DOPEN, "").replace(DCLOSE, "").strip():
                raise ValueError("a design block was left broken")
            state = read_state(now)
            was = {q["id"]: (pg, q) for pg in old["pages"] for q in pg["pieces"]}
            for pg in state["pages"]:
                for i, q in enumerate(pg["pieces"]):
                    if q.get("kind") != "design":
                        continue
                    prior = was.get(q["id"], (None, None))[1]
                    if prior and prior.get("locked"):
                        pg["pieces"][i] = prior
                    elif not prior or prior.get("html") != q["html"]:
                        q["html"] = embed_files(clean_html(q["html"]), allowed, folder)
                        if prior and prior.get("comp") == "linked":
                            q["comp"] = "detached"
            kept = {q["id"] for pg in state["pages"] for q in pg["pieces"]}
            for pid, (pg, q) in was.items():   # a locked design cannot be taken out either
                if pid not in kept and q.get("locked"):
                    next((p for p in state["pages"] if p["id"] == pg["id"]), state["pages"][0])["pieces"].append(q)
            data, blocks = split(state)
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            write_file(target, now, before)
            _, _, blocks = locate_data(before)
            return {"base": signature(PROJECT.search(before).group(2), blocks), "changed": [], "removed": [],
                    "problem": f"The edit was undone: {err}."}
        new = render_file(now, data, blocks)
        if new != now:
            write_file(target, now, new)
    after = {q["id"]: (pg, q) for pg in state["pages"] for q in pg["pieces"]}
    changed = [{"page": pg["id"], "piece": q} for i, (pg, q) in after.items() if i not in was or was[i][1] != q]
    return {"base": signature(data, blocks), "changed": changed, "removed": [i for i in was if i not in after]}


def save_request(body):
    """Write the lab's designs into its own file, unless the file changed since the page read it."""
    target = page_file(str(body.get("file") or ""))
    if target == HERE / DEFAULT_PAGE:
        return {"ok": False, "error": "This is the template. Copy the file first, then ask in the copy."}
    text, base = body.get("project"), body.get("base")
    if target is None or not isinstance(text, str) or not isinstance(base, str):
        return {"ok": False, "error": "This lab is not registered with the bridge."}
    try:
        if "<" in text or "pages" not in json.loads(text):
            raise ValueError
    except (ValueError, TypeError):
        return {"ok": False, "error": "The designs were not in the expected form."}
    with SAVE_LOCK:
        old = target.read_text(encoding="utf-8")
        found = locate_data(old)
        if not found:
            return {"ok": False, "error": "The file has no place to keep designs."}
        if signature(found[0].group(2), found[2]) != base.strip():
            return {"ok": False, "conflict": True, "error": "The file changed on disk. Reload to use that version."}
        if uses_blocks(old):
            data, blocks = split(json.loads(text))
            new = render_file(old, data, blocks)
        else:
            data, blocks = text, []
            new = old[:found[0].start(2)] + text + old[found[0].end(2):]
        write_file(target, old, new)
    return {"ok": True, "base": signature(data, blocks)}


# ---------- bringing an older lab up to the current template ----------
OWN_META = re.compile(r'<meta name="(?:hl-file-key|bridge-token|hl-version)" content="[^"]*">')
VERSION_META = re.compile(r'<meta name="hl-version" content="(\d+)">')


def template_version():
    """The version number of the current template, or None if it has none."""
    found = VERSION_META.search((HERE / DEFAULT_PAGE).read_text(encoding="utf-8")[:4000])
    return int(found.group(1)) if found else None
KEY_META = re.compile(r'<meta name="hl-file-key" content="[^"]*">')


def code_of(s):
    """A lab's code alone: without its designs, its data and the tags that are its own."""
    found, end, _ = locate_data(s)
    return OWN_META.sub("", (s[:found.start(2)] + found.group(3) + s[end:]).replace(BLANK, ""))


def upgraded(old, template):
    """The current template holding this lab's designs, data and key."""
    found, end, _ = locate_data(template)
    new = template[:found.start(2)] + found.group(3) + template[end:]
    own = KEY_META.search(old[:2000])
    new = KEY_META.sub(lambda m: own.group(0) if own else "", new, count=1)
    if BLANK in old[:2000]:
        new = new.replace('<meta charset="utf-8">', '<meta charset="utf-8">' + BLANK, 1)
    state = read_state(old)
    if state is not None:
        new = render_file(new, *split(state))
    if read_state(new) != state:
        raise ValueError("the designs would not come through unchanged")
    return new


def upgrade_lab(name, write=False):
    """Report what upgrading would do, and do it only when asked to. A lab with its own code is left alone."""
    target = Path(name).expanduser().resolve()
    if target == HERE / DEFAULT_PAGE or HERE / "Backups" in target.parents:
        return f"SKIPPED {target}: this is a template or a backup."
    try:
        old = target.read_text(encoding="utf-8")
        if not locate_data(old):
            return f"SKIPPED {target}: not an HTML Lab."
        template = (HERE / DEFAULT_PAGE).read_text(encoding="utf-8")
        mine = code_of(old)
        if mine == code_of(template):
            return f"UP TO DATE {target}"
        earlier = (HERE / "Backups").rglob("*Template*.html")
        if not any(mine == code_of(t) for t in (p.read_text(encoding="utf-8") for p in earlier) if locate_data(t)):
            return f"REFUSED {target}: its code matches no saved version of the template, so it may have its own changes."
        new = upgraded(old, template)
        state = read_state(old)
        count = sum(q.get("kind") == "design" for pg in state["pages"] for q in pg["pieces"]) if state else 0
        if not write:
            return f"CAN UPGRADE {target}: {count} designs would be kept. Nothing was written."
        remember_template()
        keep = BACKUPS / "upgrades"
        keep.mkdir(mode=0o700, parents=True, exist_ok=True)
        copy = keep / f"{target.stem} {time.strftime('%Y-%m-%d %H%M%S')}.html"
        shutil.copy2(target, copy)
        with SAVE_LOCK:
            if target.read_text(encoding="utf-8") != old:
                return f"SKIPPED {target}: it changed while being checked."
            write_file(target, old, new)
        return f"UPGRADED {target}: {count} designs kept. The old file is at {copy}"
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        return f"SKIPPED {target}: {err}"


def upgrade_on_open(name):
    """Run when a lab opens or refreshes. Upgrades only an unedited copy of an older template (see upgrade_lab).
    Turn it off by making the file no-auto-upgrade in the bridge's work folder."""
    latest = template_version()
    if (Path(WORKDIR) / "no-auto-upgrade").exists():
        return {"ok": True, "upgraded": False, "latest": latest, "result": "Automatic upgrades are off."}
    if not name:
        return {"ok": False, "upgraded": False, "latest": latest, "result": "No lab file was named."}
    result = upgrade_lab(name, write=True)
    return {"ok": True, "upgraded": result.startswith("UPGRADED"), "latest": latest, "result": result}


def load_key():
    os.makedirs(WORKDIR, mode=0o700, exist_ok=True)
    path = Path(WORKDIR) / "key.js"
    found = re.search(r'"([\w-]{20,})"', path.read_text()) if path.exists() else None
    key = found.group(1) if found else secrets.token_urlsafe(24)
    if not found:
        path.write_text(f'window.HL_BRIDGE_KEY="{key}";\n')
        path.chmod(0o600)
    return key


def main():
    global TOKEN
    if len(sys.argv) > 1 and sys.argv[1] in ("new", "add"):
        cli = argparse.ArgumentParser(prog="claude_bridge.py")
        sub = cli.add_subparsers(dest="cmd", required=True)
        new = sub.add_parser("new")
        new.add_argument("lab")
        new.add_argument("--no-open", action="store_true")
        add = sub.add_parser("add")
        add.add_argument("lab")
        add.add_argument("design")
        add.add_argument("--name", required=True)
        add.add_argument("--w", type=int, required=True)
        add.add_argument("--h", type=int, required=True)
        add.add_argument("--page")
        a = cli.parse_args()
        if a.cmd == "add":
            add_design(a.lab, a.design, a.name, a.w, a.h, a.page)
            print(f"Added {a.name} to {a.lab}")
            return
        target = new_lab(a.lab)
        print(target)
        if not a.no_open:
            subprocess.run(["open", str(target)])
        return
    if len(sys.argv) > 2 and sys.argv[1] == "upgrade":   # a dry run unless --write is given
        for name in sys.argv[2:]:
            if name != "--write":
                print(upgrade_lab(name, "--write" in sys.argv))
        return
    if len(sys.argv) > 2 and sys.argv[1] == "open":
        target = Path(sys.argv[2]).expanduser().resolve()
        print(target)
        if "--no-open" not in sys.argv:
            subprocess.run(["open", str(target)])
        return
    TOKEN = load_key()
    if not (HERE / DEFAULT_PAGE).exists():
        sys.exit(f"Missing page: {HERE / DEFAULT_PAGE}")
    server = http.server.ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Claude bridge on http://127.0.0.1:{PORT}/  (Ctrl-C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
