"""The image's R layer must not be able to fail silently again.

What happened: the Dockerfile installed R packages with `Rscript -e 'install.packages(...)'` chained with
`&&`. R reports a failed compile as a WARNING, so Rscript exited 0, Docker marked the layer successful and
the package was simply absent. Ten of the thirteen R-backed tools were unrunnable in an image that looked
fine, because r-base has no Fortran compiler and the C++ packages could not link, and nothing noticed.

These are static checks on the Dockerfile and the R scripts, so they run anywhere, with no Docker.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = (ROOT / "Dockerfile").read_text()
R_SCRIPTS = sorted((ROOT / "app" / "tools" / "r_scripts").glob("*.R"))

# shipped with R itself (base, or the 'recommended' set that r-base pulls in)
_SHIPPED_WITH_R = {"base", "stats", "utils", "methods", "tools", "parallel", "grDevices", "graphics", "datasets",
                   "compiler", "grid", "splines", "stats4", "Matrix", "MASS", "survival", "cluster", "lattice",
                   "nlme", "mgcv", "boot", "class", "KernSmooth", "nnet", "rpart", "spatial", "codetools", "foreign"}


def _r_packages_the_scripts_load() -> set[str]:
    found: set[str] = set()
    for script in R_SCRIPTS:
        src = script.read_text()
        found |= set(re.findall(r'(?:library|require|requireNamespace)\(\s*"?([A-Za-z][A-Za-z0-9.]*)"?', src))
        found |= set(re.findall(r"\b([A-Za-z][A-Za-z0-9.]*)::", src))
    return found - _SHIPPED_WITH_R


def _build_time_check() -> set[str]:
    m = re.search(r"want <- c\(([^)]*)\)", DOCKERFILE)
    assert m, "the Dockerfile has no build-time check listing the R packages it expects"
    return set(re.findall(r'"([^"]+)"', m.group(1)))


def test_there_are_r_scripts_to_check():
    assert R_SCRIPTS, "no R scripts found: the path this test reads has moved"


def test_every_r_package_a_tool_loads_is_verified_when_the_image_is_built():
    unverified = _r_packages_the_scripts_load() - _build_time_check()
    assert not unverified, (
        f"R packages loaded by app/tools/r_scripts but not in the Dockerfile's build-time check: {sorted(unverified)}. "
        "A package missing from the image fails only when its tool is first called, and R reports a failed "
        "install as a warning, so nothing else will catch it.")


def test_the_build_fails_when_an_r_package_is_missing():
    # the check has to END the build, not merely print
    assert "quit(status=1)" in DOCKERFILE, "the R verification must exit non-zero so the image build fails"


def test_the_fortran_toolchain_is_installed():
    # r-base alone has no gfortran; the C++ packages cannot link without it and fail without a visible error
    assert "r-base-dev" in DOCKERFILE


def test_giotto_comes_from_github_because_it_is_not_on_cran():
    install_lines = [l for l in DOCKERFILE.splitlines() if "install.packages(" in l]
    assert not any('"Giotto"' in l for l in install_lines), "Giotto is not on CRAN; install_github it"
    assert "drieslab/Giotto" in DOCKERFILE


def test_every_kaiju_helper_is_put_on_the_path():
    # kaiju_classify.py calls kaiju-addTaxonNames; only the `kaiju` binary used to be linked
    assert "/opt/kaiju/kaiju*" in DOCKERFILE
