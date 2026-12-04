#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Build xpdfimport.wasm: LibreOffice's PDF import helper (Poppler + xpdfwrapper) for WebAssembly.

LibreOffice keeps Poppler (GPL) out of its own process: sdext's PDF import runs the separate `xpdfimport`
program and reads its output stream. In the browser there are no processes, so this module runs in its own
Web Worker and the LibreOffice engine reads the stream from a file. This repository is the complete
corresponding source of that module: upstream tarballs (verified against SHA256SUMS), the patches applied
to them, the LibreOffice files compiled or included, and this script.

Requirements: Emscripten 4.0.10 (emsdk), Python 3.10+, `patch`.

    python3 build.py --emsdk /path/to/emsdk [-j N]
        → dist/xpdfimport.js, dist/xpdfimport.wasm, dist/COPYING, dist/SOURCE.md

Builds are reproducible: source and build paths are mapped away (-ffile-prefix-map), so the same inputs
give the same bytes in any directory.
"""
import argparse
import concurrent.futures
import hashlib
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LO = ROOT / "libreoffice"
EMSCRIPTEN_VERSION = "4.0.10"
REPO_URL = "https://github.com/hasantr/xpdfimport-wasm"

# Tarball, patches (with their -p level), files added after patching (destination in the tree).
PACKAGES = {
    "zlib": ("zlib-1.4.tar.xz", [("zlib/missinginclude.patch", 0), ("zlib/werror-undef.patch", 0)], {}),
    "libjpeg-turbo": ("libjpeg-turbo-3.1.4.1.tar.gz",
                      [("libjpeg-turbo/include.patch", 0), ("libjpeg-turbo/undefined_references.patch", 0)],
                      {"src/jconfigint.h": "libjpeg-turbo/jconfigint.h", "src/jconfig.h": "libjpeg-turbo/jconfig.h",
                       "src/jversion.h": "libjpeg-turbo/jversion.h"}),
    "poppler": ("poppler-26.11.0.tar.xz",
                [("poppler/disable-freetype.patch.1", 1), ("poppler/poppler-config.patch.1", 1),
                 ("poppler/emscripten-no-font-backend.patch.1", 1)], {}),
}
XPDFWRAPPER = ["pdfioutdev_gpl.cxx", "pnghelper.cxx", "wrapper_gpl.cxx"]

# LibreOffice's Emscripten flags (solenv/gbuild/platform/EMSCRIPTEN_INTEL_GCC.mk, unxgcc.mk gb_OSDEFS).
COMMON = ["-Oz", "-pthread", "-sUSE_PTHREADS=1", "-sSUPPORT_LONGJMP=wasm", "-D_LARGEFILE64_SOURCE",
          "-D_LARGEFILE_SOURCE", "-D_PTHREADS", "-DUNIX", "-DUNX", "-ffunction-sections", "-fdata-sections"]
CFLAGS = ["-std=gnu17"]
CXXFLAGS = ["-std=c++20", "-fwasm-exceptions"]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pinned_sums() -> dict[str, str]:
    sums = {}
    for line in (ROOT / "SHA256SUMS").read_text().splitlines():
        if line.strip():
            digest, name = line.split()
            sums[name.lstrip("*")] = digest
    return sums


def unpack(name: str, work: Path) -> Path:
    """Extract the verified tarball into work/<name>, apply the patches, add the files. Cached by a stamp
    holding the digest of every input, so a changed patch re-extracts the tree."""
    tarball, patches, added = PACKAGES[name]
    tree, stamp = work / name, work / f"{name}.stamp"
    inputs = [ROOT / "tarballs" / tarball] + [ROOT / "patches" / p for p, _ in patches] + \
             [ROOT / "patches" / src for src in added.values()]
    key = "\n".join(f"{p.relative_to(ROOT)} {sha256(p)}" for p in inputs) + "\n"
    if stamp.exists() and stamp.read_text() == key and tree.is_dir():
        return tree
    expected = pinned_sums()[f"tarballs/{tarball}"]
    if sha256(inputs[0]) != expected:
        raise SystemExit(f"{tarball}: SHA-256 does not match SHA256SUMS")
    shutil.rmtree(tree, ignore_errors=True)
    shutil.rmtree(work / "obj" / name, ignore_errors=True)  # objects of the old tree
    tree.mkdir(parents=True)
    with tarfile.open(inputs[0]) as t:
        for member in t.getmembers():
            parts = Path(member.name).parts[1:]
            if not parts or ".." in parts or member.issym() or member.islnk():
                continue
            member.name = str(Path(*parts))
            t.extract(member, tree, filter="data")
    for patch, level in patches:
        subprocess.run(["patch", f"-p{level}", "-s", "-i", str(ROOT / "patches" / patch)], cwd=tree, check=True)
    for dest, src in added.items():
        shutil.copy(ROOT / "patches" / src, tree / dest)
    stamp.write_text(key)
    return tree


def gbuild_list(module: str, call: str, ext: str) -> list[str]:
    """Source files of a LibreOffice gbuild static library (first `call` block), relative to the tree."""
    mk = (LO / "external" / module / f"StaticLibrary_{module}.mk").read_text()
    m = re.search(rf"{call},{re.escape(module)},\\\n(.*?)\n\)\)", mk, re.S)
    files = re.findall(rf"UnpackedTarball/{re.escape(module)}/(\S+)", m.group(1)) if m else []
    if not files:
        raise SystemExit(f"StaticLibrary_{module}.mk: no {call} list")
    return [f"{f}.{ext}" for f in files]


def compile_all(jobs: list[list[str]], n: int) -> None:
    with concurrent.futures.ThreadPoolExecutor(n) as pool:
        for r in pool.map(lambda cmd: subprocess.run(cmd, capture_output=True, text=True), jobs):
            if r.returncode:
                raise SystemExit(f"compile error:\n{' '.join(r.args)[:600]}\n{r.stderr[-4000:]}")


def source_revision() -> str:
    try:
        rev = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                             check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"],
                               capture_output=True, text=True, check=True).stdout.strip()
        return rev + (" (with uncommitted changes)" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown (not built from a git checkout)"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--emsdk", type=Path, default=os.environ.get("EMSDK"),
                    help="emsdk root (the directory holding upstream/emscripten); default: $EMSDK")
    ap.add_argument("--workdir", type=Path, default=ROOT / "build")
    ap.add_argument("--outdir", type=Path, default=ROOT / "dist")
    ap.add_argument("-j", type=int, default=os.cpu_count() or 4)
    a = ap.parse_args()
    if not a.emsdk:
        raise SystemExit("give --emsdk or set EMSDK")
    emsdk = a.emsdk.resolve()
    em = emsdk / "upstream/emscripten"
    version = (em / "emscripten-version.txt").read_text().strip().strip('"')
    if version != EMSCRIPTEN_VERSION:
        raise SystemExit(f"Emscripten {version}; this module is built with {EMSCRIPTEN_VERSION}")
    emcc, empp, emar = str(em / "emcc"), str(em / "em++"), str(em / "emar")
    work = a.workdir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    # Paths of this machine must not reach the module (assert messages, __FILE__).
    prefix_map = [f"-ffile-prefix-map={work}=/build", f"-ffile-prefix-map={ROOT}=/src",
                  f"-ffile-prefix-map={emsdk}=/emsdk"]
    common = COMMON + prefix_map

    zlib, jpeg, poppler = unpack("zlib", work), unpack("libjpeg-turbo", work), unpack("poppler", work)
    pop_inc = [f"-I{poppler}", f"-I{poppler / 'fofi'}", f"-I{poppler / 'goo'}", f"-I{poppler / 'poppler'}",
               f"-I{zlib}", f"-I{jpeg / 'src'}"]
    lo_inc = [f"-I{LO / 'config_host'}", f"-I{LO / 'include'}", "-DCPPU_ENV=gcc3", "-DLIBO_INTERNAL_ONLY",
              "-DZLIB_CONST"]

    jobs, objects = [], {"zlib": [], "libjpeg-turbo": [], "poppler": []}
    def add(group: str, compiler: str, flags: list[str], src: Path, name: str) -> None:
        obj = work / "obj" / group / (re.sub(r"[/.]", "_", name) + ".o")
        obj.parent.mkdir(parents=True, exist_ok=True)
        objects[group].append(obj)
        if not obj.exists() or obj.stat().st_mtime < src.stat().st_mtime:
            jobs.append([compiler, *common, *flags, "-w", "-c", str(src), "-o", str(obj)])

    for f in gbuild_list("zlib", "gb_StaticLibrary_add_generated_cobjects", "c"):
        add("zlib", emcc, [*CFLAGS, f"-I{zlib}"], zlib / f, f)
    # LibreOffice adds -O3 to libjpeg-turbo in optimized builds (StaticLibrary_libjpeg-turbo.mk); no SIMD.
    # Its jconfigint.h includes <sal/types.h>, hence the LibreOffice include paths.
    for f in gbuild_list("libjpeg-turbo", "gb_StaticLibrary_add_generated_cobjects", "c"):
        add("libjpeg-turbo", emcc, [*CFLAGS, "-O3", "-DSIZEOF_SIZE_T=4", f"-I{jpeg / 'src'}",
                                    f"-I{LO / 'config_host'}", f"-I{LO / 'include'}"], jpeg / f, f)
    for f in gbuild_list("poppler", "gb_StaticLibrary_add_generated_cobjects", "c"):
        add("poppler", emcc, [*CFLAGS, *pop_inc], poppler / f, f)
    for f in gbuild_list("poppler", "gb_StaticLibrary_add_generated_exception_objects", "cc"):
        add("poppler", empp, [*CXXFLAGS, *pop_inc], poppler / f, f)
    for f in XPDFWRAPPER:
        name = f"xpdfwrapper/{f}"
        add("poppler", empp, [*CXXFLAGS, *pop_inc, *lo_inc], LO / "sdext/source/pdfimport/xpdfwrapper" / f, name)
    total = sum(len(v) for v in objects.values())
    print(f"compiling {len(jobs)}/{total} objects", flush=True)
    compile_all(jobs, a.j)

    libs = []
    for group in ("zlib", "libjpeg-turbo"):
        lib = work / f"lib{group}.a"
        lib.unlink(missing_ok=True)
        subprocess.run([emar, "rcsD", str(lib), *map(str, objects[group])], check=True)
        libs.append(lib)

    out = a.outdir.resolve()
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    link = [empp, *common, "-fwasm-exceptions", *map(str, objects["poppler"]), *map(str, libs),
            "-Wl,--gc-sections", "-sMODULARIZE=1", "-sEXPORT_NAME=createXpdfImport", "-sINVOKE_RUN=0",
            "-sEXIT_RUNTIME=0", "-sFORCE_FILESYSTEM=1", "-sALLOW_MEMORY_GROWTH=1", "-sINITIAL_MEMORY=33554432",
            "-sMAXIMUM_MEMORY=1073741824", "-sPTHREAD_POOL_SIZE=0", "-sENVIRONMENT=web,worker,node",
            "-sEXPORTED_RUNTIME_METHODS=['FS','callMain']", "-sSTACK_SIZE=1048576",
            "-o", str(out / "xpdfimport.js")]
    r = subprocess.run(link, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"link error:\n{r.stderr[-4000:]}")
    shutil.copy(ROOT / "COPYING", out / "COPYING")
    sums = pinned_sums()
    tarball_lines = "".join(f"- {PACKAGES[n][0]} (SHA-256 {sums['tarballs/' + PACKAGES[n][0]]}), patches: "
                            + ", ".join(f"patches/{p}" for p, _ in PACKAGES[n][1]) + "\n" for n in PACKAGES)
    lo_rev = (LO / "REVISION").read_text().strip()
    (out / "SOURCE.md").write_text(
        "# xpdfimport (WebAssembly) — source / kaynak\n\n"
        "GPL component of Deste's office editor: Poppler + LibreOffice's xpdfimport, run in its own Web Worker.\n"
        "Deste ofis düzenleyicisinin GPL bileşeni; tam kaynağı ve derleme betiği aşağıdaki depodadır.\n\n"
        f"- Source / Kaynak: {REPO_URL} (commit {source_revision()})\n"
        f"- Build / Derleme: `python3 build.py --emsdk <emsdk>` with Emscripten {EMSCRIPTEN_VERSION}\n"
        f"{tarball_lines}"
        f"- LibreOffice {lo_rev}: sdext/source/pdfimport/xpdfwrapper/ (MPL-2.0) and the headers it includes\n"
        "- License / Lisans: GNU GPL version 2 (COPYING)\n")
    wasm = out / "xpdfimport.wasm"
    print(f"OK: {out} (xpdfimport.wasm {wasm.stat().st_size} bytes, SHA-256 {sha256(wasm)})")


if __name__ == "__main__":
    main()
