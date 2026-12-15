/** Words and icons for how a person is travelling. */
import type { IconName } from "./store";

export type TravelMode = "auto" | "bicycle" | "pedestrian";

export const TRAVEL: Record<TravelMode, { moving: string; trip: string; icon: IconName }> = {
  auto: { moving: "Driving", trip: "Drive", icon: "car" },
  bicycle: { moving: "Cycling", trip: "Cycle", icon: "bike" },
  pedestrian: { moving: "Walking", trip: "Walk", icon: "walk" },
};

/** Older trips and servers may not say; those were all treated as drives. */
export function travelMode(value: string | null | undefined): TravelMode {
  return value === "bicycle" || value === "pedestrian" ? value : "auto";
}
