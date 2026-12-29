import React from "react";
import { DynamicIsland } from "./components/DynamicIsland";
import { MintOverlay } from "./components/MintOverlay";

export default function App() {
  const isOverlay =
    typeof window !== "undefined" &&
    new URLSearchParams(window.location.search).get("overlay") === "1";
  return isOverlay ? <MintOverlay /> : <DynamicIsland />;
}
