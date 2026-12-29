"""Integration tests for glean_backend.py.

These tests talk to the real glean CLI via subprocess, but against a
throwaway library+index pair at tmp paths, not the user's ~/Documents/glean.
Run with:  python -m pytest test_glean_backend.py -q

Requires pytest from the shared Pixi tools environment.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

import glean_backend as gb


GLEAN_REPO = Path.home() / "tools" / "glean"
FIXTURES = GLEAN_REPO / "tests" / "fixtures" / "library"


def test_default_glean_python_prefers_shared_pixi(tmp_path, monkeypatch):
    pixi_python = (
        tmp_path / "tools" / "bringup" / "python-env" / ".pixi" /
        "envs" / "tools" / "bin" / "python"
    )
    pixi_python.parent.mkdir(parents=True)
    pixi_python.touch()
    pixi_python.chmod(0o755)
    monkeypatch.setattr(gb.Path, "home", lambda: tmp_path)

    assert gb._default_glean_python() == str(pixi_python)


def test_default_glean_python_fails_loudly_without_shared_pixi(tmp_path, monkeypatch):
    monkeypatch.setattr(gb.Path, "home", lambda: tmp_path)

    with pytest.raises(RuntimeError, match="shared Pixi tools interpreter"):
        gb._default_glean_python()


def test_default_glean_runner_requires_signed_app_executable(tmp_path, monkeypatch):
    runner = (
        tmp_path / "Applications" / "ToolsPythonRunner.app" /
        "Contents" / "MacOS" / "ToolsPythonRunner"
    )
    runner.parent.mkdir(parents=True)
    runner.touch()
    runner.chmod(0o755)
    monkeypatch.setattr(gb.Path, "home", lambda: tmp_path)

    assert gb._default_glean_runner() == str(runner)


def test_glean_cli_uses_signed_runner_bridge():
    assert gb._CLI == [gb.GLEAN_RUNNER, "glean-cli"]


def test_glean_subprocess_env_does_not_graft_site_packages():
    env = gb.glean_subprocess_env({"PYTHONPATH": "/existing"})

    assert env == {"PYTHONPATH": "/existing"}


@pytest.fixture
def tmp_library(tmp_path, monkeypatch):
    """Build a fresh library from glean's fixture YAMLs + a populated SQLite index."""
    if not FIXTURES.is_dir():
        pytest.skip(f"glean fixtures not present at {FIXTURES}")
    lib_root = tmp_path / "lib"
    shutil.copytree(FIXTURES, lib_root)
    idx_path = tmp_path / "index.sqlite"
    monkeypatch.setenv("GLEAN_LIBRARY", str(lib_root))
    monkeypatch.setenv("GLEAN_INDEX", str(idx_path))
    monkeypatch.setattr(gb, "GLEAN_LIBRARY", lib_root)
    monkeypatch.setattr(gb, "GLEAN_INDEX", idx_path)
    # Build the index.
    subprocess.run(gb._CLI + ["reindex", "--force"], check=True, env=os.environ.copy())
    return lib_root


def test_get_doi(tmp_library):
    assert gb.glean_get_doi("Miyawaki2024Attention") == "10.1175/JCLI-D-23-0456.1"
    assert gb.glean_get_doi("NoSuchKey") == ""


def test_get_title(tmp_library):
    assert gb.glean_get_title("Thuburn1997Gcm") == ""  # no such fixture; sanity for missing
    assert gb.glean_get_title("Miyawaki2024Attention") == "Attention and convection"


def test_get_full_metadata(tmp_library):
    m = gb.glean_get_full_metadata("Miyawaki2024Attention")
    assert m["doi"] == "10.1175/JCLI-D-23-0456.1"
    assert m["journal"] == "Journal of Climate"
    assert m["keywords"] == ["attention", "convection", "transformers"]


def test_get_pages_and_url(tmp_library):
    assert gb.glean_get_pages("Miyawaki2024Attention") == "1234-1245"


def test_get_minimal_bulk(tmp_library):
    rows = gb.glean_get_minimal_bulk([
        "Miyawaki2024Attention", "Arakawa1974Schubert", "NoSuchKey",
    ])
    by_id = {r["id"]: r for r in rows}
    assert set(by_id) == {"Miyawaki2024Attention", "Arakawa1974Schubert"}
    assert by_id["Arakawa1974Schubert"]["year"] == 1974
    assert "Arakawa" in by_id["Arakawa1974Schubert"]["authors"]


def test_all_dois(tmp_library):
    dois = set(gb.glean_all_dois())
    assert "10.1175/JCLI-D-23-0456.1" in dois
    assert "10.48550/arXiv.2301.04567" in dois


def test_find_by_title_and_doi(tmp_library):
    assert gb.glean_find_by_title_and_doi(
        "Attention and convection", "10.1175/JCLI-D-23-0456.1"
    ) == "Miyawaki2024Attention"
    assert gb.glean_find_by_title_and_doi("irrelevant", "10.9999/none") is None


def test_find_by_title_only(tmp_library):
    hits = gb.glean_find_by_title_only("attention convection")
    assert "Miyawaki2024Attention" in hits


def test_search_by_authors(tmp_library):
    hits = set(gb.glean_search_by_authors({"Miyawaki"}))
    assert "Miyawaki2024Attention" in hits
    assert "Miyawaki2023Transformer" in hits


def test_search_by_authors_excludes(tmp_library):
    hits = set(gb.glean_search_by_authors({"Miyawaki"},
                                          exclude_id="Miyawaki2024Attention"))
    assert "Miyawaki2024Attention" not in hits
    assert "Miyawaki2023Transformer" in hits


def test_set_doi(tmp_library):
    assert gb.glean_set_doi("Vallis2019AOFD", "10.1017/CBO9780511790447")
    assert gb.glean_get_doi("Vallis2019AOFD") == "10.1017/CBO9780511790447"


def test_clear_fields(tmp_library):
    # Miyawaki2024Attention has an abstract and pages. Clear both.
    assert gb.glean_clear_fields("Miyawaki2024Attention",
                                  clear_abstract=True, clear_pages=True)
    m = gb.glean_get_full_metadata("Miyawaki2024Attention")
    assert m.get("abstract") is None
    assert m.get("pages") is None


def test_overwrite_metadata(tmp_library):
    ok = gb.glean_overwrite_metadata(
        "Arakawa1974Schubert",
        src={"journal": "J. Atmos. Sci.", "pages": "674-701"},
    )
    assert ok
    m = gb.glean_get_full_metadata("Arakawa1974Schubert")
    assert m["journal"] == "J. Atmos. Sci."
    assert m["pages"] == "674-701"


def test_set_attachment(tmp_library, tmp_path):
    src = tmp_path / "thing.pdf"
    src.write_bytes(b"%PDF-1.4\nfake\n")
    assert gb.glean_set_attachment("Arakawa1974Schubert", str(src), kind="main")
    m = gb.glean_get_full_metadata("Arakawa1974Schubert")
    mains = [a for a in m["attachments"] if a["kind"] == "main"]
    assert len(mains) == 1
    assert (tmp_library / mains[0]["path"]).exists()


def test_delete(tmp_library):
    assert gb.glean_delete("Miyawaki2023Transformer")
    assert gb.glean_get_title("Miyawaki2023Transformer") == ""


def test_quick_add_duplicate_returns_existing(tmp_library, monkeypatch):
    # Monkey-patch paper_intake's crossref resolver via glean's env.
    # The fixture already has Miyawaki2024Attention with doi 10.1175/JCLI-D-23-0456.1;
    # calling quick_add for that DOI should return (citekey, was_added=False).
    # We still need paper_intake's resolver to normalize the DOI — mocking that
    # requires patching the glean CLI's paper_intake import. Simplest: call with
    # an already-normalized DOI; normalize_identifier is idempotent for bare DOIs.
    citekey, was_added = gb.glean_quick_add("10.1175/JCLI-D-23-0456.1")
    assert citekey == "Miyawaki2024Attention"
    assert was_added is False


def test_quick_add_bounds_pdf_fetch(monkeypatch):
    monkeypatch.delenv("PAPER_INTAKE_PDF_TIMEOUT_MS", raising=False)
    monkeypatch.delenv("PAPER_INTAKE_PDF_LANDING_WAIT_MS", raising=False)
    calls = []

    def fake_run(*args, timeout, env=None):
        calls.append((args, timeout, env))
        return 0, "Smith2026Paper", ""

    monkeypatch.setattr(gb, "_run", fake_run)

    citekey, was_added = gb.glean_quick_add("10.1234/x")

    assert (citekey, was_added) == ("Smith2026Paper", True)
    assert len(calls) == 1
    args, timeout, env = calls[0]
    assert args == ("add", "--quiet", "10.1234/x")
    assert timeout == 180.0
    # The best-effort PDF fetch must stay inside the add budget so a slow
    # candidate can't get the subprocess killed after the record is saved.
    assert env["PAPER_INTAKE_PDF_TIMEOUT_MS"] == "20000"
    assert env["PAPER_INTAKE_PDF_LANDING_WAIT_MS"] == "1000"


def test_quick_add_surfaces_cli_failure(monkeypatch):
    monkeypatch.setattr(
        gb, "_run",
        lambda *args, **kwargs: (
            1, "", "ModuleNotFoundError: No module named 'glean'"),
    )

    with pytest.raises(RuntimeError, match="ModuleNotFoundError"):
        gb.glean_quick_add("10.1234/x")


def test_quick_add_rejects_empty_success_output(monkeypatch):
    monkeypatch.setattr(gb, "_run", lambda *args, **kwargs: (0, "", ""))

    with pytest.raises(RuntimeError, match="without returning a citekey"):
        gb.glean_quick_add("10.1234/x")


def test_add_env_bounds_pdf_fetch(monkeypatch):
    monkeypatch.delenv("PAPER_INTAKE_PDF_TIMEOUT_MS", raising=False)
    monkeypatch.delenv("PAPER_INTAKE_PDF_LANDING_WAIT_MS", raising=False)

    env = gb._add_env()

    assert env["PAPER_INTAKE_PDF_TIMEOUT_MS"] == "20000"
    assert env["PAPER_INTAKE_PDF_LANDING_WAIT_MS"] == "1000"


def test_add_env_preserves_operator_overrides(monkeypatch):
    monkeypatch.setenv("PAPER_INTAKE_PDF_TIMEOUT_MS", "45000")
    monkeypatch.setenv("PAPER_INTAKE_PDF_LANDING_WAIT_MS", "2500")

    env = gb._add_env()

    assert env["PAPER_INTAKE_PDF_TIMEOUT_MS"] == "45000"
    assert env["PAPER_INTAKE_PDF_LANDING_WAIT_MS"] == "2500"


def test_split_review_authors_full_names():
    authors = gb._split_review_authors(
        "Hunter Y. Brown, Daniel T. McCoy, Susannah M. Burrows"
    )
    assert authors == [
        {"family": "Brown", "given": "Hunter Y."},
        {"family": "McCoy", "given": "Daniel T."},
        {"family": "Burrows", "given": "Susannah M."},
    ]


def test_split_review_authors_family_given_pairs():
    authors = gb._split_review_authors("Huo, Fei, Li, Yanping, Li, Zhenhua")
    assert authors == [
        {"family": "Huo", "given": "Fei"},
        {"family": "Li", "given": "Yanping"},
        {"family": "Li", "given": "Zhenhua"},
    ]


def test_manual_add_creates_record_from_review_metadata(tmp_library):
    citekey, was_added = gb.glean_manual_add(
        "10.1029/2025GL121443",
        title=("Sensitivity of Anthropogenic Cloud Droplet Number Change to "
               "Preindustrial Emission Inventories and Physics Parameterizations"),
        authors_line="Hunter Y. Brown, Daniel T. McCoy, Susannah M. Burrows",
        year=2026,
        journal="Geophysical Research Letters",
        url="https://agupubs.onlinelibrary.wiley.com/doi/10.1029/2025GL121443",
    )
    assert citekey == "Brown2026Sensitivity"
    assert was_added is True

    meta = gb.glean_get_full_metadata(citekey)
    assert meta["doi"] == "10.1029/2025GL121443"
    assert meta["journal"] == "Geophysical Research Letters"
    assert meta["authors"][0] == {"family": "Brown", "given": "Hunter Y."}
    assert "source: review_queue" in (
        tmp_library / "records" / f"{citekey}.yaml"
    ).read_text()

    citekey2, was_added2 = gb.glean_manual_add(
        "10.1029/2025GL121443",
        title=meta["title"],
        authors_line="Hunter Y. Brown",
        year=2026,
    )
    assert citekey2 == citekey
    assert was_added2 is False
