FROM node:24-bookworm-slim

ENV NODE_ENV=production \
    MUSE_AGENTS_HOME=/data

WORKDIR /app

COPY package.json ./
COPY bin ./bin
COPY src ./src

RUN mkdir -p /data /workspace && chown -R node:node /data /workspace

USER node

EXPOSE 8787
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:8787/healthz').then((r) => process.exit(r.ok ? 0 : 1)).catch(() => process.exit(1))"

ENTRYPOINT ["node", "src/cli.mjs"]
CMD ["serve", "--http", "--host", "0.0.0.0", "--port", "8787"]
