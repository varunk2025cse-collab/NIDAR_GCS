import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import "./index.css";
import "./styles/gcs.css";
import "./styles/cockpit.css";
import "./styles/fly.css";
import "./styles/hud.css";
import "./styles/setup.css";
import "./styles/planner.css";
// Last: the opt-in "deck" look overrides the shell only while data-look="deck".
import "./styles/deck.css";
// The deck look's product frame: focus band, console, gauges, captions.
import "./styles/frame.css";

const container = document.getElementById("root");
if (!container) throw new Error("#root is missing from index.html");

createRoot(container).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
