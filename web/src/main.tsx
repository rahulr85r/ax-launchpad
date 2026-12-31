// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { captureSetupCodeFromUrl, captureTokenFromUrl } from "./api";
import "./styles.css";

// `axl serve` prints http://host:port/#token=… — store the token and clean the URL before routing.
captureTokenFromUrl();
// On first start `axl serve` opens http://host:port/#/setup?code=… (a one-time setup code): same treatment.
captureSetupCodeFromUrl();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
