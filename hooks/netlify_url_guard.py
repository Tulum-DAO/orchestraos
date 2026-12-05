#!/usr/bin/env python3
"""PreToolUse(Bash) guard: refuse `netlify deploy --alias/--branch`, which makes a "--" URL (x--site.netlify.app).

WHY: `netlify deploy --alias x` and branch deploys publish at x--site.netlify.app. A double-hyphen host reads as broken
to the people it is shared with, and messaging apps mangle it. When a site cap pushes seats toward alias deploys on one
existing site, every deliverable ends up on such a host. Deliverables go to the client's ONE pages site (`--prod`, one
path per page, an accumulating directory) or to a custom subdomain.

WHAT IT REFUSES: a `netlify` / `ntl` / `netlify-cli` invocation whose subcommand is `deploy` and whose own argv carries
`--alias`, `--alias=...`, `--branch`, `--branch=...` or `-b` (older CLIs), with netlify in COMMAND position (only
wrappers like npx/nice/timeout before it). Tokenised with shlex per command segment after dropping heredoc bodies, so
a quoted commit message, an echo, or a mail body that quotes the rule never matches.

WHAT IT DOES NOT SEE (named, not discovered): a draft deploy (`netlify deploy` without --prod) also prints a
"<id>--site" URL; that is a preview for the seat itself and stays legal. Deploys through the Netlify API (curl), Codex
seats (~/.codex/hooks.json) and Grok seats (~/.grok/hooks) are outside this Claude PreToolUse hook.

FAIL-OPEN on anything unexpected (exit 0). Every refusal is one line in $ORCHESTRA_DIR/logs/netlify-url-guard.log
(command sha only, never the text).
"""
import hashlib
import json
import os
import re
import shlex
import sys
import time

NETLIFY_BINS = {"netlify", "ntl", "netlify-cli"}
BAD_FLAGS = ("--alias", "--branch")
SEP_RE = re.compile(r"\|\||&&|[;\n|&()]")

MESSAGE = (
    "BLOCKED (netlify-url-guard): `netlify deploy {flag}` makes a URL with a double hyphen (x--site.netlify.app).\n"
    "Fleet rule: never a \"--\" Netlify URL for anything the operator or a client reads.\n"
    "Do instead: deploy with --prod to the client's ONE pages site (one accumulating directory, one path per page,\n"
    "badge off), or a custom subdomain. Nothing was deployed."
)


def _log_path() -> str:
    d = (os.environ.get("ORCHESTRA_DIR") or "").strip()
    if not d or "$" in d or not os.path.isabs(os.path.expanduser(d)):
        d = "~/.orchestra"
    return os.path.join(os.path.expanduser(d), "logs", "netlify-url-guard.log")


def record(cmd: str, flag: str) -> None:
    try:
        p = os.environ.get("NETLIFY_URL_GUARD_LOG") or _log_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        sha = hashlib.sha256(cmd.encode("utf-8", "replace")).hexdigest()[:16]
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} REFUSE flag={flag} cmd_sha={sha}\n")
    except Exception:  # noqa: BLE001 - a record never changes a verdict
        pass


def _segments(cmd: str):
    """shlex tokens per command segment; separators inside quotes stay inside their token."""
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()")
    lex.whitespace_split = True
    lex.commenters = ""
    seg = []
    for tok in lex:
        if tok and set(tok) <= set(";&|()"):
            if seg:
                yield seg
            seg = []
        else:
            seg.append(tok)
    if seg:
        yield seg


HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
# Words that may stand in front of the real command in one segment: `npx netlify ...`, `nice -n 19 taskset -c 6,7 ...`.
WRAPPERS = {"npx", "bunx", "pnpm", "yarn", "dlx", "exec", "env", "sudo", "nice", "time", "timeout", "taskset", "flock",
            "nohup", "command", "builtin", "xargs"}
ARGISH_RE = re.compile(r"^(-.*|[A-Za-z_][A-Za-z0-9_]*=.*|[\d,.:]+[smhd]?|.*\.lock)$")


def _strip_heredocs(cmd: str) -> str:
    """Drop heredoc BODIES (mail and file text, never commands): a mail quoting the rule must pass."""
    out, end, dash = [], None, False
    for line in cmd.split("\n"):
        if end is not None:
            if (line.strip() if dash else line) == end:
                end = None
            continue
        out.append(line)
        m = None
        for m in HEREDOC_RE.finditer(line):
            pass
        if m:
            end, dash = m.group(2), m.group(0).startswith("<<-")
    return "\n".join(out)


def _newlines_to_separators(cmd: str) -> str:
    """An unquoted newline ends a command (shlex would read it as plain whitespace); a quoted one stays text."""
    out, q, esc = [], None, False
    for ch in cmd:
        if esc:
            esc = False
        elif ch == "\\" and q != "'":
            esc = True
        elif q:
            q = None if ch == q else q
        elif ch in "'\"":
            q = ch
        elif ch == "\n":
            ch = ";"
        out.append(ch)
    return "".join(out)


def _in_command_position(toks, i) -> bool:
    return all(os.path.basename(t) in WRAPPERS or ARGISH_RE.match(t) for t in toks[:i])


def refusal_for(cmd: str):
    """The offending flag if `cmd` runs `netlify deploy` with --alias/--branch/-b, else None."""
    if not cmd or "deploy" not in cmd:
        return None
    cmd = _newlines_to_separators(_strip_heredocs(cmd))
    try:
        segs = list(_segments(cmd))
    except ValueError:  # unbalanced quotes: fall back to a plain split per segment
        segs = [s.split() for s in SEP_RE.split(cmd)]
    for toks in segs:
        for i, t in enumerate(toks):
            if os.path.basename(t) not in NETLIFY_BINS or not _in_command_position(toks, i):
                continue
            rest = toks[i + 1:]
            if not rest or rest[0] != "deploy":
                continue
            for a in rest[1:]:
                for f in BAD_FLAGS:
                    if a == f or a.startswith(f + "="):
                        return f
                if a == "-b":
                    return "-b"
    return None


# File tools carry no shell command; anything else with a command is a shell call, whatever the runtime names it
# (Claude "Bash", Codex and Grok their own names, and Codex may pass the command as an argv list).
NON_SHELL_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit", "Read", "Glob", "Grep"}


def shell_command(data: dict) -> str:
    if data.get("tool_name") in NON_SHELL_TOOLS:
        return ""
    cmd = (data.get("tool_input") or {}).get("command") or data.get("command") or ""
    if isinstance(cmd, list):
        cmd = cmd[2] if len(cmd) >= 3 and cmd[1] in ("-c", "-lc") else " ".join(shlex.quote(str(c)) for c in cmd)
    return cmd if isinstance(cmd, str) else ""


def main() -> int:
    try:
        data = json.load(sys.stdin)
        cmd = shell_command(data)
        flag = refusal_for(cmd)
    except Exception:  # noqa: BLE001 - fail open
        return 0
    if not flag:
        return 0
    record(cmd, flag)
    print(MESSAGE.format(flag=flag), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
