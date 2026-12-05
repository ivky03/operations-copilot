import { type FormEvent, useState } from "react";
import { ApiError, login, type Session } from "./api/client";
import { LogoMark } from "./Icons";

type Props = { onLoggedIn: (session: Session) => void };

export function LoginPage({ onLoggedIn }: Props) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function handleSubmit(event: FormEvent) {
    event.preventDefault(); // stay on the page; we submit with fetch instead
    setError(null);
    setSubmitting(true);
    try {
      onLoggedIn(await login(email, password));
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Something went wrong. Please try again.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main className="login">
      <form className="login-card" onSubmit={handleSubmit} noValidate>
        <div className="login-mark">
          <LogoMark size={64} />
        </div>
        <h1>Operations Copilot</h1>
        <p className="login-lede">
          An AI copilot that answers from your company's approved data and documents, with the working shown.
        </p>

        {/* One grouped field box, as in system sign-in sheets. The labels stay for screen readers. */}
        <div className="field-group">
          <label htmlFor="email" className="visually-hidden">
            Email
          </label>
          <input
            id="email"
            type="email"
            autoComplete="username"
            placeholder="Email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
          />
          <label htmlFor="password" className="visually-hidden">
            Password
          </label>
          <input
            id="password"
            type="password"
            autoComplete="current-password"
            placeholder="Password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
          />
        </div>

        {/* role="alert" makes screen readers announce the error when it appears */}
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}

        <button type="submit" className="primary-large" disabled={submitting || !email || !password}>
          {submitting ? "Signing in…" : "Sign in"}
        </button>
        <ul className="login-points" aria-label="What it does">
          <li>Numbers are calculated by code, never by the model</li>
          <li>Every figure and quote links to its source</li>
          <li>You only see what your groups can access</li>
        </ul>
        <p className="fine-print">Demo environment with synthetic data.</p>
      </form>
    </main>
  );
}
