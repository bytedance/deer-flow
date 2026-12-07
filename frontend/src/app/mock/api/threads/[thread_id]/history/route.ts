import type { NextRequest } from "next/server";

import { readStaticDemoThread } from "../../static-demo-fs";

export async function POST(
  _request: NextRequest,
  { params }: { params: Promise<{ thread_id: string }> },
) {
  const threadId = (await params).thread_id;
  const json = await readStaticDemoThread(threadId);
  if (!json) {
    return new Response("Thread not found", { status: 404 });
  }
  if (Array.isArray(json.history)) {
    return Response.json(json);
  }
  return Response.json([json]);
}
