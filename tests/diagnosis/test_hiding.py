"""What the owner hides, and shows, on top of the names of secrets."""

import pytest

from kazimiesh.diagnosis.code import CodeError, CodeReader, Hiding

HIDING = Hiding(hidden=("docs", "customers/*"), shown=("shop/credentials.py",))


@pytest.fixture
def reader(tmp_path):
    for name in ("docs/notes.md", "docs/deep/more.md", "customers/one/terms.txt", "shop/cart.py", "shop/docs/a.py",
                 "shop/credentials.py", "shop/credentials.json", "lib/credentials.py", "shop/.env"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("marker = 1\n")
    return CodeReader(tmp_path, HIDING)


def test_lists_and_searches_leave_out_what_is_hidden(reader):
    seen = ("shop/cart.py", "shop/credentials.py", "shop/docs/a.py")
    assert reader.list_files("*").paths == seen
    assert tuple(hit.path for hit in reader.search("marker", "*").hits) == seen


@pytest.mark.parametrize("path", [
    "docs/notes.md", "DOCS/notes.md", "docs", "docs/deep/more.md", "./docs//notes.md", "customers/one/terms.txt",
    "shop/credentials.json", "lib/credentials.py", "shop/.env",
])
def test_a_hidden_file_cannot_be_read_by_name(reader, path):
    with pytest.raises(CodeError, match="hidden"):
        reader.read(path, 1, 10)


def test_a_shown_file_is_read_unless_it_holds_a_key(reader, tmp_path):
    assert reader.read("shop/credentials.py", 1, 10).lines == ("marker = 1",)
    key = "-----BEGIN PRIVATE KEY-----\n" + "aB3" * 22 + "\n-----END PRIVATE KEY-----\n"
    (tmp_path / "shop" / "credentials.py").write_text(key)
    with pytest.raises(CodeError, match="hidden"):
        reader.read("shop/credentials.py", 1, 10)


def test_a_planned_change_of_a_hidden_file_is_known_as_such(reader):
    assert reader.place("docs/notes.md") == "hidden"
    assert reader.index().meant("docs/notes.md") is None


def test_a_shown_file_opens_the_folder_above_it_and_nothing_else():
    hiding = Hiding(shown=("credentials/reader.py",))
    assert not hiding.hides(["credentials"]) and not hiding.hides(["credentials", "reader.py"])
    assert hiding.hides(["credentials", "other.py"]) and hiding.hides(["lib", "credentials"])


def test_what_the_owner_hides_wins():
    assert Hiding(hidden=("shop",), shown=("shop/credentials.py",)).hides(["shop", "credentials.py"])


def test_brackets_are_part_of_a_name_and_two_stars_may_mean_no_folder():
    hiding = Hiding(hidden=("app/[slug]/data", "**/customers"))
    assert hiding.hides(["app", "[slug]", "data", "a.py"]) and not hiding.hides(["app", "s", "data"])
    assert hiding.hides(["customers", "a.txt"]) and hiding.hides(["x", "customers"]) and not hiding.hides(["x"])


def test_only_visible_paths_are_seen(tmp_path):
    for name in ("app/code/a.php", "app/notes/b.txt", "app/.env", "apps/c.php", "docs/d.md", "e.php", "lib/own/f.php", "lib/g.php"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("needle\n", encoding="utf-8")
    reader = CodeReader(tmp_path, Hiding(hidden=("app/notes",), visible=("app", "lib/own")))
    seen = ("app/code/a.php", "lib/own/f.php")
    assert reader.list_files("*").paths == seen
    assert tuple(hit.path for hit in reader.search("needle", "*").hits) == seen
    for name in ("app/notes/b.txt", "app/.env", "apps/c.php", "docs/d.md", "e.php", "lib/g.php", "docs/new.md", "lib/new.php"):
        with pytest.raises(CodeError, match="hidden"):
            reader.read(name, 1, 1)
        assert reader.place(name) == "hidden"
    assert reader.place("app/code/new.php") == "new"
    assert reader.files_meant(["docs/d.md"]) == {"docs/d.md": None}
    assert reader.files_meant(["code/a.php"])  # written loosely


def test_a_file_with_the_name_of_a_folder_on_the_way_is_not_seen(tmp_path):
    (tmp_path / "lib").write_text("needle", encoding="utf-8")
    (tmp_path / "app").mkdir()
    reader = CodeReader(tmp_path, Hiding(visible=("app", "lib/own", "new.php")))
    assert reader.list_files("*").paths == () and reader.search("needle", "*").hits == ()
    with pytest.raises(CodeError, match="hidden"):
        reader.read("lib", 1, 1)
    assert reader.place("new.php") == "new" and reader.place("other.php") == "hidden"


def test_the_name_of_a_visible_path_is_exact():
    hiding = Hiding(visible=("app",))
    assert hiding.hides(["App", "a.php"]) and not hiding.hides(["app", "a.php"])
    assert hiding.hides([]) and not hiding.hides([], folder=True)


def test_a_loose_name_means_what_is_visible(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "Cart.php").write_text("x", encoding="utf-8")
    meant = CodeReader(tmp_path, Hiding(visible=("app",))).files_meant(
        ["cart.php", "Cart", "and/or", "json.dumps/x", "app/New.php", "docs/d.md"])
    assert meant == {"cart.php": ["app/Cart.php"], "Cart": ["app/Cart.php"], "and/or": [], "json.dumps/x": [],
                     "app/New.php": [], "docs/d.md": None}
