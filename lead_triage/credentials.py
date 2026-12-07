"""Read and update local credentials without interpreting shell commands."""

import errno
import getpass
import os
import re
import shlex
import stat
import tempfile
import warnings
from pathlib import Path

LOCAL_FILE = Path(".env.local")
NAMES = ("ANTHROPIC_API_KEY", "SLACK_WEBHOOK_URL")
ASSIGNMENT = re.compile(r"[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*(.*)")


def _read_lines(path, *, secure=False):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, encoding="utf-8", newline="") as file:
            metadata = os.fstat(file.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
                raise ValueError(".env.local must be a regular file owned by the current user.")
            if metadata.st_nlink != 1:
                raise ValueError(".env.local cannot be a hard link.")
            if secure and stat.S_IMODE(metadata.st_mode) != 0o600:
                os.fchmod(file.fileno(), 0o600)
            elif metadata.st_mode & 0o077:
                raise ValueError(".env.local must have owner-only permissions. Run setup to secure it.")
            return file.readlines()
    except FileNotFoundError:
        return []
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(".env.local must be a regular file, without a symlink.") from None
        raise
    except UnicodeError:
        raise ValueError(".env.local must use UTF-8.") from None


def _assignments(lines):
    for index, line in enumerate(lines):
        match = ASSIGNMENT.fullmatch(line.rstrip("\r\n"))
        if match:
            name, value = match.groups()
            yield index, name, value


def _values(lines, names):
    values = {}
    for _, name, value in _assignments(lines):
        if name in names:
            try:
                tokens = shlex.split(value, comments=True, posix=True)
            except ValueError:
                continue
            if len(tokens) <= 1:
                values[name] = tokens[0] if tokens else ""
    return values


def credential(name):
    if name in os.environ:
        return os.environ[name]
    return _values(_read_lines(LOCAL_FILE), {name}).get(name)


def _write_private(path, lines):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", dir=path.parent,
        prefix=f"{path.name}.", delete=False,
    ) as file:
        temporary = Path(file.name)
        try:
            file.writelines(lines)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def setup():
    updates = {}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            for name in NAMES:
                value = getpass.getpass(f"{name} (blank to keep or skip): ")
                if value:
                    if any(character in value for character in "\r\n\x00"):
                        raise ValueError("Credentials must be single-line text.")
                    updates[name] = value
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        raise ValueError("Setup requires a terminal with hidden input. No credentials were written.") from None

    lines = _read_lines(LOCAL_FILE, secure=True)
    positions = {name: index for index, name, _ in _assignments(lines)}
    for name, value in updates.items():
        assignment = f"{name}={shlex.quote(value)}"
        if name in positions:
            index = positions[name]
            ending = lines[index][len(lines[index].rstrip("\r\n")):]
            lines[index] = assignment + ending
        else:
            if lines and not lines[-1].endswith(("\r", "\n")):
                lines[-1] += "\n"
            lines.append(assignment + "\n")

    if updates:
        _write_private(LOCAL_FILE, lines)

    saved = _values(lines, NAMES)
    for name in NAMES:
        status = "configured" if os.environ.get(name, saved.get(name)) else "not configured"
        print(f"{name}: {status}")
    return 0
