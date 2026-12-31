import hashlib
from pathlib import Path
from textwrap import dedent


PINS = {
    "OpenPrinting/libcups": ("26e4d3062dce6d9b823b9f6637ce5a36834e7a53", True),
    "michaelrsweet/pdfio": ("6e24179be71a05c047342c04ea40397c48338430", True),
    "OpenPrinting/libcupsfilters": ("da44fb109abcab8438a90487ef3945a53bd1cdc5", False),
    "OpenPrinting/libppd": ("ce74fa27231f83d780fbaca804729d48d283cb09", False),
    "OpenPrinting/pappl-retrofit": ("13c46962b54f2a3f32ccb35fe43ee63c9d2fe802", False),
}

separator = " \\\n    && "
containerfile = Path("source/Containerfile").read_text()
for repository, (revision, has_submodules) in PINS.items():
    name = repository.rsplit("/", 1)[1]
    url = f"https://github.com/{repository}.git"
    clone_options = "--depth 1 --recurse-submodules" if has_submodules else "--depth 1"
    original = f"RUN git clone {clone_options} {url}{separator}cd {name}"
    if containerfile.count(original) != 1:
        raise SystemExit(f"Expected exactly one source checkout for {repository}")

    checkout = [
        f"RUN git init {name}",
        f"cd {name}",
        f"git fetch --depth 1 {url} {revision}",
        "git checkout --detach FETCH_HEAD",
        f'test "$(git rev-parse HEAD)" = {revision}',
    ]
    if has_submodules:
        checkout.append("git submodule update --init --recursive")
    containerfile = containerfile.replace(original, separator.join(checkout), 1)

for base in ("FROM fedora:45 AS builder", "FROM quay.io/fedora/fedora-minimal:45"):
    if containerfile.count(base) != 1:
        raise SystemExit(f"Expected exactly one Fedora base declaration: {base}")

for release in ("41", "45"):
    recipe = containerfile.replace("FROM fedora:45 AS builder", f"FROM fedora:{release} AS builder")
    recipe = recipe.replace("FROM quay.io/fedora/fedora-minimal:45", f"FROM quay.io/fedora/fedora-minimal:{release}")
    Path(f"Containerfile.{release}").write_text(recipe)

workflow = Path("control/.github/workflows/validate-postscript-fedora45.yml").read_text()
step = workflow.split("      - name: Verify Foomatic PostScript models and filter\n", 1)[1]
step = step.split("\n      - name:", 1)[0]
probe = dedent(step.split("        run: |\n", 1)[1]).rstrip("\n") + "\n"
if hashlib.sha256(probe.encode()).hexdigest() != "924d1e52a8875de799b5f57bde05edf9decb07c2966aa528db7ebf21eac29425":
    raise SystemExit("Foomatic probe differs from the original Fedora 45 fork validation")
Path("foomatic.sh").write_text(probe)
