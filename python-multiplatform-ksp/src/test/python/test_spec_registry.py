"""The list of requirements, `specs.toml` (SPEC N-18 stage 2, #736): `--update`, the checks of a plain run, `--against`."""
import argparse
import datetime
import os
import shutil
import subprocess
import textwrap
import tomllib

import pytest

from typedpython.spec import Result, cli

HEAD = "from typedpython.spec import spec, assume\n"


@pytest.fixture(autouse=True)
def root_here(tmp_path):
    (tmp_path / ".git").mkdir()     # the root of the run; else the search goes up into the repository of the test


@pytest.fixture(autouse=True)
def no_child(monkeypatch):
    monkeypatch.setattr(cli, "run_spec", lambda spec, *, seed=None, count=200, timeout=10.0, replay=None:
                        Result(spec.id, "tested", count, seed or 1, {}, None, [], f"{count} values tried"))


def ns(*targets, **kw):
    values = dict(targets=[str(t) for t in targets], seed=None, count=10, timeout=10.0, value=None, rerun=False,
                  update=False, against=None, compiled=None, compiler=None)
    return argparse.Namespace(**{**values, **kw})


def go(capsys, *targets, **kw):
    code = cli.run(ns(*targets, **kw))
    return code, capsys.readouterr().out


def write(tmp_path, name, *specs):
    """specs: (id, sentence, check, why)"""
    text = HEAD
    for id_, sentence, check, why in specs:
        extra = f", why={why!r}" if why else ""
        text += f"\n@spec({sentence!r}, id={id_!r}{extra})\ndef f_{id_.replace('-', '_').replace('.', '_').replace(' ', '_')}(n: int):\n    {check}\n"
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def table(tmp_path):
    return tomllib.loads((tmp_path / "specs.toml").read_text(encoding="utf-8"))


def two(tmp_path):
    return write(tmp_path, "spec_a.py", ("SORT-1", "keeps the elements", "assert n == n", ""),
                 ("SORT-2", "is ordered", "assert n >= n", "#12"))


# ---------- the root ----------

def test_the_root_is_the_nearest_folder_with_specs_toml_else_git_else_the_folder(tmp_path, monkeypatch):
    from typedpython.spec import kept
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    (deep / "spec_x.py").write_text("", encoding="utf-8")
    assert kept.find_root(deep / "spec_x.py") == tmp_path                   # .git of the fixture
    (tmp_path / "a" / ".git").mkdir()
    assert kept.find_root(deep / "spec_x.py") == tmp_path / "a"
    (tmp_path / "specs.toml").write_text("", encoding="utf-8")
    assert kept.find_root(deep / "spec_x.py") == tmp_path                   # specs.toml beats a nearer .git
    (tmp_path / "a" / "specs.toml").write_text("", encoding="utf-8")
    assert kept.find_root(deep) == tmp_path / "a"                           # a folder as first path
    shutil.rmtree(tmp_path / ".git")
    (tmp_path / "a" / "specs.toml").unlink()
    (tmp_path / "specs.toml").unlink()
    (tmp_path / "a" / ".git").rmdir()
    monkeypatch.setattr(kept, "_has", lambda d, name: False)                # no marker anywhere above
    assert kept.find_root(deep / "spec_x.py") == deep


# ---------- --update ----------

def test_a_run_without_the_list_checks_nothing_and_creates_only_the_results_folder(tmp_path, capsys):
    path = two(tmp_path)
    code, out = go(capsys, path)
    assert code == 0 and "specs.toml" not in out
    assert sorted(p.name for p in tmp_path.iterdir()) == [".git", ".typedpython-spec", "spec_a.py"]


def test_update_writes_one_sorted_table_per_id_as_a_draft(tmp_path, capsys):
    write(tmp_path, "spec_b.py", ("B-1", "b one", "assert True", ""))
    two(tmp_path)
    code, out = go(capsys, tmp_path, update=True)
    assert code == 0 and not (tmp_path / ".typedpython-spec").exists()      # --update runs nothing
    data = table(tmp_path)
    assert list(data) == ["B-1", "SORT-1", "SORT-2"]
    e = data["SORT-2"]
    assert (e["sentence"], e["state"], e["why"], e["file"]) == ("is ordered", "draft", "#12", "spec_a.py")
    assert len(e["text"]) >= 16 and e["text"] != data["SORT-1"]["text"]
    assert data["SORT-1"]["why"] == "" and data["B-1"]["file"] == "spec_b.py"
    assert "SORT-1" in out and "draft" in out
    raw = (tmp_path / "specs.toml").read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n")
    assert raw.index(b"[B-1]") < raw.index(b"[SORT-1]") < raw.index(b"[SORT-2]")


def test_update_twice_changes_nothing_and_never_writes_agreed(tmp_path, capsys):
    two(tmp_path)
    go(capsys, tmp_path, update=True)
    first = (tmp_path / "specs.toml").read_bytes()
    code, out = go(capsys, tmp_path, update=True)
    assert code == 0 and (tmp_path / "specs.toml").read_bytes() == first
    assert "agreed" not in first.decode("utf-8")


def test_the_text_ignores_comments_blank_lines_and_the_why_and_follows_the_body(tmp_path, capsys):
    path = write(tmp_path, "spec_a.py", ("A-1", "holds", "assert n == n", "#1"))
    go(capsys, path, update=True)
    base = table(tmp_path)["A-1"]["text"]
    path.write_text(path.read_text(encoding="utf-8").replace("assert n == n", "# why this\n\n    assert  n == n  # more")
                    .replace("why='#1'", "why='#2, and a longer reason'"), encoding="utf-8")
    go(capsys, path, update=True)
    e = table(tmp_path)["A-1"]
    assert e["text"] == base and e["why"] == "#2, and a longer reason" and e["state"] == "draft"
    path.write_text(path.read_text(encoding="utf-8").replace("n == n", "n >= n"), encoding="utf-8")
    code, out = go(capsys, path)
    assert code == 1 and "A-1" in out and "--update" in out


def test_a_changed_sentence_or_body_puts_the_state_back_to_draft_and_warns(tmp_path, capsys):
    path = write(tmp_path, "spec_a.py", ("SORT-1", "keeps the elements", "assert n == n", "#1"),
                 ("SORT-2", "is ordered", "assert n >= n", "#12"))
    go(capsys, path, update=True)
    text = (tmp_path / "specs.toml").read_text(encoding="utf-8")
    (tmp_path / "specs.toml").write_text(text.replace('state = "draft"', 'state = "agreed"'), encoding="utf-8")
    code, out = go(capsys, path)
    assert code == 0 and "specs.toml" not in out
    assert table(tmp_path)["SORT-1"]["state"] == "agreed"
    path.write_text(path.read_text(encoding="utf-8").replace("keeps the elements", "keeps all elements"), encoding="utf-8")
    code, out = go(capsys, path, update=True)
    assert code == 0 and table(tmp_path)["SORT-1"]["state"] == "draft" and table(tmp_path)["SORT-2"]["state"] == "agreed"
    line = next(l for l in out.splitlines() if "SORT-1" in l and "weaker" in l)
    assert "not checked yet" in line and "draft" in line
    path.write_text(path.read_text(encoding="utf-8").replace("assert n >= n", "assert n <= n"), encoding="utf-8")
    code, out = go(capsys, path, update=True)
    assert table(tmp_path)["SORT-2"]["state"] == "draft" and "SORT-2" in out and "weaker" in out


def test_an_id_that_left_the_code_stays_in_the_file_and_the_fields_of_the_user_are_kept(tmp_path, capsys):
    path = two(tmp_path)
    go(capsys, path, update=True)
    text = (tmp_path / "specs.toml").read_text(encoding="utf-8")
    text = text.replace("[SORT-1]", '[SORT-1]\nowner = "ana"\ntags = ["a", "b"]\nweight = 2.5\nflag = true\n'
                                    'since = 2027-01-02\nmeta = { x = 1, y = "z" }\nsuccessor = "SORT-2"')
    (tmp_path / "specs.toml").write_text(text, encoding="utf-8")
    before = table(tmp_path)
    write(tmp_path, "spec_a.py", ("SORT-2", "is ordered", "assert n >= n", "#12"))      # SORT-1 is gone from the code
    go(capsys, path, update=True)
    after = table(tmp_path)
    assert after["SORT-1"] == before["SORT-1"]
    assert after["SORT-1"]["since"] == datetime.date(2027, 1, 2) and after["SORT-1"]["meta"] == {"x": 1, "y": "z"}
    write(tmp_path, "spec_a.py", ("SORT-1", "keeps the elements", "assert n == n", ""),
          ("SORT-2", "is ordered", "assert n >= n", "#12"))
    go(capsys, path, update=True)
    kept_fields = table(tmp_path)["SORT-1"]
    assert {k: v for k, v in kept_fields.items() if k in before["SORT-1"]} == before["SORT-1"]   # nothing lost


def test_every_string_is_escaped_so_that_it_reads_back_equal(tmp_path, capsys):
    hard = ['say "hi" \\ and \\n', "line one\nline two\ttab", "\x01\x1f control \x7f", "caf\u00e9 \u4e2d\u6587 \U0001F600",
            "a = b # not a comment [x] 'quoted'", "''' and \"\"\" and \\\"", "ends with backslash \\", "  padded  ", "\r\n crlf"]
    specs = tuple((f"H-{i}", s, "assert True", s) for i, s in enumerate(hard))
    path = write(tmp_path, "spec_h.py", *specs, ("ODD ID.1", "an id that needs quotes", "assert True", ""))
    go(capsys, path, update=True)
    data = table(tmp_path)
    for i, s in enumerate(hard):
        assert data[f"H-{i}"]["sentence"] == s and data[f"H-{i}"]["why"] == s
    assert data["ODD ID.1"]["sentence"] == "an id that needs quotes"
    assert not (tmp_path / ".typedpython-spec").exists()
    raw = (tmp_path / "specs.toml").read_bytes()
    assert b"\r" not in raw.replace(b"\\r", b"") and raw.decode("utf-8")
    code, out = go(capsys, path)                                             # and the list equals the code
    assert code == 0 and "specs.toml" not in out


def test_a_list_with_windows_line_ends_is_read(tmp_path, capsys):
    path = two(tmp_path)
    go(capsys, path, update=True)
    raw = (tmp_path / "specs.toml").read_bytes()
    (tmp_path / "specs.toml").write_bytes(raw.replace(b"\n", b"\r\n"))
    assert go(capsys, path)[0] == 0


def test_why_of_the_code_is_written_and_the_why_of_the_list_is_not_erased(tmp_path, capsys):
    path = write(tmp_path, "spec_a.py", ("A-1", "holds", "assert True", ""))
    go(capsys, path, update=True)
    text = (tmp_path / "specs.toml").read_text(encoding="utf-8")
    (tmp_path / "specs.toml").write_text(text.replace('why = ""', 'why = "decided in #5"'), encoding="utf-8")
    go(capsys, path, update=True)
    assert table(tmp_path)["A-1"]["why"] == "decided in #5"


def test_a_withdrawn_id_is_not_touched_by_update(tmp_path, capsys):
    path = write(tmp_path, "spec_a.py", ("A-1", "holds", "assert True", ""))
    (tmp_path / "specs.toml").write_text('[A-1]\nsentence = "old"\nstate = "withdrawn"\nwhy = "gone"\nfile = "x.py"\ntext = "0"\n',
                                         encoding="utf-8")
    code, out = go(capsys, path, update=True)
    assert table(tmp_path)["A-1"]["sentence"] == "old" and table(tmp_path)["A-1"]["state"] == "withdrawn"
    assert "A-1" in out and "withdrawn" in out


# ---------- the checks of a plain run ----------

def errors(out):
    return [l for l in out.splitlines() if l.strip().startswith("specs.toml")]


def test_a_list_that_matches_the_code_is_no_error(tmp_path, capsys):
    path = two(tmp_path)
    go(capsys, path, update=True)
    code, out = go(capsys, path)
    assert code == 0 and not errors(out)


def test_an_id_in_the_code_and_not_in_the_list_is_an_error(tmp_path, capsys):
    path = two(tmp_path)
    go(capsys, path, update=True)
    write(tmp_path, "spec_c.py", ("NEW-1", "new", "assert True", ""))
    code, out = go(capsys, tmp_path)
    (line,) = errors(out)
    assert code == 1 and "NEW-1" in line and "not in the list" in line and "--update" in line


@pytest.mark.parametrize("old,new,what", [("keeps the elements", "keeps all elements", "sentence"),
                                           ("assert n == n", "assert n >= n", "body")])
def test_a_changed_sentence_or_text_is_an_error_that_says_to_update(tmp_path, capsys, old, new, what):
    path = two(tmp_path)
    go(capsys, path, update=True)
    path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    code, out = go(capsys, path)
    (line,) = errors(out)
    assert code == 1 and "SORT-1" in line and "changed" in line and "--update" in line


def test_an_id_gone_from_the_code_is_an_error_unless_withdrawn_or_replaced(tmp_path, capsys):
    path = two(tmp_path)
    go(capsys, path, update=True)
    write(tmp_path, "spec_a.py", ("SORT-2", "is ordered", "assert n >= n", "#12"))
    code, out = go(capsys, path)
    (line,) = errors(out)
    assert code == 1 and "SORT-1" in line and "gone" in line and "withdrawn" in line and "successor" in line
    text = (tmp_path / "specs.toml").read_text(encoding="utf-8")
    withdrawn = text.replace('[SORT-1]\nsentence = "keeps the elements"\nstate = "draft"', '[SORT-1]\nsentence = "keeps the elements"\nstate = "withdrawn"')
    assert withdrawn != text
    (tmp_path / "specs.toml").write_text(withdrawn, encoding="utf-8")
    code, out = go(capsys, path)
    assert code == 0 and not errors(out)
    (tmp_path / "specs.toml").write_text(text.replace("[SORT-1]", '[SORT-1]\nsuccessor = "SORT-2"'), encoding="utf-8")
    code, out = go(capsys, path)
    assert code == 0 and not errors(out)
    (tmp_path / "specs.toml").write_text(text.replace("[SORT-1]", '[SORT-1]\nsuccessor = "NOWHERE-9"'), encoding="utf-8")
    code, out = go(capsys, path)
    assert code == 1 and "SORT-1" in errors(out)[0]


def test_agreed_with_an_empty_why_is_an_error(tmp_path, capsys):
    path = two(tmp_path)
    go(capsys, path, update=True)
    text = (tmp_path / "specs.toml").read_text(encoding="utf-8")
    (tmp_path / "specs.toml").write_text(text.replace('state = "draft"', 'state = "agreed"'), encoding="utf-8")
    code, out = go(capsys, path)
    (line,) = errors(out)                                    # SORT-1 has an empty why, SORT-2 has one
    assert code == 1 and "SORT-1" in line and "empty why" in line


def test_a_withdrawn_id_used_again_is_an_error(tmp_path, capsys):
    path = two(tmp_path)
    go(capsys, path, update=True)
    text = (tmp_path / "specs.toml").read_text(encoding="utf-8")
    (tmp_path / "specs.toml").write_text(text.replace('state = "draft"', 'state = "withdrawn"', 1), encoding="utf-8")
    code, out = go(capsys, path)
    (line,) = errors(out)
    assert code == 1 and "SORT-1" in line and "withdrawn" in line and "again" in line


def test_a_state_that_is_none_of_the_three_is_an_error(tmp_path, capsys):
    path = two(tmp_path)
    go(capsys, path, update=True)
    text = (tmp_path / "specs.toml").read_text(encoding="utf-8")
    (tmp_path / "specs.toml").write_text(text.replace('state = "draft"', 'state = "Agreed"', 1), encoding="utf-8")
    code, out = go(capsys, path)
    assert code == 1 and "state" in errors(out)[0]


def test_a_list_that_cannot_be_read_is_an_error_not_a_crash(tmp_path, capsys):
    path = two(tmp_path)
    (tmp_path / "specs.toml").write_bytes(b"[[[ not toml \xff")
    code, out = go(capsys, path)
    assert code == 1 and "cannot be read" in errors(out)[0]


def test_ids_missing_because_only_some_paths_were_given_are_no_error(tmp_path, capsys):
    a = write(tmp_path, "spec_a.py", ("A-1", "a", "assert True", ""))
    b = write(tmp_path, "spec_b.py", ("B-1", "b", "assert True", ""))
    go(capsys, tmp_path, update=True)
    code, out = go(capsys, a)
    assert code == 0 and not errors(out), "B-1 lives in a file that was not looked at"
    b.write_text(HEAD, encoding="utf-8")                                      # B-1 is gone, the file is there
    assert go(capsys, a)[0] == 0
    code, out = go(capsys, b)
    assert code == 1 and "B-1" in errors(out)[0]
    code, out = go(capsys, tmp_path)
    assert code == 1 and "B-1" in errors(out)[0]
    b.unlink()                                                                # the file is gone
    code, out = go(capsys, a)
    assert code == 1 and "B-1" in errors(out)[0]


def test_the_check_runs_before_the_specs_and_the_specs_still_run(tmp_path, capsys):
    path = two(tmp_path)
    (tmp_path / "specs.toml").write_text("", encoding="utf-8")
    code, out = go(capsys, path)
    assert code == 1 and len(errors(out)) == 2 and "SORT-1" in out and "tested only" in out


# ---------- --against ----------

def git_repo(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    shutil.rmtree(tmp_path / ".git")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, env=env, check=True, capture_output=True, text=True)
    git("init", "-q")
    return git


def test_against_reports_every_id_of_that_revision_that_is_not_in_the_present_list(tmp_path, capsys):
    git = git_repo(tmp_path)
    path = two(tmp_path)
    go(capsys, path, update=True)
    git("add", "specs.toml")
    git("-c", "commit.gpgsign=false", "commit", "-q", "-m", "list")
    text = (tmp_path / "specs.toml").read_text(encoding="utf-8")
    (tmp_path / "specs.toml").write_text(text[text.index("[SORT-2]"):], encoding="utf-8")     # SORT-1 removed by hand
    write(tmp_path, "spec_a.py", ("SORT-2", "is ordered", "assert n >= n", "#12"))
    code, out = go(capsys, path, against="HEAD")
    lines = [l for l in errors(out) if "HEAD" in l]
    assert code == 1 and len(lines) == 1 and "SORT-1" in lines[0] and "SORT-2" not in lines[0]
    code, out = go(capsys, path)
    assert code == 0 and not errors(out)                                      # without --against the present list is fine
    (tmp_path / "specs.toml").write_text(text, encoding="utf-8")
    write(tmp_path, "spec_a.py", ("SORT-1", "keeps the elements", "assert n == n", ""), ("SORT-2", "is ordered", "assert n >= n", "#12"))
    code, out = go(capsys, path, against="HEAD")
    assert code == 0 and not errors(out)


def test_against_a_revision_that_is_not_there_is_a_usage_error(tmp_path, capsys):
    git_repo(tmp_path)
    path = two(tmp_path)
    go(capsys, path, update=True)
    code = cli.run(ns(path, against="no-such-revision"))
    captured = capsys.readouterr()
    assert code == 2 and "no-such-revision" in captured.err


def test_against_without_a_git_repository_is_a_usage_error(tmp_path, capsys):
    path = two(tmp_path)
    go(capsys, path, update=True)
    code = cli.run(ns(path, against="HEAD"))
    assert code == 2 and "HEAD" in capsys.readouterr().err


# ---------- the text of a spec ----------

def test_the_text_keeps_other_decorators_and_drops_the_spec_decorator(tmp_path):
    from typedpython.spec import registry
    from typedpython.spec.collect import collect
    path = tmp_path / "spec_d.py"
    path.write_text(HEAD + textwrap.dedent('''
        def keep(f):
            return f

        @spec("s", id="D-1", why="one")
        @keep
        def d(n: int):
            assert n == n
    '''), encoding="utf-8")
    (one,) = collect([path])
    first = registry.text_of(one)
    path.write_text(path.read_text(encoding="utf-8").replace('why="one"', 'why="two"'), encoding="utf-8")
    (two_,) = collect([path])
    assert registry.text_of(two_) == first
    path.write_text(path.read_text(encoding="utf-8").replace("    @keep\n", "").replace("@keep\n", ""), encoding="utf-8")
    (three,) = collect([path])
    assert registry.text_of(three) != first
