import os
from pathlib import Path

import pytest

from kazimiesh.diagnosis import code
from kazimiesh.diagnosis.code import CodeError, CodeReader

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


@pytest.mark.skipif(os.name != "nt", reason="junctions exist only on Windows")
def test_refuses_a_real_junction(root, tmp_path):
    import _winapi

    _winapi.CreateJunction(str(tmp_path), str(root / "junction"))
    reader = CodeReader(root)
    assert refused(reader.read, "junction/outside.txt", 1, 1) == "link"
    assert reader.list_files("*").paths == ("main.py", "shop/cart.py")


def replace_by_link(place: Path, target: Path):
    """Swap a file or folder for a link, or on Windows a folder for a junction."""
    place.rename(place.with_name("old"))
    if os.name == "nt" and target.is_dir():
        import _winapi

        _winapi.CreateJunction(str(target), str(place))
    else:
        link(target, place)


@pytest.mark.parametrize("swapped", ["shop/cart.py", "shop"])
def test_a_link_put_in_place_after_the_check_is_not_followed(root, tmp_path, monkeypatch, swapped):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "cart.py").write_text("OUTSIDE\n", encoding="utf-8")
    real = code._read_bytes

    def late(*args):
        monkeypatch.setattr(code, "_read_bytes", real)
        replace_by_link(root / swapped, outside / "cart.py" if swapped.endswith(".py") else outside)
        return real(*args)

    monkeypatch.setattr(code, "_read_bytes", late)
    assert refused(CodeReader(root).read, "shop/cart.py", 1, 1) in ("link", "unreadable")


def test_a_folder_swapped_for_a_link_is_not_listed(root, tmp_path, monkeypatch):
    real = code._list_folder

    def late(start, parts):
        if parts == ["shop"]:
            replace_by_link(root / "shop", tmp_path)
        return real(start, parts)

    monkeypatch.setattr(code, "_list_folder", late)
    assert "shop/outside.txt" not in CodeReader(root).list_files("*").paths


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_a_named_pipe_does_not_block(root):
    os.mkfifo(root / "pipe.py")
    assert refused(CodeReader(root).read, "pipe.py", 1, 1) == "not_a_file"


@pytest.mark.parametrize("path", [
    ".git/config", ".GIT/config", "sub/.git", ".env", ".env.local", ".ENV", "sub/.envrc", "prod.env",
    "server.key", "server.PEM", "cert.crt", "store.p12", "id_rsa", "id_ed25519.pub", ".ssh/config",
    ".npmrc", ".git-credentials", "credentials.json", "secrets.yaml",
    "prod.env.local", "app.env.production",
])
def test_hides_secrets(root, path):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("needle\n", encoding="utf-8")
    reader = CodeReader(root)
    assert refused(reader.read, path, 1, 1) == "hidden"
    assert reader.list_files("*").paths == ("main.py", "shop/cart.py")
    assert path not in {hit.path for hit in reader.search("needle", "*").hits}


BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"


@pytest.mark.parametrize("text", [
    KEY.replace("A" * 64, BODY),
    'KEY = "' + KEY.replace("A" * 64, BODY).replace("\n", "\\n") + '"\n',
    f"key: |\n{' ' * 40}-----BEGIN PRIVATE KEY-----\n{' ' * 40}{BODY}\n",
    f'K = (\n    "-----BEGIN RSA PRIVATE KEY-----\\n"\n    "{BODY[:26]}"\n    "{BODY[26:]}\\n"\n)\n',
    f"K = '-----BEGIN EC PRIVATE KEY-----\\n' +\n  '{BODY}'\n",
    f"-----BEGIN PGP PRIVATE KEY BLOCK-----\nVersion: GnuPG v2\n\n{BODY}\n",
    f"-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,AB01\n\n{BODY}\n",
    f'"-----BEGIN RSA PRIVATE KEY-----\\nProc-Type: 4,ENCRYPTED\\nDEK-Info: AES-128-CBC,AB\\n\\n{BODY}"',
])
def test_hides_a_file_with_a_private_key_inside(root, text):
    (root / "notes.txt").write_text(text + "needle", encoding="utf-8")
    reader = CodeReader(root)
    assert refused(reader.read, "notes.txt", 1, 1) == "hidden"
    assert "notes.txt" not in {hit.path for hit in reader.search("needle", "*").hits}


def test_code_that_only_mentions_a_key_is_shown(root):
    (root / "pem.py").write_text(
        'HEAD = "-----BEGIN PRIVATE KEY-----"\nif not text.startswith(HEAD): raise ValueError("no key in file 1")\n',
        encoding="utf-8")
    assert CodeReader(root).read("pem.py", 1, 2).total == 2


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


def test_a_loose_path_may_be_a_folder_or_a_pattern(root):
    (root / "shop" / "billing").mkdir()
    (root / "shop" / "billing" / "core.py").touch()
    billing = ["shop/billing/core.py"]
    shop = ["shop/billing/core.py", "shop/cart.py"]
    for path, files in {
        "shop": shop, "shop/": shop, "app/shop": shop, "billing": billing, "shop/billing/*.py": billing,
        "billing/*": billing, "shop/cart.py:3": shop[1:], " `shop/cart.py:3:7` ": shop[1:], "*.none": [],
    }.items():
        assert CodeReader(root).files_meant([path]) == {path: files}, path


def test_the_place_of_a_change(root):
    reader = CodeReader(root)
    for path, place in {"shop/cart.py": "file", "shop/new.py": "new", "new.py": "new", ".env": "hidden"}.items():
        assert reader.place(path) == place
    for path in ("shop", "none/new.py", "shop/*.py", "Shop/new.py", "shop/Cart.py", "shop/\u0430uth.py", "shop/a b.py",
                 "shop/new.py.", "../x.py", "/x.py", "C:x.py", "main.py/x.py", "", "shop/.env*"):
        refused(reader.place, path)


def test_a_search_lists_each_folder_once(root, monkeypatch):
    for number in range(50):
        (root / "shop" / f"f{number}.py").touch()
    listed = []
    real = code._list_folder
    monkeypatch.setattr(code, "_list_folder", lambda *args: listed.append(1) or real(*args))
    monkeypatch.setattr(code.os, "listdir", lambda *args: listed.append(1) or [])
    assert len(CodeReader(root).search("needle", "*").hits) == 2
    assert len(listed) == 2


def test_a_search_stops_after_its_time(root, monkeypatch):
    ticks = iter(range(0, 1000, 4))
    monkeypatch.setattr(code.time, "monotonic", lambda: next(ticks))
    result = CodeReader(root).search("needle", "*")
    assert result.more and len(result.hits) < 2


def test_a_cut_list_of_files_leaves_a_doubt(root, monkeypatch):
    monkeypatch.setattr(code, "MAX_ENTRIES", 1)
    assert CodeReader(root).files_meant(["shop/new.py"]) == {"shop/new.py": None}


def test_the_root_must_be_an_absolute_folder(root):
    for wrong in (Path("app"), root / "main.py", root / "missing"):
        with pytest.raises(CodeError):
            CodeReader(wrong)


def test_errors_do_not_repeat_the_path(root):
    assert "secret-name" not in refused(CodeReader(root).read, "secret-name.py", 1, 1)
