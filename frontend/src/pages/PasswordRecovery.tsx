import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../auth/AuthContext";
import { ThemeToggle } from "../components/ThemeToggle";
import { Button, ErrorNote, Field, inputClass } from "../components/ui";
import { forgotPassword, resetPassword } from "../lib/api";

function RecoveryCard({ title, description, children }: { title: string; description: string; children: ReactNode }) {
  return (
    <main className="flex min-h-screen items-center justify-center bg-sunken p-4 md:p-8">
      <div className="absolute top-4 right-4"><ThemeToggle /></div>
      <section className="w-full max-w-md rounded-xl border border-line bg-surface p-6 shadow-sm md:p-8">
        <Link to="/" className="mb-8 flex items-center gap-2.5 text-sm font-semibold text-ink">
          <img src="/favicon.svg" width="28" height="28" alt="" />
          Incident Platform
        </Link>
        <h1 className="text-2xl font-semibold text-ink">{title}</h1>
        <p className="mt-2 mb-6 text-sm text-ink-2">{description}</p>
        {children}
      </section>
    </main>
  );
}

const backLink = "mt-6 block text-center text-sm font-medium text-accent hover:underline";

export function ForgotPasswordPage() {
  const location = useLocation();
  const [email, setEmail] = useState<string>(typeof location.state?.email === "string" ? location.state.email : "");
  const [message, setMessage] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setBusy(true);
    try {
      setMessage((await forgotPassword(email.trim())).message);
    } catch (caught) {
      setError(caught);
    } finally {
      setBusy(false);
    }
  }

  return (
    <RecoveryCard title={message ? "Check your email" : "Forgot your password?"} description={message ? "A reset link will let you choose a new password." : "Enter the email address you use to sign in."}>
      {message ? (
        <div className="space-y-4">
          <p role="status" className="rounded-lg bg-accent-soft p-4 text-sm text-ink">{message}</p>
          <p className="text-sm text-ink-2">For your security, reset links expire and each link can be used once.</p>
          <Button variant="secondary" className="w-full" onClick={() => { setMessage(""); setError(null); }}>Try another email</Button>
        </div>
      ) : (
        <form onSubmit={submit} className="space-y-4">
          <Field label="Email">
            <input className={inputClass} type="email" autoComplete="email" maxLength={255} required value={email} onChange={(event) => setEmail(event.target.value)} />
          </Field>
          <ErrorNote error={error} />
          <Button className="w-full" type="submit" disabled={busy}>{busy ? "Sending link..." : "Send reset link"}</Button>
        </form>
      )}
      <Link className={backLink} to="/">Back to sign in</Link>
    </RecoveryCard>
  );
}

export function ResetPasswordPage() {
  const location = useLocation();
  const navigate = useNavigate();
  const { signOut } = useAuth();
  const [token] = useState(() => new URLSearchParams(location.hash.slice(1)).get("token") ?? "");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [shown, setShown] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  // Keep the secret in memory rather than in the address bar/browser history.
  useEffect(() => {
    if (location.hash) navigate(location.pathname, { replace: true });
  }, [location.hash, location.pathname, navigate]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (password !== confirm) {
      setError(new Error("The two passwords do not match."));
      return;
    }
    setError(null);
    setBusy(true);
    try {
      await resetPassword(token, password);
      await signOut();
      setPassword("");
      setConfirm("");
      setDone(true);
    } catch (caught) {
      setError(caught);
    } finally {
      setBusy(false);
    }
  }

  return (
    <RecoveryCard title={done ? "Password reset" : "Choose a new password"} description={done ? "Your account is ready to use again." : "Use at least 12 characters and a password you do not use elsewhere."}>
      {done ? (
        <>
          <p role="status" className="rounded-lg bg-accent-soft p-4 text-sm text-ink">Your password has been reset. Your previous sessions have been signed out.</p>
          <Link className={`${backLink} rounded-md bg-accent px-3 py-2 text-accent-ink`} to="/">Sign in with new password</Link>
        </>
      ) : !/^[A-Za-z0-9_-]{32,200}$/.test(token) ? (
        <p role="alert" className="text-sm text-ink-2">This reset link is missing or invalid. Request a new link to continue.</p>
      ) : (
        <form onSubmit={submit} className="space-y-4">
          <Field label="New password" hint="At least 12 characters.">
            <input className={inputClass} type={shown ? "text" : "password"} autoComplete="new-password" required minLength={12} maxLength={128} value={password} onChange={(event) => setPassword(event.target.value)} />
          </Field>
          <Field label="Confirm new password">
            <input className={inputClass} type={shown ? "text" : "password"} autoComplete="new-password" required minLength={12} maxLength={128} value={confirm} onChange={(event) => setConfirm(event.target.value)} />
          </Field>
          <label className="flex items-center gap-2 text-sm text-ink-2">
            <input type="checkbox" checked={shown} onChange={(event) => setShown(event.target.checked)} />Show passwords
          </label>
          <ErrorNote error={error} />
          <Button className="w-full" type="submit" disabled={busy}>{busy ? "Resetting password..." : "Reset password"}</Button>
        </form>
      )}
      {!done && <Link className={backLink} to="/forgot-password">Request a new reset link</Link>}
      {!done && <Link className={backLink} to="/">Back to sign in</Link>}
    </RecoveryCard>
  );
}
