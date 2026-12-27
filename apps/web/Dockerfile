# syntax=docker/dockerfile:1
# Agentic HR Core Frontend Image (P2-55)
# Multi-stage non-root Next.js 16 standalone build on Node.js 24 LTS.

FROM node:24.24.0-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS deps

WORKDIR /workspace

RUN corepack enable && corepack prepare pnpm@12.16.1 --activate

COPY package.json pnpm-workspace.yaml pnpm-lock.yaml ./
COPY apps/web/package.json apps/web/.npmrc ./apps/web/
COPY packages/ui/package.json ./packages/ui/
COPY packages/contracts/package.json ./packages/contracts/

RUN pnpm install --frozen-lockfile

FROM node:24.24.0-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS builder

WORKDIR /workspace

RUN corepack enable && corepack prepare pnpm@12.16.1 --activate

COPY --from=deps /workspace/node_modules ./node_modules
COPY --from=deps /workspace/apps/web/node_modules ./apps/web/node_modules
COPY --from=deps /workspace/packages/ui/node_modules ./packages/ui/node_modules
COPY --from=deps /workspace/packages/contracts/node_modules ./packages/contracts/node_modules

COPY package.json pnpm-workspace.yaml pnpm-lock.yaml ./
COPY packages/ui ./packages/ui
COPY packages/contracts ./packages/contracts
COPY apps/web ./apps/web

# Public runtime config baked at Next.js build time (never pass server secrets as ARG)
ARG NEXT_PUBLIC_API_URL=http://localhost:8000
ARG NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=
ARG NEXT_PUBLIC_FEATURE_RECRUITMENT=

ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    NEXT_OUTPUT_STANDALONE=true \
    NEXT_PUBLIC_API_URL=${NEXT_PUBLIC_API_URL} \
    NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=${NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY} \
    NEXT_PUBLIC_FEATURE_RECRUITMENT=${NEXT_PUBLIC_FEATURE_RECRUITMENT}

RUN pnpm --filter @agentic-hr/web build && \
    pnpm --filter @agentic-hr/web scan:bundle -- .next && \
    find apps/web/.next -name '*.map' -delete

FROM node:24.24.0-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS runner

WORKDIR /app

ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    HOSTNAME=0.0.0.0 \
    PORT=3000

RUN groupadd --gid 10001 appuser && \
    useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --no-create-home appuser

COPY --from=builder --chown=10001:10001 /workspace/apps/web/.next/standalone ./
COPY --from=builder --chown=10001:10001 /workspace/apps/web/.next/static ./apps/web/.next/static

USER 10001:10001
EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["node", "-e", "const port = process.env.PORT || '3000'; fetch(`http://127.0.0.1:${port}/sign-in`).then((r) => process.exit(r.status >= 200 && r.status < 400 ? 0 : 1)).catch(() => process.exit(1));"]

CMD ["node", "apps/web/server.js"]
