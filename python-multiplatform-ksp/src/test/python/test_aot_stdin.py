"""#443: standard input in the AOT mode: input(), sys.stdin.readline(), sys.stdin.read(), `for line in sys.stdin`."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_aot_tier_s1 import _env, _need_cc, _write
from typedpython import aot

MAIN = '\n\nif __name__ == "__main__":\n    main()\n'

READS = '''import sys


def total() -> int:
    t = 0
    for line in sys.stdin:
        if line.startswith("#"):
            continue
        if line.strip() == "stop":
            break
        t += len(line)
    else:
        print("no stop")
    return t


def main() -> None:
    try:
        n = int(input("how many? "))
        names: list[str] = []
        for i in range(n):
            names.append(input())
        print(names)
        print(repr(input() + "|" + input(f"{n}> ")))
        print(repr(sys.stdin.readline()))
        print(total(), total())
        print(repr(sys.stdin.read()), repr(sys.stdin.read()), repr(sys.stdin.readline()))
    except ValueError as e:
        print("bad", e)
    except EOFError as e:
        print("end", e)
    input("last? ")
''' + MAIN

INPUTS = [
    b"", b"\n", b"x\n", b"1", b"1\n", b"1\na", b"0\n1\n2\n3\n",
    b"2\nab\r\nc\xff\xe2\x82\xac d\nx\n\nskip\r\nline\r\n1\n#\n2\nstop\n7\xf0\x9f\n\nend",
    b"1\n\x00nul\x00\n\xed\xa0\x80\n\xf4\x90\x80\x80\n\xc0\x80 \xe2\x82\n\xf0\x9f\x98\x80\nstop\nstop\nrest\r\r\n",
    b"1\n" + b"long " * 40_000 + b"\n" + "\u00e9\u4e2d\U0001f600".encode() * 5_000 + b"\nb\nc\n" + b"line\n" * 5_000,
]


@pytest.fixture(scope="module")
def program(tmp_path_factory):
    _need_cc()
    d = tmp_path_factory.mktemp("stdin")
    src = _write(d, READS)
    return src, aot.build(src, d / "reads")


@pytest.mark.parametrize("k", range(len(INPUTS)))
def test_every_read_is_cpythons(program, k: int):
    src, exe = program
    py = subprocess.run([sys.executable, str(src)], input=INPUTS[k], capture_output=True)
    ours = subprocess.run([str(exe)], input=INPUTS[k], capture_output=True, env=_env())
    assert (ours.returncode, ours.stdout) == (py.returncode, py.stdout)
    assert ours.stderr.splitlines()[-1:] == py.stderr.splitlines()[-1:]


def test_an_answer_is_read_when_it_comes(tmp_path: Path):
    """The prompt and what was printed before are out while the program waits, and a line is taken without waiting for more."""
    _need_cc()
    src = _write(tmp_path, "import sys\n\n\ndef main() -> None:\n    print('hello')\n    a = input('name? ')\n    print('hi', a)\n"
                           "    b = sys.stdin.readline()\n    print(b)\n" + MAIN)
    exe = aot.build(src, tmp_path / "talk")
    p = subprocess.Popen([str(exe)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=_env())
    assert p.stdin is not None and p.stdout is not None

    def expect(text: bytes) -> None:
        got = b""
        while len(got.replace(b"\r", b"")) < len(text):
            piece = os.read(p.stdout.fileno(), 100)         # type: ignore[union-attr]
            assert piece, got
            got += piece
        assert got.replace(b"\r", b"") == text
    expect(b"hello\nname? ")
    p.stdin.write(b"Kim\n")
    p.stdin.flush()
    expect(b"hi Kim\n")
    p.stdin.write(b"b\n")
    p.stdin.flush()
    expect(b"b\n\n")
    p.stdin.close()
    assert p.wait(30) == 0


def _refusal(tmp_path: Path, source: str) -> str:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, source))
    return str(raised.value)


@pytest.mark.parametrize("line, says", [
    ("x = input(3)", "prompt of input()"),
    ("x = input('a', 'b')", "at most one argument"),
    ("x = sys.stdin.readline(5)", "for line in sys.stdin"),
    ("x = sys.stdin.readlines()", "for line in sys.stdin"),
])
def test_other_forms_are_refused(tmp_path: Path, line: str, says: str):
    assert says in _refusal(tmp_path, f"import sys\n\n\ndef main() -> None:\n    {line}\n    print(len(x))\n    sys.exit(0)\n" + MAIN)


def test_a_program_with_its_own_input_keeps_it(tmp_path: Path):
    _need_cc()
    src = _write(tmp_path, "def input(n: int) -> int:\n    return n + 1\n\n\ndef main() -> None:\n    print(input(4))\n" + MAIN)
    exe = aot.build(src, tmp_path / "own")
    assert subprocess.run([str(exe)], capture_output=True, env=_env()).stdout.split() == [b"5"]
