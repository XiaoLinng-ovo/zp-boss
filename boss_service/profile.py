"""Bounded profile snapshots: never copy a running browser or extract archive paths."""
import base64
import io
from pathlib import PurePosixPath
import re
import stat
import tarfile

from .protocol import AgentError

MAX_ARCHIVE = 4 * 1024 * 1024
MAX_EXPANDED = 32 * 1024 * 1024
MAX_FILES = 4096
ROOT_FILES = {"Local State"}
DEFAULT_FILES = {"Cookies", "Preferences", "Secure Preferences", "Web Data"}
DEFAULT_TREES = {"Network", "Local Storage", "Session Storage", "IndexedDB"}
WINDOWS_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9\u00b9\u00b2\u00b3])", re.IGNORECASE)


def _safe_windows_component(part):
    return (part not in ("", ".", "..") and not any(ord(char) < 32 or char in '<>:"|?*' for char in part)
            and not part.endswith((" ", ".")) and "~" not in part
            and not WINDOWS_RESERVED.fullmatch(part.partition(".")[0].rstrip(" ")))


def _is_reparse_point(path):
    try:
        return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except (AttributeError, OSError):
        return path.is_symlink()


def allowed(name):
    path = PurePosixPath(name)
    parts = path.parts
    if (not parts or path.is_absolute() or path.as_posix() != name or ".." in parts
            or "\\" in name or "\x00" in name or not all(_safe_windows_component(part) for part in parts)):
        return False
    return (len(parts) == 1 and name in ROOT_FILES or
            len(parts) == 2 and parts[0] == "Default" and parts[1] in DEFAULT_FILES or
            len(parts) >= 3 and parts[0] == "Default" and parts[1] in DEFAULT_TREES)


def export_profile(root):
    if _is_reparse_point(root) or not root.is_dir():
        raise AgentError("DESKTOP_PROFILE_INVALID")
    output = io.BytesIO()
    total = count = 0
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for path in sorted(root.rglob("*")):
            name = path.relative_to(root).as_posix()
            if _is_reparse_point(path) or not path.is_file() or not allowed(name):
                continue
            # Reject symlinked ancestors too; the browser owns this untrusted directory.
            if any(_is_reparse_point(parent) for parent in path.parents if parent != root):
                raise AgentError("DESKTOP_PROFILE_INVALID")
            total += path.stat().st_size
            count += 1
            if total > MAX_EXPANDED or count > MAX_FILES:
                raise AgentError("DESKTOP_PROFILE_TOO_LARGE")
            archive.add(path, arcname=name, recursive=False)
    data = output.getvalue()
    if not data or len(data) > MAX_ARCHIVE:
        raise AgentError("DESKTOP_PROFILE_TOO_LARGE")
    return base64.b64encode(data).decode("ascii")


def restore_profile(root, encoded):
    """Populate a fresh private workspace; discard it if validation fails."""
    try:
        if _is_reparse_point(root) or not root.is_dir() or any(root.iterdir()):
            raise ValueError()
        if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_ARCHIVE + 2) // 3):
            raise ValueError()
        data = base64.b64decode(encoded, validate=True)
        if not data or len(data) > MAX_ARCHIVE:
            raise ValueError()
        seen = set()
        directory_names = {}
        total = 0
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for member in archive:
                key = member.name.casefold()
                if not member.isfile() or not allowed(member.name) or key in seen:
                    raise ValueError()
                seen.add(key)
                total += member.size
                if member.size < 0 or total > MAX_EXPANDED or len(seen) > MAX_FILES:
                    raise ValueError()
                parts = PurePosixPath(member.name).parts
                current = root
                for part in parts[:-1]:
                    current = current / part
                    name = current.relative_to(root).as_posix()
                    if directory_names.setdefault(name.casefold(), name) != name or _is_reparse_point(current):
                        raise ValueError()
                    current.mkdir(exist_ok=True, mode=0o700)
                target = current / parts[-1]
                with archive.extractfile(member) as source, target.open("xb") as destination:
                    remaining = member.size
                    while remaining:
                        chunk = source.read(min(remaining, 65536))
                        if not chunk:
                            raise ValueError()
                        destination.write(chunk)
                        remaining -= len(chunk)
                target.chmod(0o600)
    except Exception:
        raise AgentError("DESKTOP_PROFILE_INVALID") from None
