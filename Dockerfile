FROM python:3.12-slim-bookworm

LABEL "language"="python"
LABEL "framework"="fastapi"

WORKDIR /app

RUN apt-get -o Acquire::Retries=5 update \
    && for apt_attempt in 1 2 3; do apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
    ca-certificates \
    curl \
    fonts-liberation \
    fonts-noto-color-emoji \
    fonts-wqy-zenhei \
    gosu \
    libasound2 \
    libatk-bridge2.0-0 \
    libatk1.0-0 \
    libatspi2.0-0 \
    libcairo2 \
    libcups2 \
    libdbus-1-3 \
    libdrm2 \
    libexpat1 \
    libgbm1 \
    libglib2.0-0 \
    libgtk-3-0 \
    libnspr4 \
    libnss3 \
    libpango-1.0-0 \
    libx11-6 \
    libx11-xcb1 \
    libxcb1 \
    libxcomposite1 \
    libxdamage1 \
    libxext6 \
    libxfixes3 \
    libxkbcommon0 \
    libxrandr2 \
    libxshmfence1 \
    libxss1 \
    libxtst6 \
    tini \
    unzip \
    && break; test "$apt_attempt" -lt 3 || exit 1; done \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt

RUN groupadd --gid 10001 aistudio \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin aistudio \
    && mkdir -p /app/data \
    && chown aistudio:aistudio /app/data \
    && chmod 0700 /app/data

USER aistudio

# camoufox 0.4.11's `fetch` command follows the newest release in a broad
# beta.19..beta.999 range, so it is not a reproducible image-build primitive.
# Pin the browser release and verify the complete official archive before it is
# extracted into the non-root cache expected by camoufox.pkgman.launch_path().
ARG TARGETARCH
RUN build_arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$build_arch" in \
        amd64) \
            camoufox_asset="camoufox-135.0.1-beta.24-lin.x86_64.zip"; \
            camoufox_sha256="61e1ec455e021720af38a5cc5ff7566121363cb5b82b72f24e381ba2676a4888" \
            ;; \
        arm64) \
            camoufox_asset="camoufox-135.0.1-beta.24-lin.arm64.zip"; \
            camoufox_sha256="11c4ef8277e7eca4ebbf1970048b76734ff87d5cb7e180336dd0cbe33bf93e41" \
            ;; \
        *) \
            echo "Unsupported Camoufox architecture: $build_arch" >&2; \
            exit 1 \
            ;; \
    esac; \
    camoufox_archive="/tmp/$camoufox_asset"; \
    camoufox_cache="/home/aistudio/.cache/camoufox"; \
    curl --fail --location --silent --show-error \
        --retry 5 --retry-all-errors --connect-timeout 20 \
        --max-time 900 --retry-max-time 1200 \
        "https://github.com/daijro/camoufox/releases/download/v135.0.1-beta.24/$camoufox_asset" \
        --output "$camoufox_archive"; \
    printf '%s  %s\n' "$camoufox_sha256" "$camoufox_archive" | sha256sum --check --strict; \
    mkdir -p "$camoufox_cache"; \
    unzip -q "$camoufox_archive" -d "$camoufox_cache"; \
    printf '%s\n' '{"version":"135.0.1","release":"beta.24"}' > "$camoufox_cache/version.json"; \
    chmod 0755 "$camoufox_cache/camoufox" "$camoufox_cache/camoufox-bin"; \
    grep -Fqx 'Version=135.0.1-beta.24' "$camoufox_cache/application.ini"; \
    python3 -c "from importlib.metadata import version; from camoufox.pkgman import installed_verstr, launch_path; assert version('camoufox') == '0.4.11'; assert installed_verstr() == '135.0.1-beta.24'; assert str(launch_path()) == '$camoufox_cache/camoufox-bin'"; \
    test "$("$camoufox_cache/camoufox-bin" --version)" = 'Mozilla Firefox 135.0.1-beta.24'; \
    rm -f "$camoufox_archive"

# Wrapper 0.5.6 can exit 139 after its daemon update thread has already printed
# the verified executable path. Accept only that exact post-install condition;
# every other non-zero exit still fails the image build.
RUN install_status=0; \
    binary_path="$(cloakbrowser install)" || install_status=$?; \
    case "$binary_path" in \
        /home/aistudio/.cloakbrowser/*/chrome) ;; \
        *) exit 1 ;; \
    esac; \
    test -x "$binary_path"; \
    if [ "$install_status" -ne 0 ] && [ "$install_status" -ne 139 ]; then \
        exit "$install_status"; \
    fi

USER root
RUN binary_path="$(find /home/aistudio/.cloakbrowser -type f -name chrome -perm /111 -print -quit)" \
    && runuser -u aistudio -- "$binary_path" --version \
    && find / -xdev -type f \( -perm -4000 -o -perm -2000 \) -exec chmod a-s {} + \
    && test -z "$(find / -xdev -type f \( -perm -4000 -o -perm -2000 \) -print -quit)"

COPY . .

ENV AISTUDIO_CHROMIUM_SANDBOX=0

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD curl --fail --silent --show-error http://127.0.0.1:8080/health || exit 1

ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
CMD ["python3", "-u", "main.py", "server", "--port", "8080"]
