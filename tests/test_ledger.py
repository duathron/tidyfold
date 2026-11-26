from tidyfold import config, ledger


def _tree(tmp_path):
    d = tmp_path / "pkg"
    (d / "sub").mkdir(parents=True)
    (d / "a.py").write_text("a = 1\n")
    (d / "sub" / "b.py").write_text("b = 2\n")
    return d


def test_code_hash_stable_and_content(tmp_path):
    d = _tree(tmp_path)
    h = ledger.code_hash(d)
    assert h == ledger.code_hash(d)
    (d / "a.py").write_text("a = 2\n")
    assert ledger.code_hash(d) != h


def test_code_hash_rename(tmp_path):
    d = _tree(tmp_path)
    h = ledger.code_hash(d)
    (d / "a.py").rename(d / "c.py")
    assert ledger.code_hash(d) != h


def test_code_hash_ignores_pycache_and_non_py(tmp_path):
    d = _tree(tmp_path)
    h = ledger.code_hash(d)
    (d / "__pycache__").mkdir()
    (d / "__pycache__" / "x.py").write_text("zzz")
    (d / "notes.txt").write_text("zzz")
    assert ledger.code_hash(d) == h


def test_code_hash_default_is_hex64():
    h = ledger.code_hash()
    assert len(h) == 64 and int(h, 16) >= 0


def test_binding():
    e = config.effective(None, {})
    assert ledger.binding(e, "s", "c") == ledger.binding(e, "s", "c")
    assert ledger.binding(e, "s", "c") != ledger.binding(e, "t", "c")
    assert ledger.binding(e, "s", "a") != ledger.binding(e, "s", "b")
    e3 = config.effective(None, {"max_depth": 3})
    assert ledger.binding(e3, "s", "c") != ledger.binding(e, "s", "c")
