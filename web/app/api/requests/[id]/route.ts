import { NextResponse } from "next/server";
import { gatewayErrorResponse, getRequest } from "@/lib/gateway-server";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ id: string }> };

export async function GET(_request: Request, context: Context): Promise<NextResponse> {
  try {
    const { id } = await context.params;
    return NextResponse.json(await getRequest(id));
  } catch (error) {
    return gatewayErrorResponse(error);
  }
}
