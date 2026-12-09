import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import { BrowserRouter } from "react-router-dom";
import ErrorBoundary from "./components/ErrorBoundary";
import * as serviceWorkerRegistration from "./serviceWorkerRegistration";
import { installGlobalPhoneFormatter } from "./utils/phoneFormat";

installGlobalPhoneFormatter();

const root = ReactDOM.createRoot(document.getElementById("root"));
root.render(
  <ErrorBoundary>
    <BrowserRouter>
      <App />
    </BrowserRouter>
  </ErrorBoundary>
);

// Register PWA service worker for standalone WebAPK installation (no browser shortcut badge)
serviceWorkerRegistration.register();
