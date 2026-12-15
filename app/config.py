"""Settings for the AI workspace engine, read from the environment."""
from functools import lru_cache
from typing import Dict

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AIWS_", extra="ignore")

    # Shared with Aaptor's ai-dev-workspace-service, which is the only caller of /engine/v1/workspaces.
    engine_key: str

    # Where candidates' browsers open the IDE, e.g. http://localhost:8090
    public_base_url: str = "http://localhost:8090"

    # Base workspace image (JavaScript, TypeScript, Python). Other languages use
    # f"{workspace_image_prefix}-{language}:{workspace_image_tag}", built from workspace/languages/.
    workspace_image: str = "docker.io/aaptor/aiws-workspace:dev"
    workspace_image_prefix: str = "docker.io/aaptor/aiws-workspace"
    workspace_image_tag: str = "dev"
    # Semgrep, gitleaks, npm audit and pip-audit for the evaluation's security scan (scanner/).
    scanner_image: str = "docker.io/aaptor/aiws-scanner:dev"
    # Runs the admin's Playwright tests for "browser" test mode (built from playwright/).
    playwright_image: str = "docker.io/aaptor/aiws-playwright:dev"
    # SonarQube for the quality step. An empty admin password turns the step off.
    sonar_url: str = "http://aiws-sonarqube:9000"
    sonar_container: str = "aiws-sonarqube"
    sonar_admin_password: str = ""
    # Built-in profile made the default for every language that has it. "Sonar way core" (SonarQube's
    # own default) leaves out most maintainability rules, such as complexity and unused code.
    sonar_quality_profile: str = "Sonar way comprehensive"
    # Memory for the scanner's JVM. Without a cap it sizes itself from the 3 GB container limit.
    sonar_scanner_java_opts: str = "-Xmx512m -XX:+UseSerialGC"
    sonar_scanner_image: str = (
        "docker.io/sonarsource/sonar-scanner-cli@sha256:8bb84373f00346f9a579adb7ccb2999f8cd050ab7167fa9ae08a16069de03c84"  # CLI 8.5.0
    )
    # Containers the engine attaches to each workspace's private network.
    gateway_container: str = "aiws-gateway"
    litellm_container: str = "aiws-litellm"
    squid_container: str = "aiws-squid"

    # LiteLLM, as the engine reaches it and as the workspace reaches it.
    litellm_url: str = "http://aiws-litellm:4000"
    litellm_master_key: str
    # LiteLLM model names (litellm/config.yaml). agent_model is Claude, used unless an attempt asks
    # for Qwen; agent_model_qwen is Qwen3 Coder on Bedrock, only when qwen_enabled is true (it needs
    # AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY in .env).
    agent_model: str = "aiws-agent"
    agent_model_qwen: str = "aiws-agent-qwen"
    qwen_enabled: bool = False

    redis_url: str = "redis://aiws-redis:6379/0"
    # Snapshots of finished workspaces.
    data_dir: str = "/data"
    # The gateway as workspaces reach it, for the Aaptor extension's calls to the engine.
    workspace_api_url: str = "http://aiws-gateway"

    # Workspaces are finished by the engine itself this long after their end time, in case the
    # Aaptor service never asks; and when no browser has been connected for idle_minutes.
    grace_minutes: int = 10
    idle_minutes: int = 30
    # How long a finished workspace's volume, saved files, events and prompt log stay on the engine.
    # Aaptor copies the files within seconds of finishing; this is only a safety margin.
    retention_hours: float = 24
    # Evaluations run at the same time; more wait their turn.
    max_parallel_evaluations: int = 2
    # HTTP API tests and input/output cases (test_mode http/io) are built but off for now.
    http_io_tests: bool = False
    litellm_db_container: str = "aiws-litellm-db"
    # Container limits.
    cpus: float = 2.0
    memory: str = "3g"
    pids_limit: int = 512
    home_tmpfs: str = "1g"


# Toolchains a test can ask for. "general" is the base image; "any" has every toolchain, for tests
# where the candidate picks the stack.
LANGUAGES = ("general", "java", "go", "dotnet", "rust", "cpp", "php", "ruby", "any")
# How hidden tests run: the admin's command; the admin's tests against the candidate's running server
# (aaptor.yml start/port); or input/output cases fed to the candidate's program (aaptor.yml run).
TEST_MODES = ("command", "http", "io", "browser")


def image_for(language: str) -> str:
    s = get_settings()
    if not language or language == "general":
        return s.workspace_image
    return f"{s.workspace_image_prefix}-{language}:{s.workspace_image_tag}"


def proxy_env() -> Dict[str, str]:
    """Environment that sends a container's downloads through Squid. Most tools read HTTP(S)_PROXY;
    Maven's settings.xml and Gradle's init script read AIWS_PROXY_HOST and AIWS_PROXY_PORT, and
    GRADLE_OPTS covers the Gradle client itself."""
    s = get_settings()
    proxy = f"http://{s.squid_container}:3128"
    java = (f"-Dhttp.proxyHost={s.squid_container} -Dhttp.proxyPort=3128 -Dhttps.proxyHost={s.squid_container} "
            "-Dhttps.proxyPort=3128 -Dhttp.nonProxyHosts=localhost|127.0.0.1")
    return {"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
            "AIWS_PROXY_HOST": s.squid_container, "AIWS_PROXY_PORT": "3128", "GRADLE_OPTS": java}


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
