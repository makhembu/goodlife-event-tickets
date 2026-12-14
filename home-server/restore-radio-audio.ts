/**
 * Restore missing radio_sets audio into the current Cloudflare R2 bucket.
 *
 * Run from the app folder on the home server:
 *   ./node_modules/.bin/tsx home-server/restore-radio-audio.ts --dry-run --limit 5
 *   ./node_modules/.bin/tsx home-server/restore-radio-audio.ts --limit 20
 *   ./node_modules/.bin/tsx home-server/restore-radio-audio.ts            # all rows with a YouTube id
 *   ./node_modules/.bin/tsx home-server/restore-radio-audio.ts --search   # also title-search rows
 *   ./node_modules/.bin/tsx home-server/restore-radio-audio.ts --report   # list rows still missing a file
 *
 * --report lists every row with no file in the bucket: its key, its id, why the
 * file is missing and the next step. It writes nothing and queues no job.
 *
 * How it works:
 *  1. Reads radio_sets rows whose object is missing from the R2 bucket (HEAD 404).
 *  2. Sends the tracks to the home-server ingestion bridge (/jobs/create).
 *  3. The bridge downloads, masters to -14 LUFS 160k MP3 and uploads to R2.
 *  4. The bridge posts /api/webhooks/radio-ingest, which UPDATES the same row
 *     (matched on external_id). Rows without an id get one written first so the
 *     webhook never inserts a duplicate.
 *
 * Safe to re-run: finished tracks are skipped because their object exists.
 */
import fs from "fs";
import path from "path";
import crypto from "crypto";
import { Pool } from "pg";
import { S3Client, HeadObjectCommand } from "@aws-sdk/client-s3";

function readEnvLocal(): Record<string, string> {
  const env: Record<string, string> = {};
  const file = path.join(process.cwd(), ".env.local");
  for (const line of fs.readFileSync(file, "utf8").split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*"?([^"#\r\n]+?)"?\s*$/);
    if (m) env[m[1]] = m[2].trim();
  }
  return env;
}

function arg(name: string): string | null {
  const i = process.argv.indexOf(`--${name}`);
  if (i === -1) return null;
  const next = process.argv[i + 1];
  return next && !next.startsWith("--") ? next : "true";
}

const DRY_RUN = process.argv.includes("--dry-run");
const WITH_SEARCH = process.argv.includes("--search");
const REPORT = process.argv.includes("--report");
const LIMIT = Number(arg("limit") || 0);
const BATCH = Number(arg("batch") || 10);
const BRIDGE_URL = (arg("bridge") || process.env.RADIO_BRIDGE_LOCAL_URL || "http://127.0.0.1:8283").replace(/\/+$/, "");

type Row = {
  id: number;
  title: string;
  dj_name: string;
  external_id: string | null;
  r2_key: string | null;
  audio_url: string | null;
  duration_sec: number | null;
};

function keyFromRow(row: Row): string | null {
  const raw = (row.r2_key || row.audio_url || "").trim();
  if (!raw) return null;
  if (!raw.startsWith("http")) return raw.replace(/^\/+/, "") || null;
  try {
    const url = new URL(raw);
    if (!url.hostname.endsWith(".r2.dev") && !url.hostname.endsWith(".r2.cloudflarestorage.com")) return null;
    return decodeURIComponent(url.pathname.replace(/^\/+/, "")) || null;
  } catch {
    return null;
  }
}

function isYoutubeId(value: string | null | undefined): boolean {
  return !!value && /^[a-zA-Z0-9_-]{11}$/.test(value);
}

/**
 * Unique stand-in id for a row with no YouTube id. The ingest webhook matches
 * rows on external_id, so this must stay unique or two songs merge into one row.
 */
function searchRowId(title: string, rowId: number): string {
  const slug = title.replace(/[^a-zA-Z0-9_-]/g, "_").slice(0, 40) || "track";
  return `${slug}_${rowId}`;
}

function sign(secret: string, body: string): { ts: string; sig: string } {
  const ts = Math.floor(Date.now() / 1000).toString();
  const sig = crypto.createHmac("sha256", secret).update(`${ts}:${body}`).digest("hex");
  return { ts, sig };
}

async function bridgeCall<T>(secret: string, apiPath: string, body?: any): Promise<T> {
  const bodyStr = body ? JSON.stringify(body) : "";
  const { ts, sig } = sign(secret, bodyStr);
  const res = await fetch(`${BRIDGE_URL}${apiPath}`, {
    method: body ? "POST" : "GET",
    headers: {
      "Content-Type": "application/json",
      "X-Bridge-Timestamp": ts,
      "X-Bridge-Signature": sig,
    },
    body: body ? bodyStr : undefined,
  });
  if (!res.ok) throw new Error(`bridge ${apiPath} -> HTTP ${res.status}: ${(await res.text()).slice(0, 200)}`);
  return (await res.json()) as T;
}

function sleep(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function main() {
  const env = readEnvLocal();
  const bucket = env.R2_BUCKET_NAME || "goodlife";
  const secret = env.RADIO_BRIDGE_SECRET || "";
  if (!secret) throw new Error("RADIO_BRIDGE_SECRET is missing in .env.local");
  if (DRY_RUN) console.log("DRY RUN: no bridge jobs, no DB writes.");
  console.log(`Bridge: ${BRIDGE_URL} | bucket: ${bucket} | search mode: ${WITH_SEARCH ? "on" : "off"}`);

  const s3 = new S3Client({
    region: "auto",
    endpoint: `https://${env.R2_ACCOUNT_ID}.r2.cloudflarestorage.com`,
    credentials: { accessKeyId: env.R2_ACCESS_KEY_ID, secretAccessKey: env.R2_SECRET_ACCESS_KEY },
  });

  const pool = new Pool({ connectionString: env.DATABASE_URL, ssl: { rejectUnauthorized: false } });
  const { rows } = await pool.query<Row>(
    `SELECT id, title, dj_name, external_id, r2_key, audio_url, duration_sec
     FROM radio_sets WHERE deleted_at IS NULL ORDER BY id`
  );
  console.log(`Rows in library: ${rows.length}`);

  const missing: Array<{ row: Row; key: string | null; videoId: string; skip: boolean }> = [];
  let present = 0;
  let noKey = 0;
  let needsSearch = 0;

  for (let i = 0; i < rows.length; i += 20) {
    const chunk = rows.slice(i, i + 20);
    const results = await Promise.all(
      chunk.map(async (row) => {
        const key = keyFromRow(row);
        if (!key) return { row, key, exists: false };
        try {
          await s3.send(new HeadObjectCommand({ Bucket: bucket, Key: key }));
          return { row, key, exists: true };
        } catch {
          return { row, key, exists: false };
        }
      })
    );
    for (const r of results) {
      if (r.exists) {
        present++;
        continue;
      }
      // A row with no key is still restorable: the bridge writes a new key and
      // the ingest webhook stores it on this same row.
      if (!r.key) noKey++;
      const hasId = isYoutubeId(r.row.external_id);
      if (!hasId && !WITH_SEARCH) needsSearch++;
      missing.push({ row: r.row, key: r.key, videoId: "", skip: !hasId && !WITH_SEARCH });
    }
    if ((i / 20) % 5 === 0) console.log(`checked ${Math.min(i + 20, rows.length)}/${rows.length} - missing so far ${missing.length}`);
  }

  console.log(
    `Objects present: ${present} | missing: ${missing.length + needsSearch} ` +
      `(${missing.length} queued now, ${needsSearch} need --search) | rows with no usable key: ${noKey}`
  );
  if (noKey > 0) {
    console.log(`${noKey} rows have no storage key. They are restored too: the bridge writes a new key and the webhook saves it on the row.`);
  }

  if (REPORT) {
    const lines = missing.map((m) => {
      const hasId = isYoutubeId(m.row.external_id);
      return {
        id: m.row.id,
        title: m.row.title.replace(/\s+/g, " ").slice(0, 50),
        key: m.key || "-",
        externalId: m.row.external_id || "-",
        reason: m.key ? "no file in bucket" : "no usable storage key",
        next: hasId ? "retry download" : "needs --search (title match)",
      };
    });
    console.log(`\nRows still missing a file: ${lines.length}\n`);
    console.log(["id", "title", "key", "external_id", "reason", "next step"].join("\t"));
    for (const l of lines) console.log([l.id, `"${l.title}"`, l.key, l.externalId, l.reason, l.next].join("\t"));
    const reasons = new Map<string, number>();
    for (const l of lines) reasons.set(l.reason, (reasons.get(l.reason) || 0) + 1);
    console.log(`\nSummary: ${[...reasons].map(([k, v]) => `${v} with ${k}`).join(", ") || "none"}`);
    console.log(`Rows that need a title search: ${lines.filter((l) => l.next.startsWith("needs")).length}`);
    await pool.end();
    return;
  }

  const work = (LIMIT > 0 ? missing.slice(0, LIMIT) : missing).filter((item) => !item.skip);

  // Give id-less rows a stable id so the ingest webhook updates them instead of inserting a duplicate.
  for (const item of work) {
    const existing = (item.row.external_id || "").trim();
    item.videoId = isYoutubeId(existing) ? existing : WITH_SEARCH ? searchRowId(item.row.title, item.row.id) : "";
    if (WITH_SEARCH && !isYoutubeId(existing) && !DRY_RUN) {
      await pool.query(`UPDATE radio_sets SET external_id = $1 WHERE id = $2`, [item.videoId, item.row.id]);
    }
  }

  if (DRY_RUN) {
    for (const item of work.slice(0, 10)) {
      console.log(`would restore #${item.row.id} "${item.row.title}" -> ${item.key || "(no key)"} via ${item.videoId || "youtube-id"}`);
    }
    console.log(`Would queue ${work.length} tracks in jobs of ${BATCH}.`);
    await pool.end();
    return;
  }

  let done = 0;
  let failedBatches = 0;
  for (let i = 0; i < work.length; i += BATCH) {
    const chunk = work.slice(i, i + BATCH);
    const tracks = chunk.map((item) => ({
      video_id: item.videoId,
      title: item.row.title,
      artist: item.row.dj_name || "GOODLIFE Artist",
      duration_sec: item.row.duration_sec || 0,
      thumbnail_url: "",
      url: item.videoId.length === 11 ? `https://www.youtube.com/watch?v=${item.videoId}` : "",
    }));

    // The bridge may be restarting: try the same batch again before giving up.
    let job: { job_id: string; total_tracks: number } | null = null;
    for (let attempt = 1; attempt <= 3; attempt++) {
      try {
        job = await bridgeCall<{ job_id: string; total_tracks: number }>(secret, "/jobs/create", {
          tracks,
          genre: "Afro House",
          event_id: 2,
        });
        break;
      } catch (err: any) {
        console.error(`[batch ${i / BATCH + 1}] create failed (try ${attempt}/3): ${err?.message || err}`);
        if (attempt < 3) await sleep(60000);
      }
    }
    if (!job) {
      failedBatches++;
      console.log(`Progress: ${Math.min(i + BATCH, work.length)}/${work.length} queued, ${failedBatches} batch errors`);
      continue;
    }

    try {
      console.log(`[batch ${i / BATCH + 1}] job ${job.job_id} queued (${tracks.length} tracks)`);

      const deadline = Date.now() + 45 * 60 * 1000;
      while (Date.now() < deadline) {
        await sleep(15000);
        const status = await bridgeCall<{ status: string; completed_tracks: number; total_tracks: number; current_track?: string }>(
          secret,
          `/jobs/${encodeURIComponent(job.job_id)}`
        );
        console.log(`  ${status.status} ${status.completed_tracks}/${status.total_tracks}${status.current_track ? ` - ${status.current_track.slice(0, 40)}` : ""}`);
        if (status.status === "completed" || status.status === "failed") break;
      }
      done += chunk.length;
    } catch (err: any) {
      failedBatches++;
      console.error(`[batch ${i / BATCH + 1}] status check failed: ${err?.message || err}`);
    }
    console.log(`Progress: ${Math.min(i + BATCH, work.length)}/${work.length} queued, ${failedBatches} batch errors`);
  }

  // Final check: the webhook writes a NEW key, so read the rows back from the DB.
  const ids = work.map((item) => item.row.id);
  const current = await pool.query<{ id: number; r2_key: string | null; audio_url: string | null }>(
    `SELECT id, r2_key, audio_url FROM radio_sets WHERE id = ANY($1::int[])`,
    [ids]
  );
  let restored = 0;
  for (const row of current.rows) {
    const key = keyFromRow({ ...row, title: "", dj_name: "", external_id: null, duration_sec: null } as Row);
    if (!key) {
      console.log(`still missing: #${row.id} (no storage key)`);
      continue;
    }
    try {
      await s3.send(new HeadObjectCommand({ Bucket: bucket, Key: key }));
      restored++;
    } catch {
      console.log(`still missing: #${row.id} ${key}`);
    }
  }
  console.log(`Done. Rows restored and verified: ${restored}/${work.length}. Rows queued: ${done}.`);
  await pool.end();
}

main().catch((err) => {
  console.error("Restore failed:", err?.message || err);
  process.exit(1);
});
