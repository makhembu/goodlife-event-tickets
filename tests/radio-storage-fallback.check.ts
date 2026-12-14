/**
 * Guard for radio playback when object storage (Cloudflare R2) is unavailable.
 * Run: .\node_modules\.bin\tsx.cmd tests/radio-storage-fallback.check.ts
 *
 * The station must stay audible: when per-track playback cannot fetch from storage,
 * /api/radio/live reports track_storage_ok=false and the client plays the continuous
 * HLS stream instead of 403-ing on /api/radio/audio/*.
 */

import fs from "fs";
import path from "path";
import { isPlaybackStorageHealthy } from "../lib/radio/playback";

let pass = 0;
const failures: string[] = [];

function check(name: string, condition: boolean, detail?: string) {
  if (condition) {
    pass++;
    console.log(`PASS: ${name}`);
  } else {
    failures.push(name);
    console.error(`FAIL: ${name}${detail ? ` - ${detail}` : ""}`);
  }
}

function read(rel: string): string {
  return fs.readFileSync(path.join(process.cwd(), rel), "utf8");
}

async function runTests() {
  console.log("Starting Radio Storage Fallback Verification...\n");

  const liveRoute = read("app/api/radio/live/route.ts");
  const context = read("context/RadioContext.tsx");
  const playback = read("lib/radio/playback.ts");

  check(
    "[Behavior] live route reports track_storage_ok from a real storage probe",
    liveRoute.includes("track_storage_ok: await isPlaybackStorageHealthy(")
  );

  check(
    "[Behavior] storage probe performs a signed HEAD request, not a local-only sign",
    playback.includes("method: \"HEAD\"") && playback.includes("signRadioPlaybackUrl(")
  );

  check(
    "[Behavior] client tracks the storage flag",
    context.includes("trackStorageOkRef")
  );

  check(
    "[Behavior] autodj direct-track branch is gated on the storage flag",
    context.includes("currentMode !== \"live\" && trackStorageOkRef.current")
  );

  check(
    "[Behavior] a rejected track URL falls back to the continuous stream",
    context.includes("falling back to continuous stream") &&
      context.includes("setTimeout(() => attachLiveRef.current({ force: true }), 0)")
  );

  check(
    "[Behavior] a false track_storage_ok triggers an immediate re-attach",
    context.includes("Per-track audio storage unavailable; using continuous stream")
  );

  // Fail-closed behavior: no bucket configured means no per-track playback.
  const origBucket = process.env.RADIO_R2_BUCKET;
  try {
    process.env.RADIO_R2_BUCKET = "";
    const healthy = await isPlaybackStorageHealthy({ id: 1, r2_key: "radio/sets/x.mp3" });
    check("[Security] missing RADIO_R2_BUCKET reports unhealthy storage", healthy === false);
  } finally {
    if (origBucket !== undefined) process.env.RADIO_R2_BUCKET = origBucket;
    else delete process.env.RADIO_R2_BUCKET;
  }

  console.log(`\n================================`);
  console.log(`Total checks: ${pass + failures.length}`);
  console.log(`Passed: ${pass}`);
  console.log(`Failed: ${failures.length}`);
  console.log(`================================\n`);

  if (failures.length > 0) process.exit(1);
}

runTests().catch((err) => {
  console.error("Test execution threw error:", err);
  process.exit(1);
});
