import { cn } from "@/lib/utils";

export type XiaoeMarkProps = {
  className?: string;
};

/**
 * XIAOE / 小易 brand mark: a geometric "X" with a diamond spark at its center.
 * Uses currentColor for the strokes so it adapts to light/dark surfaces.
 */
export function XiaoeMark({ className }: XiaoeMarkProps) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
      focusable="false"
      className={cn("size-5 shrink-0", className)}
    >
      <path
        d="M5 5L9.6 9.6M19 5L14.4 9.6M5 19L9.6 14.4M19 19L14.4 14.4"
        stroke="currentColor"
        strokeWidth="2.1"
        strokeLinecap="round"
      />
      <path
        d="M12 8.1L15.9 12L12 15.9L8.1 12L12 8.1Z"
        fill="var(--df-accent, var(--primary))"
      />
    </svg>
  );
}

export default XiaoeMark;
