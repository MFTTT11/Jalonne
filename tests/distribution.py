"""Rebuild two copies, check the artifacts, then install into disposable prefixes."""
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import tarfile
import tempfile
import textwrap

ROOT = Path(__file__).resolve().parents[1]
if not __debug__:
    raise RuntimeError("Run with assertions enabled")


def run(*args, fail=False, cwd=ROOT, extra_env=None):
    proc = sp.run(args, cwd=cwd, env={**env, **(extra_env or {})},
                  timeout=180, capture_output=True)
    if bool(proc.returncode) != fail:
        raise AssertionError((args, proc.returncode, proc.stderr.decode(errors="replace")))
    return proc.stdout


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def assert_hardened(binary):
    def readelf(option):
        return run("readelf", option, "-W", binary).decode()

    assert re.search(r"Type:\s+DYN", readelf("-h")), "not position independent"
    segments = readelf("-l")
    assert "GNU_RELRO" in segments, "no RELRO"
    assert re.search(r"GNU_STACK.*\sRW\s", segments), "executable stack"
    dynamic = readelf("-d")
    assert re.search(r"\(FLAGS_1\).*\bPIE\b", dynamic), "not a PIE executable"
    assert re.search(r"\(BIND_NOW\)|\(FLAGS(_1)?\).*\b(BIND_)?NOW\b", dynamic), "lazy binding"
    symbols = readelf("-s")
    assert "__stack_chk_fail" in symbols, "no stack protector"
    assert re.search(r"__\w+_chk@", symbols), "no FORTIFY"


with tempfile.TemporaryDirectory(prefix="jalonne-packaging-") as directory:
    tmp = Path(directory).resolve()
    env = dict(PATH=os.environ["PATH"], HOME=str(tmp), GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file", LC_ALL="C")
    # Keep the caller's compiler and temporary directory. Without TMPDIR,
    # dpkg-deb writes to /tmp even where only another directory is writable.
    for name in ("CC", "TMPDIR"):
        if os.getenv(name):
            env[name] = os.environ[name]

    # Package one complete disposable clone while hostile repository context
    # points Git elsewhere. Replacements and local checkout state must not
    # influence the reviewed HEAD snapshot.
    real_status = run("git", "--no-optional-locks", "status", "--porcelain=v1", "-z",
                      "--untracked-files=all")
    real_refs = run("git", "for-each-ref", "--format=%(refname)%00%(objectname)")

    def checkout_files():
        result = {}
        for path in ROOT.rglob("*"):
            name = path.relative_to(ROOT)
            if name.parts[0] == ".git" or not (path.is_symlink() or path.is_file()):
                continue
            result[name.as_posix()] = (path.lstat().st_mode,
                                      os.readlink(path) if path.is_symlink() else path.read_bytes())
        return result

    real_files = checkout_files()
    clone, foreign = tmp / "hostile clone", tmp / "foreign checkout"
    run("git", "clone", "--no-local", ROOT, clone)
    # Exercise the implementation under test before its eventual commit while
    # retaining the clone's committed tree as the packaging source of truth.
    shutil.copyfile(ROOT / "scripts/dist.py", clone / "scripts/dist.py")
    expected_commit = run("git", "--no-replace-objects", "-C", clone,
                          "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    expected_version = run("git", "--no-replace-objects", "-C", clone,
                           "show", "HEAD:VERSION").decode().strip()
    expected_readme = run("git", "--no-replace-objects", "-C", clone,
                          "show", "HEAD:README.md")
    expected_paths = run("git", "--no-replace-objects", "-C", clone,
                         "ls-tree", "-r", "--name-only", "-z", "HEAD").decode().split("\0")[:-1]
    replace_marker = ("PRIVATE_REPLACED_" + "README_MARKER").encode()
    replacement = sp.run(["git", "-C", clone, "hash-object", "-w", "--stdin"],
                         cwd=clone, env=env, input=replace_marker + b"\n",
                         capture_output=True, check=True, timeout=30).stdout.strip().decode()
    original = run("git", "--no-replace-objects", "-C", clone,
                   "rev-parse", "HEAD:README.md").decode().strip()
    run("git", "-C", clone, "replace", original, replacement)
    assert replace_marker in run("git", "-C", clone, "show", "HEAD:README.md")

    run("git", "clone", "--no-local", clone, foreign)
    foreign_marker = ("PRIVATE_FOREIGN_" + "README_MARKER").encode()
    (foreign / "README.md").write_bytes(foreign_marker + b"\n")
    run("git", "-C", foreign, "add", "README.md")
    run("git", "-C", foreign, "-c", "user.name=Fixture", "-c",
        "user.email=test@example.invalid", "commit", "-m", "foreign")
    foreign_head = run("git", "-C", foreign, "rev-parse", "HEAD").decode().strip()
    assert foreign_head != expected_commit

    hostile_output = tmp / "hostile output"
    override_keys = ("GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_REPLACE_REF_BASE")
    inherited = {key: os.environ.get(key) for key in override_keys}
    announced = run(sys.executable, "-B", "scripts/dist.py", "--output", hostile_output,
                    cwd=clone, extra_env={"GIT_DIR": str(foreign / ".git"),
                                         "GIT_WORK_TREE": str(foreign)})
    assert f"Packaging commit {expected_commit} ({expected_version}).".encode() in announced
    assert foreign_head.encode() not in announced
    hostile_prefix = f"jalonne-{expected_version}"
    hostile_source = hostile_output / f"{hostile_prefix}-source.tar.gz"
    with tarfile.open(hostile_source) as tar:
        members = [member for member in tar if member.isfile()]
        assert {member.name for member in members} == {
            f"{hostile_prefix}/{name}" for name in expected_paths}
        readme = tar.extractfile(f"{hostile_prefix}/README.md").read()
        assert readme == expected_readme
        for member in members:
            data = tar.extractfile(member).read()
            assert replace_marker not in data and foreign_marker not in data
    assert replace_marker not in announced and foreign_marker not in announced
    assert {key: os.environ.get(key) for key in override_keys} == inherited
    assert run("git", "--no-replace-objects", "-C", clone, "rev-parse", "HEAD").decode().strip() == expected_commit
    assert run("git", "--no-optional-locks", "status", "--porcelain=v1", "-z",
               "--untracked-files=all") == real_status
    assert run("git", "for-each-ref", "--format=%(refname)%00%(objectname)") == real_refs
    assert checkout_files() == real_files
    print("ok distribution ignores replacement refs and inherited repository overrides")

    # The release build must pin the macOS target over any inherited value.
    compiler = tmp / "recording-cc"
    compiler.write_text('#!/bin/sh\nprintf %s "$MACOSX_DEPLOYMENT_TARGET" > "$HOME/target"\n'
                        'printf "%s " "$@" > "$HOME/arguments"\n'
                        'exec ${REAL_CC:-cc} "$@"\n')
    compiler.chmod(0o755)
    reported = run(sys.executable, "-B", "scripts/dist.py", "--output", tmp / "pinned",
                   extra_env={"CC": str(compiler), "REAL_CC": env.get("CC", "cc"),
                              "MACOSX_DEPLOYMENT_TARGET": "99.0"}).decode()
    assert (tmp / "target").read_text() == "13.0"
    print("ok release build pins the macOS deployment target")

    # The last compiler call is the packaged build. The printed flags must be its flags.
    cflags, ldflags = re.search(r"^Native build: .*, CFLAGS=(.*), LDFLAGS=(.*)$",
                                reported, re.M).groups()
    arguments = (tmp / "arguments").read_text()
    assert "-fstack-protector-strong" in cflags and f" {cflags} " in arguments
    assert not sys.platform.startswith("linux") or "-Wl,-z,now" in ldflags
    # macOS needs no linker option, so the list can be empty.
    assert f" {' '.join([*ldflags.split(), '-o', 'j'])} " in arguments
    print("ok the reported flags are the flags of the packaged build")

    release = [sys.executable, "-B", ROOT / "scripts/release.py"]
    tools = tmp / "tools"
    tools.mkdir()
    for tool in ("otool", "readelf"):
        (tools / tool).write_text('#!/bin/sh\nprintf "%s\\n" "$TOOL_OUTPUT"\n')
        (tools / tool).chmod(0o755)

    def floor(system, output, fail=False):
        run(*release, "floor", system, "j", fail=fail,
            extra_env={"PATH": f"{tools}{os.pathsep}{env['PATH']}", "TOOL_OUTPUT": output})

    floor("macos", " cmd LC_BUILD_VERSION\n minos 13.0\n sdk 15.0")
    floor("macos", " cmd LC_VERSION_MIN_MACOSX\n version 13.0")
    floor("macos", " cmd LC_BUILD_VERSION\n minos 15.0", fail=True)
    floor("macos", " cmd LC_SOURCE_VERSION\n version 13.0", fail=True)
    floor("linux", "  Name: GLIBC_2.2.5  Flags: none\n  Name: GLIBC_2.34  Flags: none")
    floor("linux", "  Name: GLIBC_2.38  Flags: none", fail=True)
    floor("linux", "  Name: GLIBC_2.34\n  Name: GLIBC_ABI_DT_RELR", fail=True)
    floor("linux", "No version information found in this file.", fail=True)
    print("ok platform floor checks fail on newer or unknown requirements")

    version = (ROOT / "VERSION").read_text().strip()
    source_name = f"jalonne-{version}-source.tar.gz"

    platforms = ("linux-arm64", "linux-x86_64", "macos-arm64")
    debian = {"linux-arm64": "arm64", "linux-x86_64": "amd64"}

    def checksums(folder):
        (folder / "SHA256SUMS").write_text("".join(
            f"{digest(path)}  {path.name}\n" for path in sorted(folder.iterdir())
            if path.name != "SHA256SUMS"))

    def pin(data):
        url = f"https://github.com/Fallrod2/Jalonne/releases/download/v{version}/{source_name}"
        return f'  url "{url}"\n  sha256 "{hashlib.sha256(data).hexdigest()}"\n'.encode()

    def candidates(label, change=None):
        root = tmp / label
        for name in platforms:
            folder = root / name
            folder.mkdir(parents=True)
            files = {source_name: b"source", "jalonne.rb": pin(b"source"),
                     f"jalonne-{version}-{name}.tar.gz": name.encode()}
            if name in debian:
                files[f"jalonne-cli_{version}_{debian[name]}.deb"] = b"deb " + name.encode()
            if change:
                change(name, files)
            for file, data in files.items():
                (folder / file).write_bytes(data)
            checksums(folder)
        return root

    def merge(root, fail=False):
        output = tmp / f"{root.name} merged"
        run(*release, "manifest", root, output, fail=fail)
        assert output.exists() != fail
        return output

    def check_merged(output):
        lines = (output / "SHA256SUMS").read_text().splitlines()
        assert {line.split("  ")[1] for line in lines} == {
            path.name for path in output.iterdir()} - {"SHA256SUMS"} == {
            source_name, "jalonne.rb",
            *(f"jalonne-{version}-{name}.tar.gz" for name in platforms),
            *(f"jalonne-cli_{version}_{arch}.deb" for arch in debian.values())}
        assert len(lines) == len(platforms) + len(debian) + 2
        assert all(digest(output / line.split("  ")[1]) == line.split("  ")[0] for line in lines)

    check_merged(merge(candidates("matching")))

    def on(platform, action):
        return lambda name, files: action(files) if name == platform else None

    def rename(files, old, new):
        files[new] = files.pop(old)

    mac = f"jalonne-{version}-macos-arm64.tar.gz"
    deb_name = f"jalonne-cli_{version}_amd64.deb"
    rejected = {
        "differing sources": on("macos-arm64", lambda f: f.update({source_name: b"different"})),
        "differing formula": on("macos-arm64", lambda f: f.update(
            {"jalonne.rb": f["jalonne.rb"] + b"# changed\n"})),
        "wrong version": on("macos-arm64", lambda f: rename(
            f, mac, "jalonne-0.0.0-macos-arm64.tar.gz")),
        "missing formula": on("macos-arm64", lambda f: f.pop("jalonne.rb")),
        "missing package": on("linux-x86_64", lambda f: f.pop(deb_name)),
        "wrong package": on("linux-x86_64", lambda f: rename(
            f, deb_name, f"jalonne-cli_{version}_arm64.deb")),
        "macos package": on("macos-arm64", lambda f: f.update({deb_name: b"deb"})),
        "extra file": on("linux-arm64", lambda f: f.update({"extra": b"x"})),
        "unpinned formula": lambda name, f: f.update({"jalonne.rb": pin(b"other source")}),
    }
    for label, change in rejected.items():
        merge(candidates(label, change), fail=True)
    missing = candidates("missing runner")
    shutil.rmtree(missing / "macos-arm64")
    merge(missing, fail=True)
    duplicate = candidates("duplicate platform")
    shutil.rmtree(duplicate / "macos-arm64")
    shutil.copytree(duplicate / "linux-arm64", duplicate / "macos-arm64")
    merge(duplicate, fail=True)
    for label, victim in (("corrupt archive", f"jalonne-{version}-linux-arm64.tar.gz"),
                          ("corrupt package", f"jalonne-cli_{version}_arm64.deb")):
        corrupt = candidates(label)
        (corrupt / "linux-arm64" / victim).write_bytes(b"changed")
        merge(corrupt, fail=True)
    unlisted = candidates("unlisted file")
    listing = unlisted / "linux-arm64/SHA256SUMS"
    listing.write_text("".join(line for line in listing.read_text().splitlines(True)
                               if not line.endswith(".deb\n")))
    merge(unlisted, fail=True)
    print("ok one manifest only for identical shared files and complete, matching candidates")

    # Run the tap workflow's own release test while the checkout is ahead of the release.
    blocks = re.findall(r"^        run: \|\n((?:(?:          .*)?\n)+)",
                        (ROOT / ".github/workflows/homebrew.yml").read_text(), re.M)
    step, = (textwrap.dedent(block) for block in blocks if "tests/changes.py" in block)
    tap = tmp / "tap"
    released = tap / "release/jalonne-9.9.9"
    checkout_main = tap / "checkout"
    for root, script, rules in (
            (released, "import subprocess, sys\n"
                       "assert subprocess.check_output([sys.argv[1], '--version']) == "
                       "b'Jalonne 9.9.9\\n'\n", "release rules\n"),
            (checkout_main, "raise SystemExit('this test expects a newer j')\n",
             "main rules\n")):
        for name, text in (("tests/changes.py", script), ("examples/jalonne.rules", rules)):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
    # The workflow checkout is a repository, unlike an extracted release.
    run("git", "init", "-q", checkout_main)
    run("git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "commit", "-q", "--allow-empty", "-m", "main", cwd=checkout_main)
    archive = tap / "jalonne-9.9.9-source.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(released, released.name)
    brew_bin = tap / "prefix/bin"
    brew_bin.mkdir(parents=True)
    (brew_bin / "brew").write_text(
        '#!/bin/sh\ncase "$1" in\n'
        '  --cache) test "$2 $3" = "--build-from-source $FORMULA" && echo "$ARCHIVE" ;;\n'
        '  --prefix) echo "$BREW_PREFIX" ;;\n  test) ;;\n  *) exit 1 ;;\nesac\n')
    (brew_bin / "j").write_text(
        '#!/bin/sh\ncase "$1" in\n  --version) echo "Jalonne $INSTALLED" ;;\n'
        '  spec) git rev-parse -q --verify HEAD >/dev/null || exit 1\n'
        '    grep -qx "release rules" "$3" || { echo "not the released checklist" >&2; exit 1; } ;;\n'
        '  *) exit 1 ;;\nesac\n')
    for stub in brew_bin.iterdir():
        stub.chmod(0o755)

    def tap_test(label, sha=None, installed="9.9.9", fail=False):
        url = f"https://github.com/Fallrod2/Jalonne/releases/download/v9.9.9/{archive.name}"
        (checkout_main / "Formula").mkdir(exist_ok=True)
        (checkout_main / "Formula/jalonne.rb").write_text(
            f'  url "{url}"\n  sha256 "{sha or digest(archive)}"\n')
        scratch = tap / label
        scratch.mkdir()
        run("bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step, fail=fail,
            cwd=checkout_main, extra_env={
                "PATH": f"{brew_bin}{os.pathsep}{env['PATH']}", "ARCHIVE": str(archive),
                "BREW_PREFIX": str(brew_bin.parent), "INSTALLED": installed,
                "RUNNER_TEMP": str(scratch), "FORMULA": "fixture/formula"})

    tap_test("matching")
    tap_test("wrong digest", sha="0" * 64, fail=True)
    tap_test("unreadable digest", sha="unknown", fail=True)
    tap_test("wrong command", installed="9.9.8", fail=True)
    print("ok the tap check tests a release with its own verified source")

    dist = [sys.executable, "-B", "scripts/dist.py", "--formula"]
    deb = all(shutil.which(x) for x in ("dpkg", "dpkg-deb", "dpkg-shlibdeps"))
    if deb:
        dist.append("--deb")
    first = tmp / "output with spaces"
    second = tmp / "second"
    run(*dist, "--output", first)
    run(*dist, "--output", second)
    run(*dist, "--output", first, fail=True)
    sums = (first / "SHA256SUMS").read_text().splitlines()
    for folder in (first, second):
        assert (folder / "SHA256SUMS").read_text().splitlines() == sums
        assert {file.name for file in folder.iterdir()} == {
            line.split("  ")[1] for line in sums} | {"SHA256SUMS"}
        for line in sums:
            sha, name = line.split("  ")
            assert digest(folder / name) == sha
            if name.endswith(".tar.gz"):
                # gzip header through XFL. No filename, zero time and maximum
                # compression even when the host defaults to a faster level.
                with (folder / name).open("rb") as stream:
                    assert stream.read(9) == bytes.fromhex("1f 8b 08 00 00 00 00 00 02"), name
    # Inherited build settings must neither reach the binary nor pass unnoticed.
    hostile_headers = tmp / "hostile headers"
    hostile_headers.mkdir()
    (hostile_headers / "stdio.h").write_text("#error inherited include path\n")
    hostile_makefile = tmp / "hostile.mk"
    hostile_makefile.write_text("override LDFLAGS += -Wl,-rpath,/nonexistent/makefiles\n")
    hostile = dict(CFLAGS="-O0", CPPFLAGS="-fstack-protector-all", LDFLAGS="-Wl,-z,now",
                   CPATH=str(hostile_headers), LD_RUN_PATH="/nonexistent/runpath",
                   MAKEFILES=str(hostile_makefile),
                   MAKEFLAGS="LDFLAGS=-Wl,-rpath,/nonexistent/makeflags")
    third = tmp / "hostile build settings"
    proc = sp.run([*dist, "--output", third], cwd=ROOT, env={**env, **hostile},
                  timeout=180, capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    assert (third / "SHA256SUMS").read_text().splitlines() == sums, "inherited settings leaked"
    assert b"dist: ignoring inherited CFLAGS, CPPFLAGS, LDFLAGS" in proc.stderr
    assert f"Native build: CC={env.get('CC', 'cc')} (".encode() in proc.stdout
    assert b"nonexistent" not in proc.stdout + proc.stderr
    print("ok inherited build settings are ignored and the compiler is reported")

    version = run("git", "show", "HEAD:VERSION").decode().strip()
    prefix = f"jalonne-{version}"
    source = first / f"{prefix}-source.tar.gz"
    native, = (p for p in first.glob("*.tar.gz") if p != source)
    formula = (first / "jalonne.rb").read_text().splitlines()
    project = "https://github.com/Fallrod2/Jalonne"
    assert "class Jalonne < Formula" in formula
    assert f'  homepage "{project}"' in formula
    assert f'  url "{project}/releases/download/v{version}/{source.name}"' in formula
    assert f'  sha256 "{digest(source)}"' in formula
    with tarfile.open(source) as tar:
        committed = run("git", "ls-tree", "-r", "--name-only", "-z", "HEAD").decode()
        assert {member.name for member in tar} == {
            prefix + "/" + path for path in committed.split("\0") if path}
        for member in tar:
            assert member.isfile() and member.uid == member.gid == 0
            assert Path(member.name).name not in ("j", "j-mock", "sessions.v1", ".env")
            dest = tmp / member.name
            assert dest.resolve().is_relative_to(tmp / prefix)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(tar.extractfile(member).read())
    print("ok byte-identical builds, SHA-256 manifest and Homebrew source pin")

    with tarfile.open(native) as tar:
        names = {member.name.removeprefix(f"{prefix}/") for member in tar}
        readme = tar.extractfile(f"{prefix}/README.md").read().decode()
    assert names == {"j", "VERSION", "LICENSE", "README.md"}
    documented = 0
    for link in re.findall(r"\]\(([^ )\n]+)\)", readme):
        if not link.startswith(("https://", "#")):
            assert link.partition("#")[0] in names, f"packaged README links to missing {link}"
            continue
        if link.startswith(f"{project}/blob/"):
            # The linked guide and heading must exist in the packaged commit.
            path, _, anchor = link.removeprefix(f"{project}/blob/v{version}/").partition("#")
            assert path != link and (tmp / prefix / path).is_file(), link
            headings = re.findall(r"^#+ (.+)$", (tmp / prefix / path).read_text(), re.M)
            assert not anchor or anchor in {
                re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
                for heading in headings}, link
            documented += 1
    assert documented and "/distribution.md#verify-and-install-a-native-build)" in readme
    assert f"need the source archive `{source.name}`" in " ".join(readme.split())
    print("ok packaged README links only to packaged files and guides of its release")

    host = native.name.removeprefix(f"{prefix}-").removesuffix(".tar.gz")

    def stand_in(name, files):
        shared = (first / source.name).read_bytes()
        files[source.name] = shared
        files["jalonne.rb"] = (first / "jalonne.rb").read_bytes()

    real = candidates("real output", stand_in)
    for path in first.iterdir():
        shutil.copyfile(path, real / host / path.name)
    if host in debian and not deb:
        checksums(real / host)
    check_merged(merge(real))
    print("ok the manifest accepts the files the packager stages")

    if sys.platform.startswith("linux"):
        with tarfile.open(native) as tar:
            packaged = tmp / "packaged j"
            packaged.write_bytes(tar.extractfile(f"{prefix}/j").read())
        assert_hardened(packaged)
        print("ok packaged binary is PIE with full RELRO, stack protector and FORTIFY")

    # A compiler lacking one option must not package unless the caller accepts that.
    def wrapped_compiler(name, rejection, *options):
        compiler = tmp / name
        compiler.write_text(f"#!/bin/sh\n{rejection}\nexec {env.get('CC', 'cc')} \"$@\"\n")
        compiler.chmod(0o755)
        output = tmp / f"{name} output"
        proc = sp.run([sys.executable, "-B", "scripts/dist.py", "--output", output, *options],
                      cwd=ROOT, env={**env, "CC": str(compiler)}, timeout=180,
                      capture_output=True)
        return proc, output

    reject = 'for arg; do [ "$arg" != -fstack-protector-strong ] || exit 1; done'
    proc, output = wrapped_compiler("old-cc", reject)
    assert proc.returncode and not output.exists()
    assert b"does not support hardening: -fstack-protector-strong" in proc.stderr
    assert b"--allow-missing-hardening" in proc.stderr
    proc, output = wrapped_compiler("allowed-cc", reject, "--allow-missing-hardening")
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    assert b"hardening omitted, unsupported: -fstack-protector-strong" in proc.stderr
    assert b"Native build: " in proc.stdout and b"-fstack-protector-strong" not in proc.stdout
    assert (output / "SHA256SUMS").is_file()
    print("ok packaging fails on a missing hardening option unless explicitly allowed")

    # Where PIE is not the default, -pie only links together with -fPIE.
    proc, output = wrapped_compiler("no-default-pie-cc",
                                    'case " $* " in *" -pie "*) case " $* " in '
                                    '*" -fPIE "*) ;; *) exit 1 ;; esac ;; esac')
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    print("ok linker options are probed with the accepted compiler options")

    checkout = tmp / prefix
    shutil.copyfile(ROOT / "scripts/local-install.sh", checkout / "scripts/local-install.sh")
    staging = tmp / "package root"
    installed = staging / "usr/local/bin/j"
    make = ["make", "PREFIX=/usr/local", f"DESTDIR={staging}"]
    run(*make, "install", cwd=checkout)
    assert version.encode() in run(installed, "--version")
    run("make", "check-format", cwd=checkout)
    # A test that nobody listed would never run, also in a copy without an index.
    forgotten, makefile = checkout / "tests/newtest.py", checkout / "Makefile"
    recipe = makefile.read_text()
    forgotten.write_text("raise SystemExit(1)\n")
    proc = sp.run(["make", "check-format"], cwd=checkout, env=env, timeout=30, capture_output=True)
    assert proc.returncode and b"tests/newtest.py" in proc.stderr, proc
    assert b"add one line to TEST_SCRIPTS" in proc.stderr, proc
    # A name in a comment must not count as a test target.
    makefile.write_text(recipe.replace("TEST_SCRIPTS =", "TEST_SCRIPTS = # tests/newtest.py"))
    proc = sp.run(["make", "check-format"], cwd=checkout, env=env, timeout=30, capture_output=True)
    assert proc.returncode and b"tests/newtest.py" in proc.stderr, proc
    makefile.write_text(recipe.replace("tests/receipt.py \\\n", "tests/receipt.py \\\n\ttests/newtest.py \\\n"))
    run("make", "check-format", cwd=checkout)
    makefile.write_text(recipe)
    forgotten.unlink()
    run(installed, "spec", "validate", "examples/c.rules", cwd=checkout)
    if sys.platform.startswith("linux"):
        run(sys.executable, "-B", "scripts/demo.py", "--check", cwd=checkout)
        print("ok demo replay and preview from the source archive")
    run(*make, "install", fail=True, cwd=checkout)
    run(*make, "uninstall", cwd=checkout)
    assert not installed.exists()
    installed.write_text("unrelated")
    run(*make, "install", fail=True, cwd=checkout)
    run(*make, "uninstall", fail=True, cwd=checkout)
    assert installed.read_text() == "unrelated"
    installed.unlink()
    installed.symlink_to(checkout / "j")
    run(*make, "install", fail=True, cwd=checkout)
    run(*make, "uninstall", fail=True, cwd=checkout)
    assert installed.is_symlink()
    print("ok source rebuild, staged install, removal and command collisions")

    # Extracting a source archive whose files carry older timestamps over an older
    # build must not silently install the outdated ./j binary.
    stale_tree = tmp / "stale tree"
    shutil.copytree(checkout, stale_tree)
    (stale_tree / "VERSION").write_text("0.0.1\n")
    run("make", "clean", cwd=stale_tree)
    run("make", "j", cwd=stale_tree)
    assert run(stale_tree / "j", "--version").decode().strip() == "Jalonne 0.0.1"
    old_mtime = (stale_tree / "j").stat().st_mtime - 3600
    with tarfile.open(source) as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            rel = Path(member.name).relative_to(prefix)
            dest = stale_tree / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(tar.extractfile(member).read())
            os.utime(dest, (old_mtime, old_mtime))
    shutil.copyfile(ROOT / "scripts/local-install.sh", stale_tree / "scripts/local-install.sh")
    assert (stale_tree / "VERSION").read_text().strip() == version
    stale_prefix = tmp / "stale prefix"
    proc = sp.run(["make", f"PREFIX={stale_prefix}", "install"], cwd=stale_tree, env=env,
                  timeout=60, capture_output=True, text=True)
    assert proc.returncode != 0, proc
    assert "does not match VERSION" in proc.stderr and "make clean" in proc.stderr, proc.stderr
    assert not (stale_prefix / "bin/j").exists()
    # A staged DESTDIR install of a cross-compiled binary that cannot run on the host still works.
    cross_tree = tmp / "cross tree"
    shutil.copytree(stale_tree, cross_tree)
    (cross_tree / "j").write_bytes(b"\x7fELFnot-a-host-binary")
    (cross_tree / "j").chmod(0o755)
    cross_stage = tmp / "cross stage"
    run("make", "PREFIX=/usr/local", f"DESTDIR={cross_stage}", "install", cwd=cross_tree)
    assert (cross_stage / "usr/local/bin/j").read_bytes() == b"\x7fELFnot-a-host-binary"
    print("ok stale ./j refused after older-mtime extract and staged cross-binary DESTDIR works")

    # Advice about PATH, with only the tools the script needs so no real j interferes.
    tools_only = tmp / "path tools"
    tools_only.mkdir()
    for tool in ("chmod", "cp", "ln", "mkdir", "mktemp", "unlink"):
        (tools_only / tool).symlink_to(shutil.which(tool))
    other = tmp / "other commands"
    other.mkdir()
    (other / "j").write_text("#!/bin/sh\necho other\n")
    (other / "j").chmod(0o755)
    startup = tmp / "startup home"
    profiles = {startup / name: f"# {name}\n".encode() for name in
                (".profile", ".bashrc", ".zshrc", ".config/fish/config.fish")}
    for path, data in profiles.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    missing = "is not on your PATH."
    shadowed = f"j currently runs {other / 'j'}, not the file just installed."

    def check_advice(output, expected):
        lines = output.decode().splitlines()[1:]
        assert len(lines) == len(expected) + bool(expected), lines
        assert all(want in line for want, line in zip(expected, lines)), lines
        if expected:
            assert "aliases and functions are not checked" in lines[-1], lines
            assert "docs/distribution.md" in lines[-1], lines

    def advice(label, path_entries, expected, destdir=""):
        prefix_dir = startup / label
        bindir = prefix_dir / "bin"
        entries = [str(bindir) + "/" if entry == "installed" else str(entry)
                   for entry in path_entries]
        output = run("/bin/sh", "scripts/local-install.sh", "install", cwd=checkout,
                     extra_env={"HOME": str(startup), "PREFIX": str(prefix_dir),
                                "DESTDIR": destdir,
                                "PATH": os.pathsep.join([*entries, str(tools_only)])})
        assert Path(f"{destdir}{bindir}/j").read_bytes() == (checkout / "j").read_bytes()
        check_advice(output, expected)

    advice("absent", [], [missing])
    advice("shadowed", [other, "installed"], [shadowed])
    advice("both", [other], [missing, shadowed])
    advice("ready", ["installed", other], [])
    advice("staged", [other], [], destdir=str(tmp / "advice root"))
    assert {path: path.read_bytes() for path in startup.rglob("*")
            if path.is_file() and path.name != "j"} == profiles
    print("ok install reports a missing or shadowed PATH entry and edits no startup file")

    # The documented Bash command must make the installed file the one that runs.
    section = (ROOT / "docs/distribution.md").read_text().split(
        "### Put j on your PATH\n")[1].split("\n### ")[0]
    command = section.split("```sh\n")[1].split("```")[0]
    documented_home = startup / "documented"
    (documented_home / ".local/bin").mkdir(parents=True)
    shutil.copy(checkout / "j", documented_home / ".local/bin/j")
    found = run("bash", "--noprofile", "--norc", "-c", command + "command -v j", cwd=checkout,
                extra_env={"HOME": str(documented_home), "PATH": f"{other}:{env['PATH']}"})
    assert found.decode().strip() == str(documented_home / ".local/bin/j")
    print("ok documented PATH command selects the installed file")

    # Run the documented upgrade commands against an older, different binary.
    section = (ROOT / "docs/distribution.md").read_text().split(
        "### Upgrade a source install\n")[1].split("\n## ")[0]
    inspect, replace, rollback = (part.split("```")[0] for part in section.split("```sh\n")[1:])
    home = tmp / "upgrade home"
    installed = home / ".local/bin/j"
    backup = installed.with_name("j-0.7.0")
    make = ["make", f"PREFIX={home / '.local'}"]

    def documented(*blocks, fail=False):
        return run("sh", "-c", "set -e\n" + "".join(blocks), fail=fail, cwd=checkout,
                   extra_env={"HOME": str(home)})

    run("make", "clean", cwd=checkout)
    run(*make, "VERSION=0.7.0", "install", cwd=checkout)
    old_binary = installed.read_bytes()
    run("make", "clean", cwd=checkout)
    run("make", cwd=checkout)
    for action in ("install", "uninstall"):
        refused = sp.run([*make, action], cwd=checkout, env=env, timeout=180, capture_output=True)
        assert refused.returncode and b"docs/distribution.md" in refused.stderr
        assert installed.read_bytes() == old_binary

    backup.write_text("unrelated backup")
    documented(inspect, replace, fail=True)
    assert backup.read_text() == "unrelated backup" and installed.read_bytes() == old_binary
    backup.unlink()
    assert b"Jalonne 0.7.0" in documented(inspect)
    documented(inspect, replace)
    assert backup.read_bytes() == old_binary
    assert run(installed, "--version").decode().strip() == f"Jalonne {version}"
    documented(inspect, rollback)
    assert installed.read_bytes() == old_binary and not backup.exists()

    unrelated = b"#!/bin/sh\necho unrelated\n"
    installed.write_bytes(unrelated)
    installed.chmod(0o755)
    documented(inspect, replace, fail=True)
    assert installed.read_bytes() == unrelated and not backup.exists()
    installed.unlink()
    installed.symlink_to(checkout / "j")
    documented(inspect, replace, fail=True)
    assert installed.is_symlink() and not backup.exists()
    print("ok documented upgrade, rollback and refusal of unrelated commands")

    if deb:
        package, = first.glob("*.deb")
        assert package.name.startswith(f"jalonne-cli_{version}_")
        assert run("dpkg-deb", "-f", package, "Package").strip() == b"jalonne-cli"
        assert run("dpkg-deb", "-f", package, "Conflicts").strip() == b"jarvis-cli"
        assert run("dpkg-deb", "-f", package, "Version").decode().strip() == version
        run("dpkg-deb", "--extract", package, tmp / "debian")
        assert version.encode() in run(tmp / "debian/usr/bin/j", "--version")
        assert_hardened(tmp / "debian/usr/bin/j")
        print("ok Debian package metadata and extracted binary")

    dest = tmp / "user prefix"
    installer = [sys.executable, "-B", ROOT / "scripts/install.py", "--prefix", dest]
    binary = dest / "bin/j"
    run(*installer, native, "--sha256", "0" * 64, fail=True)
    assert not dest.exists()
    def linked_prefixes():
        """Links above bin follow the saved-state rule. As in tests/state_links.py,
        the fixture states who owns a few entries, so no root access is needed."""
        me = os.geteuid()
        driver = tmp / "owners.py"
        driver.write_text(textwrap.dedent("""\
            import os, runpy, sys
            owners = dict(map(int, item.split(":")) for item in os.environ["TEST_OWNERS"].split(",") if item)
            def stated(real):
                def call(*args, **kwargs):
                    info = real(*args, **kwargs)
                    fields = list(info)
                    fields[4] = owners.get(info.st_ino, info.st_uid)
                    return os.stat_result(fields)
                return call
            os.stat, os.fstat = stated(os.stat), stated(os.fstat)
            os.supports_dir_fd.add(os.stat)
            sys.argv = sys.argv[1:]
            runpy.run_path(sys.argv[0], run_name="__main__")
            """))
        real, system = tmp / "real", tmp / "system"  # system stands for /
        (real / "me").mkdir(parents=True)
        system.mkdir()
        system.chmod(0o755)
        owners = {system: 0}

        def link(path, target):
            path.symlink_to(target)
            return path

        def install(prefix=None, home=real, fail=False):
            pairs = ",".join(f"{path.lstat().st_ino}:{uid}" for path, uid in owners.items())
            command = [sys.executable, "-B", driver, ROOT / "scripts/install.py", native,
                       "--sha256", digest(native)]
            proc = sp.run(command + (["--prefix", str(prefix)] if prefix else []), cwd=tmp,
                          env={**env, "HOME": str(home), "TEST_OWNERS": pairs},
                          timeout=60, capture_output=True, text=True)
            assert bool(proc.returncode) == fail, (prefix, home, proc)
            return proc.stderr if fail else proc.stdout

        # The default prefix, with HOME below a system link and a relative second one.
        link(system / "home", "data")
        (system / "data").mkdir()
        (system / "data").chmod(0o755)
        owners[system / "data"] = 0
        link(system / "data" / "me", real / "me")
        home = system / "home" / "me"
        assert f"Installed {home}/.local/bin/j." in install(home=home)
        assert (real / "me/.local/bin/j").is_file()

        def refused(prefix, named, physical=None):
            message = install(prefix, fail=True)
            assert f"symbolic link {named}" in message, message
            assert (f"pass --prefix {physical}" if physical else "") in message, message
            assert physical or "pass --prefix" not in message, message
            return message

        # Untrusted link owner, holder owner or holder mode. Nothing is written.
        alias = link(system / "alias", real)
        owners[alias] = me + 1
        refused(alias / "new", alias, real / "new")
        del owners[alias]
        owners[system] = me + 1
        refused(alias / "new", alias, real / "new")
        owners[system] = 0
        for mode in (0o775, 0o757, 0o1777):
            system.chmod(mode)
            refused(alias / "new", alias, real / "new")
        system.chmod(0o755)
        if me:  # a link in the user's own directory
            mine = link(tmp / "mine", real)
            refused(mine / "new", mine, real / "new")
        # Another account can choose the target name. Never print its controls.
        hostile = tmp / "red\x1b[31m\nname"
        hostile.mkdir()
        message = refused(link(tmp / "trap", hostile) / "new", tmp / "trap") if me else ""
        assert "\x1b" not in message and message.count("\n") <= 1, message
        assert not (real / "new").exists() and not list(hostile.iterdir())

        # bin and j stay refused, however trusted the link looks.
        (system / "prefix").mkdir()
        (system / "prefix").chmod(0o755)
        owners[system / "prefix"] = 0
        message = refused(system / "prefix", link(system / "prefix" / "bin", real))
        assert "whose bin directory is not a link" in message, message
        (real / "other/bin").mkdir(parents=True)
        link(real / "other/bin/j", real / "victim")
        message = install(alias / "other", fail=True)
        assert "refusing to replace a symlink" in message, message
        assert not (real / "j").exists() and not (real / "victim").exists()

        # Missing targets, parent traversal, loops and a ninth link are refused.
        link(system / "dangling", tmp / "absent")
        assert "missing directory" in install(system / "dangling" / "p", fail=True)
        link(system / "up", "../real")
        message = install(system / "up" / "p", fail=True)
        assert f"containing '..'. If you trust where it leads, pass --prefix {real / 'p'}" in message, message
        refused(system / "loop" / "p", link(system / "loop", "loop"))
        link(system / "hop-1", real)
        for hop in range(2, 10):
            link(system / f"hop-{hop}", f"hop-{hop - 1}")
        install(system / "hop-8" / "hops")
        refused(system / "hop-9" / "nine", system / "hop-1", real / "nine")
        assert not (tmp / "absent").exists() and not (real / "p").exists()
        assert not (real / "nine").exists()

    linked_prefixes()

    def replaced_folders():
        """Swap a checked folder just before the installer uses it. An audit hook
        sees each call before it runs, so the moment does not depend on timing."""
        driver = tmp / "swap.py"
        driver.write_text(textwrap.dedent("""\
            import os, runpy, sys
            moment, folder, substitute = sys.argv[1:4]
            done = False
            def hook(event, args):
                global done
                if done or event not in ("open", "os.mkdir", "os.link", "os.rename"):
                    return
                name = os.path.basename(os.fspath(args[0])) if isinstance(args[0], (str, os.PathLike)) else ""
                now = ("publish" if event in ("os.link", "os.rename") else
                       "write" if name.startswith(".jalonne-") else
                       "check" if event == "open" and name == "bin" else "")
                if now == moment:
                    done = True
                    os.rename(folder, folder + " moved")
                    if substitute == "directory":
                        os.makedirs(folder + "/bin")
                    elif substitute != "nothing":
                        os.symlink(substitute, folder)
            sys.addaudithook(hook)
            sys.argv = sys.argv[4:]
            runpy.run_path(sys.argv[0], run_name="__main__")
            assert done, "the folder was never swapped"
            """))
        cases = [(moment, part, substitute, replace)
                 for moment in ("check", "write", "publish") for part in ("bin", "prefix")
                 for substitute in ("link", "directory", "nothing") for replace in (False, True)
                 # A real folder swapped in before bin is opened is simply the one used,
                 # and an ancestor moved then is noticed before publication.
                 if (moment, part, substitute) != ("check", "bin", "directory")]
        for number, (moment, part, substitute, replace) in enumerate(cases):
            case = tmp / f"swap {number}"
            prefix, victim = case / "prefix", case / "victim"
            (prefix / "bin").mkdir(parents=True)
            (victim / "bin").mkdir(parents=True)
            if replace:
                (prefix / "bin/j").write_text("old")
            folder = prefix / "bin" if part == "bin" else prefix
            proc = sp.run([sys.executable, "-B", driver, moment, folder,
                           victim if substitute == "link" else substitute,
                           ROOT / "scripts/install.py", native, "--sha256", digest(native),
                           "--prefix", prefix, *(["--replace"] if replace else [])],
                          cwd=tmp, env=env, timeout=60, capture_output=True, text=True)
            label = (moment, part, substitute, replace, proc)
            assert proc.returncode == 1 and not proc.stdout, label
            assert proc.stderr.startswith("install: ") and " changed " in proc.stderr, label
            assert [path for path in victim.rglob("*")] == [victim / "bin"], label
            if folder.is_dir():
                assert not [path for path in folder.rglob("*") if not path.is_dir()], label
            held = Path(f"{folder} moved") / ("" if part == "bin" else "bin")
            left = {path.name: path.read_bytes() for path in held.iterdir()}
            if moment == "publish":
                # Too late to stop. The complete file is in the checked folder.
                assert "not to its replacement" in proc.stderr, label
                assert list(left) == ["j"] and left["j"] != b"old", label
            else:
                assert "Nothing was installed" in proc.stderr, label
                assert left == ({"j": b"old"} if replace else {}), label
            shutil.rmtree(case)

        # An unreadable but searchable parent still works, and errors keep full paths.
        if os.geteuid():
            closed = tmp / "closed"
            (closed / "prefix").mkdir(parents=True)
            # Without O_SEARCH or O_PATH the installer must read each parent.
            closed.chmod(0o311 if hasattr(os, "O_SEARCH") or hasattr(os, "O_PATH") else 0o755)
            run(*installer[:-1], closed / "prefix", native, "--sha256", digest(native))
            closed.chmod(0o555)
            proc = sp.run([*installer[:-1], closed / "new", native, "--sha256", digest(native)],
                          cwd=tmp, env=env, timeout=60, capture_output=True, text=True)
            assert proc.returncode == 1 and f"'{closed / 'new'}'" in proc.stderr, proc
            closed.chmod(0o755)

    replaced_folders()
    print("ok a folder replaced after the check receives nothing")

    def installed_advice(label, path_entries, expected):
        where = tmp / label
        output = run(*installer[:-1], where, native, "--sha256", digest(native),
                     extra_env={"PATH": os.pathsep.join(
                         str(where / "bin") if entry == "installed" else str(entry)
                         for entry in path_entries)})
        check_advice(output, expected)

    installed_advice("native absent", [tools_only], [missing])
    installed_advice("native shadowed", [other, "installed"], [shadowed])
    installed_advice("native both", [other], [missing, shadowed])
    installed_advice("native ready", ["installed", other], [])
    run(*installer, native, "--sha256", digest(native))
    assert version.encode() in run(binary, "--version")
    assert binary.stat().st_mode & 0o777 == 0o755
    binary.write_text("existing executable")
    run(*installer, native, "--sha256", digest(native), fail=True)
    assert binary.read_text() == "existing executable"
    run(*installer, native, "--sha256", digest(native), "--replace")
    assert version.encode() in run(binary, "--version")
    binary.unlink()
    binary.symlink_to(source)
    run(*installer, native, "--sha256", digest(native), "--replace", fail=True)
    assert binary.is_symlink()
    binary.unlink()
    legacy = tmp / native.name.replace("jalonne-", "jarvis-")
    shutil.copyfile(native, legacy)
    run(*installer, legacy, "--sha256", digest(legacy), fail=True)
    assert not binary.exists()
    with tarfile.open(native) as src, tarfile.open(legacy, "w:gz") as dst:
        for member in src:
            data = src.extractfile(member)
            member.name = member.name.replace("jalonne-", "jarvis-", 1)
            dst.addfile(member, data)
    run(*installer, legacy, "--sha256", digest(legacy))
    assert version.encode() in run(binary, "--version")
    binary.unlink()
    print("ok legacy archive and rejection of mismatched directory names")

    fake = tmp / native.name
    with tarfile.open(fake, "w:gz") as tar:
        entry = tarfile.TarInfo("../outside")
        entry.size = 1
        tar.addfile(entry, io.BytesIO(b"x"))
    run(*installer, fake, "--sha256", digest(fake), fail=True, cwd=tmp)
    assert not binary.exists() and not (tmp / "outside").exists()
    print("ok native install, explicit update and refusal of wrong hashes, links and paths")
