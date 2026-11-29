"""scripts/check_names.py: no known real names in tracked files, and the guard itself works."""

from __future__ import annotations

import codecs
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_names.py"
SALT = "test-salt"


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    full = {k: v for k, v in os.environ.items() if k != "NAME_DENYLIST"} | (env or {})
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=full
    )


def _repo(
    tmp_path: Path, files: dict[str, str], denied: list[str], allow: list[str] | None = None
) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    hashes = [hashlib.sha256(f"{SALT}:{n}".encode()).hexdigest() for n in denied]
    deny = tmp_path / "deny.json"
    allowed = [hashlib.sha256(f"{SALT}:{t.lower()}".encode()).hexdigest() for t in allow or []]
    deny.write_text(json.dumps({"salt": SALT, "sha256": hashes, "allow": allowed}))
    return repo, deny


def test_repo_has_no_denied_names() -> None:
    r = _run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "names: ok" in r.stdout


def test_planted_name_fails_and_is_masked(tmp_path: Path) -> None:
    repo, deny = _repo(
        tmp_path,
        {
            "tests/test_x.py": 'OWNER = "alice"\nAPPROVER = "Zorblax"  # planted\n',
            "ok.md": "nothing here\n",
        },
        ["zorblax"],
    )
    r = _run("--root", str(repo), "--denylist", str(deny))
    assert r.returncode == 1
    assert "tests/test_x.py:2: denied name z******" in r.stdout
    assert "zorblax" not in (r.stdout + r.stderr).lower()  # never printed in full


def test_matches_whole_tokens_and_camel_case_parts(tmp_path: Path) -> None:
    repo, deny = _repo(
        tmp_path,
        {
            "a.py": "zorblaxes = zorblax2x = 1\n",  # longer runs: not the name
            "b.py": "ZORBLAX_ID = zorblaxId = 1\n",  # constant and camelCase parts
        },
        ["zorblax"],
    )
    r = _run("--root", str(repo), "--denylist", str(deny))
    assert r.returncode == 1
    assert [ln for ln in r.stdout.splitlines() if "denied" in ln] == [
        "a.py:1: denied name z******",  # zorblax2x splits at the digit
        "b.py:1: denied name z******",
    ]


def test_env_names_and_skipped_files(tmp_path: Path) -> None:
    repo, deny = _repo(
        tmp_path,
        {"a.txt": "hello quux\n", "uv.lock": "quux\n", "bin.dat": "quux\0\n"},
        [],
    )
    clean = _run("--root", str(repo), "--denylist", str(deny))
    assert clean.returncode == 0
    assert "NAME_DENYLIST is not set" in clean.stdout
    r = _run("--root", str(repo), "--denylist", str(deny), env={"NAME_DENYLIST": "foo, Quux"})
    assert r.returncode == 1
    assert [ln for ln in r.stdout.splitlines() if "denied" in ln] == ["a.txt:1: denied name q***"]


def test_hash_prints_the_line_to_add(tmp_path: Path) -> None:
    _, deny = _repo(tmp_path, {"a.txt": "x\n"}, [])
    r = _run("--denylist", str(deny), "--hash", "Zorblax")
    assert r.stdout.strip() == hashlib.sha256(f"{SALT}:zorblax".encode()).hexdigest()


def test_allowed_token_is_skipped_and_the_rest_of_the_line_still_checked(tmp_path: Path) -> None:
    url = "https://example.com/zorblax/tool"
    repo, deny = _repo(
        tmp_path,
        {
            "README.md": f"git clone {url} && cd tool\nsee <{url}>.\n",
            "a.md": f"{url} by Zorblax\n",  # allowed URL, but the name after it is not
            "b.md": "https://example.com/zorblax/other\n",  # a different token: denied
            "c.md": f"{url} and {url}-fork\n",  # contains the allowed token, but isn't it
        },
        ["zorblax"],
        allow=[url],
    )
    r = _run("--root", str(repo), "--denylist", str(deny))
    assert r.returncode == 1
    assert [ln for ln in r.stdout.splitlines() if "denied" in ln] == [
        "a.md:1: denied name z******",
        "b.md:1: denied name z******",
        "c.md:1: denied name z******",
    ]


def _real() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_names", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_readme_clone_url_is_the_allowed_exception() -> None:
    cn = _real()
    deny = cn.Denylist.load(cn.DENYLIST, None)
    line = next(ln for ln in (ROOT / "README.md").read_text().splitlines() if "git clone" in ln)
    raw = {t.lower() for t in cn.tokens(line)}
    assert any(deny.denied(t) for t in raw)  # the owner's handle is denied on its own...
    kept = {t.lower() for t in cn.tokens(deny.strip_allowed(line))}
    assert not any(deny.denied(t) for t in kept)  # ...and allowed only inside the clone URL


# The deployment names the guard keeps out, ROT13'd so this file stays clean on a plain grep.
DEPLOYMENT = ["pbev", "qbev", "qbevncc", "iblntre", "zlpryvhz", "wri", "whfgvaur"]


def test_each_deployment_name_is_denied(tmp_path: Path) -> None:
    names = [codecs.decode(n, "rot13") for n in DEPLOYMENT]
    lines = [
        f"instance: {names[0]}",
        f"company {names[1].upper()} ships",
        f"https://linear.app/{names[2]}/issue/PER-1",
        f"{names[3]}-ios",
        f"~/{names[4]}",
        f"trade-{names[5]}",
        f"github.com/{names[6]}16/x",
    ]
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.md").write_text("\n".join(lines) + "\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    r = _run("--root", str(repo))  # the real denylist
    assert r.returncode == 1
    hits = [ln.split(": denied")[0] for ln in r.stdout.splitlines() if "denied" in ln]
    assert hits == [f"a.md:{n}" for n in range(1, len(lines) + 1)]
