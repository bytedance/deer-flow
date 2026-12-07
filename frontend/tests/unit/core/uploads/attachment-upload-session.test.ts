import { queryObjects } from "node:v8";

import { expect, it, rs } from "@rstest/core";

import type { UploadResponse } from "@/core/uploads/api";
import {
  AttachmentUploadError,
  AttachmentUploadSession,
} from "@/core/uploads/attachment-upload-session";

const part = (
  name: string,
  file = new File([name], name, { type: "text/plain" }),
) => ({
  type: "file" as const,
  filename: name,
  mediaType: "text/plain",
  url: `blob:${name}`,
  file,
});
const response = (name: string): UploadResponse => ({
  success: true,
  files: [
    {
      filename: name,
      size: 5,
      path: name,
      virtual_path: `/uploads/${name}`,
      artifact_url: name,
    },
  ],
  message: "ok",
  skipped_files: [],
});

it("does not keep the original files alive after the draft drops them", async () => {
  class DraftFile extends File {}
  const attachment = (name: string) =>
    part(name, new DraftFile([name], name, { type: "text/plain" }));
  const session = new AttachmentUploadSession(async (_thread, files) =>
    response(files[0]!.name),
  );
  const stillAttached = attachment("keep.txt");
  await session.uploadAll("thread", [stillAttached, attachment("sent.txt")]);
  session.cancel(attachment("removed.txt"));

  // Count just this test's File subclass after a full GC, with the session
  // and one draft attachment still reachable.
  expect(queryObjects(DraftFile, { format: "count" })).toBe(1);
  expect(session.status(stillAttached)).toBe("uploaded");
});

it("retains success, retries only the failed file and never conflates equal filenames", async () => {
  const first = part("same.txt"),
    second = part("same.txt");
  const upload = rs.fn(async (_thread: string, files: File[]) => {
    if (files[0] === second.file && upload.mock.calls.length <= 2)
      throw new Error("offline");
    return response(files[0]!.name);
  });
  const session = new AttachmentUploadSession(upload);
  await expect(session.uploadAll("thread", [first, second])).rejects.toThrow(
    "offline",
  );
  expect(session.status(first)).toBe("uploaded");
  expect(session.status(second)).toBe("failed");
  expect(session.error(first)).toBeUndefined();
  expect(session.error(second)).toBe("offline");
  await session.retry(second);
  expect(session.status(second)).toBe("uploaded");
  expect(session.error(second)).toBeUndefined();
  await session.uploadAll("thread", [first, second]);
  expect(upload).toHaveBeenCalledTimes(3);
});

it("ignores a cancelled request's late success and prevents cross-thread reuse", async () => {
  const file = part("one.txt");
  let resolve!: (result: UploadResponse) => void;
  const upload = rs.fn(
    () =>
      new Promise<UploadResponse>((done) => {
        resolve = done;
      }),
  );
  const session = new AttachmentUploadSession(upload);
  const pending = session.uploadAll("thread", [file]);
  await Promise.resolve();
  session.cancel(file);
  resolve(response("one.txt"));
  await expect(pending).rejects.toThrow();
  expect(session.status(file)).toBe("cancelled");
  await expect(session.uploadAll("other", [file])).rejects.toThrow(
    "thread changed",
  );
});

it("deactivation cancels uploads and rejects late submissions", async () => {
  let uploadSignal: AbortSignal | undefined;
  const session = new AttachmentUploadSession(
    async (_thread, files, signal) => {
      uploadSignal = signal;
      session.deactivate();
      return response(files[0]!.name);
    },
  );
  const file = part("active.txt");
  await expect(session.uploadAll("thread", [file])).rejects.toMatchObject({
    code: "not_ready",
  });
  expect(uploadSignal?.aborted).toBe(true);
  expect(session.status(file)).toBe("cancelled");
  await expect(session.uploadAll("thread", [part("one.txt")])).rejects.toThrow(
    "inactive",
  );
});

it("reuses the upload receipt by URL when the part has no original File", async () => {
  const file = {
    type: "file" as const,
    filename: "legacy.txt",
    mediaType: "text/plain",
    url: "data:text/plain,legacy",
  };
  const upload = rs.fn(async () => response(file.filename));
  const session = new AttachmentUploadSession(upload);
  await session.uploadAll("thread", [file]);
  await session.uploadAll("thread", [{ ...file }]);
  expect(upload).toHaveBeenCalledTimes(1);
});

it("retains every failed attachment and its original cause independently of error text", async () => {
  const first = part("same.txt"),
    second = part("same.txt");
  const causes = [
    new Error("Attachments are not ready"),
    new Error("disk full"),
  ] as const;
  const upload = rs.fn(async (_thread: string, files: File[]) => {
    throw causes[files[0] === first.file ? 0 : 1];
  });
  const session = new AttachmentUploadSession(upload);
  const error = await session
    .uploadAll("thread", [first, second])
    .catch((error: unknown) => error);
  expect(error).toBeInstanceOf(AttachmentUploadError);
  expect(error).toMatchObject({
    code: "failed",
    message: "Attachments are not ready",
    cause: causes[0],
    failures: [
      { part: first, cause: causes[0] },
      { part: second, cause: causes[1] },
    ],
  });
});

it("distinguishes cancellation and inactive sessions from file failures", async () => {
  const file = part("one.txt");
  let resolve!: (result: UploadResponse) => void;
  const session = new AttachmentUploadSession(
    () =>
      new Promise<UploadResponse>((done) => {
        resolve = done;
      }),
  );
  const pending = session.uploadAll("thread", [file]);
  await Promise.resolve();
  session.cancel(file);
  resolve(response("one.txt"));
  await expect(pending).rejects.toMatchObject({
    code: "not_ready",
    failures: [],
  });
  session.deactivate();
  await expect(session.uploadAll("thread", [file])).rejects.toMatchObject({
    code: "inactive",
    failures: [],
  });
});

it("keeps non-Error rejection values available as structured causes", async () => {
  const file = part("one.txt");
  const cause = { code: "quota_exceeded", remaining: 0 };
  const session = new AttachmentUploadSession(async () => {
    // eslint-disable-next-line @typescript-eslint/only-throw-error -- Upload adapters may reject with arbitrary values.
    throw cause;
  });
  await expect(session.uploadAll("thread", [file])).rejects.toMatchObject({
    code: "failed",
    cause,
    failures: [{ part: file, cause }],
  });
});
