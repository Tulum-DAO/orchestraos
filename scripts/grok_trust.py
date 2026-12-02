#!/usr/bin/env python3
"""grok_trust.py <dir> — mark ONE directory trusted in Grok's trusted_folders.toml.

An interactive grok process stops at a directory-trust question unless
$GROK_HOME/trusted_folders.toml (default ~/.grok) already contains:

    [folders."<absolute directory>"]
    trusted = true
    decided_at = <epoch seconds>

Rules:
  * Only the exact directory, after resolving symlinks.
  * Refused: /, the home directory, any directory that contains the home
    directory, anything with glob characters, and anything that is not an
    existing directory.
  * Idempotent. A directory that is already a folders key is left byte for byte.
  * Every other folder and every other line is kept.
  * A file that is not valid TOML, or whose folders value is not a table, is
    refused and not written.
  * Serialised with an exclusive flock on trusted_folders.toml.lock.
  * Atomic: temp file in the same directory, fsync, then rename.

Exit 0 means the directory is trusted (written now, or already). Exit 3 means
refused or failed. One plain line on stderr says which and why. The spawn path
refuses the spawn instead of opening a pane that will sit on the question.
"""
import fcntl
import json
import os
import sys
import tempfile
import time

try:
    import tomllib
except ImportError:  # pragma: no cover — 3.11+ is required
    tomllib = None

PREFIX = "grok_trust"
_GLOB = set("*?[]{}")


class Refused(Exception):
    pass


def grok_home() -> str:
    return os.environ.get("GROK_HOME") or os.path.expanduser("~/.grok")


def resolve_target(arg: str) -> str:
    """The absolute directory to trust, or Refused."""
    if not arg or not str(arg).strip():
        raise Refused("no directory given")
    if _GLOB & set(arg):
        raise Refused(f"{arg!r} contains glob characters; only one exact directory can be trusted")
    target = os.path.realpath(os.path.expanduser(arg))
    if not os.path.isdir(target):
        raise Refused(f"{target} is not an existing directory")
    home = os.path.realpath(os.path.expanduser("~"))
    if target == "/":
        raise Refused("refusing to trust / (the whole filesystem)")
    if target == home:
        raise Refused(f"refusing to trust the home directory {home}; spawn the seat in a project directory")
    if home.startswith(target.rstrip("/") + "/"):
        raise Refused(f"refusing to trust {target}: it contains the home directory")
    return target


def _parsed(text: str):
    if tomllib is None:
        raise Refused("Python 3.11+ (tomllib) is needed to edit trusted_folders.toml")
    try:
        return tomllib.loads(text) if text.strip() else {}
    except tomllib.TOMLDecodeError as e:
        raise Refused(f"trusted_folders.toml is not valid TOML ({e}); fix it, then spawn again") from None


def _folders(data) -> dict:
    if "folders" not in data:
        return {}
    folders = data["folders"]
    if not isinstance(folders, dict):
        raise Refused("trusted_folders.toml has a folders value that is not a table; fix it, then spawn again")
    return folders


def _entry(target: str, epoch: int) -> str:
    return (
        f"[folders.{json.dumps(target)}]\n"
        "trusted = true\n"
        f"decided_at = {epoch}\n"
    )


def _append(text: str, target: str, epoch: int) -> str:
    block = _entry(target, epoch)
    if not text.strip():
        return block
    if not text.endswith("\n"):
        text += "\n"
    if not text.endswith("\n\n"):
        text += "\n"
    return text + block


def ensure_trusted(arg: str) -> str:
    """Return "already" or "written". Raise Refused. Leave a bad file untouched."""
    target = resolve_target(arg)
    home = grok_home()
    os.makedirs(home, mode=0o700, exist_ok=True)
    cfg = os.path.join(home, "trusted_folders.toml")
    lock_path = os.path.join(home, "trusted_folders.toml.lock")
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            with open(cfg, encoding="utf-8") as f:
                text = f.read()
            mode = os.stat(cfg).st_mode & 0o777
        except FileNotFoundError:
            text, mode = "", 0o600
        except UnicodeError as e:
            raise Refused(f"trusted_folders.toml is not valid UTF-8 ({e}); fix it, then spawn again") from None
        folders = _folders(_parsed(text))
        if target in folders:
            return "already"
        epoch = int(time.time())
        new = _append(text, target, epoch)
        try:
            checked = _folders(_parsed(new))
        except Refused as e:
            raise Refused(f"could not add the trust entry without changing other settings ({e})") from None
        entry = checked.get(target)
        if not isinstance(entry, dict) or entry.get("trusted") is not True or not isinstance(entry.get("decided_at"), int):
            raise Refused("could not add the trust entry without changing other settings")
        for key, value in folders.items():
            if checked.get(key) != value:
                raise Refused("could not add the trust entry without changing other settings")
        fd, tmp = tempfile.mkstemp(dir=home, prefix=".trusted_folders.toml.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(new)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, mode)
            os.replace(tmp, cfg)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return "written"
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def main(argv) -> int:
    arg = argv[1] if len(argv) > 1 else ""
    try:
        result = ensure_trusted(arg)
    except Refused as e:
        sys.stderr.write(f"{PREFIX}: refused: {e}\n")
        return 3
    except OSError as e:
        sys.stderr.write(f"{PREFIX}: failed: could not update trusted_folders.toml in {grok_home()}: {e}\n")
        return 3
    if result == "written":
        sys.stderr.write(f"{PREFIX}: trusted {os.path.realpath(os.path.expanduser(arg))} for grok\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
