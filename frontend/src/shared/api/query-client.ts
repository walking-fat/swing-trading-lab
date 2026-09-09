import { QueryCache, QueryClient } from "@tanstack/react-query";
import { ApiError } from "./client";

// Stop all requests after loss of access. No persistence or previous-account data.
let accessLost = false;
export const canPoll = () => !accessLost;
export const queryClient = new QueryClient({
  queryCache: new QueryCache({ onError: error => {
    if (error instanceof ApiError && error.needsLogin) {
      accessLost = true;
      void queryClient.cancelQueries();
      window.dispatchEvent(new Event("swing-access-lost"));
    }
  } }),
  defaultOptions: { queries: {
    staleTime: 30_000, gcTime: 0,
    retry: false, refetchOnWindowFocus: true, refetchIntervalInBackground: false,
  } },
});
