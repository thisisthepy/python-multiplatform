"""What `aot-build` links a program of `typedpython.extern` with (#443, docs/design/typedpython-aot-native-library.md section 5; agent
proposal, not owner-confirmed): the options of the command line and the file `<entry>.link.toml` beside the program. SPEC N-17."""
from __future__ import annotations

import platform
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class LinkError(Exception):
    """The link inputs do not fit the program; the message says why."""


_SHARED = re.compile(r"\.(dylib|dll|so(\.\d+)*)$")


def static_name(name: str) -> str:
    return f"{name}.lib" if sys.platform == "win32" else f"lib{name}.a"


@dataclass
class Inputs:
    """What a program is linked with: the options of the command line, and the same keys of the link file."""

    libs: list[str] = field(default_factory=list)           # --link-lib: paths or names
    folders: list[Path] = field(default_factory=list)       # -L
    system: list[str] = field(default_factory=list)         # --system-lib
    frameworks: list[str] = field(default_factory=list)     # --framework


def link_file(entry: Path) -> Path:
    return Path(entry).with_suffix(".link.toml")


_ARCH = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}
_TABLES = ("common", "macos", "macos-arm64", "macos-x86_64", "linux", "linux-arm64", "linux-x86_64", "windows", "windows-arm64",
           "windows-x86_64")
_KEYS = {"link-lib": "libs", "link-folder": "folders", "system-lib": "system", "framework": "frameworks"}


def target() -> tuple[str, str]:
    """The tables of this computer: its system, and its system with its processor."""
    system = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    machine = platform.machine().lower()
    return system, f"{system}-{_ARCH.get(machine, machine)}"


def read(path: Path) -> Inputs:
    """The link file: what `[common]` and the tables of this computer say, in this order. A path in it starts at its folder."""
    try:
        tables = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise LinkError(f"aot/link-file: {path} cannot be read: {e}") from None
    for name, table in tables.items():
        if name not in _TABLES or not isinstance(table, dict):
            raise LinkError(f"aot/link-file: {path}: `{name}` is none of the tables {', '.join(_TABLES)}")
        for key, values in table.items():
            if key not in _KEYS:
                raise LinkError(f"aot/link-file: {path}: [{name}] has the key `{key}`, which is none of {', '.join(_KEYS)}")
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise LinkError(f"aot/link-file: {path}: `{key}` of [{name}] must be a list of strings")
    here = target()
    if set(tables) - {"common"} and not set(tables) & set(here):
        raise LinkError(f"aot/link-target: {path} has tables of targets and none for this computer: add [{here[1]}] or [{here[0]}]")
    found = Inputs()
    for name in ("common", *here):
        for key, values in tables.get(name, {}).items():
            for one in values:
                if key == "link-folder":
                    found.folders.append(path.parent / one)
                elif key == "link-lib" and _is_path(one):
                    found.libs.append(str(path.parent / one))
                else:
                    getattr(found, _KEYS[key]).append(one)
    return found


_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")


def system_flags(names: list[str], frameworks: list[str], msvc: bool) -> list[str]:
    """What the linker gets after the files, in the order given and each once: a static library finds there what it needs of the system."""
    for one in (*names, *frameworks):
        if not _NAME.fullmatch(one):
            raise LinkError(f"aot/link-input: `{one}` is not the name of a library or framework of the system")
    if frameworks and sys.platform != "darwin":
        raise LinkError(f"aot/link-input: a framework (`{frameworks[0]}`) is for macOS only; put it into the table [macos] of the link file")
    if msvc:
        return [n if n.endswith(".lib") else f"{n}.lib" for n in dict.fromkeys(names)]
    return [f"-l{n}" for n in dict.fromkeys(names)] + [a for f in dict.fromkeys(frameworks) for a in ("-framework", f)]


def _is_path(one: str) -> bool:
    path = Path(one)
    return bool(_SHARED.search(one)) or path.suffix in (".a", ".lib", ".o", ".obj") or len(path.parts) > 1


def link_inputs(libraries: list[str], given: list[str], folders: list[Path]) -> list[str]:
    """The files the linker gets for `--link-lib` (`given`: paths or names) and `-L` (`folders`). A name is looked for here and not
    by the linker, which would take a shared library of that name first, and the program would need it where it runs."""
    files: list[Path] = []
    for one in given:
        path = Path(one)
        if _SHARED.search(one):
            raise LinkError(f"aot/link-input: `{one}` is a shared library; the executable would need it where it runs, so "
                            f"give the static one (`{static_name('NAME')}`)")
        if _is_path(one):
            if not path.is_file():
                raise LinkError(f"aot/link-input: the link input `{one}` does not exist")
            files.append(path.resolve())
            continue
        names = [static_name(one), f"lib{one}.a"]                   # (a GCC on Windows makes the second)
        hit = next((p for f in folders for n in names if (p := f / n).is_file()), None)
        if hit is None:
            raise LinkError(f"aot/link-input: `{static_name(one)}` is in none of the folders of `-L`"
                            + (": " + ", ".join(map(str, folders)) if folders else " (none was given)"))
        files.append(hit.resolve())
    have = {f.name for f in files}
    objects = any(f.suffix in (".o", ".obj") for f in files)
    for name in libraries:
        if not objects and not have & {static_name(name), f"lib{name}.a", f"{name}.lib"}:
            raise LinkError(f"aot/extern-library: the library `{name}` has no link input (`--link-lib {static_name(name)}`, or "
                            f"`--link-lib {name} -L FOLDER`, or `link-lib` in the link file beside the program)")
    return [str(f) for f in files]
