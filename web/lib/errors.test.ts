import { describe, expect, it } from "vitest";

import { ConsoleApiError, getErrorMessage } from "./errors";

describe("getErrorMessage", () => {
  it("appends the correlation ID to a console API error message", () => {
    // Arrange
    const error = new ConsoleApiError("The policy changed.", {
      correlationId: "corr-123",
    });

    // Act
    const result = getErrorMessage(error);

    // Assert
    expect(result).toBe("The policy changed. Correlation ID: corr-123.");
  });

  it("does not add correlation punctuation when no correlation ID exists", () => {
    // Arrange
    const error = new ConsoleApiError("The policy changed.");

    // Act
    const result = getErrorMessage(error);

    // Assert
    expect(result).toBe("The policy changed.");
  });

  it("uses the message from an ordinary Error", () => {
    // Arrange
    const error = new Error("Invalid policy document");

    // Act
    const result = getErrorMessage(error);

    // Assert
    expect(result).toBe("Invalid policy document");
  });

  it.each([null, undefined, "failure", 42])(
    "uses a safe fallback for non-Error value %s",
    (value) => {
      // Act
      const result = getErrorMessage(value);

      // Assert
      expect(result).toBe("An unexpected error occurred.");
    },
  );
});
