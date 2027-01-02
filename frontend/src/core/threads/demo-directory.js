// Keep static asset directories in sync with the harness thread_directory_name.
// URL builders also accept opaque external IDs and escape them as URL segments.
export function demoDirectoryName(threadId) {
  if (!/^[A-Za-z0-9_-]{1,64}$/.test(threadId) || !/[A-Z]/.test(threadId)) {
    return threadId;
  }
  return (
    "~" +
    Array.from(threadId, (c) =>
      c.charCodeAt(0).toString(16).padStart(2, "0"),
    ).join("")
  );
}
