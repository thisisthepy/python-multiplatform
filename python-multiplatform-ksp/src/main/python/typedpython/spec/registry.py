"""The list of requirements, `specs.toml` (SPEC N-18 stage 2, #736). Standard library only.

One table per id: `sentence`, `state` (draft, agreed, withdrawn), `why`, `file`, `text`. The tool writes the file and keeps
every field it does not know; it never writes `agreed`, a person does (the change of the file is what the owner reviews).
"""
import ast
import datetime
import hashlib
import inspect
import io
import math
import re
import subprocess
import textwrap
import tokenize
import tomllib
from pathlib import Path

from typedpython.spec.kept import rel

NAME = "specs.toml"
STATES = ("draft", "agreed", "withdrawn")
_ORDER = ("sentence", "state", "why", "file", "text")


class BadList(Exception):
    """specs.toml cannot be read."""


class AgainstError(Exception):
    """The revision of `--against` cannot be read."""


# ---------- what the code says ----------

def _is_spec_decorator(node, sentence: str) -> bool:
    return (isinstance(node, ast.Call) and bool(node.args) and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == sentence)


def _tokens(source: str) -> str:
    kinds = {tokenize.INDENT: "+", tokenize.DEDENT: "-", tokenize.NEWLINE: ";"}
    return " ".join(kinds.get(t.type, t.string) for t in tokenize.generate_tokens(io.StringIO(source + "\n").readline)
                    if t.type not in (tokenize.COMMENT, tokenize.NL, tokenize.ENDMARKER))


def text_of(spec) -> str:
    """A hash of the sentence and of the function's tokens: no comments, no blank lines and no `@spec(...)`, so no `why`. Tokens
    and not `ast.unparse`, whose text may differ between two versions of Python."""
    try:
        source = textwrap.dedent(inspect.getsource(spec.function))
        fn = ast.parse(source).body[0]
        others = [ast.get_source_segment(source, d) or "" for d in fn.decorator_list if not _is_spec_decorator(d, spec.sentence)]
        body = "\0".join(map(_tokens, [*others, "\n".join(source.splitlines()[fn.lineno - 1:])]))
    except (OSError, TypeError, SyntaxError, IndexError, tokenize.TokenError):
        body = ""
    return hashlib.sha256(f"{spec.sentence}\0{body}".encode("utf-8", "surrogatepass")).hexdigest()[:16]


def entries(specs, root: Path) -> dict[str, dict]:
    return {s.id: {"sentence": s.sentence, "why": s.why, "file": rel(s.path, root), "text": text_of(s)} for s in specs}


# ---------- reading and writing ----------

def load(root: Path) -> dict | None:
    """The list as a dict, None when there is no file."""
    path = Path(root) / NAME
    if not path.is_file():
        return None
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError) as e:            # TOMLDecodeError and UnicodeDecodeError are ValueErrors
        raise BadList(str(e).splitlines()[0] if str(e) else type(e).__name__) from e


_ESCAPES = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f"}


def _string(s: str) -> str:
    out = []
    for ch in s:
        o = ord(ch)
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif o < 0x20 or o == 0x7F:
            out.append(f"\\u{o:04x}")
        elif 0xD800 <= o <= 0xDFFF:
            out.append("\ufffd")                  # TOML has no lone surrogates
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else _string(k)


def _value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return "nan" if math.isnan(v) else ("inf" if v > 0 else "-inf") if math.isinf(v) else repr(v)
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_key(str(k))} = {_value(x)}" for k, x in v.items()) + " }" if v else "{}"
    return _string(str(v))


def dump(data: dict) -> str:
    lines = [f"{_key(k)} = {_value(v)}" for k, v in data.items() if not isinstance(v, dict)]
    if lines:
        lines.append("")
    for id_ in sorted(k for k, v in data.items() if isinstance(v, dict)):
        row = data[id_]
        lines.append(f"[{_key(id_)}]")
        lines += [f"{k} = {_value(row[k])}" for k in _ORDER if k in row]
        lines += [f"{_key(k)} = {_value(v)}" for k, v in row.items() if k not in _ORDER]
        lines.append("")
    return "\n".join(lines)


# ---------- --update ----------

def update(root: Path, specs) -> list[str]:
    """Write specs.toml for the specs found; returns what the tool says. A changed sentence or text is a draft again."""
    root = Path(root)
    old = load(root) or {}
    data = dict(old)
    notes = []
    for id_, e in entries(specs, root).items():
        prev = old.get(id_) if isinstance(old.get(id_), dict) else None
        if prev is None:
            data[id_] = {"sentence": e["sentence"], "state": "draft", "why": e["why"], "file": e["file"], "text": e["text"]}
            notes.append(f"{id_}: added as draft")
        elif prev.get("state") == "withdrawn":
            notes.append(f"{id_}: withdrawn in {NAME} and used again in the code; left as it is")
        else:
            row = {**prev, "sentence": e["sentence"], "file": e["file"], "text": e["text"]}
            row["why"] = e["why"] or prev.get("why", "")
            row.setdefault("state", "draft")
            if prev.get("sentence") != e["sentence"] or prev.get("text") != e["text"]:
                row["state"] = "draft"
                notes.append(f"{id_}: the sentence or the body changed, so the state is draft again; the promise may have "
                             f"become weaker, and this is not checked yet")
            data[id_] = row
    text = dump(data)
    path = root / NAME
    if not path.is_file() or path.read_bytes() != text.encode("utf-8"):
        path.write_bytes(text.encode("utf-8"))
        notes.append(f"{NAME} written: {sum(isinstance(v, dict) for v in data.values())} ids")
    else:
        notes.append(f"{NAME} is up to date")
    return notes


# ---------- the checks of a plain run ----------

def _against(root: Path, ref: str, present: dict) -> list[str]:
    if ref.startswith("-"):
        raise AgainstError(f"{ref} is not a git revision")
    try:
        r = subprocess.run(["git", "show", f"{ref}:./{NAME}"], cwd=root, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise AgainstError(f"cannot read {NAME} at {ref}: {e}") from e
    if r.returncode != 0:
        why = (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["git failed"])[0]
        raise AgainstError(f"cannot read {NAME} at {ref}: {why}")
    try:
        old = tomllib.loads(r.stdout.decode("utf-8"))
    except ValueError as e:
        raise AgainstError(f"{NAME} at {ref} cannot be read: {e}") from e
    return [f"{id_} is in the list at {ref} and not in the list now" for id_, v in old.items()
            if isinstance(v, dict) and id_ not in present]


def check(root: Path, specs, files, against: str | None = None) -> list[str] | None:
    """The errors of a plain run: None when there is no list (and no `--against`), else a list that may be empty.
    `files`: the files that were looked at, which decides whether an id can be called gone."""
    root = Path(root)
    if not (root / NAME).is_file() and against is None:
        return None
    try:
        listed = load(root) or {}
    except BadList as e:
        return [f"{NAME} cannot be read: {e}"]
    problems = []
    now = entries(specs, root)
    looked = {Path(f).resolve() for f in files}
    for id_, e in now.items():
        row = listed.get(id_)
        if not isinstance(row, dict):
            if (root / NAME).is_file():
                problems.append(f"{id_} is in the code ({e['file']}) and not in the list; run typedpython spec --update")
        elif row.get("state") == "withdrawn":
            problems.append(f"{id_} is withdrawn in the list and used again in the code; give the new requirement a new id")
        elif row.get("sentence") != e["sentence"] or row.get("text") != e["text"]:
            problems.append(f"{id_}: the sentence or the body changed since the list was written; run typedpython spec "
                            f"--update (the state goes back to draft)")
    for id_, row in listed.items():
        if not isinstance(row, dict):
            continue
        state = row.get("state")
        if state not in STATES:
            problems.append(f"{id_}: the state {state!r} is none of {', '.join(STATES)}")
        if state == "agreed" and not str(row.get("why", "")).strip():
            problems.append(f"{id_} is agreed with an empty why")
        successor = row.get("successor")
        if id_ in now or state == "withdrawn" or (isinstance(successor, str) and isinstance(listed.get(successor), dict)):
            continue
        where = row.get("file")
        if isinstance(where, str) and (root / where).exists() and (root / where).resolve() not in looked:
            continue                                  # only some paths were given: its file was not looked at
        problems.append(f"{id_} is in the list and gone from the code; mark it withdrawn or give it successor = \"ID\" of "
                        f"an id in the list")
    if against is not None:
        problems += _against(root, against, listed)
    return problems
