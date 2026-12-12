import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

const panelMock = rs.hoisted(() => ({
  locale: "en-US",
  toastSuccess: rs.fn(),
}));

rs.mock("@/core/api/fetcher", () => ({ fetch: rs.fn() }));
rs.mock("@/core/config", () => ({ getBackendBaseURL: () => "" }));
rs.mock("@/core/auth/AuthProvider", () => ({
  useAuth: () => ({ user: { id: "local-user", system_role: "admin" } }),
}));
rs.mock("@/core/i18n/hooks", () => ({
  useI18n: () => ({ locale: panelMock.locale }),
}));
rs.mock("sonner", () => ({
  toast: { success: panelMock.toastSuccess, error: rs.fn() },
}));

import { ComputerUsePluginSettings } from "@/components/workspace/capabilities/computer-use-plugin-settings";
import { fetch } from "@/core/api/fetcher";
import { staticCapabilityCatalog } from "@/core/capabilities/static";
import type {
  CapabilityInstallation,
  ComputerUseInstallationStatus,
  PluginManifest,
} from "@/core/capabilities/types";

const fetchMock = rs.mocked(fetch);
const plugin = staticCapabilityCatalog.find(
  (entry) => entry.id === "computer-use",
) as unknown as PluginManifest;

function projection(
  overrides: Partial<ComputerUseInstallationStatus> = {},
): ComputerUseInstallationStatus {
  return {
    backend: "local_cua_driver",
    ready: false,
    blockers: [
      {
        code: "LOCAL_DRIVER_NOT_INSTALLED",
        message: "Install the pinned cua-driver runtime via POST ...",
      },
    ],
    pinned_driver_version: "0.68.0",
    host_install_available: true,
    host_install_refusal: null,
    permissions: { accessibility: null, screen_recording: null },
    ...overrides,
  };
}

function installation(
  overrides: Partial<CapabilityInstallation> = {},
  status: Partial<ComputerUseInstallationStatus> = {},
): CapabilityInstallation {
  return {
    id: "computer-use",
    plugin_id: "computer-use",
    adapter: "computer_use",
    name: "Computer use",
    description: "",
    reference: "computer-use",
    installed: false,
    enabled: true,
    version: null,
    scope: "user",
    auth_status: "required",
    health: "unknown",
    category: null,
    icon: null,
    computer_use: projection(status),
    ...overrides,
  };
}

function json(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

type Listing = { items: CapabilityInstallation[]; can_manage: boolean };

/** Serves listings in order (the last repeats) and the given install outcome. */
function serve(
  listings: Listing[],
  install?: () => Promise<Response>,
): { posts: RequestInit[] } {
  const posts: RequestInit[] = [];
  let reads = 0;
  fetchMock.mockImplementation(async (input, init) => {
    const url =
      typeof input === "string"
        ? input
        : input instanceof URL
          ? input.href
          : input.url;
    if (init?.method === "POST") {
      posts.push(init);
      if (!install) throw new Error("unexpected install");
      return install();
    }
    if (
      url.endsWith("/api/capabilities/installations/computer_use?scope=all")
    ) {
      const listing = listings[Math.min(reads, listings.length - 1)]!;
      reads += 1;
      return json(listing);
    }
    throw new Error(`unexpected request ${url}`);
  });
  return { posts };
}

function renderPanel(canManage = true) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity },
      mutations: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={client}>
      <ComputerUsePluginSettings
        plugin={plugin}
        canManage={canManage}
        onSaved={rs.fn()}
      />
    </QueryClientProvider>,
  );
}

function readsCount() {
  return fetchMock.mock.calls.filter(([, init]) => init?.method !== "POST")
    .length;
}

beforeEach(() => {
  panelMock.locale = "en-US";
  panelMock.toastSuccess.mockClear();
  fetchMock.mockReset();
});
afterEach(cleanup);

describe("ComputerUsePluginSettings", () => {
  it("installs the pinned driver once and shows the refreshed state", async () => {
    const outcome = deferred<Response>();
    const installed = installation(
      { installed: true, version: "0.68.0" },
      {
        blockers: [
          {
            code: "LOCAL_APPS_NOT_CONFIGURED",
            message: "server wording",
          },
        ],
        host_install_available: false,
      },
    );
    const { posts } = serve(
      [
        { items: [installation()], can_manage: true },
        { items: [installed], can_manage: true },
      ],
      () => outcome.promise,
    );
    renderPanel();

    const button = await screen.findByRole("button", {
      name: "Install cua-driver",
    });
    expect(
      screen.getByText(
        "The pinned cua-driver runtime is not installed on the Gateway host.",
      ),
    ).toBeTruthy();
    fireEvent.click(button);

    expect((await screen.findByRole("status")).textContent).toContain(
      "Installing cua-driver",
    );
    expect(
      screen.getByRole<HTMLButtonElement>("button", {
        name: "Install cua-driver",
      }).disabled,
    ).toBe(true);
    expect(posts).toHaveLength(1);
    expect(JSON.parse(posts[0]!.body as string)).toEqual({
      plugin_id: "computer-use",
      name: "computer-use",
      configuration: {},
      scope: "user",
    });

    outcome.resolve(json({ items: [installed], can_manage: true }));
    expect(await screen.findByText("Version 0.68.0 installed")).toBeTruthy();
    expect(panelMock.toastSuccess).toHaveBeenCalledWith("cua-driver installed");
    // Installed is not ready: the remaining blocker and the unprobed
    // permissions stay visible, and nothing claims a granted permission.
    expect(
      screen.getByText(
        "List the applications the agent may control in computer_use.local_driver.apps.",
      ),
    ).toBeTruthy();
    expect(screen.getAllByText("Not checked")).toHaveLength(2);
    expect(screen.queryByText("Granted")).toBeNull();
    expect(screen.queryByRole("button", { name: "Install cua-driver" })).toBe(
      null,
    );
    expect(posts).toHaveLength(1);
  });

  it.each([
    [409, "The Gateway refused the installation"],
    [422, "This platform has no pinned cua-driver build."],
    [502, "The driver download or verification failed"],
    [403, "Only an administrator can install the driver."],
  ])(
    "maps a %i install failure to localized copy without retrying",
    async (status, text) => {
      const { posts } = serve(
        [{ items: [installation()], can_manage: true }],
        async () => json({ detail: "server wording" }, status),
      );
      renderPanel();
      fireEvent.click(
        await screen.findByRole("button", { name: "Install cua-driver" }),
      );

      expect((await screen.findByRole("alert")).textContent).toContain(text);
      expect(screen.queryByText("server wording")).toBeNull();
      expect(posts).toHaveLength(1);
      // The status is re-read so a refusal shows the current reason.
      await waitFor(() => expect(readsCount()).toBe(2));
    },
  );

  it("does not report an interrupted request as a refusal", async () => {
    serve([{ items: [installation()], can_manage: true }], async () => {
      throw new TypeError("Failed to fetch");
    });
    renderPanel();
    fireEvent.click(
      await screen.findByRole("button", { name: "Install cua-driver" }),
    );
    expect((await screen.findByRole("alert")).textContent).toContain(
      "The installation request did not complete.",
    );
  });

  it("stops waiting for the install when the dialog closes", async () => {
    const outcome = deferred<Response>();
    const { posts } = serve(
      [{ items: [installation()], can_manage: true }],
      () => outcome.promise,
    );
    const view = renderPanel();
    fireEvent.click(
      await screen.findByRole("button", { name: "Install cua-driver" }),
    );
    await screen.findByRole("status");
    const signal = posts[0]!.signal!;
    expect(signal.aborted).toBe(false);

    view.unmount();
    expect(signal.aborted).toBe(true);
    outcome.reject(new DOMException("aborted", "AbortError"));
    await Promise.resolve();
    expect(panelMock.toastSuccess).not.toHaveBeenCalled();
  });

  it.each([
    [
      "LOCAL_MULTI_USER",
      "The local driver requires single-user local mode (DEER_FLOW_AUTH_DISABLED=1 outside production). Multi-user deployments use a remote desktop runtime.",
    ],
    [
      "LOCAL_PRODUCTION",
      "The local driver is refused in production environments. Use a remote desktop runtime instead.",
    ],
    [
      "LOCAL_UNSUPPORTED_PLATFORM",
      "This platform has no pinned cua-driver build.",
    ],
    [
      "MULTI_PROCESS",
      "Computer Use needs a single Gateway process. Set GATEWAY_WORKERS=1 and deployment.multi_instance to false.",
    ],
    ["SOMETHING_NEW", "Host installation is not allowed in this deployment."],
  ])(
    "explains the %s refusal instead of offering Install",
    async (code, text) => {
      serve([
        {
          items: [
            installation(
              {},
              { host_install_available: false, host_install_refusal: code },
            ),
          ],
          can_manage: true,
        },
      ]);
      renderPanel();
      expect(await screen.findByText(text)).toBeTruthy();
      expect(screen.getByText(/Installation is not available/)).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Install cua-driver" })).toBe(
        null,
      );
    },
  );

  it("tells a non-administrator who may install", async () => {
    serve([{ items: [installation()], can_manage: false }]);
    renderPanel(true);
    expect(
      await screen.findByText("Only an administrator can install the driver."),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Install cua-driver" })).toBe(
      null,
    );
  });

  it("explains that a remote runtime installs nothing on the host", async () => {
    serve([
      {
        items: [
          installation(
            { installed: true, auth_status: "configured" },
            {
              backend: "remote_cua",
              ready: true,
              blockers: [],
              host_install_available: false,
              host_install_refusal: "BACKEND_NOT_LOCAL",
            },
          ),
        ],
        can_manage: true,
      },
    ]);
    renderPanel();
    expect(await screen.findByText("Remote desktop runtime")).toBeTruthy();
    expect(screen.getByText("Ready for desktop sessions")).toBeTruthy();
    expect(
      screen.getByText(
        "This deployment uses a remote desktop runtime, so nothing is installed on the Gateway host.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/The pinned driver is installed/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Install cua-driver" })).toBe(
      null,
    );
    expect(screen.queryByText("macOS permissions")).toBeNull();
  });

  it("lists a blocker reported by both registration and readiness once", async () => {
    const multiProcess = {
      code: "MULTI_PROCESS",
      message: "Computer Use sessions are process-local.",
    };
    serve([
      {
        items: [
          installation(
            {},
            {
              blockers: [multiProcess, multiProcess],
              host_install_available: false,
              host_install_refusal: "MULTI_PROCESS",
            },
          ),
        ],
        can_manage: true,
      },
    ]);
    renderPanel();
    expect(
      await screen.findAllByText(
        "Computer Use sessions are process-local; run a single Gateway process.",
      ),
    ).toHaveLength(1);
  });

  it("falls back to the server message for an unknown blocker code", async () => {
    serve([
      {
        items: [
          installation(
            { enabled: false },
            {
              blockers: [{ code: "constructor", message: "Server-side hint" }],
              host_install_available: false,
              host_install_refusal: "DISABLED",
            },
          ),
        ],
        can_manage: true,
      },
    ]);
    renderPanel();
    expect(await screen.findByText("Server-side hint")).toBeTruthy();
    expect(screen.getByText("No")).toBeTruthy();
    expect(screen.queryByText("Local driver installation")).toBeNull();
  });

  it("explains a deployment that reports no status", async () => {
    serve([{ items: [], can_manage: false }]);
    renderPanel(false);
    expect(
      await screen.findByText(/does not report Computer Use status/),
    ).toBeTruthy();
  });

  it("renders the Chinese copy", async () => {
    panelMock.locale = "zh-CN";
    serve([
      {
        items: [
          installation(
            {},
            {
              host_install_available: false,
              host_install_refusal: "LOCAL_MULTI_USER",
            },
          ),
        ],
        can_manage: true,
      },
    ]);
    renderPanel();
    expect(await screen.findByText("本机驱动安装")).toBeTruthy();
    expect(screen.getByText(/本机驱动仅支持单用户本地模式/)).toBeTruthy();
  });
});
