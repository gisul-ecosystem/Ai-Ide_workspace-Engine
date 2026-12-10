"""Security scan of one submission. Runs inside the aiws-scanner image.

    scan.py code <project>   Semgrep with Aaptor's rules, and gitleaks for secrets. No network needed.
    scan.py deps <project>   npm audit, pip-audit, and OSV-Scanner for the other ecosystems. Needs
                             the registries and api.osv.dev (through Squid).

The project is mounted read-only; anything a tool has to write goes to /tmp. The result is printed
as one JSON line after MARKER so the engine can find it in the container log:

    {"tools": [{name, ok, skipped, duration_s, error}], "findings": [{tool, rule, severity, file,
     line, message, package?, fix?}]}

severity is high, medium or low. Secret values are redacted by gitleaks and never printed.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

MARKER = "@@AIWS_SCAN@@"
RULES = "/opt/aiws-scan/rules"
MAX_FINDINGS = 300
SKIP_DIRS = ["node_modules", ".git", ".venv", "venv", "__pycache__", "dist", "build", ".next", "coverage",
             "target", "obj", "bin", "vendor", ".gradle", ".cache", ".ruby-lsp"]
# npm audit and pip-audit already cover these; OSV-Scanner reports the rest.
OSV_SKIP_ECOSYSTEMS = {"npm", "PyPI"}
GITLEAKS_CONFIG = """
[extend]
useDefault = true

[[allowlists]]
description = "dependencies, build output and lock files"
paths = [
  '''(^|/)(node_modules|\\.git|\\.venv|venv|__pycache__|dist|build|\\.next|coverage|target|obj|vendor|\\.gradle|\\.cache)/''',
  '''(^|/)(package-lock\\.json|yarn\\.lock|pnpm-lock\\.yaml|poetry\\.lock|Cargo\\.lock|composer\\.lock|Gemfile\\.lock|go\\.sum|packages\\.lock\\.json)$''',
]
"""


def run(cmd, cwd=None, timeout=240, env=None):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)


def tool(name, fn, *args):
    started = time.time()
    entry = {"name": name, "ok": True, "skipped": None, "duration_s": 0.0, "error": None}
    findings = []
    try:
        result = fn(*args)
        if isinstance(result, str):
            entry["skipped"] = result
        else:
            findings = result
    except subprocess.TimeoutExpired:
        entry.update(ok=False, error="timed out")
    except Exception as e:  # noqa: BLE001  (one broken tool must not hide the others)
        entry.update(ok=False, error=str(e)[:500])
    entry["duration_s"] = round(time.time() - started, 1)
    return entry, findings


def rel(path, project):
    try:
        return str(Path(path).resolve().relative_to(Path(project).resolve()))
    except ValueError:
        return str(path)


# --- code -----------------------------------------------------------------------------------------

def _lines(path, start, end):
    """The matched source lines (Semgrep without a login no longer returns them)."""
    if not start:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return ""
    end = min(end or start, start + 4)
    return "\n".join(lines[start - 1:end]).strip()[:300]


def semgrep(project):
    env = {k: v for k, v in os.environ.items() if k != "SEMGREP_IN_DOCKER"}
    cmd = ["semgrep", "scan", "--config", RULES, "--json", "--metrics=off", "--disable-version-check",
           "--no-git-ignore", "--timeout", "30", "--max-target-bytes", "1000000", "--quiet"]
    for d in SKIP_DIRS:
        cmd += ["--exclude", d]
    p = run(cmd + [project], env=env)
    if p.returncode not in (0, 1):
        raise RuntimeError((p.stderr or p.stdout).strip()[-500:] or f"exit {p.returncode}")
    data = json.loads(p.stdout)
    level = {"ERROR": "high", "WARNING": "medium", "INFO": "low"}
    out = []
    for r in data.get("results", []):
        extra = r.get("extra", {})
        out.append({
            "tool": "semgrep",
            "rule": r.get("check_id", "").split(".")[-1],
            "severity": level.get(extra.get("severity"), "low"),
            "file": rel(r.get("path", ""), project),
            "line": r.get("start", {}).get("line"),
            "message": extra.get("message", ""),
            "code": _lines(r.get("path", ""), r.get("start", {}).get("line"), r.get("end", {}).get("line")),
        })
    return out


def gitleaks(project):
    Path("/tmp/gitleaks.toml").write_text(GITLEAKS_CONFIG)
    p = run(["gitleaks", "dir", project, "--config", "/tmp/gitleaks.toml", "--report-format", "json",
             "--report-path", "/tmp/gitleaks.json", "--redact", "--no-banner", "--exit-code", "0",
             "--log-level", "error", "--max-target-megabytes", "2"])
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[-500:] or f"exit {p.returncode}")
    data = json.loads(Path("/tmp/gitleaks.json").read_text() or "[]")
    return [{
        "tool": "gitleaks",
        "rule": f.get("RuleID", ""),
        "severity": "high",
        "file": rel(f.get("File", ""), project),
        "line": f.get("StartLine"),
        "message": f"Possible secret in the code: {(f.get('Description') or f.get('RuleID', '')).rstrip('. ')}. "
                   "Keep secrets in environment variables.",
    } for f in data]


# --- dependencies ---------------------------------------------------------------------------------

def npm_audit(project):
    if not (Path(project) / "package.json").is_file():
        return "no package.json"
    work = Path("/tmp/npm-audit")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    for name in ("package.json", "package-lock.json", "npm-shrinkwrap.json"):
        if (Path(project) / name).is_file():
            shutil.copy(Path(project) / name, work / name)
    if not any((work / n).is_file() for n in ("package-lock.json", "npm-shrinkwrap.json")):
        p = run(["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=work)
        if p.returncode != 0:
            raise RuntimeError("could not resolve dependencies: " + (p.stderr or p.stdout).strip()[-400:])
    p = run(["npm", "audit", "--json"], cwd=work)
    data = json.loads(p.stdout or "{}")
    if "error" in data:
        raise RuntimeError(str(data["error"].get("summary") or data["error"])[:400])
    level = {"critical": "high", "high": "high", "moderate": "medium", "low": "low", "info": "low"}
    out = []
    for name, v in (data.get("vulnerabilities") or {}).items():
        titles = [x.get("title") for x in v.get("via", []) if isinstance(x, dict) and x.get("title")]
        fix = v.get("fixAvailable")
        out.append({
            "tool": "npm-audit",
            "rule": name,
            "severity": level.get(v.get("severity"), "low"),
            "file": "package.json",
            "line": None,
            "package": f"{name} {v.get('range', '')}".strip(),
            "message": "; ".join(titles[:3]) or f"Depends on a vulnerable package ({', '.join(str(x) for x in v.get('via', [])[:3])})",
            "fix": (f"update to {fix['name']} {fix['version']}" if isinstance(fix, dict)
                    else "a fix is available" if fix else "no fix available"),
            "direct": bool(v.get("isDirect")),
        })
    return out


def _version_key(v):
    return [int(x) if x.isdigit() else 0 for x in v.replace("-", ".").split(".")]


def pip_audit(project):
    reqs = sorted(Path(project).glob("requirements*.txt"))
    if not reqs:
        return "no requirements.txt"
    cmd = ["pip-audit", "--format", "json", "--progress-spinner", "off", "--cache-dir", "/tmp/.pip-audit"]
    for r in reqs:
        cmd += ["-r", str(r)]
    p = run(cmd, timeout=400)
    if p.returncode not in (0, 1) or not p.stdout.strip():
        raise RuntimeError((p.stderr or p.stdout).strip()[-500:] or f"exit {p.returncode}")
    data = json.loads(p.stdout)
    out = []
    for dep in data.get("dependencies", []):
        vulns = dep.get("vulns") or []
        if not vulns:
            continue
        ids = [v.get("id", "") for v in vulns]
        fixes = sorted({f for v in vulns for f in (v.get("fix_versions") or [])}, key=_version_key)
        first = (vulns[0].get("description") or "").strip().splitlines()[0][:200] if vulns[0].get("description") else ""
        out.append({
            "tool": "pip-audit",
            "rule": dep.get("name", ""),
            "severity": "medium",
            "file": reqs[0].name if len(reqs) == 1 else "requirements",
            "line": None,
            "package": f"{dep.get('name')} {dep.get('version', '')}".strip(),
            "message": f"{len(vulns)} known vulnerabilit{'y' if len(vulns) == 1 else 'ies'} "
                       f"({', '.join(ids[:4])}{', ...' if len(ids) > 4 else ''}). {first}".strip(),
            "fix": f"update to {fixes[-1]} or later" if fixes else "no fix available",
        })
    return out


def _severity(score):
    try:
        s = float(score)
    except (TypeError, ValueError):
        return "medium"
    return "high" if s >= 7 else "medium" if s >= 4 else "low"


def osv(project):
    """Known vulnerabilities in Maven/Gradle, Go, NuGet, Cargo, Composer and RubyGems dependencies."""
    cmd = ["osv-scanner", "scan", "source", "--recursive", "--format", "json", "--allow-no-lockfiles"]
    for d in SKIP_DIRS:
        cmd += ["--experimental-exclude", f"g:**/{d}/**"]
    p = run(cmd + [project], timeout=400)
    if p.returncode == 128 or (p.returncode == 0 and not p.stdout.strip()):
        return "no supported dependency files"
    if p.returncode not in (0, 1) or not p.stdout.strip():
        raise RuntimeError((p.stderr or p.stdout).strip()[-500:] or f"exit {p.returncode}")
    data = json.loads(p.stdout)
    out = []
    for res in data.get("results") or []:
        path = rel(((res.get("source") or {}).get("path") or ""), project)
        for pkg in res.get("packages") or []:
            meta = pkg.get("package") or {}
            if meta.get("ecosystem") in OSV_SKIP_ECOSYSTEMS:
                continue
            groups = pkg.get("groups") or []
            vulns = pkg.get("vulnerabilities") or []
            if not vulns:
                continue
            ids = [g["ids"][0] for g in groups if g.get("ids")] or [v.get("id", "") for v in vulns]
            worst = max((float(g.get("max_severity") or 0) for g in groups if g.get("max_severity")), default=None)
            fixes = sorted({ev["fixed"] for v in vulns for a in v.get("affected") or []
                            if (a.get("package") or {}).get("name") == meta.get("name")
                            for r in a.get("ranges") or [] for ev in r.get("events") or [] if ev.get("fixed")},
                           key=_version_key)
            summary = next((v.get("summary") for v in vulns if v.get("summary")), "") or ""
            out.append({
                "tool": "osv-scanner",
                "rule": meta.get("name", ""),
                "severity": _severity(worst) if worst is not None else "medium",
                "file": path,
                "line": None,
                "package": f"{meta.get('name')} {meta.get('version', '')} ({meta.get('ecosystem')})".strip(),
                "message": f"{len(ids)} known vulnerabilit{'y' if len(ids) == 1 else 'ies'} "
                           f"({', '.join(ids[:4])}{', ...' if len(ids) > 4 else ''}). {summary[:200]}".strip(),
                "fix": f"update to {fixes[-1]} or later" if fixes else "no fix available",
            })
    return out


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("code", "deps"):
        print(__doc__, file=sys.stderr)
        return 2
    mode, project = sys.argv[1], sys.argv[2]
    plan = [("semgrep", semgrep), ("gitleaks", gitleaks)] if mode == "code" else [
        ("npm-audit", npm_audit), ("pip-audit", pip_audit), ("osv-scanner", osv)]
    tools, findings = [], []
    for name, fn in plan:
        entry, found = tool(name, fn, project)
        tools.append(entry)
        findings += found
    print(MARKER + json.dumps({"tools": tools, "findings": findings[:MAX_FINDINGS],
                               "truncated": len(findings) > MAX_FINDINGS}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
