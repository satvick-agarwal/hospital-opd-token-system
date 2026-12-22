import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";

export function App() {
  const [queryClient] = useState(() => new QueryClient());

  return (
    <QueryClientProvider client={queryClient}>
      <main className="min-h-screen bg-slate-50 p-6 text-slate-900">
        <h1 className="text-2xl font-semibold">Hospital OPD Token System</h1>
        <p className="mt-2 text-sm text-slate-600">Scaffold ready.</p>
      </main>
    </QueryClientProvider>
  );
}
