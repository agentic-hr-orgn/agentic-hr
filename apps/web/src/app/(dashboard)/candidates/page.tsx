import { notFound } from "next/navigation";
import { FEATURES } from "@/lib/features";
import { CandidatesClient } from "./candidates-client";

export default function CandidatesPage() {
  if (!FEATURES.recruitment) {
    notFound();
  }
  return <CandidatesClient />;
}
