// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { Link } from "react-router-dom";
import { useDocumentTitle } from "../hooks";
import { PageHeader } from "../components/ui";

export default function NotFound() {
  useDocumentTitle("Not found");
  return (
    <>
      <PageHeader title="Page not found" />
      <p>
        That page doesn't exist. Go back to the <Link to="/">dashboard</Link>.
      </p>
    </>
  );
}
