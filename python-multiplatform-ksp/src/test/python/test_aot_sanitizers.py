"""The sanitizer job (TP_SANITIZE=1, #443) finds planted faults in an AOT program: a leak, a use after free and an
overflow. Without this a job that checks nothing would be green too. Only that job runs it."""
import subprocess
import sys

import pytest

from typedpython.aot import cc

FAULTS = {
    "leak": ("void *volatile p = malloc(24); p = NULL;", b"LeakSanitizer"),
    "use after free": ("char *volatile p = malloc(24); free(p); return p[3];", b"heap-use-after-free"),
    "overflow": ("volatile int a = 2147483647; a = a + argc; return a == 0;", b"signed integer overflow"),
    "none": ("void *volatile p = malloc(24); free(p);", b""),
}


@pytest.mark.skipif(not cc.sanitizing(), reason="only under TP_SANITIZE=1")
@pytest.mark.parametrize("fault", FAULTS)
def test_a_planted_fault_is_reported(tmp_path, fault):
    if fault == "leak" and not sys.platform.startswith("linux"):
        pytest.skip("the leak checker is on for Linux only")
    body, report = FAULTS[fault]
    exe = cc.compile_executable(
        f"#include <stdlib.h>\nint main(int argc, char **argv) {{ (void)argv; {body} return 0; }}\n", tmp_path / "prog")
    done = subprocess.run([str(exe)], capture_output=True)
    assert (done.returncode != 0) == (fault != "none"), done.stderr
    assert report in done.stderr
