"""Runs a submission's security scan and hidden tests.

Each evaluation gets its own volume and private network, and every step runs in a fresh container
with the same limits as a workspace:

* security scan, from the scanner image, with the project mounted read-only and before the hidden
  tests are added: Semgrep and gitleaks with no network, then the dependency audit (npm audit,
  pip-audit, OSV-Scanner for the other ecosystems) through Squid;
* install: from the test's language image (the same one the candidate worked in), reaching nothing
  but Squid's package registries; packages land in project/ or /home/coder/work/.cache on the volume;
* build: same image, no network;
* quality check, after the build so compiled languages have their classes, with the hidden test
  files left out: SonarScanner (read-only, on a network with only SonarQube) for the languages
  SonarQube analyses, or the language's own linter (aiws-lint) for Rust, C/C++, Ruby and .NET;
* test: same image, no network.

The submitted project and the hidden tests are copied into the volume before anything runs. The
test step's JUnit XML report, if the admin's test command writes one, gives a result per test;
without it the test command's exit code decides.
"""
import html
import io
import json
import logging
import shlex
import tarfile
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

import docker
from docker.errors import APIError, NotFound
from docker.types import Mount

from app import detect, sonar
from app.docker_manager import tmpfs_owner
from app.config import get_settings, image_for, proxy_env

log = logging.getLogger(__name__)
LABEL = "aaptor.aiws.eval"
WORK = "/home/coder/work"
PROJECT = f"{WORK}/project"
OUTPUT_TAIL = 6000
MAX_REPORT_BYTES = 5 * 1024 * 1024
MAX_CASES = 500


def names(eval_id: str) -> Dict[str, str]:
    return {"network": f"aiws-evnet-{eval_id}", "sonar_network": f"aiws-evsq-{eval_id}",
            "volume": f"aiws-evvol-{eval_id}", "tests_volume": f"aiws-evtv-{eval_id}", "prefix": f"aiws-ev-{eval_id}"}


def _client() -> docker.DockerClient:
    return docker.from_env()


SCAN_MARKER = "@@AIWS_SCAN@@"
SCAN_ROOT = "/scan"
# Points off the security score per finding, by where it comes from and how bad it is. Dependency
# findings weigh less (the candidate may have inherited them from the starter) and are capped.
CODE_WEIGHTS = {"high": 15, "medium": 6, "low": 1}
DEP_WEIGHTS = {"high": 5, "medium": 2, "low": 0.5}
DEP_CAP = 30
# Quality points per SonarQube issue that affects maintainability or reliability (security issues
# are left to the security score), plus up to 15 for duplicated lines above 3%.
QUALITY_WEIGHTS = {"blocker": 10, "high": 5, "medium": 2, "low": 0.5, "info": 0}
QUALITY_LINES = 200
SONAR_EXCLUSIONS = ",".join(f"**/{d}/**" for d in (
    "node_modules", ".git", ".venv", "venv", "__pycache__", "dist", "build", ".next", "coverage", "test-results",
    "target", "obj", "bin", "vendor", ".gradle", ".mvn"))
# Languages SonarQube Community Build does not analyse; their own linters run instead.
LINT_MARKER = "@@AIWS_LINT@@"
JAVA_CLASS_DIRS = ("*/target/classes", "*/build/classes/java/main", "*/build/classes/kotlin/main")


def _container(client, eval_id: str, step: str, command: Optional[str], network: Optional[str], scan: Optional[str] = None,
               language: str = "general", volume: Optional[str] = None, network_mode: Optional[str] = None,
               image: Optional[str] = None):
    """A step container. With scan ("code" or "deps") it runs the scanner image on a read-only view
    of the volume instead of a shell command in the workspace image. volume mounts another of the
    evaluation's volumes (the hidden tests) at /home/coder/work; network_mode "container:<id>" shares
    another container's network (and so its localhost) without sharing its files."""
    s = get_settings()
    n = names(eval_id)
    env: Dict[str, str] = {"HOME": "/home/coder", "CI": "true"}
    if network:
        env.update(proxy_env())
    if scan:
        image, entrypoint, cmd = s.scanner_image, None, [scan, f"{SCAN_ROOT}/project"]
        env["HOME"] = "/home/scan"
        mounts = [Mount(target=SCAN_ROOT, source=n["volume"], type="volume", read_only=True)]
        # pip-audit runs its resolver venv from /tmp, so /tmp may execute here (it is still a tmpfs
        # in a container with no capabilities and a read-only root).
        tmpfs = {"/home/scan": f"size=256m,{tmpfs_owner(client)},mode=0755", "/tmp": "size=1g,mode=1777,exec"}
    else:
        image, entrypoint = image or image_for(language), ["sh", "-c"]
        cmd = [f"cd {PROJECT} && {command}" if command else "true"]
        mounts = [Mount(target=WORK, source=volume or n["volume"], type="volume")]
        # The candidate's code already runs from the volume, so a noexec /tmp protects nothing here,
        # and some toolchains run binaries from it (go test builds its test binary in /tmp).
        tmpfs = {"/home/coder": f"size=1g,{tmpfs_owner(client)},mode=0755", "/tmp": "size=1g,mode=1777,exec"}
    return client.containers.create(
        image,
        name=f"{n['prefix']}-{step}",
        labels={LABEL: eval_id},
        entrypoint=entrypoint,
        command=cmd,
        user="1000:1000",
        working_dir=WORK if not scan else SCAN_ROOT,
        environment=env,
        network=network if network else None,
        network_mode=network_mode or (None if network else "none"),
        mounts=mounts,
        tmpfs=tmpfs,
        read_only=True,
        cap_drop=["ALL"],
        security_opt=["no-new-privileges:true"],
        nano_cpus=int(s.cpus * 1e9),
        mem_limit=s.memory,
        memswap_limit=s.memory,
        pids_limit=s.pids_limit,
    )


def _run_step(client, eval_id: str, step: str, command: Optional[str], timeout: int, network: Optional[str],
              scan: Optional[str] = None, language: str = "general", keep_output: bool = False,
              volume: Optional[str] = None, network_mode: Optional[str] = None,
              image: Optional[str] = None) -> Dict[str, Any]:
    started = time.time()
    c = _container(client, eval_id, step, command, network, scan, language, volume, network_mode, image)
    timed_out = False
    try:
        c.start()
        try:
            exit_code = c.wait(timeout=timeout).get("StatusCode")
        except Exception:  # noqa: BLE001  (the Docker client raises a read timeout)
            timed_out = True
            with _quiet():
                c.kill()
            exit_code = None
        output = c.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
    finally:
        with _quiet():
            c.remove(force=True)
    result = {
        "name": step,
        "command": command,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_s": round(time.time() - started, 1),
        "ok": exit_code == 0 and not timed_out,
        "output_tail": output[-OUTPUT_TAIL:],
    }
    if scan or keep_output:
        result["output"] = output  # a JSON result line can be longer than the tail
    return result


class _quiet:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return exc[0] is not None and issubclass(exc[0], (APIError, NotFound))


def _read_reports(client, eval_id: str, path: str, volume: Optional[str] = None) -> List[bytes]:
    """The report file at path, or every .xml / .trx file under it when it is a folder (Maven's
    target/surefire-reports, Gradle's build/test-results/test). Empty when there is nothing."""
    c = _container(client, eval_id, "read", None, None, volume=volume)
    try:
        stream, stat = c.get_archive(f"{PROJECT}/{path.strip('/')}")
        data = b""
        for chunk in stream:
            data += chunk
            if len(data) > MAX_REPORT_BYTES * 4:
                return []
        out = []
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            files = [m for m in tar.getmembers() if m.isfile() and m.size <= MAX_REPORT_BYTES]
            if len(files) > 1 or (files and files[0].name.count("/")):
                files = [m for m in files if m.name.lower().endswith((".xml", ".trx"))]
            for m in files[:200]:
                f = tar.extractfile(m)
                if f:
                    out.append(f.read())
        return out
    except NotFound:
        return []
    finally:
        with _quiet():
            c.remove(force=True)


def merge_reports(parsed: List[Dict[str, Any]]) -> Dict[str, Any]:
    cases = [c for p in parsed for c in p["cases"]]
    keys = ("total", "passed", "failed", "errors", "skipped")
    return {**{k: sum(p[k] for p in parsed) for k in keys}, "cases": cases[:MAX_CASES]}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _trx_cases(root) -> List[Dict[str, Any]]:
    """Test results from a Visual Studio TRX report (dotnet test --logger trx)."""
    cases = []
    outcomes = {"passed": "passed", "failed": "failed", "error": "error", "timeout": "error", "aborted": "error",
                "notexecuted": "skipped", "inconclusive": "skipped", "pending": "skipped"}
    for el in root.iter():
        if _local(el.tag) != "UnitTestResult":
            continue
        message = ""
        for sub in el.iter():
            if _local(sub.tag) == "Message" and sub.text:
                message = sub.text.strip()[:1500]
                break
        dur = el.get("duration") or "0:0:0"
        try:
            h, m, sec = dur.split(":")
            seconds = int(h) * 3600 + int(m) * 60 + float(sec)
        except ValueError:
            seconds = 0.0
        name = el.get("testName", "")
        cases.append({"name": name, "group": name.rsplit(".", 1)[0] if "." in name else "",
                      "outcome": outcomes.get((el.get("outcome") or "").lower(), "error"),
                      "time_s": round(seconds, 3), "message": message})
    return cases


def parse_junit(xml_bytes: bytes) -> Dict[str, Any]:
    """Counts and per-test results from a JUnit XML report (or a .NET TRX report)."""
    root = ET.fromstring(xml_bytes)
    cases: List[Dict[str, Any]] = _trx_cases(root) if _local(root.tag) == "TestRun" else []
    for tc in ([] if cases or _local(root.tag) == "TestRun" else root.iter("testcase")):
        outcome, message = "passed", ""
        for tag in ("failure", "error", "skipped"):
            el = tc.find(tag)
            if el is not None:
                outcome = {"failure": "failed", "error": "error", "skipped": "skipped"}[tag]
                message = html.unescape((el.get("message") or el.text or "").strip())[:1500]
                break
        cases.append({
            "name": tc.get("name", ""),
            "group": tc.get("classname", ""),
            "outcome": outcome,
            "time_s": float(tc.get("time") or 0),
            "message": message,
        })
    count = lambda o: sum(1 for c in cases if c["outcome"] == o)  # noqa: E731
    return {
        "total": len(cases),
        "passed": count("passed"),
        "failed": count("failed"),
        "errors": count("error"),
        "skipped": count("skipped"),
        "cases": cases[:MAX_CASES],
    }


def _score(steps: List[Dict[str, Any]], tests: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """0-100 for "does it work": share of hidden tests passed, or the test command's exit code."""
    for st in steps:
        if st["name"] in ("install", "build") and not st["ok"]:
            return {"works": 0, "basis": f"{st['name']} failed"}
    test_step = next((st for st in steps if st["name"] == "test"), None)
    counted = (tests or {}).get("total", 0) - (tests or {}).get("skipped", 0)
    if tests and counted > 0:
        return {"works": round(100 * tests["passed"] / counted), "basis": "hidden tests passed"}
    if test_step:
        return {"works": 100 if test_step["ok"] else 0, "basis": "test command exit code"}
    return {"works": None, "basis": "no test command"}


def _scan(client, eval_id: str, mode: str, timeout: int, network: Optional[str]) -> Dict[str, Any]:
    """Runs one scanner mode and returns {"tools": [...], "findings": [...]}."""
    step = _run_step(client, eval_id, f"scan-{mode}", None, timeout, network, scan=mode)
    line = next((ln for ln in reversed(step["output"].splitlines()) if ln.startswith(SCAN_MARKER)), None)
    if line:
        try:
            return json.loads(line[len(SCAN_MARKER):])
        except ValueError:
            pass
    why = "timed out" if step["timed_out"] else f"exit {step['exit_code']}: {step['output_tail'][-300:]}"
    names_ = ["semgrep", "gitleaks"] if mode == "code" else ["npm-audit", "pip-audit", "osv-scanner"]
    return {"tools": [{"name": t, "ok": False, "skipped": None, "duration_s": step["duration_s"], "error": why}
                      for t in names_], "findings": []}


def security_score(findings: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> Dict[str, Any]:
    if tools and all(not t["ok"] for t in tools):
        return {"security": None, "basis": "the security scan could not run"}
    code = sum(CODE_WEIGHTS.get(f["severity"], 1) for f in findings if f["tool"] in ("semgrep", "gitleaks"))
    deps = min(DEP_CAP, sum(DEP_WEIGHTS.get(f["severity"], 0.5) for f in findings
                            if f["tool"] in ("npm-audit", "pip-audit", "osv-scanner")))
    score = max(0, round(100 - code - deps))
    failed = [t["name"] for t in tools if not t["ok"]]
    basis = "100 minus points per finding (code: high 15, medium 6, low 1; dependencies: high 5, medium 2, low 0.5, at most 30)"
    if failed:
        basis += f"; did not run: {', '.join(failed)}"
    return {"security": score, "basis": basis}


def _security(client, eval_id: str, spec: Dict[str, Any], network: str) -> Dict[str, Any]:
    timeout = int(spec.get("security_timeout", 300))
    code = _scan(client, eval_id, "code", timeout, None)
    deps = _scan(client, eval_id, "deps", timeout, network)
    tools = code["tools"] + deps["tools"]
    findings = code["findings"] + deps["findings"]
    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: (order.get(f["severity"], 3), f["tool"], f.get("file") or "", f.get("line") or 0))
    counts = {k: sum(1 for f in findings if f["severity"] == k) for k in ("high", "medium", "low")}
    return {"tools": tools, "findings": findings, "counts": counts,
            "truncated": bool(code.get("truncated") or deps.get("truncated")),
            "score": security_score(findings, tools)}


def quality_score(measures: Dict[str, Any], issues: List[Dict[str, Any]]) -> Dict[str, Any]:
    points = sum(QUALITY_WEIGHTS.get(i["severity"], 0.5) for i in issues
                 if set(i["qualities"]) & {"maintainability", "reliability"})
    # Judge bigger projects per 200 lines, so size alone does not sink the score.
    lines = float(measures.get("ncloc") or 0)
    points *= QUALITY_LINES / max(lines, QUALITY_LINES)
    dup = float(measures.get("duplicated_lines_density") or 0)
    points += min(15.0, max(0.0, dup - 3))
    return {
        "quality": max(0, round(100 - points)),
        "basis": "100 minus points per maintainability or reliability issue (blocker 10, high 5, medium 2, "
                 f"low 0.5; per {QUALITY_LINES} lines for bigger projects) and per % of duplicated lines above 3 "
                 "(at most 15)",
    }


def _java_args(client, eval_id: str, spec: Dict[str, Any]) -> List[str]:
    """SonarJava needs compiled classes: finds the build's class folders (or an empty one) and the
    downloaded jars, as the scanner sees them under /scan."""
    find = " -o ".join(f"-path '{p}'" for p in JAVA_CLASS_DIRS)
    step = _run_step(client, eval_id, "find-classes", f"mkdir -p {WORK}/.aiws-empty-classes && "
                     f"find . -path ./.git -prune -o -type d \\( {find} \\) -print",
                     60, None, language=spec.get("language", "general"), keep_output=True)
    dirs = [ln.strip()[2:] for ln in step["output"].splitlines() if ln.strip().startswith("./")]
    binaries = ",".join(f"{SCAN_ROOT}/project/{d}" for d in dirs) or f"{SCAN_ROOT}/.aiws-empty-classes"
    libraries = f"{SCAN_ROOT}/.cache/m2/repository/**/*.jar,{SCAN_ROOT}/.cache/gradle/caches/modules-2/**/*.jar"
    return [f"-Dsonar.java.binaries={binaries}", f"-Dsonar.java.libraries={libraries}"]


def _lint(client, eval_id: str, spec: Dict[str, Any], hidden: List[str], mode: str, folder: str = "") -> Dict[str, Any]:
    """Quality for Rust, C/C++, Ruby and .NET: the language's own linter (aiws-lint <mode>) in the
    test's workspace image, run in the folder that holds that part of the project."""
    language = spec.get("language", "general")
    started = time.time()
    out: Dict[str, Any] = {"ok": False, "error": None, "duration_s": 0.0, "tool": mode, "measures": {}, "issues": [],
                           "issues_total": 0, "score": {"quality": None, "basis": ""}}
    cmd = f"cd {shlex.quote(folder)} && aiws-lint {mode}" if folder else f"aiws-lint {mode}"
    step = _run_step(client, eval_id, "quality", cmd, int(spec.get("quality_timeout", 600)), None,
                     language=language, keep_output=True)
    out["duration_s"] = round(time.time() - started, 1)
    line = next((ln for ln in reversed(step["output"].splitlines()) if ln.startswith(LINT_MARKER)), None)
    if not line:
        out["error"] = "the linter timed out" if step["timed_out"] else f"the linter did not report: {step['output_tail'][-300:]}"
        return out
    res = json.loads(line[len(LINT_MARKER):])
    hidden_set = set(hidden)
    issues = []
    for i in res.get("issues", []):
        if folder and i.get("file"):
            i["file"] = f"{folder}/{i['file']}"
        if i.get("file") not in hidden_set:
            issues.append(i)
    out.update(tool=res.get("tool"), measures={"ncloc": res.get("ncloc", 0), "files": res.get("files", 0)},
               issues=issues, issues_total=len(issues), ok=bool(res.get("ok")), error=res.get("error"))
    if out["ok"]:
        score = quality_score(out["measures"], issues)
        score["basis"] = f"{res.get('tool')}: " + score["basis"]
        out["score"] = score
    return out


def _quality(client, eval_id: str, spec: Dict[str, Any], hidden: Optional[List[str]] = None,
             found: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    """Code quality for every part of the project: SonarQube for the languages it analyses, and the
    language's own linter for C#, Rust, C/C++ and Ruby, merged into one result. A React frontend next
    to a .NET backend gets both. Files that came from the hidden tests are left out."""
    hidden = hidden or []
    found = found or []
    language = spec.get("language", "general")
    parts = []
    if detect.wants_sonar(found, language):
        java = language == "java" or any(f["stack"] in ("maven", "gradle") for f in found)
        parts.append(_sonar(client, eval_id, spec, hidden, java))
    for mode, folder in detect.lint_targets(found, language):
        # A single-language image has only its own linter; "any" has all of them.
        if language == "any" or mode == language:
            parts.append(_lint(client, eval_id, spec, hidden, mode, folder))
    if len(parts) == 1:
        return parts[0]
    return merge_quality(parts)


def merge_quality(parts: List[Dict[str, Any]]) -> Dict[str, Any]:
    done = [p for p in parts if p["ok"]]
    out: Dict[str, Any] = {"ok": bool(done), "duration_s": round(sum(p.get("duration_s") or 0 for p in parts), 1),
                           "tool": " + ".join(str(p.get("tool")) for p in parts), "measures": {}, "issues": [],
                           "issues_total": 0, "score": {"quality": None, "basis": ""},
                           "parts": [{k: p.get(k) for k in ("tool", "ok", "error", "issues_total", "score")} for p in parts]}
    errors = [f"{p.get('tool')}: {p['error']}" for p in parts if p.get("error")]
    out["error"] = "; ".join(errors) or (None if done else "no part of the quality check ran")
    if not done:
        return out
    order = {"blocker": 0, "high": 1, "medium": 2, "low": 3}
    for p in done:
        out["issues"].extend(p["issues"])
        out["issues_total"] += p.get("issues_total") or len(p["issues"])
        for k, v in (p.get("measures") or {}).items():
            out["measures"].setdefault(k, v)
    # SonarQube does not count lines of C#, Rust, C/C++ or Ruby, so the parts' line counts add up.
    out["measures"]["ncloc"] = sum(float((p.get("measures") or {}).get("ncloc") or 0) for p in done)
    out["issues"].sort(key=lambda i: (order.get(i.get("severity"), 4), i.get("file") or "", i.get("line") or 0))
    score = quality_score(out["measures"], out["issues"])
    score["basis"] = " + ".join(str(p.get("tool")) for p in done) + ": " + score["basis"]
    out["score"] = score
    return out


def _sonar(client, eval_id: str, spec: Dict[str, Any], hidden: List[str], java: bool) -> Dict[str, Any]:
    """SonarScanner on the project; measures and issues from SonarQube."""
    s = get_settings()
    n = names(eval_id)
    out: Dict[str, Any] = {"ok": False, "error": None, "duration_s": 0.0, "tool": "SonarQube", "measures": {},
                           "issues": [], "issues_total": 0, "score": {"quality": None, "basis": ""}}
    if not sonar.enabled():
        out["error"] = "SonarQube is not configured on the engine"
        return out
    started = time.time()
    try:
        extra = _java_args(client, eval_id, spec) if java else []
        exclusions = ",".join([SONAR_EXCLUSIONS, *hidden])
        token = sonar.create_project(eval_id)
        net = client.networks.create(n["sonar_network"], driver="bridge", internal=True, labels={LABEL: eval_id})
        try:
            net.connect(s.sonar_container)
            key = sonar.project_key(eval_id)
            c = client.containers.create(
                s.sonar_scanner_image,
                name=f"{n['prefix']}-quality",
                labels={LABEL: eval_id},
                command=[
                    f"-Dsonar.projectKey={key}",
                    f"-Dsonar.projectBaseDir={SCAN_ROOT}/project",
                    "-Dsonar.sources=.",
                    f"-Dsonar.exclusions={exclusions}",
                    *extra,
                    "-Dsonar.working.directory=/tmp/.scannerwork",
                    "-Dsonar.scm.disabled=true",
                    "-Dsonar.scanner.skipJreProvisioning=true",
                    "-Dsonar.python.version=3",
                ],
                user="1000:1000",
                working_dir="/tmp",
                environment={"SONAR_HOST_URL": s.sonar_url, "SONAR_TOKEN": token, "SONAR_USER_HOME": "/tmp/.sonar",
                             "HOME": "/tmp", "SONAR_SCANNER_JAVA_OPTS": s.sonar_scanner_java_opts},
                network=n["sonar_network"],
                mounts=[Mount(target=SCAN_ROOT, source=n["volume"], type="volume", read_only=True)],
                tmpfs={"/tmp": "size=2g,mode=1777,exec"},
                read_only=True,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                nano_cpus=int(s.cpus * 1e9),
                mem_limit=s.memory,
                memswap_limit=s.memory,
                pids_limit=s.pids_limit,
            )
            timed_out = False
            try:
                c.start()
                try:
                    code = c.wait(timeout=int(spec.get("quality_timeout", 600))).get("StatusCode")
                except Exception:  # noqa: BLE001  (read timeout)
                    timed_out = True
                    with _quiet():
                        c.kill()
                    code = None
                logs = c.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
            finally:
                with _quiet():
                    c.remove(force=True)
        finally:
            with _quiet():
                net.disconnect(s.sonar_container, force=True)
            with _quiet():
                net.remove()
        if timed_out or code != 0:
            errors = [ln for ln in logs.splitlines() if "ERROR" in ln][-5:]
            out["error"] = "SonarScanner timed out" if timed_out else (
                f"SonarScanner exit {code}: " + (" | ".join(errors) or logs[-400:]))[:800]
            return out
        sonar.wait_for_analysis(eval_id, 300)
        res = sonar.results(eval_id)
        out.update(res, ok=True, score=quality_score(res["measures"], res["issues"]))
        return out
    except Exception as e:  # noqa: BLE001  (the quality step must not fail the whole evaluation)
        log.exception("evaluation %s: quality step failed", eval_id)
        out["error"] = str(e)[:500]
        return out
    finally:
        out["duration_s"] = round(time.time() - started, 1)
        with _quiet_any():
            sonar.delete_project(eval_id)


class _quiet_any:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if exc[0] is not None and issubclass(exc[0], Exception):
            log.warning("ignored: %s", exc[1])
            return True
        return False


IO_CASE_SUFFIX = {".in": "input", ".out": "expected", ".args": "args"}
HTTP_TEST = "aiws-pytest -q -p no:cacheprovider --junitxml=test-results/junit.xml hidden-tests"
MAX_IO_OUTPUT = 1_048_576
VENV = '[ -d .venv/bin ] && export PATH="$PWD/.venv/bin:$PATH"; '


def test_command(spec: Dict[str, Any]) -> str:
    """The test step's command in "command" mode (the hidden tests sit in the project)."""
    return (spec.get("test_command") or "").strip()


def _prefixed_tar(tar_bytes: bytes, prefix: str) -> bytes:
    """The same files under prefix/ (put_archive needs an existing target folder)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as src, tarfile.open(fileobj=out, mode="w") as dst:
        top = tarfile.TarInfo(prefix)
        top.type, top.mode, top.uid, top.gid = tarfile.DIRTYPE, 0o755, 1000, 1000
        dst.addfile(top)
        for m in src.getmembers():
            name = m.name[2:] if m.name.startswith("./") else m.name
            m.name = f"{prefix}/{name}"
            dst.addfile(m, src.extractfile(m) if m.isfile() else None)
    return out.getvalue()


def _put(client, eval_id: str, step: str, tar_bytes: bytes, volume: Optional[str] = None) -> None:
    c = _container(client, eval_id, step, None, None, volume=volume)
    try:
        c.put_archive(WORK, tar_bytes)
    finally:
        with _quiet():
            c.remove(force=True)


BROWSER_TEST = "aiws-playwright hidden-tests"
# Serves a built single-page app: files as they are, and index.html for client-side routes.
SPA_SERVER = """import functools, http.server, mimetypes, os, sys
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/javascript", ".js")
root = os.path.abspath(sys.argv[1])
class H(http.server.SimpleHTTPRequestHandler):
    def send_head(self):
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        if not os.path.exists(self.translate_path(path)) and "." not in os.path.basename(path):
            self.path = "/index.html"
        return super().send_head()
    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\\n" % (self.command, self.path))
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), functools.partial(H, directory=root)).serve_forever()
"""


def browser_start(p: Dict[str, Any]) -> Tuple[str, str]:
    """How to serve the candidate's frontend, and a description of it. A start command from the
    test or the candidate's aaptor.yml wins; otherwise the engine serves the build output (dist/,
    build/, out/), a plain index.html, a Next.js app with next start, or runs npm start."""
    if p.get("start"):
        return p["start"], p["start"]
    folder = next((s["dir"] for s in p.get("stacks", []) if s.get("stack") == "node" and s.get("dir")), "")
    cd = f"cd {shlex.quote(folder)} && " if folder else ""
    script = (
        f"{cd}export HOST=127.0.0.1 BROWSER=none; "
        "if [ -f package.json ] && grep -q '\"next\"' package.json && [ -d .next ]; then "
        'echo "aiws: next start"; exec npx --no-install next start -p "$PORT" -H 127.0.0.1; fi; '
        "site=; for d in dist build out; do [ -d \"$d\" ] && site=$(find \"$d\" -maxdepth 3 -name index.html | "
        "awk '{ print length, $0 }' | sort -n | head -1 | cut -d' ' -f2-) && [ -n \"$site\" ] && break; done; "
        '[ -z "$site" ] && [ -f index.html ] && site=index.html; '
        'if [ -n "$site" ]; then dir=$(dirname "$site"); echo "aiws: serving $dir"; '
        f"exec python3 - \"$dir\" <<'AIWS_PY'\n{SPA_SERVER}AIWS_PY\nfi; "
        "if [ -f package.json ] && grep -q '\"start\"' package.json; then echo \"aiws: npm start\"; exec npm start; fi; "
        'echo "Nothing to serve: no dist/, build/ or out/ folder with an index.html, no index.html, and no start script."; exit 3'
    )
    where = f" in {folder}/" if folder else ""
    return script, f"serve the frontend{where} (build output, index.html, next start or npm start)"


def _http_tests(client, eval_id: str, spec: Dict[str, Any], p: Dict[str, Any], hidden_tar: Optional[bytes],
                notes: List[str], browser: bool = False) -> Dict[str, Any]:
    """HTTP API tests (or, with browser, Playwright tests) with the hidden tests out of the candidate's reach.

    The candidate's server runs in one container (their project, no network). The admin's tests run
    in a second container from the base image, with the hidden tests on a separate volume, sharing
    only the server's network namespace: the tests reach it at 127.0.0.1:PORT, and the server has no
    way to read the test files."""
    n = names(eval_id)
    language = spec.get("language", "general")
    started = time.time()
    port = int(p["port"])
    start, shown = browser_start(p) if browser else (p["start"], p["start"])
    kind = "browser" if browser else "HTTP"
    result = {"name": "test", "command": f"{shown}  (on port {port}; tests in a separate container)",
              "exit_code": None, "timed_out": False, "duration_s": 0.0, "ok": False, "output_tail": ""}
    if not start:
        notes.append("No 'start:' line in the candidate's aaptor.yml, so the server could not be started.")
        result["output_tail"] = "No start command: the candidate's aaptor.yml needs start: and port:."
        return result
    client.volumes.create(n["tests_volume"], labels={LABEL: eval_id})
    if hidden_tar:
        _put(client, eval_id, "load-tests", _prefixed_tar(hidden_tar, "project"), n["tests_volume"])
    app = _container(client, eval_id, "app", f"export PORT={port}; {VENV}{start}", None, language=language)
    try:
        app.start()
        ready, deadline = False, time.time() + int(spec.get("startup_timeout", 90))
        probe = ["python3", "-c", f"import socket; socket.create_connection(('127.0.0.1', {port}), 0.5)"]
        while time.time() < deadline:
            app.reload()
            if app.status != "running":
                break
            if app.exec_run(probe, user="1000:1000").exit_code == 0:
                ready = True
                break
            time.sleep(0.5)
        if not ready:
            logs = app.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
            why = "exited" if app.status != "running" else f"did not listen on port {port} in time"
            notes.append(f"The candidate's {'app' if browser else 'server'} {why}, so the {kind} tests could not run.")
            result.update(exit_code=97, duration_s=round(time.time() - started, 1),
                          output_tail=(f"The server {why}.\n--- server output ---\n" + logs)[-OUTPUT_TAIL:])
            return result
        cmd = (spec.get("test_command") or "").strip() or (BROWSER_TEST if browser else HTTP_TEST)
        url = f"http://127.0.0.1:{port}"
        step = _run_step(client, eval_id, "tests", f"export APP_URL={url} AIWS_APP_URL={url}; {cmd}",
                         int(spec.get("test_timeout", 300)), None, language="general",
                         volume=n["tests_volume"], network_mode=f"container:{app.id}",
                         image=get_settings().playwright_image if browser else None)
        logs = app.logs(stdout=True, stderr=True, tail=40).decode("utf-8", errors="replace")
        step.update(name="test", command=result["command"],
                    output_tail=(step["output_tail"] + "\n--- server output (last lines) ---\n" + logs)[-OUTPUT_TAIL:],
                    duration_s=round(time.time() - started, 1))
        return step
    finally:
        with _quiet():
            app.remove(force=True)


def io_cases(hidden_tar: Optional[bytes], folder: str = "io-cases") -> Dict[str, Dict[str, bytes]]:
    """name -> {"input", "expected", "args"} from the hidden tests: folder/name.in + name.out (+ name.args),
    or folder/name/input + expected (+ args). Only cases with an expected output count."""
    cases: Dict[str, Dict[str, bytes]] = {}
    if not hidden_tar:
        return cases
    with tarfile.open(fileobj=io.BytesIO(hidden_tar)) as tar:
        for m in tar.getmembers():
            name = m.name[2:] if m.name.startswith("./") else m.name
            if not m.isfile() or not name.startswith(folder + "/"):
                continue
            rel = name[len(folder) + 1:]
            stem, dot, ext = rel.rpartition(".")
            data = tar.extractfile(m).read()
            if dot and f".{ext}" in IO_CASE_SUFFIX:
                cases.setdefault(stem, {})[IO_CASE_SUFFIX[f".{ext}"]] = data
            elif rel.rsplit("/", 1)[-1] in ("input", "expected", "args") and "/" in rel:
                case, _, kind = rel.rpartition("/")
                cases.setdefault(case, {})[kind] = data
    return {k: v for k, v in sorted(cases.items()) if "expected" in v}


def _norm(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").split("\n")).rstrip("\n")


def _first_diff(got: str, want: str) -> str:
    g, w = got.split("\n"), want.split("\n")
    for i in range(max(len(g), len(w))):
        a = g[i] if i < len(g) else "<no line>"
        b = w[i] if i < len(w) else "<no line>"
        if a != b:
            return f"line {i + 1}: expected {b[:200]!r}, got {a[:200]!r}"
    return "output differs"


def _io_tests(client, eval_id: str, spec: Dict[str, Any], p: Dict[str, Any], hidden_tar: Optional[bytes],
              notes: List[str]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Input/output cases with the expected outputs out of the candidate's reach.

    The expected outputs stay in the engine. The candidate's program runs in a container that holds
    only their project; for each case the engine writes that case's input (and arguments) into it,
    runs the program, and compares what it printed."""
    language = spec.get("language", "general")
    started = time.time()
    per_case = float(spec.get("io_case_timeout", 10))
    cases = io_cases(hidden_tar)
    result = {"name": "test", "command": f"{p['run']}  (input/output cases, run by the engine)",
              "exit_code": None, "timed_out": False, "duration_s": 0.0, "ok": False, "output_tail": ""}
    if not p["run"]:
        notes.append("No 'run:' line in the candidate's aaptor.yml, so the input/output cases could not run the program.")
        result["output_tail"] = "No run command: the candidate's aaptor.yml needs run:."
        return result, None
    if not cases:
        notes.append("The hidden tests have no input/output cases (io-cases/name.in and name.out).")
        result["output_tail"] = "No cases found under io-cases/."
        return result, None
    box = _container(client, eval_id, "io", "sleep infinity", None, language=language)
    lines, out_cases = [], []
    deadline = started + int(spec.get("test_timeout", 300))
    try:
        box.start()
        for name, c in cases.items():
            if time.time() > deadline:
                out_cases.append({"name": name, "group": "io", "outcome": "error", "time_s": 0.0,
                                  "message": "not run: the test time limit was reached"})
                continue
            payload = io.BytesIO()
            with tarfile.open(fileobj=payload, mode="w") as t:
                d = tarfile.TarInfo(".aiws-io")
                d.type, d.mode, d.uid, d.gid = tarfile.DIRTYPE, 0o755, 1000, 1000
                t.addfile(d)
                ti = tarfile.TarInfo(".aiws-io/input")
                data = c.get("input", b"")
                ti.size, ti.mode, ti.uid, ti.gid = len(data), 0o644, 1000, 1000
                t.addfile(ti, io.BytesIO(data))
            box.put_archive(WORK, payload.getvalue())
            args = c.get("args", b"").decode("utf-8", errors="replace").strip()
            argv = " ".join(shlex.quote(a) for a in shlex.split(args)) if args else ""
            run_cmd = f"{p['run']} {argv}".strip()
            script = (f"cd {PROJECT}; {VENV}timeout -k 2 {per_case:g} sh -c {shlex.quote(run_cmd)} "
                      f"< {WORK}/.aiws-io/input > /tmp/aiws-out 2> /tmp/aiws-err; rc=$?; "
                      f"head -c {MAX_IO_OUTPUT} /tmp/aiws-out; printf '\\n@@AIWS_RC=%s' $rc")
            t0 = time.time()
            res = box.exec_run(["sh", "-c", script], user="1000:1000")
            raw = res.output.decode("utf-8", errors="replace")
            body, _, rc_text = raw.rpartition("\n@@AIWS_RC=")
            rc = int(rc_text) if rc_text.strip().isdigit() else -1
            got, want = _norm(body), _norm(c["expected"].decode("utf-8", errors="replace"))
            if rc in (124, 137):
                outcome, msg = "failed", f"took longer than {per_case:g}s"
            elif rc != 0:
                err = box.exec_run(["sh", "-c", "tail -c 1500 /tmp/aiws-err"], user="1000:1000").output
                outcome, msg = "error", f"exited with code {rc}: {err.decode('utf-8', errors='replace')}"
            elif got == want:
                outcome, msg = "passed", ""
            else:
                outcome, msg = "failed", _first_diff(got, want)
            out_cases.append({"name": name, "group": "io", "outcome": outcome, "time_s": round(time.time() - t0, 3),
                              "message": msg[:1000]})
            lines.append(f"{'PASS' if outcome == 'passed' else 'FAIL'} {name}" + (f"  {msg[:300]}" if msg else ""))
    finally:
        with _quiet():
            box.remove(force=True)
    count = lambda o: sum(1 for x in out_cases if x["outcome"] == o)  # noqa: E731
    tests = {"total": len(out_cases), "passed": count("passed"), "failed": count("failed"), "errors": count("error"),
             "skipped": 0, "cases": out_cases[:MAX_CASES]}
    lines.append(f"{tests['passed']}/{tests['total']} cases passed")
    result.update(exit_code=0 if tests["passed"] == tests["total"] else 1, ok=tests["passed"] == tests["total"],
                  duration_s=round(time.time() - started, 1), output_tail="\n".join(lines)[-OUTPUT_TAIL:])
    return result, tests


def run(eval_id: str, spec: Dict[str, Any], snapshot_targz: bytes, hidden_tar: Optional[bytes]) -> Dict[str, Any]:
    """Runs install, build and test for one submission and returns the report."""
    s = get_settings()
    client = _client()
    n = names(eval_id)
    labels = {LABEL: eval_id}
    report: Dict[str, Any] = {"steps": [], "tests": None, "security": None, "quality": None, "notes": []}
    net = client.networks.create(n["network"], driver="bridge", internal=True, labels=labels)
    try:
        net.connect(s.squid_container)
        client.volumes.create(n["volume"], labels=labels)

        loader = _container(client, eval_id, "load", None, None)
        try:
            loader.put_archive(WORK, snapshot_targz)
        finally:
            with _quiet():
                loader.remove(force=True)

        # The scan sees only the candidate's project: it runs before the hidden tests are added.
        if spec.get("security_scan", True):
            report["security"] = _security(client, eval_id, spec, n["network"])
            log.info("evaluation %s: security %s", eval_id, report["security"]["score"])

        # HTTP and input/output tests keep the hidden tests out of the candidate's project and
        # containers (see _http_tests and _io_tests); unit tests in "command" mode have to sit in it.
        mode = spec.get("test_mode", "command")
        isolated = mode in ("http", "io", "browser")
        hidden: List[str] = []
        if hidden_tar and not isolated:
            with tarfile.open(fileobj=io.BytesIO(hidden_tar)) as t:
                hidden = [m.name[2:] if m.name.startswith("./") else m.name for m in t.getmembers() if m.isfile()]
        if hidden_tar and not isolated:
            loader = _container(client, eval_id, "load-tests", None, None)
            try:
                loader.put_archive(PROJECT, hidden_tar)
            finally:
                with _quiet():
                    loader.remove(force=True)

        language = spec.get("language", "general")
        # What the candidate's project is and how to run it: admin commands, aaptor.yml, or detection.
        p = detect.plan(spec, detect.project_files(snapshot_targz))
        report["detected"] = {"stacks": [{k: s_[k] for k in ("stack", "dir", "label")} for s_ in p["stacks"]],
                              "aaptor_yml": p["aaptor_yml"], "sources": p["sources"],
                              "commands": {k: p[k] for k in ("install", "build", "start", "run")},
                              "port": p["port"] if spec.get("test_mode") == "http" else None}
        test_cmd = "(isolated)" if isolated else test_command(spec)
        if mode in ("http", "browser") and not (spec.get("report_path") or "").strip():
            spec = {**spec, "report_path": "test-results/junit.xml"}
        plan = [
            ("install", p["install"], spec.get("install_timeout", 600), n["network"]),
            ("build", p["build"], spec.get("build_timeout", 300), None),
            ("quality", None, None, None),
            ("test", test_cmd, spec.get("test_timeout", 300), None),
        ]
        stopped = False
        for step, command, timeout, network in plan:
            if step == "quality":
                # After the build (Java needs its classes), even when install or build failed.
                if spec.get("quality_check", True):
                    report["quality"] = _quality(client, eval_id, spec, hidden, p["stacks"])
                    log.info("evaluation %s: quality %s", eval_id, report["quality"]["score"])
                    if not report["quality"]["ok"]:
                        report["notes"].append(f"Quality check did not run: {report['quality']['error']}")
                continue
            if not command or stopped:
                continue
            if step == "test" and mode in ("http", "browser"):
                result = _http_tests(client, eval_id, spec, p, hidden_tar, report["notes"], browser=mode == "browser")
            elif step == "test" and mode == "io":
                result, report["tests"] = _io_tests(client, eval_id, spec, p, hidden_tar, report["notes"])
            else:
                result = _run_step(client, eval_id, step, command, int(timeout), network, language=language)
            report["steps"].append(result)
            log.info("evaluation %s: %s exit %s in %ss", eval_id, step, result["exit_code"], result["duration_s"])
            if step in ("install", "build") and not result["ok"]:
                report["notes"].append(f"Stopped: {step} failed, so later steps did not run.")
                stopped = True

        report_path = (spec.get("report_path") or "").strip()
        if report_path and mode != "io" and any(st["name"] == "test" for st in report["steps"]):
            raws = _read_reports(client, eval_id, report_path, n["tests_volume"] if mode in ("http", "browser") else None)
            parsed = []
            for raw in raws:
                try:
                    parsed.append(parse_junit(raw))
                except ET.ParseError as e:
                    report["notes"].append(f"A test report under {report_path} is not valid JUnit/TRX XML: {e}")
            if parsed:
                report["tests"] = merge_reports(parsed)
            elif not raws:
                report["notes"].append(f"No test report at {report_path}; scored by the test command's exit code.")
        report["score"] = _score(report["steps"], report["tests"])
        if report["security"]:
            report["score"]["security"] = report["security"]["score"]["security"]
            report["score"]["security_basis"] = report["security"]["score"]["basis"]
        if report["quality"]:
            report["score"]["quality"] = report["quality"]["score"]["quality"]
            report["score"]["quality_basis"] = report["quality"]["score"]["basis"]
        return report
    finally:
        cleanup(eval_id)


def cleanup(eval_id: str) -> None:
    """Removes an evaluation's containers, network and volume."""
    client = _client()
    n = names(eval_id)
    for c in client.containers.list(all=True, filters={"label": f"{LABEL}={eval_id}"}):
        with _quiet():
            c.remove(force=True)
    for net_name, attached in ((n["network"], get_settings().squid_container),
                               (n["sonar_network"], get_settings().sonar_container)):
        with _quiet():
            net = client.networks.get(net_name)
            with _quiet():
                net.disconnect(attached, force=True)
            net.remove()
    for vol in (n["volume"], n["tests_volume"]):
        with _quiet():
            client.volumes.get(vol).remove(force=True)


def leftover_ids() -> List[str]:
    client = _client()
    ids = {c.labels.get(LABEL) for c in client.containers.list(all=True, filters={"label": LABEL})}
    ids |= {(net.attrs.get("Labels") or {}).get(LABEL) for net in client.networks.list(filters={"label": LABEL})}
    ids |= {(v.attrs.get("Labels") or {}).get(LABEL) for v in client.volumes.list(filters={"label": LABEL})}
    return sorted(i for i in ids if i)
