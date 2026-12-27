FROM node:22-bookworm-slim

ENV NODE_ENV=production \
    MUSE_WORKBUDDY_HOME=/data

WORKDIR /opt/muse-workbuddy
COPY package.json ./
COPY bin ./bin
COPY src ./src

RUN useradd --create-home --uid 1000 muse \
    && mkdir -p /data \
    && chown muse:muse /data

USER muse
VOLUME ["/data"]
EXPOSE 8789

CMD ["node", "bin/muse-workbuddy.mjs", "serve", "--http", "--host", "0.0.0.0", "--port", "8789"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:8789/healthz').then((r) => process.exit(r.ok ? 0 : 1)).catch(() => process.exit(1))"
