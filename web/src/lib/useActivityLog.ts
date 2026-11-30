import { useRef } from "react";
import type { ActivityEvent } from "../components/ActivityConsole";

/** Hook that maintains an event stream for a single page. */
export function useActivityLog() {
  const counter = useRef(0);
  return {
    make: (partial: Omit<ActivityEvent, "id" | "t">): ActivityEvent => ({
      id: ++counter.current,
      t: Date.now(),
      ...partial,
    }),
  };
}
