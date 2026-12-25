"""In-memory mirror of the Platform hosted bundle contract."""

import base64
import unicodedata
from uuid import UUID


def identifier(value):
    """Accept canonical lowercase UUIDs at both ends of the Crew subprocess."""
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def unique(items):
    value = dict(items)
    if len(value) != len(items):
        raise ValueError("Repeated field")
    return value


def is_script(path):
    return path.startswith("scripts/") and path.endswith(".py")


def references(files):
    return sorted(
        path for path in files if not is_script(path) and not path.startswith("assets/")
    )


def unpack(data):
    """Validate before reserving a turn. Never extract members onto the host."""
    if "files" not in data:
        return {}
    members = data["files"]
    if not isinstance(members, dict) or not 1 <= len(members) <= 31:
        raise ValueError("Invalid companion count")
    paths = {"skill.md"}
    size = len(data["skill"].encode())
    files = {}
    for path, encoded in members.items():
        if (
            not isinstance(path, str)
            or not 1 <= len(path) <= 256
            or not path.isprintable()
            or "\\" in path
            or ":" in path
            or any(
                not s or s.endswith((".", " ")) or len(s.encode()) > 255
                for s in path.split("/")
            )
            or path.split("/")[-1].casefold() == "skill.md"
            or not isinstance(encoded, str)
        ):
            raise ValueError("Invalid companion")
        normalized = unicodedata.normalize("NFC", path).casefold()
        if any(
            normalized == p
            or p.startswith(normalized + "/")
            or normalized.startswith(p + "/")
            for p in paths
        ):
            raise ValueError("Conflicting path")
        paths.add(normalized)
        raw = base64.b64decode(encoded, validate=True)
        size += len(raw)
        if size > 256 * 1024 or base64.b64encode(raw).decode() != encoded:
            raise ValueError("Invalid file data")
        if not path.startswith("assets/"):
            if not (
                is_script(path)
                or path.lower().endswith((".md", ".txt"))
                or path.startswith("references/")
                and path.lower().endswith((".csv", ".tsv", ".json", ".yaml", ".yml"))
            ):
                raise ValueError("Unsupported file")
            text = raw.decode("utf-8-sig")
            if not text.strip() or "\0" in text:
                raise ValueError("Invalid text")
        files[path] = raw
    return files
