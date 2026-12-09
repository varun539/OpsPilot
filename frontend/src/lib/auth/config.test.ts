import { afterEach, describe, expect, it, vi } from "vitest";

/**
 * `NEXT_PUBLIC_*` values are compiled in at build time and there is no
 * server-side override, so a missing value must fail closed in the UI instead
 * of silently falling back to localhost.
 */
async function loadConfig() {
  vi.resetModules();
  return import("./config");
}

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("auth configuration", () => {
  it("fails closed when the API URL is missing", async () => {
    vi.stubEnv("NEXT_PUBLIC_OPSPILOT_API_URL", "");
    vi.stubEnv(
      "NEXT_PUBLIC_OPSPILOT_OIDC_AUTHORITY",
      "https://auth.example.com/realms/opspilot",
    );
    vi.stubEnv("NEXT_PUBLIC_OPSPILOT_OIDC_CLIENT_ID", "opspilot-frontend");

    const { apiConfigured, oidcConfigured, authConfig } = await loadConfig();

    expect(authConfig.apiUrl).toBe("");
    expect(apiConfigured).toBe(false);
    expect(oidcConfigured).toBe(false);
  });

  it("accepts an explicitly configured API URL and OIDC client", async () => {
    vi.stubEnv("NEXT_PUBLIC_OPSPILOT_API_URL", "https://api.example.com");
    vi.stubEnv(
      "NEXT_PUBLIC_OPSPILOT_OIDC_AUTHORITY",
      "https://auth.example.com/realms/opspilot",
    );
    vi.stubEnv("NEXT_PUBLIC_OPSPILOT_OIDC_CLIENT_ID", "opspilot-frontend");

    const { apiConfigured, oidcConfigured, authConfig } = await loadConfig();

    expect(authConfig.apiUrl).toBe("https://api.example.com");
    expect(apiConfigured).toBe(true);
    expect(oidcConfigured).toBe(true);
  });
});
