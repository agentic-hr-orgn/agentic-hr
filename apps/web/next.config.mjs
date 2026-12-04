import { buildSecurityHeaders } from "./security-headers.mjs";

/** @type {import('next').NextConfig} */
const isProduction = process.env.NODE_ENV === "production";
const defaultDevClerkKey = "pk_test_c2luY2VyZS1lc2NhcmdvdC05NTkuY2xlcmsuYWNjb3VudHMuZGV2JA";
const effectiveApiUrl = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
const effectiveClerkKey =
  process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY || (!isProduction ? defaultDevClerkKey : undefined);

const securityHeaders = buildSecurityHeaders({
  isProduction,
  apiUrl: effectiveApiUrl,
  clerkPublishableKey: effectiveClerkKey,
  mode: process.env.CSP_MODE,
});

const nextConfig = {
  distDir: process.env.NEXT_DIST_DIR || ".next",
  reactStrictMode: true,
  async headers() {
    return [
      {
        source: "/(.*)",
        headers: securityHeaders,
      },
    ];
  },
  async redirects() {
    return [
      {
        source: "/directory",
        destination: "/employees",
        permanent: true,
      },
    ];
  },
  env: {
    NEXT_PUBLIC_API_URL: effectiveApiUrl,
    NEXT_PUBLIC_E2E_MOCK_AUTH: process.env.NEXT_PUBLIC_E2E_MOCK_AUTH === "true" ? "true" : "false",
    ...(effectiveClerkKey ? { NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY: effectiveClerkKey } : {}),
  },
};

export default nextConfig;
