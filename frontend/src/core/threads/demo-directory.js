// Keep this mapping in sync with deerflow.utils.thread_id.thread_directory_name.
// Non-thread strings used in display URLs are escaped by the URL builder.
export function demoDirectoryName(threadId) {
  if (
    !/^[A-Za-z0-9_-]{1,64}$/.test(threadId) ||
    threadId === threadId.toLowerCase()
  ) {
    return threadId;
  }
  const hex = Array.from(threadId, (letter) =>
    letter.charCodeAt(0).toString(16).padStart(2, "0"),
  );
  return "~" + hex.join("");
}
