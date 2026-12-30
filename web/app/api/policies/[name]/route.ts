import { NextResponse } from "next/server";
import { gatewayErrorResponse, updatePolicy } from "@/lib/gateway-server";
import type { PolicyUpdate } from "@/lib/types";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ name: string }> };

export async function PUT(request: Request, context: Context): Promise<NextResponse> {
  const body = await request.json().catch(() => null);
  if (body === null || typeof body !== "object" || Array.isArray(body)) {
    return NextResponse.json(
      { error: { code: "invalid_request", message: "A JSON policy update is required." } },
      { status: 400 },
    );
  }

  try {
    const { name } = await context.params;
    return NextResponse.json(await updatePolicy(name, body as PolicyUpdate));
  } catch (error) {
    return gatewayErrorResponse(error);
  }
}
