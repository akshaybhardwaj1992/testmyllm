import { CheckCircle2, ChevronDown, ChevronRight, PlugZap, Save, XCircle } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Field, Input, NativeSelect, Switch, Textarea } from "@/components/ui/primitives";
import { testConnector, useConnectorMutations } from "@/hooks/queries";
import { errorMessage } from "@/services/api";
import type { ConnectorTestOut, RagConnector } from "@/types";

export type ConnectorDraft = {
  name: string;
  endpoint_url: string;
  method: "POST" | "PUT" | "PATCH" | "GET";
  auth_header_name: string;
  auth_value: string;
  request_template: string;
  answer_path: string;
  contexts_path: string;
  context_text_path: string;
  timeout_s: number;
  // auto-refreshing token auth (D32)
  token_enabled: boolean;
  token_url: string;
  token_method: "POST" | "GET" | "PUT";
  token_body_format: "json" | "form";
  token_body: string; // write-only credentials; blank = keep the stored body
  token_path: string;
  token_expires_path: string;
  token_refresh_s: number;
  token_header: string;
  token_prefix: string;
};

const TOKEN_DEFAULTS = {
  token_enabled: false,
  token_url: "https://",
  token_method: "POST" as const,
  token_body_format: "json" as const,
  token_body: "",
  token_path: "access_token",
  token_expires_path: "expires_in",
  token_refresh_s: 240,
  token_header: "Authorization",
  token_prefix: "Bearer ",
};

const EMPTY: ConnectorDraft = {
  name: "My RAG API",
  endpoint_url: "https://",
  method: "POST",
  auth_header_name: "Authorization",
  auth_value: "",
  request_template: '{\n  "question": "{{question}}"\n}',
  answer_path: "answer",
  contexts_path: "contexts",
  context_text_path: "",
  timeout_s: 30,
  ...TOKEN_DEFAULTS,
};

const fromConnector = (c: RagConnector): ConnectorDraft => {
  const m = c.response_mapping as Record<string, string>;
  const t = (c.token_auth ?? {}) as Record<string, string | number | boolean>;
  return {
    ...TOKEN_DEFAULTS,
    token_enabled: !!t.enabled,
    token_url: (t.url as string) || TOKEN_DEFAULTS.token_url,
    token_method: ((t.method as string) || "POST") as ConnectorDraft["token_method"],
    token_body_format: ((t.body_format as string) || "json") as ConnectorDraft["token_body_format"],
    token_path: (t.token_path as string) ?? TOKEN_DEFAULTS.token_path,
    token_expires_path: (t.expires_in_path as string) ?? TOKEN_DEFAULTS.token_expires_path,
    token_refresh_s: Number(t.refresh_s ?? 240),
    token_header: (t.header_name as string) || "Authorization",
    token_prefix: (t.prefix as string) ?? "Bearer ",
    name: c.name, endpoint_url: c.endpoint_url, method: c.method as "POST" | "PUT" | "PATCH" | "GET", auth_header_name: c.auth_header_name,
    auth_value: "", request_template: c.request_template, answer_path: m.answer_path ?? "answer",
    contexts_path: m.contexts_path ?? "", context_text_path: m.context_text_path ?? "", timeout_s: c.timeout_s,
  };
};

const sameHeader = (a: string, b: string) => !!a.trim() && a.trim().toLowerCase() === (b.trim() || "Authorization").toLowerCase();

function localProblems(d: ConnectorDraft, storedAuth = false): string[] {
  const p: string[] = [];
  if (!d.name.trim()) p.push("Name is required");
  if (!/^https?:\/\/.+/.test(d.endpoint_url.trim())) p.push("Endpoint must start with http:// or https://");
  try {
    JSON.parse(d.request_template);
    if (!d.request_template.includes("{{question}}")) p.push("Request template must contain {{question}}");
  } catch {
    p.push("Request template is not valid JSON");
  }
  if (!d.answer_path.trim()) p.push("Answer path is required");
  if (d.auth_header_name && !/^[A-Za-z0-9\-_]+$/.test(d.auth_header_name)) p.push("Header name may only contain letters, digits, - and _");
  if (d.token_enabled) {
    if (!/^https?:\/\/.+/.test(d.token_url.trim())) p.push("Token URL must start with http:// or https://");
    if (!d.token_path.trim()) p.push("Token path is required");
    if (sameHeader(d.auth_header_name, d.token_header) && (d.auth_value || storedAuth))
      p.push(`The extra static header can't be "${d.auth_header_name.trim()}": the token is sent in that header. Use another header or clear it`);
    if (d.token_body.trim()) {
      try {
        const v = JSON.parse(d.token_body);
        if (typeof v !== "object" || Array.isArray(v) || v === null) p.push("Token request body must be a JSON object");
      } catch {
        p.push("Token request body is not valid JSON");
      }
    }
  }
  return p;
}

const body = (d: ConnectorDraft) => ({
  name: d.name.trim(),
  endpoint_url: d.endpoint_url.trim(),
  method: d.method,
  auth_header_name: d.auth_header_name.trim(),
  auth_value: d.auth_value || null,
  request_template: d.request_template,
  response_mapping: { answer_path: d.answer_path.trim(), contexts_path: d.contexts_path.trim(), context_text_path: d.context_text_path.trim() },
  timeout_s: Number(d.timeout_s) || 30,
  token_auth: {
    enabled: d.token_enabled,
    url: d.token_enabled ? d.token_url.trim() : "",
    method: d.token_method,
    body_format: d.token_body_format,
    token_path: d.token_path.trim() || "access_token",
    expires_in_path: d.token_expires_path.trim(),
    refresh_s: Math.max(10, Number(d.token_refresh_s) || 240),
    header_name: d.token_header.trim() || "Authorization",
    prefix: d.token_prefix,
  },
  token_body: d.token_body.trim() || null,
});

/** Create/edit a RAG connector and test it against the live endpoint with a sample question. */
export function ConnectorEditor({
  pid,
  connector,
  sampleQuestion,
  onSaved,
}: {
  pid: number;
  connector?: RagConnector;
  sampleQuestion: string;
  onSaved: (c: RagConnector) => void;
}) {
  const m = useConnectorMutations(pid);
  const [d, setD] = useState<ConnectorDraft>(connector ? fromConnector(connector) : EMPTY);
  const [question, setQuestion] = useState(sampleQuestion);
  const [result, setResult] = useState<ConnectorTestOut | null>(null);
  const [testing, setTesting] = useState(false);
  const [showRaw, setShowRaw] = useState(false);
  useEffect(() => setD(connector ? fromConnector(connector) : EMPTY), [connector]);
  useEffect(() => setQuestion((q) => q || sampleQuestion), [sampleQuestion]);
  const set = (patch: Partial<ConnectorDraft>) => (setD({ ...d, ...patch }), setResult(null));
  const problems = localProblems(d, !!connector?.auth_hint);

  const test = async () => {
    setTesting(true);
    try {
      setResult(await testConnector({ ...body(d), project_id: pid, connector_id: connector?.id ?? null, question }));
    } catch (e) {
      setResult({ ok: false, error: errorMessage(e), warnings: [], raw_preview: "" });
    } finally {
      setTesting(false);
    }
  };

  const save = async () => {
    try {
      const saved = await m.save.mutateAsync({ ...(connector ? { id: connector.id } : {}), ...body(d) });
      toast.success(`Connector "${saved.name}" saved`);
      onSaved(saved);
    } catch (e) {
      toast.error(errorMessage(e));
    }
  };

  return (
    <div className="grid grid-cols-[1fr_1fr] gap-6">
      <div className="space-y-4">
        <Field label="Name" htmlFor="cn-name">
          <Input id="cn-name" value={d.name} onChange={(e) => set({ name: e.target.value })} />
        </Field>
        <div className="grid grid-cols-[110px_1fr] gap-3">
          <Field label="Method" htmlFor="cn-method">
            <NativeSelect id="cn-method" value={d.method} onChange={(e) => set({ method: e.target.value as "POST" | "PUT" | "PATCH" | "GET" })}>
              <option>POST</option>
              <option>PUT</option>
              <option>PATCH</option>
              <option>GET</option>
            </NativeSelect>
          </Field>
          <Field label="Endpoint URL" htmlFor="cn-url" hint="Must be publicly reachable; private and internal addresses are blocked.">
            <Input id="cn-url" value={d.endpoint_url} onChange={(e) => set({ endpoint_url: e.target.value })} placeholder="https://rag.example.com/ask" />
          </Field>
        </div>
        <fieldset className="space-y-3 rounded-lg border p-3">
          <legend className="px-1 text-sm font-medium">Authentication</legend>
          <label className="flex items-start gap-3 text-sm">
            <Switch
              checked={d.token_enabled}
              onCheckedChange={(v) =>
                // the token goes in the Authorization header: drop the unused static default so the two never clash
                set(v && !d.auth_value && !connector?.auth_hint && sameHeader(d.auth_header_name, d.token_header) ? { token_enabled: v, auth_header_name: "" } : { token_enabled: v })
              }
            />
            <span>
              Get a token from a login endpoint (auto-refresh)
              <span className="block text-xs text-muted-foreground">
                For short-lived bearer tokens. TestMyLLM logs in, caches the token, refreshes it before it expires and once more on a 401, so long runs and
                scans keep working.
              </span>
            </span>
          </label>
          {d.token_enabled && (
            <div className="space-y-3 rounded-md bg-muted/40 p-3">
              <div className="grid grid-cols-[100px_1fr] gap-3">
                <Field label="Method" htmlFor="tk-m">
                  <NativeSelect id="tk-m" value={d.token_method} onChange={(e) => set({ token_method: e.target.value as ConnectorDraft["token_method"] })}>
                    <option>POST</option>
                    <option>PUT</option>
                    <option>GET</option>
                  </NativeSelect>
                </Field>
                <Field label="Token / login URL" htmlFor="tk-url">
                  <Input id="tk-url" value={d.token_url} onChange={(e) => set({ token_url: e.target.value })} placeholder="https://api.example.com/auth/login" />
                </Field>
              </div>
              <Field
                label="Request body (JSON)"
                htmlFor="tk-body"
                hint={connector?.token_body_set ? "Stored encrypted. Leave blank to keep it; type a new body to replace it." : "Credentials are encrypted at rest and never shown again."}
              >
                <Textarea
                  id="tk-body"
                  rows={3}
                  className="font-mono text-xs"
                  value={d.token_body}
                  onChange={(e) => set({ token_body: e.target.value })}
                  placeholder={connector?.token_body_set ? "•••••• (stored)" : '{"username": "qa@example.com", "password": "…"}'}
                />
              </Field>
              <div className="grid grid-cols-3 gap-3">
                <Field label="Send body as" htmlFor="tk-fmt">
                  <NativeSelect id="tk-fmt" value={d.token_body_format} onChange={(e) => set({ token_body_format: e.target.value as "json" | "form" })}>
                    <option value="json">JSON</option>
                    <option value="form">Form (OAuth)</option>
                  </NativeSelect>
                </Field>
                <Field label="Token path" htmlFor="tk-path" hint="e.g. access_token · data.token">
                  <Input id="tk-path" className="font-mono text-xs" value={d.token_path} onChange={(e) => set({ token_path: e.target.value })} />
                </Field>
                <Field label="Expires-in path" htmlFor="tk-exp" hint="seconds; optional">
                  <Input id="tk-exp" className="font-mono text-xs" value={d.token_expires_path} onChange={(e) => set({ token_expires_path: e.target.value })} />
                </Field>
              </div>
              <div className="grid grid-cols-3 gap-3">
                <Field label="Refresh at least every (s)" htmlFor="tk-ref">
                  <Input id="tk-ref" type="number" min={10} max={86400} value={d.token_refresh_s} onChange={(e) => set({ token_refresh_s: Number(e.target.value) })} />
                </Field>
                <Field label="Send in header" htmlFor="tk-hdr">
                  <Input id="tk-hdr" value={d.token_header} onChange={(e) => set({ token_header: e.target.value })} />
                </Field>
                <Field label="Prefix" htmlFor="tk-pre">
                  <Input id="tk-pre" value={d.token_prefix} onChange={(e) => set({ token_prefix: e.target.value })} />
                </Field>
              </div>
            </div>
          )}
        <div className="grid grid-cols-2 gap-3">
          <Field label={d.token_enabled ? "Extra static header (optional)" : "Auth header (optional)"} htmlFor="cn-hdr">
            <Input id="cn-hdr" value={d.auth_header_name} onChange={(e) => set({ auth_header_name: e.target.value })} placeholder={d.token_enabled ? "e.g. X-API-Key" : "Authorization"} />
          </Field>
          <Field
            label="Header value"
            htmlFor="cn-auth"
            hint={connector?.auth_hint ? `Stored: ${connector.auth_hint}. Leave blank to keep it.` : "Encrypted at rest; never shown again."}
          >
            <Input id="cn-auth" type="password" autoComplete="new-password" value={d.auth_value} onChange={(e) => set({ auth_value: e.target.value })} placeholder={d.token_enabled ? "e.g. an API key" : "Bearer …"} />
          </Field>
        </div>
        </fieldset>
        <Field
          label={d.method === "GET" ? "Query parameters (JSON)" : "Request body template (JSON)"}
          htmlFor="cn-tpl"
          hint={'"{{question}}" is replaced by each test question (JSON-escaped).'}
        >
          <Textarea id="cn-tpl" rows={5} className="font-mono text-xs" value={d.request_template} onChange={(e) => set({ request_template: e.target.value })} />
        </Field>
        <fieldset className="space-y-3 rounded-lg border p-3">
          <legend className="px-1 text-sm font-medium">Response mapping (JSON paths)</legend>
          <p className="text-xs text-muted-foreground">
            JSON and <b>streaming</b> (Server-Sent Events, <code>data: {"{…}"}</code> lines) responses both work. For a stream, the answer comes from a final{" "}
            <code>done</code> event when it has the full text, otherwise the streamed chunks are joined; the answer path is applied to each event (common fields
            like <code>content</code> are found automatically).
          </p>
          <Field label="Answer path" htmlFor="cn-ans" hint='e.g. answer · data.output · choices[0].message.content · content (streams)'>
            <Input id="cn-ans" className="font-mono text-xs" value={d.answer_path} onChange={(e) => set({ answer_path: e.target.value })} />
          </Field>
          <Field label="Retrieved contexts path" htmlFor="cn-ctx" hint="e.g. contexts · sources[*] · result.documents[*]. Leave empty if the API does not return them (retrieval metrics then show N/A).">
            <Input id="cn-ctx" className="font-mono text-xs" value={d.contexts_path} onChange={(e) => set({ contexts_path: e.target.value })} />
          </Field>
          <Field label="Text inside each context (optional)" htmlFor="cn-ctxt" hint="e.g. text · page_content. Without it, text/content/page_content are tried.">
            <Input id="cn-ctxt" className="font-mono text-xs" value={d.context_text_path} onChange={(e) => set({ context_text_path: e.target.value })} />
          </Field>
        </fieldset>
        <Field label="Timeout (seconds)" htmlFor="cn-to" className="w-40">
          <Input id="cn-to" type="number" min={1} max={300} value={d.timeout_s} onChange={(e) => set({ timeout_s: Number(e.target.value) })} />
        </Field>
        {problems.length > 0 && (
          <ul role="alert" className="space-y-0.5 rounded-md bg-fail-bg px-3 py-2 text-sm text-fail">
            {problems.map((p) => (
              <li key={p}>{p}</li>
            ))}
          </ul>
        )}
      </div>

      <div className="space-y-3">
        <div className="rounded-lg border p-3">
          <Field label="Sample question" htmlFor="cn-q" hint="Taken from the first case of your dataset.">
            <Textarea id="cn-q" rows={2} value={question} onChange={(e) => setQuestion(e.target.value)} />
          </Field>
          <div className="mt-3 flex gap-2">
            <Button variant="outline" disabled={problems.length > 0 || !question.trim()} loading={testing} onClick={test}>
              <PlugZap /> Test connection
            </Button>
            <Button disabled={problems.length > 0} loading={m.save.isPending} onClick={save}>
              <Save /> {connector ? "Save changes" : "Save connector"}
            </Button>
          </div>
        </div>
        {!result && (
          <p className="rounded-lg border border-dashed p-6 text-center text-sm text-muted-foreground">
            Test the connection to preview the parsed answer and retrieved contexts before running.
          </p>
        )}
        {result && !result.ok && (
          <div role="alert" className="flex gap-2 rounded-lg bg-fail-bg p-3 text-sm text-fail">
            <XCircle className="mt-0.5 size-4 shrink-0" aria-hidden />
            <span className="break-words">{result.error}</span>
          </div>
        )}
        {result?.ok && (
          <div className="space-y-3 rounded-lg border p-3 text-sm">
            <p className="flex items-center gap-2 text-pass">
              <CheckCircle2 className="size-4" aria-hidden /> HTTP {result.status_code} in {result.latency_ms} ms
            </p>
            {result.warnings.map((w) => (
              <p key={w} className="rounded bg-warn-bg px-2 py-1 text-xs text-warn">
                {w}
              </p>
            ))}
            <div>
              <h4 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Parsed answer</h4>
              <p className="mt-1 whitespace-pre-wrap rounded bg-muted/50 p-2">{result.answer}</p>
            </div>
            <div>
              <h4 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                Retrieved contexts ({result.contexts?.length ?? "not mapped"})
              </h4>
              <ol className="mt-1 space-y-1">
                {result.contexts?.map((c, i) => (
                  <li key={i} className="rounded border p-2 text-xs">
                    <span className="mr-1 font-semibold text-muted-foreground">#{i + 1}</span>
                    {c}
                  </li>
                ))}
              </ol>
            </div>
            <button type="button" className="flex cursor-pointer items-center gap-1 text-xs text-muted-foreground" onClick={() => setShowRaw(!showRaw)} aria-expanded={showRaw}>
              {showRaw ? <ChevronDown className="size-3" /> : <ChevronRight className="size-3" />} Raw response (first 2 KB)
            </button>
            {showRaw && <pre className="max-h-48 overflow-auto rounded bg-muted p-2 text-[11px]">{result.raw_preview}</pre>}
          </div>
        )}
      </div>
    </div>
  );
}
