import { describe, expect, it } from "vitest";

import {
  displayValue,
  formatDate,
  formatMoney,
  formatNumber,
} from "./format";

describe("formatNumber", () => {
  it("groups an exactly representable integer beyond the safe-integer boundary", () => {
    // Arrange
    const value = 9_007_199_254_740_992;

    // Act
    const result = formatNumber(value);

    // Assert
    expect(result).toBe("9,007,199,254,740,992");
  });

  it("rounds fractional values to at most two digits", () => {
    // Arrange
    const value = 12.345;

    // Act
    const result = formatNumber(value);

    // Assert
    expect(result).toBe("12.35");
  });

  it("displays zero as zero", () => {
    // Arrange
    const value = 0;

    // Act
    const result = formatNumber(value);

    // Assert
    expect(result).toBe("0");
  });

  it.each([null, undefined])("uses a placeholder for missing value %s", (value) => {
    // Act
    const result = formatNumber(value);

    // Assert
    expect(result).toBe("—");
  });

  it.each([Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY])(
    "uses a placeholder for nonfinite value %s",
    (value) => {
      // Act
      const result = formatNumber(value);

      // Assert
      expect(result).toBe("—");
    },
  );
});

describe("formatMoney", () => {
  it("preserves every digit of a huge decimal string beyond JS safe integers", () => {
    // Arrange
    const value = "9007199254740993.1200";

    // Act
    const result = formatMoney(value);

    // Assert
    expect(result).toBe("$9,007,199,254,740,993.12");
  });

  it("groups the integer part without converting through Number", () => {
    // Arrange
    const value = "1234567890123456789.5";

    // Act
    const result = formatMoney(value);

    // Assert
    expect(result).toBe("$1,234,567,890,123,456,789.50");
  });

  it.each([
    ["+12.5", "$12.50"],
    ["-12.5", "-$12.50"],
  ])("formats the sign in %s without changing its meaning", (value, expected) => {
    // Act
    const result = formatMoney(value);

    // Assert
    expect(result).toBe(expected);
  });

  it("supplies a zero integer part for a leading-decimal value", () => {
    // Arrange
    const value = ".5";

    // Act
    const result = formatMoney(value);

    // Assert
    expect(result).toBe("$0.50");
  });

  it.each([
    ["12.3400", "$12.34"],
    ["12.000", "$12.00"],
  ])("removes insignificant trailing zeros from %s", (value, expected) => {
    // Act
    const result = formatMoney(value);

    // Assert
    expect(result).toBe(expected);
  });

  it("displays a zero amount as zero dollars", () => {
    // Arrange
    const value = "0";

    // Act
    const result = formatMoney(value);

    // Assert
    expect(result).toBe("$0.00");
  });

  it.each([undefined, "", "   ", "$"])(
    "uses a placeholder for missing amount %s",
    (value) => {
      // Act
      const result = formatMoney(value);

      // Assert
      expect(result).toBe("—");
    },
  );

  it.each(["not-money", "$not-money"])(
    "keeps invalid nonempty amount %s visible",
    (value) => {
      // Act
      const result = formatMoney(value);

      // Assert
      expect(result).toBe("$not-money");
    },
  );
});

describe("formatDate", () => {
  it("renders an instant in UTC rather than the host timezone", () => {
    // Arrange
    const value = "2026-01-02T03:04:05Z";

    // Act
    const result = formatDate(value);

    // Assert
    expect(result).toBe("Jan 2, 2026, 3:04 AM UTC");
  });

  it("returns an invalid date string unchanged for diagnosis", () => {
    // Arrange
    const value = "not-a-date";

    // Act
    const result = formatDate(value);

    // Assert
    expect(result).toBe(value);
  });

  it.each([undefined, ""])("uses a placeholder for missing date %s", (value) => {
    // Act
    const result = formatDate(value);

    // Assert
    expect(result).toBe("—");
  });
});

describe("displayValue", () => {
  it.each([0, "0"])("preserves zero value %s", (value) => {
    // Act
    const result = displayValue(value);

    // Assert
    expect(result).toBe("0");
  });

  it.each([null, undefined, ""])("uses a placeholder for empty value %s", (value) => {
    // Act
    const result = displayValue(value);

    // Assert
    expect(result).toBe("—");
  });
});
