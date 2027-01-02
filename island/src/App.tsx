import React from "react";
import { DynamicIsland } from "./components/DynamicIsland";
import { MintOverlay } from "./components/MintOverlay";
import { OnionMintStudio } from "./studio/OnionMintStudio";

export default function App() {
  const isListeningCheck =
    typeof window !== "undefined" &&
    Boolean(
      (window as Window & { __ISLAND_LISTENING_CHECK__?: boolean })
        .__ISLAND_LISTENING_CHECK__
    );
  if (isListeningCheck) {
    return <DynamicIsland />;
  }

  const params =
    typeof window !== "undefined"
      ? new URLSearchParams(window.location.search)
      : null;

  if (params?.get("overlay") === "1") {
    return <MintOverlay />;
  }
  if (params?.get("view") === "studio") {
    return <OnionMintStudio />;
  }
  return <DynamicIsland />;
}
