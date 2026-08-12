from __future__ import annotations

import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_python_browser_dependencies_are_reproducibly_pinned() -> None:
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = project["project"]["dependencies"]

    for dependency in ("camoufox==0.4.11", "playwright==1.59.0"):
        assert dependency in requirements
        assert dependency in dependencies


def test_docker_image_pins_and_verifies_complete_camoufox_archives() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    expected_assets = {
        "camoufox-135.0.1-beta.24-lin.x86_64.zip": (
            "61e1ec455e021720af38a5cc5ff7566121363cb5b82b72f24e381ba2676a4888"
        ),
        "camoufox-135.0.1-beta.24-lin.arm64.zip": (
            "11c4ef8277e7eca4ebbf1970048b76734ff87d5cb7e180336dd0cbe33bf93e41"
        ),
    }
    for asset, digest in expected_assets.items():
        assert asset in dockerfile
        assert digest in dockerfile

    assert "sha256sum --check --strict" in dockerfile
    assert "--max-time 900 --retry-max-time 1200" in dockerfile
    assert "grep -Fqx 'Version=135.0.1-beta.24'" in dockerfile
    assert "Mozilla Firefox 135.0.1-beta.24" in dockerfile
    assert "python3 -m camoufox fetch" not in dockerfile
    assert 'camoufox_cache="/home/aistudio/.cache/camoufox"' in dockerfile


def test_entrypoint_selects_only_the_configured_browser_installer() -> None:
    entrypoint = (ROOT / "docker-entrypoint.sh").read_text(encoding="utf-8")

    camoufox_branch = entrypoint.index('if [ "$browser_engine" = "camoufox" ]')
    chromium_branch = entrypoint.index("else", camoufox_branch)
    branch_end = entrypoint.index("\nfi", chromium_branch)

    assert "camoufox.pkgman import launch_path" in entrypoint[camoufox_branch:chromium_branch]
    assert "cloakbrowser install" not in entrypoint[camoufox_branch:chromium_branch]
    assert "cloakbrowser install" in entrypoint[chromium_branch:branch_end]
    assert "exec setpriv --no-new-privs gosu aistudio tini" in entrypoint
