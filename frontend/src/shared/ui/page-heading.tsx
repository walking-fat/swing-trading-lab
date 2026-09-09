import type { ReactNode } from "react";
import { useLocation } from "react-router-dom";
import { RefreshControl } from "./refresh";

export function PageHeading({ title, children }: { title: string; children?: ReactNode }) {
  const location = useLocation();
  return <div className="page-heading">
    <h1>{title}</h1>
    <div className="ml-auto flex items-center gap-3">
      {children}
      <RefreshControl key={location.pathname + location.search} />
    </div>
  </div>;
}
