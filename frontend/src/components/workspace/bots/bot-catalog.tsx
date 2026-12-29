import { ExternalLink } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { type Options, type Policy, skillIds } from "@/core/bots/api";
import { useI18n } from "@/core/i18n/hooks";

export function unavailable(policy: Policy, options: Options) {
  const models = new Set([
    "default",
    "fixture",
    ...options.models.map(({ id }) => "deerflow:" + id),
  ]);
  if (options.model) models.add("host");
  const skills = new Set([
    ...skillIds,
    ...options.marketplace.map(({ id }) => "skill:" + id),
  ]);
  const tools = new Set(options.mcp.map(({ id }) => id));
  const missingModel = !models.has(policy.model);
  const missingSkills = policy.skills.filter((id) => !skills.has(id));
  const missingMcp = policy.mcp?.filter((id) => !tools.has(id)) ?? [];
  const unverifiedModel =
    missingModel &&
    policy.model.startsWith("deerflow:") &&
    options.unavailable.includes("models");
  const skillsOffline = options.unavailable.includes("marketplace");
  const mcpOffline = options.unavailable.includes("mcp");
  const unverifiedSkills = skillsOffline ? missingSkills : [];
  const unverifiedMcp = mcpOffline ? missingMcp : [];
  return {
    unverifiedSkills,
    unverifiedMcp,
    model: missingModel && !unverifiedModel,
    skills: skillsOffline ? [] : missingSkills,
    mcp: mcpOffline ? [] : missingMcp,
    tools: policy.tools.filter((id) => !options.tools.includes(id)),
    unverified: [
      ...(unverifiedModel ? [policy.model] : []),
      ...unverifiedSkills,
      ...unverifiedMcp,
    ],
  };
}

function Search({
  label,
  value,
  onChange,
}: {
  label: string;
  value: string;
  onChange: (query: string) => void;
}) {
  return (
    <Input
      type="search"
      aria-label={label}
      placeholder={label}
      value={value}
      onChange={(event) => onChange(event.target.value)}
      onKeyDown={(event) => {
        if (event.key === "Enter") event.preventDefault();
      }}
    />
  );
}

export function ModelPicker({
  options,
  value,
  missing,
  onChange,
}: {
  options: Options;
  value: string;
  missing: boolean;
  onChange: (next: string) => void;
}) {
  const {
    t: { bots, capabilities },
  } = useI18n();
  const [query, setQuery] = useState("");
  const needle = query.trim().toLowerCase();
  const matches = options.models.filter(({ id, label }) =>
    [id, label].some((text) => text.toLowerCase().includes(needle)),
  );
  const current = options.models.find(({ id }) => value === "deerflow:" + id);
  return (
    <div className="grid min-w-0 gap-2">
      <label htmlFor="bot-model" className="text-sm font-medium">
        {bots.model}
      </label>
      {options.models.length > 0 && (
        <Search label={bots.searchModels} value={query} onChange={setQuery} />
      )}
      <select
        id="bot-model"
        className="bg-background h-10 min-w-0 rounded-md border px-2 text-sm"
        value={value}
        onChange={(event) => {
          onChange(event.target.value);
          setQuery("");
        }}
      >
        <option value="default">
          {bots.automatic} · {options.model ?? bots.fixture}
        </option>
        <option value="fixture">{bots.fixture}</option>
        {options.model && <option value="host">{options.model}</option>}
        {missing && (
          <option value={value} disabled>
            {bots.unavailable} · {value}
          </option>
        )}
        {current && !matches.includes(current) && (
          <option value={value}>{current.label}</option>
        )}
        {matches.length > 0 && (
          <optgroup label={bots.deerflowModels}>
            {matches.map(({ id, label }) => (
              <option key={id} value={"deerflow:" + id}>
                {label === id ? label : label + " · " + id}
              </option>
            ))}
          </optgroup>
        )}
      </select>
      {needle && !matches.length && (
        <p role="status" className="text-muted-foreground text-sm">
          {capabilities.noResults}
        </p>
      )}
    </div>
  );
}

type Entry = {
  id: string;
  label: string;
  server?: string;
  description?: string;
};
export function CatalogPicker({
  kind,
  incomplete,
  unverified,
  items,
  value,
  onChange,
}: {
  kind: "marketplace" | "mcp";
  incomplete: boolean;
  unverified: string[];
  items: Entry[];
  value: string[];
  onChange: (next: string[]) => void;
}) {
  const {
    t: { bots, capabilities },
  } = useI18n();
  const [query, setQuery] = useState("");
  const needle = query.trim().toLowerCase();
  const skills = kind === "marketplace";
  const groups = new Map<string, Entry[]>();
  for (const item of items) {
    const server = item.server ?? "";
    if (
      ![item.id, item.label, item.description ?? "", server].some((text) =>
        text.toLowerCase().includes(needle),
      )
    )
      continue;
    const group = groups.get(server) ?? [];
    group.push(item);
    groups.set(server, group);
  }
  const selected = new Set(value);
  return (
    <fieldset className="min-w-0 space-y-2 text-sm">
      <legend className="font-medium">
        {bots[kind]} · {items.filter(({ id }) => selected.has(id)).length}/
        {items.length}
      </legend>
      <p className="text-muted-foreground">
        {skills ? bots.marketHint : bots.mcpHint}
      </p>
      <Button asChild variant="link" size="sm" className="px-0">
        <Link
          target="_blank"
          rel="noopener noreferrer"
          href={
            skills
              ? "/workspace/capabilities?tab=skills"
              : "/workspace/capabilities?tab=plugins"
          }
        >
          {skills ? bots.marketLink : bots.mcpLink}
          <ExternalLink aria-hidden />
        </Link>
      </Button>
      {unverified.map((id) => (
        <Button
          key={id}
          type="button"
          variant="outline"
          className="flex h-auto max-w-full py-2 wrap-anywhere whitespace-normal"
          onClick={() => onChange(value.filter((entry) => entry !== id))}
        >
          {bots.removeUnverified}: {id}
        </Button>
      ))}
      {items.length > 0 && (
        <Search
          label={skills ? capabilities.searchSkills : bots.searchMcp}
          value={query}
          onChange={setQuery}
        />
      )}
      {!groups.size ? (
        <p className="text-muted-foreground" role="status">
          {items.length
            ? capabilities.noResults
            : incomplete
              ? bots.unavailable
              : bots.notOffered}
        </p>
      ) : (
        <div className="max-h-64 divide-y overflow-y-auto rounded-md border">
          {Array.from(groups, ([server, entries]) => (
            <fieldset key={server} className="min-w-0">
              {server && (
                <legend className="bg-muted w-full px-3 py-2 font-medium wrap-anywhere">
                  {server}
                </legend>
              )}
              {entries.map(({ id, label, description }) => (
                <label
                  key={id}
                  className="hover:bg-accent flex cursor-pointer items-start gap-2 p-3"
                >
                  <input
                    type="checkbox"
                    className="mt-1"
                    aria-label={label}
                    checked={selected.has(id)}
                    onChange={(event) =>
                      onChange(
                        event.target.checked
                          ? [...value, id]
                          : value.filter((entry) => entry !== id),
                      )
                    }
                  />
                  <span className="wrap-anywhere">
                    {label}
                    {description && (
                      <span className="text-muted-foreground mt-1 block">
                        {description}
                      </span>
                    )}
                  </span>
                </label>
              ))}
            </fieldset>
          ))}
        </div>
      )}
    </fieldset>
  );
}
