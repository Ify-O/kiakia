import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { ToastProvider } from "./components/common";
import { Kia } from "./views/Kia";
import "./styles.css";

const root = document.getElementById("root");
if (!root) throw new Error("index.html is missing <div id=\"root\">");

createRoot(root).render(
  <StrictMode>
    <ToastProvider>
      {/* The Kia desktop app opens /#kia: the assistant alone, in its own small window. */}
      {window.location.hash === "#kia" ? <Kia /> : <App />}
    </ToastProvider>
  </StrictMode>,
);
