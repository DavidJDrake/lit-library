import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { ModelItem } from "../catalog/types";
import { FIXTURE, model } from "./fixtures";
import ModelsView from "./ModelsView";

const data: { models: ModelItem[] | null; loadError: string | null } = { models: FIXTURE, loadError: null };
vi.mock("../catalog/LibraryDataProvider", () => ({ useLibraryData: () => data }));
const startDownload = vi.fn();
vi.mock("../catalog/download", async (orig) => ({ ...(await orig<object>()), startDownload: (u: string) => startDownload(u) }));

beforeAll(() => {
  window.scrollTo = vi.fn() as never;
  HTMLDialogElement.prototype.showModal ||= function (this: HTMLDialogElement) { this.setAttribute("open", ""); };
  HTMLDialogElement.prototype.close ||= function (this: HTMLDialogElement) { this.removeAttribute("open"); };
});
beforeEach(() => { data.models = FIXTURE; data.loadError = null; startDownload.mockReset(); });

function fetchOk() {
  return vi.fn(async () => ({ ok: true, status: 200, json: async () => ({ url: "https://s3/x.zip", filename: "x.zip", expiresIn: 900 }) })) as unknown as typeof fetch;
}
async function openCard(title: string) {
  const card = screen.getAllByRole("button").find((b) => b.classList.contains("card") && b.querySelector(".title")?.textContent === title)!;
  await userEvent.click(card);
}
function view(fetchFn: typeof fetch = fetchOk()) {
  render(<ModelsView apiUrl="https://api" getIdToken={async () => "tok"} fetchFn={fetchFn} />);
  return fetchFn;
}

describe("ModelsView", () => {
  it("shows count, newest first, and a placeholder card with the title when there is no preview", () => {
    view();
    expect(screen.getByText("3 models")).toBeInTheDocument();
    const titles = screen.getAllByRole("button").filter((b) => b.classList.contains("card")).map((b) => b.querySelector(".title")?.textContent);
    expect(titles).toEqual(["Dragon", "Castle Wall", "Barrel"]);
    expect(document.querySelector(".model-placeholder")?.textContent).toBe("Dragon");
    expect(screen.getAllByText("5.0 MB")).toHaveLength(3);
  });

  it("renders the preview image when there is one", () => {
    data.models = [{ ...FIXTURE[0], coverUrl: "https://img/a.webp" }];
    view();
    expect(document.querySelector(".card img")?.getAttribute("src")).toBe("https://img/a.webp");
    expect(document.querySelector(".model-placeholder")).toBeNull();
  });

  it("searches and filters", async () => {
    view();
    await userEvent.type(screen.getByLabelText("Search"), "amy");
    await waitFor(() => expect(screen.getByText("1 model")).toBeInTheDocument());
  });

  it("shows the empty-collection message, and a no-match message", async () => {
    data.models = [];
    view();
    expect(screen.getByText("No models yet.")).toBeInTheDocument();
  });

  it("says no models match when the filter excludes everything", async () => {
    view();
    await userEvent.type(screen.getByLabelText("Search"), "zzzz");
    await waitFor(() => expect(screen.getByText("No models match.")).toBeInTheDocument());
  });

  it("shows loading and error states", () => {
    data.models = null;
    const { unmount } = render(<ModelsView apiUrl="a" getIdToken={async () => "t"} />);
    expect(screen.getByText("Loading the library…")).toBeInTheDocument();
    unmount();
    data.loadError = "boom";
    render(<ModelsView apiUrl="a" getIdToken={async () => "t"} />);
    expect(screen.getByRole("alert")).toHaveTextContent("boom");
  });

  it("detail shows optional rows only when present", async () => {
    view();
    await openCard("Dragon");
    expect(await screen.findByText("Part count")).toBeInTheDocument();
    expect(screen.getByText("Supported")).toBeInTheDocument();
    expect(screen.getByText("Yes")).toBeInTheDocument();
    expect(screen.getByText("File types")).toBeInTheDocument();
    await userEvent.click(screen.getByLabelText("Close"));
    await openCard("Barrel");
    await screen.findByRole("heading", { name: "Barrel" });
    expect(screen.queryByText("Part count")).toBeNull();
    expect(screen.queryByText("Supported")).toBeNull();
    expect(screen.queryByText("File types")).toBeNull();
  });

  it("Download posts the zip format and starts the download", async () => {
    const fetchFn = view();
    await openCard("Dragon");
    await userEvent.click(await screen.findByRole("button", { name: "Download" }));
    await waitFor(() => expect(startDownload).toHaveBeenCalledWith("https://s3/x.zip"));
    const [url, init] = (fetchFn as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls[0];
    expect(url).toBe("https://api/download");
    expect(JSON.parse(String(init.body))).toEqual({ bookId: "a", format: "zip" });
  });

  it("shows a failed download as a toast and re-enables the button", async () => {
    const fetchFn = vi.fn(async () => ({ ok: false, status: 403, json: async () => ({ error: "Not allowed" }) })) as unknown as typeof fetch;
    view(fetchFn);
    await openCard("Dragon");
    const btn = await screen.findByRole("button", { name: "Download" });
    await userEvent.click(btn);
    expect(await screen.findByText("Not allowed")).toBeInTheDocument();
    expect(startDownload).not.toHaveBeenCalled();
    await waitFor(() => expect(btn).toBeEnabled());
  });

  it("detail tolerates a null fileTypes and shows a non-boolean supported as nothing", async () => {
    data.models = [model({ id: "z", title: "Odd",
      model: { source: null, scale: null, supported: "no" as unknown as boolean, type: null, partCount: 2,
        fileTypes: null as unknown as string[] } })];
    view();
    await openCard("Odd");
    expect(await screen.findByText("Part count")).toBeInTheDocument();
    expect(screen.queryByText("File types")).toBeNull();
    expect(screen.queryByText("Supported")).toBeNull();
    expect(screen.queryByText("Yes")).toBeNull();
  });
});
