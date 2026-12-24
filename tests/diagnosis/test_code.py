import os
from pathlib import Path

import pytest

from platnerz.diagnosis import code
from platnerz.diagnosis.code import CodeError, CodeReader

KEY = "-----BEGIN PRIVATE KEY-----\n" + "A" * 64 + "\n-----END PRIVATE KEY-----\n"


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "app"
    (folder / "shop").mkdir(parents=True)
    (folder / "shop" / "cart.py").write_text("one\n\nthree needle\n", encoding="utf-8")
    (folder / "main.py").write_text("needle = 1\n", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("needle outside\n", encoding="utf-8")
    return folder


def refused(call, *args):
    with pytest.raises(CodeError) as error:
        call(*args)
    return str(error.value)


def link(target: Path, place: Path):
    try:
        os.symlink(target, place, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("this system does not allow symbolic links")


def test_reads_numbered_lines(root):
    excerpt = CodeReader(root).read("shop/cart.py", 2, 3)
    assert (excerpt.path, excerpt.first_line, excerpt.lines, excerpt.total) == (
        "shop/cart.py", 2, ("", "three needle"), 3)


def test_one_file_has_one_name(root):
    reader = CodeReader(root)
    for name in ("./shop/cart.py", "shop//cart.py", "shop\\cart.py"):
        assert reader.read(name, 1, 1).path == "shop/cart.py"


@pytest.mark.parametrize("path", [
    "../outside.txt", "shop/../../outside.txt", "shop/../main.py", "..\\outside.txt", "..",
    "/etc/passwd", "\\\\server\\share\\x", "C:/Windows/win.ini", "C:outside.txt", "c:\\x",
])
def test_refuses_paths_out_of_the_root(root, path):
    assert refused(CodeReader(root).read, path, 1, 1) == "outside"


def test_refuses_the_absolute_path_even_of_an_inner_file(root):
    assert refused(CodeReader(root).read, str(root / "main.py"), 1, 1) == "outside"


@pytest.mark.parametrize("path", ["", ".", "shop", "missing.py", "main.py/x", "main.py.", "main.py ",
                                  "main.py::$DATA", "a\0b"])
def test_refuses_what_is_not_a_file(root, path):
    assert refused(CodeReader(root).read, path, 1, 1) in ("not_found", "not_a_file")


def test_refuses_symbolic_links_to_files_and_folders(root, tmp_path):
    link(tmp_path / "outside.txt", root / "file_link.txt")
    link(tmp_path, root / "folder_link")
    link(root / "main.py", root / "inner_link.py")
    reader = CodeReader(root)
    assert refused(reader.read, "file_link.txt", 1, 1) == "link"
    assert refused(reader.read, "folder_link/outside.txt", 1, 1) == "link"
    assert refused(reader.read, "inner_link.py", 1, 1) == "link"
    assert reader.list_files("*").paths == ("main.py", "shop/cart.py")
    assert {hit.path for hit in reader.search("needle", "*").hits} == {"main.py", "shop/cart.py"}


def test_refuses_junctions(root, monkeypatch):
    monkeypatch.setattr(code.os.path, "isjunction", lambda path: str(path).endswith("shop"))
    reader = CodeReader(root)
    assert refused(reader.read, "shop/cart.py", 1, 1) == "link"
    assert reader.list_files("*").paths == ("main.py",)


@pytest.mark.skipif(os.name != "nt", reason="junctions exist only on Windows")
def test_refuses_a_real_junction(root, tmp_path):
    import _winapi

    _winapi.CreateJunction(str(tmp_path), str(root / "junction"))
    reader = CodeReader(root)
    assert refused(reader.read, "junction/outside.txt", 1, 1) == "link"
    assert reader.list_files("*").paths == ("main.py", "shop/cart.py")


def test_refuses_a_file_replaced_by_a_link_after_the_check(root, tmp_path, monkeypatch):
    real_open = os.open

    def swap(path, flags, *args, **kwargs):
        os.unlink(path)
        link(tmp_path / "outside.txt", Path(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(code.os, "open", swap)
    assert refused(CodeReader(root).read, "main.py", 1, 1) in ("link", "unreadable")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_a_named_pipe_does_not_block(root):
    os.mkfifo(root / "pipe.py")
    assert refused(CodeReader(root).read, "pipe.py", 1, 1) == "not_a_file"


@pytest.mark.parametrize("path", [
    ".git/config", ".GIT/config", "sub/.git", ".env", ".env.local", ".ENV", "sub/.envrc", "prod.env",
    "server.key", "server.PEM", "cert.crt", "store.p12", "id_rsa", "id_ed25519.pub", ".ssh/config",
    ".npmrc", ".git-credentials", "credentials.json", "secrets.yaml",
])
def test_hides_secrets(root, path):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("needle\n", encoding="utf-8")
    reader = CodeReader(root)
    assert refused(reader.read, path, 1, 1) == "hidden"
    assert reader.list_files("*").paths == ("main.py", "shop/cart.py")
    assert path not in {hit.path for hit in reader.search("needle", "*").hits}


@pytest.mark.parametrize("text", [KEY, 'KEY = "' + KEY.replace("\n", "\\n") + '"\n'])
def test_hides_a_file_with_a_private_key_inside(root, text):
    (root / "notes.txt").write_text(text + "needle", encoding="utf-8")
    reader = CodeReader(root)
    assert refused(reader.read, "notes.txt", 1, 1) == "hidden"
    assert "notes.txt" not in {hit.path for hit in reader.search("needle", "*").hits}


def test_hides_large_and_binary_files(root):
    (root / "large.py").write_bytes(b"needle\n" * 150_000)
    (root / "exact.py").write_bytes(b"x" * code.MAX_FILE_BYTES)
    (root / "binary.py").write_bytes(b"needle\0")
    reader = CodeReader(root)
    assert refused(reader.read, "large.py", 1, 1) == "too_large"
    assert refused(reader.read, "binary.py", 1, 1) == "not_text"
    assert reader.read("exact.py", 1, 1).total == 1
    assert {hit.path for hit in reader.search("needle", "*").hits} == {"main.py", "shop/cart.py"}


def test_reads_at_most_400_lines(root):
    (root / "long.py").write_text("x\n" * 1000, encoding="utf-8")
    excerpt = CodeReader(root).read("long.py", 11, 1000)
    assert len(excerpt.lines) == 400 and excerpt.first_line == 11 and excerpt.total == 1000


def test_limits_long_lines_and_the_whole_read(root):
    (root / "wide.py").write_text(("y" * 2000 + "\n") * 300, encoding="utf-8")
    excerpt = CodeReader(root).read("wide.py", 1, 300)
    assert max(map(len, excerpt.lines)) < 600
    assert sum(map(len, excerpt.lines)) <= code.MAX_READ_CHARS


@pytest.mark.parametrize("first,last", [(0, 1), (-1, 2), (3, 2), (4, 9)])
def test_refuses_a_wrong_range(root, first, last):
    assert refused(CodeReader(root).read, "shop/cart.py", first, last) == "bad_range"


def test_hidden_characters_become_visible(root):
    (root / "odd.py").write_text("a\u202eb\u2028c\x0b2\tfake\n", encoding="utf-8")
    assert CodeReader(root).read("odd.py", 1, 9).lines == ("a\\u202eb\\u2028c\\u000b2\tfake",)


def test_search_is_literal_and_limited(root):
    (root / "many.py").write_text("a.c\nabc\n" * 200, encoding="utf-8")
    result = CodeReader(root).search("a.c", "many.py")
    assert len(result.hits) == 100 and result.more
    assert (result.hits[1].line, result.hits[1].text) == (3, "a.c")


@pytest.mark.parametrize("text", ["", "  ", "a\nb", "x" * 201])
def test_search_refuses_a_useless_text(root, text):
    assert refused(CodeReader(root).search, text, "*") == "bad_text"


def test_patterns(root):
    reader = CodeReader(root)
    assert reader.list_files("**/*.py").paths == ("main.py", "shop/cart.py")
    assert reader.list_files("shop/*").paths == ("shop/cart.py",)
    assert reader.list_files("../*").paths == ()
    assert refused(reader.list_files, "x" * 201) == "bad_pattern"


def test_the_list_is_limited(root):
    for number in range(code.MAX_LISTED + 5):
        (root / f"f{number}.txt").touch()
    result = CodeReader(root).list_files("*.txt")
    assert len(result.paths) == code.MAX_LISTED and result.more


def test_a_loose_path_means_every_file_that_fits(root):
    (root / "main").mkdir()
    (root / "main" / "cart.py").touch()
    reader = CodeReader(root)
    for path in ("shop/cart.py", "Shop/CART.py", "app/shop/cart.py", "../shop/cart.py"):
        assert reader.files_meant([path]) == {path: ["shop/cart.py"]}
    assert reader.files_meant(["cart.py", "shop/new.py", "", "sub/.env"]) == {
        "cart.py": ["main/cart.py", "shop/cart.py"], "shop/new.py": [], "": [], "sub/.env": None}


def test_a_cut_list_of_files_leaves_a_doubt(root, monkeypatch):
    monkeypatch.setattr(code, "MAX_ENTRIES", 1)
    assert CodeReader(root).files_meant(["shop/new.py"]) == {"shop/new.py": None}


def test_the_root_must_be_an_absolute_folder(root):
    for wrong in (Path("app"), root / "main.py", root / "missing"):
        with pytest.raises(CodeError):
            CodeReader(wrong)


def test_errors_do_not_repeat_the_path(root):
    assert "secret-name" not in refused(CodeReader(root).read, "secret-name.py", 1, 1)
