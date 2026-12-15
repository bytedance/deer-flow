"use client";

import { ArrowUpRight, Mail, PenLine } from "lucide-react";

import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import type { BlogAuthor } from "@/core/blog";
import { cn } from "@/lib/utils";

function AuthorEmail({ email, compact }: { email: string; compact: boolean }) {
  const link = (
    <a
      href={`mailto:${email}`}
      aria-label={email}
      className={cn(
        "text-muted-foreground hover:text-foreground inline-flex items-center",
        compact
          ? "hover:bg-secondary -mx-2 size-11 shrink-0 justify-center rounded-md sm:-mx-1 sm:size-7"
          : "min-w-0 gap-2 underline-offset-4 hover:underline",
      )}
    >
      <Mail className="size-4 shrink-0" aria-hidden />
      {!compact && <span className="wrap-anywhere">{email}</span>}
    </a>
  );
  if (!compact) return link;
  return (
    <Tooltip>
      <TooltipTrigger asChild>{link}</TooltipTrigger>
      <TooltipContent side="bottom" className="max-w-[90vw] py-1 wrap-anywhere">
        {email}
      </TooltipContent>
    </Tooltip>
  );
}

export function PostByline({ authors }: { authors: BlogAuthor[] }) {
  if (!authors.length) return null;
  const multiple = authors.length > 1;
  return (
    <address
      className={cn(
        "mt-3 flex items-start gap-2 text-sm not-italic",
        multiple && "pb-2",
      )}
    >
      <PenLine
        className={cn(
          "text-muted-foreground size-4 shrink-0",
          multiple ? "mt-3.5 sm:mt-1.5" : "mt-0.5",
        )}
        aria-hidden
      />
      {/* Clip separators at the start of wrapped rows. */}
      <span className="-ms-2 flex min-w-0 flex-wrap items-center gap-x-7 overflow-x-clip px-2">
        {authors.map(({ name, url, email }, index) => (
          <span
            key={`${index}-${name}`}
            className={cn(
              "relative flex min-w-0 items-center gap-2",
              multiple ? "min-h-11 sm:min-h-7" : "flex-wrap gap-x-5",
            )}
          >
            {index > 0 && (
              <span
                aria-hidden
                className="text-muted-foreground absolute -start-4"
              >
                ·
              </span>
            )}
            {url ? (
              <a
                href={url}
                rel="author noopener noreferrer"
                target="_blank"
                className="inline-flex min-w-0 items-center gap-0.5 font-medium text-[var(--df-accent)] underline-offset-4 hover:underline"
              >
                <span className="wrap-anywhere">{name}</span>
                <ArrowUpRight className="size-3.5 shrink-0" aria-hidden />
              </a>
            ) : (
              <span className="font-medium wrap-anywhere">{name}</span>
            )}
            {email && <AuthorEmail email={email} compact={multiple} />}
          </span>
        ))}
      </span>
    </address>
  );
}
