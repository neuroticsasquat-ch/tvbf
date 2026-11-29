import { Link } from "react-router";
import { PRIVACY_EMAIL } from "@/lib/contact";

export function PrivacyPage() {
  return (
    <article className="mx-auto max-w-prose py-8 space-y-4">
      <h1 className="text-3xl font-semibold">Privacy Policy</h1>

      <p>
        <strong>neuroticsasquat.ch</strong>, a trade name registered in Maryland, operates TV
        BingeFriend ("the Service"). This policy describes how your information is collected, used,
        and shared.
      </p>

      <section className="space-y-2">
        <h2 className="text-xl font-semibold">Session Cookies</h2>
        <p>
          The Service uses an httpOnly session cookie scoped to the app domain to keep you logged
          in. A CSRF token is returned in the response body and required on mutating requests. These
          cookies are essential for the Service to function and are not used for tracking.
        </p>
      </section>

      <section className="space-y-2">
        <h2 className="text-xl font-semibold">What Friends Can See</h2>
        <p>
          By default, your accepted connections can see your watch activity and ratings through a
          friend-scoped activity feed. You can hide individual shows from your activity using the
          per-show toggle, or disable the activity feed entirely from your account settings.
        </p>
      </section>

      <section className="space-y-2">
        <h2 className="text-xl font-semibold">Data Export and Deletion</h2>
        <p>
          You can download your data at any time through the data export feature. You may delete
          your account and all associated data through the account settings. When you delete your
          account, your personal information is permanently removed.
        </p>
      </section>

      <section className="space-y-2">
        <h2 className="text-xl font-semibold">Error Reporting</h2>
        <p>
          The Service uses Sentry for automatic crash reporting. No personal data is intentionally
          included in error reports.
        </p>
      </section>

      <section className="space-y-2">
        <h2 className="text-xl font-semibold">Third-Party Data Sources</h2>
        <p>
          The Service uses data from{" "}
          <a
            href="https://www.themoviedb.org"
            target="_blank"
            rel="noreferrer noopener"
            className="underline"
          >
            TMDB
          </a>{" "}
          for show catalog information, images, and credits. Airdate corrections are derived from
          data provided by{" "}
          <a
            href="https://www.tvmaze.com"
            target="_blank"
            rel="noreferrer noopener"
            className="underline"
          >
            TVmaze
          </a>{" "}
          under{" "}
          <a
            href="https://creativecommons.org/licenses/by-sa/4.0/"
            target="_blank"
            rel="noreferrer noopener"
            className="underline"
          >
            CC BY-SA 4.0
          </a>
          .
        </p>
        <p>
          Weekly show recommendations are generated from your viewing history by a model provider,{" "}
          <a
            href="https://deepinfra.com"
            target="_blank"
            rel="noreferrer noopener"
            className="underline"
          >
            DeepInfra
          </a>
          . Each week&apos;s recommendation requests are sent to the provider as a file. The file
          rests on the provider&apos;s disk until the Service collects the answers: at most the
          provider&apos;s 24-hour processing window plus the time to collect them. The Service then
          deletes the file and its answers at the provider.
        </p>
      </section>

      <section className="space-y-2">
        <h2 className="text-xl font-semibold">Contact</h2>
        <p>
          If you have questions about this policy, please email{" "}
          <a href={`mailto:${PRIVACY_EMAIL}`} className="underline">
            {PRIVACY_EMAIL}
          </a>{" "}
          or contact us through the{" "}
          <Link to="/contact" className="underline">
            contact form
          </Link>
          .
        </p>
      </section>

      <footer>
        <time dateTime="2026-11-28">Last updated: 2026-11-28</time>
      </footer>
    </article>
  );
}
