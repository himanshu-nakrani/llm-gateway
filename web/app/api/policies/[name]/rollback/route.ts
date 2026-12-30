import { NextResponse } from "next/server";
import { gatewayErrorResponse, rollbackPolicy } from "@/lib/gateway-server";
import type { PolicyRollback } from "@/lib/types";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ name: string }> };

export async function POST(request: Request, context: Context): Promise<NextResponse> {
  const body = await request.json().catch(() => null);
  if (body === null || typeof body !== "object" || Array.isArray(body)) {
    return NextResponse.json(
      { error: { code: "invalid_request", message: "A JSON rollback request is required." } },
      { status: 400 },
    );
  }

  try {
    const { name } = await context.params;
    return NextResponse.json(await rollbackPolicy(name, body as PolicyRollback));
  } catch (error) {
    return gatewayErrorResponse(error);
  }
}
