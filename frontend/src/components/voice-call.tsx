import { Bot, MicOff, User } from "lucide-react";

import { clipUrl, type VoiceCall, type VoiceTurn } from "@/hooks/voice";
import { cn } from "@/lib/utils";

const ROLE = {
  user: { label: "User", color: "var(--chart-2)", icon: User },
  assistant: { label: "Agent", color: "var(--chart-1)", icon: Bot },
} as const;

const secs = (s: number) => `${s.toFixed(1)}s`;

/** Two lanes (user / agent) on one time axis: gaps and overlaps between speakers are visible at a glance. */
export function CallTimeline({ turns }: { turns: VoiceTurn[] }) {
  const timed = turns.map((t, i) => ({ ...t, i })).filter((t) => t.start_time != null && t.duration != null);
  if (timed.length < 2) return null;
  const end = Math.max(...timed.map((t) => (t.start_time ?? 0) + (t.duration ?? 0)));
  const pct = (s: number) => `${(s / end) * 100}%`;
  const summary = timed.map((t) => `${ROLE[t.role].label} turn ${t.i + 1} ${secs(t.start_time!)}–${secs(t.start_time! + t.duration!)}`).join("; ");
  return (
    <figure className="space-y-1" aria-label={`Call timeline: ${summary}`}>
      {(["user", "assistant"] as const).map((role) => (
        <div key={role} className="grid grid-cols-[48px_1fr] items-center gap-2">
          <span className="text-xs text-muted-foreground">{ROLE[role].label}</span>
          <div className="relative h-4 rounded bg-muted">
            {timed
              .filter((t) => t.role === role)
              .map((t) => (
                <span
                  key={t.i}
                  className="absolute inset-y-0 rounded-sm"
                  style={{ left: pct(t.start_time!), width: `max(2px, ${pct(t.duration!)})`, background: ROLE[role].color }}
                  title={`Turn ${t.i + 1}: ${secs(t.start_time!)} → ${secs(t.start_time! + t.duration!)}`}
                />
              ))}
          </div>
        </div>
      ))}
      <figcaption className="grid grid-cols-[48px_1fr] gap-2 text-[11px] tabular-nums text-muted-foreground">
        <span />
        <span className="flex justify-between">
          <span>0s</span>
          <span>{secs(end)}</span>
        </span>
      </figcaption>
    </figure>
  );
}

/** Each turn with its transcript and a player. */
export function CallTurns({ call, compact = false }: { call: VoiceCall; compact?: boolean }) {
  return (
    <ol className="space-y-2">
      {call.turns.map((t, i) => {
        const R = ROLE[t.role];
        return (
          <li key={i} className={cn("grid gap-x-3 gap-y-1 rounded-md border bg-card p-2", compact ? "sm:grid-cols-[110px_1fr]" : "sm:grid-cols-[130px_1fr_minmax(0,300px)]")}>
            <div className="flex items-center gap-1.5 text-xs">
              <R.icon className="size-3.5 shrink-0" style={{ color: R.color }} aria-hidden />
              <span className="font-medium">
                {R.label} · turn {i + 1}
              </span>
            </div>
            <div className="min-w-0 text-sm">
              <p className={cn("whitespace-pre-wrap", !t.text && "italic text-muted-foreground")}>{t.text || "no transcript"}</p>
              <p className="text-[11px] tabular-nums text-muted-foreground">
                {t.start_time != null ? `starts ${secs(t.start_time)}` : "no start time"}
                {t.duration != null && ` · ${secs(t.duration)}`}
                {t.filename && ` · ${t.filename}`}
              </p>
            </div>
            {t.clip_id ? (
              <audio className={cn("h-8 w-full", compact && "sm:col-span-2")} controls preload="none" src={clipUrl(t.clip_id)} aria-label={`${R.label} turn ${i + 1} audio`} />
            ) : (
              <span className={cn("inline-flex h-fit items-center gap-1 self-center justify-self-start rounded px-1.5 py-0.5 text-xs", t.role === "assistant" ? "bg-warn-bg text-warn" : "bg-muted text-muted-foreground", compact && "sm:col-span-2")}>
                <MicOff className="size-3" aria-hidden /> no audio
              </span>
            )}
          </li>
        );
      })}
    </ol>
  );
}

export function VoiceCallView({ call }: { call: VoiceCall }) {
  return (
    <div className="space-y-3">
      <CallTimeline turns={call.turns} />
      <CallTurns call={call} />
    </div>
  );
}
