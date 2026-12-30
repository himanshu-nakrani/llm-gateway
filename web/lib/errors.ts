export class ConsoleApiError extends Error {
  readonly status?: number;
  readonly code?: string;
  readonly correlationId?: string;
  readonly payload?: unknown;

  constructor(
    message: string,
    options: {
      status?: number;
      code?: string;
      correlationId?: string;
      payload?: unknown;
    } = {},
  ) {
    super(message);
    this.name = "ConsoleApiError";
    this.status = options.status;
    this.code = options.code;
    this.correlationId = options.correlationId;
    this.payload = options.payload;
  }
}

export function getErrorMessage(error: unknown): string {
  if (error instanceof ConsoleApiError) {
    const correlation = error.correlationId
      ? ` Correlation ID: ${error.correlationId}.`
      : "";
    return `${error.message}${correlation}`;
  }
  if (error instanceof Error) return error.message;
  return "An unexpected error occurred.";
}
