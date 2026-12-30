export default function Loading() {
  return (
    <main className="loading-page" role="status" aria-live="polite">
      <span className="spinner" aria-hidden="true" />
      <h1>Loading gateway operations</h1>
      <p>Reading current policies and tenant aggregates from the gateway…</p>
    </main>
  );
}
