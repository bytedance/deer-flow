/** Upload policy and a sequential, non-replaying workflow over the host transport. */
import { definiteWriteRejection, enc } from "../shared/transport.mjs";

const FILE_LIMIT = 50;
export const MAX_UPLOAD_MIB = 50;
const MAX_BYTES = MAX_UPLOAD_MIB * 1024 * 1024;
const parsingConfirmed = new Set(["queued", "running", "completed"]);
const DIGITS = /^[0-9]+$/;
const NATIVE_ID = /[^A-Za-z0-9_-]/;
const BAD_NAME = /[/\\\p{Cc}\p{Cs}]/u;
const CHEROKEE = /[\u13A0-\u13F5\u13F8-\u13FD\uAB70-\uABBF]/u;

const asFiles = value => Array.from(value?.files ?? value ?? []);
const validId = value => typeof value === "string" && value.length > 0 && value.length <= 256 && !NATIVE_ID.test(value);
const sizeOf = value => Number.isSafeInteger(value) && value >= 1 && value <= MAX_BYTES;
const nameOf = value => typeof value === "string" && value !== "" && value !== "." && value !== ".." &&
  !BAD_NAME.test(value) && [...value].length <= 255;

// Build a default Unicode (not locale-specific) folded comparison key. Case
// mappings are per code point to avoid contextual final sigma; Cherokee folds
// up, and Turkish dotless i stays distinct in the default fold.
function foldedName(value) {
  return [...value.normalize("NFC")].map(char =>
    char === "ı" ? char : CHEROKEE.test(char) ? char.toUpperCase() :
      char.toLowerCase().toUpperCase().toLowerCase(),
  ).join("").normalize("NFC");
}

export function validateUploadFiles(value) {
  const files = asFiles(value);
  if (!files.length) return { code:"empty", file:null };
  if (files.length > FILE_LIMIT) return { code:"too-many", file:files[FILE_LIMIT] };
  const seen = new Set();
  for (const file of files) {
    if (!nameOf(file?.name)) return { code:"name", file };
    if (!sizeOf(file?.size)) return { code:"size", file };
    const key = foldedName(file.name);
    if (seen.has(key)) return { code:"duplicate", file };
    seen.add(key);
  }
  return null;
}

const validChunks = (size, overlap) =>
  Number.isSafeInteger(size) && size >= 64 && size <= 8192 &&
  Number.isSafeInteger(overlap) && overlap >= 0 && overlap <= 4096 && overlap < size;

export function uploadProcessing(supported = new Set(), requested = {}) {
  const result = {};
  if (supported.has("summary_enabled")) {
    const summary = requested.summary === undefined ? "" : requested.summary;
    if (summary === "true" || summary === "false") result.summary_enabled = summary === "true";
    else if (summary !== "") throw new RangeError("Invalid summary setting");
  }
  if (supported.has("chunk_size") && supported.has("chunk_overlap")) {
    const size = requested.chunkSize !== undefined ? requested.chunkSize :
      requested.chunk_size !== undefined ? requested.chunk_size : "";
    const overlap = requested.chunkOverlap !== undefined ? requested.chunkOverlap :
      requested.chunk_overlap !== undefined ? requested.chunk_overlap : "";
    if (size !== "" || overlap !== "") {
      if (typeof size !== "string" || !DIGITS.test(size) || typeof overlap !== "string" || !DIGITS.test(overlap) ||
          !validChunks(Number(size), Number(overlap))) throw new RangeError("Invalid chunk settings");
      result.chunk_size = Number(size);
      result.chunk_overlap = Number(overlap);
    }
  }
  return result;
}

function processingHeader(processing) {
  const fields = Object.keys(processing);
  if (!fields.length) return "";
  if (fields.some(key => !["summary_enabled","chunk_size","chunk_overlap"].includes(key)) ||
      (fields.includes("summary_enabled") && typeof processing.summary_enabled !== "boolean") ||
      (fields.some(key => key.startsWith("chunk_")) && !validChunks(processing.chunk_size, processing.chunk_overlap))) {
    throw new RangeError("Invalid upload processing payload");
  }
  // Copy the admitted values so accidental callers cannot serialize untrusted prototypes.
  return JSON.stringify(Object.fromEntries(fields.map(key => [key,processing[key]])));
}

function boundedError(cause, message) {
  const error = new Error(message);
  if (Number.isInteger(cause?.status) && cause.status >= 100 && cause.status <= 599) error.status = cause.status;
  return error;
}

/**
 * api resolves the parsed response from the existing scoped Gateway, not a raw
 * Response. A tag PUT is a separate mutation after a verified upload identity;
 * stop instead of retrying or risking the remainder on any uncertain result.
 */
export async function submitUploadBatch({
  api, uploadPath, tagPath, files:selection, tagIds = [], processing = {}, signal, onState = () => {},
}) {
  let completed = 0, processingNeedsReview = 0;
  const result = stage => ({ completed, stopped:stage !== null, stage,
    ...(processingNeedsReview ? { processingNeedsReview } : {}),
  });
  if (signal?.aborted) return result("aborted");
  const files = asFiles(selection);
  const failure = validateUploadFiles(files);
  if (failure) throw Object.assign(new RangeError("Invalid upload files"), { code:failure.code });
  if (!Array.isArray(tagIds) || tagIds.length > 32 || new Set(tagIds).size !== tagIds.length ||
      tagIds.some(tag => !validId(tag)) || (tagIds.length && typeof tagPath !== "function")) {
    throw new RangeError("Invalid upload tags");
  }
  const tags = [...tagIds];
  const encoded = processingHeader(processing);
  const headers = { "Content-Type":"application/octet-stream", ...(encoded ? { "X-Processing-Options":encoded } : {}) };

  for (const [index,file] of files.entries()) {
    if (signal?.aborted) return result("aborted");
    onState(index,"sending");
    if (signal?.aborted) return result("aborted");
    let accepted;
    try {
      accepted = await api(uploadPath + "?filename=" + enc(file.name), { method:"POST", body:file, headers:{...headers}, signal });
    } catch (cause) {
      if (signal?.aborted) return result("aborted");
      const error = boundedError(cause, "File submission did not confirm acceptance");
      onState(index,definiteWriteRejection(error) ? "rejected" : "unknown",error);
      return result("upload");
    }
    const document = accepted?.document_id;
    if (!validId(document)) {
      if (signal?.aborted) return result("aborted");
      onState(index,"unknown",new Error("File submission did not return a verified document identity"));
      return result("upload");
    }
    completed++;
    // The provider can save a file but fail to enqueue parsing. An accepted
    // document ID verifies storage, not that a processing task was submitted.
    const processingOK = parsingConfirmed.has(accepted.state) && accepted.provider_state !== "unprocessed";
    if (!processingOK) processingNeedsReview++;
    if (signal?.aborted) return result("aborted");
    onState(index,processingOK ? "submitted" : "processing-review");
    if (signal?.aborted) return result("aborted");
    if (!tags.length) continue;
    try {
      await api(tagPath(document), { method:"PUT", data:{ tag_ids:[...tags] }, signal });
    } catch (cause) {
      if (signal?.aborted) return result("aborted");
      onState(index,"tag-error",boundedError(cause, "File accepted; its tag update was not confirmed"));
      return result("tag");
    }
    if (signal?.aborted) return result("aborted");
    onState(index,processingOK ? "tagged" : "processing-review");
  }
  return result(signal?.aborted ? "aborted" : null);
}
