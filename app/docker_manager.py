"""Starts and removes one isolated workspace container per attempt, with plain Docker.

Each attempt gets:
* its own internal network (no route to the internet or to other attempts), which the gateway,
  LiteLLM and Squid are attached to so the workspace can reach exactly those three;
* a named volume at /home/coder/work holding project/ (the candidate's folder) and .timeline.git
  (the auto-commit history), kept after the attempt ends so it can be scored;
* a container with a read-only root, no Linux capabilities, no privilege escalation, and CPU,
  memory and process limits.
"""
import logging
import re
from typing import Dict, List, Optional, Tuple

import docker
from docker.errors import APIError, NotFound
from docker.types import Mount

from app.config import get_settings, image_for, proxy_env

log = logging.getLogger(__name__)
LABEL = "aaptor.aiws.session"
WORK = "/home/coder/work"
# Left out of snapshots: installed packages and build output can be rebuilt from the project.
SNAPSHOT_EXCLUDES = ("node_modules", ".venv", "venv", "__pycache__", ".next", "dist", "build", ".cache",
                     "target", "obj", ".gradle", "vendor", ".ruby-lsp", "bin/Debug", "bin/Release", "*.class", "*.o")


def names(session_id: str) -> Dict[str, str]:
    return {
        "container": f"aiws-ws-{session_id}",
        "network": f"aiws-net-{session_id}",
        "volume": f"aiws-vol-{session_id}",
    }


def _client() -> docker.DockerClient:
    return docker.from_env()


_tmpfs_owner: Optional[str] = None


def tmpfs_owner(client: docker.DockerClient) -> str:
    """tmpfs options that make a mount owned by the container's user (uid 1000).

    Docker hands uid=/gid= to the kernel. Podman 4 rejects them ("unknown mount option") and has its
    own "U" option instead, which chowns the mount to the user the container runs as."""
    global _tmpfs_owner
    if _tmpfs_owner is None:
        try:
            components = client.version().get("Components") or []
            podman = any("podman" in str(c.get("Name", "")).lower() for c in components)
        except Exception:  # noqa: BLE001 - assume Docker if the engine can't say
            podman = False
        _tmpfs_owner = "U" if podman else "uid=1000,gid=1000"
    return _tmpfs_owner


def _shared_containers() -> List[str]:
    s = get_settings()
    return [s.gateway_container, s.litellm_container, s.squid_container]


def start(session_id: str, env: Dict[str, str], starter_tar: Optional[bytes], language: str = "general") -> Dict[str, str]:
    """Creates the attempt's network, volume and container, copies the starter in, then starts it."""
    s = get_settings()
    n = names(session_id)
    client = _client()
    labels = {LABEL: session_id}

    net = client.networks.create(n["network"], driver="bridge", internal=True, labels=labels)
    try:
        for shared in _shared_containers():
            net.connect(shared)
        client.volumes.create(n["volume"], labels=labels)

        no_proxy = f"{s.litellm_container},{s.gateway_container},localhost,127.0.0.1"
        container = client.containers.create(
            image_for(language),
            name=n["container"],
            hostname="workspace",
            labels=labels,
            network=n["network"],
            environment={
                **env,
                **proxy_env(),
                "NO_PROXY": no_proxy,
                "no_proxy": no_proxy,
            },
            mounts=[Mount(target=WORK, source=n["volume"], type="volume")],
            tmpfs={
                "/home/coder": f"size={s.home_tmpfs},{tmpfs_owner(client)},mode=0755",
                # exec: some toolchains run binaries from /tmp (go test, go run). The candidate can
                # already run anything from the project volume, so noexec would only break them.
                "/tmp": "size=1g,mode=1777,exec",
            },
            read_only=True,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            nano_cpus=int(s.cpus * 1e9),
            mem_limit=s.memory,
            memswap_limit=s.memory,
            pids_limit=s.pids_limit,
        )
        if starter_tar:
            container.put_archive(WORK, starter_tar)
        container.start()
        # The gateway proxies to this address, so it needs no container DNS (Podman's
        # aardvark-dns only answers on the networks a container joined at start).
        container.reload()
        nets = container.attrs.get("NetworkSettings", {}).get("Networks", {})
        ip = (nets.get(n["network"]) or {}).get("IPAddress", "")
    except Exception:
        stop(session_id, keep_volume=False)
        raise
    return {**n, "ip": ip} if ip else n


def stop(session_id: str, keep_volume: bool = True) -> None:
    """Removes the attempt's container and network. Errors for parts already gone are ignored."""
    n = names(session_id)
    client = _client()
    try:
        client.containers.get(n["container"]).remove(force=True)
    except NotFound:
        pass
    try:
        net = client.networks.get(n["network"])
        for shared in _shared_containers():
            try:
                net.disconnect(shared, force=True)
            except APIError:
                pass
        net.remove()
    except NotFound:
        pass
    if not keep_volume:
        try:
            client.volumes.get(n["volume"]).remove(force=True)
        except NotFound:
            pass


def remove_volume(session_id: str) -> None:
    try:
        _client().volumes.get(names(session_id)["volume"]).remove(force=True)
    except NotFound:
        pass


def all_volume_ids() -> List[str]:
    """Attempts that still have a volume, from Docker's labels."""
    vols = _client().volumes.list(filters={"label": LABEL})
    return sorted({(v.attrs.get("Labels") or {}).get(LABEL) for v in vols} - {None})


def purge_prompt_log(session_id: str) -> None:
    """Deletes the attempt's rows from LiteLLM's request log, which holds the full prompts and replies."""
    if not re.fullmatch(r"[0-9a-f]{12}", session_id):
        raise ValueError("bad workspace id")
    sql = f"""DELETE FROM "LiteLLM_SpendLogs" WHERE metadata->>'user_api_key_alias' = 'aiws-{session_id}'"""
    res = _client().containers.get(get_settings().litellm_db_container).exec_run(
        ["psql", "-U", "litellm", "-d", "litellm", "-v", "ON_ERROR_STOP=1", "-c", sql])
    if res.exit_code != 0:
        raise RuntimeError(res.output.decode(errors="replace")[-300:])


def purge_old_prompt_logs(hours: float) -> None:
    """Safety sweep: deletes every request log row older than `hours`, whichever key made it."""
    sql = f"""DELETE FROM "LiteLLM_SpendLogs" WHERE "startTime" < now() - interval '{float(hours)} hours'"""
    res = _client().containers.get(get_settings().litellm_db_container).exec_run(
        ["psql", "-U", "litellm", "-d", "litellm", "-v", "ON_ERROR_STOP=1", "-c", sql])
    if res.exit_code != 0:
        raise RuntimeError(res.output.decode(errors="replace")[-300:])


def running(session_id: str) -> bool:
    try:
        return _client().containers.get(names(session_id)["container"]).status == "running"
    except NotFound:
        return False


def all_session_ids() -> List[str]:
    """Attempts that still have a container or network, from Docker's labels."""
    client = _client()
    ids = {c.labels.get(LABEL) for c in client.containers.list(all=True, filters={"label": LABEL})}
    ids |= {net.attrs["Labels"].get(LABEL) for net in client.networks.list(filters={"label": LABEL})}
    return sorted(i for i in ids if i)


def _exec(container, cmd: List[str]) -> Tuple[int, bytes, bytes]:
    res = container.exec_run(cmd, user="coder", demux=True)
    out, err = res.output if isinstance(res.output, tuple) else (res.output, b"")
    return res.exit_code, out or b"", err or b""


def exec_in(session_id: str, cmd: List[str]) -> Tuple[int, bytes, bytes]:
    """Runs a command in the attempt's container as the workspace user. Returns (exit code, stdout, stderr)."""
    return _exec(_client().containers.get(names(session_id)["container"]), cmd)


def _tar_project(container) -> bytes:
    # GNU tar matches an unanchored --exclude name at any depth.
    excludes = [f"--exclude={d}" for d in SNAPSHOT_EXCLUDES]
    code, out, err = _exec(container, ["tar", "-czf", "-", "-C", WORK, *excludes, "project", ".timeline.git"])
    if code not in (0, 1):  # 1: a file changed while being read, which is fine for a snapshot
        raise RuntimeError(err.decode(errors="ignore")[:500] or f"tar exited {code}")
    return out


def snapshot(session_id: str) -> bytes:
    """A .tar.gz of project/ and .timeline.git, without installed packages and build output."""
    return _tar_project(_client().containers.get(names(session_id)["container"]))


def snapshot_from_volume(session_id: str, language: str = "general") -> bytes:
    """The same .tar.gz as snapshot(), read from the attempt's volume by a short-lived helper container.

    For a workspace whose container is no longer running (it exited, or a command killed code-server,
    its main process): commands cannot run in a stopped container, but the volume still holds
    project/ and .timeline.git. The helper mounts the volume read-only and has no network."""
    client = _client()
    name = f"aiws-snap-{session_id}"
    try:
        client.containers.get(name).remove(force=True)
    except NotFound:
        pass
    helper = client.containers.run(
        image_for(language),
        entrypoint=["sleep", "600"],
        name=name,
        user="coder",
        network_mode="none",
        mounts=[Mount(target=WORK, source=names(session_id)["volume"], type="volume", read_only=True)],
        read_only=True,
        cap_drop=["ALL"],
        security_opt=["no-new-privileges:true"],
        mem_limit="1g",
        detach=True,
    )
    try:
        return _tar_project(helper)
    finally:
        try:
            helper.remove(force=True)
        except Exception:  # noqa: BLE001 - the next call removes a leftover helper by name
            log.warning("could not remove snapshot helper %s", name)
