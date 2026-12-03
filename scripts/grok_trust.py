#!/usr/bin/env python3
"""grok_trust.py <dir> [grok-bin] — trust ONE directory before a grok seat starts.

An interactive grok process stops at "Do you trust the contents of this
directory?" unless that directory is already in
$GROK_HOME/trusted_folders.toml (default ~/.grok):

    [folders."<absolute directory>"]
    trusted = true
    decided_at = <epoch seconds>

Prefer the binary's own flag. `grok --cwd <dir> --trust-folder inspect` writes
the store and exits. The word after --trust-folder is not a path: a path there
is a prompt, so this passes the directory only as --cwd.

If that flag does not leave the directory trusted, write the same table entry
directly. A directory that is already listed is left byte for byte.

Rules for the direct write, and for the directory either path will accept:
  * Only the exact directory, after resolving symlinks.
  * Refused: /, the home directory, any directory that contains the home
    directory, anything with glob characters, and anything that is not an
    existing directory.
  * Every other folder and every other line is kept.
  * A file that is not valid TOML, or whose folders value is not a table, is
    refused and not written. The flag is not tried on that file.
  * The direct write takes an exclusive flock on trusted_folders.toml.lock
    and replaces the file atomically. The flag is not run while that lock
    is held (grok locks the same file).

Exit 0 means the directory is trusted. Exit 3 means refused or failed. One
plain line on stderr says which and why. The spawn path refuses the spawn
instead of opening a pane that will sit on the question.
"""
import fcntl
import json
import os
import shutil
import subprocess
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


def _store_paths():
    home = grok_home()
    os.makedirs(home, mode=0o700, exist_ok=True)
    return home, os.path.join(home, "trusted_folders.toml"), os.path.join(home, "trusted_folders.toml.lock")


def _locked(fn):
    """Run fn while holding the trust-store lock. Never call grok from fn."""
    _home, _cfg, lock_path = _store_paths()
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        return fn()
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _read_store():
    """(text, mode, exists). Raise Refused on a file that is not valid text."""
    _home, cfg, _lock = _store_paths()
    try:
        with open(cfg, encoding="utf-8") as f:
            text = f.read()
        return text, os.stat(cfg).st_mode & 0o777, True
    except FileNotFoundError:
        return "", 0o600, False
    except UnicodeError as e:
        raise Refused(f"trusted_folders.toml is not valid UTF-8 ({e}); fix it, then spawn again") from None


def _is_trusted(folders: dict, target: str) -> bool:
    entry = folders.get(target)
    return isinstance(entry, dict) and entry.get("trusted") is True


def _resolve_bin(given: str) -> str:
    if given and os.access(given, os.X_OK):
        return given
    return shutil.which(given or "grok") or ""


def _flag_persists(target: str, bin_path: str) -> bool:
    """True when `grok --cwd <target> --trust-folder inspect` left target trusted.

    The flag is boolean. The directory is --cwd. `inspect` is a subcommand, so
    the process writes the store and exits instead of starting a session.
    """
    bin_path = _resolve_bin(bin_path)
    if not bin_path:
        return False
    try:
        subprocess.run(
            [bin_path, "--cwd", target, "--trust-folder", "inspect"],
            cwd=target,
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    def look():
        text, _mode, _exists = _read_store()
        try:
            folders = _folders(_parsed(text))
        except Refused:
            return False
        return _is_trusted(folders, target)

    try:
        return _locked(look)
    except Refused:
        return False


def _write_store(target: str) -> str:
    """Insert target. Return "already" or "written". Raise Refused. Leave a bad file."""
    def write():
        text, mode, _exists = _read_store()
        folders = _folders(_parsed(text))
        if target in folders:
            return "already"
        epoch = int(time.time())
        new = _append(text, target, epoch)
        try:
            checked = _folders(_parsed(new))
        except Refused as e:
            raise Refused(f"could not add the trust entry without changing other settings ({e})") from None
        if not _is_trusted(checked, target) or not isinstance(checked[target].get("decided_at"), int):
            raise Refused("could not add the trust entry without changing other settings")
        for key, value in folders.items():
            if checked.get(key) != value:
                raise Refused("could not add the trust entry without changing other settings")
        home, cfg, _lock = _store_paths()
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

    return _locked(write)


def ensure_trusted(arg: str, bin_path: str = "") -> str:
    """Return "already", "flag", or "written". Raise Refused. Leave a bad file untouched."""
    target = resolve_target(arg)

    def look():
        text, _mode, _exists = _read_store()
        folders = _folders(_parsed(text))
        return target in folders

    # A file that does not parse is refused here, before the flag can rewrite it.
    if _locked(look):
        return "already"
    if _flag_persists(target, bin_path):
        return "flag"
    return _write_store(target)


def main(argv) -> int:
    arg = argv[1] if len(argv) > 1 else ""
    bin_path = argv[2] if len(argv) > 2 else ""
    try:
        result = ensure_trusted(arg, bin_path)
    except Refused as e:
        sys.stderr.write(f"{PREFIX}: refused: {e}\n")
        return 3
    except OSError as e:
        sys.stderr.write(f"{PREFIX}: failed: could not update trusted_folders.toml in {grok_home()}: {e}\n")
        return 3
    if result in ("flag", "written"):
        how = "--trust-folder" if result == "flag" else "trust file"
        sys.stderr.write(
            f"{PREFIX}: trusted {os.path.realpath(os.path.expanduser(arg))} for grok ({how})\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
