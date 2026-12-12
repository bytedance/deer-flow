import type { ComponentProps } from "react";

// The shared PromptInput provider bypasses the form's maxFiles limit.
export const textOnlyPromptEvents = {
  onChangeCapture(event) {
    if (
      event.target instanceof HTMLInputElement &&
      event.target.type === "file"
    ) {
      event.target.value = "";
      event.stopPropagation();
    }
  },
  onDropCapture(event) {
    if (
      event.dataTransfer?.files?.length ||
      event.dataTransfer?.types?.includes("Files")
    ) {
      event.preventDefault();
      event.stopPropagation();
    }
  },
  onPasteCapture(event) {
    if (
      Array.from(event.clipboardData?.items ?? []).some(
        (item) => item.kind === "file",
      )
    ) {
      event.preventDefault();
      event.stopPropagation();
    }
  },
} satisfies Pick<
  ComponentProps<"div">,
  "onChangeCapture" | "onDropCapture" | "onPasteCapture"
>;
