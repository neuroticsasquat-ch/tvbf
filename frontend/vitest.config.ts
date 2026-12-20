import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import path from "node:path";

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  test: {
    globals: true,
    projects: [
      {
        extends: true,
        test: {
          name: "app",
          environment: "jsdom",
          setupFiles: ["./src/test/setup.ts"],
          css: true,
          include: ["src/**/*.test.{ts,tsx}"],
        },
      },
      // The image host's Worker (NEU-3279) runs in neither a browser nor the SPA's jsdom, and
      // none of the SPA's MSW, Turnstile or DOM setup applies to it.
      {
        extends: true,
        test: { name: "images", environment: "node", include: ["images/**/*.test.ts"] },
      },
    ],
  },
});
