"use client";

import { ConsoleApiError } from "./errors";
import type { PolicyRollback, PolicyUpdate } from "./types";

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(init.headers as Record<string, string> | undefined),
  };
  if (init.body !== undefined) headers["Content-Type"] = "application/json";

  let response: Response;
  try {
    response = await fetch(path, { ...init, headers, cache: "no-store" });
  } catch {
    throw new ConsoleApiError("The console API could not be reached.", {
      code: "console_unreachable",
    });
  }

  let text: string;
  try {
    text = await response.text();
  } catch {
    throw new ConsoleApiError("The console API could not be reached.", {
      code: "console_unreachable",
    });
  }
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text) as unknown;
    } catch {
      payload = null;
    }
  }

  if (!response.ok) {
    const body =
      payload !== null && typeof payload === "object" && !Array.isArray(payload)
        ? (payload as Record<string, unknown>)
        : {};
    const error =
      body.error !== null && typeof body.error === "object" && !Array.isArray(body.error)
        ? (body.error as Record<string, unknown>)
        : {};
    throw new ConsoleApiError(
      typeof error.message === "string"
        ? error.message
        : `The console API returned HTTP ${response.status}.`,
      {
        status: response.status,
        code: typeof error.code === "string" ? error.code : "console_api_error",
        correlationId:
          typeof body.correlation_id === "string" ? body.correlation_id : undefined,
        payload: payload ?? undefined,
      },
    );
  }

  if (text && payload === null) {
    throw new ConsoleApiError("The console API returned a non-JSON response.");
  }
  return payload as T;
}

export const consoleApi = {
  listPolicies: () => request<unknown>("/api/policies"),
  listAggregates: () => request<unknown>("/api/aggregates"),
  getRequest: (id: string) =>
    request<unknown>(`/api/requests/${encodeURIComponent(id)}`),
  updatePolicy: (name: string, body: PolicyUpdate) =>
    request<unknown>(`/api/policies/${encodeURIComponent(name)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  rollbackPolicy: (name: string, body: PolicyRollback) =>
    request<unknown>(`/api/policies/${encodeURIComponent(name)}/rollback`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
};
