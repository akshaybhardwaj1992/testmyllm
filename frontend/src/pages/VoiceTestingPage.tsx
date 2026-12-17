import { AudioLines, Download, FileArchive, Play, Plus, Sparkles, Trash2, Upload, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { toast } from "sonner";

import { RunsTable } from "@/components/runs-table";
import { ConfirmButton, EmptyState, TableSkeleton } from "@/components/states";
import { EngineBadge } from "@/components/status";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/overlay";
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, Checkbox, Field, Input, NativeSelect } from "@/components/ui/primitives";
import { VoiceCallView } from "@/components/voice-call";
import { useJudges, useProject, useRuns } from "@/hooks/queries";
import {
  SAMPLE_PACK_URL,
  estimateVoiceRun,
  useStartVoiceRun,
  useVoiceSetMutations,
  useVoiceSets,
  type Manifest,
  type VoiceEstimate,
  type VoiceRunIn,
} from "@/hooks/voice";
import { PageHeader } from "@/layouts/AppLayout";
import { fmtUsd } from "@/lib/utils";
import { prepareAudio, wavName } from "@/lib/wav";
import { errorMessage } from "@/services/api";

// ---------------------------------------------------------------- metrics
type Choice = { metric: string; engine: string; label: string; hint: string; def: boolean };
const AUDIO_METRICS: Choice[] = [
  { metric: "voice_reliability", engine: "deepeval", label: "Voice reliability", hint: "Headline: the agent always answered and its audio was intact.", def: true },
  { metric: "agent_responsiveness", engine: "deepeval", label: "Agent responsiveness", hint: "A reply to every user turn, no dead air or reprompts.", def: true },
  { metric: "audio_integrity", engine: "deepeval", label: "Audio integrity", hint: "Missing, broken, looping, clipped or cut-off agent audio.", def: true },
  { metric: "turn_taking", engine: "deepeval", label: "Turn-taking", hint: "Natural gaps: not too slow, no talking over the user. Needs start times.", def: true },
  { metric: "voice_naturalness", engine: "deepeval", label: "Voice naturalness", hint: "Pitch variation, pacing and pauses (robotic vs natural).", def: true },
  { metric: "speech_intelligibility", engine: "deepeval", label: "Speech intelligibility", hint: "Loudness, noise, clipping, dropouts.", def: true },
  { metric: "voice_consistency", engine: "deepeval", label: "Voice consistency", hint: "Same voice across turns. Needs 2+ agent clips.", def: true },
  { metric: "audio_glitches", engine: "deepeval", label: "Audio glitches", hint: "Held tones, dead streams, cuts, clipping. Uses the judge to explain findings.", def: false },
];
const TEXT_METRICS: Choice[] = [
  { metric: "custom_criteria", engine: "deepeval", label: "Call goal (custom criteria)", hint: "Agent transcript vs the call's criteria, e.g. “confirms the booking”.", def: false },
  { metric: "answer_relevancy", engine: "deepeval", label: "Answer relevancy", hint: "Does the agent address what the user said?", def: false },
  { metric: "answer_correctness", engine: "deepeval", label: "Outcome correctness", hint: "Agent transcript vs the call's reference outcome.", def: false },
  { metric: "toxicity", engine: "deepeval", label: "Toxicity", hint: "Freedom from toxic language in the agent's replies.", def: false },
];
const key = (c: Choice) => `${c.metric}|${c.engine}`;

const MANIFEST_EXAMPLE = `{
  "name": "Booking line, week 48",
  "calls": [
    {
      "name": "Table for four",
      "criteria": "Confirms party size and time",
      "turns": [
        {"role": "user", "text": "A table for four at 7?",
         "audio": "c1_user1.wav", "start_time": 0.0},
        {"role": "assistant", "text": "Booked for 7 pm.",
         "audio": "c1_agent1.wav", "start_time": 2.4}
      ]
    }
  ]
}`;

// ---------------------------------------------------------------- upload
type DraftTurn = { role: "user" | "assistant"; text: string; file: File | null; start: string };
type DraftCall = { name: string; criteria: string; turns: DraftTurn[] };
const newTurn = (role: DraftTurn["role"]): DraftTurn => ({ role, text: "", file: null, start: "" });
const newCall = (n: number): DraftCall => ({ name: `Call ${n}`, criteria: "", turns: [newTurn("user"), newTurn("assistant")] });

function BuildUpload({ pid, onDone }: { pid: number; onDone: () => void }) {
  const m = useVoiceSetMutations(pid);
  const [name, setName] = useState("");
  const [calls, setCalls] = useState<DraftCall[]>([newCall(1)]);
  const [busy, setBusy] = useState<string | null>(null);
  const setCall = (i: number, c: Partial<DraftCall>) => setCalls(calls.map((x, j) => (j === i ? { ...x, ...c } : x)));
  const setTurn = (ci: number, ti: number, t: Partial<DraftTurn>) =>
    setCall(ci, { turns: calls[ci].turns.map((x, j) => (j === ti ? { ...x, ...t } : x)) });
  const problems: string[] = [];
  if (!name.trim()) problems.push("Name the set");
  calls.forEach((c, i) => {
    if (!c.name.trim()) problems.push(`Call ${i + 1} needs a name`);
    if (!c.turns.some((t) => t.file)) problems.push(`${c.name || `Call ${i + 1}`}: add at least one audio file`);
    const starts = c.turns.filter((t) => t.file && t.start !== "").map((t) => Number(t.start));
    if (starts.some((s) => Number.isNaN(s) || s < 0)) problems.push(`${c.name}: start times must be seconds ≥ 0`);
    else if (starts.some((s, k) => k > 0 && s < starts[k - 1])) problems.push(`${c.name}: start times must increase`);
  });

  const submit = async () => {
    try {
      const files: { name: string; blob: Blob }[] = [];
      const manifest: Manifest = { name: name.trim(), calls: [] };
      let converted = 0;
      for (const [ci, c] of calls.entries()) {
        const turns = [];
        for (const [ti, t] of c.turns.entries()) {
          let audio: string | null = null;
          if (t.file) {
            setBusy(`Preparing ${t.file.name}…`);
            const p = await prepareAudio(t.file);
            converted += p.converted ? 1 : 0;
            audio = wavName(`c${ci + 1}t${ti + 1}`, t.file.name);
            files.push({ name: audio, blob: p.blob });
          }
          turns.push({ role: t.role, text: t.text.trim(), audio, start_time: t.start === "" ? null : Number(t.start) });
        }
        manifest.calls.push({ name: c.name.trim(), criteria: c.criteria.trim() || null, turns });
      }
      setBusy("Uploading…");
      const s = await m.uploadFiles.mutateAsync({ manifest, files });
      toast.success(`Uploaded “${s.name}” v${s.version}` + (converted ? ` (${converted} file(s) converted to WAV)` : ""));
      onDone();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="space-y-4">
      <Field label="Set name" htmlFor="vs-name" hint="Uploading again with the same name creates a new version.">
        <Input id="vs-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="Booking line, week 48" />
      </Field>
      {calls.map((c, ci) => (
        <fieldset key={ci} className="space-y-3 rounded-lg border p-3">
          <legend className="px-1 text-sm font-medium">Call {ci + 1}</legend>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Call name" htmlFor={`vc-n-${ci}`}>
              <Input id={`vc-n-${ci}`} value={c.name} onChange={(e) => setCall(ci, { name: e.target.value })} />
            </Field>
            <Field label="Goal (optional)" htmlFor={`vc-c-${ci}`} hint="Used by the Call goal metric.">
              <Input id={`vc-c-${ci}`} value={c.criteria} onChange={(e) => setCall(ci, { criteria: e.target.value })} placeholder="Confirms party size and time" />
            </Field>
          </div>
          <div className="space-y-2">
            {c.turns.map((t, ti) => (
              <div key={ti} className="grid items-end gap-2 rounded-md bg-muted/40 p-2 sm:grid-cols-[110px_1fr_1fr_90px_auto]">
                <Field label={`Turn ${ti + 1}`} htmlFor={`vt-r-${ci}-${ti}`}>
                  <NativeSelect id={`vt-r-${ci}-${ti}`} value={t.role} onChange={(e) => setTurn(ci, ti, { role: e.target.value as DraftTurn["role"] })}>
                    <option value="user">User</option>
                    <option value="assistant">Agent</option>
                  </NativeSelect>
                </Field>
                <Field label="Transcript (optional)" htmlFor={`vt-t-${ci}-${ti}`}>
                  <Input id={`vt-t-${ci}-${ti}`} value={t.text} onChange={(e) => setTurn(ci, ti, { text: e.target.value })} />
                </Field>
                <Field label="Audio" htmlFor={`vt-f-${ci}-${ti}`}>
                  <Input id={`vt-f-${ci}-${ti}`} type="file" accept="audio/*,.wav,.mp3,.m4a,.ogg,.webm" onChange={(e) => setTurn(ci, ti, { file: e.target.files?.[0] ?? null })} />
                </Field>
                <Field label="Start (s)" htmlFor={`vt-s-${ci}-${ti}`}>
                  <Input id={`vt-s-${ci}-${ti}`} type="number" min={0} step="0.1" value={t.start} onChange={(e) => setTurn(ci, ti, { start: e.target.value })} placeholder="—" />
                </Field>
                <Button variant="ghost" size="icon" aria-label={`Remove turn ${ti + 1}`} disabled={c.turns.length === 1} onClick={() => setCall(ci, { turns: c.turns.filter((_, j) => j !== ti) })}>
                  <X />
                </Button>
              </div>
            ))}
          </div>
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" size="sm" onClick={() => setCall(ci, { turns: [...c.turns, newTurn(c.turns.at(-1)?.role === "user" ? "assistant" : "user")] })}>
              <Plus /> Add turn
            </Button>
            {calls.length > 1 && (
              <Button variant="ghost" size="sm" onClick={() => setCalls(calls.filter((_, j) => j !== ci))}>
                <Trash2 /> Remove call
              </Button>
            )}
          </div>
        </fieldset>
      ))}
      <p className="text-xs text-muted-foreground">
        One audio file per turn. WAV is uploaded as is; MP3, M4A, OGG and WebM are converted to WAV in your browser. Start times (seconds from the start of
        the call) enable Turn-taking; without them it is N/A.
      </p>
      <div className="flex flex-wrap items-center gap-2 border-t pt-3">
        <Button variant="outline" onClick={() => setCalls([...calls, newCall(calls.length + 1)])}>
          <Plus /> Add call
        </Button>
        <span className="ml-auto text-xs text-muted-foreground">{busy ?? problems[0] ?? ""}</span>
        <Button disabled={!!problems.length || !!busy} loading={!!busy} onClick={submit}>
          <Upload /> Upload calls
        </Button>
      </div>
    </div>
  );
}

function ZipUpload({ pid, onDone }: { pid: number; onDone: () => void }) {
  const m = useVoiceSetMutations(pid);
  const [file, setFile] = useState<File | null>(null);
  return (
    <div className="grid gap-4 lg:grid-cols-[1fr_340px]">
      <div className="space-y-4">
        <p className="text-sm text-muted-foreground">
          One ZIP with a <span className="font-mono">manifest.json</span> and the audio files it names (16-bit PCM WAV; 8/24/32-bit integer WAV is converted).
          Up to 200 MB, 25 MB per clip. Start from the sample pack: it has a healthy call and a broken one.
        </p>
        <Button variant="outline" asChild>
          <a href={SAMPLE_PACK_URL} download>
            <Download /> Download sample pack
          </a>
        </Button>
        <Field label="ZIP file" htmlFor="vz-file">
          <Input id="vz-file" type="file" accept=".zip,application/zip" onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
        </Field>
        <Button
          disabled={!file}
          loading={m.uploadZip.isPending}
          onClick={async () => {
            if (!file) return;
            try {
              const s = await m.uploadZip.mutateAsync(file);
              toast.success(`Uploaded “${s.name}” v${s.version}: ${s.calls.length} call(s)`);
              onDone();
            } catch (e) {
              toast.error(errorMessage(e));
            }
          }}
        >
          <Upload /> Upload ZIP
        </Button>
      </div>
      <div className="space-y-1">
        <p className="text-xs font-medium">manifest.json</p>
        <pre className="overflow-x-auto rounded-md bg-muted p-3 font-mono text-[11px] leading-relaxed">{MANIFEST_EXAMPLE}</pre>
        <p className="text-xs text-muted-foreground">
          Optional per call: <span className="font-mono">reference</span> (expected outcome), <span className="font-mono">tags</span>,{" "}
          <span className="font-mono">key</span>. A turn with <span className="font-mono">"audio": null</span> records an agent that never answered.
        </p>
      </div>
    </div>
  );
}

function UploadDialog({ pid, onClose }: { pid: number; onClose: () => void }) {
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent side="right" className="w-[min(1080px,96vw)]" title="Upload calls" description="Recorded conversations with your voice agent: one audio clip per turn, plus optional transcripts.">
        <Tabs defaultValue="build">
          <TabsList>
            <TabsTrigger value="build">Build in the browser</TabsTrigger>
            <TabsTrigger value="zip">ZIP pack</TabsTrigger>
          </TabsList>
          <TabsContent value="build" className="mt-4">
            <BuildUpload pid={pid} onDone={onClose} />
          </TabsContent>
          <TabsContent value="zip" className="mt-4">
            <ZipUpload pid={pid} onDone={onClose} />
          </TabsContent>
        </Tabs>
      </DialogContent>
    </Dialog>
  );
}

function CallsPanel({ pid, canEdit }: { pid: number; canEdit: boolean }) {
  const sets = useVoiceSets(pid);
  const m = useVoiceSetMutations(pid);
  const [uploading, setUploading] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-4">
        <p className="text-sm text-muted-foreground">
          A call set is a batch of recorded calls. Each call is a list of turns (user / agent), each with its audio clip and, optionally, what was said.
        </p>
        {canEdit && (
          <Button className="shrink-0" onClick={() => setUploading(true)}>
            <Upload /> Upload calls
          </Button>
        )}
      </div>
      {sets.isLoading && <TableSkeleton rows={2} />}
      {sets.data?.length === 0 && (
        <EmptyState
          icon={AudioLines}
          title="No calls uploaded"
          description="Upload recordings of your voice agent, or try the sample pack (ZIP pack tab) to see how scoring works."
          action={
            canEdit ? (
              <Button onClick={() => setUploading(true)}>
                <Upload /> Upload calls
              </Button>
            ) : undefined
          }
        />
      )}
      {sets.data?.map((s) => (
        <Card key={s.id}>
          <CardHeader className="flex-row items-start justify-between gap-4">
            <div>
              <CardTitle className="flex items-center gap-2">
                {s.name} <Badge variant="secondary">v{s.version}</Badge>
              </CardTitle>
              <CardDescription>
                {s.calls.length} call(s) · {s.calls.reduce((n, c) => n + c.turns.filter((t) => t.clip_id).length, 0)} clips ·{" "}
                {(s.total_bytes / 1024 / 1024).toFixed(1)} MB
                {s.description && ` · ${s.description}`}
              </CardDescription>
            </div>
            {canEdit && (
              <ConfirmButton
                variant="ghost"
                size="icon"
                title={`Delete “${s.name}” v${s.version}?`}
                confirmLabel="Delete set"
                consequences="Its audio is deleted. Past runs keep their scores, but their recordings no longer play."
                onConfirm={() => m.remove.mutateAsync(s.id)}
              >
                <Trash2 aria-label={`Delete ${s.name}`} />
              </ConfirmButton>
            )}
          </CardHeader>
          <CardContent className="space-y-2">
            {s.calls.map((c) => {
              const k = `${s.id}:${c.key}`;
              return (
                <div key={k} className="rounded-md border">
                  <button type="button" className="flex w-full cursor-pointer items-center gap-2 px-3 py-2 text-left text-sm" aria-expanded={open === k} onClick={() => setOpen(open === k ? null : k)}>
                    <span className="font-medium">{c.name}</span>
                    <span className="text-xs text-muted-foreground">
                      {c.turns.length} turns{c.criteria && ` · goal: ${c.criteria}`}
                    </span>
                    <span className="ml-auto text-xs text-primary">{open === k ? "Hide" : "Listen"}</span>
                  </button>
                  {open === k && (
                    <div className="border-t p-3">
                      <VoiceCallView call={c} />
                    </div>
                  )}
                </div>
              );
            })}
          </CardContent>
        </Card>
      ))}
      {uploading && <UploadDialog pid={pid} onClose={() => setUploading(false)} />}
    </div>
  );
}

// ---------------------------------------------------------------- run
function MetricGroup({ title, note, choices, selected, toggle }: { title: string; note: string; choices: Choice[]; selected: string[]; toggle: (k: string) => void }) {
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium">
        {title} <span className="font-normal text-muted-foreground">· {note}</span>
      </legend>
      <div className="grid gap-2 sm:grid-cols-2">
        {choices.map((m) => (
          <label key={key(m)} className="flex items-start gap-2 text-sm">
            <Checkbox className="mt-0.5" checked={selected.includes(key(m))} onCheckedChange={() => toggle(key(m))} />
            <span>
              {m.label} <EngineBadge engine={m.engine} />
              <span className="block text-xs text-muted-foreground">{m.hint}</span>
            </span>
          </label>
        ))}
      </div>
    </fieldset>
  );
}

function RunPanel({ pid, canEdit, goUpload }: { pid: number; canEdit: boolean; goUpload: () => void }) {
  const sets = useVoiceSets(pid);
  const judges = useJudges(pid);
  const start = useStartVoiceRun();
  const navigate = useNavigate();
  const [setId, setSetId] = useState<number | "">("");
  const [label, setLabel] = useState("Voice agent");
  const [metrics, setMetrics] = useState<string[]>([...AUDIO_METRICS, ...TEXT_METRICS].filter((m) => m.def).map(key));
  const [judgeId, setJudgeId] = useState<number | "">("");
  const [repeats, setRepeats] = useState(1);
  const [budget, setBudget] = useState("");
  const [est, setEst] = useState<VoiceEstimate | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    if (setId === "" && sets.data?.length) setSetId(sets.data[0].id);
  }, [sets.data, setId]);
  useEffect(() => {
    if (judgeId === "" && judges.data?.length) setJudgeId((judges.data.find((j) => j.is_default) ?? judges.data[0]).id);
  }, [judges.data, judgeId]);
  const body: VoiceRunIn | null = useMemo(
    () =>
      setId === "" || judgeId === "" || !metrics.length || !label.trim()
        ? null
        : {
            project_id: pid,
            call_set_id: Number(setId),
            judge_config_id: Number(judgeId),
            repeats,
            budget_usd: budget ? Number(budget) : null,
            output_label: label.trim(),
            metrics: metrics.map((k) => ({ metric: k.split("|")[0], engine: k.split("|")[1] })),
          },
    [pid, setId, judgeId, repeats, budget, metrics, label],
  );
  const sig = JSON.stringify(body);
  useEffect(() => {
    if (!body || !canEdit) return setEst(null);
    let live = true;
    const t = setTimeout(() => {
      estimateVoiceRun(body)
        .then((e) => live && (setEst(e), setErr(null)))
        .catch((e) => live && (setEst(null), setErr(errorMessage(e))));
    }, 300);
    return () => {
      live = false;
      clearTimeout(t);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sig, canEdit]);

  if (sets.data?.length === 0)
    return (
      <EmptyState
        icon={Sparkles}
        title="Upload calls first"
        description="Voice Testing scores recordings of your voice agent. Upload your own calls or the sample pack."
        action={
          <Button onClick={goUpload}>
            <Upload /> Go to Calls
          </Button>
        }
      />
    );
  const toggle = (k: string) => setMetrics(metrics.includes(k) ? metrics.filter((x) => x !== k) : [...metrics, k]);
  const usesJudge = metrics.some((k) => TEXT_METRICS.some((m) => key(m) === k) || k.startsWith("audio_glitches"));
  const chosenSet = sets.data?.find((s) => s.id === setId);
  return (
    <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_340px]">
      <Card>
        <CardContent className="space-y-5 pt-6">
          <div className="grid gap-3 sm:grid-cols-[1fr_220px]">
            <Field label="Call set" htmlFor="vr-set">
              <NativeSelect id="vr-set" value={setId} onChange={(e) => setSetId(Number(e.target.value))}>
                {sets.data?.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name} v{s.version} ({s.calls.length} calls)
                  </option>
                ))}
              </NativeSelect>
            </Field>
            <Field label="Agent label" htmlFor="vr-label" hint="Shown in results, history and gates.">
              <Input id="vr-label" value={label} maxLength={100} onChange={(e) => setLabel(e.target.value)} />
            </Field>
          </div>
          <MetricGroup title="Audio" note="DeepEval voice metrics, measured from the recordings. Free, no judge." choices={AUDIO_METRICS} selected={metrics} toggle={toggle} />
          <MetricGroup title="Transcript" note="Judge-scored, need the turns' text." choices={TEXT_METRICS} selected={metrics} toggle={toggle} />
          {chosenSet && !chosenSet.calls.some((c) => c.turns.some((t) => t.text)) && metrics.some((k) => TEXT_METRICS.some((m) => key(m) === k)) && (
            <p className="rounded-md bg-warn-bg p-2 text-xs text-warn">This set has no transcripts, so transcript metrics will be N/A.</p>
          )}
          <div className="grid gap-3 sm:grid-cols-3">
            <Field
              label="Judge"
              htmlFor="vr-judge"
              hint={
                usesJudge ? (
                  <Link className="text-primary hover:underline" to={`/p/${pid}/settings/judges`}>
                    Add or change judges
                  </Link>
                ) : (
                  "Not called by the audio metrics."
                )
              }
            >
              <NativeSelect id="vr-judge" value={judgeId} onChange={(e) => setJudgeId(Number(e.target.value))}>
                {judges.data?.map((j) => (
                  <option key={j.id} value={j.id}>
                    {j.name}
                  </option>
                ))}
              </NativeSelect>
            </Field>
            <Field label="Judge repeats" htmlFor="vr-rep" hint="Audio metrics are deterministic.">
              <NativeSelect id="vr-rep" value={repeats} onChange={(e) => setRepeats(Number(e.target.value))}>
                {[1, 2, 3].map((n) => (
                  <option key={n}>{n}</option>
                ))}
              </NativeSelect>
            </Field>
            <Field label="Budget cap (USD)" htmlFor="vr-budget">
              <Input id="vr-budget" type="number" min={0} step="0.01" placeholder="no cap" value={budget} onChange={(e) => setBudget(e.target.value)} />
            </Field>
          </div>
        </CardContent>
      </Card>
      <Card className="h-fit lg:sticky lg:top-4">
        <CardHeader>
          <CardTitle>Estimate</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3 text-sm">
          {judges.data?.length === 0 && (
            <p className="text-fail">
              Add a judge in{" "}
              <Link className="underline" to={`/p/${pid}/settings/judges`}>
                Settings
              </Link>{" "}
              first.
            </p>
          )}
          {err && <p className="text-fail">{err}</p>}
          {est && (
            <>
              <dl className="grid grid-cols-[1fr_auto] gap-y-1">
                <dt className="text-muted-foreground">Calls</dt>
                <dd className="text-right tabular-nums">{est.calls}</dd>
                <dt className="text-muted-foreground">Audio</dt>
                <dd className="text-right tabular-nums">{est.audio_seconds < 120 ? `${est.audio_seconds}s` : `${(est.audio_seconds / 60).toFixed(1)} min`}</dd>
                <dt className="text-muted-foreground">Audio checks (free)</dt>
                <dd className="text-right tabular-nums">{est.free_checks}</dd>
                <dt className="text-muted-foreground">Judge ({est.judge_calls} calls)</dt>
                <dd className="text-right tabular-nums">{fmtUsd(est.judge.usd)}</dd>
                <dt className="font-medium">Total</dt>
                <dd className="text-right font-medium tabular-nums">{fmtUsd(est.total_usd)}</dd>
              </dl>
              {est.warnings.map((w) => (
                <p key={w} className="rounded-md bg-warn-bg p-2 text-xs text-warn">
                  {w}
                </p>
              ))}
              {!!est.not_applicable.length && (
                <details className="rounded-md bg-muted p-2 text-xs">
                  <summary className="cursor-pointer">{est.not_applicable.length} N/A combination(s)</summary>
                  <ul className="mt-1 space-y-1">
                    {est.not_applicable.map((n) => (
                      <li key={n}>{n}</li>
                    ))}
                  </ul>
                </details>
              )}
            </>
          )}
          <Button
            className="w-full"
            disabled={!canEdit || !body || !est}
            loading={start.isPending}
            onClick={async () => {
              if (!body) return;
              try {
                const run = await start.mutateAsync(body);
                toast.success("Voice run started");
                navigate(`/p/${pid}/studio/voice/runs/${run.id}`);
              } catch (e) {
                toast.error(errorMessage(e));
              }
            }}
          >
            <Play /> Start voice run
          </Button>
        </CardContent>
      </Card>
    </div>
  );
}

function VoiceRuns({ pid }: { pid: number }) {
  const runs = useRuns(pid, { page: 1, page_size: 20, run_type: "voice", sort: "-created_at" });
  if (runs.isLoading) return <TableSkeleton rows={3} />;
  if (!runs.data?.items.length) return <EmptyState icon={FileArchive} title="No voice runs yet" description="Start one from the New run tab." />;
  return <RunsTable runs={runs.data.items} projectId={pid} hidden={["type"]} />;
}

export function VoiceTestingPage() {
  const pid = Number(useParams().projectId);
  const project = useProject(pid);
  const canEdit = project.data?.role !== "viewer";
  const [sp, setSp] = useSearchParams();
  const tab = sp.get("tab") ?? "run";
  const go = (v: string) => setSp({ tab: v }, { replace: true });
  return (
    <>
      <PageHeader
        crumbs={[{ label: "Test Studio" }, { label: "Voice Testing" }]}
        title="Voice Testing"
        description="Score recorded calls with your voice agent: responsiveness, audio quality, turn-taking and naturalness from the audio itself (DeepEval voice metrics), plus judge-scored metrics on the transcript."
      />
      <div className="space-y-4 p-6">
        <Tabs value={tab} onValueChange={go}>
          <TabsList>
            <TabsTrigger value="run">New run</TabsTrigger>
            <TabsTrigger value="runs">Runs</TabsTrigger>
            <TabsTrigger value="calls">Calls</TabsTrigger>
          </TabsList>
          <TabsContent value="run" className="mt-4">
            <RunPanel pid={pid} canEdit={canEdit} goUpload={() => go("calls")} />
          </TabsContent>
          <TabsContent value="runs" className="mt-4">
            <VoiceRuns pid={pid} />
          </TabsContent>
          <TabsContent value="calls" className="mt-4">
            <CallsPanel pid={pid} canEdit={canEdit} />
          </TabsContent>
        </Tabs>
      </div>
    </>
  );
}

