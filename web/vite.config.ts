import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv, type ProxyOptions } from "vite";

// In development, the UI calls the API through Vite's proxy, so there's no CORS setup:
// http://localhost:5173/v1/... -> http://127.0.0.1:8000/v1/...
//
// The proxy also adds the install's API token (review SEC-3, kiakia/api/guard.py), read from
// ../.kiakia/.env (made by scripts/start.sh before anything starts). It is only used here, in
// the dev server: the browser and the built app never see it (only VITE_* values reach them).
export default defineConfig(({ mode }) => {
  const token = loadEnv(mode, new URL("../.kiakia", import.meta.url).pathname, "KIAKIA_").KIAKIA_API_TOKEN ?? "";
  const api: ProxyOptions = { target: "http://127.0.0.1:8000", headers: token ? { "X-Kiakia-Token": token } : {} };
  return {
    plugins: [react()],
    server: {
      port: 5173,
      proxy: { "/v1": api, "/health": api },
    },
  };
});
