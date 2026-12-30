"use client";

export default function ErrorPage({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  return (
    <main className="loading-page" role="alert">
      <h1>The console could not render</h1>
      <p>An unexpected application error occurred. No gateway data is being substituted.</p>
      {error.digest ? <p className="small">Error reference: {error.digest}</p> : null}
      <button type="button" className="button" onClick={reset}>Try again</button>
    </main>
  );
}
