"""The ratchet tolerates recorded debt and fails on any (file, rule) increase."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import lint_ratchet  # noqa: E402


def _inv(path, rule, n):
    return [{"path": path, "line": i + 1, "col": 1, "rule": rule, "message": "m"} for i in range(n)]


def _ruff(path, code, n):
    return [{"filename": path, "code": code, "message": "m", "location": {"row": i + 1, "column": 1}} for i in range(n)]


def _run(tmp_path, monkeypatch, ruff, inv, *extra):
    monkeypatch.setattr(lint_ratchet, "BASELINE", tmp_path / "baseline.json")
    r, i = tmp_path / "r.json", tmp_path / "i.json"
    r.write_text(json.dumps(ruff))
    i.write_text(json.dumps(inv))
    return lint_ratchet.main(["--ruff-json", str(r), "--invariants-json", str(i), *extra])


def test_existing_debt_tolerated_new_debt_blocked(tmp_path, monkeypatch, capsys):
    assert _run(tmp_path, monkeypatch, _ruff("app/a.py", "B904", 2), _inv("app/b.py", "TOKEN-VIA-GETTER", 3), "--update") == 0
    # same debt: passes
    assert _run(tmp_path, monkeypatch, _ruff("app/a.py", "B904", 2), _inv("app/b.py", "TOKEN-VIA-GETTER", 3)) == 0
    # less debt: passes and suggests tightening
    assert _run(tmp_path, monkeypatch, _ruff("app/a.py", "B904", 1), _inv("app/b.py", "TOKEN-VIA-GETTER", 3)) == 0
    assert "tighten" in capsys.readouterr().out
    # one more of an existing (file, rule): fails
    assert _run(tmp_path, monkeypatch, _ruff("app/a.py", "B904", 2), _inv("app/b.py", "TOKEN-VIA-GETTER", 4)) == 1
    # debt moved to a new file: fails even though the total is unchanged
    assert _run(tmp_path, monkeypatch, _ruff("app/a.py", "B904", 2),
                _inv("app/b.py", "TOKEN-VIA-GETTER", 2) + _inv("app/c.py", "TOKEN-VIA-GETTER", 1)) == 1
    out = capsys.readouterr().out
    assert "NEW DEBT app/c.py TOKEN-VIA-GETTER: 0 -> 1" in out
    assert "app/c.py:1:1 TOKEN-VIA-GETTER" in out
