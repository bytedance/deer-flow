# File attachments and previews

## Attachments and downloads

Attachments show individual ready, uploading, uploaded, failed and cancelled states.
Failed uploads retain per-file error details; session-state messages remain localized.
Retry a failed file or remove it before sending again; successful uploads and the
message draft are retained. File cards share format icons and preserve extensions
in long filenames. Sent attachments open in the right-hand artifact panel.
Single-file downloads show preparation and retry feedback while preventing duplicate
requests. Unsupported formats offer the original file for download.
Public Showcase files keep their standalone viewer and download controls available
without requiring sign-in.

For an HTML or SVG artifact, choose **Open in new window** to preview the saved
file. DeerFlow displays HTML in a sandboxed frame and SVG as an image. Choose
**Download** to save the original file. The Gateway serves direct links to these
files as attachments.

HTML report previews resolve relative and empty `<base href>` values against
the saved artifact URL. An invalid base address falls back to that URL, and a
base that only sets a link target still receives an artifact resource address.
Reports with an empty base keep page-local table-of-contents links inside the
preview while ordinary relative links resolve against the saved artifact.
Page-local links accept surrounding URL whitespace. Browser-loaded scripts and
stylesheets retain their integrity checks when their URLs are normalized.
Imported report stylesheets also load when CSS comments separate `@import`
from its quoted filename or `url()` reference.
Normalized CSS addresses preserve escaped quotes inside quoted references.
These adjustments apply to the preview; downloads preserve the original HTML.

Deployments can add binary readers through the optional `artifactPreviews` browser
contribution; see the [plugin contract](../full-stack-plugins.md#artifact-previews).

## What can the model see in an attachment?

Uploading a file to a chat does not automatically send the whole file to the
model. DeerFlow gives the agent a list of attachments with their names and
paths under `/mnt/user-data/uploads/`. It can also include a short outline or
text preview when available.

- **Text and Markdown.** The agent can use `read_file` to read a section or
  `grep` to find a phrase.
- **PDF and Office documents.** A browser preview does not give the model the
  document's contents. If the deployment enables
  [automatic conversion](../../backend/docs/API.md#upload-files) and conversion
  succeeds, the agent can read the Markdown copy. Conversion is off by default.
- **Images.** With a vision-capable model configured with `supports_vision: true`,
  the agent can call `view_image` to include the image in a subsequent model
  request. A text-only model cannot see the pixels.

For example, to ask about the colors in a PDF chart, attach a screenshot of
the chart and ask a vision-capable model to inspect it.

## Quote and rewrite a passage

Select text in a Markdown artifact or its source editor to open the selection
toolbar. **Add to conversation** attaches the passage to the main composer;
**Ask in side chat** opens a follow-up alongside the conversation. Both carry
the selected text and file path, plus the source line range when available. You can
add several quotations before sending your question. Assistant replies already
offer the same two quotation actions.

For a writable output file, **Rewrite selection** opens side chat with that
passage. Describe the change and choose **Rewrite selection** in the side-chat
composer. Use the regular send action to ask a question about the passage and
end the pending rewrite. Once the rewrite finishes, choose
**Review replacement**, inspect or adjust the proposed text, and choose
**Apply to draft**. This replaces exactly the selected source range and opens
the file's editor. **Save** publishes the draft using the existing revision
check. Everything before and after the selected range stays unchanged.

The edit survives switching from the artifact panel to side chat. Changing
the draft, changing its saved revision, or starting a run prevents stale edits
from being applied or saved. Edits stay in memory for the current conversation.
Switching conversations, discarding the side chat, or clearing its selected
references cancels the pending rewrite.
Nothing writes to the file until you explicitly save it.

Selections support up to 12,000 characters. Markdown may hide formatting markers,
so a rendered selection is rewritable only when the renderer can verify its
exact source range. For other selections, quote the passage or switch to
**View source** to choose an exact range. HTML and CSV/TSV use source selections;
binary previews do not expose text selections. Truncated previews can be quoted
but require **Load full file** before rewriting. Read-only artifacts, demos,
and files outside the output directory cannot be rewritten.

## Office artifact preview extension

The optional [Office preview package](https://github.com/deer-flow/deerflow-extension-office-preview#readme)
adds read-only XLSX, DOCX and PPTX readers with search, worksheet/page navigation,
Word outlines, PowerPoint thumbnails and per-file reading preferences. It requires
the artifact-preview host contribution and operator installation; it is not enabled
by a catalog entry alone. Legacy binary Office files retain the download fallback.
Previews also work over LAN HTTP. Reading preferences use the file's ETag when
available, with an optional content hash on secure origins; without either, files
still open but reading preferences are not restored.
Office preview validates ZIP metadata before loading, prepares files in a cancellable
Worker with a deadline, and limits XML/layout and image sizes before DOM rendering.
Word XML/model preparation and PPT conversion run in that Worker; the UI receives
bounded models with images and document relationships preserved.
Files exceeding preview budgets retain the original-file download fallback.

See the [Office package guide](https://github.com/deer-flow/deerflow-extension-office-preview#readme)
for compatible DeerFlow versions, supported formats and resource limits. To install
the published package from the DeerFlow checkout root:

```bash
make extension-install SOURCE="deerflow-extension-office-preview==0.1.0"
```

Apply the repository's configuration and restart Gateway.
