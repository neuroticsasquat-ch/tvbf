import * as Sentry from "@sentry/cloudflare";
import { type ImageBucket, imageHostFingerprint, serveImage } from "./host";

// The `tvbf-images` Worker (NEU-3279, ADR-0017): the thin entry over `host.ts`. It serves the
// image host and nothing else, so there is no hostname check and no page.
//
// `IMAGES` is the R2 binding in wrangler.images.jsonc. `SENTRY_DSN` is a Worker secret, not a var
// there, so the Bugsink DSN is set in Cloudflare and survives deploys; unset, Sentry is disabled
// and a failure is only a log line.
interface Env {
  IMAGES: ImageBucket;
  SENTRY_DSN?: string;
}

// The slice of the execution context used here, so this file needs no Workers type package.
interface Context {
  waitUntil(promise: Promise<unknown>): void;
}

const handler = {
  async fetch(request: Request, env: Env, ctx: Context): Promise<Response> {
    return serveImage(request, {
      bucket: env.IMAGES,
      fetch: (input) => fetch(input),
      waitUntil: (promise) => ctx.waitUntil(promise),
      report: (failure) =>
        Sentry.captureException(failure.error, { fingerprint: imageHostFingerprint(failure) }),
    });
  },
};

// Errors only, no tracing: the host's whole job is one cheap request, and Workers observability
// (wrangler.images.jsonc) already has the volume.
export default Sentry.withSentry(
  (env: Env) => ({ dsn: env.SENTRY_DSN, environment: "production" }),
  handler,
);
