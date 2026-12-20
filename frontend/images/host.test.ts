import { describe, expect, it } from "vitest";
import {
  IMAGE_STATUS_HEADER,
  type ImageBucket,
  type ImageHostFailure,
  imageHostFingerprint,
  serveImage,
  type StoredImageObject,
} from "./host";

const ORIGIN = "https://images.tvbingefriend.com";
const POSTER = "/w342/abc123_-XYZ.jpg";
const BYTES = new Uint8Array([1, 2, 3, 4]);

function request(path: string, init: RequestInit = {}) {
  return new Request(`${ORIGIN}${path}`, init);
}

/** A bucket over a `Map`. `failRead` and `failWrite` make that kind of call throw, like an R2
 *  outage would. `calls` is what a refusal asserts stayed at zero. */
function fakeBucket(options: { failRead?: boolean; failWrite?: boolean } = {}) {
  const files = new Map<string, { bytes: Uint8Array<ArrayBuffer>; contentType?: string }>();
  const calls = { get: 0, put: 0 };
  const bucket: ImageBucket = {
    async get(key) {
      calls.get += 1;
      if (options.failRead) throw new Error("R2 read failed");
      const file = files.get(key);
      if (!file) return null;
      const stored: StoredImageObject = {
        body: new Response(file.bytes).body as ReadableStream,
        httpEtag: `"etag-${key}"`,
        httpMetadata: { contentType: file.contentType },
      };
      return stored;
    },
    async put(key, value, putOptions) {
      calls.put += 1;
      if (options.failWrite) throw new Error("R2 write failed");
      files.set(key, {
        bytes: new Uint8Array(value),
        contentType: putOptions.httpMetadata.contentType,
      });
      return null;
    },
  };
  return { bucket, files, calls };
}

/** A `fetch` that answers every call with `respond()`, recording the URLs it was asked for. */
function fakeFetch(respond: () => Response | Promise<Response>) {
  const urls: string[] = [];
  const fetchImpl = async (input: string) => {
    urls.push(input);
    return respond();
  };
  return { fetchImpl, urls };
}

function imageResponse(init: ResponseInit & { type?: string } = {}) {
  const { type = "image/jpeg", ...rest } = init;
  return new Response(BYTES, { status: 200, headers: { "Content-Type": type }, ...rest });
}

/** One request through `serveImage`, with the writes `waitUntil` was handed awaited. */
async function serve(
  req: Request,
  deps: {
    bucket?: ReturnType<typeof fakeBucket>;
    upstream?: () => Response | Promise<Response>;
  } = {},
) {
  const bucket = deps.bucket ?? fakeBucket();
  const upstream = fakeFetch(deps.upstream ?? (() => imageResponse()));
  const pending: Promise<unknown>[] = [];
  const failures: ImageHostFailure[] = [];
  const response = await serveImage(req, {
    bucket: bucket.bucket,
    fetch: upstream.fetchImpl,
    waitUntil: (promise) => pending.push(promise),
    report: (failure) => failures.push(failure),
  });
  await Promise.all(pending);
  return { response, bucket, upstream, failures, waitUntilCalls: pending.length };
}

describe("serveImage: a stored image", () => {
  it("is a 200 from the bucket, STORED, and never reaches TMDB", async () => {
    const bucket = fakeBucket();
    bucket.files.set("w342/abc123_-XYZ.jpg", { bytes: BYTES, contentType: "image/jpeg" });

    const { response, upstream } = await serve(request(POSTER), { bucket });

    expect(response.status).toBe(200);
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(BYTES);
    expect(response.headers.get("Content-Type")).toBe("image/jpeg");
    expect(response.headers.get(IMAGE_STATUS_HEADER)).toBe("STORED");
    expect(response.headers.get("Cache-Control")).toBe("public, max-age=2592000, immutable");
    expect(response.headers.get("ETag")).toBe('"etag-w342/abc123_-XYZ.jpg"');
    expect(response.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(response.headers.get("Access-Control-Allow-Origin")).toBe("*");
    expect(upstream.urls).toEqual([]);
  });

  it("falls back to the extension's type when the object recorded none", async () => {
    const bucket = fakeBucket();
    bucket.files.set("w92/logo.png", { bytes: BYTES });

    const { response } = await serve(request("/w92/logo.png"), { bucket });

    expect(response.headers.get("Content-Type")).toBe("image/png");
  });

  it.each([
    ['"etag-w342/abc123_-XYZ.jpg"', "the strong tag"],
    ['W/"etag-w342/abc123_-XYZ.jpg"', "a weak tag"],
    ['"other", "etag-w342/abc123_-XYZ.jpg"', "a list holding it"],
    ["*", "a star"],
  ])("is a 304 with no body for If-None-Match %s (%s)", async (ifNoneMatch) => {
    const bucket = fakeBucket();
    bucket.files.set("w342/abc123_-XYZ.jpg", { bytes: BYTES, contentType: "image/jpeg" });

    const { response } = await serve(
      request(POSTER, { headers: { "If-None-Match": ifNoneMatch } }),
      {
        bucket,
      },
    );

    expect(response.status).toBe(304);
    expect(await response.text()).toBe("");
    expect(response.headers.get("ETag")).toBe('"etag-w342/abc123_-XYZ.jpg"');
  });

  it("is a 200 for an If-None-Match naming another tag", async () => {
    const bucket = fakeBucket();
    bucket.files.set("w342/abc123_-XYZ.jpg", { bytes: BYTES, contentType: "image/jpeg" });

    const { response } = await serve(request(POSTER, { headers: { "If-None-Match": '"stale"' } }), {
      bucket,
    });

    expect(response.status).toBe(200);
  });

  it("answers HEAD with the headers and no body", async () => {
    const bucket = fakeBucket();
    bucket.files.set("w342/abc123_-XYZ.jpg", { bytes: BYTES, contentType: "image/jpeg" });

    const { response } = await serve(request(POSTER, { method: "HEAD" }), { bucket });

    expect(response.status).toBe(200);
    expect(response.headers.get(IMAGE_STATUS_HEADER)).toBe("STORED");
    expect(await response.text()).toBe("");
  });

  it("ignores the query string", async () => {
    const bucket = fakeBucket();
    bucket.files.set("w342/abc123_-XYZ.jpg", { bytes: BYTES, contentType: "image/jpeg" });

    const { response } = await serve(request(`${POSTER}?v=2&x=1`), { bucket });

    expect(response.status).toBe(200);
    expect(response.headers.get(IMAGE_STATUS_HEADER)).toBe("STORED");
  });
});

describe("serveImage: an image the bucket lacks", () => {
  it("fetches it from TMDB, answers FETCHED and stores it under the same key", async () => {
    const { response, upstream, bucket, waitUntilCalls } = await serve(request(POSTER));

    expect(upstream.urls).toEqual(["https://image.tmdb.org/t/p/w342/abc123_-XYZ.jpg"]);
    expect(response.status).toBe(200);
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(BYTES);
    expect(response.headers.get(IMAGE_STATUS_HEADER)).toBe("FETCHED");
    expect(response.headers.get("Content-Type")).toBe("image/jpeg");
    expect(response.headers.get("Cache-Control")).toBe("public, max-age=2592000, immutable");
    expect(response.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(response.headers.get("Access-Control-Allow-Origin")).toBe("*");
    expect(waitUntilCalls).toBe(1);
    const stored = bucket.files.get("w342/abc123_-XYZ.jpg");
    expect(stored?.bytes).toEqual(BYTES);
    expect(stored?.contentType).toBe("image/jpeg");
  });

  it("is STORED on the next request, which does not reach TMDB again", async () => {
    const bucket = fakeBucket();
    await serve(request(POSTER), { bucket });

    const { response, upstream } = await serve(request(POSTER), { bucket });

    expect(response.headers.get(IMAGE_STATUS_HEADER)).toBe("STORED");
    expect(upstream.urls).toEqual([]);
  });

  it("gives a FETCHED answer an ETag of its own when TMDB sends none", async () => {
    const first = await serve(request(POSTER));
    const again = await serve(request(POSTER));
    const other = await serve(request(POSTER), {
      upstream: () =>
        new Response(new Uint8Array([9, 9]), { headers: { "Content-Type": "image/jpeg" } }),
    });

    const etag = first.response.headers.get("ETag");
    expect(etag).toMatch(/^"[0-9a-f]{64}"$/);
    expect(again.response.headers.get("ETag")).toBe(etag);
    expect(other.response.headers.get("ETag")).not.toBe(etag);
  });

  it("passes TMDB's ETag on, when it sends one", async () => {
    const { response } = await serve(request(POSTER), {
      upstream: () => imageResponse({ headers: { "Content-Type": "image/jpeg", ETag: '"tmdb"' } }),
    });

    expect(response.headers.get("ETag")).toBe('"tmdb"');
  });

  it("answers a HEAD without a body, and still stores it", async () => {
    const { response, bucket } = await serve(request(POSTER, { method: "HEAD" }));

    expect(response.status).toBe(200);
    expect(response.headers.get(IMAGE_STATUS_HEADER)).toBe("FETCHED");
    expect(await response.text()).toBe("");
    expect(bucket.files.has("w342/abc123_-XYZ.jpg")).toBe(true);
  });

  it("is a 404 remembered five minutes when TMDB says 404, and stores nothing", async () => {
    const { response, bucket, failures } = await serve(request(POSTER), {
      upstream: () => new Response("not found", { status: 404 }),
    });

    expect(response.status).toBe(404);
    expect(response.headers.get("Cache-Control")).toBe("public, max-age=300");
    expect(bucket.files.size).toBe(0);
    expect(failures).toEqual([]);
  });

  it.each([429, 500, 503])(
    "is an uncached 502 when TMDB answers %i, reported, nothing stored",
    async (status) => {
      const { response, bucket, failures } = await serve(request(POSTER), {
        upstream: () => new Response("", { status }),
      });

      expect(response.status).toBe(502);
      expect(response.headers.get("Cache-Control")).toBe("no-store");
      expect(bucket.files.size).toBe(0);
      expect(failures).toHaveLength(1);
      expect(failures[0]).toMatchObject({ cause: "upstream-status", status });
    },
  );

  it("is an uncached 502 when TMDB answers 200 with something that is not an image", async () => {
    const { response, bucket, failures } = await serve(request(POSTER), {
      upstream: () =>
        new Response("<html>", { status: 200, headers: { "Content-Type": "text/html" } }),
    });

    expect(response.status).toBe(502);
    expect(response.headers.get("Cache-Control")).toBe("no-store");
    expect(bucket.files.size).toBe(0);
    expect(failures[0]).toMatchObject({ cause: "upstream-type", status: 200 });
  });

  it("is an uncached 502 when the request to TMDB throws, reported", async () => {
    const { response, bucket, failures } = await serve(request(POSTER), {
      upstream: () => {
        throw new TypeError("network down");
      },
    });

    expect(response.status).toBe(502);
    expect(response.headers.get("Cache-Control")).toBe("no-store");
    expect(bucket.files.size).toBe(0);
    expect(failures[0]).toMatchObject({ cause: "upstream-network" });
    expect(failures[0].status).toBeUndefined();
  });
});

describe("serveImage: a failing bucket", () => {
  it("treats a failed read as not stored: TMDB's image is returned, and the read is reported", async () => {
    const bucket = fakeBucket({ failRead: true });

    const { response, failures, upstream } = await serve(request(POSTER), { bucket });

    expect(response.status).toBe(200);
    expect(response.headers.get(IMAGE_STATUS_HEADER)).toBe("FETCHED");
    expect(upstream.urls).toHaveLength(1);
    expect(failures.map((failure) => failure.cause)).toEqual(["bucket-read"]);
  });

  it("still returns the image when the write fails, and reports the write", async () => {
    const bucket = fakeBucket({ failWrite: true });

    const { response, failures } = await serve(request(POSTER), { bucket });

    expect(response.status).toBe(200);
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(BYTES);
    expect(failures.map((failure) => failure.cause)).toEqual(["bucket-write"]);
  });

  it("a failed read is a 404 from TMDB too, when TMDB lacks it", async () => {
    const bucket = fakeBucket({ failRead: true });

    const { response } = await serve(request(POSTER), {
      bucket,
      upstream: () => new Response("", { status: 404 }),
    });

    expect(response.status).toBe(404);
  });
});

describe("serveImage: what it refuses", () => {
  it.each([
    "/",
    "/w342",
    "/w342/",
    "/w999/abc.jpg",
    "/W342/abc.jpg",
    "/w342/x.gif",
    "/w342/x.jpeg",
    "/w342/x.webp",
    "/w342/x",
    "/w342/a b.jpg",
    "/w342/a.b.jpg",
    "/w342/../abc.jpg",
    "/w342/sub/abc.jpg",
    "/t/p/w342/abc.jpg",
    "/w154/abc.jpg",
    "/w500/abc.jpg",
    "/favicon.ico",
  ])("answers %s with a 404 that touches neither the bucket nor TMDB", async (path) => {
    const { response, bucket, upstream, waitUntilCalls } = await serve(request(path));

    expect(response.status).toBe(404);
    expect(bucket.calls).toEqual({ get: 0, put: 0 });
    expect(upstream.urls).toEqual([]);
    expect(waitUntilCalls).toBe(0);
  });

  it.each(["w92", "w185", "w300", "w342", "w780", "h632", "original"])(
    "allows the size %s",
    async (size) => {
      const { response, upstream } = await serve(request(`/${size}/abc.jpg`));

      expect(response.status).toBe(200);
      expect(upstream.urls).toEqual([`https://image.tmdb.org/t/p/${size}/abc.jpg`]);
    },
  );

  it.each(["POST", "PUT", "DELETE", "PATCH"])(
    "answers %s with a 405 naming GET and HEAD, touching neither bucket nor TMDB",
    async (method) => {
      const { response, bucket, upstream } = await serve(request(POSTER, { method, body: "x" }));

      expect(response.status).toBe(405);
      expect(response.headers.get("Allow")).toBe("GET, HEAD");
      expect(bucket.calls).toEqual({ get: 0, put: 0 });
      expect(upstream.urls).toEqual([]);
    },
  );
});

describe("imageHostFingerprint", () => {
  it("groups by cause and status and never by file", () => {
    expect(
      imageHostFingerprint({
        cause: "upstream-status",
        status: 503,
        error: new Error("TMDB answered w342/abc.jpg with 503"),
      }),
    ).toEqual(["image-host", "upstream-status", "503"]);
  });

  it("says none when there was no status", () => {
    expect(imageHostFingerprint({ cause: "bucket-write", error: new Error("x") })).toEqual([
      "image-host",
      "bucket-write",
      "none",
    ]);
  });
});
