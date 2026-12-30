import { NextResponse } from "next/server";
import { gatewayErrorResponse, listAggregates } from "@/lib/gateway-server";

export const dynamic = "force-dynamic";

export async function GET(): Promise<NextResponse> {
  try {
    return NextResponse.json(await listAggregates());
  } catch (error) {
    return gatewayErrorResponse(error);
  }
}
