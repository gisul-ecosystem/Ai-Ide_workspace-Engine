#!/usr/bin/env python3
"""Quality check for languages the engine's SonarQube does not analyse.

    aiws-lint rust|cpp|ruby|dotnet      (run from the project folder, with no network)

Runs the language's own linter and prints one line, "@@AIWS_LINT@@" followed by JSON:
{"tool", "ok", "error", "ncloc", "files", "issues": [{rule, severity, qualities, file, line, message}]}.
Severities use SonarQube's scale (blocker, high, medium, low) so the engine scores them the same way.
"""
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

MARK = "@@AIWS_LINT@@"
MAX_ISSUES = 500
EXTS = {
    "rust": (".rs",),
    "cpp": (".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"),
    "ruby": (".rb", ".rake"),
    "dotnet": (".cs", ".fs"),
}
SKIP = {".git", "node_modules", "target", "build", "obj", "bin", "vendor", ".cache", "test-results", ".gradle"}
COMMENT = re.compile(r"^\s*(//|#|/\*|\*|\*/)")


def source_files(root, exts):
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith(".")]
        for f in files:
            if f.endswith(exts):
                yield os.path.join(dirpath, f)


def ncloc(root, exts):
    lines = files = 0
    for path in source_files(root, exts):
        files += 1
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines += sum(1 for ln in fh if ln.strip() and not COMMENT.match(ln))
        except OSError:
            pass
    return lines, files


def rel(path, root="."):
    p = os.path.relpath(os.path.abspath(os.path.join(root, path)), os.path.abspath("."))
    return p.replace(os.sep, "/")


def run(cmd, timeout=900):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def issue(rule, severity, quality, file, line, message):
    return {"rule": rule, "severity": severity, "qualities": [quality], "file": file,
            "line": int(line) if str(line or "").isdigit() else None, "message": message.strip()[:500],
            "effort": None, "tags": []}


def rust():
    manifests = [os.path.dirname(p) or "." for p in source_files(".", ("Cargo.toml",))]
    if not manifests:
        return "clippy", [], "no Cargo.toml in the project"
    issues, errors = [], []
    # A workspace root covers its members, so lint only the top-most manifests.
    roots = sorted({m for m in manifests if not any(m != o and m.startswith(o.rstrip("/") + "/") for o in manifests)})
    for root in roots:
        p = run(["cargo", "clippy", "--offline", "--all-targets", "--message-format=json", "-q"], timeout=1200) \
            if root == "." else run(["cargo", "clippy", "--offline", "--all-targets", "--message-format=json", "-q",
                                     "--manifest-path", os.path.join(root, "Cargo.toml")], timeout=1200)
        seen = 0
        for ln in p.stdout.splitlines():
            try:
                m = json.loads(ln)
            except ValueError:
                continue
            if m.get("reason") != "compiler-message":
                continue
            seen += 1
            msg = m["message"]
            spans = [s for s in msg.get("spans") or [] if s.get("is_primary")]
            if not spans or msg.get("level") not in ("warning", "error"):
                continue
            code = (msg.get("code") or {}).get("code") or "rustc"
            # Errors (including clippy's deny-by-default correctness lints) break the build; the rest are
            # style, complexity and suspicious-pattern warnings.
            error = msg["level"] == "error"
            sev, quality = ("high", "reliability") if error else ("low", "maintainability")
            issues.append(issue(code, sev, quality, rel(spans[0]["file_name"], root), spans[0]["line_start"],
                                msg.get("message", "")))
        if p.returncode != 0 and not seen:
            errors.append((p.stderr or p.stdout)[-400:])
    return "clippy", issues, "; ".join(errors) or None


def cpp():
    p = run(["cppcheck", "--enable=warning,style,performance,portability", "--inline-suppr", "--xml",
             "--xml-version=2", "-q", "--suppress=missingIncludeSystem", "--suppress=missingInclude",
             "--suppress=unmatchedSuppression", "--suppress=checkersReport", "-j", "2",
             *sum((["-i", d] for d in SKIP), []), "."])
    try:
        root = ET.fromstring(p.stderr)
    except ET.ParseError:
        return "cppcheck", [], (p.stderr or p.stdout)[-400:] or f"cppcheck exit {p.returncode}"
    sev = {"error": "high", "warning": "medium", "style": "low", "performance": "low", "portability": "low"}
    issues = []
    for e in root.iter("error"):
        s = sev.get(e.get("severity"))
        loc = e.find("location")
        if not s or loc is None:
            continue
        quality = "reliability" if e.get("severity") in ("error", "warning") else "maintainability"
        issues.append(issue(e.get("id", ""), s, quality, rel(loc.get("file", "")), loc.get("line"), e.get("msg", "")))
    return "cppcheck", issues, None


def ruby():
    p = run(["rubocop", "--config", "/opt/aiws/rubocop.yml", "--format", "json", "--force-exclusion",
             "--cache", "false", "."])
    try:
        data = json.loads(p.stdout)
    except ValueError:
        return "rubocop", [], (p.stderr or p.stdout)[-400:] or f"rubocop exit {p.returncode}"
    sev = {"fatal": "high", "error": "high", "warning": "medium", "convention": "low", "refactor": "low"}
    issues = []
    for f in data.get("files", []):
        for o in f.get("offenses", []):
            cop = o.get("cop_name", "")
            quality = "reliability" if cop.startswith(("Lint/", "Security/")) else "maintainability"
            issues.append(issue(cop, sev.get(o.get("severity"), "low"), quality, rel(f["path"]),
                                (o.get("location") or {}).get("line"), o.get("message", "")))
    return "rubocop", issues, None


MSBUILD = re.compile(r"^\s*(?P<file>[^\s(][^(]*)\((?P<line>\d+),\d+(?:,\d+,\d+)?\): (?P<level>warning|error) (?P<code>[A-Z]+\d+): (?P<msg>.*?)(?: \[[^\]]*\])?$")


def dotnet():
    targets = sorted(source_files(".", (".sln", ".slnx")), key=len) or sorted(source_files(".", (".csproj", ".fsproj")), key=len)
    if not targets:
        return "dotnet analyzers", [], "no .sln or project file in the project"
    target = targets[0]
    p = run(["dotnet", "build", target, "--no-restore", "-nologo", "-v:q", "-clp:NoSummary",
             "-p:AnalysisLevel=latest-recommended", "-p:TreatWarningsAsErrors=false",
             "-p:RunAnalyzersDuringBuild=true", "-p:OutDir=/tmp/aiws-lint-out/"], timeout=1200)
    issues, seen = [], set()
    for ln in (p.stdout + "\n" + p.stderr).splitlines():
        m = MSBUILD.match(ln)
        if not m:
            continue
        key = (m["file"], m["line"], m["code"])
        if key in seen:
            continue
        seen.add(key)
        error = m["level"] == "error"
        compiler = m["code"].startswith(("CS", "FS"))
        sev = "high" if error else ("medium" if compiler else "low")
        quality = "reliability" if error or compiler else "maintainability"
        issues.append(issue(m["code"], sev, quality, rel(m["file"]), m["line"], m["msg"]))
    err = None
    if p.returncode != 0 and not issues:
        err = (p.stdout + p.stderr)[-400:] or f"dotnet build exit {p.returncode}"
    return "dotnet analyzers", issues, err


def main():
    lang = sys.argv[1] if len(sys.argv) > 1 else ""
    if lang not in EXTS:
        print(f"usage: aiws-lint {'|'.join(EXTS)}", file=sys.stderr)
        sys.exit(2)
    lines, files = ncloc(".", EXTS[lang])
    try:
        tool, issues, error = {"rust": rust, "cpp": cpp, "ruby": ruby, "dotnet": dotnet}[lang]()
    except (OSError, subprocess.TimeoutExpired) as e:
        tool, issues, error = lang, [], str(e)
    # The same warning can come from more than one build target (clippy checks the library and its tests).
    seen, unique = set(), []
    for i in issues:
        key = (i["rule"], i["file"], i["line"], i["message"])
        if key not in seen:
            seen.add(key)
            unique.append(i)
    issues = unique
    out = {"tool": tool, "ok": error is None or bool(issues), "error": error, "ncloc": lines, "files": files,
           "issues": issues[:MAX_ISSUES], "issues_total": len(issues)}
    print(MARK + json.dumps(out))


if __name__ == "__main__":
    main()
