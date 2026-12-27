FROM node:24-bookworm-slim

ENV NODE_ENV=production \
    MUSE_NETEASE_HOME=/data

WORKDIR /app

COPY package.json ./
COPY bin ./bin
COPY src ./src
COPY vendor ./vendor

RUN chmod +x bin/muse-netease.mjs \
    && mkdir -p /data \
    && chown -R node:node /data

USER node

EXPOSE 8788
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:8788/healthz').then((r) => process.exit(r.ok ? 0 : 1)).catch(() => process.exit(1))"

ENTRYPOINT ["node", "bin/muse-netease.mjs"]
CMD ["serve", "--http", "--host", "0.0.0.0", "--port", "8788"]
