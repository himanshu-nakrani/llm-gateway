import { NextResponse } from "next/server";
import { gatewayErrorResponse, listPolicies } from "@/lib/gateway-server";

export const dynamic = "force-dynamic";

export async function GET(): Promise<NextResponse> {
  try {
    return NextResponse.json(await listPolicies());
  } catch (error) {
    return gatewayErrorResponse(error);
  }
}
