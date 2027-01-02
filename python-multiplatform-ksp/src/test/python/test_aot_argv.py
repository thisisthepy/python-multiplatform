"""`sys.argv[1:]` in an AOT program (issue #775): the same output as CPython, wherever it stands. SPEC N-17."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from typedpython import aot

ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}
PROGRAM = """import sys


def total(numbers: list[int]) -> int:
    return sum(numbers)


def main() -> None:
    args = sys.argv[1:]
    for word in args:
        print(word.upper())
    for word in sys.argv[2:]:
        if word == "2":
            continue
        print(word, len(word))
    numbers = [int(t) for t in sys.argv[1:] if t.isdigit() and t != "7"]
    print(total(numbers), len(args), len(sys.argv[3:]))
    print(" ".join(sys.argv[1:]))
    args.append("end")
    print(args, "x" in sys.argv[1:], "x" not in sys.argv, "x" in args)
    skipped = 0
    for word in sys.argv:
        skipped += 1
    else:
        print("all", skipped)
    print(sum([len(a) for a in sys.argv[9:]]))


if __name__ == "__main__":
    main()
    for a in sys.argv[1:]:
        print(a)
"""


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    folder = tmp_path_factory.mktemp("argv")
    (folder / "prog.py").write_text(PROGRAM, encoding="utf-8")
    return folder / "prog.py", aot.build(folder / "prog.py", folder / "prog")


@pytest.mark.parametrize("words", [[], ["1", "2", "x", "7"], ["고양", "", "2"]])
def test_the_words_of_the_command_line(built, words):
    program, exe = built
    runs = [subprocess.run([*start, *words], capture_output=True, encoding="utf-8", env=None if start[0] != sys.executable else ENV)
            for start in ([sys.executable, str(program)], [str(exe)])]
    assert runs[0].returncode == 0, runs[0].stderr
    lines = [r.stdout.replace("\r\n", "\n") for r in runs]
    assert lines[0] == lines[1] and runs[1].returncode == 0


def test_a_list_that_a_program_could_change_is_refused(tmp_path):
    for body in ("    x = sys.argv\n    print(len(x))", "    x = sys.argv[1:2]\n    print(len(x))", "    x = sys.argv[-1:]\n    print(len(x))"):
        (tmp_path / "p.py").write_text(f"import sys\n\n\ndef main() -> None:\n{body}\n\n\nif __name__ == \"__main__\":\n    main()\n", encoding="utf-8")
        with pytest.raises(aot.AotError):
            aot.generate(tmp_path / "p.py")
