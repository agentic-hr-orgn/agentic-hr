import { create } from "zustand";

export interface ConnectorStoreState {
  bannerMessage: string | null;
  errorMessage: string | null;
  setBannerMessage: (msg: string | null) => void;
  setErrorMessage: (msg: string | null) => void;
  reset: () => void;
}

/**
 * Transient UI banner store for connector actions.
 * Never holds mock or cached backend connector records (use React Query `useConnectors`).
 */
export const useConnectorStore = create<ConnectorStoreState>((set) => ({
  bannerMessage: null,
  errorMessage: null,
  setBannerMessage: (bannerMessage) => set({ bannerMessage }),
  setErrorMessage: (errorMessage) => set({ errorMessage }),
  reset: () => set({ bannerMessage: null, errorMessage: null }),
}));
