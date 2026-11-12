# Security Search (4get fork) — hardened, build-resilient image.
#
# Builds on supported Alpine 3.24. Includes apk mirror failover — the default
# dl-cdn.alpinelinux.org is geo-routed and sometimes flaky from Brazil,
# Latin America, and parts of Europe.  If a mirror is down at build
# time, the next one is tried automatically.

FROM alpine:3.24@sha256:28bd5fe8b56d1bd048e5babf5b10710ebe0bae67db86916198a6eec434943f8b

LABEL org.opencontainers.image.title="Security Search"
LABEL org.opencontainers.image.description="Privacy-first proxy search engine (4get fork)"
LABEL org.opencontainers.image.source="https://git.securityops.co/cristiancmoises/securitysearch"
LABEL org.opencontainers.image.licenses="AGPL-3.0"
LABEL org.opencontainers.image.vendor="SecurityOps"

WORKDIR /var/www/html/4get

# ---------------------------------------------------------------------------
# Mirror failover for apk
# ---------------------------------------------------------------------------
# Try the default CDN first. If that fails, sequentially swap to known-fast
# regional mirrors. The build only fails if ALL of them are unreachable.
# ---------------------------------------------------------------------------
ARG APK_REFRESH=security20261021
RUN set -eux; \
    test -n "$APK_REFRESH"; \
    \
    try_apk_update() { \
        for try in 1 2 3; do \
            if apk update 2>&1 | tee /tmp/apk.log | grep -q '^OK:'; then \
                return 0; \
            fi; \
            echo "apk update attempt $try failed, retrying in 3s..."; \
            sleep 3; \
        done; \
        return 1; \
    }; \
    \
    MIRRORS="\
        https://dl-cdn.alpinelinux.org/alpine \
        https://uk.alpinelinux.org/alpine \
        https://mirror.leaseweb.net/alpine \
        https://mirrors.edge.kernel.org/alpine \
        https://mirror.csclub.uwaterloo.ca/alpine \
    "; \
    \
    success=0; \
    for mirror in $MIRRORS; do \
        echo "=== Trying mirror: $mirror ==="; \
        printf '%s/v3.24/main\n%s/v3.24/community\n' "$mirror" "$mirror" \
            > /etc/apk/repositories; \
        if try_apk_update; then \
            echo "=== Mirror $mirror works ==="; \
            success=1; \
            break; \
        fi; \
    done; \
    \
    if [ "$success" != "1" ]; then \
        echo "=== ALL MIRRORS FAILED ==="; \
        cat /tmp/apk.log; \
        exit 1; \
    fi; \
    \
    apk upgrade --no-cache && \
    apk add --no-cache \
        apache2 apache2-ssl apache2-proxy \
        'php85>=8.5.12-r0' php85-apache2 'php85-fpm>=8.5.12-r0' \
        php85-fileinfo php85-openssl php85-iconv php85-common \
        php85-dom php85-sodium php85-curl php85-pecl-apcu \
        php85-pecl-imagick php85-mbstring \
        php85-session php85-tokenizer php85-xml \
        curl tini ca-certificates \
        imagemagick imagemagick-webp imagemagick-jpeg imagemagick-heic && \
    ln -sf /usr/bin/php85 /usr/bin/php && \
    rm -rf /var/cache/apk/* /tmp/*

# Copy app source. .dockerignore excludes .git, *.bak, docs, icons cache, etc.
COPY . .

# OPcache config — biggest single perf win.
# validate_timestamps=0 means PHP NEVER re-reads source files after the
# image is built.  Perfect for immutable container deploys.
RUN printf '%s\n' \
    'opcache.enable=1' \
    'opcache.enable_cli=0' \
    'opcache.memory_consumption=128' \
    'opcache.interned_strings_buffer=16' \
    'opcache.max_accelerated_files=10000' \
    'opcache.validate_timestamps=0' \
    'opcache.save_comments=1' \
    'opcache.fast_shutdown=1' \
    'opcache.revalidate_freq=0' \
    > /etc/php85/conf.d/00_opcache.ini

# Security-focused PHP defaults.
RUN printf '%s\n' \
    'expose_php = Off' \
    'display_errors = Off' \
    'log_errors = On' \
    'error_log = /dev/stderr' \
    'session.cookie_httponly = 1' \
    'session.cookie_samesite = "Strict"' \
    'session.use_strict_mode = 1' \
    'session.upload_progress.enabled = 0' \
    'allow_url_fopen = Off' \
    'allow_url_include = Off' \
    'max_execution_time = 30' \
    'memory_limit = 256M' \
    'post_max_size = 8M' \
    'upload_max_filesize = 8M' \
    > /etc/php85/conf.d/99_security.ini

# Keep ImageMagick as a bounded raster thumbnailer, never a general-purpose
# document/delegate engine. proxy.php applies the same MIME allowlist and tighter
# per-request resource limits before decoding attacker-controlled upstream data.
RUN printf '%s\n' \
    '<?xml version="1.0" encoding="UTF-8"?>' \
    '<policymap>' \
    '  <policy domain="resource" name="memory" value="64MiB"/>' \
    '  <policy domain="resource" name="map" value="64MiB"/>' \
    '  <policy domain="resource" name="disk" value="0"/>' \
    '  <policy domain="resource" name="time" value="10"/>' \
    '  <policy domain="resource" name="thread" value="1"/>' \
    '  <policy domain="resource" name="width" value="16KP"/>' \
    '  <policy domain="resource" name="height" value="16KP"/>' \
    '  <policy domain="resource" name="list-length" value="2"/>' \
    '  <policy domain="delegate" rights="none" pattern="*"/>' \
    '  <policy domain="filter" rights="none" pattern="*"/>' \
    '  <policy domain="path" rights="none" pattern="@*"/>' \
    '  <policy domain="coder" rights="none" pattern="*"/>' \
    '  <policy domain="coder" rights="read|write" pattern="{JPEG,JPG,PNG,GIF,WEBP,AVIF,HEIC}"/>' \
    '</policymap>' \
    > /etc/ImageMagick-7/policy.xml

# Tighten filesystem permissions. Application code remains root-owned and
# read-only to Apache; only `icons/` is writable for the favicon cache.
RUN chown -R root:root /var/www/html/4get && \
    find /var/www/html/4get -type d -exec chmod 755 {} \; && \
    find /var/www/html/4get -type f -exec chmod 644 {} \; && \
    install -d -o apache -g apache -m 775 /var/www/html/4get/icons && \
    chmod +x /var/www/html/4get/docker/docker-entrypoint.sh

EXPOSE 80

ENV FOURGET_PROTO=http

# Healthcheck — require both the anonymous static fast path and a PHP-backed
# route.  This catches a dead PHP-FPM pool even if Apache can still serve /.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD sh -c 'curl -fsS -o /dev/null http://127.0.0.1/ && curl -fsS -o /dev/null http://127.0.0.1/settings' || exit 1

# tini reaps child processes from Apache/PHP-FPM and the explicit prefork fallback.
ENTRYPOINT ["/sbin/tini", "--", "./docker/docker-entrypoint.sh"]
CMD ["start"]
