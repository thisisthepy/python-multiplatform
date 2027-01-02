"""What `aot-build` links a program of `typedpython.extern` with (#443, docs/design/typedpython-aot-native-library.md section 5; agent
proposal, not owner-confirmed): the options of the command line and the file `<entry>.link.toml` beside the program. SPEC N-17."""
from __future__ import annotations

import os
import platform
import re
import shutil
import struct
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from typedpython import cbuild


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
    beside: list[Path] = field(default_factory=list)        # --beside
    inside: list[Path] = field(default_factory=list)        # --inside


def link_file(entry: Path) -> Path:
    return Path(entry).with_suffix(".link.toml")


_ARCH = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}
_TABLES = ("common", "macos", "macos-arm64", "macos-x86_64", "linux", "linux-arm64", "linux-x86_64", "windows", "windows-arm64",
           "windows-x86_64")
_KEYS = {"link-lib": "libs", "link-folder": "folders", "system-lib": "system", "framework": "frameworks", "beside": "beside",
         "inside": "inside"}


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
                if key in ("link-folder", "beside", "inside"):
                    getattr(found, _KEYS[key]).append(path.parent / one)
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


def gather(entry: Path, libraries: list[str], libs: list[str] | None, folders: list[Path] | None, system: list[str] | None,
           frameworks: list[str] | None) -> tuple[list[str], list[str], Inputs]:
    """What the command line and the link file beside `entry` give together: the files to link, the flags of the system's
    libraries, and the link file itself."""
    settings = link_file(entry)
    file = read(settings) if settings.is_file() else Inputs()
    return (link_inputs(libraries, [*(libs or []), *file.libs], [*(folders or []), *file.folders]),
            system_flags([*(system or []), *file.system], [*(frameworks or []), *file.frameworks], cbuild._is_msvc()), file)


def check_files(beside: list[Path], inside: list[Path], read: set[str], exe: Path) -> None:
    """The files of `--beside` and `--inside` are there, no two of them, nor the executable, have one name, and the program reads
    those inside (`read`: the names of its `extern.data`), for nothing else can."""
    names = [exe.name]
    for one in (*beside, *inside):
        option = "--beside" if one in beside else "--inside"
        if not one.is_file():
            raise LinkError(f"aot/link-input: the file `{one}` of `{option}` does not exist")
        if one.name in names:
            raise LinkError(f"aot/link-input: two files of the program have the name `{one.name}`")
        names.append(one.name)
    for one in inside:
        if one.name not in read:
            raise LinkError(f"aot/link-input: the program has no `extern.data({one.name!r})`, which alone reads a file of `--inside`")
    if sys.platform == "win32" and sum(one.stat().st_size for one in inside) >= 2**31 - 2**24:
        raise LinkError("aot/link-input: an executable of Windows holds less than 2 GB; put the files of `--inside` beside it (`--beside`)")


_PAGE = 16384           # (the largest page of the systems: a file inside begins at one, as a mapped one does)
_ASSEMBLER = {"darwin": ("__TPDATA,__inside", "_"), "win32": ('.tpi,"dr"', "")}


def _quoted(path: Path) -> str:
    """A path in a string of the assembler, in a string of C."""
    text = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return text.replace("\\", "\\\\").replace('"', '\\"')


def inside_table(files: list[Path], msvc: bool) -> str:
    """The C text that puts `files` into the executable: the assembler includes them, or an object holds them (`inside_objects`)."""
    section, mark = _ASSEMBLER.get(sys.platform, ('.tpinside,"a"', ""))
    out, rows = ["", "#include <stdint.h>"], []
    for i, one in enumerate(files):
        size = one.stat().st_size
        out.append(f"extern const unsigned char tpi_{i}[];")
        if not msvc:
            out.append(f'__asm__(".section {section.replace(chr(34), chr(92) + chr(34))}\\n.globl {mark}tpi_{i}\\n.balign {_PAGE}\\n{mark}tpi_{i}:\\n"\n'
                       f'        ".incbin \\"{_quoted(one)}\\"\\n.byte 0\\n.text\\n");')
        name = "".join(f"\\{b:03o}" for b in one.name.encode())
        rows.append(f'    {{"{name}", {len(one.name.encode())}, tpi_{i}, INT64_C({size}), NULL}},')
    return "\n".join([*out, "static const struct tpa_data tpa_inside_files[] = {", *rows, "    {NULL, 0, NULL, 0, NULL}", "};",
                      "static const struct tpa_data *tpa_data_inside(void) { return tpa_inside_files; }", ""])


def inside_objects(files: list[Path], folder: Path, machine: str | None = None) -> list[str]:
    """For MSVC, whose C includes no file: a COFF object for each, with one section that holds the file and the symbol `tpi_<i>`."""
    made = []
    for i, one in enumerate(files):
        size, to = one.stat().st_size, folder / f"tpi_{i}.obj"
        number = 0xAA64 if _ARCH.get((machine or platform.machine()).lower()) == "arm64" else 0x8664
        end = 60 + size + 1
        with open(one, "rb") as file, open(to, "wb") as f:
            f.write(struct.pack("<HHIIIHH", number, 1, 0, end, 1, 0, 0))                # the header: one section, one symbol
            f.write(struct.pack("<8sIIIIIIHHI", b".tpi", 0, 0, size + 1, 60, 0, 0, 0, 0, 0x40D00040))   # initialised, read, from 4,096: the
            shutil.copyfileobj(file, f, 1 << 20)                                                   # most that link.exe takes without /ALIGN
            f.write(b"\0")                                      # (an empty file has a place too)
            f.write(struct.pack("<8sIhHBB", f"tpi_{i}".encode(), 0, 1, 0, 2, 0) + struct.pack("<I", 4))     # no long names
        made.append(str(to))
    return made


_MISSING = re.compile(r'''^\s*"_?([^"]+)", referenced from|undefined reference to [`'](.+?)'|undefined symbol: (\S+)|unresolved external symbol (?:"__declspec\(dllimport\) )?(\S+)''', re.M)


def missing(c_text: str, output: str) -> LinkError | None:
    """What the linker did not find, from what it wrote, or None where that is not why it failed."""
    names = sorted({next(filter(None, found)) for found in _MISSING.findall(output)})
    if not names:
        return None
    calls = [n for n in names if re.search(rf"\b{re.escape(n)}\b", c_text)]
    others = [n for n in names if n not in calls]
    parts = []
    if calls:
        parts.append(f"no library that is linked has {', '.join(f'`{n}`' for n in calls)}, which the program calls")
        if any(n.endswith("_last_error") for n in calls):
            parts.append("a library with a `fallible` function has a NAME_last_error")
        if any(n.endswith("_free") for n in calls):
            parts.append("a library that gives a str, bytes or a list has a NAME_free")
    if others:
        parts.append(f"a linked library needs {', '.join(f'`{n}`' for n in others[:5])}{' and more' if len(others) > 5 else ''}: "
                     "give the library that has it with `--link-lib`, `--system-lib` or, on macOS, `--framework`")
    return LinkError("aot/link-symbol: " + "; ".join(parts))


def put_beside(files: list[Path], exe: Path) -> None:
    """Copies the files into the folder of `exe`. One that is there already, with the same size and time, is left: weights are large."""
    for one in files:
        to = exe.parent / one.name
        if to.exists():
            a, b = one.stat(), to.stat()
            if os.path.samestat(a, b) or (a.st_size, a.st_mtime_ns) == (b.st_size, b.st_mtime_ns):
                continue
        part = to.with_name(to.name + ".part")          # (a program that has the old file mapped keeps it)
        try:
            shutil.copy2(one, part)
            os.replace(part, to)
        finally:
            part.unlink(missing_ok=True)
