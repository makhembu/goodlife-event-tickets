/**
 * Guard for the local-disk fallback of radio drops and recordings.
 * Run: ./node_modules/.bin/tsx tests/local-disk-media.check.ts
 *
 * Drops must save and play from local disk when Cloudflare R2 is down or unset.
 * Recordings must play from a local copy when one exists.
 */
import fs from "fs";
import os from "os";
import path from "path";
import {
  hasLocalMedia,
  localMediaFilePath,
  localMediaUrl,
  safeMediaKey,
  saveLocalDrop,
  saveLocalMedia,
  contentTypeForFile,
} from "../lib/radio/local-storage";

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
  console.log("Starting Local Disk Media Verification...\n");

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "radio-local-media-"));
  process.env.RADIO_LOCAL_MEDIA_DIR = tmpDir;

  // Minimal MP3 frame header so the container sniff works.
  const fakeMp3 = Buffer.concat([Buffer.from("ID3"), Buffer.alloc(600, 0x11)]);
  const savedDrop = await saveLocalDrop(fakeMp3, "station_id.mp3");
  check("[Behavior] drop saves to local disk when R2 is absent", !!savedDrop, String(savedDrop));
  check(
    "[Behavior] local drop URL points at the local media route",
    !!savedDrop && savedDrop.url.startsWith("/api/radio/local/radio/drops/"),
    savedDrop?.url
  );
  check("[Behavior] local drop file exists on disk", !!savedDrop && hasLocalMedia(savedDrop.key));

  const resaved = await saveLocalMedia({ buffer: fakeMp3, key: "radio/recordings/42.mp3" });
  check("[Behavior] recording copy is served from local disk", !!resaved && hasLocalMedia("radio/recordings/42.mp3"));
  check("[Behavior] mp3 content type is audio/mpeg", contentTypeForFile("x.mp3") === "audio/mpeg");

  // Path safety
  check("[Security] parent traversal key is rejected", safeMediaKey("../../etc/passwd") === null);
  check("[Security] absolute key is reduced to a relative key", safeMediaKey("/radio/drops/a.mp3") === "radio/drops/a.mp3");
  check("[Security] traversal path resolves to null", localMediaFilePath("../secrets.txt") === null);
  check("[Security] dot segments are rejected", localMediaFilePath("radio/./drops/a.mp3") === null);
  const emptyName = localMediaUrl("");
  check("[Security] empty key has no URL", emptyName === null);

  // Wiring checks
  const uploadRoute = read("app/api/admin/radio/drops/upload/route.ts");
  check(
    "[Wiring] upload route falls back to local disk",
    uploadRoute.includes("saveLocalDrop(") && uploadRoute.includes('storage = "local"')
  );

  const localRoute = read("app/api/radio/local/[...path]/route.ts");
  check(
    "[Wiring] local media route supports byte ranges",
    localRoute.includes('"Accept-Ranges": "bytes"') && localRoute.includes("Content-Range")
  );

  const audioRoute = read("app/api/radio/audio/[kind]/[id]/route.ts");
  check(
    "[Wiring] audio route serves the local copy before signing R2",
    audioRoute.includes("resolveLocalPlaybackTarget(") && audioRoute.indexOf("resolveLocalPlaybackTarget(row)") < audioRoute.indexOf("signRadioPlaybackUrl(")
  );

  const injectRoute = read("app/api/radio/drops/live-inject/route.ts");
  check("[Wiring] live-inject saves drops locally when R2 fails", injectRoute.includes("saveLocalDrop("));

  fs.rmSync(tmpDir, { recursive: true, force: true });
  delete process.env.RADIO_LOCAL_MEDIA_DIR;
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
