"""Opt-in, bounded path index and code retrieval using registered workspace access."""

import json
import os
import re
import stat
from uuid import UUID

from forge.workspaces.file_access import WorkspaceCodeSearcher, WorkspaceFileReader
from forge.workspaces.registry import WorkspaceError, WorkspaceRegistry

SUFFIXES = (".py", ".pyi", ".js", ".ts", ".tsx", ".rs", ".go", ".java", ".md", ".toml")


def _paths(fd, prefix, remaining, depth=0):
    if depth > 12:
        return
    with os.scandir(fd) as entries:
        for entry in entries:
            if remaining[0] <= 0:
                return
            remaining[0] -= 1
            name = entry.name
            if name.startswith(".") or "\\" in name:
                continue
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                if WorkspaceCodeSearcher._is_ignored_directory(name):
                    continue
                child = os.open(name, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    yield from _paths(child, prefix + name + "/", remaining, depth + 1)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and name.endswith(SUFFIXES):
                yield prefix + name


def project_context(registry: WorkspaceRegistry, wid: UUID, query: str) -> str:
    terms = set(re.findall(r"[a-zA-Z_][a-zA-Z_0-9]{2,63}", query[:2048].casefold()))
    reader = WorkspaceFileReader(registry, max_read_bytes=65536)
    with registry.access(wid) as ws:
        fd = reader._open_root_directory(ws, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            paths = list(_paths(fd, "", [4096]))
        finally:
            os.close(fd)
        paths.sort(
            key=lambda p: (
                p != "AGENTS.md",
                -sum(t in p.casefold() for t in terms),
                p.count("/"),
                p,
            )
        )
        data = {}
        if paths:
            data["paths"] = [p[:180] for p in paths[:24]]
        matches = []
        for path in paths[:64]:
            if path != "AGENTS.md" and (not terms or len(matches) >= 8):
                continue
            try:
                content = reader.read_text(wid, path)
            except (WorkspaceError, OSError, UnicodeError):
                continue
            if path == "AGENTS.md":
                data["AGENTS.md"] = content[:1200]
            elif not path.endswith((".toml", ".md")):
                for i, line in enumerate(content.splitlines(), 1):
                    if any(t in line.casefold() for t in terms):
                        matches.append([path[:180], i, line[:160]])
                        break
        if matches:
            data["matches"] = matches
        return json.dumps(data, ensure_ascii=False) if data else ""
