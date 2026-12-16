import { describe, expect, it, rs } from "@rstest/core";

rs.mock("next/navigation", () => ({
  redirect: (url: string) => {
    throw new Error(`NEXT_REDIRECT ${url}`);
  },
}));

import HomePage from "@/app/page";

describe("home page", () => {
  it("redirects to the login page instead of rendering the landing page", () => {
    expect(() => HomePage()).toThrow("NEXT_REDIRECT /login");
  });
});
