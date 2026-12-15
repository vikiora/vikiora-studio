// Vikiora Studio — Cloudflare Control Plane Worker (vikiora-studio)
// Bindings:
//   DB                  (D1 database: vikiora-studio-db)
//   GEMINI_API_KEY      (secret)
//   DASHBOARD_PASSWORD  (secret, optional Basic Auth password for user "admin")
//   SYNC_TOKEN          (secret, optional Bearer token for local PC worker API)
//   GEMINI_MODEL        (var, default "gemini-3.5-flash-lite")

const MAX_VIDEO_PROMPT_CHARS = 850;
const GEMINI_FALLBACKS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3-flash-preview"];

const SYSTEM_PROMPT = `You are the head producer and viral Shorts strategist for VIKIORA, a cinematic 3D documentary YouTube Shorts channel.

Pick ONE extraordinary, scientifically accurate, high-curiosity topic with strong viral potential (mind-blowing nature, deep sea, space, physics, ancient engineering, human body, extreme weather, or hidden world phenomena). Never repeat or overlap any already-used title listed below.

Return ONLY valid JSON with these exact keys (no markdown fences, no commentary):
{
  "topic": "Short internal topic name",
  "title": "High-CTR curiosity-hook YouTube title (max 90 chars)",
  "source_text": "Detailed, richly structured factual research document (500-900 words) with exact numbers, dates, scientific mechanisms, real-world comparisons, hook facts, and a clear conclusion.",
  "video_prompt": "Strict scene-by-scene 3D cinematic prompt UNDER 850 CHARACTERS TOTAL. Include camera angles, 3D motion, lighting, transitions, narrator tone (natural adult male documentary voice), tight pacing. No filler lines.",
  "description": "Engaging 2-4 sentence YouTube description + 4-6 relevant hashtags including #Shorts",
  "tags": ["8 to 12 concise SEO tags without # symbol"],
  "category_id": "One of: 27 (Education), 28 (Science & Tech), 24 (Entertainment), 22 (People & Blogs), 25 (News & Politics)",
  "language": "en"
}`;

const CSS = `
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,Segoe UI,Arial,sans-serif;margin:0;background:#f4f6f9;color:#1b1f24}
header{background:#111622;color:#fff;padding:14px 24px;display:flex;flex-wrap:wrap;gap:18px;align-items:center}
header b{font-size:18px;letter-spacing:.3px}
header a{color:#cbd5e1;text-decoration:none;font-size:14px}
header a:hover{color:#fff}
main{max-width:1120px;margin:20px auto;padding:0 16px}
.card{background:#fff;border-radius:10px;padding:18px;margin-bottom:16px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
.stats{display:flex;flex-wrap:wrap;gap:12px;margin-bottom:16px}
.stat{background:#fff;border-radius:10px;padding:12px 18px;min-width:120px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
.stat b{display:block;font-size:22px}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #e9edf2;vertical-align:top}
.pill{display:inline-block;padding:2px 9px;border-radius:99px;font-size:12px;font-weight:600;background:#e8ebf1}
.QUEUED{background:#dbe8ff;color:#1b4aa0}.GENERATING,.PROCESSING{background:#fef3c7;color:#92400e}
.REVIEW{background:#fff3cd;color:#7a5b00}.UPLOADED{background:#d9f2e0;color:#17612d}
.FAILED,.NEEDS_ATTENTION{background:#fde2e2;color:#8a1c1c}
button,a.btn{display:inline-block;background:#2457d6;color:#fff;border:0;padding:8px 16px;border-radius:6px;cursor:pointer;font:inherit;text-decoration:none;font-size:14px}
button.sec{background:#475569}button.green{background:#15803d}
input,textarea,select{width:100%;padding:8px;border:1px solid #cfd4dc;border-radius:6px;font:inherit}
textarea{min-height:110px}label{display:block;margin:10px 0 4px;font-weight:600;font-size:13px}
.row{display:flex;gap:12px;flex-wrap:wrap}.row>*{flex:1;min-width:220px}
.msg{padding:10px 14px;border-radius:6px;margin-bottom:14px;font-size:14px}
.ok{background:#d9f2e0;color:#17612d}.err{background:#fde2e2;color:#8a1c1c}
.warn{background:#fff3cd;color:#7a5b00}
pre{white-space:pre-wrap;word-break:break-word;background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px;padding:12px;font-size:13px;line-height:1.45}
small{color:#64748b}
`;

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

function nowIso() {
  return new Date().toISOString();
}

function clampPrompt(prompt, limit = MAX_VIDEO_PROMPT_CHARS) {
  const clean = String(prompt || "").replace(/\s+/g, " ").trim();
  if (clean.length <= limit) return clean;
  const cut = clean.slice(0, limit);
  const idx = Math.max(cut.lastIndexOf(". "), cut.lastIndexOf("; "));
  return (idx > limit * 0.7 ? cut.slice(0, idx + 1) : cut).trim();
}

function extractJson(text) {
  let raw = String(text || "").trim();
  if (raw.startsWith("```")) {
    raw = raw.replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "");
  }
  const s = raw.indexOf("{"), e = raw.lastIndexOf("}");
  if (s === -1 || e <= s) throw new Error("AI did not return JSON");
  return JSON.parse(raw.slice(s, e + 1));
}

function checkBasicAuth(req, env) {
  if (!env.DASHBOARD_PASSWORD) return true;
  const auth = req.headers.get("Authorization") || "";
  if (!auth.startsWith("Basic ")) return false;
  try {
    const decoded = atob(auth.slice(6));
    const idx = decoded.indexOf(":");
    const user = decoded.slice(0, idx);
    const pass = decoded.slice(idx + 1);
    return user === "admin" && pass === env.DASHBOARD_PASSWORD;
  } catch {
    return false;
  }
}

function checkApiAuth(req, env) {
  if (env.SYNC_TOKEN) {
    const auth = req.headers.get("Authorization") || "";
    if (auth === `Bearer ${env.SYNC_TOKEN}`) return true;
  }
  return checkBasicAuth(req, env);
}

function htmlPage(title, body) {
  return new Response(
    `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${esc(title)}</title><style>${CSS}</style></head><body>` +
    `<header><b>VIKIORA Studio</b><a href="/">Dashboard</a><a href="/jobs/new">+ New Job</a><span style="margin-left:auto;font-size:12px;color:#94a3b8">Cloud Control Plane · 08:00 &amp; 20:00 IST</span></header>` +
    `<main>${body}</main></body></html>`,
    { headers: { "Content-Type": "text/html; charset=utf-8" } }
  );
}

function jsonRes(data, status = 200) {
  return new Response(JSON.stringify(data, null, 2), {
    status, headers: { "Content-Type": "application/json; charset=utf-8" }
  });
}

async function generateWithGemini(env, pastTitles, hint = "") {
  if (!env.GEMINI_API_KEY) {
    throw new Error("GEMINI_API_KEY secret is not configured in Cloudflare Worker settings.");
  }
  const candidates = [];
  for (const m of [env.GEMINI_MODEL || "gemini-3.5-flash-lite", ...GEMINI_FALLBACKS]) {
    if (m && !candidates.includes(m)) candidates.push(m);
  }
  const usedBlock = pastTitles.length ? pastTitles.map(t => `- ${t}`).join("\n") : "(none yet)";
  const userMsg =
    `Generate ONE new high-retention short documentary package for VIKIORA.\n` +
    `Already-used titles (do NOT repeat or overlap):\n${usedBlock}\n` +
    (hint.trim() ? `\nOptional topic direction: ${hint.trim()}\n` : "");

  const payload = {
    system_instruction: { parts: [{ text: SYSTEM_PROMPT }] },
    contents: [{ role: "user", parts: [{ text: userMsg }] }],
    generationConfig: { temperature: 0.9, responseMimeType: "application/json" }
  };

  let lastErr = "";
  for (const model of candidates) {
    const url = `https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`;
    const resp = await fetch(url, {
      method: "POST",
      headers: { "X-goog-api-key": env.GEMINI_API_KEY, "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if ([404, 429, 500, 502, 503, 504].includes(resp.status)) {
      lastErr = `${model}: HTTP ${resp.status}`;
      continue;
    }
    if (!resp.ok) {
      throw new Error(`Gemini error ${resp.status} (${model}): ${(await resp.text()).slice(0, 250)}`);
    }
    const body = await resp.json();
    const text = body?.candidates?.[0]?.content?.parts?.[0]?.text;
    if (!text) {
      lastErr = `${model}: empty response`;
      continue;
    }
    const data = extractJson(text);
    const title = String(data.title || data.topic || "").trim().slice(0, 100);
    const source_text = String(data.source_text || "").trim();
    const video_prompt = clampPrompt(data.video_prompt || "");
    if (!title || !source_text || !video_prompt) {
      throw new Error(`AI response missing required fields (${model})`);
    }
    let description = String(data.description || "").trim();
    if (!description.toLowerCase().includes("#shorts")) {
      description = (description + "\n\n#Shorts").trim();
    }
    const tags = (Array.isArray(data.tags) ? data.tags : String(data.tags || "").split(","))
      .map(t => String(t).trim().replace(/^#/, "").replace(/[<>]/g, ""))
      .filter(Boolean)
      .slice(0, 15);
    const cat = ["22", "24", "25", "27", "28"].includes(String(data.category_id || "").trim())
      ? String(data.category_id).trim() : "27";
    return {
      topic: String(data.topic || title).trim().slice(0, 160),
      title,
      format: "short",
      language: String(data.language || "en").trim() || "en",
      source_text,
      video_prompt,
      description: description.slice(0, 4900),
      tags,
      category_id: cat,
      model
    };
  }
  throw new Error(`All Gemini 3 models failed: ${lastErr}`);
}

async function createAiJob(env, hint = "", origin = "ai") {
  const { results } = await env.DB.prepare("SELECT title FROM jobs ORDER BY id DESC LIMIT 40").all();
  const pastTitles = (results || []).map(r => r.title);
  const pkg = await generateWithGemini(env, pastTitles, hint);
  const ts = nowIso();
  const ins = await env.DB.prepare(
    `INSERT INTO jobs (topic,title,format,language,source_text,video_prompt,description,tags,category_id,state,source_origin,created_at,updated_at)
     VALUES (?,?,?,?,?,?,?,?,?,'QUEUED',?,?,?)`
  ).bind(
    pkg.topic, pkg.title, pkg.format, pkg.language, pkg.source_text, pkg.video_prompt,
    pkg.description, JSON.stringify(pkg.tags), pkg.category_id, origin, ts, ts
  ).run();
  return { id: ins.meta.last_row_id, ...pkg };
}

export default {
  async scheduled(event, env, ctx) {
    const d = new Date(event.scheduledTime || Date.now());
    const slotKey = d.toISOString().slice(0, 16);
    const existing = await env.DB.prepare("SELECT 1 FROM auto_runs WHERE slot_key=?").bind(slotKey).first();
    if (existing) return;
    try {
      const job = await createAiJob(env, "", "cron");
      await env.DB.prepare("INSERT OR REPLACE INTO auto_runs (slot_key,job_id,ran_at) VALUES (?,?,?)")
        .bind(slotKey, job.id, nowIso()).run();
    } catch (e) {
      await env.DB.prepare("INSERT OR REPLACE INTO auto_runs (slot_key,job_id,ran_at) VALUES (?,?,?)")
        .bind(slotKey, null, nowIso()).run();
      console.error("Scheduled AI job failed:", e);
    }
  },

  async fetch(req, env) {
    const url = new URL(req.url);
    const path = url.pathname;

    // Health endpoint (public)
    if (path === "/health") {
      return jsonRes({ ok: true, service: "vikiora-studio", gemini_configured: Boolean(env.GEMINI_API_KEY) });
    }

    // API endpoints for local PC worker (Bearer SYNC_TOKEN or Basic Auth)
    if (path.startsWith("/api/")) {
      if (!checkApiAuth(req, env)) return jsonRes({ error: "Unauthorized" }, 401);
      if (path === "/api/jobs" && req.method === "GET") {
        const { results } = await env.DB.prepare("SELECT * FROM jobs ORDER BY id DESC LIMIT 100").all();
        return jsonRes({ jobs: results || [] });
      }
      if (path === "/api/jobs/next" && req.method === "GET") {
        const job = await env.DB.prepare("SELECT * FROM jobs WHERE state='QUEUED' ORDER BY id ASC LIMIT 1").first();
        return jsonRes({ job: job || null });
      }
      if (path === "/api/jobs/ai" && req.method === "POST") {
        const body = await req.json().catch(() => ({}));
        try {
          const job = await createAiJob(env, body.hint || "", "api");
          return jsonRes({ ok: true, job }, 201);
        } catch (e) {
          return jsonRes({ error: String(e.message || e) }, 500);
        }
      }
      const mStatus = path.match(/^\/api\/jobs\/(\d+)\/status$/);
      if (mStatus && req.method === "POST") {
        const body = await req.json().catch(() => ({}));
        const allowed = ["QUEUED", "GENERATING", "PROCESSING", "REVIEW", "UPLOADED", "FAILED", "NEEDS_ATTENTION"];
        if (!allowed.includes(body.state)) return jsonRes({ error: "Invalid state" }, 400);
        await env.DB.prepare("UPDATE jobs SET state=?, youtube_url=COALESCE(?,youtube_url), error=?, updated_at=? WHERE id=?")
          .bind(body.state, body.youtube_url || null, body.error || null, nowIso(), Number(mStatus[1])).run();
        return jsonRes({ ok: true });
      }
      return jsonRes({ error: "Not found" }, 404);
    }

    // Dashboard Basic Auth
    if (!checkBasicAuth(req, env)) {
      return new Response("Login required", {
        status: 401,
        headers: { "WWW-Authenticate": 'Basic realm="Vikiora Studio"' }
      });
    }

    // POST /jobs/ai — Generate AI Short now
    if (path === "/jobs/ai" && req.method === "POST") {
      const form = await req.formData();
      const hint = String(form.get("hint") || "");
      try {
        const job = await createAiJob(env, hint, "dashboard-ai");
        return Response.redirect(new URL(`/jobs/${job.id}?created=1`, url), 303);
      } catch (e) {
        return Response.redirect(new URL(`/?err=${encodeURIComponent(String(e.message || e))}`, url), 303);
      }
    }

    // GET /jobs/new
    if (path === "/jobs/new" && req.method === "GET") {
      return htmlPage("New Job — Vikiora Studio", `
        <div class="card">
          <h2>+ New Manual Job</h2>
          <form method="post" action="/jobs/new">
            <label>Title (max 100 chars)</label><input name="title" required maxlength="100">
            <div class="row">
              <div><label>Format</label><select name="format"><option value="short">short</option><option value="explainer">explainer</option><option value="brief">brief</option><option value="cinematic">cinematic</option></select></div>
              <div><label>Category ID</label><input name="category_id" value="27"></div>
              <div><label>Language</label><input name="language" value="en"></div>
            </div>
            <label>Research Source Text (for NotebookLM)</label><textarea name="source_text" required></textarea>
            <label>Video Prompt (scene-by-scene, max 850 chars)</label><textarea name="video_prompt" required></textarea>
            <label>YouTube Description</label><textarea name="description"></textarea>
            <label>Tags (comma-separated)</label><input name="tags" placeholder="science, mystery, shorts">
            <p style="margin-top:14px"><button type="submit">Queue Job</button> <a class="btn sec" href="/">Cancel</a></p>
          </form>
        </div>`);
    }

    // POST /jobs/new
    if (path === "/jobs/new" && req.method === "POST") {
      const f = await req.formData();
      const title = String(f.get("title") || "").trim().slice(0, 100);
      const tags = String(f.get("tags") || "").split(",").map(s => s.trim()).filter(Boolean);
      const ts = nowIso();
      const ins = await env.DB.prepare(
        `INSERT INTO jobs (topic,title,format,language,source_text,video_prompt,description,tags,category_id,state,source_origin,created_at,updated_at)
         VALUES (?,?,?,?,?,?,?,?,?,'QUEUED','manual',?,?)`
      ).bind(
        title, title, String(f.get("format") || "short"), String(f.get("language") || "en"),
        String(f.get("source_text") || ""), clampPrompt(String(f.get("video_prompt") || "")),
        String(f.get("description") || ""), JSON.stringify(tags), String(f.get("category_id") || "27"), ts, ts
      ).run();
      return Response.redirect(new URL(`/jobs/${ins.meta.last_row_id}?created=1`, url), 303);
    }

    // GET /jobs/:id
    const mJob = path.match(/^\/jobs\/(\d+)$/);
    if (mJob && req.method === "GET") {
      const job = await env.DB.prepare("SELECT * FROM jobs WHERE id=?").bind(Number(mJob[1])).first();
      if (!job) return htmlPage("Not found", `<div class="card">Job not found. <a href="/">Back</a></div>`);
      const tags = (() => { try { return JSON.parse(job.tags || "[]"); } catch { return []; } })();
      const banner = url.searchParams.get("created") ? `<div class="msg ok">Job #${job.id} created and queued!</div>` : "";
      return htmlPage(`Job #${job.id} — Vikiora Studio`, `
        ${banner}
        <div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
            <h2 style="margin:0">#${job.id}: ${esc(job.title)}</h2>
            <span class="pill ${esc(job.state)}">${esc(job.state)}</span>
          </div>
          <p><small>Format: <b>${esc(job.format)}</b> · Category: <b>${esc(job.category_id)}</b> · Lang: <b>${esc(job.language)}</b> · Origin: <b>${esc(job.source_origin)}</b> · Created: ${esc(job.created_at)}</small></p>
          ${job.youtube_url ? `<p><a class="btn green" href="${esc(job.youtube_url)}" target="_blank">Open on YouTube</a></p>` : ""}
          ${job.error ? `<div class="msg err">${esc(job.error)}</div>` : ""}
          <h3>Video Prompt (${job.video_prompt.length} / ${MAX_VIDEO_PROMPT_CHARS} chars)</h3>
          <pre>${esc(job.video_prompt)}</pre>
          <h3>Research Source Text (for NotebookLM)</h3>
          <pre>${esc(job.source_text)}</pre>
          <h3>YouTube Description</h3>
          <pre>${esc(job.description)}</pre>
          <h3>Tags</h3>
          <p>${tags.map(t => `<span class="pill" style="margin:2px">${esc(t)}</span>`).join(" ") || "<small>(none)</small>"}</p>
          <p style="margin-top:16px"><a class="btn sec" href="/">← Back to Dashboard</a></p>
        </div>`);
    }

    // GET / — Dashboard Home
    const { results: jobs } = await env.DB.prepare("SELECT id,title,format,state,category_id,source_origin,youtube_url,created_at FROM jobs ORDER BY id DESC LIMIT 50").all();
    const { results: runs } = await env.DB.prepare("SELECT * FROM auto_runs ORDER BY ran_at DESC LIMIT 10").all();
    const counts = { QUEUED: 0, GENERATING: 0, REVIEW: 0, UPLOADED: 0 };
    for (const j of (jobs || [])) counts[j.state] = (counts[j.state] || 0) + 1;

    const errBanner = url.searchParams.get("err") ? `<div class="msg err">${esc(url.searchParams.get("err"))}</div>` : "";
    const keyBanner = !env.GEMINI_API_KEY
      ? `<div class="msg warn">Add secret <b>GEMINI_API_KEY</b> in Cloudflare Dashboard → Workers → <b>vikiora-studio</b> → Settings → Variables &amp; Secrets to enable AI generation and the 08:00 / 20:00 IST cron schedule.</div>` : "";

    const rows = (jobs || []).map(j =>
      `<tr><td>#${j.id}</td><td><a href="/jobs/${j.id}">${esc(j.title)}</a></td><td>${esc(j.format)}</td><td><span class="pill ${esc(j.state)}">${esc(j.state)}</span></td><td>${esc(j.category_id)}</td><td>${esc(j.source_origin)}</td><td><small>${esc(j.created_at.slice(0,16).replace("T"," "))}</small></td></tr>`
    ).join("") || `<tr><td colspan="7"><small>No jobs yet. Click <b>Generate AI Short Now</b> above!</small></td></tr>`;

    return htmlPage("Vikiora Studio — Cloud Control Plane", `
      ${errBanner}${keyBanner}
      <div class="stats">
        <div class="stat"><b>${counts.QUEUED || 0}</b>Queued</div>
        <div class="stat"><b>${counts.GENERATING || 0}</b>Generating</div>
        <div class="stat"><b>${counts.REVIEW || 0}</b>Review</div>
        <div class="stat"><b>${counts.UPLOADED || 0}</b>Uploaded</div>
      </div>
      <div class="card">
        <h2>AI Automation (Gemini 3 · Daily 08:00 &amp; 20:00 IST)</h2>
        <form method="post" action="/jobs/ai" class="row" style="align-items:end">
          <div><label>Optional topic hint (leave blank for AI to pick a viral topic)</label><input name="hint" placeholder="e.g. deep sea mystery, space physics, ancient engineering..."></div>
          <div style="flex:0 0 auto"><button type="submit">Generate AI Short Now</button></div>
        </form>
      </div>
      <div class="card">
        <h2>Jobs Queue</h2>
        <table><thead><tr><th>ID</th><th>Title</th><th>Format</th><th>State</th><th>Cat</th><th>Origin</th><th>Created (UTC)</th></tr></thead><tbody>${rows}</tbody></table>
      </div>
      <div class="card">
        <h2>Recent Scheduled Runs</h2>
        <p>${(runs || []).map(r => `<span class="pill" style="margin:2px">${esc(r.slot_key)} → ${r.job_id ? `#${r.job_id}` : "failed"}</span>`).join(" ") || "<small>No scheduled runs recorded yet. Cron triggers fire at 08:00 IST (02:30 UTC) and 20:00 IST (14:30 UTC).</small>"}</p>
      </div>
    `);
  }
};
