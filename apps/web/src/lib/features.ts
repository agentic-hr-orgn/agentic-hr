export const FEATURES = {
  get recruitment(): boolean {
    return process.env.NEXT_PUBLIC_FEATURE_RECRUITMENT === "true";
  },
} as const;
