ARG DEMO_BASE=busybox:1.37.0-musl
FROM ${DEMO_BASE}
ARG DEMO_VERSION
LABEL org.opencontainers.image.version=${DEMO_VERSION}
RUN case "$DEMO_VERSION" in v1|v2) ;; *) exit 1 ;; esac \
    && mkdir -p /www \
    && printf 'release-demo %s\n' "$DEMO_VERSION" > /www/index.html \
    && printf 'ok\n' > /www/healthz
USER 65532:65532
EXPOSE 8080
CMD ["/bin/busybox", "httpd", "-f", "-p", "8080", "-h", "/www"]
