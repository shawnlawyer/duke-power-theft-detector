# Build from the repository root so the shared appliance list is included:
#   docker build -f voice/Dockerfile -t home-energy-watch-voice:current .
FROM node:22.11.0-bookworm-slim
ENV NODE_ENV=production
ENV VOICE_CATALOG_PATH=/srv/voice/appliances.json
WORKDIR /srv/voice
COPY voice/package.json voice/package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY voice/src ./src
COPY static/appliances.json ./appliances.json
USER node
EXPOSE 8790
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD node -e "fetch('http://127.0.0.1:8790/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"
CMD ["node", "src/server.mjs"]
