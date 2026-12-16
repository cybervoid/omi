"""Build a local, opt-in Maven overlay for the pinned Flutter Sound core."""
import hashlib
import io
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent
MODULE = "com/github/canardoux/flutter_sound_core/9.30.0"
BASE = "flutter_sound_core-9.30.0"
ENGINE = "xyz/canardoux/TauEngine/FlautoRecorderEngine"


def fetch(work, suffix, digest):
    name = BASE + suffix
    path = work / name
    subprocess.run(["curl", "-fsSL", "--retry", "3", "--max-time", "90",
                    f"https://jitpack.io/{MODULE}/{name}", "-o", path], check=True)
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Unexpected upstream bytes for {name}")
    return path


def replace(archive, entries):
    out = io.BytesIO()
    with ZipFile(archive) as src, ZipFile(out, "w", ZIP_DEFLATED) as dst:
        for name in src.namelist():
            dst.writestr(name, entries[name] if name in entries else src.read(name))
    return out.getvalue()


def build(work, android_jar, repo):
    aar = fetch(work, ".aar", "749a4b06727f60dab4569610ebcbbc362aac786ceaa2b59b9dc98232fc0b55c2")
    pom = fetch(work, ".pom", "0fd6f2d17033505d75b4c05ab38556cacc483a160c495a9fe76c6e3c5e1a98ba")
    sources = fetch(work, "-sources.jar", "aa3f3b7695ad22840bcabe61f6335e8ad2d1e34e580d549f41f41c9d05d9b7dd")
    java = work / "FlautoRecorderEngine.java"
    with ZipFile(sources) as src:
        java.write_bytes(src.read(ENGINE + ".java"))
    subprocess.run(["patch", "--batch", "--fuzz=0", java, HERE / "reader.patch"], check=True)
    subprocess.run(["bash", HERE / "tests/run.sh", java], check=True)

    jar = work / "classes.jar"
    with ZipFile(aar) as src:
        jar.write_bytes(src.read("classes.jar"))
    classes = work / "classes"
    subprocess.run(["java", "-m", "jdk.compiler/com.sun.tools.javac.Main", "-source", "8",
                    "-target", "8", "-bootclasspath", android_jar, "-classpath", jar,
                    "-d", classes, java], check=True)
    replacements = {p.relative_to(classes).as_posix(): p.read_bytes() for p in classes.rglob("*.class")}
    with ZipFile(jar) as src:
        expected = {n for n in src.namelist() if n.startswith(ENGINE + "$") or n == ENGINE + ".class"}
    if not expected or replacements.keys() != expected:
        raise ValueError("Unexpected set of recorder classes")
    dest = repo / MODULE
    dest.mkdir(parents=True, exist_ok=True)
    (dest / pom.name).write_bytes(pom.read_bytes())
    (dest / aar.name).write_bytes(replace(aar, {"classes.jar": replace(jar, replacements)}))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        build(Path(tmp), Path(sys.argv[1]), Path(sys.argv[2]))
