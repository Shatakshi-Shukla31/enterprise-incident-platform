import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { AuthProvider } from "../auth/AuthContext";
import { setAccessToken } from "../lib/api";

const token = "a".repeat(64);
const newPassword = "a-new-long-private-password";

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function server(failure?: "forgot" | "reset", loggedIn = false) {
  const fetcher = vi.fn(async (url: string, _init?: RequestInit) => {
    if (url.endsWith("/auth/refresh")) return loggedIn ? json(200, { access_token: "old-session" }) : json(401, {});
    if (url.endsWith("/auth/me")) return json(200, { id: 1, role: "manager", full_name: "Mohan", email: "manager@test.io" });
    if (url.endsWith("/auth/forgot-password")) return failure === "forgot" ? json(503, { detail: "Email is unavailable right now." }) : json(202, { message: "If an active account uses that email, we'll send a password reset link." });
    if (url.endsWith("/auth/reset-password")) return failure === "reset" ? json(400, { detail: "This reset link is invalid or has expired. Please request a new one." }) : json(200, { message: "Password reset." });
    if (url.endsWith("/auth/logout")) return new Response(null, { status: 204 });
    return json(404, { detail: "Unexpected request" });
  });
  vi.stubGlobal("fetch", fetcher);
  return fetcher;
}

function LocationProbe() {
  const location = useLocation();
  return <span aria-label="Current location">{location.pathname}{location.hash}</span>;
}

function open(path = "/") {
  setAccessToken(null);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <AuthProvider>
        <MemoryRouter initialEntries={[path]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
          <App />
          <LocationProbe />
        </MemoryRouter>
      </AuthProvider>
    </QueryClientProvider>,
  );
}

async function fillPasswords(confirm = newPassword) {
  await userEvent.type(await screen.findByLabelText(/^New password/), newPassword);
  await userEvent.type(screen.getByLabelText("Confirm new password"), confirm);
}

describe("Password recovery", () => {
  it("opens forgot password from sign-in and carries the typed email", async () => {
    server();
    open();
    await userEvent.type(await screen.findByLabelText("Email"), "user@test.io");
    await userEvent.click(screen.getByRole("link", { name: "Forgot password?" }));
    expect(await screen.findByRole("heading", { name: "Forgot your password?" })).toBeInTheDocument();
    expect(screen.getByLabelText("Email")).toHaveValue("user@test.io");
  });

  it("requests a link and shows the generic inbox message", async () => {
    const fetcher = server();
    open("/forgot-password");
    await userEvent.type(screen.getByLabelText("Email"), "user@test.io");
    await userEvent.click(screen.getByRole("button", { name: "Send reset link" }));
    expect(await screen.findByRole("status")).toHaveTextContent("If an active account");
    const call = fetcher.mock.calls.find(([url]) => url.endsWith("/auth/forgot-password"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ email: "user@test.io" });
    expect(screen.queryByLabelText("Email")).not.toBeInTheDocument();
  });

  it("shows email-service errors without claiming the link was sent", async () => {
    server("forgot");
    open("/forgot-password");
    await userEvent.type(screen.getByLabelText("Email"), "user@test.io");
    await userEvent.click(screen.getByRole("button", { name: "Send reset link" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Email is unavailable");
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("asks for a fresh link if the token is missing", () => {
    server();
    open("/reset-password");
    expect(screen.getByRole("alert")).toHaveTextContent("missing or invalid");
    expect(screen.queryByRole("button", { name: "Reset password" })).not.toBeInTheDocument();
  });

  it("removes the secret from the URL but retains it for the reset request", async () => {
    const fetcher = server();
    open(`/reset-password#token=${token}`);
    await waitFor(() => expect(screen.getByLabelText("Current location")).toHaveTextContent(/^\/reset-password$/));
    await fillPasswords();
    await userEvent.click(screen.getByRole("button", { name: "Reset password" }));
    expect(await screen.findByRole("status")).toHaveTextContent("password has been reset");
    const call = fetcher.mock.calls.find(([url]) => url.endsWith("/auth/reset-password"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ token, new_password: newPassword });
  });

  it("requires matching passwords before sending a reset", async () => {
    const fetcher = server();
    open(`/reset-password#token=${token}`);
    await fillPasswords("a-different-long-password");
    await userEvent.click(screen.getByRole("button", { name: "Reset password" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("do not match");
    expect(fetcher.mock.calls.some(([url]) => url.endsWith("/auth/reset-password"))).toBe(false);
  });

  it("explains expired links and offers a new one", async () => {
    server("reset");
    open(`/reset-password#token=${token}`);
    await fillPasswords();
    await userEvent.click(screen.getByRole("button", { name: "Reset password" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("invalid or has expired");
    expect(screen.getByRole("link", { name: "Request a new reset link" })).toHaveAttribute("href", "/forgot-password");
  });

  it("allows a signed-in user to reset, clears their session, and returns to sign-in", async () => {
    const fetcher = server(undefined, true);
    open(`/reset-password#token=${token}`);
    await fillPasswords();
    await userEvent.click(screen.getByRole("button", { name: "Reset password" }));
    await userEvent.click(await screen.findByRole("link", { name: "Sign in with new password" }));
    expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
    expect(fetcher.mock.calls.some(([url]) => url.endsWith("/auth/logout"))).toBe(true);
  });
});
