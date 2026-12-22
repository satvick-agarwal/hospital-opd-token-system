import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { App } from "./App";

describe("App scaffold", () => {
  it("renders scaffold shell", () => {
    render(<App />);
    expect(screen.getByText(/OPD Token System/i)).toBeInTheDocument();
  });
});
