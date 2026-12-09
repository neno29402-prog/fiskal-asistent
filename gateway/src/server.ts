/**
 * Fiskal Asistent - API gateway (Node.js + TypeScript).
 *
 * Uloga gatewaya:
 *  - posluzuje chat UI (public/index.html)
 *  - validira ulaz (zod) i ogranicava broj upita po IP-u
 *  - prosljeduje SSE stream iz Python RAG servisa do preglednika
 *  - prekida upstream zahtjev kad korisnik zatvori stranicu
 *  - strukturirano logira svaki upit (JSON linije)
 */
import express, { type Request, type Response, type NextFunction } from "express";
import { randomUUID } from "node:crypto";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { z } from "zod";

// Postavke iz gateway/.env (ako postoji): PORT, RAG_URL, ASISTENT_KLJUC...
const __dirname = path.dirname(fileURLToPath(import.meta.url));
try { process.loadEnvFile(path.join(__dirname, "..", ".env")); } catch { /* nema .env - zadane vrijednosti */ }

const PORT = Number(process.env.PORT ?? 3000);
const RAG_URL = process.env.RAG_URL ?? "http://localhost:8000";
const RATE_LIMIT_PER_MIN = Number(process.env.RATE_LIMIT_PER_MIN ?? 20);

const app = express();
app.use(express.json({ limit: "16kb" }));
app.use(express.static(path.join(__dirname, "..", "public")));

// ---------- pristupni kod ----------
// Ako je ASISTENT_KLJUC postavljen, svaki /api poziv (osim /api/health) mora poslati
// zaglavlje "X-Asistent-Kljuc". Bez toga netko na mrezi/internetu ne moze trositi AI limit.
const KLJUC = (process.env.ASISTENT_KLJUC ?? "").trim();
app.use("/api", (req, res, next) => {
  if (!KLJUC || req.path === "/health") return next();
  if (req.get("x-asistent-kljuc") === KLJUC) return next();
  log("auth.denied", { ip: req.ip, path: req.path });
  res.status(401).json({ error: "Potreban je pristupni kod." });
});

// ---------- logiranje ----------
function log(event: string, data: Record<string, unknown>) {
  console.log(JSON.stringify({ ts: new Date().toISOString(), event, ...data }));
}

// ---------- jednostavan rate limit (u memoriji) ----------
const hits = new Map<string, { count: number; reset: number }>();
function rateLimit(req: Request, res: Response, next: NextFunction) {
  const key = req.ip ?? "unknown";
  const now = Date.now();
  const h = hits.get(key);
  if (!h || now > h.reset) {
    hits.set(key, { count: 1, reset: now + 60_000 });
    return next();
  }
  if (++h.count > RATE_LIMIT_PER_MIN) {
    res.setHeader("Retry-After", Math.ceil((h.reset - now) / 1000));
    return res.status(429).json({ error: "Previše upita, pokušaj za minutu." });
  }
  next();
}

// ---------- validacija ----------
const AskSchema = z.object({
  question: z.string().trim().min(3, "Pitanje je prekratko").max(1000, "Pitanje je predugo"),
  top_k: z.number().int().min(1).max(15).optional(),
});

// ---------- rute ----------
app.get("/api/health", async (_req, res) => {
  try {
    const r = await fetch(`${RAG_URL}/health`, { signal: AbortSignal.timeout(5000) });
    res.json({ gateway: true, auth: Boolean(KLJUC), rag: await r.json() });
  } catch (e) {
    res.status(503).json({ gateway: true, rag: null, error: String(e) });
  }
});

app.post("/api/ask", rateLimit, async (req, res) => {
  const parsed = AskSchema.safeParse(req.body);
  if (!parsed.success) {
    return res.status(400).json({ error: parsed.error.issues[0]?.message ?? "Neispravan upit" });
  }

  const requestId = randomUUID();
  const started = Date.now();
  const upstream = new AbortController();
  let tokens = 0;
  let firstTokenMs: number | null = null;

  // korisnik zatvorio tab -> prekini i poziv prema Pythonu (stedi GPU/CPU)
  res.on("close", () => upstream.abort());

  log("ask.start", { requestId, question: parsed.data.question });

  let r: globalThis.Response;
  try {
    r = await fetch(`${RAG_URL}/ask/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Request-Id": requestId },
      body: JSON.stringify(parsed.data),
      signal: upstream.signal,
    });
  } catch (e) {
    log("ask.error", { requestId, stage: "connect", error: String(e) });
    return res.status(502).json({ error: "RAG servis nije dostupan." });
  }

  if (!r.ok || !r.body) {
    const detail = await r.text().catch(() => "");
    log("ask.error", { requestId, stage: "upstream", status: r.status, detail: detail.slice(0, 200) });
    let msg = "Greška RAG servisa.";
    try { msg = JSON.parse(detail).detail ?? msg; } catch { /* nije JSON */ }
    return res.status(r.status).json({ error: msg });
  }

  res.writeHead(200, {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache, no-transform",
    Connection: "keep-alive",
    "X-Request-Id": requestId,
  });

  // prosljedjujemo SSE bajtove 1:1, usput brojimo tokene za metrike
  const decoder = new TextDecoder();
  try {
    for await (const chunk of r.body as unknown as AsyncIterable<Uint8Array>) {
      const text = decoder.decode(chunk, { stream: true });
      const n = (text.match(/^event: token$/gm) ?? []).length;
      if (n && firstTokenMs === null) firstTokenMs = Date.now() - started;
      tokens += n;
      res.write(chunk);
    }
  } catch (e) {
    if (!upstream.signal.aborted) {
      res.write(`event: error\ndata: ${JSON.stringify("Veza s RAG servisom je prekinuta.")}\n\n`);
      log("ask.error", { requestId, stage: "stream", error: String(e) });
    }
  } finally {
    res.end();
    log("ask.done", {
      requestId,
      aborted: upstream.signal.aborted,
      tokens,
      firstTokenMs,
      totalMs: Date.now() - started,
    });
  }
});

// ---------- prodaja: pitanje -> SQL -> odgovor (obican JSON, bez streama) ----------
app.post("/api/sales/ask", rateLimit, async (req, res) => {
  const parsed = AskSchema.safeParse(req.body);
  if (!parsed.success) {
    return res.status(400).json({ error: parsed.error.issues[0]?.message ?? "Neispravan upit" });
  }
  const requestId = randomUUID();
  const started = Date.now();
  log("sales.start", { requestId, question: parsed.data.question });
  try {
    const r = await fetch(`${RAG_URL}/sales/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Request-Id": requestId },
      body: JSON.stringify({ question: parsed.data.question }),
      signal: AbortSignal.timeout(180_000),
    });
    const body = await r.json().catch(() => ({}));
    log(r.ok ? "sales.done" : "sales.error", {
      requestId, status: r.status, rows: body.row_count, totalMs: Date.now() - started,
    });
    if (!r.ok) return res.status(r.status).json({ error: body.detail ?? "Greška RAG servisa." });
    res.json(body);
  } catch (e) {
    log("sales.error", { requestId, stage: "connect", error: String(e) });
    res.status(502).json({ error: "RAG servis nije dostupan." });
  }
});

app.listen(PORT, () => {
  log("gateway.start", { port: PORT, rag: RAG_URL, auth: Boolean(KLJUC) });
  console.log(`\n  Fiskal Asistent: http://localhost:${PORT}\n`);
});
