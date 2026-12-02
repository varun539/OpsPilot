import { expect, test } from "@playwright/test";

const USERNAME = process.env.OPSPILOT_E2E_OIDC_USERNAME || "tenant-a-admin";
const PASSWORD = process.env.OPSPILOT_E2E_OIDC_PASSWORD;

test.describe("staging OIDC authentication", () => {
  test.skip(!PASSWORD, "OPSPILOT_E2E_OIDC_PASSWORD is required for staging OIDC E2E");

  test("real Keycloak login, session restore, protected access, logout", async ({ page }) => {
    await page.goto("/dashboard");

    await expect(page.getByRole("button", { name: /Sign in with OIDC/i })).toBeVisible();
    await page.getByRole("button", { name: /Sign in with OIDC/i }).click();

    // Redirected to Keycloak.
    await page.waitForURL(/\/realms\/opspilot-staging\/protocol\/openid-connect\/auth/);

    await page.fill('input[name="username"]', USERNAME);
    await page.fill('input[name="password"]', PASSWORD as string);
    await page.click('button[type="submit"], #kc-login');

    await page.waitForURL("**/dashboard");
    await expect(page.getByRole("heading", { name: "Operations overview" })).toBeVisible();

    // Refresh restores session.
    await page.reload();
    await expect(page.getByRole("heading", { name: "Operations overview" })).toBeVisible();

    // Protected resource access.
    await page.goto("/incidents");
    await expect(page.getByRole("heading", { name: "Incidents", exact: true })).toBeVisible();

    // Logout.
    await page.getByRole("button", { name: "Sign out" }).click();
    await expect(page.getByText(/Sign in with your organization/i)).toBeVisible();

    // Logged-out browser cannot access protected pages.
    await page.goto("/incidents");
    await expect(page.getByRole("heading", { name: "Incidents", exact: true })).toHaveCount(0);
  });
});
