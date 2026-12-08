import { useCallback, useEffect, useState } from "react";

/** "#/batches/<id>" → the batch id; anything else → null (the upload screen). */
export function batchIdFromHash(hash: string): string | null {
  const match = /^#\/batches\/([0-9a-f-]{36})$/i.exec(hash);
  return match?.[1] ?? null;
}

export function useHashRoute(): [string | null, (batchId: string | null) => void] {
  const [batchId, setBatchId] = useState(() => batchIdFromHash(window.location.hash));

  useEffect(() => {
    const onChange = (): void => {
      setBatchId(batchIdFromHash(window.location.hash));
    };
    window.addEventListener("hashchange", onChange);
    return () => {
      window.removeEventListener("hashchange", onChange);
    };
  }, []);

  const navigate = useCallback((id: string | null) => {
    window.location.hash = id ? `/batches/${id}` : "/";
  }, []);

  return [batchId, navigate];
}
