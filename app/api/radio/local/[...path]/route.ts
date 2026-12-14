import { NextRequest, NextResponse } from "next/server";
import fs from "fs";
import { Readable } from "stream";
import { contentTypeForFile, localMediaFilePath } from "@/lib/radio/local-storage";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

type LocalRouteContext = { params: Promise<{ path: string[] }> };

async function serveLocal(req: NextRequest, context: LocalRouteContext, headOnly: boolean) {
  const { path: segments } = await context.params;
  const key = (segments || []).map((part) => decodeURIComponent(part)).join("/");
  const abs = localMediaFilePath(key);

  if (!abs) {
    return NextResponse.json({ error: "Invalid media path" }, { status: 400 });
  }

  let stat: fs.Stats | null = null;
  try {
    stat = await fs.promises.stat(abs);
  } catch {
    stat = null;
  }
  if (!stat || !stat.isFile()) {
    return NextResponse.json({ error: "Media not found" }, { status: 404 });
  }

  const size = stat.size;
  const headers: Record<string, string> = {
    "Content-Type": contentTypeForFile(abs),
    "Accept-Ranges": "bytes",
    "Cache-Control": "public, max-age=3600, stale-while-revalidate=86400",
    "Content-Length": String(size),
  };

  // Audio seeking needs byte ranges.
  const range = req.headers.get("range");
  const match = range ? /^bytes=(\d*)-(\d*)$/i.exec(range.trim()) : null;
  if (match) {
    const startRaw = match[1];
    const endRaw = match[2];
    let start = startRaw === "" ? NaN : parseInt(startRaw, 10);
    let end = endRaw === "" ? size - 1 : parseInt(endRaw, 10);

    if (Number.isNaN(start) && Number.isNaN(end)) {
      start = 0;
      end = size - 1;
    } else if (Number.isNaN(start)) {
      // Suffix range: last N bytes
      const suffix = Number.isNaN(end) ? 0 : end;
      start = Math.max(0, size - suffix);
      end = size - 1;
    }

    if (!Number.isFinite(start) || !Number.isFinite(end) || start > end || start >= size) {
      return new NextResponse(null, {
        status: 416,
        headers: { "Content-Range": `bytes */${size}`, "Accept-Ranges": "bytes" },
      });
    }

    end = Math.min(end, size - 1);
    const chunkSize = end - start + 1;
    headers["Content-Range"] = `bytes ${start}-${end}/${size}`;
    headers["Content-Length"] = String(chunkSize);

    if (headOnly) {
      return new NextResponse(null, { status: 206, headers });
    }

    const stream = fs.createReadStream(abs, { start, end });
    return new NextResponse(Readable.toWeb(stream) as unknown as ReadableStream, {
      status: 206,
      headers,
    });
  }

  if (headOnly) {
    return new NextResponse(null, { status: 200, headers });
  }

  const stream = fs.createReadStream(abs);
  return new NextResponse(Readable.toWeb(stream) as unknown as ReadableStream, {
    status: 200,
    headers,
  });
}

export async function GET(req: NextRequest, context: LocalRouteContext) {
  return serveLocal(req, context, false);
}

export async function HEAD(req: NextRequest, context: LocalRouteContext) {
  return serveLocal(req, context, true);
}
