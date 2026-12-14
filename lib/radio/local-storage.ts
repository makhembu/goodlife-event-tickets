/**
 * Local-disk fallback for radio media.
 *
 * Cloudflare R2 is optional. When R2 is missing or fails, drop audio is written
 * to a local folder and served by /api/radio/local/<key>. Playback of tracks,
 * recordings and drops checks this folder before it asks R2 for a signed URL.
 *
 * Folder: RADIO_LOCAL_MEDIA_DIR, or .local-media in the app folder.
 * Keys mirror R2 keys (for example radio/drops/1734-announcement.mp3).
 */
import fs from "fs";
import path from "path";

const DEFAULT_DIR = path.join(process.cwd(), ".local-media");

export function localMediaDir(): string {
  const raw = (process.env.RADIO_LOCAL_MEDIA_DIR || "").trim();
  return raw ? path.resolve(raw) : DEFAULT_DIR;
}

/** Returns a safe, relative key. Rejects empty, absolute, "." and ".." parts. */
export function safeMediaKey(key: string | null | undefined): string | null {
  if (!key || typeof key !== "string") return null;
  let clean = key.trim().split("?")[0].split("#")[0].replace(/\\/g, "/").replace(/^\/+/, "");
  try {
    clean = decodeURIComponent(clean);
  } catch {
    return null;
  }
  if (!clean || clean.includes("\0")) return null;
  const parts = clean.split("/");
  if (parts.some((part) => part === "" || part === "." || part === "..")) return null;
  return parts.join("/");
}

/** Absolute path for a key, or null when the key escapes the media folder. */
export function localMediaFilePath(key: string): string | null {
  const clean = safeMediaKey(key);
  if (!clean) return null;
  const root = localMediaDir();
  const abs = path.resolve(root, clean);
  if (abs !== root && !abs.startsWith(root + path.sep)) return null;
  return abs;
}

export function hasLocalMedia(key: string | null | undefined): boolean {
  if (!key) return false;
  const abs = localMediaFilePath(key);
  if (!abs) return false;
  try {
    return fs.statSync(abs).isFile();
  } catch {
    return false;
  }
}

export function localMediaUrl(key: string): string | null {
  const clean = safeMediaKey(key);
  if (!clean) return null;
  return `/api/radio/local/${clean.split("/").map(encodeURIComponent).join("/")}`;
}

export async function saveLocalMedia(params: {
  buffer: Buffer | Uint8Array;
  key: string;
}): Promise<{ url: string; key: string } | null> {
  const clean = safeMediaKey(params.key);
  if (!clean) return null;
  const abs = localMediaFilePath(clean);
  const url = localMediaUrl(clean);
  if (!abs || !url) return null;

  try {
    await fs.promises.mkdir(path.dirname(abs), { recursive: true });
    const buf = Buffer.isBuffer(params.buffer) ? params.buffer : Buffer.from(params.buffer);
    await fs.promises.writeFile(abs, buf);
    return { url, key: clean };
  } catch (err) {
    console.error("[local-storage] Could not write media file:", err);
    return null;
  }
}

const AUDIO_TYPES: Record<string, string> = {
  mp3: "audio/mpeg",
  wav: "audio/wav",
  webm: "audio/webm",
  ogg: "audio/ogg",
  oga: "audio/ogg",
  m4a: "audio/mp4",
  mp4: "audio/mp4",
  aac: "audio/aac",
  flac: "audio/flac",
  m3u8: "application/vnd.apple.mpegurl",
  ts: "video/mp2t",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  png: "image/png",
  webp: "image/webp",
  gif: "image/gif",
  mp4v: "video/mp4",
};

export function contentTypeForFile(filePath: string): string {
  const ext = (filePath.split(".").pop() || "").toLowerCase();
  return AUDIO_TYPES[ext] || "application/octet-stream";
}

/** Detect the audio container from magic bytes. Defaults to the file extension. */
export function detectAudioFile(buffer: Buffer, fallbackName: string): { ext: string; contentType: string } {
  const fallbackExt = (fallbackName.split(".").pop() || "mp3").toLowerCase().replace(/[^a-z0-9]/g, "");
  const safeFallback = AUDIO_TYPES[fallbackExt] ? fallbackExt : "mp3";

  if (buffer.length > 12) {
    const tag = buffer.subarray(0, 4).toString("latin1");
    if (tag === "RIFF" && buffer.subarray(8, 12).toString("latin1") === "WAVE") {
      return { ext: "wav", contentType: "audio/wav" };
    }
    if (tag === "OggS") return { ext: "ogg", contentType: "audio/ogg" };
    if (tag === "fLaC") return { ext: "flac", contentType: "audio/flac" };
    if (buffer[0] === 0x1a && buffer[1] === 0x45 && buffer[2] === 0xdf && buffer[3] === 0xa3) {
      return { ext: "webm", contentType: "audio/webm" };
    }
    if (buffer.subarray(4, 8).toString("latin1") === "ftyp") {
      return { ext: "mp4", contentType: "audio/mp4" };
    }
    if (tag.substring(0, 3) === "ID3") return { ext: "mp3", contentType: "audio/mpeg" };
  }

  return { ext: safeFallback, contentType: AUDIO_TYPES[safeFallback] };
}

/** Saves drop audio to the local folder and returns its playback URL. */
export async function saveLocalDrop(
  buffer: Buffer | Uint8Array,
  filename: string
): Promise<{ url: string; key: string; contentType: string } | null> {
  const buf = Buffer.isBuffer(buffer) ? buffer : Buffer.from(buffer);
  const { ext, contentType } = detectAudioFile(buf, filename);
  const baseName =
    filename
      .replace(/\.[a-z0-9]+$/i, "")
      .replace(/[^a-zA-Z0-9_-]/g, "_")
      .slice(0, 40) || "drop";
  const key = `radio/drops/${Date.now()}-${baseName}.${ext}`;
  const saved = await saveLocalMedia({ buffer: buf, key });
  if (!saved) return null;
  return { ...saved, contentType };
}
