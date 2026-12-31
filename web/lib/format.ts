const numberFormatter = new Intl.NumberFormat("en-US", {
  maximumFractionDigits: 2,
});

export function formatNumber(value: number | null | undefined): string {
  return value === null || value === undefined || !Number.isFinite(value)
    ? "—"
    : numberFormatter.format(value);
}

export function formatMoney(value: string | undefined): string {
  if (!value) return "—";
  const raw = value.trim().replace(/^\$/, "");
  if (!raw) return "—";
  const match = raw.match(/^([+-]?)(\d*)(?:\.(\d*))?$/);
  if (!match || (!match[2] && !match[3])) {
    return value.startsWith("$") ? value : `$${value}`;
  }

  const sign = match[1] === "-" ? "-" : "";
  const integer = (match[2] || "0").replace(/^0+(?=\d)/, "");
  const groupedInteger = integer.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const fraction = (match[3] ?? "").replace(/0+$/, "").padEnd(2, "0");
  return `${sign}$${groupedInteger}${fraction ? `.${fraction}` : ""}`;
}

export function formatDate(value: string | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return `${new Intl.DateTimeFormat("en-US", {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: "UTC",
  }).format(date)} UTC`;
}

export function displayValue(value: string | number | null | undefined): string {
  return value === null || value === undefined || value === ""
    ? "—"
    : String(value);
}
