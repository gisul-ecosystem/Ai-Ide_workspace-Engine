#!/usr/bin/env python3
"""Input/output tests: runs the candidate's program once per case and compares what it prints.

    aiws-io-test [--cases DIR] [--junit FILE] [--timeout SECONDS]

The program is the shell command in $AIWS_RUN (from the candidate's aaptor.yml "run:" line), run
in the project folder. Cases, in DIR (default io-cases), either flat or one folder per case:

    io-cases/sum-small.in      stdin            io-cases/sum-small/input      stdin
    io-cases/sum-small.out     expected stdout  io-cases/sum-small/expected   expected stdout
    io-cases/sum-small.args    arguments (opt)  io-cases/sum-small/args       arguments (opt)

Output matches when it is equal after trimming spaces at line ends and blank lines at the end.
Writes a JUnit XML report and exits 1 if any case failed.
"""
import argparse
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr


def load_cases(root: Path):
    cases = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix in (".in", ".out", ".args"):
            name = str(p.relative_to(root).with_suffix(""))
            cases.setdefault(name, {})[{".in": "input", ".out": "expected", ".args": "args"}[p.suffix]] = p
        elif p.name in ("input", "expected", "args"):
            name = str(p.parent.relative_to(root))
            cases.setdefault(name, {})[p.name] = p
    return {n: c for n, c in sorted(cases.items()) if "expected" in c}


def norm(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").split("\n")).rstrip("\n")


def first_diff(got: str, want: str) -> str:
    g, w = got.split("\n"), want.split("\n")
    for i in range(max(len(g), len(w))):
        a = g[i] if i < len(g) else "<no line>"
        b = w[i] if i < len(w) else "<no line>"
        if a != b:
            return f"line {i + 1}: expected {b[:200]!r}, got {a[:200]!r}"
    return "output differs"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", default="io-cases")
    ap.add_argument("--junit", default="test-results/junit.xml")
    ap.add_argument("--timeout", type=float, default=10)
    a = ap.parse_args()
    run = os.environ.get("AIWS_RUN", "").strip()
    if not run:
        print("aiws-io-test: no program to run. Add a 'run:' line to aaptor.yml in the project root.")
        sys.exit(2)
    root = Path(a.cases)
    cases = load_cases(root) if root.is_dir() else {}
    if not cases:
        print(f"aiws-io-test: no cases with expected output under {root}/")
        sys.exit(2)
    results = []
    for name, c in cases.items():
        stdin = c["input"].read_bytes() if "input" in c else b""
        args = c["args"].read_text().strip() if "args" in c else ""
        cmd = f"{run} {' '.join(shlex.quote(x) for x in shlex.split(args))}" if args else run
        want = norm(c["expected"].read_text(errors="replace"))
        started = time.time()
        try:
            p = subprocess.run(cmd, shell=True, input=stdin, capture_output=True, timeout=a.timeout)
            got = norm(p.stdout.decode("utf-8", errors="replace"))
            if p.returncode != 0:
                status, msg = "error", f"exited with code {p.returncode}: {p.stderr.decode(errors='replace')[-500:]}"
            elif got == want:
                status, msg = "passed", ""
            else:
                status, msg = "failed", first_diff(got, want)
        except subprocess.TimeoutExpired:
            status, msg = "failed", f"took longer than {a.timeout:g}s"
        results.append((name, status, msg, time.time() - started))
        print(f"{'PASS' if status == 'passed' else 'FAIL'} {name}" + (f"  {msg}" if msg else ""))
    failed = sum(1 for r in results if r[1] == "failed")
    errors = sum(1 for r in results if r[1] == "error")
    out = Path(a.junit)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = [f'<testsuite name="io-cases" tests="{len(results)}" failures="{failed}" errors="{errors}">']
    for name, status, msg, secs in results:
        lines.append(f'  <testcase classname="io" name={quoteattr(name)} time="{secs:.3f}">')
        if status == "failed":
            lines.append(f"    <failure message={quoteattr(msg[:500])}>{escape(msg)}</failure>")
        elif status == "error":
            lines.append(f"    <error message={quoteattr(msg[:500])}>{escape(msg)}</error>")
        lines.append("  </testcase>")
    lines.append("</testsuite>")
    out.write_text("\n".join(lines) + "\n")
    print(f"{len(results) - failed - errors}/{len(results)} cases passed")
    sys.exit(1 if failed or errors else 0)


if __name__ == "__main__":
    main()
