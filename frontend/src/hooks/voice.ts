import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "@/services/api";
import type { Run } from "@/types";

/** Mirrors backend app/schemas/voice.py (decision D33). */
export type VoiceTurn = {
  role: "user" | "assistant";
  text: string;
  start_time: number | null;
  clip_id: number | null;
  sha256?: string | null;
  duration: number | null;
  filename: string | null;
};
export type VoiceCall = { key: string; name: string; criteria?: string | null; reference?: string | null; tags?: string[]; turns: VoiceTurn[] };
export type VoiceSet = { id: number; project_id: number; key: string; name: string; version: number; description: string; calls: VoiceCall[]; total_bytes: number; created_at: string };

/** Upload manifest (manifest.json in a ZIP, or sent with individual files). */
export type ManifestTurn = { role: "user" | "assistant"; text: string; audio: string | null; start_time: number | null };
export type Manifest = { key?: string; name: string; description?: string; calls: { name: string; criteria?: string | null; reference?: string | null; turns: ManifestTurn[] }[] };

export type VoiceRunIn = {
  project_id: number;
  call_set_id: number;
  metrics: { metric: string; engine: string; threshold?: number | null }[];
  judge_config_id: number;
  repeats: number;
  budget_usd?: number | null;
  run_name?: string | null;
  output_label?: string;
};
type Cost = { usd: number | null; input_tokens: number; output_tokens: number };
export type VoiceEstimate = {
  calls: number;
  audio_seconds: number;
  judge: Cost;
  total_usd: number | null;
  judge_calls: number;
  free_checks: number;
  not_applicable: string[];
  warnings: string[];
};

export const clipUrl = (id: number) => `/api/v1/voice-clips/${id}`;
export const SAMPLE_PACK_URL = "/api/v1/voice/sample-pack.zip";

export const useVoiceSets = (pid: number) => useQuery({ queryKey: ["voice-sets", pid], queryFn: () => api<VoiceSet[]>(`/projects/${pid}/voice-call-sets`) });

export function useVoiceSetMutations(pid: number) {
  const qc = useQueryClient();
  const done = () => qc.invalidateQueries({ queryKey: ["voice-sets", pid] });
  return {
    uploadZip: useMutation({
      mutationFn: (file: File) => {
        const fd = new FormData();
        fd.append("archive", file);
        return api<VoiceSet>(`/projects/${pid}/voice-call-sets`, { method: "POST", body: fd });
      },
      onSuccess: done,
    }),
    uploadFiles: useMutation({
      mutationFn: ({ manifest, files }: { manifest: Manifest; files: { name: string; blob: Blob }[] }) => {
        const fd = new FormData();
        fd.append("manifest", JSON.stringify(manifest));
        for (const f of files) fd.append("files", f.blob, f.name);
        return api<VoiceSet>(`/projects/${pid}/voice-call-sets`, { method: "POST", body: fd });
      },
      onSuccess: done,
    }),
    remove: useMutation({ mutationFn: (id: number) => api<void>(`/voice-call-sets/${id}`, { method: "DELETE" }), onSuccess: done }),
  };
}

export const estimateVoiceRun = (body: VoiceRunIn) => api<VoiceEstimate>("/voice-runs/estimate", { method: "POST", json: body });

export function useStartVoiceRun() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: VoiceRunIn) => api<Run>("/voice-runs", { method: "POST", json: body }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["runs"] }),
  });
}
