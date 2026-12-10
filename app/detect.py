"""Works out how to install, build, start and run a submission when the admin did not say.

Used for "Any language" tests, where the candidate picks the stack, and for the HTTP and
input/output test modes, which need to start the candidate's program. Three sources, in order:

1. the admin's commands on the test, when given;
2. aaptor.yml in the project root, written by the candidate (flat "key: value" lines):
       install: mvn -B -q -DskipTests package
       build:   (optional)
       start:   java -jar target/app.jar     # long-running server, for HTTP tests
       port:    8080                          # where start listens (PORT is set to this too)
       run:     python3 main.py               # one-shot program, for input/output tests
3. detection from marker files (pom.xml, go.mod, package.json, ...) at the root and up to two
   folders down, with each stack's usual install and build commands.
"""
import io
import json
import re
import shlex
import tarfile
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

YML_KEYS = ("install", "build", "start", "port", "run")
MAX_DEPTH = 2
SKIP = {"node_modules", ".git", ".venv", "venv", "__pycache__", "dist", "build", ".next", "target", "obj", "bin",
        "vendor", ".gradle", ".cache", ".ruby-lsp", "test-results", "coverage"}

# stack -> (language image it needs, label, marker test)
LABELS = {
    "maven": ("java", "Java (Maven)"), "gradle": ("java", "Java/Kotlin (Gradle)"), "go": ("go", "Go"),
    "dotnet": ("dotnet", "C# (.NET)"), "rust": ("rust", "Rust (Cargo)"), "cmake": ("cpp", "C/C++ (CMake)"),
    "make": ("cpp", "C/C++ (Make)"), "php": ("php", "PHP (Composer)"), "ruby": ("ruby", "Ruby (Bundler)"),
    "node": ("general", "JavaScript/TypeScript (Node.js)"), "python": ("general", "Python"),
    # Source files with no build file: nothing to install or build, but still checked for quality.
    "ruby-files": ("ruby", "Ruby"), "python-files": ("general", "Python"), "node-files": ("general", "JavaScript/TypeScript"),
    "php-files": ("php", "PHP"), "c-files": ("cpp", "C/C++"),
}
LOOSE = {".rb": "ruby-files", ".py": "python-files", ".js": "node-files", ".ts": "node-files", ".jsx": "node-files",
         ".tsx": "node-files", ".php": "php-files", ".c": "c-files", ".cc": "c-files", ".cpp": "c-files", ".cxx": "c-files"}
# The stack a loose-files entry stands in for, so a project with a Gemfile does not get both.
LOOSE_OF = {"ruby-files": "ruby", "python-files": "python", "node-files": "node", "php-files": "php", "c-files": ("cmake", "make")}
# The linter-based quality languages (SonarQube Community does not analyse them).
LINT_FOR_STACK = {"dotnet": "dotnet", "rust": "rust", "cmake": "cpp", "make": "cpp", "ruby": "ruby",
                  "ruby-files": "ruby", "c-files": "cpp"}


def project_files(snapshot_targz: bytes) -> Dict[str, Optional[bytes]]:
    """Relative paths under project/ -> contents for the few files detection reads (None for others)."""
    wanted = {"package.json", "aaptor.yml", "aaptor.yaml"}
    out: Dict[str, Optional[bytes]] = {}
    with tarfile.open(fileobj=io.BytesIO(snapshot_targz)) as tar:
        for m in tar.getmembers():
            if not m.isfile():
                continue
            name = m.name[2:] if m.name.startswith("./") else m.name
            if not name.startswith("project/"):
                continue
            rel = name[len("project/"):]
            parts = PurePosixPath(rel).parts
            if any(p in SKIP for p in parts[:-1]):
                continue
            data = None
            if parts[-1] in wanted and m.size < 200_000:
                f = tar.extractfile(m)
                data = f.read() if f else None
            out[rel] = data
    return out


def parse_yml(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if " #" in value and not value.startswith(("'", '"')):
            value = value.split(" #", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key in YML_KEYS and value:
            out[key] = value[:2000]
    if "port" in out and not re.fullmatch(r"\d{2,5}", out["port"]):
        out.pop("port")
    return out


def stacks(files: Dict[str, Optional[bytes]]) -> List[Dict[str, str]]:
    """Every stack found, e.g. [{"stack": "maven", "dir": "backend", ...}, {"stack": "node", "dir": "frontend", ...}]."""
    by_dir: Dict[str, set] = {}
    for rel in files:
        p = PurePosixPath(rel)
        if len(p.parts) - 1 > MAX_DEPTH:
            continue
        by_dir.setdefault(str(p.parent) if str(p.parent) != "." else "", set()).add(p.name)
    found: List[Dict[str, str]] = []
    for d in sorted(by_dir, key=lambda x: (x.count("/"), x)):
        names = by_dir[d]
        exts = {PurePosixPath(n).suffix for n in names}
        hits = []
        if "pom.xml" in names:
            hits.append("maven")
        elif names & {"build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"}:
            hits.append("gradle")
        if "go.mod" in names:
            hits.append("go")
        if exts & {".sln", ".slnx"} or (".csproj" in exts and not any(f["stack"] == "dotnet" for f in found)):
            hits.append("dotnet")
        if "Cargo.toml" in names:
            hits.append("rust")
        if "CMakeLists.txt" in names:
            hits.append("cmake")
        elif "Makefile" in names and _has_c(files, d):
            hits.append("make")
        if "composer.json" in names:
            hits.append("php")
        if "Gemfile" in names:
            hits.append("ruby")
        if "package.json" in names:
            hits.append("node")
        if names & {"requirements.txt", "pyproject.toml"}:
            hits.append("python")
        for h in hits:
            # A nested folder of a stack already found higher up (a Maven module, a CMake subdir) is
            # built by its parent.
            if any(f["stack"] == h and (f["dir"] == "" or d.startswith(f["dir"] + "/")) for f in found):
                continue
            image, label = LABELS[h]
            found.append({"stack": h, "dir": d, "language": image, "label": label})
    have = {f["stack"] for f in found}
    for ext in sorted({PurePosixPath(r).suffix for r in files} & set(LOOSE)):
        loose = LOOSE[ext]
        real = LOOSE_OF[loose]
        if loose in have or (set(real) if isinstance(real, tuple) else {real}) & have:
            continue
        have.add(loose)
        image, label = LABELS[loose]
        found.append({"stack": loose, "dir": "", "language": image, "label": label})
    return found


def _has_c(files: Dict[str, Optional[bytes]], d: str) -> bool:
    prefix = f"{d}/" if d else ""
    return any(r.startswith(prefix) and r.endswith((".c", ".cc", ".cpp", ".cxx")) for r in files)


def _node_cmds(files: Dict[str, Optional[bytes]], d: str) -> Tuple[str, str]:
    prefix = f"{d}/" if d else ""
    if f"{prefix}pnpm-lock.yaml" in files:
        install = "pnpm install --frozen-lockfile"
    elif f"{prefix}package-lock.json" in files:
        install = "npm ci"
    else:
        install = "npm install"
    build = ""
    try:
        pkg = json.loads(files.get(f"{prefix}package.json") or b"{}")
        if isinstance(pkg.get("scripts"), dict) and pkg["scripts"].get("build"):
            build = ("pnpm" if install.startswith("pnpm") else "npm") + " run build"
    except ValueError:
        pass
    return install, build


def _defaults(st: Dict[str, str], files: Dict[str, Optional[bytes]]) -> Tuple[str, str]:
    s, d = st["stack"], st["dir"]
    prefix = f"{d}/" if d else ""
    if s == "maven":
        return "mvn -B -q -DskipTests package", ""
    if s == "gradle":
        return "gradle --no-daemon -q assemble testClasses", ""
    if s == "go":
        return "go mod download", "go build ./..."
    if s == "dotnet":
        return "dotnet restore", "dotnet build --no-restore"
    if s == "rust":
        return "cargo fetch", "cargo build --offline --all-targets"
    if s == "cmake":
        return "", "cmake -S . -B build -G Ninja && cmake --build build"
    if s == "make":
        return "", "make"
    if s == "php":
        return "composer install --no-progress", ""
    if s == "ruby":
        return "bundle install", ""
    if s == "node":
        return _node_cmds(files, d)
    if s == "python":
        req = "-r requirements.txt" if f"{prefix}requirements.txt" in files else "."
        return f"python3 -m venv .venv && .venv/bin/pip install -q {req}", ""
    return "", ""


def _in_dir(d: str, cmd: str) -> str:
    return f"(cd {shlex.quote(d)} && {cmd})" if d else f"({cmd})"


def plan(spec: Dict[str, Any], files: Dict[str, Optional[bytes]]) -> Dict[str, Any]:
    """The commands an evaluation runs, where each came from, and what was detected."""
    yml_raw = files.get("aaptor.yml") or files.get("aaptor.yaml")
    yml = parse_yml(yml_raw.decode("utf-8", errors="replace")) if yml_raw else {}
    found = stacks(files)
    auto = spec.get("language") == "any" or spec.get("test_mode", "command") != "command"
    out: Dict[str, Any] = {"stacks": found, "aaptor_yml": bool(yml_raw), "sources": {}}
    for step in ("install", "build"):
        admin = (spec.get(f"{step}_command") or "").strip()
        if admin:
            out[step], out["sources"][step] = admin, "test settings"
        elif step in yml:
            out[step], out["sources"][step] = yml[step], "aaptor.yml"
        elif auto:
            cmds = []
            for st in found:
                c = _defaults(st, files)[0 if step == "install" else 1]
                if c:
                    cmds.append(_in_dir(st["dir"], c))
            out[step] = " && ".join(cmds)
            out["sources"][step] = "detected" if cmds else "none"
        else:
            out[step], out["sources"][step] = "", "none"
    out["start"] = yml.get("start", "")
    out["run"] = yml.get("run", "")
    out["port"] = int(yml.get("port") or 8080)
    return out


def lint_targets(found: List[Dict[str, str]], language: str) -> List[Tuple[str, str]]:
    """(aiws-lint mode, folder) for each linter-based stack in the project."""
    targets = [(LINT_FOR_STACK[f["stack"]], f["dir"]) for f in found if f["stack"] in LINT_FOR_STACK]
    if language in ("dotnet", "rust", "cpp", "ruby") and not any(t[0] == language for t in targets):
        targets.append((language, ""))
    seen, out = set(), []
    for t in targets:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def wants_sonar(found: List[Dict[str, str]], language: str) -> bool:
    """SonarQube analyses Java, Kotlin, Go, PHP, JS/TS and Python (and HTML, CSS, XML...)."""
    if language not in ("any", "dotnet", "rust", "cpp", "ruby"):
        return True
    return any(f["stack"] in ("maven", "gradle", "go", "php", "node", "python", "python-files", "node-files", "php-files")
               for f in found)


RUN_SECTION = """

---

## How your project is run

When you submit, your project is installed, built and tested automatically. Add a file called
`aaptor.yml` to the project root so the grader knows how to run it (plain `key: value` lines):

```yaml
install: npm ci              # downloads dependencies (the only step with internet access)
build: npm run build         # optional; runs offline
{extra}
```

Without `aaptor.yml`, the usual commands for your stack are used (for example `mvn package`,
`go build`, `npm ci`, `pip install -r requirements.txt`), which may not fit your project.
"""
START_LINES = """start: node server.js        # starts your server; it must keep running
port: 8080                   # the port it listens on (PORT is also set to this)"""
RUN_LINES = """run: python3 main.py         # runs your program once: reads stdin, writes stdout"""


def task_section(language: str, test_mode: str) -> str:
    """Instructions appended to TASK.md when the grader has to start or run the candidate's code."""
    # Only the HTTP and input/output test types need the candidate's help to run their code. With
    # "Any language" and a test command, install and build are detected, so the candidate is not asked.
    if test_mode not in ("http", "io"):
        return ""
    extra = START_LINES if test_mode == "http" else RUN_LINES
    return RUN_SECTION.replace("{extra}", extra)
