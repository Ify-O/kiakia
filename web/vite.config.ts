import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv, type ProxyOptions } from "vite";

// In development, the UI calls the API through Vite's proxy, so there's no CORS setup:
// http://localhost:5173/v1/... -> http://127.0.0.1:8000/v1/...
//
// The proxy also adds the install's API token (review SEC-3, kiakia/api/guard.py), read from
// ../.kiakia/.env (made by scripts/start.sh before anything starts). It is only used here, in
// the dev server: the browser and the built app never see it (only VITE_* values reach them).
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, new URL("../.kiakia", import.meta.url).pathname, "KIAKIA_");
  const token = env.KIAKIA_API_TOKEN ?? "";
  // KIAKIA_API_PORT / KIAKIA_WEB_PORT run a second copy next to the usual one (e.g. a demo check).
  const apiPort = Number(env.KIAKIA_API_PORT ?? 8000);
  const api: ProxyOptions = { target: `http://127.0.0.1:${apiPort}`, headers: token ? { "X-Kiakia-Token": token } : {} };
  return {
    plugins: [react()],
    server: {
      port: Number(env.KIAKIA_WEB_PORT ?? 5173),
      proxy: { "/v1": api, "/health": api },
    },
  };
});
