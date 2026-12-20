# Public Showcase Deployment

This deploys the **read-only, synthetic-data showcase**. It does not deploy the
authenticated OpsPilot application backend or expose the Gemini runtime.

## Architecture

- Vercel serves the Next.js frontend from `frontend/`.
- Render serves the standalone FastAPI showcase API from `showcase-api/`.
- The API reads `showcase-api/fixtures/showcase.json`; it does not need a
  database, persistent disk, API key, or LLM provider.
- The browser makes GET-only requests to the showcase API. The API permits
  browser requests only from the exact origin configured in
  `SHOWCASE_ALLOWED_ORIGINS`.

## 1. Deploy the showcase API to Render

The repository includes a root-level `render.yaml` Blueprint for this service.

1. Sign in to Render and choose **New → Blueprint**.
2. Connect `varun539/OpsPilot`, branch `main`.
3. Select the repository's `render.yaml` and review the proposed service.
4. Deploy the Blueprint. The service should be named `opspilot-showcase-api`.
5. After deployment, copy its public HTTPS `onrender.com` URL.
6. Open the service's **Environment** settings. Add
   `SHOWCASE_ALLOWED_ORIGINS` with the exact Vercel origin, for example
   `https://your-project.vercel.app` (no path and no trailing slash).
7. Save the change and wait for the service to redeploy.

The configured health check is `/health`. Verify these endpoints:

- `https://YOUR-RENDER-SERVICE.onrender.com/health`
- `https://YOUR-RENDER-SERVICE.onrender.com/api/showcase/dashboard`
- `https://YOUR-RENDER-SERVICE.onrender.com/api/showcase/incidents`

The health response must identify the environment as `showcase` and
`synthetic: true`.

## 2. Deploy the frontend to Vercel

1. Sign in to Vercel and choose **Add New → Project**.
2. Import `varun539/OpsPilot`, branch `main`.
3. Set **Root Directory** to `frontend`.
4. Use the Next.js framework preset and the default `npm run build` command.
5. Add these environment variables:

   ```text
   NEXT_PUBLIC_OPSPILOT_SHOWCASE_API_URL=https://YOUR-RENDER-SERVICE.onrender.com
   NEXT_PUBLIC_OPSPILOT_DEV_AUTH=false
   ```

6. Deploy and copy the resulting public HTTPS Vercel URL.
7. Return to Render and set `SHOWCASE_ALLOWED_ORIGINS` to that exact Vercel
   origin if you did not set it earlier. Redeploy the Render service if needed.

The public entry point is `https://YOUR-VERCEL-PROJECT.vercel.app/showcase`.
The root route `/` redirects to `/showcase`.

## 3. Verify the public demo

- Open the Vercel root URL and confirm it lands on `/showcase`.
- Confirm the showcase banner says synthetic data and read-only.
- Confirm KPIs, incidents, investigations, approvals, tickets, and architecture
  load without authentication.
- Check browser developer tools for CORS or failed network requests.
- Open the Render health endpoint and confirm `synthetic: true`.
- Confirm POST/PUT/PATCH/DELETE are not available on the showcase API.
- Test a cold start after the Render Free service has been idle.

## Free-tier behavior and boundaries

- Render Free web services spin down after 15 minutes without inbound traffic;
  the next request can take about a minute to wake the service.
- Render Free services have ephemeral filesystems. This showcase is suitable
  because it reads bundled JSON fixtures and does not write persistent state.
- Vercel Hobby is for personal/non-commercial use. Review the current plan terms
  before using it for a commercial OpsPilot service.
- Never deploy the authenticated application API, development-auth mode,
  Gemini credentials, production customer logs, or customer data as part of
  this public showcase.

## Final publication details

After the deployment has passed the checks above, add the verified Vercel URL
and screenshots to the main README. Do not publish a guessed URL before the
services exist.
