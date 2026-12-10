"""SonarQube for the evaluation quality step.

The engine is SonarQube's only admin. On first use it replaces the default admin password with
AIWS_SONAR_ADMIN_PASSWORD. Each evaluation gets its own private project (aiws-ev-<id>) and a
project analysis token that can do nothing but upload that one analysis; both are deleted as soon
as the results are read. sweep() removes any that a crash left behind.

Everything here is blocking; callers run it in a thread.
"""
import logging
import time
from typing import Any, Dict, Iterable, List, Optional

import httpx

from app.config import get_settings

log = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)  # the cleanup sweep calls SonarQube every minute
PROJECT_PREFIX = "aiws-ev-"
MAX_ISSUES = 500
MEASURES = [
    "ncloc", "files", "functions", "complexity", "cognitive_complexity", "duplicated_lines_density",
    "duplicated_blocks", "comment_lines_density", "sqale_index", "sqale_rating", "reliability_rating",
    "security_rating", "bugs", "vulnerabilities", "code_smells", "security_hotspots",
]


class SonarError(RuntimeError):
    pass


def enabled() -> bool:
    s = get_settings()
    return bool(s.sonar_url and s.sonar_admin_password)


def _client(password: Optional[str] = None) -> httpx.Client:
    s = get_settings()
    return httpx.Client(base_url=s.sonar_url.rstrip("/"), auth=("admin", password or s.sonar_admin_password), timeout=30)


def _check(resp: httpx.Response, what: str) -> httpx.Response:
    if resp.status_code >= 400:
        raise SonarError(f"SonarQube {what}: HTTP {resp.status_code} {resp.text[:300]}")
    return resp


def status() -> str:
    with httpx.Client(base_url=get_settings().sonar_url.rstrip("/"), timeout=10) as c:
        return c.get("/api/system/status").json().get("status", "UNKNOWN")


def wait_until_up(seconds: int = 300) -> None:
    deadline = time.time() + seconds
    last = "UNKNOWN"
    while time.time() < deadline:
        try:
            last = status()
            if last == "UP":
                return
        except httpx.HTTPError:
            last = "unreachable"
        time.sleep(3)
    raise SonarError(f"SonarQube is not ready ({last})")


def ensure_admin() -> None:
    """Makes sure the admin account uses our password, changing it from the default on first run."""
    with _client() as c:
        if c.get("/api/authentication/validate").json().get("valid"):
            return
    with _client("admin") as c:
        if not c.get("/api/authentication/validate").json().get("valid"):
            raise SonarError("SonarQube admin login failed with both the configured and the default password")
        _check(c.post("/api/users/change_password", data={
            "login": "admin", "previousPassword": "admin", "password": get_settings().sonar_admin_password}),
            "change admin password")
    log.info("SonarQube admin password set")


def ensure_profiles() -> List[str]:
    """Makes the configured built-in profile the default wherever a language has it."""
    name = get_settings().sonar_quality_profile
    changed = []
    with _client() as c:
        profiles = _check(c.get("/api/qualityprofiles/search"), "list profiles").json().get("profiles", [])
        for p in profiles:
            if p.get("name") == name and not p.get("isDefault"):
                _check(c.post("/api/qualityprofiles/set_default", data={"language": p["language"], "qualityProfile": name}),
                       "set default profile")
                changed.append(p["language"])
    if changed:
        log.info("SonarQube default profile is now %r for %s", name, ", ".join(changed))
    return changed


def project_key(eval_id: str) -> str:
    return f"{PROJECT_PREFIX}{eval_id}"


def create_project(eval_id: str) -> str:
    """Creates the evaluation's private project and returns an analysis token for it alone."""
    key = project_key(eval_id)
    with _client() as c:
        _check(c.post("/api/projects/create", data={"project": key, "name": key, "visibility": "private"}),
               "create project")
        r = _check(c.post("/api/user_tokens/generate", data={
            "name": key, "type": "PROJECT_ANALYSIS_TOKEN", "projectKey": key}), "create token")
        return r.json()["token"]


def wait_for_analysis(eval_id: str, seconds: int) -> None:
    """Waits until SonarQube has processed the uploaded analysis."""
    key = project_key(eval_id)
    deadline = time.time() + seconds
    with _client() as c:
        while time.time() < deadline:
            r = _check(c.get("/api/ce/activity", params={"component": key, "onlyCurrents": "true"}), "task status")
            tasks = r.json().get("tasks", [])
            if tasks:
                st = tasks[0].get("status")
                if st == "SUCCESS":
                    return
                if st in ("FAILED", "CANCELED"):
                    raise SonarError(f"SonarQube could not process the analysis: {tasks[0].get('errorMessage', st)}")
            time.sleep(2)
    raise SonarError("SonarQube did not finish processing the analysis in time")


def results(eval_id: str) -> Dict[str, Any]:
    key = project_key(eval_id)
    with _client() as c:
        m = _check(c.get("/api/measures/component", params={"component": key, "metricKeys": ",".join(MEASURES)}),
                   "measures").json()
        measures = {x["metric"]: _num(x.get("value")) for x in m.get("component", {}).get("measures", [])}
        issues: List[Dict[str, Any]] = []
        page, total = 1, 0
        while len(issues) < MAX_ISSUES:
            r = _check(c.get("/api/issues/search", params={
                "components": key, "ps": 100, "p": page, "issueStatuses": "OPEN,CONFIRMED"}), "issues").json()
            total = r.get("paging", {}).get("total", r.get("total", 0))
            for i in r.get("issues", []):
                issues.append(_issue(i, key))
            if page * 100 >= total or not r.get("issues"):
                break
            page += 1
    return {"measures": measures, "issues": issues[:MAX_ISSUES], "issues_total": total}


def _num(v: Any) -> Any:
    try:
        f = float(v)
        return int(f) if f.is_integer() else round(f, 2)
    except (TypeError, ValueError):
        return v


SEVERITY_ORDER = ["BLOCKER", "HIGH", "MEDIUM", "LOW", "INFO"]
LEGACY = {"BLOCKER": "BLOCKER", "CRITICAL": "HIGH", "MAJOR": "MEDIUM", "MINOR": "LOW", "INFO": "INFO"}


def _issue(i: Dict[str, Any], key: str) -> Dict[str, Any]:
    impacts = i.get("impacts") or []
    sevs = [x.get("severity") for x in impacts if x.get("severity")] or [LEGACY.get(i.get("severity", ""), "LOW")]
    severity = min(sevs, key=lambda s: SEVERITY_ORDER.index(s) if s in SEVERITY_ORDER else 99)
    qualities = sorted({x.get("softwareQuality") for x in impacts if x.get("softwareQuality")}) or [
        {"BUG": "RELIABILITY", "VULNERABILITY": "SECURITY"}.get(i.get("type", ""), "MAINTAINABILITY")]
    comp = i.get("component", "")
    return {
        "rule": i.get("rule", ""),
        "severity": severity.lower(),
        "qualities": [q.lower() for q in qualities],
        "file": comp[len(key) + 1:] if comp.startswith(key + ":") else comp,
        "line": i.get("line"),
        "message": i.get("message", "")[:500],
        "effort": i.get("effort") or i.get("debt"),
        "tags": i.get("tags", [])[:5],
    }


def delete_project(eval_id: str) -> None:
    key = project_key(eval_id)
    with _client() as c:
        c.post("/api/user_tokens/revoke", data={"name": key})
        r = c.post("/api/projects/delete", data={"project": key})
        if r.status_code not in (204, 200, 404):
            raise SonarError(f"SonarQube delete project: HTTP {r.status_code}")


def sweep(keep: Iterable[str]) -> int:
    """Deletes evaluation projects and tokens that are not in keep (evaluation ids still running)."""
    keep_keys = {project_key(e) for e in keep}
    removed = 0
    with _client() as c:
        projects = _check(c.get("/api/projects/search", params={"q": PROJECT_PREFIX, "ps": 500}), "list projects").json()
        for p in projects.get("components", []):
            k = p.get("key", "")
            if k.startswith(PROJECT_PREFIX) and k not in keep_keys:
                c.post("/api/projects/delete", data={"project": k})
                removed += 1
        tokens = _check(c.get("/api/user_tokens/search", params={"login": "admin"}), "list tokens").json()
        for t in tokens.get("userTokens", []):
            n = t.get("name", "")
            if n.startswith(PROJECT_PREFIX) and n not in keep_keys:
                c.post("/api/user_tokens/revoke", data={"name": n})
    return removed
