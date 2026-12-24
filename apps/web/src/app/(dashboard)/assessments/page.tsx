import { notFound } from "next/navigation";
import { FEATURES } from "@/lib/features";
import { AssessmentsClient } from "./assessments-client";

export default function AssessmentsPage() {
  if (!FEATURES.recruitment) {
    notFound();
  }
  return <AssessmentsClient />;
}
