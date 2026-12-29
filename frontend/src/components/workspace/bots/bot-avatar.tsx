import Image from "next/image";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { avatars } from "@/core/bots/api";
import { useI18n } from "@/core/i18n/hooks";

export function BotAvatar({ value = "bot" }: { value?: string }) {
  return value.startsWith("data:image/jpeg;base64,") ? (
    <Image
      unoptimized
      width={40}
      height={40}
      className="rounded-full"
      src={value}
      alt=""
    />
  ) : (
    <span aria-hidden className="text-2xl">
      {avatars[value as keyof typeof avatars]}
    </span>
  );
}

async function thumbnail(file: File) {
  if (
    file.size > 5 * 1024 * 1024 ||
    !["image/png", "image/jpeg", "image/webp"].includes(file.type)
  )
    throw new Error();
  const bitmap = await createImageBitmap(file);
  try {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 96;
    const context = canvas.getContext("2d");
    if (!context) throw new Error();
    const size = Math.min(bitmap.width, bitmap.height);
    context.fillStyle = "white";
    context.fillRect(0, 0, 96, 96);
    context.drawImage(
      bitmap,
      (bitmap.width - size) / 2,
      (bitmap.height - size) / 2,
      size,
      size,
      0,
      0,
      96,
      96,
    );
    const result = canvas.toDataURL("image/jpeg", 0.8);
    if (!result.startsWith("data:image/jpeg;base64,") || result.length > 16407)
      throw new Error();
    return result;
  } finally {
    bitmap.close();
  }
}

export function AvatarPicker({
  value,
  onChange,
  busy,
  setBusy,
}: {
  value: string;
  onChange: (value: string) => void;
  busy: boolean;
  setBusy: (busy: boolean) => void;
}) {
  const {
    t: { bots },
  } = useI18n();
  const [error, setError] = useState(false);
  return (
    <fieldset className="space-y-2" disabled={busy}>
      <legend className="text-sm font-medium">{bots.avatar}</legend>
      <div className="flex flex-wrap items-center gap-1">
        {Object.entries(avatars).map(([key, emoji]) => (
          <Button
            type="button"
            size="icon"
            variant={key === value ? "secondary" : "ghost"}
            aria-pressed={key === value}
            key={key}
            onClick={() => {
              setError(false);
              onChange(key);
            }}
          >
            {emoji}
          </Button>
        ))}
        {value.startsWith("data:") && <BotAvatar value={value} />}
      </div>
      <Input
        aria-label={bots.upload}
        type="file"
        accept="image/jpeg,image/png,image/webp"
        onChange={(event) => {
          const file = event.target.files?.[0];
          event.target.value = "";
          if (!file) return;
          setBusy(true);
          setError(false);
          void thumbnail(file)
            .then(onChange, () => setError(true))
            .finally(() => setBusy(false));
        }}
      />
      {error && (
        <p role="alert" className="text-destructive text-sm">
          {bots.avatarError}
        </p>
      )}
    </fieldset>
  );
}
