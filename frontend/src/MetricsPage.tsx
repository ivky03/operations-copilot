import { useCallback, useEffect, useState } from "react";
import { adminMetrics, ApiError, type Metrics } from "./api/client";

/**
 * How the copilot is running: answers, speed, model calls, tokens, cost, usage limits and
 * background jobs. Aggregates only: administrators never see questions, answers or who asked.
 * Every number comes from the app's own tables (answer runs, model calls, jobs).
 */

type Props = { onSessionExpired: () => void };

const WINDOWS = [1, 7, 30];

const STATUS: Record<string, string> = {
  answered: "Answered, verified",
  answered_fallback: "Evidence shown as-is",
  clarification: "Asked to clarify",
  unanswerable: "Couldn't answer",
  error: "Error",
  documents: "Documents (status used before M4b)",
};

const LIMIT: Record<string, string> = {
  rate: "Questions per minute",
  user_daily_tokens: "Person's daily tokens",
  org_daily_tokens: "Everyone's daily tokens",
};

const n = (v: number | null | undefined) => (v == null ? "–" : v.toLocaleString());
const pct = (v: number | null | undefined) => (v == null ? "–" : `${Math.round(v * 100)}%`);
const secs = (ms: number | null | undefined) => (ms == null ? "–" : `${(ms / 1000).toFixed(1)} s`);

function Tile({ label, value, note }: { label: string; value: string; note?: string }) {
  return (
    <div className="tile">
      <div className="tile-label">{label}</div>
      <div className="tile-value">{value}</div>
      {note && <div className="tile-note">{note}</div>}
    </div>
  );
}

function Counts({ title, counts, labels }: { title: string; counts: Record<string, number>; labels?: Record<string, string> }) {
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]);
  return (
    <section className="card">
      <h2>{title}</h2>
      {entries.length === 0 ? (
        <p className="muted">None in this period.</p>
      ) : (
        <table>
          <tbody>
            {entries.map(([k, v]) => (
              <tr key={k}>
                <td>{labels?.[k] ?? k}</td>
                <td className="num">{n(v)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

export function MetricsPage({ onSessionExpired }: Props) {
  const [days, setDays] = useState(7);
  const [m, setM] = useState<Metrics | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setError(null);
    adminMetrics(days)
      .then(setM)
      .catch((e) => {
        if (e instanceof ApiError && e.status === 401) onSessionExpired();
        else setError(e instanceof Error ? e.message : String(e));
      });
  }, [days, onSessionExpired]);

  useEffect(load, [load]);

  const fresh = m?.latency_ms.fresh;
  const budgetUsed = m ? m.tokens.today / Math.max(1, m.tokens.org_daily_budget) : 0;
  const maxDay = Math.max(1, ...(m?.daily.map((d) => d.answers) ?? [1]));

  return (
    <main className="page metrics">
      <h1>Metrics</h1>
      <p className="muted">
        How the copilot is running. Counts and timings only: no questions, answers or names are shown here.
      </p>
      <div className="window-picker">
        <div className="segmented" role="group" aria-label="Period">
          {WINDOWS.map((d) => (
            <button key={d} className={d === days ? "current" : ""} aria-pressed={d === days} onClick={() => setDays(d)}>
              {d === 1 ? "Last 24 hours" : `Last ${d} days`}
            </button>
          ))}
        </div>
        <button className="secondary" onClick={load}>
          Refresh
        </button>
      </div>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {m && (
        <>
          <div className="tiles">
            <Tile label="Answers" value={n(m.answers.total)} note={`${pct(m.answers.cache_hit_rate)} reused from the cache`} />
            <Tile label="Time to answer (median)" value={secs(fresh?.p50)} note={`95th percentile ${secs(fresh?.p95)}`} />
            <Tile
              label="Answers that needed the backup model"
              value={pct(m.models.backup_rate)}
              note={`${n(m.models.answers_using_backup)} of ${n(m.models.answers_with_calls)}; primary is ${m.models.primary}`}
            />
            <Tile
              label="Tokens per answer (median)"
              value={n(m.tokens.per_answer_p50)}
              note={`95th percentile ${n(m.tokens.per_answer_p95)}`}
            />
            <Tile
              label="Cost per answer at list prices"
              value={m.cost_usd.list_price_per_answer == null ? "–" : `$${m.cost_usd.list_price_per_answer.toFixed(4)}`}
              note={`Actually billed: $${m.cost_usd.actual.toFixed(2)} (free tiers). Prices as of ${m.cost_usd.prices_as_of}.`}
            />
          </div>

          <section className="card">
            <h2>Today's tokens, everyone</h2>
            <div className="meter" role="meter" aria-valuemin={0} aria-valuemax={m.tokens.org_daily_budget} aria-valuenow={m.tokens.today} aria-label="Today's tokens">
              <div className={budgetUsed >= 0.9 ? "meter-fill warn" : "meter-fill"} style={{ width: `${Math.min(100, budgetUsed * 100)}%` }} />
            </div>
            <p className="muted">
              {n(m.tokens.today)} of {n(m.tokens.org_daily_budget)} (the daily limit for everyone; resets at midnight UTC).
            </p>
          </section>

          <section className="card">
            <h2>By day</h2>
            {m.daily.length === 0 ? (
              <p className="muted">No answers in this period.</p>
            ) : (
              <table>
                <thead>
                  <tr>
                    <th scope="col">Day</th>
                    <th scope="col">Answers</th>
                    <th scope="col" className="num">95th percentile time</th>
                    <th scope="col" className="num">Tokens</th>
                  </tr>
                </thead>
                <tbody>
                  {m.daily.map((d) => (
                    <tr key={d.day}>
                      <td>{d.day}</td>
                      <td>
                        <span className="bar" style={{ width: `calc(${d.answers / maxDay} * min(8rem, 18vw))` }} /> {n(d.answers)}
                      </td>
                      <td className="num">{secs(d.p95_ms)}</td>
                      <td className="num">{n(d.tokens)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>

          <div className="metric-grid">
            <Counts title="How answers ended" counts={m.answers.by_status} labels={STATUS} />
            <section className="card">
              <h2>Model calls</h2>
              <table>
                <thead>
                  <tr>
                    <th scope="col">Provider</th>
                    <th scope="col" className="num">Answered</th>
                    <th scope="col" className="num">Failed</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(m.models.calls_by_provider).map(([p, c]) => (
                    <tr key={p}>
                      <td>{p}</td>
                      <td className="num">{n(c.ok)}</td>
                      <td className="num">{n(c.failed)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {Object.keys(m.models.errors).length > 0 && (
                <p className="muted">
                  Failures:{" "}
                  {Object.entries(m.models.errors)
                    .map(([e, c]) => `${e} × ${n(c)}`)
                    .join(", ")}
                  . HTTP 429 means the provider's rate limit.
                </p>
              )}
            </section>
            <Counts title="Questions refused by usage limits" counts={m.answers.refused} labels={LIMIT} />
            <section className="card">
              <h2>Background jobs</h2>
              {Object.keys(m.jobs.by_status).length === 0 ? (
                <p className="muted">None in this period.</p>
              ) : (
                <table>
                  <tbody>
                    {Object.entries(m.jobs.by_status).map(([k, v]) => (
                      <tr key={k}>
                        <td>{k}</td>
                        <td className="num">{n(v)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              {m.jobs.stuck > 0 && (
                <p className="error">
                  {m.jobs.stuck} running job(s) whose worker stopped responding. They're retried automatically.
                </p>
              )}
            </section>
          </div>
        </>
      )}
    </main>
  );
}
