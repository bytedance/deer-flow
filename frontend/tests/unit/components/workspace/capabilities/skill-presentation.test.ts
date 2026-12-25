import { existsSync, readdirSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "@rstest/core";

import {
  builtinSkillPresentation,
  presentSkill,
} from "@/components/workspace/capabilities/skill-presentation";
import type { Skill } from "@/core/skills/type";

const publicSkillsRoot = join(process.cwd(), "../skills/public");
const publicSkillNames = readdirSync(publicSkillsRoot).filter((name) =>
  existsSync(join(publicSkillsRoot, name, "SKILL.md")),
);

function skill(name: string, category = "public"): Skill {
  return {
    name,
    category,
    description: "Current description from the skill manifest.",
    license: "MIT",
    enabled: true,
    editable: false,
  };
}

describe("skill card presentation", () => {
  it("only defines curated metadata for existing public skills", () => {
    expect(publicSkillNames.length).toBeGreaterThan(0);
    const staleNames = Object.keys(builtinSkillPresentation).filter(
      (name) => !publicSkillNames.includes(name),
    );
    expect(staleNames).toEqual([]);
  });

  it("keeps source names and descriptions for English cards", () => {
    for (const name of publicSkillNames) {
      const source = skill(name);
      expect(presentSkill(source, "en-US")).toMatchObject({
        title: source.name,
        description: source.description,
      });
    }
  });

  it("defines curated zh-CN metadata for every public skill", () => {
    const uncuratedNames = publicSkillNames.filter(
      (name) => !Object.hasOwn(builtinSkillPresentation, name),
    );
    expect(uncuratedNames).toEqual([]);
    for (const name of publicSkillNames) {
      const presented = presentSkill(skill(name), "zh-CN");
      expect(presented.title).not.toBe(name);
      expect(presented.description).not.toBe(
        "Current description from the skill manifest.",
      );
      expect(presented.icon).toBeDefined();
    }
  });

  it("falls back to source metadata for uncurated public skills", () => {
    const source = skill("new-public-skill");
    expect(presentSkill(source, "zh-CN")).toEqual({
      title: source.name,
      description: source.description,
      icon: undefined,
    });
  });

  it.each(["custom", "integrations", "legacy"])(
    "does not shadow a %s skill with the same name as a built-in",
    (category) => {
      const source = skill("deep-research", category);
      expect(presentSkill(source, "zh-CN")).toEqual({
        title: source.name,
        description: source.description,
        icon: undefined,
      });
    },
  );

  it("keeps the full source description available alongside a curated summary", () => {
    const source = Object.freeze(skill("deep-research"));
    const presented = presentSkill(source, "zh-CN");
    expect(presented.title).toBe("深度研究");
    expect(presented.description).not.toBe(source.description);
    expect(source.description).toBe(
      "Current description from the skill manifest.",
    );
  });

  it.each(["constructor", "toString", "__proto__"])(
    "uses source metadata for the prototype-like name %s",
    (name) => {
      const source = skill(name);
      expect(presentSkill(source, "zh-CN")).toEqual({
        title: name,
        description: source.description,
        icon: undefined,
      });
    },
  );
});
