import type { NextRequest } from "next/server";

import {
  createStaticDemoArtifactResponse,
  resolveStaticDemoArtifactFile,
} from "../../../static-demo-fs";

export async function GET(
  request: NextRequest,
  {
    params,
  }: {
    params: Promise<{
      thread_id: string;
      artifact_path?: string[] | undefined;
    }>;
  },
) {
  const { thread_id: threadId, artifact_path: artifactSegments = [] } =
    await params;
  const file = await resolveStaticDemoArtifactFile(threadId, artifactSegments);
  if (!file) {
    return new Response("File not found", { status: 404 });
  }

  return createStaticDemoArtifactResponse(file, {
    rangeHeader: request.headers.get("Range"),
    ifRangeHeader: request.headers.get("If-Range"),
    download: request.nextUrl.searchParams.get("download") === "true",
    signal: request.signal,
  });
}
