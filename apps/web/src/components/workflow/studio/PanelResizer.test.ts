import { afterEach, expect, it, vi } from "vitest";
import { PanelResizer } from "./PanelResizer";

// Exercise one render's actual handlers in the Node test environment.
vi.mock("react", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react")>()),
  useRef: (current: unknown) => ({ current }),
  useState: (initial: boolean) => [initial, vi.fn()],
  useEffect: () => {},
}));

afterEach(() => vi.unstubAllGlobals());

it.each(["onPointerUp", "onPointerCancel", "onLostPointerCapture"])(
  "ignores another pointer's %s until the owning pointer finishes",
  (event) => {
    const body = { classList: { add: vi.fn(), remove: vi.fn() }, style: { cursor: "text" } };
    vi.stubGlobal("document", { body });
    const onDrag = vi.fn();
    const onDragEnd = vi.fn();
    const onDragCancel = vi.fn();
    const { props } = PanelResizer({ ariaLabel: "Resize", onDrag, onDragEnd, onDragCancel });
    const currentTarget = {
      setPointerCapture: vi.fn(), hasPointerCapture: () => true, releasePointerCapture: vi.fn(),
    };
    const owner = {
      pointerId: 1, clientX: 10, button: 0, currentTarget,
      stopPropagation: vi.fn(), preventDefault: vi.fn(),
    };
    props.onPointerDown(owner);
    props[event]({ ...owner, pointerId: 2 });
    expect(onDragEnd).not.toHaveBeenCalled();
    expect(onDragCancel).not.toHaveBeenCalled();
    expect(currentTarget.releasePointerCapture).not.toHaveBeenCalled();
    expect(body.classList.remove).not.toHaveBeenCalled();
    expect(body.style.cursor).toBe("col-resize");

    props.onPointerMove({ ...owner, clientX: 25 });
    expect(onDrag).toHaveBeenCalledWith(15);
    props[event](owner);
    props.onLostPointerCapture(owner);
    const cancelled = event === "onPointerCancel";
    expect(onDragEnd).toHaveBeenCalledTimes(cancelled ? 0 : 1);
    expect(onDragCancel).toHaveBeenCalledTimes(cancelled ? 1 : 0);
    expect(currentTarget.releasePointerCapture).toHaveBeenCalledWith(1);
    expect(body.classList.remove).toHaveBeenCalledWith("select-none");
    expect(body.style.cursor).toBe("text");
  },
);
