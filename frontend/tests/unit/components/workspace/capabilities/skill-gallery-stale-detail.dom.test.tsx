import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";

const mocks = rs.hoisted(() => ({
  load: rs.fn(),
  update: rs.fn(),
  remove: rs.fn(),
  invalidate: rs.fn(),
}));

rs.mock("@/env", () => ({
  env: { NEXT_PUBLIC_STATIC_WEBSITE_ONLY: "false" },
}));
rs.mock("@/core/auth/AuthProvider", () => ({
  useAuth: () => ({ user: { id: "admin", system_role: "admin" } }),
}));
rs.mock("@/core/i18n/hooks", () => ({
  useI18n: () => ({ locale: "en-US", t: enUS }),
}));
rs.mock("next/navigation", () => ({
  useRouter: () => ({ push: rs.fn() }),
}));
rs.mock("next/dynamic", () => ({ default: () => () => null }));
rs.mock("@/core/skills/api", () => ({
  ...rs.requireActual("@/core/skills/api"),
  loadCustomSkill: mocks.load,
  updateCustomSkill: mocks.update,
  deleteCustomSkill: mocks.remove,
}));
rs.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({ invalidateQueries: mocks.invalidate }),
}));
rs.mock("@/core/skills/hooks", () => ({
  useSkills: () => ({
    skills: ["alpha", "beta"].map((name) => ({
      name,
      description: `${name} description`,
      category: "custom",
      license: "",
      enabled: true,
      editable: true,
    })),
    isLoading: false,
    error: null,
  }),
  useEnableSkill: () => ({ mutate: rs.fn(), isPending: false }),
  useUploadSkillArchive: () => ({
    mutateAsync: rs.fn(),
    isPending: false,
  }),
  useSkillManagement: () => ({
    canManage: true,
    sourceInstallAvailable: false,
  }),
}));
rs.mock("@/components/workspace/capabilities/skill-diagnostics", () => ({
  SkillDiagnostics: () => null,
}));

import { SkillGallery } from "@/components/workspace/capabilities/skill-gallery";
import { enUS } from "@/core/i18n/locales/en-US";
import type { CustomSkillContent } from "@/core/skills/api";

const text = enUS.settings.skills;
const originalContent = {
  alpha: {
    name: "alpha",
    description: "alpha description",
    category: "custom",
    license: "",
    enabled: true,
    editable: true,
    content: "alpha original",
  },
  beta: {
    name: "beta",
    description: "beta description",
    category: "custom",
    license: "",
    enabled: true,
    editable: true,
    content: "beta original",
  },
} satisfies Record<string, CustomSkillContent>;

async function openDetails(name: string) {
  fireEvent.click(screen.getByRole("button", { name: `View details ${name}` }));
  await screen.findByText(
    (_, element) =>
      element?.tagName === "PRE" && element.textContent === `${name} original`,
  );
}

function deferred<T>() {
  let resolve: (value: T) => void = () => undefined;
  // ES2022 target: Promise.withResolvers is not in the configured libs.
  const promise = new Promise<T>((resolver) => {
    resolve = resolver;
  });
  return { promise, resolve };
}

function editDraft(draft: string) {
  fireEvent.click(screen.getByRole("button", { name: text.editSkill }));
  fireEvent.change(screen.getByLabelText(text.skillContent), {
    target: { value: draft },
  });
}

beforeEach(() => {
  mocks.load
    .mockReset()
    .mockImplementation((name: string) =>
      Promise.resolve(originalContent[name]),
    );
  mocks.update.mockReset();
  mocks.remove.mockReset();
  mocks.invalidate.mockReset().mockResolvedValue(undefined);
});
afterEach(cleanup);

describe("skill gallery stale detail completions", () => {
  it("keeps the current detail and draft when an earlier save settles", async () => {
    const pendingSave = deferred<CustomSkillContent>();
    mocks.update.mockReturnValue(pendingSave.promise);
    render(<SkillGallery />);
    fireEvent.mouseDown(
      screen.getByRole("tab", { name: enUS.capabilities.custom }),
    );

    await openDetails("alpha");
    editDraft("alpha saved");
    fireEvent.click(screen.getByRole("button", { name: text.saveSkill }));
    fireEvent.click(screen.getByRole("button", { name: enUS.common.close }));
    await openDetails("beta");
    editDraft("beta draft");

    await act(async () => {
      pendingSave.resolve({ ...originalContent.alpha, content: "alpha saved" });
      await Promise.resolve();
    });

    expect(
      screen.getByLabelText<HTMLTextAreaElement>(text.skillContent).value,
    ).toBe("beta draft");
    expect(mocks.invalidate).toHaveBeenCalledWith({ queryKey: ["skills"] });
  });

  it("keeps the current detail and draft when an earlier delete settles", async () => {
    const pendingDelete = deferred<void>();
    mocks.remove.mockReturnValue(pendingDelete.promise);
    render(<SkillGallery />);
    fireEvent.mouseDown(
      screen.getByRole("tab", { name: enUS.capabilities.custom }),
    );

    await openDetails("alpha");
    fireEvent.click(screen.getByRole("button", { name: text.deleteSkill }));
    fireEvent.click(screen.getByRole("button", { name: text.confirmDelete }));
    fireEvent.click(screen.getByRole("button", { name: enUS.common.close }));
    await openDetails("beta");
    editDraft("beta draft");

    await act(async () => {
      pendingDelete.resolve();
      await Promise.resolve();
    });

    expect(
      screen.getByLabelText<HTMLTextAreaElement>(text.skillContent).value,
    ).toBe("beta draft");
    expect(mocks.invalidate).toHaveBeenCalledWith({ queryKey: ["skills"] });
  });
});
