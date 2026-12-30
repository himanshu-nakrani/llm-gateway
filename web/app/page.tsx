import Console from "@/components/Console";
import { getErrorMessage } from "@/lib/errors";
import { listAggregates, listPolicies } from "@/lib/gateway-server";
import { normalizeAggregates, normalizePolicies } from "@/lib/normalize";

export const dynamic = "force-dynamic";

export default async function Page() {
  const policiesRequest = listPolicies().then(normalizePolicies);
  const aggregatesRequest = listAggregates().then(normalizeAggregates);
  const [policiesResult, aggregatesResult] = await Promise.allSettled([
    policiesRequest,
    aggregatesRequest,
  ] as const);

  return (
    <Console
      initialPolicies={policiesResult.status === "fulfilled" ? policiesResult.value : []}
      initialAggregates={aggregatesResult.status === "fulfilled" ? aggregatesResult.value : []}
      initialPolicyError={
        policiesResult.status === "rejected" ? getErrorMessage(policiesResult.reason) : null
      }
      initialAggregateError={
        aggregatesResult.status === "rejected" ? getErrorMessage(aggregatesResult.reason) : null
      }
    />
  );
}
