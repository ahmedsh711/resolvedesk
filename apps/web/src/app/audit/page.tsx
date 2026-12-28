import { Suspense } from "react";

import { AuditView } from "@/components/AuditView";

export default function AuditPage() {
  return (
    <Suspense
      fallback={
        <div className="flex items-center justify-center py-20 text-sm text-slate-500">
          Loading Audit Log…
        </div>
      }
    >
      <AuditView />
    </Suspense>
  );
}
