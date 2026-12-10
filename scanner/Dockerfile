# Security scanner for evaluations: Semgrep (code), gitleaks (secrets), npm audit, pip-audit and
# OSV-Scanner (dependencies of every other ecosystem: Maven, Gradle, Go, NuGet, Cargo, Composer,
# RubyGems). One throwaway container of this image runs per scan, as uid 1000 with a read-only
# root and the submission mounted read-only. The code scan has no network; the dependency audit
# reaches only the registries and OSV through Squid.
#   docker build -t aaptor/aiws-scanner:dev scanner
FROM docker.io/zricethezav/gitleaks:v8.28.0 AS gitleaks
FROM ghcr.io/google/osv-scanner:v2.7.1 AS osv

FROM docker.io/semgrep/semgrep:1.187.0
USER root
RUN apk add --no-cache nodejs npm \
    && python3 -m venv /opt/pip-audit && /opt/pip-audit/bin/pip install --no-cache-dir pip-audit==2.9.0 \
    && ln -s /opt/pip-audit/bin/pip-audit /usr/local/bin/pip-audit \
    && mkdir -p /home/scan && chown 1000:1000 /home/scan
COPY --from=gitleaks /usr/bin/gitleaks /usr/local/bin/gitleaks
COPY --from=osv /osv-scanner /usr/local/bin/osv-scanner
COPY rules /opt/aiws-scan/rules
COPY scan.py /opt/aiws-scan/scan.py
ENV SEMGREP_SEND_METRICS=off \
    SEMGREP_ENABLE_VERSION_CHECK=0 \
    npm_config_cache=/tmp/.npm \
    PIP_CACHE_DIR=/tmp/.pip \
    HOME=/home/scan
# The base image already has a uid 1000 user; scans run as that id.
USER 1000:1000
ENTRYPOINT ["python3", "/opt/aiws-scan/scan.py"]
